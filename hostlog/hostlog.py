#!/usr/bin/env python3
"""hostlog: records rental ends and GPU, PCIe, Docker and Vast daemon failures on one GPU server.

  sudo python3 hostlog.py report [--hours 24] [--at "2026-12-28 21:30"]   what failed and why
  sudo python3 hostlog.py install      copy to /opt/hostlog and start the background recorder
  sudo python3 hostlog.py uninstall    stop and remove it (recorded events are kept)

`report` also works before `install`: it then reads the logs already on the server.
After install the command is just `sudo hostlog report`.

Read-only: it never opens a GPU, never runs nvidia-smi and has no network access.
Standard library only, Python 3.8+.
"""
import argparse
import glob
import gzip
import http.client
import json
import os
import queue
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime

ROOT = os.environ.get("HOSTLOG_ROOT", "")  # tests point this at a fake filesystem
DATA = os.environ.get("HOSTLOG_DATA", "/var/log/hostlog")
EVENTS = os.path.join(DATA, "events.jsonl")
STATE = os.path.join(DATA, "state.json")
KAALIA = "/var/lib/vastai_kaalia/kaalia.log"
SELFTEST = "/var/lib/vastai_kaalia/Error_testresults.log"
DOCKER_SOCK = "/var/run/docker.sock"
TICK_S = 10                 # driver bindings, Vast log, Docker events, journal
HEALTH_S = 60               # PCIe and disk checks, heartbeat
STUCK_S = 600               # GPU without its driver and without a VM for this long = stuck
BACKFILL_DAYS = 14
ROTATE_BYTES, ROTATE_KEEP = 10_000_000, 5
READ_MAX = 1024 * 1024      # most bytes taken from one log per tick
HOURLY_CAP = 1000           # events per source; keeps a noisy log from pushing out evidence

UNIT = """[Unit]
Description=Record GPU, Docker and Vast failures for later diagnosis (read-only)
After=local-fs.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/hostlog/hostlog.py run
Restart=always
RestartSec=30
Nice=19
IOSchedulingClass=idle
CPUQuota=10%
MemoryMax=200M
# Cannot open any GPU, and has no network.
DevicePolicy=closed
RestrictAddressFamilies=AF_UNIX
IPAddressDeny=any
NoNewPrivileges=yes
CapabilityBoundingSet=CAP_DAC_READ_SEARCH
UMask=0077
# No ProtectSystem/PrivateTmp here on purpose: they give the service its own copy of the
# mount table, which can hold container mounts busy while Docker is removing them.

[Install]
WantedBy=multi-user.target
"""

# ------------------------------------------------------------ what to recognise
# (code, regex, severity, meaning, what to do). First match wins.
# "bad" = hardware/host fault, "warn" = worth knowing, "app" = usually the renter's own job.
XID = {
    8: ("warn", "GPU stopped processing"), 13: ("app", "graphics engine exception"),
    31: ("app", "GPU memory page fault"), 32: ("warn", "corrupted push buffer"),
    43: ("app", "GPU channel reset"), 45: ("app", "job cleaned up"),
    48: ("bad", "double-bit ECC error"), 61: ("bad", "GPU microcontroller fault"),
    62: ("bad", "GPU microcontroller halt"), 63: ("warn", "memory row remap recorded"),
    64: ("bad", "memory row remap failed"), 69: ("app", "graphics class error"),
    74: ("bad", "NVLink error"), 79: ("bad", "GPU fell off the PCIe bus"),
    92: ("warn", "high single-bit ECC rate"), 94: ("warn", "contained ECC error"),
    95: ("bad", "uncontained ECC error"), 109: ("warn", "context switch timeout"),
    119: ("bad", "GSP firmware timeout"), 120: ("bad", "GSP firmware error"),
    154: ("warn", "GPU needs a reset or reboot"),
}
RULES = [
    ("GPU_LOST", r"fallen off the bus|GPU is lost|Xid.*: 79,", "bad",
     "A GPU dropped off the PCIe bus.",
     "Hardware: reseat the card, check its power cable and riser, then swap slots to see if the fault follows the card. A reboot only brings it back temporarily."),
    ("VFIO_RESET", r"not ready \d+ms after|vfio.*(reset recovery|reset fail)|timed out waiting for pending transaction|Unable to reset", "bad",
     "A GPU did not come back from a reset.",
     "The card stays unusable until the server is rebooted, and sometimes fully power-cycled. If it repeats on the same card, swap it."),
    ("GPU_BUSY", r"(NVRM|nvidia).*(Attempting to remove device|non-zero usage count)|nvidia.*in use by", "bad",
     "The NVIDIA driver could not let go of a GPU for a VM because something on the host still had it open.",
     "Find it with `sudo fuser -v /dev/nvidia*`. Only nvidia-persistenced should be there when the machine is idle."),
    ("VFIO_ERROR", r"vfio.*(error|fail|unable|cannot|can't|denied|busy|invalid)|VFIO_MAP_DMA", "bad",
     "GPU passthrough to a VM failed.", "The exact text in the timeline names the GPU and the failing step."),
    ("IOMMU_FAULT", r"DMAR:.*fault|IO_PAGE_FAULT|AMD-Vi:.*(event|timeout|error)", "bad",
     "The IOMMU blocked a device's memory access.", "Reboot when idle. If it repeats, check the BIOS version and IOMMU settings."),
    ("GPU_INIT", r"RmInitAdapter failed|rm_init_adapter failed|probe .*failed with error|NVRM.*(GSP|rpc).*(fail|timeout|status|error)", "bad",
     "The NVIDIA driver could not start or talk to a GPU.", "Reboot when idle. If the same PCI address fails again, treat it as a hardware fault."),
    ("PCIE_FATAL", r"AER:.*(Fatal|Uncorrect)|(Uncorrect\w*|\bFatal\b).*PCIe|PCIe Bus Error: severity=Uncorrect", "bad",
     "An uncorrectable PCIe error occurred.", "Reseat the card or riser named in the timeline."),
    ("PCIE_CORR", r"AER:.*Correct|severity=Correct", "warn",
     "PCIe errors were corrected.", "A few are harmless. A steady stream points to a poor riser, slot or connection."),
    ("MCE", r"\bmce:|Machine Check|Hardware Error|EDAC .*(CE|UE)\b", "bad",
     "The CPU or RAM reported a hardware error.", "Check the IPMI event log and the DIMM named in the timeline."),
    ("DISK", r"I/O error|EXT4-fs error|XFS .*(error|corrupt)|nvme.*(timeout|reset|abort)|Remounting filesystem read-only", "bad",
     "The disk reported errors.", "Check `sudo smartctl -a` on the drive named in the timeline."),
    ("DISK_FULL", r"No space left on device", "bad", "A disk is full.", "Free space with `df -h` as a guide; new rentals fail until then."),
    ("OOM", r"Out of memory|oom-kill|Killed process", "warn",
     "The kernel killed a process for lack of memory.", "If this was a renter's container, it is their job running out of RAM."),
    ("HANG", r"blocked for more than \d+ seconds|soft lockup|hard LOCKUP|rcu.*stall", "bad",
     "The kernel or a driver hung.", "Look at the events just before it, then reboot when idle."),
    ("CDI", r"CDI device|nvidia-container-cli", "bad", "Docker could not attach the GPUs to a container.",
     "Regenerate the device list: `sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`, then restart docker when idle."),
    ("START_FAIL", r"unable to start instance|GPU error|failed to start (instance|container)|unable to start container|failed to create (task|shim)|containers/\w+/start returned error", "warn",
     "A rental failed to start.", "See the events around it below."),
]
RULES = [(c, re.compile(p, re.I), s, m, f) for c, p, s, m, f in RULES]
INFO = {r[0]: (r[3], r[4]) for r in RULES}
INFO.update({
    "GPU_STUCK": ("A GPU has been without the NVIDIA driver while no VM was using it, so rentals can't start on it.",
                  "Reboot when idle, then check `sudo hostlog report` shows driver nvidia for all GPUs."),
    "SELF_EXIT": ("A rental's container stopped by itself, not through a stop request.",
                  "Usually the renter's own program ending or crashing. It points at the server only if other faults are listed at the same time."),
    "SELFTEST": ("Vast's own test of this server wrote an error.", "The exact text is in the timeline."),
    "GPU_GONE": ("A GPU is no longer visible on the PCIe bus.", "Hardware: check seating, power and riser."),
    "LINK": ("A GPU is running on fewer PCIe lanes than before.", "Reseat the card or riser. This also fails Vast's bandwidth test."),
    "CRASH": ("The server went down without a clean shutdown.", "Power loss, a kernel crash or a hard reset. Check the IPMI event log for that time."),
    "XID": ("The NVIDIA driver reported a GPU fault.", "The Xid number and PCI address are in the timeline."),
    "XID_APP": ("GPU errors that usually come from the renter's own job.", "No action unless they also occur across different renters on the same GPU."),
    "PCIE_FATAL": INFO["PCIE_FATAL"],
})
# Most telling first.
PRIORITY = ["GPU_LOST", "GPU_GONE", "VFIO_RESET", "GPU_STUCK", "GPU_BUSY", "VFIO_ERROR",
            "GPU_INIT", "CDI", "PCIE_FATAL", "XID", "IOMMU_FAULT", "CRASH", "MCE", "DISK", "DISK_FULL", "HANG", "LINK",
            "PCIE_CORR", "OOM", "START_FAIL", "SELFTEST", "XID_APP", "SELF_EXIT"]
XID_RE = re.compile(r"Xid \(PCI:([0-9a-f:.]+)\): (\d+)", re.I)
GENERIC_RE = re.compile(r"error|fail|exception|traceback|unable|cannot|can't|timed? ?out|denied|refused|killed", re.I)
# Lines healthy servers write all day (confirmed on TC192-00008, 2026-12-29).
NOISE_RE = re.compile(r"ommand line: |invoked oom-killer|oom-kill:| : (TTY=\S+ ; )?PWD=|protected_instances/|cdi override file|Read completed or error: Success|broken pipe", re.I)
DOCKER_PREFIX_RE = re.compile(r'^time="[^"]*" level=(\w+) msg="?')


def classify(src, text):
    """Return (code, severity) or None when the line isn't worth keeping."""
    if src == "vast" and not GENERIC_RE.search(text) or NOISE_RE.search(text):
        return None
    if src == "selftest":
        return ("SELFTEST", "warn") if text.strip() else None
    m = XID_RE.search(text)
    if m and int(m.group(2)) != 79:
        sev = XID.get(int(m.group(2)), ("warn", ""))[0]
        return ("XID_APP" if sev == "app" else "XID"), sev
    if src == "docker":
        if "failed to exit within" in text:
            return "ENDED", "info"  # a stop request; normal at the end of a rental
        if "topic=/tasks/delete" in text:
            return "OTHER", "info"
        if re.search(r"level=(info|debug)", text):
            return None
    for code, rx, sev, _, _ in RULES:
        if rx.search(text):
            return code, sev
    if src == "kernel" or "[debug]" in text:
        return None
    return ("OTHER", "info") if GENERIC_RE.search(text) else None


def tidy(text):
    """Shorten dockerd's log format and 64-character container IDs."""
    m = re.search(r"container=([0-9a-f]{12})", text)
    if "topic=/tasks/delete" in text and m:
        return f"container {m.group(1)} exited"
    if "failed to exit within" in text and m:
        return f"container {m.group(1)} was told to stop, then killed"
    text = DOCKER_PREFIX_RE.sub(r"\1: ", text)
    return re.sub(r"\b([0-9a-f]{12})[0-9a-f]{52}\b", r"\1", text)


# ------------------------------------------------------------ keep renter data out
REDACT = [(re.compile(p, f), r) for p, f, r in [
    (r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", 0, ""),
    # Launch commands carry the renter's image, environment and scripts.
    (r"\b(docker|podman)\s+(run|create|exec)\b.*?(?=' returned|\" returned|$)", re.I, r"\1 \2 <removed>"),
    (r"[\"']?\b(env|extra_env|onstart\w*|args\w*|cmd|command|entrypoint|image\w*|ssh_?keys?|label|user_data)[\"']?\s*[:=]\s*[\"'\[{].*", re.I, r"\1: <removed>"),
    (r"\bexec: \S+?\"[: ].*?(?=: (no such|permission|not found|exec format)|$)", re.I, "exec: <removed>"),
    (r"\bssh-(rsa|ed25519|dss)\s+\S+.*|\becdsa-sha2\S*\s+\S+.*", 0, "<ssh key>"),
    (r"\b\w*(password|passwd|token|secret|api_?key|auth)\w*[\"']?\s*[:=]\s*[\"']?[^\s\"',}]+", re.I, r"\1=<removed>"),
    (r"\bBearer\s+\S+", re.I, "Bearer <removed>"),
    (r"\b[a-z][a-z0-9+.-]*://\S+", re.I, "<url>"),
    (r"\b[\w.+-]+@[\w-]+\.[\w.-]+", 0, "<email>"),
    (r"\b([A-Z][A-Z0-9_]{2,})=\S+", 0, r"\1=<removed>"),
    (r"(?<![\d.])\d{1,3}(\.\d{1,3}){3}(?![\d.])", 0, "<ip>"),
    (r"(?<!GPU-)(?<![\w-])[A-Za-z0-9_+=-]{32,}", 0, "<id>"),
    (r"\bname=[^,]+", 0, "name=<process>"),                 # Xid lines name the renter's program
    (r"(Killed process \d+) \([^)]*\)", 0, r"\1 (<process>)"),
    (r"\b(task|comm)[=: ]+[^\s,]+", 0, r"\1=<process>"),
]]


def clean(text):
    for rx, rep in REDACT:
        text = rx.sub(rep, text)
    return text.strip()[:400]


# ------------------------------------------------------------ event store
class Store:
    """Appends events to a rotating JSONL file, or keeps them in memory when path is None."""

    def __init__(self, path=None):
        self.path, self.mem = path, []
        self.repeat, self.hourly = {}, {}

    def add(self, src, text, code="OTHER", sev="info", ts=None, approx=False):
        ts = time.time() if ts is None else ts
        text = clean(text)
        if not text:
            return
        # Same message over and over: keep 5 per 10 minutes, then count.
        key = (src, re.sub(r"\d+", "#", text)[:160])
        first, n = self.repeat.get(key, (ts, 0))
        if abs(ts - first) > 600:
            if n > 5:
                self._write({"ts": ts, "src": src, "code": code, "sev": sev, "text": f"[{n - 5} more like this] {text}"})
            first, n = ts, 0
        self.repeat[key] = (first, n + 1)
        if len(self.repeat) > 5000:
            self.repeat.clear()
        if n >= 5:
            return
        hour = (src, int(ts // 3600))
        self.hourly[hour] = self.hourly.get(hour, 0) + 1
        if len(self.hourly) > 5000:
            self.hourly.clear()
        if self.hourly.get(hour, 0) > HOURLY_CAP:
            return
        e = {"ts": round(ts, 3), "src": src, "code": code, "sev": sev, "text": text}
        if approx:
            e["approx"] = True
        self._write(e)

    def _write(self, e):
        if self.path is None:
            self.mem.append(e)
            return
        try:
            if os.path.getsize(self.path) > ROTATE_BYTES:
                for i in range(ROTATE_KEEP - 1, 0, -1):
                    if os.path.exists(f"{self.path}.{i}"):
                        os.replace(f"{self.path}.{i}", f"{self.path}.{i + 1}")
                os.replace(self.path, self.path + ".1")
        except FileNotFoundError:
            pass
        with open(self.path, "a") as f:
            f.write(json.dumps(e) + "\n")
            f.flush()
            if e["sev"] == "bad":  # a crash may follow within seconds
                os.fsync(f.fileno())

    def line(self, src, text, ts=None, approx=False):
        """Store one raw log line if it is worth keeping."""
        c = classify(src, text)
        if c:
            self.add(src, tidy(text), c[0], c[1], ts, approx)


def read_events(since):
    out = []
    for p in [f"{EVENTS}.{i}" for i in range(ROTATE_KEEP, 0, -1)] + [EVENTS]:
        try:
            with open(p) as f:
                for ln in f:
                    try:
                        e = json.loads(ln)
                    except ValueError:  # half-written line after a crash
                        continue
                    if e.get("ts", 0) >= since:
                        out.append(e)
        except FileNotFoundError:
            pass
    return out


# ------------------------------------------------------------ log sources
JOURNAL = ["journalctl", "--no-pager", "-q", "-o", "json", "--output-fields=MESSAGE,_TRANSPORT,_SYSTEMD_UNIT,UNIT"]
JOURNAL_MATCH = ["_TRANSPORT=kernel", "+", "_SYSTEMD_UNIT=vastai.service", "+", "_SYSTEMD_UNIT=docker.service",
                 "+", "_PID=1", "UNIT=vastai.service"]


def journal_line(raw, store, live=False):
    """Parse one `journalctl -o json` line; returns its timestamp in microseconds (or None).

    live: Docker events are being recorded too, and say more about a container's end than dockerd's log.
    """
    try:
        d = json.loads(raw)
        us = int(d["__REALTIME_TIMESTAMP"])
    except (ValueError, KeyError, TypeError):
        return None
    msg = d.get("MESSAGE")
    if isinstance(msg, list):
        msg = bytes(b for b in msg if isinstance(b, int)).decode(errors="replace")
    if isinstance(msg, str) and not (live and ("topic=/tasks/delete" in msg or "failed to exit within" in msg)):
        src = "kernel" if d.get("_TRANSPORT") == "kernel" else "vast" if "vastai" in str(
            d.get("_SYSTEMD_UNIT", "")) + str(d.get("UNIT", "")) else "docker"
        store.line(src, msg, us / 1e6)
    return us


def journal_scan(store, since):
    """Import the journal. Returns the times (us) of the first and last line it still had."""
    first = last = 0
    try:
        p = subprocess.Popen(JOURNAL + [f"--since=@{int(since)}"] + JOURNAL_MATCH,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")
    except OSError:
        return 0, 0
    for ln in p.stdout:
        last = journal_line(ln, store) or last
        first = first or last
    p.wait()
    return first, last


def dmesg_scan(store, since, until):
    """The kernel keeps its own recent messages in memory, often for longer than the journal does."""
    try:
        out = subprocess.run(["dmesg", "--time-format", "iso"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
    except OSError:
        return
    for ln in out.decode(errors="replace").splitlines():
        when, _, msg = ln.partition(" ")
        ts = stamp(when)
        if ts and since <= ts < until:
            store.line("kernel", msg, ts)


class JournalFollower(threading.Thread):
    """Streams the journal into a queue; the main loop does all the writing."""

    def __init__(self, since_us):
        super().__init__(daemon=True)
        self.q, self.since_us, self.proc, self.stop = queue.Queue(maxsize=20000), since_us, None, False

    def run(self):
        while not self.stop:
            try:
                self.proc = subprocess.Popen(
                    JOURNAL + ["-f", "--no-tail", f"--since=@{self.since_us // 1_000_000}"] + JOURNAL_MATCH,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")
                for ln in self.proc.stdout:
                    self.q.put(ln)
                self.proc.wait()
            except OSError:
                pass
            if not self.stop:
                time.sleep(30)

    def drain(self, store, state):
        while True:
            try:
                ln = self.q.get_nowait()
            except queue.Empty:
                return
            m = re.search(r'"__REALTIME_TIMESTAMP"\s*:\s*"(\d+)"', ln)
            if not m or int(m.group(1)) <= state.get("journal_us", 0):
                continue  # already stored before a restart
            self.since_us = state["journal_us"] = journal_line(ln, store, True) or state.get("journal_us", 0)

    def close(self):
        self.stop = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()


STAMP_RE = re.compile(r"(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:[.,]\d+)?\s*(Z|[+-]\d\d:?\d\d)?")


def stamp(line):
    """Timestamp near the start of a log line (local time unless it carries a zone), or None."""
    m = STAMP_RE.search(line[:60])
    if not m:
        return None
    try:
        zone = (m.group(3) or "").replace("Z", "+0000").replace(":", "")
        return datetime.strptime(f"{m.group(1)} {m.group(2)}{zone}", "%Y-%m-%d %H:%M:%S" + ("%z" if zone else "")).timestamp()
    except (ValueError, OverflowError):
        return None


def feed(store, src, data, fallback_ts, approx):
    """Store the interesting lines of a chunk of log text."""
    ts, guess, last = fallback_ts, approx, None
    for ln in data.decode(errors="replace").splitlines():
        if STAMP_RE.match(ln, 1 if ln[:1] == "[" else 0):
            last = ln
        if not classify(src, ln):  # cheap check first: most lines are debug output
            continue
        if last:  # lines without a time belong to the last line that had one
            ts, guess = stamp(last) or ts, False
        store.line(src, ln, ts, guess)


def whole_lines(data):
    """Drop a trailing half-written line, unless it fills the whole chunk."""
    cut = data.rfind(b"\n") + 1
    return data[:cut] if cut else (data if len(data) >= READ_MAX else b"")


def kaalia_logs():
    """kaalia.log and its rotated copies, oldest first."""
    found = []
    for p in glob.glob(glob.escape(ROOT + KAALIA) + "*"):
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            found.append((st.st_mtime, p, f"{st.st_dev}:{st.st_ino}"))
    return sorted(found)


def tail_kaalia(store, offsets):
    """Read what was added since last time. Files are tracked by inode, so rotation loses nothing."""
    live = set()
    for _, p, key in kaalia_logs():
        live.add(key)
        if key not in offsets and p != ROOT + KAALIA:
            continue  # a rotated copy from before we started
        with open(p, "rb") as f:
            size, pos = os.fstat(f.fileno()).st_size, offsets.get(key, 0)
            if pos > size:  # truncated in place
                pos = 0
            if size - pos > 50 * READ_MAX:  # far behind: the newest part matters most
                pos = size - READ_MAX
            f.seek(pos)
            data = f.read(READ_MAX)
        cut = data.rfind(b"\n") + 1  # leave a half-written line for next time
        data = data[:cut] if cut else data if len(data) == READ_MAX else b""
        offsets[key] = pos + len(data)
        feed(store, "vast", data, time.time(), False)
    for key in set(offsets) - live:
        del offsets[key]


def kaalia_scan(store, since):
    for mt, p, _ in kaalia_logs():
        if mt < since:
            continue
        try:
            with (gzip.open if p.endswith(".gz") else open)(p, "rb") as f:
                for chunk in iter(lambda: f.readlines(4_000_000), []):
                    feed(store, "vast", b"".join(chunk), mt, True)
        except (OSError, EOFError):
            continue


def tail_selftest(store, st):
    """Keep a copy of Vast's test errors: it deletes this file between tests."""
    try:
        s = os.lstat(ROOT + SELFTEST)
        mark = [s.st_ino, s.st_size, s.st_mtime]
        if not stat.S_ISREG(s.st_mode) or mark == st.get("selftest"):
            return
        with open(ROOT + SELFTEST, "rb") as f:
            data = f.read(65536)
    except OSError:
        return
    st["selftest"] = mark
    feed(store, "selftest", data, s.st_mtime, False)


# ------------------------------------------------------------ Docker: when and how containers ended
class DockerSocket(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(ROOT + DOCKER_SOCK)


def docker_events(since, until=None, timeout=None):
    """Yield raw container events. Docker itself remembers only the last 256 of all kinds."""
    q = {"since": f"{since:.9f}", "filters": json.dumps({"type": ["container"], "event": ["start", "die", "oom", "kill"]})}
    if until:
        q["until"] = f"{until:.9f}"
    c = DockerSocket("docker", timeout=timeout)
    try:
        c.request("GET", "/events?" + urllib.parse.urlencode(q))
        r = c.getresponse()
        if r.status == 200:
            for ln in iter(r.readline, b""):
                yield ln
    finally:
        c.close()


def exit_meaning(code):
    return {"0": "finished normally", "125": "Docker could not start it", "126": "its command could not run",
            "127": "its command was not found", "128": "its command could not start", "134": "it aborted", "137": "it was killed",
            "139": "it crashed (segfault)", "143": "it was terminated"}.get(code, "its program returned an error")


def docker_event(raw, store, kills):
    """Store one event; returns its time in ns. Takes only name, exit code and signal: the
    rest of the event (image, labels) belongs to the renter."""
    try:
        d = json.loads(raw)
        ns, act = int(d["timeNano"]), d["Action"]
        attr = d["Actor"].get("Attributes") or {}
        cid = str(d["Actor"]["ID"])[:12]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    ts, name = ns / 1e9, str(attr.get("name", ""))
    who = f"{name} ({cid})" if re.match(r"^C\.\d+$", name) else f"container {cid}"
    if act == "start":
        store.add("docker", f"{who} started", ts=ts)
    elif act == "oom":
        store.add("docker", f"{who} ran out of memory", "OOM", "warn", ts)
    elif act == "kill" and str(attr.get("signal")) in ("2", "3", "9", "15"):
        kills[cid] = ts
        for k in [k for k, t in kills.items() if ts - t > 86400]:
            del kills[k]
    elif act == "die":
        code, asked = str(attr.get("exitCode", "?")), kills.pop(cid, None)
        ran = str(attr.get("execDuration", ""))
        ran = f" after {int(ran) // 3600}h {int(ran) % 3600 // 60}m" if ran.isdigit() else ""
        if asked is not None and ts - asked < 600:
            store.add("docker", f"{who} was stopped on request{ran}, exit {code}", "ENDED", "info", ts)
        else:
            store.add("docker", f"{who} stopped by itself{ran}, exit {code}: {exit_meaning(code)}", "SELF_EXIT", "warn", ts)
    return ns


def docker_scan(store, since, kills):
    last = 0
    try:
        for ln in docker_events(since, time.time(), timeout=20):
            last = docker_event(ln, store, kills) or last
    except (OSError, http.client.HTTPException):
        pass
    return last


class DockerFollower(threading.Thread):
    def __init__(self, since_ns):
        super().__init__(daemon=True)
        self.q, self.since_ns = queue.Queue(maxsize=5000), since_ns

    def run(self):
        while True:
            try:
                for ln in docker_events(self.since_ns / 1e9):
                    self.q.put(ln)
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(10)  # Docker is restarting or not installed

    def drain(self, store, state):
        while True:
            try:
                ln = self.q.get_nowait()
            except queue.Empty:
                return
            m = re.search(rb'"timeNano":(\d+)', ln)
            if m and int(m.group(1)) > state.get("docker_ns", 0):
                self.since_ns = state["docker_ns"] = int(m.group(1))
                docker_event(ln, store, state.setdefault("kills", {}))


def vm_running():
    return sum(rd(p).startswith("qemu-system") for p in glob.glob(ROOT + "/proc/[0-9]*/comm"))


# ------------------------------------------------------------ GPUs, from sysfs only
def rd(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def link_name(path):
    try:
        return os.path.basename(os.readlink(path))
    except OSError:
        return ""


def gpus():
    """{pci address: {...}} for every NVIDIA GPU on the bus. Touches no hardware."""
    out = {}
    for d in sorted(glob.glob(ROOT + "/sys/bus/pci/devices/*")):
        if rd(d + "/vendor") != "0x10de" or not rd(d + "/class").startswith("0x03"):
            continue
        out[os.path.basename(d)] = {
            "dir": d, "driver": link_name(d + "/driver") or "none"}
    return out


def slot_names():
    """PCI address (without function) -> physical slot label, where the BIOS provides one."""
    return {rd(p): p.split("/")[-2] for p in glob.glob(ROOT + "/sys/bus/pci/slots/*/address")}


def aer_total(path):
    m = re.search(r"TOTAL_ERR_\w+\s+(\d+)", rd(path))
    return int(m.group(1)) if m else 0


def boot_id():
    return rd(ROOT + "/proc/sys/kernel/random/boot_id")


class Watcher:
    """Turns GPU state changes into events. st is the persisted state dict."""

    def __init__(self, store, st):
        self.store, self.st = store, st

    def bindings(self, now, vms):
        st, cur = self.st, gpus()
        prev = st.get("drivers", {})
        moves = {}
        for a, g in cur.items():
            old = prev.get(a)
            if old and old != g["driver"]:
                moves.setdefault((old, g["driver"]), []).append(a)
        for (old, new), addrs in moves.items():
            why = " (a VM is taking them)" if new == "vfio-pci" else " (back from a VM)" if new == "nvidia" else ""
            self.store.add("gpu", f"driver {old} -> {new}{why}: {', '.join(addrs)}", ts=now)
        for a in set(prev) - set(cur):
            self.store.add("gpu", f"GPU {a} is no longer on the PCIe bus ({len(cur)} left)", "GPU_GONE", "bad", now)
        st["drivers"] = {a: g["driver"] for a, g in cur.items()}

        stuck = st.setdefault("stuck", {})
        for a, g in cur.items():
            if g["driver"] == "nvidia" or (g["driver"] == "vfio-pci" and vms):
                stuck.pop(a, None)
                continue
            s = stuck.setdefault(a, {"since": now, "told": False})
            if now - s["since"] >= STUCK_S and not s["told"]:
                s["told"] = True
                self.store.add("gpu", f"GPU {a} has driver '{g['driver']}' and no VM is using it, for "
                                      f"{int((now - s['since']) // 60)} min", "GPU_STUCK", "bad", now)
        for a in set(stuck) - set(cur):
            stuck.pop(a)

    def health(self, now):
        st = self.st
        lost, width, aer = st.setdefault("lost", {}), st.setdefault("width", {}), st.setdefault("aer", {})
        for a, g in gpus().items():
            # Kernel counters: safe to read whichever driver has the GPU.
            port = os.path.dirname(os.path.realpath(g["dir"]))
            for kind, code, sev in (("fatal", "PCIE_FATAL", "bad"), ("nonfatal", "PCIE_FATAL", "bad"),
                                    ("correctable", "PCIE_CORR", "warn")):
                n = aer_total(f"{g['dir']}/aer_dev_{kind}") + aer_total(f"{port}/aer_dev_{kind}")
                k = f"{a}/{kind}"
                old = aer.get(k)
                if old is None or n < old["n"]:
                    aer[k] = {"n": n, "ts": now}
                elif kind != "correctable" and n > old["n"] or n - old["n"] >= 50 and now - old["ts"] >= 3600:
                    self.store.add("gpu", f"GPU {a}: {n - old['n']} new {kind} PCIe errors", code, sev, now)
                    aer[k] = {"n": n, "ts": now}
            # Reads from the card itself: only while the NVIDIA driver has it, never one in a VM.
            if g["driver"] != "nvidia":
                lost.pop(a, None)
                continue
            try:
                with open(g["dir"] + "/config", "rb") as f:
                    dead = f.read(4) == b"\xff\xff\xff\xff"
            except OSError:
                dead = False
            if dead:
                lost[a] = lost.get(a, 0) + 1
                if lost[a] == 2:
                    self.store.add("gpu", f"GPU {a} stopped answering on the PCIe bus", "GPU_LOST", "bad", now)
                continue
            lost.pop(a, None)
            w = rd(g["dir"] + "/current_link_width")
            if w.isdigit() and 0 < int(w) <= 32:
                if a in width and int(w) < width[a]:
                    self.store.add("gpu", f"GPU {a} PCIe link went from x{width[a]} to x{w}", "LINK", "bad", now)
                width[a] = int(w)
        low = {}
        for p in ("/", "/var/lib/docker"):
            try:
                v = os.statvfs(ROOT + p)
            except OSError:
                continue
            if v.f_blocks and v.f_bavail / v.f_blocks < 0.03:
                low[p] = f"{v.f_bavail * v.f_frsize / 1e9:.0f} GB"
        for p in set(low) - set(st.get("low", [])):
            self.store.add("host", f"{p} is almost full: {low[p]} left", "DISK_FULL", "bad", now)
        st["low"] = sorted(low)


# ------------------------------------------------------------ recorder
def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    with open(STATE + ".tmp", "w") as f:
        json.dump(st, f)
    os.replace(STATE + ".tmp", STATE)


def import_history(st):
    """Bring in what the server's own logs still have, merged with anything already recorded."""
    now = time.time()
    since, fresh = now - BACKFILL_DAYS * 86400, Store()
    old = read_events(0)
    offsets = {key: os.path.getsize(p) for _, p, key in kaalia_logs()}
    first, last = journal_scan(fresh, since)
    dmesg_scan(fresh, since, first / 1e6 if first else now)
    kaalia_scan(fresh, since)
    tail_selftest(fresh, st)
    kills = {}
    docker_ns = docker_scan(fresh, since, kills)
    seen, merged = set(), []
    for e in old + fresh.mem:
        k = (int(e["ts"]), e["src"], e["text"])
        if k not in seen and not NOISE_RE.search(e["text"]):
            seen.add(k)
            merged.append(e)
    merged.sort(key=lambda e: e["ts"])
    with open(EVENTS + ".tmp", "w") as f:
        f.writelines(json.dumps(e) + "\n" for e in merged)
    os.replace(EVENTS + ".tmp", EVENTS)
    for i in range(1, ROTATE_KEEP + 1):
        if os.path.exists(f"{EVENTS}.{i}"):
            os.unlink(f"{EVENTS}.{i}")
    st.update(offsets=offsets, kills=kills, journal_us=last or int(now * 1e6), docker_ns=docker_ns or int(now * 1e9),
              journal_from=min(st.get("journal_from") or now, first / 1e6 if first else now))


def run():
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    os.umask(0o077)
    st = load_state()
    if not st:
        import_history(st)
    store, now = Store(EVENTS), time.time()
    if st.get("boot") and st["boot"] != boot_id():
        alive = datetime.fromtimestamp(st.get("alive", now)).strftime("%Y-%m-%d %H:%M:%S")
        if st.get("clean"):
            store.add("host", f"server rebooted (clean shutdown at {alive})", ts=now)
        else:
            store.add("host", f"server came back up without a clean shutdown; last seen alive {alive}", "CRASH", "bad", now)
        for k in ("lost", "aer", "stuck"):
            st.pop(k, None)
    st.update(boot=boot_id(), clean=False)
    watch, stop = Watcher(store, st), threading.Event()
    follow = JournalFollower(st.get("journal_us", int(now * 1e6)))
    docker = DockerFollower(st.get("docker_ns", int(now * 1e9)))
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    follow.start()
    docker.start()
    print("recording", flush=True)
    next_health = 0
    while not stop.is_set():
        now = time.time()
        steps = [lambda: tail_selftest(store, st), lambda: follow.drain(store, st), lambda: docker.drain(store, st),
                 lambda: tail_kaalia(store, st.setdefault("offsets", {})), lambda: watch.bindings(now, vm_running())]
        if now >= next_health:
            next_health = now + HEALTH_S
            steps.append(lambda: watch.health(now))
        for step in steps:
            try:
                step()
            except Exception as e:  # one unreadable file must not stop the recorder
                print(f"check failed: {type(e).__name__}: {e}", flush=True)
        st["alive"] = now
        try:
            save_state(st)
        except OSError as e:
            print(f"can't save state: {e}", flush=True)
        stop.wait(TICK_S)
    follow.close()
    follow.drain(store, st)
    docker.drain(store, st)
    st.update(clean=True, alive=time.time())
    save_state(st)


# ------------------------------------------------------------ report
def fmt(ts):
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


def setup_lines():
    cmdline = rd(ROOT + "/proc/cmdline")
    drv = re.search(r"Kernel Module\s+(?:for \S+\s+)?([\d.]+)", rd(ROOT + "/proc/driver/nvidia/version"))
    flags = [w for w in cmdline.split() if re.match(r"(amd_iommu|intel_iommu|iommu|nvidia[-_]drm\.modeset|pcie_aspm|vfio)", w)]
    modeset = rd(ROOT + "/sys/module/nvidia_drm/parameters/modeset")
    vms, slots = vm_running(), slot_names()
    up = float((rd(ROOT + "/proc/uptime") or "0").split()[0])
    lines = [f"kernel {rd(ROOT + '/proc/sys/kernel/osrelease') or '?'} · NVIDIA driver {drv.group(1) if drv else '?'} · up {int(up // 86400)}d {int(up % 86400 // 3600)}h",
             f"boot flags: {' '.join(flags) or 'no IOMMU flags'} · nvidia_drm modeset: {modeset or '?'}" + (" (Vast VMs need N)" if modeset == "Y" else ""),
             f"VMs running: {vms}"]
    cur = gpus()
    lines.append(f"GPUs on the PCIe bus: {len(cur)}")
    for a, g in cur.items():
        in_vm = vms and g["driver"] == "vfio-pci"
        slot = slots.get(a.rsplit(".", 1)[0])
        note = "in a VM" if in_vm else "ok" if g["driver"] == "nvidia" else "NOT usable for rentals right now"
        if g["driver"] == "nvidia":
            try:
                with open(g["dir"] + "/config", "rb") as f:
                    if f.read(4) == b"\xff\xff\xff\xff":
                        note = "NOT ANSWERING (off the bus)"
            except OSError:
                pass
        lines.append(f"  {a}" + (f" slot {slot}" if slot else "") + f"  driver {g['driver']}  {note}")
    return lines


def condense(ev):
    """Name containers where the rental is known, drop duplicates and fold repeats."""
    names, ends = {}, []
    for e in ev:
        for name, cid in re.findall(r"(C\.\d+)(?:: container | \()([0-9a-f]{12})", e["text"]):
            names[cid] = name
        m = re.search(r"\(([0-9a-f]{12})\) (was stopped|stopped by)", e["text"])
        if m:
            ends.append((m.group(1), e["ts"]))
    out = []
    for e in ev:
        m = re.match(r"container ([0-9a-f]{12}) (exited|was told to stop)", e["text"])
        if m:
            if any(c == m.group(1) and abs(t - e["ts"]) < 60 for c, t in ends):
                continue  # the Docker event says the same and more
            if m.group(1) in names:
                e = dict(e, text=e["text"].replace(f"container {m.group(1)}", f"{names[m.group(1)]} ({m.group(1)})", 1))
            elif m.group(2) == "exited":
                e = dict(e, text="unnamed container exited (Vast's own tests also show up like this)")
        if out and out[-1]["text"] == e["text"] and out[-1]["src"] == e["src"]:
            out[-1] = dict(out[-1], n=out[-1].get("n", 1) + 1, until=e["ts"])
        else:
            out.append(e)
    return out


def build_report(events, start, end, installed, journal_from=0):
    ev = sorted((e for e in events if start <= e["ts"] <= end), key=lambda e: e["ts"])
    out = [f"hostlog report · {socket.gethostname()} · {fmt(start)} to {fmt(end)} {time.strftime('%Z')}"]
    if not installed:
        out.append("(recorder not installed: this uses only what the server's own logs still have, so older exit codes are missing)")
    if journal_from > start + 60:
        out.append(f"(this server's system log only went back to {fmt(journal_from)}: Docker and service errors before that are gone)")
    out += ["", "LIKELY CAUSES"]
    by = {}
    for e in ev:
        by.setdefault(e["code"], []).append(e)
    found = [c for c in PRIORITY if c in by]
    if not found:
        out.append("  Nothing recognised as a fault in this period.")
    for i, c in enumerate(found, 1):
        es, (what, fix) = by[c], INFO[c]
        where = sorted({a.lower() for e in es for a in re.findall(r"\b(?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}(?:\.\d)?(?![\w:])", e["text"], re.I)
                        if not STAMP_RE.search(a)} if c not in ("OOM", "DISK", "DISK_FULL", "CRASH", "HANG", "START_FAIL", "SELF_EXIT") else [])
        nums = sorted({int(m.group(2)) for e in es for m in [XID_RE.search(e["text"])] if m}) if c.startswith("XID") else []
        out.append(f"  {i}. {what}")
        out.append(f"     {len(es)}x, last {fmt(es[-1]['ts'])}" + (f" · {', '.join(where[:8])}" if where else "")
                   + (" · " + ", ".join(f"Xid {n} ({XID.get(n, ('', 'see NVIDIA Xid list'))[1]})" for n in nums) if nums else ""))
        out.append(f"     {fix}")
    anchors = ("ENDED", "SELF_EXIT", "START_FAIL")
    lines = condense(ev)
    ends = [e for e in lines if e["code"] in anchors]
    if ends:
        out += ["", "RENTAL ENDS AND FAILED STARTS, with faults from 10 min before to 2 min after"]
        for e in ends[-20:]:
            out.append(f"  {fmt(e['ts'])} {e['text'][:200]}")
            near = [x for x in ev if e["ts"] - 600 <= x["ts"] <= e["ts"] + 120 and x["code"] in PRIORITY and x["code"] not in anchors]
            out += [f"      {fmt(x['ts'])} [{x['src']}] {x['text'][:200]}" for x in near[-8:]] or ["      no server fault logged"]
    out += ["", "SERVER NOW"] + ["  " + ln for ln in setup_lines()]
    out += ["", f"TIMELINE ({len(ev)} events" + (", newest 80 lines shown)" if len(lines) > 80 else ")")]
    out += [f"  {fmt(e['ts'])}{'~' if e.get('approx') else ' '} [{e['src']}] {e['text']}"
            + (f"  x{e['n']}, last {fmt(e['until'])}" if e.get("n") else "") for e in lines[-80:]]
    if any(e.get("approx") for e in lines[-80:]):
        out.append("  ~ = the log line has no time of its own; this is the file's last change")
    return "\n".join(out)


def report(args):
    end = time.time()
    if args.at:
        at = stamp(args.at + ":00" if args.at.count(":") == 1 else args.at)
        if at is None:
            sys.exit('--at needs local server time like "2026-12-28 21:30"')
        start, end = at - 3600, at + 1800
    else:
        start = end - args.hours * 3600
    installed = os.path.exists(EVENTS) or os.path.exists(STATE)
    if installed:
        events = read_events(start)
    else:
        store = Store()
        first, _ = journal_scan(store, start)
        dmesg_scan(store, start, first / 1e6 if first else end)
        tail_selftest(store, {})
        kaalia_scan(store, start)
        docker_scan(store, start, {})
        events = store.mem
    print(build_report(events, start, end, installed, load_state().get("journal_from", 0) if installed else 0))


# ------------------------------------------------------------ install
def install():
    os.makedirs("/opt/hostlog", exist_ok=True)
    src, dst = os.path.realpath(__file__), "/opt/hostlog/hostlog.py"
    if src != dst:
        shutil.copyfile(src, dst)
    os.chmod(dst, 0o755)
    if not os.path.lexists("/usr/local/bin/hostlog"):
        os.symlink(dst, "/usr/local/bin/hostlog")
    with open("/etc/systemd/system/hostlog.service", "w") as f:
        f.write(UNIT)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "stop", "hostlog"])
    # Import here rather than in the service, so a report run right after this is complete.
    print("Reading the server's existing logs, this can take a minute...", flush=True)
    os.nice(19)
    os.makedirs(DATA, mode=0o700, exist_ok=True)
    os.umask(0o077)
    st = load_state()
    import_history(st)
    save_state(st)
    for c in (["enable", "-q", "hostlog"], ["start", "hostlog"]):
        subprocess.run(["systemctl"] + c, check=True)
    time.sleep(2)
    ok = subprocess.run(["systemctl", "is-active", "-q", "hostlog"]).returncode == 0
    print(f"{socket.gethostname()}: " + ("hostlog is recording. See failures with: sudo hostlog report" if ok else
                                         "hostlog did NOT start. Check: journalctl -u hostlog -n 20"))
    sys.exit(0 if ok else 1)


def uninstall():
    subprocess.run(["systemctl", "disable", "-q", "--now", "hostlog"])
    for p in ("/etc/systemd/system/hostlog.service", "/usr/local/bin/hostlog", "/opt/hostlog/hostlog.py"):
        if os.path.lexists(p):
            os.unlink(p)
    subprocess.run(["systemctl", "daemon-reload"])
    print(f"hostlog removed. Recorded events are still in {DATA}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report")
    r.add_argument("--hours", type=float, default=24)
    r.add_argument("--at", help='local server time of a failure, e.g. "2026-12-28 21:30"')
    for c in ("run", "install", "uninstall"):
        sub.add_parser(c)
    args = ap.parse_args()
    if os.geteuid() != 0 and not ROOT:
        sys.exit("Run with sudo.")
    {"report": lambda: report(args), "run": run, "install": install, "uninstall": uninstall}[args.cmd]()


if __name__ == "__main__":
    main()
