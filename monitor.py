#!/usr/bin/env python3
"""Fleet monitor for Vast.ai and Hydra Host.

Polls every Vast account (env vars VAST_KEY_*) and Hydra Host (HYDRA_API_KEY),
tracks each machine's state, and posts to Slack / Discord when a machine
goes OFFLINE, gets DEVERIFIED, or RECOVERS.

Standard library only. Run:  python3 monitor.py            (loop forever)
                             python3 monitor.py --once     (one poll, then exit)
                             python3 monitor.py --dump     (print raw API data, no alerts)
"""
import json
import re
import os
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
# A machine must look offline this many polls in a row before we alert.
OFFLINE_GRACE_POLLS = int(os.environ.get("OFFLINE_GRACE_POLLS", "1"))
# Vast: seconds since the host daemon last checked in before we call it offline.
VAST_OFFLINE_AFTER_S = int(os.environ.get("VAST_OFFLINE_AFTER_S", "90"))
STATE_FILE = os.environ.get("STATE_FILE", "monitor_state.json")
# Alert about an unreachable API only after this many failed polls in a row.
FETCH_ERROR_POLLS = int(os.environ.get("FETCH_ERROR_POLLS", "3"))
# Fleet check-in: posted on startup, then daily at this local time ("" turns it off).
CHECKIN_TIME = os.environ.get("CHECKIN_TIME", "08:00")
CHECKIN_TZ = os.environ.get("CHECKIN_TZ", "America/New_York")
# Hydra "failed latest GPU validation" alerts (off: they don't affect rentals).
HYDRA_VALIDATION_ALERTS = os.environ.get("HYDRA_VALIDATION_ALERTS", "0") == "1"
# Vast errors matching this are config problems: alert even if the machine is rented.
URGENT_ERROR_RE = re.compile(os.environ.get("URGENT_ERROR_RE", r"IOMMU|DRM|Modeset|config"), re.I)

VAST_URL = "https://console.vast.ai/api/v0/machines/"
HYDRA_BASE = os.environ.get("HYDRA_BASE", "https://brokkr.hydrahost.com/api/v1")
# Hydra powerStatus values that count as "up". TODO: confirm against live data.
HYDRA_UP_POWER = {v.strip().lower() for v in
                  os.environ.get("HYDRA_UP_POWER", "on,powered_on,running,online").split(",")}


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%SZ} {msg}", flush=True)


def http_json(url, headers=None, data=None, timeout=30, retries=3):
    for attempt in range(retries + 1):
        # Discord (Cloudflare) rejects urllib's default User-Agent with 403.
        req = urllib.request.Request(url, headers={"User-Agent": "server-monitor/1.0", **(headers or {})},
                                     data=data)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                try:
                    return json.loads(body) if body else None
                except ValueError:  # e.g. Slack webhooks answer plain "ok"
                    return body.decode(errors="replace")
        except urllib.error.HTTPError as e:
            # Back off on rate limits and server errors, then retry.
            if attempt < retries and (e.code == 429 or e.code >= 500):
                time.sleep(5 * (attempt + 1))
                continue
            raise


# ---------------------------------------------------------------- Vast
def vast_accounts():
    return {k[len("VAST_KEY_"):]: v for k, v in os.environ.items()
            if k.startswith("VAST_KEY_") and v}


def vast_fetch(key):
    data = http_json(VAST_URL + "?owner=me",
                     headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    return data.get("machines", data) if isinstance(data, dict) else data


def vast_status(m):
    """Return (online: bool, verified: bool|None, label) for one Vast machine.

    Field names are based on the Vast host API; verify with --dump on real data.
    """
    verification = (m.get("verification") or "").lower()
    verified = None if not verification else verification == "verified"
    # Prefer an explicit last-seen timestamp; fall back to 'timeout'.
    online = True
    if "last_seen" in m and m["last_seen"]:
        online = (time.time() - float(m["last_seen"])) < VAST_OFFLINE_AFTER_S
    elif m.get("timeout") not in (None, ""):
        online = float(m["timeout"]) < VAST_OFFLINE_AFTER_S
    if m.get("online") is False:
        online = False
    label = serial_of(m.get("hostname") or f"Vast machine {m.get('id')}")
    raw = verification or "unknown"
    if m.get("timeout"):
        raw += f", last check-in {int(float(m['timeout']))}s ago"
    return online, verified, label, raw, {"gpus": m.get("num_gpus"),
                                          "vm_error": m.get("vm_error_msg") or None,
                                          "desc": f"{m.get('num_gpus', '?')}x {m.get('gpu_name', '?')}",
                                          "rented": (m.get("current_rentals_running") or 0) > 0,
                                          "listed": m.get("listed"),
                                          "gpus_rented": sum(1 for t in (m.get("gpu_occupancy") or "").split()
                                                             if t.lower() != "x")}


# ---------------------------------------------------------------- Hydra
def hydra_fetch():
    """All servers in the org, via GET /servers (auth header: x-api-key)."""
    key = os.environ.get("HYDRA_API_KEY")
    if not key:
        return None
    out, page = [], 1
    while True:
        d = http_json(f"{HYDRA_BASE}/servers?role=Server&pageSize=100&page={page}",
                      headers={"x-api-key": key, "Accept": "application/json"})
        out += d.get("data") or []
        if page >= (d.get("meta") or {}).get("totalPages", 1):
            return out
        page += 1


def _val(obj):
    return str((obj or {}).get("value") or "").lower() if isinstance(obj, dict) else str(obj or "").lower()


def hydra_status(s):
    power = _val(s.get("powerStatus"))
    status = (s.get("status") or {}).get("label") if isinstance(s.get("status"), dict) else s.get("status")
    online = (power in HYDRA_UP_POWER) if power else True
    name = (s.get("dcim") or {}).get("nickname") or s.get("name") or s.get("id")
    gpu = ((s.get("specs") or {}).get("gpu") or {})
    label = serial_of(name)
    diag = s.get("diagnosticLogs") or {}
    problem = None
    if s.get("isHealthy") is False and HYDRA_VALIDATION_ALERTS:
        problem = "failed latest GPU validation"
    elif diag.get("level") == "fail":
        problem = "open diagnostic failure report"
    return online, None, label, f"power: {power or 'unknown'}, status: {status or 'unknown'}", \
        {"gpus": gpu.get("count"), "vm_error": problem,
         "desc": f"{gpu.get('model') or '?'}".replace("NVIDIA ", "")}


# ---------------------------------------------------------------- alerts
SERIAL_RE = re.compile(r"^TC\d+-\d+$")


def rental_line(state):
    samples = state.get("vast_samples") or []
    if not samples:
        return ""
    _, rm, tm, rg, tg = samples[-1]
    hours = (samples[-1][0] - samples[0][0]) / 3600
    mpct = 100 * sum(x[1] for x in samples) / max(1, sum(x[2] for x in samples))
    gpct = 100 * sum(x[3] for x in samples) / max(1, sum(x[4] for x in samples))
    span = ("Last 24h" if hours >= 23 else f"Last {hours:.0f}h (monitor restarted, so less than 24h of data)"
            if hours >= 1 else "Just started, so no history yet")
    return (f"📊 **Vast rentals**: {rm} of {tm} machines rented now ({rg} of {tg} GPUs). "
            f"{span}: machines rented {mpct:.0f}% of the time, GPUs {gpct:.0f}%.")


def _dur(sec):
    h = int(sec // 3600)
    return f"{h // 24}d {h % 24}h" if h >= 24 else f"{h}h {int(sec % 3600 // 60)}m"


def serial_of(name):
    """Terra serials look like TC192-00008; normalise case so both platforms match."""
    n = str(name).strip()
    return n.upper() if re.match(r"(?i)^tc\d+-\d+$", n) else n


def send_alert(text):
    """text uses **bold** (Discord markdown); converted to *bold* for Slack."""
    log("ALERT " + text.replace("\n", " | "))
    for env, payload in (("SLACK_WEBHOOK_URL", {"text": re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)}),
                         ("DISCORD_WEBHOOK_URL", {"content": text[:2000]})):
        url = os.environ.get(env)
        if not url:
            continue
        try:
            http_json(url, headers={"Content-Type": "application/json"},
                      data=json.dumps(payload).encode())
        except Exception as e:  # never let a webhook failure kill the loop
            log(f"{env} post failed: {e}")


# ---------------------------------------------------------------- core
def collect():
    """Return {machine_key: (online, verified, label, raw_status)} and a list of fetch errors."""
    seen, errors = {}, []
    for acct, key in vast_accounts().items():
        try:
            for m in vast_fetch(key) or []:
                seen[f"vast:{acct}:{m.get('id')}"] = vast_status(m)
        except Exception as e:
            errors.append(f"Vast account {acct}: {e}")
    try:
        servers = hydra_fetch()
        if servers is not None:
            for s in servers:
                seen[f"hydra:{s.get('id')}"] = hydra_status(s)
    except Exception as e:
        errors.append(f"Hydra: {e}")
    return seen, errors


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"machines": {}, "fetch_errors": {}, "last_heartbeat": 0}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_FILE)


def platform_of(k):
    return f"Vast ({k.split(':')[1]} pool)" if k.startswith("vast:") else "Hydra"


def short_name(label):
    return serial_of(label).lower()


def alert(emoji, serial, what, *details):
    send_alert(f"{emoji} **{serial}** {what}\n" + " · ".join(d for d in details if d))


def checkin_due(state):
    """True on startup and once a day after CHECKIN_TIME (local), so a dead monitor gets noticed."""
    if not CHECKIN_TIME:
        return False
    if not state.get("started"):
        state["started"] = True
        return True
    now = datetime.now(ZoneInfo(CHECKIN_TZ))
    hh, mm = map(int, CHECKIN_TIME.split(":"))
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    last = state.get("last_checkin")
    return now >= target and (not last or datetime.fromisoformat(last) < target)


def poll(state):
    seen, errors = collect()
    # Same physical box on both platforms? (Hydra nickname == Vast hostname)
    on_hydra = {short_name(v[2]) for k, v in seen.items() if k.startswith("hydra:")}
    on_vast = {short_name(v[2]) for k, v in seen.items() if k.startswith("vast:")}
    machines = state["machines"]
    first_run = not machines

    # API errors: alert once per outage, so a dead key or API is never silent.
    fe = state["fetch_errors"]  # src -> {"count": n, "alerted": bool}
    for err in errors:
        src = err.split(":")[0]
        e = fe.get(src) if isinstance(fe.get(src), dict) else {"count": 0, "alerted": False}
        e["count"] += 1
        if e["count"] >= FETCH_ERROR_POLLS and not e["alerted"]:
            send_alert(f"⚠️ **Monitor can't reach {err.split(':')[0]}**\n{err.split(':', 1)[1].strip()}")
            e["alerted"] = True
        fe[src] = e
    for src in list(fe):
        if not any(x.split(":")[0] == src for x in errors):
            if isinstance(fe[src], dict) and fe[src].get("alerted"):
                send_alert(f"✅ **Monitor reconnected to {src}**")
            del fe[src]
    failed_sources = {e.split(":")[0] for e in errors}

    # Machines that vanished from a source we *could* reach count as offline.
    for k, prev in machines.items():
        src = "Vast account " + k.split(":")[1] if k.startswith("vast:") else "Hydra"
        if k not in seen and src not in failed_sources:
            seen[k] = (False, prev.get("verified"), prev["label"], "GONE",
                       {"gpus": prev.get("gpus"), "vm_error": prev.get("vm_error")})

    for k, (online, verified, label, raw, extra) in seen.items():
        gpus, vm_error, desc = extra.get("gpus"), extra.get("vm_error"), extra.get("desc")
        prev = machines.get(k, {"online": True, "verified": verified, "offline_polls": 0,
                                "alerted_offline": False, "label": label})
        where = platform_of(k)
        n = short_name(label)
        if k.startswith("vast:") and n in on_hydra:
            where += ", also on Hydra"
        elif k.startswith("hydra:") and n in on_vast:
            where += ", passed through to Vast"
        desc = desc or prev.get("desc")
        prev["desc"] = desc
        prev["label"] = label
        prev["offline_polls"] = 0 if online else prev.get("offline_polls", 0) + 1

        if not online and prev["offline_polls"] >= OFFLINE_GRACE_POLLS and not prev["alerted_offline"]:
            if not first_run:
                if raw == "GONE":
                    alert("🔴", label, f"DISAPPEARED from {where.split(' (')[0].split(',')[0]}", where, desc,
                          "no longer returned by the API (removed from the account or platform)")
                else:
                    alert("🔴", label, "is OFFLINE", where, desc, raw)
            prev["alerted_offline"] = True
        elif online and prev["alerted_offline"]:
            alert("🟢", label, "is back ONLINE", where, desc)
            prev["alerted_offline"] = False

        if verified is False and prev.get("verified") is not False and not first_run:
            alert("🟠", label, "was DEVERIFIED", where, desc, raw)
        elif verified is True and prev.get("verified") is False:
            alert("🟢", label, "is verified again", where, desc)
        if gpus is not None and prev.get("gpus") and gpus < prev["gpus"] and not first_run:
            alert("🟠", label, f"GPU COUNT DROPPED to {gpus} (was {prev['gpus']})", where, desc)
        if gpus is not None:
            prev["gpus"] = gpus
        rented = extra.get("rented")
        if rented and not prev.get("rented_since"):
            prev["rented_since"] = time.time()
        elif not rented:
            prev["rented_since"] = None
        prev["rented"] = rented
        listed = extra.get("listed")
        if listed is False and prev.get("listed") is True and online and not first_run:
            alert("🟠", label, "was UNLISTED from Vast", where, desc, "still in the account but no longer offered for rent")
        elif listed is True and prev.get("listed") is False:
            alert("🟢", label, "is listed on Vast again", where, desc)
        if listed is not None:
            prev["listed"] = listed
        if online:
            if vm_error and (vm_error != prev.get("vm_error") or not prev.get("error_alerted")):
                # A rented machine is clearly running, so a non-config error is probably
                # stale: hold it and re-check when the rental ends (listed in the check-in).
                if rented and not URGENT_ERROR_RE.search(vm_error):
                    prev["error_alerted"] = False
                elif vm_error != prev.get("vm_error") or prev.get("vm_error_seen_rented"):
                    if not first_run:
                        why = " (still there after the rental ended)" if prev.get("vm_error_seen_rented") else ""
                        alert("🟠", label, "has an ERROR" + why, where, desc, vm_error)
                    prev["error_alerted"] = True
                prev["vm_error_seen_rented"] = bool(rented and not URGENT_ERROR_RE.search(vm_error))
            elif not vm_error and prev.get("vm_error"):
                if prev.get("error_alerted"):
                    alert("🟢", label, "error cleared", where, desc)
                prev["error_alerted"] = False
                prev["vm_error_seen_rented"] = False
            prev["vm_error"] = vm_error
        prev["verified"] = verified
        prev["online"] = online
        machines[k] = prev

    # Vast rental sample for the check-in (Terra-serial machines only).
    vm = [(v[2], v[4]) for k, v in seen.items() if k.startswith("vast:") and SERIAL_RE.match(v[2])]
    if vm:
        samples = state.setdefault("vast_samples", [])
        samples.append([time.time(), sum(1 for _, e in vm if e.get("rented")), len(vm),
                        sum(e.get("gpus_rented") or 0 for _, e in vm), sum(e.get("gpus") or 0 for _, e in vm)])
        cutoff = time.time() - 24 * 3600
        state["vast_samples"] = [x for x in samples if x[0] >= cutoff]

    if checkin_due(state):
        hyd = {serial_of(m["label"]) for k, m in machines.items() if k.startswith("hydra:")}
        vst = {serial_of(m["label"]) for k, m in machines.items() if k.startswith("vast:")}
        issues, watch = {}, []  # serial -> list of problems; stale-looking errors
        for k, m in machines.items():
            src = "Vast" if k.startswith("vast:") else "Hydra"
            p = issues.setdefault(serial_of(m["label"]), [])
            if not m.get("online"):
                p.append(f"offline on {src}")
            if m.get("verified") is False:
                p.append(f"not verified on {src}")
            if m.get("listed") is False:
                p.append("unlisted on Vast")
            if m.get("vm_error") and m.get("vm_error_seen_rented") and m.get("rented"):
                since = m.get("rented_since")
                watch.append(f"• **{serial_of(m['label'])}**: {m['vm_error']} "
                             f"(rented{' for ' + _dur(time.time() - since) if since and time.time() - since > 600 else ''}; "
                             f"I'll alert if it's still there when the rental ends)")
            elif m.get("vm_error"):
                p.append(f"{src}: {m['vm_error']}")
        bad = {sn: p for sn, p in issues.items() if p}
        lines = [f"• **{sn}**: " + "; ".join(p) for sn, p in sorted(bad.items())]
        msg = (f"💓 **Fleet check-in**: {len(hyd | vst)} servers ({len(hyd & vst)} also on Vast). "
               + (f"{len(bad)} need attention:\n" + "\n".join(lines) if bad else "All healthy."))
        if watch:
            msg += ("\n\n👀 **Errors on rented machines** (probably stale, since a renter is running on them):\n"
                    + "\n".join(sorted(watch)))
        rl = rental_line(state)
        send_alert(msg + ("\n\n" + rl if rl else ""))
        state["last_checkin"] = datetime.now(ZoneInfo(CHECKIN_TZ)).isoformat()
    log(f"poll ok: {len(seen)} machines, {len(errors)} errors")


def main():
    if "--dump" in sys.argv:
        for acct, key in vast_accounts().items():
            print(f"== Vast {acct}")
            print(json.dumps(vast_fetch(key), indent=1)[:20000])
        print("== Hydra")
        print(json.dumps(hydra_fetch(), indent=1)[:20000])
        return
    state = load_state()
    state["started"] = False  # post a check-in on every (re)start
    while True:
        try:
            poll(state)
            save_state(state)
        except Exception as e:
            log(f"poll crashed: {e}")
        if "--once" in sys.argv:
            return
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
