# The scheduled Mapillary discovery scan, on a Windows desktop (issue #383)

A daily Windows task that scans the US and Europe frames for fresh 360° Mapillary capture outside the catalog, each every 28 days, and opens a page listing the places it had not listed before.
It can also store each round in a private GitHub repository.
It registers, enables and collects nothing.
Task Scheduler starts it and the scan runs under Linux Python in WSL 2, never on a collection host (the script refuses one); why is in [`../../docs/provider-access.md`](../../docs/provider-access.md), "The scheduled discovery scan runs from a desktop".
What its report and its failure notice mean is in [`../../docs/operations.md`](../../docs/operations.md), "The scheduled Mapillary discovery scan".

**Nothing here has run on Windows.**
The Python and the shell script are tested on Linux and a Mac.
`scan.ps1` and `register.ps1` are tested only in PowerShell on CI's Linux machines, with stand-ins for WSL, the notice, the browser and Task Scheduler.
Of `notice.ps1`, only the message box branch has run there; the notification itself never has, nor either path from Windows to WSL's files.
The first-run check below is what tests the rest, and it sends Mapillary nothing.

| File here | Where it runs | What it is |
|---|---|---|
| `register.ps1` | Windows, once | Copies the next two to `%LOCALAPPDATA%\streetscape-discovery` and registers the daily task |
| `scan.ps1` | Windows, daily | Starts WSL and the scan, waits, opens a new report, and announces any failure |
| `notice.ps1` | Windows | Shows one notification |
| `scan.sh` | WSL | Runs the scan with its locks and its log in the state directory |

Everything the job keeps is in one directory on WSL's own disk, outside the checkout, so cleaning the checkout cannot delete its history; the layout is in the docstring of `scripts/mapillary_discovery_scheduled.py`.

## Before installing

Read Mapillary's [API documentation](https://www.mapillary.com/developer/api-documentation) and the [forum](https://forum.mapillary.com/latest) again that day, and note the date in `docs/provider-access.md`.
Starting the job is a change in how we call the provider.

## Install

**1. In the WSL distribution** (Ubuntu), as the user who will own the job.
It needs Python 3.11 or later with `venv` (Ubuntu 24.04 has 3.12; `sudo apt install python3-venv unzip` for the rest).

```bash
STATE="$HOME/streetscape-discovery"
mkdir -p "$STATE"

# first of all: nothing can be requested until this is removed, below
echo "first-run check" > "$STATE/STOPPED"

# the code: a clone of its own, pinned to a commit of main, with its own Python
git clone https://github.com/jonfroehlich/streetscape-tracker.git "$STATE/checkout"
git -C "$STATE/checkout" checkout --detach origin/main
python3 -m venv "$STATE/checkout/.venv"
"$STATE/checkout/.venv/bin/pip" install -r "$STATE/checkout/requirements.lock"
cp "$STATE/checkout/deploy/windows/scan.sh" "$STATE/scan.sh"

# GeoNames cities500 (13.9 MB zipped); the job never downloads it
curl -fsS -o "$STATE/cities500.zip" https://download.geonames.org/export/dump/cities500.zip
unzip -o "$STATE/cities500.zip" cities500.txt -d "$STATE"

# the starting history: the last list of each frame
mkdir -p "$STATE/history/us/2026-12-16" "$STATE/history/europe/2026-11-25"
cp "$STATE/checkout/docs/experiments/mapillary-discovery-round3_us_ranked.csv" "$STATE/history/us/2026-12-16/places_ranked.csv"
cp "$STATE/checkout/docs/experiments/mapillary-europe-screen_ranked.csv" "$STATE/history/europe/2026-11-25/places_ranked.csv"

# the US list's metrics too, which makes the first run write a page for it
cp "$STATE/checkout/docs/experiments/mapillary-discovery-round3_us_metrics.json" "$STATE/history/us/2026-12-16/metrics.json"
```

**2. What comes from the machine that made the earlier scans.**
The two starting lists are committed, so the clone brings them.
Two things are not in the repository:

- **The token**, and only the discovery app's, so production's can never be used.
  Copy its value from that machine's `.env` through a password manager, never a chat or an email, and paste it here; it is not shown and does not reach the shell's history.

  ```bash
  read -rsp "MAPILLARY_DISCOVERY_ACCESS_TOKEN: " T && (umask 077; printf 'MAPILLARY_DISCOVERY_ACCESS_TOKEN=%s\n' "$T" > "$STATE/checkout/.env"); unset T
  ```

- **Uploader names already looked up** (optional): the newest `creators.json` under that machine's `experiments/mapillary-discovery-*/`.
  Without it the first scans look the names up again, at most 100 a scan.
  Move it by any file transfer and put it at `$STATE/creators.json`; from Windows that directory is `\\wsl.localhost\Ubuntu\home\<user>\streetscape-discovery`.

If the job ever ran elsewhere, stop it there first, and copy that `history/` whole.

**3. In Windows PowerShell**, as the same Windows user, not as administrator unless Windows refuses to register the task.
`wsl -l -v` gives the distribution's name and must say version 2.

```powershell
$Distro = 'Ubuntu'
$State = wsl.exe -d $Distro --exec sh -c 'echo $HOME/streetscape-discovery'
powershell.exe -ExecutionPolicy Bypass -File "\\wsl.localhost\$Distro$($State.Replace('/', '\'))\checkout\deploy\windows\register.ps1" -Distro $Distro -State $State
```

If Windows does not find that path, write `\\wsl$` for `\\wsl.localhost` in it; `scan.ps1` tries both.

**4. Storing the reports on GitHub** (optional; until it is done, reports stay on this machine).
Each finished round goes to `reports/mapillary-discovery/<date>-<frame>/` in a private repository: `report.md`, which GitHub renders, the list, the comparison and the metrics, and never tiles, request logs or the token.
The kept lists already in `history/` go too, so **the history, which cannot be made again, gets a second copy**.

First, on GitHub, create the private repository, named after this one with `-private`, with a README so that it has a first commit.
Then, in WSL, make a key that can reach that repository and nothing else:

```bash
OWNER=...    # the account that holds the private repository
KEY="$HOME/.ssh/streetscape-reports"
ssh-keygen -t ed25519 -N "" -C "discovery reports" -f "$KEY"
cat "$KEY.pub"
```

Add the printed line in that repository's Settings > Deploy keys > Add deploy key, with **Allow write access** ticked.
A [deploy key](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys) "only grant[s] access to a single repository"; the private half stays in `~/.ssh` and goes in no repository.

```bash
# it asks once about github.com's key: compare it with
# https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
GIT_SSH_COMMAND="ssh -i '$KEY' -o IdentitiesOnly=yes" git clone "git@github.com:$OWNER/streetscape-tracker-private.git" "$STATE/private"
git -C "$STATE/private" config core.sshCommand "ssh -i '$KEY' -o IdentitiesOnly=yes -o BatchMode=yes"

echo "$STATE/private" > "$STATE/reports-clone"    # the setting; delete this file to stop storing
```

- **Before each push the job asks GitHub, with no credential, whether the repository can be seen.**
  GitHub [answers 404](https://docs.github.com/en/rest/using-the-rest-api/troubleshooting-the-rest-api) for a private one, and the pull just before the push shows that it exists.
  Any other answer, or no answer, and nothing is pushed.
  This cannot help if the repository is made public later: what is already there becomes public with it.
- **A failure here never costs a scan.**
  It is announced as "not stored on GitHub", touches neither `STOPPED` nor the attempts, and is tried again every day from the kept files, with no request to Mapillary.
- The job never force-pushes; commits made by others are merged.
  A stored file that someone edits or deletes in the repository is put back from `history/`.
- It commits only the files it writes, and pushes nothing while the clone holds an unpushed commit it did not make.
  Best keep that clone for the job alone.

## First-run check: no request to Mapillary

`STOPPED` is still in place, so the scan stops before its first download, and says so by failing.
The published files are not fetched either.

1. `Start-ScheduledTask streetscape-mapillary-discovery`.
   Within a minute or so, **a page opens**, "Mapillary discovery scan: us, 2026-12-16" (its 95 places all read as new, having nothing earlier to be compared with), and **a notification says "Scan failed, exit 1"**.
   That is the whole path working: the task, WSL, Python, the exit code back through WSL, the page and the notice.
   `$STATE/scan.log` must end with `stopped, and nothing requested`.
2. `(Get-ScheduledTaskInfo streetscape-mapillary-discovery).LastTaskResult` is 1.
3. A WSL that will not start is announced too:
   `powershell.exe -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\streetscape-discovery\scan.ps1" -Distro none -State /none` shows "WSL did not start".
4. If step 4 of the install was done, the private repository now holds `reports/mapillary-discovery/2026-12-16-us/` and `2026-11-25-europe/`, and `scan.log` says `stored on GitHub`.
   Open the first one's `report.md` there and see that its tables render.
   That report, and its `comparison.csv`, call every place new for the reason in step 1; they are this check's, not a finding.
5. Watch for a console window in step 1.
   A flash is expected; one that stays open is covered under "What Windows does", below.

If the page or the notice is missing, leave `STOPPED` where it is, and look at `scan.log`, at `wsl-output.txt` and `wsl-errors.txt` in `%LOCALAPPDATA%\streetscape-discovery`, and at Settings > System > Notifications, where Do not disturb hides it.

**Then allow the first scan**, in WSL:

```bash
rm "$STATE/STOPPED"
```

**The next run is a real scan if a frame is due**, and Europe is from 2026-12-23: 104 tiles and at most 100 name lookups.
Start it by hand with `Start-ScheduledTask`, while you are there to watch `tail -f "$STATE/scan.log"`.
The US frame follows on 2027-01-13.

## What Windows does, and where it says so

| Question | Setting | Source |
|---|---|---|
| A start missed while the machine was off or asleep | `StartWhenAvailable`: runs late, by default after 10 minutes. Microsoft's page limits the setting to some kinds of trigger and does not name a daily one, so it may do nothing; then the next day's run does the work, since the script decides what is due | [StartWhenAvailable](https://learn.microsoft.com/en-us/windows/win32/taskschd/tasksettings-startwhenavailable) |
| Waking the machine | Not set, so it does not. After such a wake Windows may sleep again once a 2-minute timer runs out, which is mid-scan | [WakeToRun](https://learn.microsoft.com/en-us/windows/win32/taskschd/tasksettings-waketorun), [System wake-up events](https://learn.microsoft.com/en-us/windows/win32/power/system-wake-up-events) |
| Two at once | `IgnoreNew`: the second start is dropped. The script's own lock holds too. Anything that holds up a run therefore holds up the days after it, so a notice that nobody answers is closed after an hour | [New-ScheduledTaskSettingsSet](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset) |
| A time limit | `PT0S`, none; the default stops a task after 72 hours. A scan still running after 3 hours is announced then and every day after, not stopped | [ExecutionTimeLimit](https://learn.microsoft.com/en-us/windows/win32/taskschd/tasksettings-executiontimelimit) |
| Logged on or not | Only while the user is logged on (a locked screen is fine). **After a restart, Windows Update's included, nothing runs until someone signs in, and nothing says so.** A visible notice needs it: the alternative that stores no password runs on a desktop nobody sees, with no network access. WSL needs that user's account, because distributions belong to a user, but nothing found says it needs a desktop | [LogonType](https://learn.microsoft.com/en-us/windows/win32/taskschd/principal-logontype) |
| A console window | Task Scheduler starts `powershell.exe`, a console program, so a window can flash before `-WindowStyle Hidden` applies. Where Windows Terminal is the default terminal, it has been reported to stay open for the whole run. **Closing it ends the scan**, which costs one of its three attempts. If it stays, set Windows Terminal > Settings > Startup > Default terminal application to Windows Console Host | [-WindowStyle](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_powershell_exe), [terminal#12464](https://github.com/microsoft/terminal/issues/12464), [Default terminal](https://learn.microsoft.com/en-us/windows/terminal/install#set-your-default-terminal-application) |
| WSL's files seen from Windows | `\\wsl.localhost\<distribution>`, or `\\wsl$\<distribution>`: Microsoft's pages use both. `scan.ps1` takes the first that shows the state directory, and if neither does it announces that and does not scan | [Advanced settings](https://learn.microsoft.com/en-us/windows/wsl/wsl-config#example-wslconf-file), [Working across file systems](https://learn.microsoft.com/en-us/windows/wsl/filesystems) |
| Exit codes | `wsl.exe` returns the Linux command's own, and -1 when WSL itself fails. Read in WSL's source; its documentation does not say | [`WslClient.cpp`, 3.0.5](https://github.com/microsoft/WSL/blob/3.0.5/src/windows/common/WslClient.cpp) |
| WSL staying up for a scan | A distribution is stopped 15 s after it goes idle, and it is not idle while the `wsl.exe` that started the scan is running. `scan.ps1` keeps that process until the scan ends. Idle is defined only in the source | [`instanceIdleTimeout`](https://learn.microsoft.com/en-us/windows/wsl/wsl-config#general-wsl-settings), [`Lifetime.cpp`, 3.0.5](https://github.com/microsoft/WSL/blob/3.0.5/src/windows/service/exe/Lifetime.cpp) |
| The notice | A desktop program's notification needs an app identity with a Start menu shortcut; `notice.ps1` uses Windows PowerShell's | [CreateToastNotifier](https://learn.microsoft.com/en-us/uwp/api/windows.ui.notifications.toastnotificationmanager.createtoastnotifier) |

That idle stop is also why the daily start is a Windows task and not cron inside WSL: a stopped distribution runs no cron.
A log-off, a shutdown, `wsl --shutdown` or a WSL update during a scan ends it, and so may a sleep; each costs one attempt, and one or two need nothing done.

## Operating it

- **Pause:** `Disable-ScheduledTask streetscape-mapillary-discovery`, and `Enable-ScheduledTask` to resume.
- **Move to newer code**, in WSL: `git -C "$STATE/checkout" fetch origin && git -C "$STATE/checkout" checkout --detach origin/main`, run the `pip install` line again and copy `scan.sh` again.
  If a `.ps1` changed, run `register.ps1` again.
- **Change what it does:** the cadence, the overdue age, the frames, the 5 km and the lookup cap are constants at the top of the script; the time of day is in `register.ps1`.
- **Another scan by hand on this machine** must share the job's locks: `export STREETSCAPE_LOCK_DIR="$STATE/locks"` first.
- **Without the private repository, back up `$STATE/history` now and then.**
  It then exists only on this distribution's disk, and [`wsl --unregister`](https://learn.microsoft.com/en-us/windows/wsl/basic-commands#unregister-or-uninstall-a-linux-distribution), or resetting or uninstalling Ubuntu, permanently deletes that disk.

## Remove it

In Windows PowerShell:

```powershell
Unregister-ScheduledTask streetscape-mapillary-discovery
Get-ChildItem "$env:LOCALAPPDATA\streetscape-discovery"    # scan.ps1, notice.ps1 and two wsl-*.txt; delete them by hand
```

Then in WSL, only the checkout, which holds the copy of the token:

```bash
STATE="$HOME/streetscape-discovery"

# look before removing anything: the first should list only .env, .venv and __pycache__
git -C "$STATE/checkout" status --short --ignored
ls "$STATE" "$STATE"/history/*/*

# rm does not follow links, and --one-file-system keeps it off /mnt and any other mount;
# -f only because git's files are read-only and each would be asked about
rm -rf --one-file-system "$STATE/checkout"
```

If reports were stored on GitHub, also delete the deploy key in that repository's settings and `~/.ssh/streetscape-reports*` here.
What is left in `$STATE` is `cities500`, the uploader names, the log, the clone in `private/` and `history/`.
**The history is the only record of what each scan listed, and it cannot be made again**, because Mapillary's tiles change: keep it, or copy it somewhere and compare the copy before deleting the directory by hand.
