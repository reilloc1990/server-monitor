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
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import advisor
import slackbot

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
# Repeat alerts of the same kind for the same machine within this window are held back and
# summarised once at the end of it (a recovery right after the first alert still goes out).
ALERT_SEND_DROPS = int(os.environ.get("ALERT_SEND_DROPS", "2"))
ALERT_REPEAT_WINDOW_S = float(os.environ.get("ALERT_REPEAT_WINDOW_H", "2")) * 3600
# GPU temperature alert threshold (deg C), and the level it must fall below to clear.
TEMP_ALERT_C = float(os.environ.get("TEMP_ALERT_C", "81"))
TEMP_CLEAR_C = float(os.environ.get("TEMP_CLEAR_C", "78"))
# Wait this long after a rental ends before reporting it, so errors that show up
# right after the renter leaves are included as the likely cause.
RENTAL_END_WAIT_S = int(os.environ.get("RENTAL_END_WAIT_S", "180"))
# Marketplace checks (search visibility, market price) run this often.
MARKET_CHECK_S = int(os.environ.get("MARKET_CHECK_S", "600"))
# An idle listed machine must be missing from search this long before we alert.
HIDDEN_ALERT_S = int(os.environ.get("HIDDEN_ALERT_S", "900"))
# Alert when our per-GPU price is more than this % below the market median for the model.
UNDER_MARKET_PCT = float(os.environ.get("UNDER_MARKET_PCT", "10"))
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


# SSH address per serial (Hydra's primary IPv4, else Vast's public IP). Shown in alerts,
# never sent to the AI advisor.
IPS = {"hydra": {}, "vast": {}}


def ip_of(serial):
    return IPS["hydra"].get(serial) or IPS["vast"].get(serial)


HYDRA_RES = {}  # serial -> Hydra reservation type ("Rented", "Self-Provisioned", ...)

# Latest raw platform data per serial, handed to the AI advisor (no IPs, keys or emails).
RAW = {}
VAST_FIELDS = ("hostname", "gpu_name", "num_gpus", "gpu_ram", "gpu_max_cur_temp", "driver_version",
               "cuda_max_good", "kernel_version", "ubuntu_version", "mobo_name", "cpu_name", "pci_gen",
               "pcie_bw", "gpu_lanes", "disk_name", "disk_space", "avail_disk_space", "inet_up", "inet_down",
               "verification", "listed", "timeout", "reliability2", "num_reports", "num_recent_reports",
               "error_description", "vm_error_msg", "vm_error_level", "vms_enabled", "machine_notices",
               "machine_maintenance", "current_rentals_running", "current_rentals_on_demand",
               "gpu_occupancy", "listed_gpu_cost", "min_bid_price", "earn_hour", "end_date")
HYDRA_FIELDS = ("name", "status", "powerStatus", "isHealthy", "diagnosticLogs", "specs", "deviceModel",
                "zoneName", "ecoMode", "liveOs", "updatedAt")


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
    RAW.setdefault(label, {})["vast"] = {k: m.get(k) for k in VAST_FIELDS}
    if m.get("public_ipaddr"):
        IPS["vast"][label] = str(m["public_ipaddr"]).strip()
    raw = verification or "unknown"
    if m.get("timeout"):
        raw += f", last check-in {int(float(m['timeout']))}s ago"
    return online, verified, label, raw, {"gpus": m.get("num_gpus"),
                                          "vm_error": m.get("vm_error_msg") or None,
                                          "desc": f"{m.get('num_gpus', '?')}x {m.get('gpu_name', '?')}",
                                          "rented": (m.get("current_rentals_running") or 0) > 0,
                                          "listed": m.get("listed"),
                                          "machine_id": m.get("id"),
                                          "gpu_name": m.get("gpu_name"),
                                          "selftest_error": m.get("error_description") or None,
                                          "reports": m.get("num_reports") or 0,
                                          "temp": m.get("gpu_max_cur_temp"),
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
    RAW.setdefault(label, {})["hydra"] = {k: s.get(k) for k in HYDRA_FIELDS}
    HYDRA_RES[label] = (s.get("customer") or {}).get("reservationType")
    ip = (s.get("networking") or {}).get("ipv4") or ((s.get("primaryIp4") or {}).get("address") or "").split("/")[0]
    if ip:
        IPS["hydra"][label] = ip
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
    now_line = f"📊 **Vast rentals**: {rm} of {tm} machines rented now ({rg} of {tg} GPUs)."
    if hours < 1:
        return now_line + " Not enough history yet for a 24h figure."
    span = "Last 24h" if hours >= 23 else f"Last {hours:.0f}h (less than 24h of data so far)"
    return now_line + f" {span}: machines rented {mpct:.0f}% of the time, GPUs {gpct:.0f}%."


def price_line(state):
    """Our median per-GPU price vs the market median, per GPU model (Vast, incl. Vast's fee)."""
    by_model = {}
    for k, m in state["machines"].items():
        if k.startswith("vast:") and m.get("price") and m.get("market_median"):
            by_model.setdefault(m.get("desc", "").split("x ", 1)[-1], []).append((m["price"], m["market_median"]))
    if not by_model:
        return ""
    parts = [f"{model} ${_median([p for p, _ in v]):.2f} vs ${v[0][1]:.2f}" for model, v in sorted(by_model.items())]
    return "💲 **Price per GPU-hr, ours vs market median**: " + " · ".join(parts)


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


# ---------------------------------------------------------------- pausing
# Paused machines: {serial: {"until": epoch or null, "reason": str, "by": str}}.
PAUSE_FILE = os.environ.get("PAUSE_FILE", os.path.join(os.path.dirname(os.path.abspath(STATE_FILE)), "paused.json"))
PAUSED = {}


def load_paused():
    try:
        with open(PAUSE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_paused(p):
    tmp = PAUSE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(p, f, indent=1)
    os.replace(tmp, PAUSE_FILE)


def is_paused(serial):
    p = PAUSED.get(serial)
    return bool(p) and (p.get("until") is None or p["until"] > time.time())


def parse_duration(txt):
    """'30m', '4h', '2d' -> seconds; 'forever' -> None."""
    txt = txt.strip().lower()
    if txt in ("forever", "indefinite", "0"):
        return None
    units = {"m": 60, "h": 3600, "d": 86400}
    if txt[-1] in units and txt[:-1].replace(".", "", 1).isdigit():
        return float(txt[:-1]) * units[txt[-1]]
    raise ValueError(f"can't read duration '{txt}': use e.g. 30m, 4h, 2d or forever")


def refresh_pauses(machines):
    """Reload the pause file each poll; announce pauses that expired or were lifted."""
    global PAUSED
    prev, now_p = PAUSED, load_paused()
    expired = {sn for sn, p in now_p.items() if p.get("until") is not None and p["until"] <= time.time()}
    if expired:
        for sn in expired:
            now_p.pop(sn)
        try:
            save_paused(now_p)
        except OSError as e:
            log(f"can't update {PAUSE_FILE}: {e}")
    for sn in set(prev) - set(now_p):
        bad, watch = fleet_issues({k: m for k, m in machines.items() if serial_of(m["label"]) == sn})
        probs = "; ".join(bad.get(sn, [])) or "no open problems"
        send_alert(f"▶️ **{sn}** alerts resumed\n" + (f"IP `{ip_of(sn)}` · " if ip_of(sn) else "")
                   + f"current state: {probs}")
    for sn in set(now_p) - set(prev):
        p = now_p[sn]
        until = ("until resumed" if p.get("until") is None else
                 "until " + datetime.fromtimestamp(p["until"], ZoneInfo(CHECKIN_TZ)).strftime("%a %-I:%M %p %Z"))
        send_alert(f"⏸️ **{sn}** alerts paused {until}" + (f"\nReason: {p['reason']}" if p.get("reason") else ""))
    PAUSED = now_p


# ---------------------------------------------------------------- repeat-alert throttle
FAMILIES = (("OFFLINE", "offline/online"), ("back ONLINE", "offline/online"), ("DISAPPEARED", "offline/online"),
            ("DEVERIFIED", "verification"), ("verified again", "verification"),
            ("SELF-TEST", "self-test"), ("self-test error cleared", "self-test"),
            ("ERROR", "error"), ("error cleared", "error"),
            ("RUNNING HOT", "temperature"), ("temperature back", "temperature"),
            ("HIDDEN", "search visibility"), ("visible in Vast search", "search visibility"),
            ("UNLISTED", "listing"), ("listed on Vast again", "listing"),
            ("RENTAL ENDED", "rental"), ("rental ended", "rental"),
            ("UNDER MARKET", "price"), ("RENTER REPORT", "renter report"), ("GPU COUNT", "GPU count"))
THROTTLE = {}  # "serial|family" -> {"first", "count", "last", "open"}; lives in state["throttle"]


def family_of(what):
    for word, fam in FAMILIES:
        if word in what:
            return fam
    return what


def throttled(emoji, serial, what):
    """True if this alert should be held back as a repeat.

    In each window the first ALERT_SEND_DROPS problems are sent, as long as the machine
    recovered in between, and so is the recovery after each. From the next one on the
    machine is flapping: alerts are held and summarised at the end of the window."""
    key = f"{serial}|{family_of(what)}"
    t = THROTTLE.get(key)
    now = time.time()
    recovery = emoji == "🟢"
    if not t or now - t["first"] >= ALERT_REPEAT_WINDOW_S:
        t = THROTTLE[key] = {"first": now, "count": 0, "last": what, "open": False, "sent": 0}
    t.setdefault("sent", 1 if t.get("open") or t.get("count") else 0)
    if recovery:
        if t["open"]:  # recovery from a problem we told you about
            t["open"] = False
            return False
        if not t["sent"]:
            return False  # nothing sent in this window, so nothing to hold
    elif not t["open"] and t["sent"] < ALERT_SEND_DROPS:
        t["open"] = True
        t["sent"] += 1
        return False
    t["count"] += 1
    t["last"] = what
    return True


def flush_throttle(machines):
    """At the end of a window, post one summary for any alerts that were held back."""
    now = time.time()
    for key in list(THROTTLE):
        t = THROTTLE[key]
        if now - t["first"] < ALERT_REPEAT_WINDOW_S:
            continue
        del THROTTLE[key]
        if not t["count"]:
            continue
        serial, fam = key.split("|", 1)
        if is_paused(serial):
            continue
        bad, _ = fleet_issues({k: m for k, m in machines.items() if serial_of(m["label"]) == serial})
        ip = ip_of(serial)
        send_alert(f"🔁 **{serial}** {t['count']} more {fam} alert(s) held back in the last "
                   f"{_dur(ALERT_REPEAT_WINDOW_S)}\n" + (f"IP `{ip}` · " if ip else "")
                   + f"latest: {t['last']} · now: " + ("; ".join(bad.get(serial, [])) or "no open problems"))


# Alerts that get an AI fix suggestion as a follow-up.
ADVISE_ON = ("ERROR", "SELF-TEST", "RENTAL ENDED with errors", "HIDDEN", "DEVERIFIED", "RUNNING HOT",
             "RENTER REPORT", "GPU COUNT DROPPED")
HISTORY = {}  # serial -> recent alert lines, for the advisor's context


def alert(emoji, serial, what, *details):
    ip = ip_of(serial)
    text = (f"{emoji} **{serial}** {what}\n" + (f"IP `{ip}` · " if ip else "")
            + " · ".join(d for d in details if d))
    if is_paused(serial):
        log("PAUSED, not sent: " + text.replace("\n", " | "))
        return
    if throttled(emoji, serial, what):
        log("REPEAT, held back: " + text.replace("\n", " | "))
        return
    send_alert(text)
    h = HISTORY.setdefault(serial, [])
    h.append(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%MZ} {what} | " + " · ".join(d for d in details if d))
    del h[:-15]
    if any(w in what for w in ADVISE_ON):
        advisor.request(serial, what + " " + " ".join(str(d) for d in details if d),
                        text.replace(f"IP `{ip}` · ", "") if ip else text, advisor_context(serial))


def advisor_context(serial):
    return {"serial": serial, "platforms": RAW.get(serial, {}), "recent_alerts": HISTORY.get(serial, [])}


# ---------------------------------------------------------------- Vast rental health
def vast_search(q):
    key = next(iter(vast_accounts().values()), None)
    if not key:
        return []
    url = VAST_URL.replace("machines/", "bundles/") + "?q=" + urllib.parse.quote(json.dumps(q))
    d = http_json(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"}, timeout=60)
    return (d or {}).get("offers", []) if isinstance(d, dict) else []


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def market_check(state, vast):
    """Every MARKET_CHECK_S: which of our machines show in search, and market price per GPU model."""
    now = time.time()
    if now - state.get("market_try", 0) < MARKET_CHECK_S:
        return
    state["market_try"] = now
    ids = [e["machine_id"] for _, (_, _, _, _, e) in vast]
    try:
        ours = vast_search({"machine_id": {"in": ids}, "limit": 1000})
        visible = {o["machine_id"] for o in vast_search({"machine_id": {"in": ids}, "rentable": {"eq": True},
                                                         "limit": 1000})}
        market = {}
        for model in sorted({e["gpu_name"] for _, (_, _, _, _, e) in vast if e.get("gpu_name")}):
            offers = vast_search({"gpu_name": {"eq": model}, "verified": {"eq": True},
                                  "rentable": {"eq": True}, "type": "on-demand", "limit": 1000})
            others = [o["dph_base"] / o["num_gpus"] for o in offers
                      if o.get("num_gpus") and o.get("machine_id") not in ids and o.get("dph_base")]
            if len(others) >= 3:
                market[model] = {"median": _median(others), "n": len(others)}
    except Exception as e:
        log(f"market check failed: {e}")
        return
    our_price = {}
    for o in ours:
        if o.get("num_gpus") and o.get("dph_base"):
            our_price[o["machine_id"]] = o["dph_base"] / o["num_gpus"]
    state["market"] = market
    state["market_ts"] = now  # only set on success; hidden-from-search relies on it
    state["visible"] = sorted(visible)
    state["our_price"] = {str(k): v for k, v in our_price.items()}


def vast_health(state, seen, first_run):
    machines = state["machines"]
    vast = [(k, v) for k, v in seen.items() if k.startswith("vast:") and v[0]]
    if not vast:
        return
    market_check(state, vast)
    visible = set(state.get("visible") or [])
    now = time.time()
    for k, (online, verified, label, raw, e) in vast:
        m = machines[k]
        where, desc = m.get("where"), m.get("desc")

        # Vast self-test errors (bandwidth test, CDI, ...) put renters off or hide the machine.
        st = e.get("selftest_error")
        if st and st != m.get("selftest_error") and not first_run:
            alert("🟠", label, "failed a Vast SELF-TEST", where, desc, st)
        elif not st and m.get("selftest_error"):
            alert("🟢", label, "self-test error cleared", where, desc)
        m["selftest_error"] = st

        # Renter reports
        reports = e.get("reports") or 0
        reports_prev = m.get("reports", reports)
        if reports > m.get("reports", reports) and not first_run:
            alert("🟠", label, "got a RENTER REPORT", where, desc,
                  f"{reports} report(s) on record; check the machine page on Vast")
        m["reports"] = reports

        # Temperature (needs 2 polls in a row over the limit)
        t = e.get("temp")
        if t is not None:
            m["hot_polls"] = m.get("hot_polls", 0) + 1 if t > TEMP_ALERT_C else 0
            if m["hot_polls"] >= 2 and not m.get("hot_alerted"):
                if not first_run:
                    alert("🌡️", label, f"is RUNNING HOT: {t:.0f}°C", where, desc,
                          f"alert level {TEMP_ALERT_C:.0f}°C")
                m["hot_alerted"] = True
            elif m.get("hot_alerted") and t < TEMP_CLEAR_C:
                alert("🟢", label, f"temperature back to normal: {t:.0f}°C", where, desc)
                m["hot_alerted"] = False
            m["temp"] = t

        # When each problem first showed up, so a rental's end is never blamed on an older one.
        # 0 = it was already there when we started tracking it.
        since = m.setdefault("problem_since", {})
        problems = {"vm": m.get("vm_error"), "selftest": st,
                    "verified": "machine is not verified" if verified is False else None}
        for name, text in problems.items():
            if name not in since or (since[name] or {}).get("text") != text:
                since[name] = {"text": text, "ts": now if name in since else 0}

        # Rental ended: GPUs rented went down. Report after a short wait, with likely causes.
        gr = e.get("gpus_rented") or 0
        if gr < m.get("gpus_rented_prev", gr) and not first_run and not m.get("rental_end"):
            m["rental_end"] = {"ts": now, "from": m["gpus_rented_prev"], "to": gr, "reports": reports_prev,
                               "start": m.get("rental_from") or 0}
        m["gpus_rented_prev"] = gr
        # Start of the current rental (the oldest one, if the GPUs are rented separately).
        m["rental_from"] = (m.get("rental_from") or m.get("rented_since") or now) if gr else None
        pend = m.get("rental_end")
        if pend and now - pend["ts"] >= RENTAL_END_WAIT_S:
            causes, older = [], []
            for name, prefix in (("selftest", "self-test error: "), ("vm", "VM error: "), ("verified", "")):
                if problems[name]:
                    new = since[name]["ts"] >= pend.get("start", 0) and since[name]["ts"] > 0
                    (causes if new else older).append(prefix + problems[name])
            if reports > pend.get("reports", reports):
                causes.append("renter filed a report")
            if not online:
                causes.append("machine went offline")
            if m.get("hot_alerted"):
                causes.append(f"GPUs running hot ({m.get('temp', 0):.0f}°C)")
            free = f"{pend['from'] - gr} GPU(s) freed, {gr} of {e.get('gpus')} still rented"
            if causes:
                alert("🟠", label, "RENTAL ENDED with errors", where, desc, free, "likely cause: " + "; ".join(causes))
            elif older:
                alert("⚪", label, "rental ended, cause unknown", where, desc, free,
                      "still showing from before this rental: " + "; ".join(older))
            else:
                alert("⚪", label, "rental ended", where, desc, free, "no errors reported")
            m["rental_end"] = None

        # Listed, has free GPUs, healthy, but not in Vast search = invisible to renters.
        mid = e.get("machine_id")
        hidden = now - state.get("market_ts", 0) < 1800 and e.get("listed") and (e.get("gpus") or 0) > gr \
            and mid not in visible
        m["hidden_since"] = (m.get("hidden_since") or now) if hidden else None
        # What renters see, for /monitor list and status.
        if now - state.get("market_ts", 0) >= 1800:
            m["search"] = "unknown"
        elif not e.get("listed"):
            m["search"] = "unlisted"
        elif mid in visible:
            m["search"] = "visible"
        elif (e.get("gpus") or 0) <= gr:
            m["search"] = "full"
        else:
            m["search"] = "hidden"
        m["search_ts"] = state.get("market_ts")
        hidden = hidden and now - m["hidden_since"] >= HIDDEN_ALERT_S
        if hidden and not m.get("hidden_alerted"):
            if not first_run:
                why = st or m.get("vm_error") or ("not verified" if verified is False else "no reason given by Vast")
                alert("🔴", label, "is HIDDEN from Vast search", where, desc,
                      f"listed with {(e.get('gpus') or 0) - gr} free GPU(s) but renters can't see it", f"reason: {why}")
            m["hidden_alerted"] = True
        elif not hidden and m.get("hidden_alerted"):
            alert("🟢", label, "is visible in Vast search again", where, desc)
            m["hidden_alerted"] = False

        # Priced under market for its GPU model
        mk = (state.get("market") or {}).get(e.get("gpu_name") or "")
        price = (state.get("our_price") or {}).get(str(mid))
        under = bool(mk and price and price < mk["median"] * (1 - UNDER_MARKET_PCT / 100))
        if under and not m.get("under_alerted"):
            if not first_run:
                alert("💲", label, "is priced UNDER MARKET", where, desc,
                      f"${price:.3f}/GPU-hr vs market median ${mk['median']:.3f} ({mk['n']} other listings)")
            m["under_alerted"] = True
        elif not under and m.get("under_alerted") and mk and price:
            m["under_alerted"] = False
        m["price"], m["market_median"] = price, (mk or {}).get("median")


def fleet_issues(machines):
    """Current problems per serial, plus stale-looking errors on rented machines."""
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
        if m.get("selftest_error"):
            p.append(f"Vast self-test: {m['selftest_error']}")
        if m.get("hidden_alerted"):
            p.append("hidden from Vast search")
        if m.get("hot_alerted"):
            p.append(f"running hot ({m.get('temp', 0):.0f}°C)")
        if m.get("under_alerted"):
            p.append(f"priced under market (${m['price']:.3f} vs ${m['market_median']:.3f}/GPU-hr)")
        if m.get("vm_error") and m.get("vm_error_seen_rented") and m.get("rented"):
            since = m.get("rented_since")
            sn = serial_of(m["label"])
            watch.append(f"• **{sn}**" + (f" `{ip_of(sn)}`" if ip_of(sn) else "") + f": {m['vm_error']} "
                         f"(rented{' for ' + _dur(time.time() - since) if since and time.time() - since > 600 else ''}; "
                         f"I'll alert if it's still there when the rental ends)")
        elif m.get("vm_error"):
            p.append(f"{src}: {m['vm_error']}")
    return {sn: p for sn, p in issues.items() if p}, watch


def rental_tracking(state, seen):
    """Per Vast machine: hourly rented/total poll counts for the last 24h, and when it went idle."""
    now = time.time()
    hour = str(int(now // 3600))
    for k, v in seen.items():
        if not k.startswith("vast:"):
            continue
        m = state["machines"][k]
        e = v[4]
        m["ip"] = ip_of(v[2])
        rented = bool(e.get("rented"))
        b = m.setdefault("rent_buckets", {})
        cell = b.setdefault(hour, [0, 0])
        cell[0] += rented
        cell[1] += 1
        for h in [h for h in b if int(h) < int(hour) - 24]:
            del b[h]
        m.setdefault("first_seen", now)
        if rented:
            m["idle_since"], m["idle_exact"] = None, False
        elif not m.get("idle_since"):
            was_rented = m.get("was_rented")
            m["idle_since"] = now if was_rented else m["first_seen"]
            m["idle_exact"] = bool(was_rented)
        m["was_rented"] = rented


def rented_pct(m):
    b = m.get("rent_buckets") or {}
    tot = sum(c[1] for c in b.values())
    return None if not tot else 100 * sum(c[0] for c in b.values()) / tot


def idle_text(m):
    if not m.get("idle_since"):
        return ""
    d = _dur(time.time() - m["idle_since"])
    return f"idle {d}" if m.get("idle_exact") else f"idle at least {d}"


def search_text(m):
    """Whether renters can find the machine in Vast search, in words."""
    v = m.get("search")
    if not m.get("online"):
        return "🙈 not in search (offline)"
    age = f" (checked {_dur(time.time() - m['search_ts'])} ago)" if m.get("search_ts") else ""
    return {"visible": "👁️ visible in search",
            "hidden": "🙈 HIDDEN from search" + (f" for {_dur(time.time() - m['hidden_since'])}" if m.get("hidden_since") else ""),
            "full": "not in search (fully rented, normal)",
            "unlisted": "🙈 UNLISTED on Vast",
            "unknown": "search visibility unknown" + age}.get(v, "search visibility not checked yet")


def vast_rows(machines, which="all"):
    """One line per Vast machine (Terra serials first), filtered by rented / idle."""
    rows = []
    for k, m in machines.items():
        if not k.startswith("vast:"):
            continue
        rented = bool(m.get("rented"))
        if (which == "rented" and not rented) or (which == "idle" and rented):
            continue
        sn = serial_of(m["label"])
        pct = rented_pct(m)
        bits = [platform_of(k).replace("Vast ", "").strip("()")]
        bits.append(f"rented {m.get('gpus_rented_prev', 0)}/{m.get('gpus', '?')} GPUs" if rented else idle_text(m) or "idle")
        if pct is not None:
            bits.append(f"{pct:.0f}% rented last 24h")
        bits.append(search_text(m))
        if m.get("price"):
            bits.append(f"${m['price']:.2f}/GPU-hr")
        why = m.get("selftest_error") or (m.get("vm_error") if not rented else None)
        if not rented and why:
            bits.append(f"⚠️ {why[:60]}")
        if not m.get("online"):
            bits.append("OFFLINE")
        ip = m.get("ip") or ip_of(sn)
        rows.append((not bool(SERIAL_RE.match(sn)), sn,
                     ("🟢 " if rented else "🛑 ") + f"**{sn}**" + (f" `{ip}`" if ip else "") + " · " + " · ".join(bits)))
    return [r[2] for r in sorted(rows)]


def hydra_only_rows(machines):
    vast = {serial_of(m["label"]) for k, m in machines.items() if k.startswith("vast:")}
    rows = []
    for k, m in machines.items():
        sn = serial_of(m["label"])
        if k.startswith("hydra:") and sn not in vast:
            res = HYDRA_RES.get(sn) or m.get("hydra_res") or "unknown"
            m["hydra_res"] = res
            ip = ip_of(sn)
            rows.append((sn, f"• **{sn}**" + (f" `{ip}`" if ip else "") + f" · Hydra: {res}"
                         + ("" if m.get("online") else " · OFFLINE")))
    return [r[1] for r in sorted(rows)]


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
    global THROTTLE
    THROTTLE = state.setdefault("throttle", {})
    refresh_pauses(state["machines"])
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
        prev["where"] = where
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

    vast_health(state, seen, first_run)
    rental_tracking(state, seen)
    flush_throttle(machines)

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
        bad, watch = fleet_issues(machines)
        paused_now = {sn for sn in PAUSED if is_paused(sn)}
        bad = {sn: p for sn, p in bad.items() if sn not in paused_now}
        lines = [f"• **{sn}**" + (f" `{ip_of(sn)}`" if ip_of(sn) else "") + ": " + "; ".join(p)
                 for sn, p in sorted(bad.items())]
        msg = (f"💓 **Fleet check-in**: {len(hyd | vst)} servers ({len(hyd & vst)} also on Vast). "
               + (f"{len(bad)} need attention:\n" + "\n".join(lines) if bad else "All healthy."))
        if paused_now:
            msg += "\n\n⏸️ **Paused**: " + ", ".join(
                f"{sn}" + (f" ({PAUSED[sn]['reason']})" if PAUSED[sn].get("reason") else "") for sn in sorted(paused_now))
        if watch:
            msg += ("\n\n👀 **Errors on rented machines** (probably stale, since a renter is running on them):\n"
                    + "\n".join(sorted(watch)))
        idle = vast_rows(machines, "idle")
        if idle:
            msg += f"\n\n🛑 **Not rented on Vast right now ({len(idle)})**:\n" + "\n".join(idle)
        rl = rental_line(state)
        pl = price_line(state)
        if pl:
            rl = (rl + "\n" + pl) if rl else pl
        send_alert(msg + ("\n\n" + rl if rl else ""))
        state["last_checkin"] = datetime.now(ZoneInfo(CHECKIN_TZ)).isoformat()
    log(f"poll ok: {len(seen)} machines, {len(errors)} errors")


class SlackAPI:
    """What the Slack bot may do: the same actions as the command line, nothing more."""
    state = None  # set in main()
    serial_of = staticmethod(serial_of)
    parse_duration = staticmethod(parse_duration)
    dur = staticmethod(_dur)
    advisor_enabled = staticmethod(advisor.enabled)

    def known(self, serial):
        return serial in RAW

    def pause(self, serials, secs, reason, by):
        p = load_paused()
        for sn in serials:
            p[sn] = {"until": None if secs is None else time.time() + secs, "reason": reason, "by": by}
        save_paused(p)

    def resume(self, serials):
        p = load_paused()
        done = [sn for sn in serials if p.pop(sn, None)]
        save_paused(p)
        return done

    def paused_now(self):
        out = []
        for sn, v in sorted(load_paused().items()):
            if v.get("until") is None:
                out.append((sn, "until resumed", v.get("reason")))
            elif v["until"] > time.time():
                out.append((sn, f"{_dur(v['until'] - time.time())} left", v.get("reason")))
        return out

    def status(self, serial):
        machines = (self.state or {}).get("machines", {})
        mine = {k: m for k, m in machines.items() if serial_of(m["label"]) == serial}
        bad, watch = fleet_issues(mine)
        lines = [f"*{serial}*" + (f" · IP `{ip_of(serial)}`" if ip_of(serial) else "")]
        for k, m in sorted(mine.items()):
            src = platform_of(k)
            bits = ["online" if m.get("online") else "OFFLINE"]
            if k.startswith("vast:"):
                bits.append("rented" if m.get("rented") else "idle")
                if m.get("temp") is not None:
                    bits.append(f"{m['temp']:.0f}°C")
                if m.get("price"):
                    bits.append(f"${m['price']:.2f}/GPU-hr")
                bits.append(search_text(m))
            lines.append(f"• {src}: " + ", ".join(bits))
        probs = bad.get(serial, []) + [w.split(": ", 1)[-1] for w in watch]
        lines.append("Problems: " + ("; ".join(probs) if probs else "none"))
        if is_paused(serial):
            lines.append("⏸️ Alerts paused")
        return "\n".join(lines)

    def rentals(self, which):
        machines = (self.state or {}).get("machines", {})
        rows = vast_rows(machines, which)
        title = {"all": "All Vast machines", "rented": "Rented on Vast", "idle": "Not rented on Vast"}[which]
        n_r = sum(1 for k, m in machines.items() if k.startswith("vast:") and m.get("rented"))
        n_t = sum(1 for k in machines if k.startswith("vast:"))
        out = f"**{title}** ({len(rows)}; {n_r} of {n_t} rented now)\n" + ("\n".join(rows) or "None.")
        if which == "all":
            h = hydra_only_rows(machines)
            if h:
                out += f"\n\n**On Hydra only** ({len(h)})\n" + "\n".join(h)
        return out

    def advise(self, serial):
        ctx = advisor_context(serial)
        v = ctx["platforms"].get("vast") or {}
        h = ctx["platforms"].get("hydra") or {}
        problem = "; ".join(str(x) for x in (v.get("error_description"), v.get("vm_error_msg"),
                                              (h.get("diagnosticLogs") or {}).get("level")) if x)
        return advisor.ask(f"Requested from Slack for {serial}. Reported problems: {problem or 'none reported'}", ctx)


def pause_cli(args):
    """server-monitor pause TC192-00012 [4h|30m|2d|forever] [reason...] | resume TC192-00012 | paused"""
    p = load_paused()
    cmd = args[0]
    if cmd == "paused":
        live = {sn: v for sn, v in p.items() if v.get("until") is None or v["until"] > time.time()}
        if not live:
            print("No machines paused.")
        for sn, v in sorted(live.items()):
            until = "until resumed" if v.get("until") is None else f"for {_dur(v['until'] - time.time())} more"
            print(f"{sn}: paused {until}" + (f" ({v['reason']})" if v.get("reason") else ""))
        return
    if len(args) < 2:
        print(pause_cli.__doc__)
        sys.exit(1)
    serials = [serial_of(x) for x in args[1].split(",")]
    if cmd == "resume":
        for sn in serials:
            print(f"{sn}: resumed" if p.pop(sn, None) else f"{sn}: wasn't paused")
        save_paused(p)
        return
    secs, reason = 4 * 3600, ""
    rest = args[2:]
    if rest:
        try:
            secs = parse_duration(rest[0])
            rest = rest[1:]
        except ValueError:
            pass  # no duration given; first word is part of the reason
    reason = " ".join(rest)
    for sn in serials:
        p[sn] = {"until": None if secs is None else time.time() + secs, "reason": reason,
                 "by": os.environ.get("SUDO_USER") or os.environ.get("USER") or ""}
        print(f"{sn}: alerts paused " + ("until you resume them" if secs is None else f"for {_dur(secs)}")
              + ". The monitor posts a note within a minute.")
    save_paused(p)


def main():
    if "--dump" in sys.argv:
        for acct, key in vast_accounts().items():
            print(f"== Vast {acct}")
            print(json.dumps(vast_fetch(key), indent=1)[:20000])
        print("== Hydra")
        print(json.dumps(hydra_fetch(), indent=1)[:20000])
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("pause", "resume", "paused"):
        return pause_cli(sys.argv[1:])
    if "--advise" in sys.argv:
        serial = serial_of(sys.argv[sys.argv.index("--advise") + 1])
        collect()
        if serial not in RAW:
            print(f"{serial} not found on Vast or Hydra")
            return
        if not advisor.enabled():
            print("Advisor is off: set ANTHROPIC_API_KEY and install the anthropic package (install.sh does).")
            return
        ctx = advisor_context(serial)
        v = ctx["platforms"].get("vast") or {}
        h = ctx["platforms"].get("hydra") or {}
        problem = "; ".join(str(x) for x in (v.get("error_description"), v.get("vm_error_msg"),
                                              (h.get("diagnosticLogs") or {}).get("level")) if x)
        print(advisor.ask(f"Manual check of {serial}. Reported problems: {problem or 'none reported'}", ctx))
        return
    if advisor.start(send_alert):
        log(f"AI advisor on ({advisor.MODEL})")
    state = load_state()
    state["started"] = False
    SlackAPI.state = state
    if slackbot.start(SlackAPI()):
        log("Slack commands on (/monitor)")  # post a check-in on every (re)start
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
