#!/usr/bin/env python3
# zmod_update_all: an update queue for Zmod. Installs every available
# Moonraker update in one go and reboots as few times as possible.
#
# Runs inside Zmod's chroot (Python 3.12, standard library only), started by
# the UPDATE_ALL macro. It forks into the background straight away so Klipper
# is not blocked, and reports progress to the console through _UPDATE_ALL_MSG.
#
# Plugins are updated first, without a reboot (a plugin's update.sh that asks
# for one gets it deferred to the end, see strip_reboots). Zmod's Moonraker reboots the
# printer by itself right after updating Z-Mod, klippy or moon, so those go
# last, one per boot: the queue is saved to disk before each of them and
# _UPDATE_ALL_RESUME (a delayed_gcode at Klipper start) carries on after the
# reboot. If only plugins changed, the queue ends with a single REBOOT.
#
# Copyright (C) 2026 DIEHARDave
# This file may be distributed under the terms of the GNU GPLv3 license.

import argparse
import hashlib
import json
import re
import shutil
import os
import socket
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

MOONRAKER = "http://127.0.0.1:7125"
# mod_data/log: kept across reboots and visible in Fluidd/Mainsail.
LOG_PATH = "/root/printer_data/config/mod_data/log/zmod_update_all.log"
LOCK_PATH = "/tmp/zmod_update_all.pid"
# Kept across reboots (the chroot lives on /usr/data).
QUEUE_PATH = "/root/.zmod_update_all.json"
# A queue is resumed at most this many times. (No age limit: the printer
# boots with its clock at 2026-01-01 until NTP has synced.)
MAX_RESUMES = 6

# The web UIs whose "Update all" button Zmod's forks removed. The plugin
# puts its own back by adding web/zmod_update_all.js to their index.html.
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_JS = os.path.join(PLUGIN_DIR, "web", "zmod_update_all.js")
WEB_DIRS = {"mainsail": "/root/mainsail", "fluidd": "/root/fluidd"}
WEB_MARK = "<!-- zmod_update_all -->"

# Zmod's Moonraker (git_deploy.py) runs "systemctl reboot" after updating any
# of these, so each one ends the boot. Updated last, in this order.
REBOOTS = ("klippy", "moon", "z-mod", "zmod")
# Not updated here: "system" is the OS package manager, which Zmod disables,
# and Zmod's real Klipper/Moonraker repos are the "klippy" and "moon" entries.
SKIP = ("system", "klipper", "moonraker")
# Shown in the console as a reason when an item is skipped.
PROBLEMS = (
    ("is_valid", False, "repo is not valid"),
    ("is_dirty", True, "repo has local changes"),
    ("corrupt", True, "repo is corrupt"),
    ("detached", True, "repo is on a detached HEAD"),
    ("channel_invalid", True, "configured channel is invalid"),
)


def log(text):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} {text}", flush=True)


def request(method, path, query=None, body=None, timeout=30):
    url = MOONRAKER + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif method == "POST":
        data = b""
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp).get("result")
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e)["error"]["message"]
        except Exception:
            msg = str(e)
        raise RuntimeError(msg) from None


def say(text, complete=False):
    """Log a line and show it in the Klipper console and, when the
    zmod_update_all Moonraker component is loaded, in the web UI's update
    dialog (complete=True lets that dialog close)."""
    log(text)
    try:
        request("POST", "/server/zmod_update_all/message",
                body={"msg": text, "complete": complete}, timeout=10)
    except Exception:
        pass  # component not loaded (yet): console only
    # Klipper drops everything after ';' and the value cannot hold quotes.
    clean = text.replace('"', "'").replace(";", ",").replace("\n", " ")
    try:
        request("POST", "/printer/gcode/script",
                body={"script": f'_UPDATE_ALL_MSG MSG="{clean}"'})
    except Exception as e:
        log(f"(console message failed: {e})")


def is_printing():
    res = request("GET", "/printer/objects/query", {"print_stats": "state"})
    state = res["status"]["print_stats"]["state"]
    return state in ("printing", "paused")


def wait_ready(limit=300):
    """After a boot: wait until Moonraker and Klipper answer and Moonraker
    is not busy (it may still be finishing the update that rebooted)."""
    end = time.time() + limit
    while True:
        try:
            is_printing()
            if not request("GET", "/machine/update/status").get("busy"):
                return True
        except Exception:
            pass
        if time.time() > end:
            return False
        time.sleep(5)


def wait_network(limit=300):
    """After a boot Moonraker can start before DNS works; every git fetch
    then fails and Moonraker marks the repo invalid until the next
    refresh. Wait until github.com resolves before asking for one."""
    end = time.time() + limit
    while True:
        try:
            socket.getaddrinfo("github.com", 443)
            return True
        except OSError:
            pass
        if time.time() > end:
            log("github.com still does not resolve, refreshing anyway.")
            return False
        time.sleep(5)


def unknown(info):
    """Moonraker could not check this updater (failed fetch at boot):
    its state says nothing about whether it is up to date."""
    return (info.get("is_valid") is False or info.get("version") == "?"
            or info.get("remote_version") == "?")


def recheck(names, info, tries=3):
    """Refresh each updater in names that Moonraker could not check, one
    by one, a few times. Returns the fresh status."""
    for attempt in range(tries):
        bad = [n for n in names if n in info and unknown(info[n])]
        if not bad:
            break
        log(f"Not checked yet: {', '.join(bad)}, refreshing them "
            f"(try {attempt + 1}/{tries}).")
        if attempt:
            time.sleep(20)
        for name in bad:
            try:
                request("POST", "/machine/update/refresh", {"name": name},
                        timeout=600)
            except Exception as e:
                log(f"Refresh of {name} failed: {e}")
        info = status()
    return info


def has_update(info):
    remote = info.get("remote_version")
    if info.get("configured_type") == "git_repo":
        if info.get("commits_behind_count", 0) > 0:
            return True
    if not remote or remote == "?":
        return False
    return info.get("version") != remote


_VER_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?$")


def _ver_key(text):
    """Semver-style sort key, or None when the text is not a version.
    A release sorts above its pre-releases (1.1.0 > 1.1.0-rc.4)."""
    m = _VER_RE.match(str(text or "").strip())
    if not m:
        return None
    nums = [int(x) for x in m.group(1).split(".")]
    nums += [0] * (4 - len(nums))
    if not m.group(2):
        return (tuple(nums), 1, ())
    pre = tuple((0, int(p), "") if p.isdigit() else (1, 0, p)
                for p in m.group(2).split("."))
    return (tuple(nums), 0, pre)


def downgrade(info):
    """True when a web item's offered version is older than the installed
    one. Moonraker picks the newest release by date, so a fix release on
    an older line (helixscreen v1.0.11 after v1.1.0-rc.4) shows up as an
    "update". Git repos count commits behind, so they never go back."""
    if info.get("configured_type") != "web":
        return False
    have, offer = _ver_key(info.get("version")), _ver_key(info.get("remote_version"))
    return bool(have and offer and offer < have)


def problem(info):
    for key, bad, reason in PROBLEMS:
        if key in info and info[key] == bad:
            return reason
    return None


PLUGINS_DIR = "/root/printer_data/config/mod_data/plugins"
# A plugin's update.sh that asks Zmod for a reboot, e.g. recommend's
# `echo "REBOOT" >/tmp/printer`. Zmod acts on it seconds later, which
# would cut into whatever the queue starts next.
REBOOT_RE = re.compile(rb"""REBOOT["']?\s*>+\s*/tmp/printer|^\s*(sudo\s+)?reboot\b"""
                       rb"|systemctl\s+reboot", re.M)


def plugin_reboots(name):
    try:
        with open(os.path.join(PLUGINS_DIR, name, "update.sh"), "rb") as f:
            return bool(REBOOT_RE.search(f.read()))
    except OSError:
        return False


# ---- deferred plugin reboots --------------------------------------------
#
# With the Moonraker component loaded, a plugin's update.sh runs with its
# reboot request redirected into REBOOT_FLAG instead of /tmp/printer (or
# instead of reboot/systemctl reboot). The queue then reboots once at its
# end. Only for the plugin named in DEFER_PATH, which work() writes around
# its own upgrade call, so a plugin updated by hand still reboots as usual.
# The script on disk is never changed: the repo stays clean and the
# plugin's current update.sh is what runs.
DEFER_PATH = "/tmp/zmod_update_all.defer"
REBOOT_FLAG = "/tmp/zmod_update_all.reboot"

# A reboot in command position: at the start of a line or after ; && || |
# ( or a then/do/else keyword. Not inside an echo "please reboot".
_CMD = rb"(?:^|(?<=[;&|(])|(?<=\bthen)|(?<=\bdo)|(?<=\belse))[ \t]*"
_STRIP = (
    # echo "REBOOT" >/tmp/printer: Zmod reboots seconds later.
    (re.compile(rb"""(echo[ \t]+["']?REBOOT["']?[ \t]*)>+[ \t]*/tmp/printer\b"""),
     rb"\1>" + REBOOT_FLAG.encode()),
    # sudo systemctl reboot, reboot, /sbin/reboot -f ...: only the command
    # word is swapped, its arguments and redirections stay as they were.
    (re.compile(rb"(" + _CMD + rb")(?:sudo[ \t]+)?(?:/usr)?(?:/s?bin/)?"
                rb"(?:systemctl[ \t]+reboot|reboot)\b", re.M),
     rb"\1_zua_reboot"),
)
_FUNC = b"_zua_reboot() { echo REBOOT >" + REBOOT_FLAG.encode() + b"; }\n"


def strip_reboots(text):
    """Return (script, changed): the script with every reboot it asks for
    redirected into REBOOT_FLAG. Used by the Moonraker component."""
    out = text
    for rx, repl in _STRIP:
        out = rx.sub(repl, out)
    if out == text:
        return text, False
    if b"_zua_reboot" in out:
        # Define the stand-in right after the shebang line.
        if out.startswith(b"#!"):
            head, _, rest = out.partition(b"\n")
            out = head + b"\n" + _FUNC + rest
        else:
            out = _FUNC + out
    return out, True


def defer_wanted(name):
    """For the component: is the queue updating this plugin right now?"""
    try:
        with open(DEFER_PATH) as f:
            d = json.load(f)
        with open(f"/proc/{int(d['pid'])}/cmdline", "rb") as f:
            alive = b"update_all.py" in f.read()
        return alive and d.get("name") == name
    except (OSError, ValueError, KeyError, TypeError):
        return False


_DEFER = None


def defer_ok():
    """True when the Moonraker component defers plugin reboots."""
    global _DEFER
    if _DEFER is None:
        try:
            res = request("GET", "/server/zmod_update_all/info", timeout=10)
            _DEFER = bool(res.get("defer_plugin_reboots"))
        except Exception:
            _DEFER = False
    return _DEFER


def set_defer(name):
    for path in (REBOOT_FLAG, DEFER_PATH):
        try:
            os.remove(path)
        except OSError:
            pass
    if name:
        with open(DEFER_PATH, "w") as f:
            json.dump({"name": name, "pid": os.getpid()}, f)


def reboot_deferred():
    """True when the last plugin's update.sh asked for a reboot."""
    return os.path.exists(REBOOT_FLAG)


def reboots(name):
    """True when updating this item may reboot the printer."""
    if name.lower() in REBOOTS:
        return True
    return plugin_reboots(name) and not defer_ok()


def order_key(name):
    core = {n: i for i, n in enumerate(REBOOTS)}
    if name.lower() in core:
        return core[name.lower()]
    return -1 if reboots(name) else -2


def plan(version_info, exclude=()):
    """Split the updaters into (to update, skipped with reason)."""
    todo, skipped = [], []
    for name, info in version_info.items():
        if name.lower() in SKIP or not info.get("configured_type"):
            continue
        if name in exclude or not has_update(info):
            continue
        reason = problem(info)
        if not reason and downgrade(info):
            reason = "would downgrade, the installed version is newer"
        if reason:
            skipped.append((name, reason))
        else:
            todo.append(name)
    # Plain plugins first, then plugins whose update.sh may reboot, then
    # klippy, moon, Z-Mod.
    todo.sort(key=order_key)
    return todo, skipped


def describe(name, info):
    return f"{name} {info.get('version')} -> {info.get('remote_version')}"


def status():
    return request("GET", "/machine/update/status")["version_info"]


def refresh(retry_for=0):
    """Refresh every updater. Right after a boot Moonraker is busy with its
    own startup refresh and every version reads '?' until one succeeds, so
    keep retrying for up to retry_for seconds."""
    end = time.time() + retry_for
    while True:
        try:
            request("POST", "/machine/update/refresh", timeout=600)
            return True
        except Exception as e:
            if time.time() > end:
                say(f"Refresh failed ({e}), using the last known versions.")
                return False
            log(f"Refresh not possible yet ({e}), retrying.")
            time.sleep(10)


# ---- the web UI button ------------------------------------------------

def _write(path, text):
    tmp = path + ".zua.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


def inject_web(remove=False):
    """Add (or remove) the Update all button script in Mainsail's and
    Fluidd's index.html. The web updater replaces those folders, so this
    runs again after their updates and at every boot. Quiet and safe to
    repeat. Both are PWAs: the service worker serves a cached index.html,
    so its precache revision for index.html is changed with it."""
    try:
        with open(WEB_JS, "rb") as f:
            js = f.read()
    except OSError:
        return
    ver = hashlib.md5(js).hexdigest()[:10]
    tag = (f'{WEB_MARK}<script src="/zmod_update_all.js?v={ver}" defer>'
           '</script>')
    for name, d in WEB_DIRS.items():
        index = os.path.join(d, "index.html")
        try:
            with open(index, encoding="utf-8", newline="") as f:
                html = f.read()
        except OSError:
            continue
        new = re.sub(re.escape(WEB_MARK) + r"[^\n]*?</script>", "", html)
        if not remove:
            new = new.replace("</head>", tag + "</head>", 1)
        dest = os.path.join(d, "zmod_update_all.js")
        try:
            if remove:
                if os.path.exists(dest):
                    os.remove(dest)
            else:
                old = None
                try:
                    with open(dest, "rb") as f:
                        old = f.read()
                except OSError:
                    pass
                if old != js:
                    shutil.copyfile(WEB_JS, dest)
            if new == html:
                continue
            _write(index, new)
            sw = os.path.join(d, "sw.js")
            try:
                with open(sw, encoding="utf-8", newline="") as f:
                    swt = f.read()
            except OSError:
                swt = None
            if swt:
                rev = hashlib.md5(new.encode()).hexdigest()
                # Mainsail: {url:"index.html",revision:"..."}
                # Fluidd: {"revision":"...","url":"index.html"}
                swn = re.sub(r'(\{url:"index\.html",revision:")[0-9a-f]*(")',
                             lambda m: m.group(1) + rev + m.group(2), swt)
                swn = re.sub(r'(\{"revision":")[0-9a-f]*(","url":"index\.html")',
                             lambda m: m.group(1) + rev + m.group(2), swn)
                if swn != swt:
                    _write(sw, swn)
            log(f"{'Removed' if remove else 'Added'} the Update all button "
                f"in {name}.")
        except OSError as e:
            log(f"Could not patch {name}: {e}")


# ---- the queue file ---------------------------------------------------

def load_queue():
    try:
        with open(QUEUE_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_queue(q):
    tmp = QUEUE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(q, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, QUEUE_PATH)
    os.sync()


def drop_queue():
    try:
        os.remove(QUEUE_PATH)
    except OSError:
        pass


# ---- the run -----------------------------------------------------------

def finish(q, reboot):
    drop_queue()
    done, failed = q["done"], q["failed"]
    summary = f"Done. Updated {len(done)}"
    if done:
        summary += ": " + ", ".join(done)
    if failed:
        summary += ". Failed: " + ", ".join(failed)
    say(summary + ".", complete=not q["need_reboot"])
    if not q["need_reboot"]:
        return
    if not reboot:
        say("Reboot skipped (REBOOT=0). Reboot to load the new versions.", complete=True)
        return
    say("Rebooting in 10 seconds to load the new versions.", complete=True)
    time.sleep(10)
    if is_printing():
        say("A print started, not rebooting.", complete=True)
        return
    request("POST", "/printer/gcode/script", body={"script": "REBOOT"},
            timeout=60)


def start(check, reboot):
    if is_printing():
        say("Refused: the printer is printing.", complete=True)
        return
    if request("GET", "/machine/update/status").get("busy"):
        say("Refused: Moonraker is already updating something.", complete=True)
        return
    if load_queue():
        say("Dropping an unfinished queue from an earlier run.")
        drop_queue()

    say("Checking for updates...")
    refresh(retry_for=120)
    info = status()
    todo, skipped = plan(info)
    for name, reason in skipped:
        say(f"Skipping {describe(name, info[name])}: {reason}.")
    if not todo:
        say("Everything is up to date." if not skipped else
            "Nothing else to update.", complete=True)
        return
    say(f"{len(todo)} update(s): " +
        ", ".join(describe(n, info[n]) for n in todo))
    core = [n for n in todo if reboots(n)]
    if core:
        say(f"May reboot the printer: {', '.join(core)}. These go last, "
            "one at a time, and the queue carries on after each reboot.")
    if check:
        say("Check only. Run UPDATE_ALL to install them.", complete=True)
        return
    if core and not reboot:
        say(f"REBOOT=0: leaving out {', '.join(core)}, "
            "they can reboot the printer.")
        todo = [n for n in todo if not reboots(n)]
        if not todo:
            say("Nothing left to update.", complete=True)
            return

    q = {"started": time.time(), "reboot": reboot, "todo": todo, "done": [],
         "failed": [], "attempted": None, "attempts": {},
         "need_reboot": False}
    work(q, todo)


def resume():
    q = load_queue()
    if not q:
        return
    q["resumes"] = q.get("resumes", 0) + 1
    if q["resumes"] > MAX_RESUMES:
        drop_queue()
        say("Queue dropped after too many reboots. Run UPDATE_ALL again.", complete=True)
        return
    save_queue(q)
    if not wait_ready():
        say("Moonraker or Klipper did not come up, queue stopped. "
            "Run UPDATE_ALL again.", complete=True)
        drop_queue()
        return
    # We just rebooted, so everything updated so far is loaded.
    q["need_reboot"] = False
    wait_network()
    if not refresh(retry_for=600):
        say("Could not check for updates after the reboot, queue stopped. "
            "Run UPDATE_ALL again.", complete=True)
        drop_queue()
        return
    info = status()
    # Items still queued (and the one cut off by the reboot) must have been
    # checked, or "no update" is meaningless.
    planned = []
    for n in q.get("todo", []) + [q.get("attempted")]:
        if n and n not in q["done"] + q["failed"] + planned:
            planned.append(n)
    info = recheck(planned, info)
    for n in planned:
        if n in info and unknown(info[n]):
            q["failed"].append(n)
            if q.get("attempted") == n:
                q["attempted"] = None
            say(f"{n}: Moonraker could not check it after the reboot "
                f"({problem(info[n]) or 'version unknown'}), leaving it "
                "out. Run UPDATE_ALL again later.")
    name = q.get("attempted")
    if name:
        q["attempted"] = None
        tries = q.setdefault("attempts", {}).get(name, 1)
        if name in info and not has_update(info[name]):
            q["done"].append(name)
            say(f"{name} updated.")
        elif tries < 2:
            # The reboot may have come from something else (a plugin's
            # update.sh) before this update even started. Once more.
            say(f"{name} is not up to date yet, trying it once more.")
        else:
            q["failed"].append(name)
            say(f"{name} is still not up to date, leaving it out.")
    if is_printing():
        drop_queue()
        say("A print is running, queue stopped. Run UPDATE_ALL later.", complete=True)
        return
    todo, skipped = plan(info, exclude=q["done"] + q["failed"])
    for n, reason in skipped:
        if n in planned:
            q["failed"].append(n)
            say(f"Skipping {describe(n, info[n])}: {reason}.")
    if not q["reboot"]:
        todo = [n for n in todo if not reboots(n)]
    if todo:
        say(f"Resuming after the reboot, {len(todo)} left: "
            + ", ".join(todo))
    work(q, todo)


def work(q, todo):
    for name in todo:
        if is_printing():
            say("A print started, stopping before " + name + ".")
            break
        # Saved before every item: if a reboot cuts in, the resume after
        # the boot checks this item and carries on.
        q["attempted"] = name
        q.setdefault("attempts", {})[name] = q["attempts"].get(name, 0) + 1
        save_queue(q)
        if reboots(name):
            # Zmod reboots inside this upgrade call (or the plugin's
            # update.sh asks for one). _UPDATE_ALL_RESUME picks the queue
            # up after the boot.
            say(f"Updating {name}. The printer may reboot afterwards; "
                "UPDATE_ALL carries on by itself.", complete=True)
            try:
                request("POST", "/machine/update/upgrade", {"name": name},
                        timeout=1800)
            except Exception as e:
                log(f"{name} upgrade call ended: {e}")
            # Normally the reboot ends us here. Still alive? Then no reboot
            # came (or it failed); check the result and keep going.
            time.sleep(120)
            try:
                info = status()
            except Exception as e:
                # Most likely the reboot is under way. Keep the queue.
                log(f"Moonraker gone after {name} ({e}), leaving the "
                    "queue for the resume after boot.")
                return
            q["attempted"] = None
            if not has_update(info.get(name, {})):
                q["done"].append(name)
                q["need_reboot"] = True
                say(f"{name} updated, no reboot came.")
            else:
                q["failed"].append(name)
                say(f"{name} failed.")
            save_queue(q)
            continue
        say(f"Updating {name}...")
        set_defer(name)
        try:
            request("POST", "/machine/update/upgrade", {"name": name},
                    timeout=1800)
        except Exception as e:
            say(f"{name} failed: {e}")
            q["failed"].append(name)
        else:
            q["done"].append(name)
            q["need_reboot"] = True
            if reboot_deferred():
                say(f"{name} asked for a reboot, UPDATE_ALL reboots once "
                    "at the end.")
            if name.lower() in WEB_DIRS:
                inject_web()
        finally:
            set_defer(None)
        q["attempted"] = None
        save_queue(q)
    finish(q, q["reboot"])


# ---- the support report -------------------------------------------------
#
# UPDATE_ALL REPORT=1: one text file with everything needed to see why a run
# did not do what was expected, saved next to the log so it can be
# downloaded from the web UI's config files. Only selected fields go in (no
# raw Moonraker dumps, no system info), and logins in URLs are blanked.

REPORT_PATH = "/root/printer_data/config/mod_data/log/zmod_update_all_report.txt"
REPORT_LOG_LINES = 200
PLUGINS_CONF = "/root/printer_data/config/mod_data/plugins.moonraker.conf"

_CRED_RE = re.compile(r"(\w+://)[^/@\s]+@")
_KEY_RE = re.compile(r"(?i)((?:api[_-]?key|token|password|passwd|secret)"
                     r"\W{0,3}[=:]\s*)\S+")


# Discord/Slack webhook paths and Telegram bot tokens carry the secret in
# the URL itself.
_HOOK_RE = re.compile(r"(/api/webhooks/\d+/|hooks\.slack\.com/services/)\S+|"
                      r"\bbot\d{6,}:[\w-]{20,}")


def redact(text):
    text = _CRED_RE.sub(r"\1***@", text)
    text = _HOOK_RE.sub(lambda m: (m.group(1) or "bot") + "***", text)
    return _KEY_RE.sub(r"\1***", text)


def _git(*args):
    import subprocess
    try:
        out = subprocess.run(["git", "-C", PLUGIN_DIR] + list(args),
                             capture_output=True, text=True, timeout=10)
    except Exception as e:
        return f"(git failed: {e})"
    if out.returncode:
        err = (out.stderr.strip().splitlines() or ["?"])[0]
        return f"(git failed: {err})"
    return out.stdout.strip()


def _tail(path, n):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.readlines()[-n:]
    except OSError as e:
        return [f"(cannot read {path}: {e})\n"]


LOGS_DIR = "/root/printer_data/logs"
MOD_LOG_DIR = "/root/printer_data/config/mod_data/log"
_TS_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")
_ERR = r"error|exception|traceback|\bfail|!! |critical"
# (title, file, older file pattern, bytes read from the end, line filter,
#  lines dropped, skip config dump, follow multi-line entries)


def _lc(pattern):
    """A line filter run on the lowercased line: much faster on the
    printer than re.IGNORECASE."""
    return re.compile(pattern.lower())


REPORT_LOGS = (
    ("Console", os.path.join(MOD_LOG_DIR, "console.log"),
     os.path.join(MOD_LOG_DIR, "console.1.log"), 512 * 1024,
     _lc(r"UPDATE_ALL|zmod_update_all|" + _ERR),
     re.compile(r">> _UPDATE_ALL_MSG"), False, False),
    ("Moonraker", os.path.join(LOGS_DIR, "moonraker.log"),
     os.path.join(LOGS_DIR, "moonraker.log.*"), 3 * 1024 * 1024,
     _lc(r"Uncaught exception|traceback|error|exception|failed|"
                r"Update script|Script output|Updating |Update Complete|"
                r"upgrade|zmod_update_all\.py|\] - [45]\d\d |"
                r"Exiting with signal|Starting Moonraker|Unable to|"
                r"Server is busy"),
     re.compile(r"Failed to detect (current|upstream) version|"
                r"successfully finished"), False, True),
    ("Klipper", os.path.join(LOGS_DIR, "printer.log"),
     os.path.join(LOGS_DIR, "printer.log.*"), 2 * 1024 * 1024,
     _lc(r"UPDATE_ALL|zmod_update_all|shell_command|Start printer|"
                r"Restarting printer|Exiting|shutdown|" + _ERR),
     None, True, True),
    ("Zmod", os.path.join(MOD_LOG_DIR, "zmod.log"), None, 512 * 1024,
     _lc(r"zmod_update_all|" + _ERR + r"|ошибк|не удалось"),
     None, False, False),
)
# Entries kept per file: every one matching REPORT_LOG_KEY (update steps,
# crashes) up to REPORT_LOG_MAX, then the newest of the rest.
REPORT_LOG_MAX = 120
REPORT_LOG_KEY = re.compile(r"UPDATE_ALL|zmod_update_all|Uncaught exception|"
                            r"Traceback|Update script|Script output|"
                            r"upgrade|Updating |\] - 5\d\d ", re.I)
# A line's time stamp (Moonraker/Klipper, or the console's [hh:mm:ss.ms]),
# left out when telling repeated lines apart.
# Lines that continue an entry: indented (traceback frames, request
# dumps), the traceback header, or the final "SomeError: ..." line.
_CONT_RE = re.compile(r"\s|Traceback \(most recent call last\)|"
                      r"HTTPServerRequest\(|"
                      r"[\w.]*(Error|Exception|Exit|Interrupt|Warning)\b")
_STAMP_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d([,.]\d+)?|"
                       r"\[\d\d:\d\d:\d\d(\.\d+)?\]) *")


def _read_end(path, size):
    """The last size bytes of a file as lines (first partial line dropped)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        start = max(0, end - size)
        f.seek(start)
        data = f.read()
    lines = data.decode("utf-8", "replace").splitlines()
    return lines[1:] if start else lines


def _filter_log(lines, keep, drop, skip_config, follow):
    """Return (lines, entry count): matching lines, each with the untimed
    lines after it (a traceback) when follow is set. A line seen before
    (ignoring its time stamp) is not repeated: its first copy gets a count
    and the time of the last one."""
    entries = []   # [lines, repeats, last stamp]
    seen = {}

    def close(e):
        key = _STAMP_RE.sub("", e[0][0], count=1)
        first = seen.get(key)
        if first is None:
            seen[key] = e
            entries.append(e)
        else:
            first[1] += 1
            first[2] = e[2]

    cur = None
    in_config = False
    for ln in lines:
        if skip_config:
            if ln.startswith("===== Config file"):
                in_config = True
                continue
            if in_config:
                if ln.startswith("======================="):
                    in_config = False
                continue
        timed = _TS_RE.match(ln)
        # Only what looks like a traceback belongs to the entry: Klipper's
        # log has no time stamps, so "untimed" alone would swallow it.
        if (cur is not None and not timed and len(cur[0]) < 30
                and _CONT_RE.match(ln)):
            cur[0].append("    " + ln[:500])
            continue
        if cur is not None:
            close(cur)
            cur = None
        if keep.search(ln[:600].lower()) and not (drop and drop.search(ln)):
            m = _STAMP_RE.match(ln)
            cur = [[ln[:500]], 0, m.group(0).strip() if m else ""]
            if not follow:
                close(cur)
                cur = None
    if cur is not None:
        close(cur)
    total = len(entries)
    if total > REPORT_LOG_MAX:
        key = [i for i, e in enumerate(entries)
               if REPORT_LOG_KEY.search(e[0][0])][-REPORT_LOG_MAX:]
        picked = set(key)
        rest = [i for i in range(total) if i not in picked]
        room = REPORT_LOG_MAX - len(key)
        if room > 0:
            picked.update(rest[-room:])
        entries = [e for i, e in enumerate(entries) if i in picked]
    out = []
    for e in entries:
        out.extend(e[0])
        if e[1]:
            out.append(f"    (repeated {e[1]} more time(s)"
                       + (f", last at {e[2]})" if e[2] else ")"))
    return out, total


def _rotation_age(path):
    """Sort key, newest first, for rotated logs: printer.log.1 before .2,
    moonraker.log.2026-11-19 before .2026-11-18. Not by file time: files
    written before NTP synced are dated 2026-01-01."""
    suffix = path.rsplit(".", 1)[-1]
    if suffix.isdigit():
        return (0, int(suffix))
    m = re.search(r"(\d{4})-(\d\d)-(\d\d)(?:_(\d\d)-(\d\d)-(\d\d))?$", path)
    if m:
        return (1, -int("".join(g or "00" for g in m.groups())))
    return (2, path)


def _log_sections(add, section):
    import glob
    for title, path, older, size, keep, drop, skip_config, follow in REPORT_LOGS:
        files = []
        if older:
            old = [p for p in glob.glob(older) if p != path]
            if old:
                # The run may have started before the last reboot.
                files.append(min(old, key=_rotation_age))
        files.append(path)
        for p in files:
            try:
                stamp = time.strftime("%Y-%m-%d %H:%M",
                                      time.localtime(os.path.getmtime(p)))
                shown, total = _filter_log(_read_end(p, size), keep, drop,
                                           skip_config, follow)
            except OSError as e:
                section(f"{title} log: {p}")
                add(f"(cannot read: {e.strerror or e})")
                continue
            n = f"{total} different matching lines"
            if total > REPORT_LOG_MAX:
                n += f", {REPORT_LOG_MAX} shown (update steps and errors first)"
            section(f"{title} log: {p} (changed {stamp}), {n}")
            for ln in shown:
                add(redact(ln))


def _web_state(d):
    """Is the button script in this web UI, and does the PWA know?"""
    index = os.path.join(d, "index.html")
    try:
        with open(index, encoding="utf-8", newline="") as f:
            html = f.read()
    except OSError:
        return "not installed"
    parts = ["button in index.html" if WEB_MARK in html
             else "button NOT in index.html"]
    try:
        with open(os.path.join(d, "zmod_update_all.js"), "rb") as f,                 open(WEB_JS, "rb") as g:
            same = f.read() == g.read()
        parts.append("script current" if same else "script OUTDATED")
    except OSError:
        parts.append("script MISSING")
    try:
        with open(os.path.join(d, "sw.js"), encoding="utf-8") as f:
            sw = f.read()
        rev = hashlib.md5(html.encode()).hexdigest()
        if "index.html" not in sw:
            parts.append("sw.js has no index.html entry")
        else:
            parts.append("sw.js revision matches" if rev in sw
                         else "sw.js revision STALE (browser may show the "
                              "old page)")
    except OSError:
        parts.append("no sw.js")
    return ", ".join(parts)


# Zmod's shell settings: which printer (AD5M=1, AD5X=1 or C5PRO=1) and the
# file holding the full Z-Mod version. Newer Zmod first.
ZMOD_SHELL = ("/usr/data/zmod/zmod/.shell/0.sh", "/opt/config/mod/.shell/0.sh")
# Klipper sections the plugin needs; without the resume one a queue stops
# at the first reboot.
NEEDED_SECTIONS = ("gcode_macro UPDATE_ALL", "gcode_macro _UPDATE_ALL_MSG",
                   "delayed_gcode _UPDATE_ALL_RESUME",
                   "gcode_shell_command zmod_update_all",
                   "gcode_shell_command zmod_update_all_resume")
DISK_PATHS = (("plugins + config", "/root/printer_data/config"),
              ("gcodes", "/root/printer_data/gcodes"),
              ("chroot /", "/"), ("/tmp", "/tmp"))
DISK_LOW = 100 * 1024 * 1024
# Before NTP the clock starts at this time (local) at every boot.
CLOCK_DEFAULT = time.mktime((2026, 1, 1, 0, 0, 0, 0, 0, -1))


def _printer_model():
    for path in ZMOD_SHELL:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read(4096)
        except OSError:
            continue
        models = re.findall(r"^(AD5M|AD5X|C5PRO|[A-Z0-9]{3,6})=1\s*$",
                            text, re.M)
        ver = re.search(r'^VER_FULL="?([^"\n]+)', text, re.M)
        version = ""
        if ver:
            try:
                with open(ver.group(1)) as f:
                    version = f.read().strip()
            except OSError:
                pass
        model = ", ".join(models) or "unknown"
        return model + (f", Z-Mod {version}" if version else "")
    return "unknown (Zmod's 0.sh not found)"


def _uptime():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _span(sec):
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m = sec // 60
    return (f"{d}d " if d else "") + f"{h}h {m:02d}m"


def _github_reachable():
    """DNS + TCP connect to github.com:443 in a thread (getaddrinfo has no
    timeout of its own)."""
    import socket
    import threading
    res = {}

    def probe():
        try:
            addr = socket.getaddrinfo("github.com", 443,
                                      type=socket.SOCK_STREAM)[0][4]
            res["dns"] = True
            with socket.create_connection(addr[:2], timeout=5):
                res["ok"] = True
        except Exception as e:
            res["err"] = f"{e.__class__.__name__}: {e}"

    t = threading.Thread(target=probe, daemon=True)
    t.start()
    t.join(8)
    if res.get("ok"):
        return True, "github.com reachable"
    if t.is_alive():
        return False, "github.com: no answer within 8 s"
    return False, ("github.com: " + ("DNS ok, connect failed: "
                                     if res.get("dns") else "")
                   + res.get("err", "?"))


def report():
    """Write REPORT_PATH and print a short summary for the console."""
    lines = []
    notes = []

    def add(text=""):
        lines.append(text)

    def section(title):
        add()
        add(f"== {title} ==")

    def ask(method, path, query=None):
        try:
            return request(method, path, query, timeout=5), None
        except Exception as e:
            return None, str(e) or e.__class__.__name__

    add("zmod_update_all support report")
    add(f"Written: {time.strftime('%Y-%m-%d %H:%M:%S %Z')} "
        "(the printer clock reads 2026-01-01 until NTP has synced)")
    add(f"Plugin: {_git('describe', '--tags', '--always', '--dirty')}"
        f" on branch {_git('rev-parse', '--abbrev-ref', 'HEAD')}")
    add(f"Last commit: {_git('log', '-1', '--format=%h %ci %s')}")
    status_lines = _git("status", "--porcelain")
    if status_lines and not status_lines.startswith("("):
        add("Local changes in the plugin folder:")
        for ln in status_lines.splitlines()[:20]:
            add("  " + ln)
    add(f"Python: {sys.version.split()[0]}")

    section("System")
    add(f"Printer: {_printer_model()}")
    up = _uptime()
    now = time.time()
    if up is not None:
        boot = now - up
        add(f"Up for {_span(up)}, since "
            f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(boot))}")
        if boot < CLOCK_DEFAULT + 600:
            add("Clock: NOT synced (still counting from 2026-01-01 since "
                "boot; log times of this boot are off)")
            notes.append("clock not synced (no network at boot?)")
        else:
            add("Clock: synced (times from before the sync in this boot's "
                "logs read 2026-01-01)")
    disks = {}   # one line per file system
    for label, path in DISK_PATHS:
        try:
            sv = os.statvfs(path)
            dev = os.stat(path).st_dev
        except OSError as e:
            add(f"Disk {label} ({path}): {e.strerror or e}")
            continue
        if dev in disks:
            disks[dev][0].append(label)
            continue
        disks[dev] = ([label], path, sv)
    for labels, path, sv in disks.values():
        free = sv.f_bavail * sv.f_frsize
        total = sv.f_blocks * sv.f_frsize
        add(f"Disk {', '.join(labels)}: {free / 1048576:.0f} MB free of "
            f"{total / 1048576:.0f} MB")
        if total and free < DISK_LOW:
            notes.append(f"low disk space ({', '.join(labels)})")
    ok, msg = _github_reachable()
    add(f"Network: {msg}")
    if not ok:
        notes.append("GitHub not reachable")

    section("Moonraker")
    info, err = ask("GET", "/server/info")
    if err:
        add(f"Not reachable: {err}")
        notes.append("Moonraker not reachable")
    else:
        add(f"Version: {info.get('moonraker_version')}, "
            f"Klippy: {info.get('klippy_state')}")
        comps = info.get("components") or []
        failed = info.get("failed_components") or []
        loaded = "zmod_update_all" in comps
        add(f"zmod_update_all component: "
            f"{'loaded' if loaded else 'NOT loaded'}"
            f"{' (FAILED to load)' if 'zmod_update_all' in failed else ''}")
        if failed:
            add(f"Failed components: {', '.join(failed)}")
        for w in (info.get("warnings") or [])[:20]:
            add(f"Warning: {redact(str(w))}")
        if not loaded:
            notes.append("Moonraker component not loaded (reboot after "
                         "install or update?)")
        cinfo, err = ask("GET", "/server/zmod_update_all/info")
        add(f"Component info: {cinfo if cinfo is not None else err}")
    try:
        with open(PLUGINS_CONF, encoding="utf-8") as f:
            inc = "zmod_update_all.moonraker.conf" in f.read()
    except OSError:
        inc = False
    add(f"Include in mod_data/plugins.moonraker.conf: "
        f"{'yes' if inc else 'NO'}")
    if not inc:
        notes.append("Moonraker include missing (run ENABLE_PLUGIN again)")

    section("Printer")
    res, err = ask("GET", "/printer/objects/query", {"print_stats": "state"})
    add(f"Print state: {res['status']['print_stats']['state'] if res else err}")
    # The whole config (some 300 KB) just for its section names: what
    # Klipper actually loaded of the plugin's cfg.
    try:
        res = request("GET", "/printer/objects/query",
                      {"configfile": "config"}, timeout=15)
        sections = res["status"]["configfile"]["config"]
    except Exception as e:
        add(f"Klipper config: not available ({e})")
    else:
        missing = [s for s in NEEDED_SECTIONS if s not in sections]
        if missing:
            add("Klipper is MISSING: " + ", ".join(missing))
            notes.append("Klipper did not load all of zmod_update_all.cfg "
                         "(plugin not enabled, or no restart since?)")
        else:
            add("Klipper loaded UPDATE_ALL, _UPDATE_ALL_MSG, "
                "_UPDATE_ALL_RESUME and both shell commands")
        sc = sections.get("gcode_shell_command zmod_update_all", {})
        if sc.get("command"):
            add(f"Shell command: {sc['command']}")

    section("Web UI button")
    for name, d in WEB_DIRS.items():
        state = _web_state(d)
        add(f"{name}: {state}")
        if "NOT" in state or "MISSING" in state:
            notes.append(f"button missing in {name}")

    section("Queue")
    q = load_queue()
    add(f"Saved queue: {json.dumps(q) if q else 'none'}")
    add(f"Running now: {'yes' if already_running() else 'no'}")
    for path in (DEFER_PATH, REBOOT_FLAG):
        if os.path.exists(path):
            add(f"{path} exists")

    section("Updates (as Moonraker last saw them)")
    st, err = ask("GET", "/machine/update/status")
    if err:
        add(f"Not available: {err}")
    else:
        add(f"Moonraker busy: {st.get('busy')}")
        pending = 0
        for name, i in sorted((st.get("version_info") or {}).items()):
            if not isinstance(i, dict):
                continue
            flags = [reason for key, bad, reason in PROBLEMS
                     if key in i and i[key] == bad]
            if name.lower() in SKIP:
                flags.append("not handled by UPDATE_ALL")
            elif has_update(i) and downgrade(i):
                flags.append("would downgrade, skipped")
            elif has_update(i):
                pending += 1
                flags.append("UPDATE")
                if plugin_reboots(name):
                    flags.append("update.sh reboots")
            behind = i.get("commits_behind_count")
            add(f"{name}: {i.get('configured_type')} "
                f"{i.get('version')} -> {i.get('remote_version')}"
                + (f", {behind} behind" if behind else "")
                + (f", channel {i['channel']}" if i.get("channel") else "")
                + (f" [{'; '.join(flags)}]" if flags else ""))
            if i.get("configured_type") == "git_repo" and i.get("remote_url"):
                add(f"    {i.get('remote_alias') or 'origin'} "
                    f"{redact(str(i['remote_url']))}, branch "
                    f"{i.get('branch')}")
            # Why Moonraker thinks a repo is invalid/dirty, and what git
            # said on the last failed command.
            for key in ("warnings", "anomalies"):
                for w in (i.get(key) or [])[:5]:
                    add(f"    {'warning' if key == 'warnings' else 'anomaly'}: "
                        f"{redact(str(w))[:300]}")
            for m in (i.get("git_messages") or [])[-5:]:
                add(f"    git: {redact(str(m))[:300]}")
        notes.append(f"{pending} update(s) pending" if pending else
                     "no updates pending (the button hides itself then)")

    section(f"Last {REPORT_LOG_LINES} log lines ({LOG_PATH})")
    for ln in _tail(LOG_PATH, REPORT_LOG_LINES):
        add(redact(ln.rstrip("\n")))

    # Lines from the other logs an update touches: errors, update steps,
    # restarts. Only matching lines, not whole logs.
    _log_sections(add, section)

    text = "\n".join(lines) + "\n"
    _write(REPORT_PATH, text)
    try:
        os.chmod(REPORT_PATH, 0o644)  # readable by the web UI's file list
    except OSError:
        pass
    print("Report saved to mod_data/log/zmod_update_all_report.txt in the "
          "config files. Download it there and send it in with a short "
          "note of what you expected.")
    if notes:
        print("Summary: " + "; ".join(notes) + ".")


# ---- process handling ---------------------------------------------------

def already_running():
    try:
        with open(LOCK_PATH) as f:
            pid = int(f.read().strip())
        # After a reboot the PID may belong to something else.
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"update_all.py" in f.read()
    except (OSError, ValueError):
        return False


def daemonize():
    """Fork into the background; the parent returns False and exits."""
    if os.fork() > 0:
        return False
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    sys.stdout = os.fdopen(1, "w", buffering=1)
    sys.stderr = sys.stdout
    with open(LOCK_PATH, "w") as f:
        f.write(str(os.getpid()))
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="list available updates without installing")
    parser.add_argument("--no-reboot", action="store_true",
                        help="do not reboot after updating")
    parser.add_argument("--resume", action="store_true",
                        help="carry on with a saved queue (run at boot)")
    parser.add_argument("--cancel", action="store_true",
                        help="drop a saved queue")
    parser.add_argument("--inject", action="store_true",
                        help="add the Update all button to Mainsail/Fluidd")
    parser.add_argument("--uninject", action="store_true",
                        help="remove the Update all button again")
    parser.add_argument("--report", action="store_true",
                        help="write a support report next to the log")
    parser.add_argument("--foreground", action="store_true",
                        help="run in this process (for testing over SSH)")
    args = parser.parse_args()

    if args.cancel:
        had = load_queue() is not None
        drop_queue()
        print("UPDATE_ALL queue dropped." if had else "No queue to drop.")
        return
    if args.report:
        report()
        return
    if args.inject or args.uninject:
        inject_web(remove=args.uninject)
        return
    if args.resume:
        # Every boot: put the button back if a web UI update removed it.
        inject_web()
        if load_queue() is None:
            return  # the usual boot: nothing queued, stay quiet
    if already_running():
        print("UPDATE_ALL is already running, see " + LOG_PATH)
        return
    if not args.foreground:
        if not daemonize():
            if not args.resume:
                print("UPDATE_ALL started, progress follows in the console.")
            return
    try:
        if args.resume:
            resume()
        else:
            start(args.check, not args.no_reboot)
    except Exception as e:
        log(traceback.format_exc())
        say(f"Stopped by an error: {e}", complete=True)
        drop_queue()
    finally:
        if not args.foreground:
            try:
                os.remove(LOCK_PATH)
            except OSError:
                pass


if __name__ == "__main__":
    main()
