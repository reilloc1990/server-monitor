# Server monitor (Vast + Hydra)

Polls every Vast account and Hydra Host (Brokkr) once a minute and posts to Slack and Discord when a machine:
- 🔴 goes **offline** (Vast: no check-in for 90 s; Hydra: power not on) or **disappears** from a platform's API
- 🟠 is **unlisted** on Vast (still in the account, no longer offered for rent)
- 🟠 is **deverified** (or otherwise loses "verified") on Vast
- 🟠 shows a **GPU count drop**
- 🟠 reports an **error**: a Vast VM error or a failed Hydra diagnostic report. Config errors (IOMMU/DRM) alert right away; other Vast errors on a machine that is rented are held (the renter proves it runs) and alerted only if still there when the rental ends. Hydra GPU-validation alerts are off by default (`HYDRA_VALIDATION_ALERTS=1` turns them on)
- 🟢 **recovers** from any of the above
- ⚪/🟠 a **rental ends** on Vast: reported ~3 min later with the likely cause (self-test error, VM error, renter report, deverified, offline, overheating) or "no errors reported". Only errors that appeared during or right after the rental are blamed; older ones are listed as "still showing from before this rental". Vast gives no reason for a rental ending, so the cause is inferred from what the machine shows at that moment
- 🟠 fails a **Vast self-test** (e.g. bandwidth test, "failed to inject CDI devices") or gets a **renter report**
- 🔴 is **hidden from Vast search**: listed with free GPUs but missing from the marketplace for 15 min
- 💲 is **priced under market**: per-GPU price more than 10% below the median of other verified on-demand listings of the same GPU model (checked every 10 min)
- 🌡️ **runs hot**: hottest GPU over 81°C for 2 checks in a row (clears below 78°C)
- 🔁 **repeat alerts are held back**: after an alert, the first two drops of a machine within 2 h (`ALERT_REPEAT_WINDOW_H`), and the recovery after each, are sent right away. From the third drop on the machine is flapping: alerts of that kind are held and summarised once at the end of the window (`ALERT_SEND_DROPS`, default 2)
- ⚠️ the monitor can't reach an account's API 3 polls in a row (rate limits are retried first)
- 💓 fleet check-in at 8 AM Eastern daily and on every start: servers needing attention by serial, errors being watched on rented machines, and Vast rentals (X of Y machines rented now, % rented over the last 24 h)

Standard-library Python 3 only. No pip install needed.

## Install on a VM (systemd)
Needs any Linux VM with systemd, git and Python 3.9+ (Ubuntu 22.04/24.04 and Debian 12 have all of these).
```
git clone https://github.com/reilloc1990/server-monitor
cd server-monitor
sudo ./install.sh        # asks for each key/webhook (hidden input), installs and starts the service
```
Update later: `cd server-monitor && git pull && sudo ./install.sh` (keeps your settings).
Watch it: `journalctl -u server-monitor -f`. Change settings: `sudo nano /opt/server-monitor/.env && sudo systemctl restart server-monitor`.

## Pausing alerts for a machine you're working on
```
sudo server-monitor pause TC192-00012 4h "swapping GPU 3"   # 30m, 4h, 2d or forever (default 4h)
sudo server-monitor pause TC192-00011,TC192-00012 2h         # several at once
sudo server-monitor resume TC192-00012
sudo server-monitor paused                                    # list paused machines
```
The monitor posts ⏸️ when a pause starts and ▶️ when it ends (by `resume` or on expiry), with the machine's
current problems, since anything that happened during the pause was not alerted. Paused machines keep being
tracked and are listed in the morning check-in. Every alert also shows the machine's SSH IP.

## Slack commands
`/monitor pause TC192-00012 4h reason` · `/monitor resume TC192-00012` · `/monitor paused` ·
`/monitor status TC192-00012` · `/monitor advise TC192-00012` · `/monitor list` · `/monitor rented` · `/monitor idle` · `/monitor help`

Uses Slack Socket Mode (outbound connection only; no public URL or open port needed). Setup: in the Slack app,
enable Socket Mode, add the `/monitor` slash command and the `chat:write` and `commands` bot scopes, reinstall,
then put `SLACK_BOT_TOKEN` (xoxb-), `SLACK_APP_TOKEN` (xapp-, scope `connections:write`) and
`SLACK_ALLOWED_USERS` (member IDs) in `.env`. Anyone not on the list is refused and shown their ID.

## AI fix advisor
When an error alert fires (VM error, Vast self-test failure, rental ended with errors, hidden from search,
deverified, running hot, renter report, GPU count drop), the monitor asks Claude for a fix plan and posts it
as a follow-up: **likely cause, fix steps with commands, renter impact, priority**. It runs in the background,
so alerts are never delayed, and each server/problem pair is analysed at most once a day.

- Turn on: put a Claude API key in `ANTHROPIC_API_KEY` in `.env` (create one at https://platform.claude.com, under API keys). Blank = off.
- Ask on demand: `sudo -u monitor bash -c 'set -a; . /opt/server-monitor/.env; /opt/server-monitor/venv/bin/python /opt/server-monitor/monitor.py --advise TC192-00012'`
- Data sent to Claude: the alert text, recent alerts for that server, and hardware/status fields from Vast and Hydra. No IP addresses, SSH keys, emails or API keys.
- Settings: `ADVISOR_MODEL` (default `claude-opus-5-6`, which needs 30-day data retention on the API org), `ADVISOR_EFFORT` (default `high`), `ADVISOR_COOLDOWN_H` (default 24), `ADVISOR_WEB_SEARCH` (default 1: lets Claude look up Vast/NVIDIA docs).

## Diagnosing a server after an alert
Vast only reports a one-line error. [`hostlog/`](hostlog/README.md) runs on each GPU server and records what happened there:
`sudo hostlog report` on the server shows the likely cause.

## Manual runs
```
set -a; . ./.env; set +a
python3 monitor.py --dump   # print raw API data, no alerts
python3 monitor.py --once   # one poll
```

## Settings (environment variables)
| Variable | Meaning |
|---|---|
| `VAST_KEY_<NAME>` | One per Vast account, e.g. `VAST_KEY_4090`. Every `VAST_KEY_*` is polled. |
| `HYDRA_API_KEY` | Hydra Host (Brokkr) API key, sent as `x-api-key` |
| `SLACK_WEBHOOK_URL`, `DISCORD_WEBHOOK_URL` | Incoming webhooks for alerts |
| `POLL_SECONDS` | Default 60 |
| `VAST_OFFLINE_AFTER_S` | Default 90. Vast's `timeout` field is seconds since the machine last checked in (confirmed live) |
| `OFFLINE_GRACE_POLLS` | Default 1 |
| `HYDRA_UP_POWER` | Hydra `powerStatus.value`s that mean "up". Default `on,powered_on,running,online` |
| `TEMP_ALERT_C`, `TEMP_CLEAR_C` | Default 81 / 78 |
| `UNDER_MARKET_PCT` | Default 10 |
| `MARKET_CHECK_S` | Default 600. How often to check Vast search visibility and market prices |
| `HIDDEN_ALERT_S` | Default 900 |
| `RENTAL_END_WAIT_S` | Default 180 |
| `FETCH_ERROR_POLLS` | Default 3 |
| `CHECKIN_TIME`, `CHECKIN_TZ` | Fleet check-in time, default 08:00 America/New_York. Also posted on every start. Empty CHECKIN_TIME turns it off |

## Notes
- Vast fields confirmed against live data (offline test on tc384-00002, 2026-12-15).
- Hydra uses `GET /api/v1/servers` (fields `powerStatus`, `status`, `isHealthy`, `diagnosticLogs`) from Brokkr's OpenAPI spec. Confirmed live 2026-12-15: a running server reports `powerStatus.value` = "Running". Hydra nickname (e.g. TC192-00008) matches the Vast hostname, which is how pass-through machines are linked in alerts.
