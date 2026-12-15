# Server monitor (Vast + Hydra)

Polls every Vast account and Hydra Host (Brokkr) once a minute and posts to Slack and Discord when a machine:
- 🔴 goes **offline**: Vast has had no check-in for 90 s, Hydra power is not on, or it disappears from the API
- 🟠 is **deverified** (or otherwise loses "verified") on Vast
- 🟠 shows a **GPU count drop**
- 🟠 reports an **error**: a Vast VM error, a failed Hydra GPU validation, or a failed Hydra diagnostic report
- 🟢 **recovers** from any of the above
- ⚠️ the monitor can't reach an account's API 3 polls in a row (rate limits are retried first)
- 💓 once a day, plus on first start: a summary of the fleet, so a dead monitor gets noticed

Standard-library Python 3 only. No pip install needed.

## Install on a VM (systemd)
```
sudo useradd -r -s /usr/sbin/nologin monitor
sudo git clone <this repo> /opt/server-monitor
sudo cp /opt/server-monitor/.env.example /opt/server-monitor/.env
sudo nano /opt/server-monitor/.env            # paste keys + webhooks
sudo chown -R monitor: /opt/server-monitor && sudo chmod 600 /opt/server-monitor/.env
sudo cp /opt/server-monitor/server-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now server-monitor
journalctl -u server-monitor -f               # watch it
```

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
| `FETCH_ERROR_POLLS` | Default 3 |
| `HEARTBEAT_HOURS` | Default 24 (0 turns it off) |

## Notes
- Vast fields confirmed against live data (offline test on tc384-00002, 2026-12-15).
- Hydra uses `GET /api/v1/servers` (fields `powerStatus`, `status`, `isHealthy`, `diagnosticLogs`) from Brokkr's OpenAPI spec. Confirmed live 2026-12-15: a running server reports `powerStatus.value` = "Running". Hydra nickname (e.g. TC192-00008) matches the Vast hostname, which is how pass-through machines are linked in alerts.
