# zmod_update_all

> [!WARNING]
> **!!EXPERIMENTAL!! Use caution!** This plugin updates Z-Mod, Klipper,
> Moonraker and every plugin, and reboots the printer on its own, possibly
> more than once. It has only been tested on a few printers. Never run it
> while printing, keep a backup of your config, and be ready to power-cycle
> the printer if it does not come back.

An update queue for **Zmod** printers (Flashforge AD5X, Creator 5, AD5M).
One macro installs every available update and reboots as few times as
possible. You no longer click Update on each item and reboot after every one.

```
UPDATE_ALL            check, install every update, reboot when needed
UPDATE_ALL CHECK=1    only list the available updates
UPDATE_ALL REBOOT=0   plugins only, reboot yourself later
UPDATE_ALL CANCEL=1   drop a queue that is waiting for a reboot
UPDATE_ALL REPORT=1   write a support report (see Reporting a problem)
```

Progress appears in the console (Fluidd, Mainsail, HelixScreen):

```
UPDATE_ALL: Checking for updates...
UPDATE_ALL: 4 update(s): fluidd v1.37.17 -> v1.37.18, ff_nfc v0.2.5 -> v0.2.6, moon 0.10.1-18 -> 0.10.1-19, Z-Mod 1.7.6-46 -> 1.7.6-55
UPDATE_ALL: moon, Z-Mod each reboot the printer by themselves. The queue carries on after each reboot.
UPDATE_ALL: Updating fluidd...
UPDATE_ALL: Updating ff_nfc...
UPDATE_ALL: Updating moon. The printer reboots afterwards and UPDATE_ALL carries on by itself.
   (reboot)
UPDATE_ALL: moon updated.
UPDATE_ALL: Resuming after the reboot, 1 left: Z-Mod
UPDATE_ALL: Updating Z-Mod. The printer reboots afterwards and UPDATE_ALL carries on by itself.
   (reboot)
UPDATE_ALL: Z-Mod updated.
UPDATE_ALL: Done. Updated 4: fluidd, ff_nfc, moon, Z-Mod.
```

## The Update all button

Zmod's Mainsail and Fluidd forks dropped their **UPDATE ALL COMPONENTS**
button. This plugin puts it back, in Mainsail's Update Manager panel and
next to **Check for updates** in Fluidd's Software Updates, and runs it
through the same queue as `UPDATE_ALL`:

![Mainsail Update Manager with the UPDATE ALL COMPONENTS button](docs/mainsail-update-all.png)

![Fluidd Software Updates with the UPDATE ALL COMPONENTS button](docs/fluidd-update-all.png)

The button shows how many updates the queue would install and hides when
there are none. It skips System/OS packages and broken repos, updates
plugins first, and resumes after each reboot. Progress shows in the console;
Mainsail also opens its update dialog. Fluidd has no such dialog, so the
button switches Fluidd to the Console page once the run starts.

How it works, without changing any Zmod file:

- `update_all.py --inject` adds `web/zmod_update_all.js` to Mainsail's and
  Fluidd's `index.html` (and updates the page's revision in their service
  worker, so browsers do not keep the old cached page). A Mainsail or
  Fluidd update replaces those files, so the button is added again at
  every boot and right after each Mainsail/Fluidd update.
- The Moonraker component `moonraker/zmod_update_all.py` points
  Moonraker's full-update request (`machine.update.full`, and
  `machine.update.upgrade` without a name) at `update_all.py`. Stock
  Moonraker would run every updater in a row: it tries the OS packages,
  stops at the first repo with local changes, and is cut off when Zmod
  reboots after Z-Mod.

`install.sh` (run by `ENABLE_PLUGIN`) links the component into Moonraker's
components, includes `zmod_update_all.moonraker.conf` from
`mod_data/plugins.moonraker.conf`, adds the button and reboots once.
`DISABLE_PLUGIN` removes all of it and restores the web UI files.

## How many reboots

Zmod's Moonraker reboots the printer by itself straight after it updates
**Z-Mod**, **klippy** (Klipper) or **moon** (Moonraker). Some plugins ask
for a reboot from their own `update.sh` too (for example `recommend`, when
it applies new fixes). While the queue updates such a plugin, its
`update.sh` runs with that reboot held back: the request goes to a flag
file instead of `/tmp/printer` (or instead of `reboot` / `systemctl
reboot`), and the queue's own reboot at the end covers it. The script on
disk is not changed, so the repo stays clean. A plugin you update by hand
still reboots as before. Other plugins and the web UIs do not reboot.

| Updates waiting | Reboots |
|---|---|
| plugins only | 1, at the end |
| plugins + Z-Mod | 1 (the Z-Mod reboot also loads the plugins) |
| plugins + klippy + moon + Z-Mod | 3 |
| a rebooting plugin (recommend) + Z-Mod | 1 |

Holding the plugin reboot back needs the Moonraker part of this plugin
(loaded after the first Moonraker restart following install). Without it,
those plugins go last, as in step 4 below, and can cost one reboot each.

You start it once; the reboots and the resume after each are automatic.

## What it does

1. Refuses to start while a print is running or while Moonraker is already
   updating something.
2. Asks Moonraker to check every update source (the same as **Refresh**).
3. Updates the plugins and web UIs first, one at a time, through Moonraker's
   normal update path. Plugin `update.sh` scripts still run, with any
   reboot they ask for held back until the end of the queue.
4. Then (only without the Moonraker part) the plugins whose `update.sh`
   can ask for a reboot (it writes `REBOOT` to `/tmp/printer` or calls
   `reboot`), then klippy, moon and
   Z-Mod, in that order, one at a time with a pause after each, so no
   update starts while a reboot is on its way.
5. The queue is saved to `/root/.zmod_update_all.json` in the chroot before
   every item. After any reboot, `_UPDATE_ALL_RESUME` (a `delayed_gcode` at
   Klipper start) waits for Moonraker and Klipper, checks the item really
   updated, and carries on.
6. Skips items it cannot update safely (local changes, an invalid or corrupt
   repo, a detached HEAD) and says why. Fix those from the update panel
   (Recover), then run `UPDATE_ALL` again. It also skips a web UI or screen
   whose offered version is older than the installed one: Moonraker offers
   the newest release by date, so a fix release on an older line (for
   example HelixScreen v1.0.11 after v1.1.0-rc.4) shows up as an update.
   The button does not count those either. Install a downgrade by hand from
   the update panel if you really want it.
7. Keeps going if one item fails, and lists the failures at the end. An item
   that is still out of date after a reboot is tried once more (the reboot
   may have come from something else); after that it is left out, so a bad
   update cannot cause a reboot loop.
8. Stops if a print starts. After a reboot it waits until Moonraker's own
   startup refresh is done before checking versions. A queue is resumed
   at most 6 times, then dropped.
9. Reboots once with Zmod's `REBOOT` macro at the end, only if something was
   updated since the last reboot.

The work runs in the background inside Zmod's chroot, so Klipper stays
responsive. Full log: `mod_data/log/zmod_update_all.log` in the printer's config
folder (Fluidd/Mainsail show it), kept across the reboots.

## Reporting a problem

If the updater or the button does not do what you expected, run this in
the console:

```
UPDATE_ALL REPORT=1
```

It saves `mod_data/log/zmod_update_all_report.txt` in the config files
(Mainsail: Machine, Fluidd: Configuration; open `mod_data`, then `log`).
Download that file and attach it to a
[GitHub issue](https://github.com/DIEHARDave/zmod_update_all/issues).
Run it soon after the problem: it reads the current and the previous log
of each kind, so a run from days ago may be gone. In the issue, also say:

- what you did and roughly when ("pressed Update all in Fluidd at 3:20 pm"),
  so the times can be matched to the logs
- what you expected and what happened instead
- whether you rebooted or switched the printer off during the run
- for button problems: Mainsail or Fluidd, which browser, and a screenshot
  (what happens in the browser never reaches the printer's logs)

The report holds the plugin version, the printer model and Z-Mod version,
uptime and whether the clock has synced (the printer starts at 2026-01-01
until it has network), free disk space, whether GitHub can be reached,
whether the Moonraker part is loaded, whether Klipper loaded the plugin's
macros (without `_UPDATE_ALL_RESUME` a queue stops at the first reboot),
whether the button is in Mainsail and Fluidd, any saved queue, every update
source with its versions, remote, branch and the warnings Moonraker gives
for it (why a repo counts as invalid or dirty), and the last 200 lines of
the plugin's log. After
that come the lines from the other logs an update touches, from this boot
and the one before (a run can span a reboot):

- the console (`mod_data/log/console.log`)
- Moonraker (`logs/moonraker.log`), with the traceback of each error
- Klipper (`logs/printer.log`), without its config dump
- Zmod (`mod_data/log/zmod.log`)

Only matching lines go in (errors, update steps, restarts, UPDATE_ALL
messages), not whole logs, and a line that repeats is shown once with a
count. Logins and tokens in URLs, webhook URLs and bot tokens are replaced
with `***`. Log lines can still show the printer's hostname, local IP
addresses or file names. It is a plain text file, so read it before
sending it.

Common answers:

- **No button**: it hides itself when there is nothing to update. After
  installing or updating the plugin, it appears after the next reboot. If
  it still does not show, reload the page with Ctrl+Shift+R (the browser
  may keep the old cached page).
- **`ld.so: object ... libts.so ... cannot be preloaded`**: older versions
  printed this harmless warning in the console as an ERROR line. v0.3.1 and
  later no longer show it.

## Install

Add this to `mod_data/user.moonraker.conf`:

```ini
[update_manager zmod_update_all]
type: git_repo
channel: stable
path: /root/printer_data/config/mod_data/plugins/zmod_update_all
origin: https://github.com/DIEHARDave/zmod_update_all.git
is_system_service: False
primary_branch: main
```

Then run `ENABLE_PLUGIN name=zmod_update_all` in the console.

## Uninstall

`DISABLE_PLUGIN name=zmod_update_all`, then remove the section from
`user.moonraker.conf`.

## Testing over SSH

```sh
chroot /usr/data/.mod/.zmod python3 \
    /root/printer_data/config/mod_data/plugins/zmod_update_all/update_all.py \
    --check --foreground
```

## License

GPLv3. See [LICENSE](LICENSE).
