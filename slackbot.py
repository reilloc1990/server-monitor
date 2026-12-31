"""Slack commands for the monitor: /monitor pause | resume | paused | advise | status | help.

Uses Slack Socket Mode, so the VM needs no public URL or open port: the bot opens an outbound
connection to Slack. Runs in a background thread inside the monitor process.

Needs SLACK_BOT_TOKEN (xoxb-...) and SLACK_APP_TOKEN (xapp-..., scope connections:write), and the
`slack_bolt` package (install.sh installs it). Only Slack users listed in SLACK_ALLOWED_USERS
(comma-separated member IDs like U012ABCDEF) can run commands; anyone else is told their ID.
"""
import os
import threading
import time

try:
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler
except ImportError:
    App = SocketModeHandler = None

HELP = """*Server monitor commands*
• `/monitor pause TC192-00012 4h swapping GPU 3`: pause alerts (30m, 4h, 2d or forever; default 4h). Several: `TC192-00011,TC192-00012`
• `/monitor resume TC192-00012`: resume alerts
• `/monitor paused`: list paused machines
• `/monitor status TC192-00012`: current problems, IP and rental state
• `/monitor list`: every machine, its rental status and whether renters can see it in Vast search
• `/monitor rented`: machines rented on Vast right now
• `/monitor idle`: machines NOT rented on Vast, how long idle, and why if there's an error
• `/monitor advise TC192-00012`: ask the AI helper for a fix plan"""


def enabled():
    return App is not None and bool(os.environ.get("SLACK_BOT_TOKEN")) and bool(os.environ.get("SLACK_APP_TOKEN"))


def allowed_users():
    return {u.strip() for u in os.environ.get("SLACK_ALLOWED_USERS", "").split(",") if u.strip()}


def handle(text, user_id, user_name, api, reply):
    """Run one command. reply(text) posts the answer; may be called more than once (advise)."""
    if user_id not in allowed_users():
        reply(f"Sorry, you're not on the monitor's allowed list. Ask an admin to add your Slack ID "
              f"`{user_id}` to SLACK_ALLOWED_USERS on the monitor VM.", private=True)
        return
    words = (text or "").split()
    cmd = words[0].lower() if words else "help"
    args = words[1:]

    if cmd == "paused":
        live = api.paused_now()
        reply("No machines paused." if not live else "⏸️ *Paused*\n" + "\n".join(
            f"• *{sn}*: {left}" + (f" ({why})" if why else "") for sn, left, why in live))
        return

    lists = {"list": "all", "all": "all", "rented": "rented",
             "idle": "idle", "unrented": "idle", "notrented": "idle", "free": "idle"}
    if cmd in lists:
        reply(api.rentals(lists[cmd]))
        return

    if cmd in ("pause", "resume", "status", "advise"):
        if not args:
            reply(f"Which machine? For example `/monitor {cmd} TC192-00012`.", private=True)
            return
        serials = [api.serial_of(s) for s in args[0].split(",")]
        unknown = [s for s in serials if not api.known(s)]
        if unknown:
            reply(f"I don't know {', '.join(unknown)}. Serials look like TC192-00012.", private=True)
            return
    else:
        reply(HELP, private=True)
        return

    if cmd == "pause":
        secs, rest = 4 * 3600, args[1:]
        if rest:
            try:
                secs = api.parse_duration(rest[0])
                rest = rest[1:]
            except ValueError:
                pass
        reason = " ".join(rest)
        api.pause(serials, secs, reason, by=user_name)
        how = "until resumed" if secs is None else f"for {api.dur(secs)}"
        reply(f"⏸️ {user_name} paused alerts for {', '.join(serials)} {how}" + (f": {reason}" if reason else "."))
    elif cmd == "resume":
        done = api.resume(serials)
        reply(f"▶️ {user_name} resumed alerts for {', '.join(done)}." if done
              else f"{', '.join(serials)} wasn't paused.")
    elif cmd == "status":
        reply("\n\n".join(api.status(s) for s in serials))
    elif cmd == "advise":
        if not api.advisor_enabled():
            reply("The AI helper is off. Set ANTHROPIC_API_KEY on the monitor VM to turn it on.", private=True)
            return
        reply(f"🤖 Looking into {', '.join(serials)}. This can take a minute or two.")

        def work():
            for s in serials:
                try:
                    advice = api.advise(s)
                except Exception as e:
                    advice = None
                    print(f"slack advise failed for {s}: {e}", flush=True)
                reply(f"🤖 *{s}* suggested fix\n{advice}" if advice
                      else f"🤖 Couldn't get advice for {s} right now. Check the monitor log.")
        threading.Thread(target=work, daemon=True).start()


def start(api):
    """Connect to Slack in a background thread. Returns True if started."""
    if not enabled():
        return False
    app = App(token=os.environ["SLACK_BOT_TOKEN"])

    @app.command("/monitor")
    def on_command(ack, command, respond):
        ack()

        def reply(text, private=False):
            # Slack mrkdwn bolds with single asterisks.
            respond(text=text.replace("**", "*"), response_type="ephemeral" if private else "in_channel")

        handle(command.get("text", ""), command.get("user_id", ""), command.get("user_name", "someone"),
               api, reply)

    def run():
        while True:  # the handler reconnects on its own; this guards against a crash on start
            try:
                SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).start()
            except Exception as e:
                print(f"slack bot stopped: {e}; retrying in 60s", flush=True)
                time.sleep(60)

    threading.Thread(target=run, daemon=True, name="slackbot").start()
    return True
