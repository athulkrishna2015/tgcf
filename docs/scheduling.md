# Scheduled Execution

## Running on GitHub Actions

`tgcf past` can run on a schedule on GitHub Actions. This repository holds
source code only — no workflow and no `tgcf.config.json` are committed here.

### Why the config cannot live in this repository

`tgcf` records which messages it has already forwarded as an integer offset in
its config, and advances it after each run. The workflow has to commit that
offset back, so the config must live somewhere the job can write to. Two
approaches that do not work:

- **A `TGCF_CONFIG_JSON` secret.** The job rewrites `tgcf.config.json` from the
  static secret at the start of every run, discarding the offset the previous run
  just advanced. Every run restarts from the same point and re-posts everything
  since. This cannot work no matter how the secret is handled.
- **The config committed to this repository.** It works, but puts a commit from
  `github-actions[bot]` on `main` every day, forever, and publishes your
  source/destination channel list.

The usual fix is a **separate runner repository** holding the workflow and the
config. Each run checks this repository out into a working directory, copies the
config in, runs `tgcf past`, then copies the config back and commits the advanced
offsets. Source changes here take effect on the next run with no sync step.

This setup uses that runner repository **public** so Actions minutes are free
and unlimited. The tradeoff is that `tgcf.config.json` and its history are public
too: they list the forwarding rules, including channel names and IDs. The
workflow strips `login.phone_no` and `login.USERNAME` before each commit, and
`tgcf` does not use those fields for forwarding, but channel IDs/names remain by
necessity. Older commits may still contain the previously committed login
metadata. Credentials belong in repository secrets rather than the config file:
`write_config_to_file()` excludes `API_ID`, `API_HASH`, and session keys, but it
does not remove `phone_no`/`USERNAME`; the workflow's commit step does.

If that exposure is unacceptable, keep the state in a private companion repo and
use a public workflow repo (for free minutes), or make the runner private and
accept the private-repo quota.

### Runner visibility and quota

GitHub-hosted runners are free and unlimited on **public** repositories, which
is why this runner repo is public. A **private** repo draws on your plan's
allowance — 2,000 minutes/month on GitHub Free — and exceeding it with no
payment method on file **blocks Actions entirely** rather than billing you, so
forwarding stops silently. If you make the runner private, run it no more often
than the quota allows or add a payment method with a hard budget. Overage is
cheap at $0.006 per Linux minute.

This workflow runs four times a day, so even a private repo would use only a
small fraction of the allowance. The reason it is public here is to avoid the
quota risk entirely.

The workflow sets a 6-hour (`360 minute`) job timeout, the GitHub-hosted
maximum. The old 50-minute cap was removed because it cancelled runs during
3317-second and 3383-second (~55 minute) Telegram flood waits before the
retry and offset commit. A flood wait longer than 6 hours would still be
stopped on hosted runners, but offsets are committed every 10 minutes
during the run and again at exit (the commit step runs regardless, `if:
always()`), and the next run resumes from there. A self-hosted runner could raise the limit if needed.

Telegram supports only about 10M messages per channel. If a forwarded
destination message ID exceeds 10,000,000, `tgcf` logs a warning once per
destination/run: the oldest messages in that destination may drop out of
reachable history and be lost permanently, so rotate to a new destination
channel. Only destinations are checked — sources are not under our control.
Current destination IDs are far below this.

### Configuration
Add these **Secrets** to the runner repository (not to this one):

- `API_ID`: Your Telegram API ID.
- `API_HASH`: Your Telegram API Hash.
- `SESSION_STRING`: Your primary user session string.
- `SESSION_STRING_2`, `SESSION_STRING_3`: Alternate accounts.

`SESSION_STRING_2` and `_3` are not optional. `tgcf` rotates across accounts when
it hits a flood wait; without them it degrades to a single account. Note that
channel access is per-account — a channel invisible to your primary session may
still resolve through a secondary one.

The committed config may still contain `login.user_type` (needed to choose user
vs bot) and empty secret fields; the workflow supplies credentials from secrets
and strips `login.phone_no`/`login.USERNAME` before committing.

### GitHub schedule and manual runs

The workflow is scheduled four times daily at `17 1,7,13,21 * * *` UTC —
01:17, 07:17, 13:17 and 21:17 UTC / 06:47, 12:47, 18:47 and 02:47 IST —
deliberately off the top of the hour. It also supports `workflow_dispatch`.

Trigger it manually:

```bash
gh workflow run run.yml --repo jifofe6294/tgcf-runner
gh run list --repo jifofe6294/tgcf-runner -L 5
gh run view <id> --repo jifofe6294/tgcf-runner --log-failed
```

With four runs per day, worst-case delivery lag is about 6 hours. If a run
fails, trigger the next one manually rather than waiting.

### Do not run cron at the same time
The cron setup below and the Actions workflow both advance the same offsets in
`tgcf.config.json`, independently. Running both will double-post messages or
leave gaps. The local crontab is currently **disabled** (entries prefixed
`DISABLED-GHA`); leave it disabled while the four-times-daily GitHub run is active. If you
enable local cron, disable the workflow instead, or vice versa.

### Note on Persistence
An earlier setup kept the config in this repository as a `TGCF_CONFIG_JSON`
secret. That does not work: the workflow overwrote `tgcf.config.json` from the
static secret at the start of every run, discarding the offsets it had just
advanced, so each run re-posted everything since the last committed offset. The
runner-repo layout fixes that by making the config a file the workflow can
actually commit back to.

You can also use the **MongoDB** integration by setting the `MONGO_CON_STR`
environment variable, which stores the config in Mongo instead of a file.

## Cron (optional local fallback; currently disabled)

The four-times-daily GitHub Actions run is the active scheduler. A local cron job is
optional only if you run `tgcf` outside GitHub Actions. It is currently
disabled to avoid double-posting with the workflow.

### Setup

Open your crontab configuration editor:
```bash
crontab -e
```

If you use local cron instead of Actions, add entries like the following
(adjust paths to match your actual setup). The entries are shown disabled with
the `DISABLED-GHA` marker, matching the current crontab; remove that marker only
if you are intentionally replacing the GitHub schedule:
```cron
# Run at boot, exit if another run is already active
# DISABLED-GHA: @reboot cd /mnt/0946E88701BE265B/portable/tgcf/who && flock -n tgcf.lock .venv/bin/tgcf past --resilient --loud >> cron.log 2>&1

# Start the background wake-from-sleep listener daemon on boot
# DISABLED-GHA: @reboot cd /mnt/0946E88701BE265B/portable/tgcf/who && ./tgcf_wake_listener.sh >> cron.log 2>&1 &

# Run every 2 hours, exit if another run is already active
# DISABLED-GHA: 0 */2 * * * cd /mnt/0946E88701BE265B/portable/tgcf/who && flock -n tgcf.lock .venv/bin/tgcf past --resilient --loud >> cron.log 2>&1
```

The previous crontab is backed up at `~/crontab.tgcf.bak`.

### Logging
- `cron.log`: Appends standard output, stderr, and cron/shell startup errors (like interpreter problems or path issues).
- `tgcf.log`: Native Python application logs (includes execution summaries and filter statuses).

### Troubleshooting NTFS Mounts (Windows/Linux dual-boot)
If this repository is located on a dual-boot NTFS partition, symlinks inside `.venv/bin/` (e.g., `python`, `python3`) created under Windows/WSL might show up in Linux as `unsupported reparse tag 0xa000000c`.

This will prevent cron/bash from running the wrapper scripts and throw:
```
bash: .venv/bin/tgcf: ...: bad interpreter: No such file or directory
```

To resolve this issue, recreate the virtualenv natively under Linux:
```bash
mv .venv .venv.bak
uv venv --python 3.11 --prompt who
uv pip install -r requirements.txt
uv pip install --no-deps -e .
```

Or, for a quick repair, replace the broken stubs with real copies of the
pinned interpreter (see `pyvenv.cfg` for the version):
```bash
# Recreate symlinks (e.g. pointing to /usr/bin/python3 or local uv installation)
rm -f .venv/bin/python .venv/bin/python3 .venv/bin/python3.11
ln -s /home/admin/.local/share/uv/python/cpython-3.11-linux-x86_64-gnu/bin/python3.11 .venv/bin/python
ln -s python .venv/bin/python3
ln -s python .venv/bin/python3.11
```

> Note: `uv pip install` never touches `.venv/bin/python*` — only `uv venv`
> (re)creation does. Always (re)create this venv from Linux, not Windows.
