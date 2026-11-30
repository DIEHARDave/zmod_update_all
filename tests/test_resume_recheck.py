#!/usr/bin/env python3
"""Resume after a reboot where Moonraker's boot refresh ran before DNS
worked: Z-Mod reads invalid with version '?'. AD5X-1, 2026-11-30: the
queue dropped Z-Mod silently and said Done. Now it re-refreshes the item
and carries on, or reports it as failed.
Run: python3 tests/test_resume_recheck.py"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
spec = importlib.util.spec_from_file_location(
    "update_all", os.path.join(ROOT, "update_all.py"))
ua = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ua)

GOOD_MOON = {"configured_type": "git_repo", "version": "0.10.1-33",
             "remote_version": "0.10.1-33", "commits_behind_count": 0,
             "is_valid": True}
BAD_ZMOD = {"configured_type": "git_repo", "version": "?",
            "remote_version": "?", "commits_behind_count": 0,
            "is_valid": False}
GOOD_ZMOD = {"configured_type": "git_repo", "version": "1.7.6-121",
             "remote_version": "1.7.7-4", "commits_behind_count": 23,
             "is_valid": True}


def run(zmod_fixes_after):
    """zmod_fixes_after: per-item refreshes of Z-Mod until it reads valid
    (None: never)."""
    state = {"Z-Mod": dict(BAD_ZMOD), "moon": dict(GOOD_MOON)}
    calls = {"zmod_refresh": 0, "upgraded": []}
    said, queue = [], {}

    def request(method, path, query=None, body=None, timeout=30):
        if path == "/machine/update/refresh":
            if query and query.get("name") == "Z-Mod":
                calls["zmod_refresh"] += 1
                if (zmod_fixes_after is not None
                        and calls["zmod_refresh"] >= zmod_fixes_after):
                    state["Z-Mod"] = dict(GOOD_ZMOD)
            return {}
        if path == "/machine/update/upgrade":
            calls["upgraded"].append(query["name"])
            raise SystemExit("rebooting")  # Z-Mod reboots the printer
        if path == "/machine/update/status":
            return {"busy": False, "version_info": state}
        raise AssertionError(path)

    ua.request = request
    ua.status = lambda: {k: dict(v) for k, v in state.items()}
    ua.wait_ready = lambda limit=300: True
    ua.wait_network = lambda limit=300: True
    ua.is_printing = lambda: False
    ua.say = lambda text, complete=False: said.append(text)
    ua.log = lambda text: None
    ua.time.sleep = lambda s: None
    ua.load_queue = lambda: queue.get("q")
    ua.save_queue = lambda q: queue.__setitem__("q", q)
    ua.drop_queue = lambda: queue.pop("q", None)
    queue["q"] = {"started": 0, "reboot": True, "todo": ["moon", "Z-Mod"],
                  "done": ["helixscreen", "ff_nfc", "klippy"], "failed": [],
                  "attempted": "moon", "attempts": {"moon": 1},
                  "need_reboot": False, "resumes": 1}
    try:
        ua.resume()
    except SystemExit:
        pass
    return calls, said, queue.get("q")


fails = 0


def check(cond, text):
    global fails
    print(("ok   " if cond else "FAIL ") + text)
    fails += not cond


calls, said, q = run(zmod_fixes_after=1)
check(calls["upgraded"] == ["Z-Mod"], "Z-Mod upgraded after recheck")
check("moon updated." in said, "moon reported updated")
check(not any(s.startswith("Done") for s in said), "no early Done")

calls, said, q = run(zmod_fixes_after=None)
check(calls["upgraded"] == [], "invalid Z-Mod not upgraded")
check(calls["zmod_refresh"] == 3, "three per-item refreshes")
done = [s for s in said if s.startswith("Done")]
check(done and "Failed: Z-Mod" in done[0], "Done lists Z-Mod as failed")
check(any("could not check" in s for s in said), "console says why")

sys.exit(1 if fails else 0)
