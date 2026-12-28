"""AI fix advisor: when the monitor raises an error alert, ask Claude how to fix it.

Runs in a background thread so a slow answer never delays the next poll.
Enabled only when ANTHROPIC_API_KEY is set and the `anthropic` package is installed
(install.sh sets both up). Each (server, problem) pair is analysed at most once per
ADVISOR_COOLDOWN_H hours, so a flapping machine doesn't run up the bill.
"""
import json
import os
import queue
import threading
import time

try:
    import anthropic
except ImportError:  # monitor still works without the advisor
    anthropic = None

MODEL = os.environ.get("ADVISOR_MODEL", "claude-opus-5-6")
EFFORT = os.environ.get("ADVISOR_EFFORT", "high")
COOLDOWN_S = float(os.environ.get("ADVISOR_COOLDOWN_H", "24")) * 3600
WEB_SEARCH = os.environ.get("ADVISOR_WEB_SEARCH", "1") == "1"

SYSTEM = """You are a senior operations engineer for Terra Compute, a company that hosts GPU servers.
Every server has a Terra serial like TC192-00008 (TC192 = 8x RTX 4090, TC256 = 8x RTX 5090,
TC384/TC576 = RTX PRO 5000 or L40S, TC768 = RTX PRO 6000). All servers are provisioned bare metal on
Hydra Host (Brokkr), which also rents them on long-term contracts; some are passed through to the
Vast.ai marketplace for on-demand rental. The business goal is to keep as many machines rented as
possible, so errors that stop rentals, hide a machine from Vast search, or end rentals early matter most.

You receive one alert plus the raw data both platforms report for that server. Reply with a short,
practical fix plan for the on-call technician, formatted for Slack/Discord (no tables, no headings,
**bold** allowed, under 200 words):
1. **Likely cause**: one or two sentences, saying how sure you are.
2. **Fix**: numbered steps with exact shell commands where useful (Ubuntu host running the Vast daemon).
3. **Renter impact**: whether the fix needs the machine idle or a reboot, and whether it is safe while rented.
4. **Priority**: now / when the rental ends / monitor only.
Base this only on the data given and well-known behaviour of NVIDIA drivers, Docker/CDI, and the Vast
host software. If the data is not enough to tell, say what to check first instead of guessing."""

_q = queue.Queue()
_recent = {}  # (serial, problem) -> last time advised
_lock = threading.Lock()
_send = None
_client = None


def enabled():
    return anthropic is not None and bool(os.environ.get("ANTHROPIC_API_KEY"))


def start(send_alert):
    """Start the worker thread. send_alert(text) posts to Slack/Discord."""
    global _send, _client
    if not enabled():
        return False
    _send = send_alert
    _client = anthropic.Anthropic(max_retries=3)
    threading.Thread(target=_worker, daemon=True, name="advisor").start()
    return True


def request(serial, problem, alert_text, context):
    """Queue an analysis. context: dict of raw platform data for this server."""
    if not _client:
        return
    key = (serial, problem[:200])
    with _lock:
        if time.time() - _recent.get(key, 0) < COOLDOWN_S:
            return
        _recent[key] = time.time()
    _q.put((serial, alert_text, context))


def _worker():
    while True:
        serial, alert_text, context = _q.get()
        try:
            advice = ask(alert_text, context)
            if advice:
                _send(f"🤖 **{serial}** suggested fix\n{advice}")
        except Exception as e:  # never let the advisor take down the monitor
            print(f"advisor failed for {serial}: {e}", flush=True)


def ask(alert_text, context):
    """One Claude call; returns the advice text (or None)."""
    client = _client or anthropic.Anthropic(max_retries=3)
    user = (f"Alert:\n{alert_text}\n\nServer data (JSON):\n"
            f"{json.dumps(context, indent=1, sort_keys=True, default=str)}")
    messages = [{"role": "user", "content": user}]
    tools = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 3}] if WEB_SEARCH else []
    for _ in range(4):  # a server-tool turn can pause; resume it a few times
        kwargs = dict(
            model=MODEL,
            max_tokens=16000,
            system=SYSTEM,
            output_config={"effort": EFFORT},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=messages,
        )
        if tools:
            kwargs["tools"] = tools
        try:
            resp = client.beta.messages.create(**kwargs)
        except anthropic.AuthenticationError:
            print("advisor: ANTHROPIC_API_KEY was rejected", flush=True)
            return None
        except anthropic.RateLimitError:
            print("advisor: rate limited, skipping this one", flush=True)
            return None
        except anthropic.APIStatusError as e:
            print(f"advisor: API error {e.status_code}: {e.message}", flush=True)
            return None
        except anthropic.APIConnectionError as e:
            print(f"advisor: can't reach the Claude API: {e}", flush=True)
            return None
        if resp.stop_reason == "pause_turn":
            messages = messages + [{"role": "assistant", "content": resp.content}]
            continue
        if resp.stop_reason == "refusal":
            return None
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return text[:1800] or None
    return None
