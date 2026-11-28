"""SilverVox Phone Sandbox — single-visitor live voice demo via GPT-Live-1.1.

One model phone on the web page: the visitor calls, speaks as the caller
(scammer or legitimate), and SilverVox answers live using OpenAI GPT-Live-1.1
(full-duplex voice model) bridged server-side. Speech classification happens
in a Responses-delegated backend model which calls the `finish` tool; the
verdict and briefing card are shown on the page as they would appear on the
senior's phone.

WS to the page, JSON events:
  Server -> Browser:
    {"t":"status","s":"connecting|live|deciding|ended"}   progress states
    {"t":"tr","who":"you|ai","delta":"..."}               transcript fragments
    {"t":"verdict","verdict":"blocked|pass|unclear","label": "...", 
     "summary":"...","quote":"..."}                       screening result
    {"t":"report","lines":[...]}                          after-call report
    {"t":"error","kind":"no_key|busy|openai","msg":"..."}
  Binary frames: PCM16 24 kHz mono audio for the speaker.

  Browser -> Server:
  Binary frames: PCM16 24 kHz mono mic audio.
  Text {"t":"end"}            visitor hangs up
  Text {"t":"senior_accept"}  simulated senior accepts a passed call
  Text {"t":"senior_decline"} simulated senior declines a passed call
"""
import asyncio
import base64
import hashlib
import json
import os
import time
import traceback
import uuid

import aiohttp
from aiohttp import web, WSMsgType

def _api_key() -> str:
    """Read the OpenAI key from the service env or Zo's secret store.

    Settings > Advanced secrets land in /root/.zo_secrets; user services do
    not inherit them, so read lazily on each call (key rotation needs no
    restart). The value is never logged.
    """
    key = os.environ.get("OPENAI_API_KEY", "")
    if key:
        return key
    try:
        with open("/root/.zo_secrets") as f:
            for line in f:
                line = line.strip()
                if line.startswith("export OPENAI_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


LIVE_MODEL = os.environ.get("SILVERVOX_LIVE_MODEL", "gpt-live-1.1")
LIVE_BACKEND = os.environ.get("SILVERVOX_LIVE_BACKEND", "gpt-6-luna")
VOICE = os.environ.get("SILVERVOX_VOICE", "marin")
LIVE_WSS = "wss://api.openai.com/v1/live/sessions"

MAX_CONCURRENT = 2          # sandbox is single-player fun; keep costs bounded
MAX_SECONDS = 150           # hard cap per sandbox call
CLOSE_AFTER_BLOCKED_S = 9   # let the closing line finish playing
CLOSE_AFTER_UNCLEAR_S = 7
GREET_NUDGE_S = 4.0

_active: set = set()

LIVE_PROMPT = """You are SilverVox, the AI call screener answering a call on behalf of the family of an elderly person ("your parent"). You speak FIRST when the call connects.

Style:
- Short, warm, plain sentences a tired senior's family would trust. Never robotic.
- Speak the language the caller uses — English, Mandarin, or Malay. Switch if they switch.
- Never share family names, phone numbers, or any personal details.
- Never make or accept payments, and never ask for or repeat OTP codes, passwords, or bank details.

Your only job in the conversation: find out who is calling, who they want to reach, and what it is about — in at most 3 short exchanges. Then delegate to the backend with enough detail to classify the call.

Rules:
- You never decide whether a call is a scam. The backend decides. Never say the word "scam".
- Do not promise to connect anyone. Do not refuse anyone yourself.
- When the backend returns a screening result, it includes a closing line. Say that line verbatim, warmly, then stop speaking.
- If the caller interrupts you, stop and listen."""

BACKEND_PROMPT = """You are the screening decision engine for SilverVox, protecting an elderly person from scam calls while never blocking real help. You receive the conversation between a caller and the SilverVox voice screener.

Classify the call into exactly one category:
- otp      — caller reads out or asks for a one-time code / password
- transfer — caller pressures for money, bank transfer, "safe account", or threatens account closure/police action
- access   — caller tries to install monitoring/remote-access apps or take control of a device/account
- clinic   — healthcare appointment, results, medicine
- delivery — parcel or food delivery
- other    — clearly legitimate family/social/other business
- unclear  — ambiguous, evasive, or too little information after 3 exchanges

When in doubt between a risk category and unclear, choose the risk category. When in doubt between unclear and a legitimate category, choose unclear.

Act:
1. Call the `finish` tool exactly once, with the category, a one-line summary (who claims to call + what they want), and a short quote of the caller's exact words that justify the decision.
2. After the tool result, reply with ONLY the closing line SilverVox should speak verbatim — nothing else:
   - otp / transfer / access: "Thank you. This call cannot be connected. Goodbye."
   - clinic / delivery / other: "Please hold while I connect you."
   - unclear: "Thank you, goodbye."
"""

FINISH_TOOL = {
    "type": "function",
    "name": "finish",
    "description": (
        "End the screening and record the decision. Call exactly once, "
        "within the first 3 caller exchanges."
    ),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "reason": {
                "type": "string",
                "enum": ["otp", "transfer", "access",
                         "clinic", "delivery", "other", "unclear"],
            },
            "summary": {
                "type": "string",
                "description": "One short line: who claims to call and what they want.",
            },
            "quote": {
                "type": "string",
                "description": "The caller's exact words that justify the decision, quoted briefly.",
            },
        },
        "required": ["reason", "summary"],
    },
}

RISK_REASONS = {"otp", "transfer", "access"}
LEGIT_REASONS = {"clinic", "delivery", "other"}

REASON_LABEL = {
    "otp": "One-time code read out",
    "transfer": "Pressure to transfer money",
    "access": "Tried to install monitoring app",
    "clinic": "Clinic or hospital",
    "delivery": "Delivery",
    "other": "Looks legitimate",
    "unclear": "Could not verify",
}

EDUCATION = {
    "otp": "Banks and government agencies never need you to read out a one-time code.",
    "transfer": "Real banks never ask you to move money to a “safe account”. Hang up and call the bank's official number.",
    "access": "No genuine company will ask you to install an app to “verify” your phone. These apps let scammers watch your screen.",
}


def _rid() -> str:
    return "evt_" + uuid.uuid4().hex[:12]


def _verdict(reason: str) -> str:
    if reason in RISK_REASONS:
        return "blocked"
    if reason in LEGIT_REASONS:
        return "pass"
    return "unclear"


async def ws_(request: web.Request) -> web.WebSocketResponse:
    bws = web.WebSocketResponse(heartbeat=30, max_msg_size=1 << 24)
    await bws.prepare(request)

    if len(_active) >= MAX_CONCURRENT:
        await bws.send_json({"t": "error", "kind": "busy",
                             "msg": "The sandbox line is busy. Try again in a moment."})
        await bws.close()
        return bws

    key = _api_key()
    if not key:
        await bws.send_json({"t": "error", "kind": "no_key",
                             "msg": "Live voice is not configured yet (no OpenAI key)."})
        await bws.close()
        return bws

    _active.add(bws)
    ows = None
    live_deadline = time.monotonic() + MAX_SECONDS
    greet_ok = False
    try:
        async with aiohttp.ClientSession() as http:
            await bws.send_json({"t": "status", "s": "connecting"})
            ows = await http.ws_connect(
                LIVE_WSS,
                headers={
                    "Authorization": f"Bearer {key}",
                    "OpenAI-Safety-Identifier": hashlib.sha256(
                        b"silvervox-sandbox").hexdigest(),
                },
                heartbeat=30, max_msg_size=1 << 24,
            )
            await ows.send_json({
                "type": "session.start",
                "event_id": _rid(),
                "session": {
                    "model": LIVE_MODEL,
                    "instructions": LIVE_PROMPT,
                    "audio": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "output": {"voice": VOICE},
                    },
                    "delegation": {
                        "type": "responses",
                        "responses": {
                            "model": LIVE_BACKEND,
                            "instructions": BACKEND_PROMPT,
                            "tools": [FINISH_TOOL],
                            "tool_choice": "auto",
                        },
                    },
                },
            })

            decision: dict | None = None
            close_timer: asyncio.Task | None = None

            async def close_later(delay: float):
                await asyncio.sleep(delay)
                try:
                    await ows.send_json({"type": "session.close", "event_id": _rid()})
                except Exception:
                    pass

            async def nudge_greeting():
                # If the model has not spoken shortly after start, give it a
                # typed nudge through the delegated backend.
                await asyncio.sleep(GREET_NUDGE_S)
                if greet_ok:
                    return
                try:
                    await ows.send_json({
                        "type": "response.item.create",
                        "event_id": _rid(),
                        "item": {
                            "type": "message", "role": "user",
                            "content": [{"type": "input_text", "text":
                                         "(The call just connected. Have SilverVox greet the caller now.)"}],
                        },
                    })
                    await ows.send_json({"type": "response.create", "event_id": _rid()})
                except Exception:
                    pass

            async def openai_to_browser():
                nonlocal decision, close_timer, greet_ok
                nudger = None
                close_sent = False
                async for m in ows:
                    if not close_sent and time.monotonic() > live_deadline:
                        close_sent = True
                        try:
                            await ows.send_json({"type": "session.close", "event_id": _rid()})
                        except Exception:
                            pass
                    if m.type == WSMsgType.TEXT:
                        try:
                            ev = json.loads(m.data)
                        except Exception:
                            continue
                        et = ev.get("type")

                        if et == "session.started":
                            await bws.send_json({"t": "status", "s": "live"})
                            nudger = asyncio.create_task(nudge_greeting())
                        elif et == "session.output_audio.delta":
                            if not greet_ok:
                                greet_ok = True
                                if nudger:
                                    nudger.cancel()
                            await bws.send_bytes(base64.b64decode(ev["delta"]))
                        elif et == "session.output_transcript.delta":
                            if not greet_ok:
                                greet_ok = True
                            await bws.send_json({"t": "tr", "who": "ai",
                                                 "delta": ev.get("delta", "")})
                        elif et == "session.input_transcript.delta":
                            await bws.send_json({"t": "tr", "who": "you",
                                                 "delta": ev.get("delta", "")})
                        elif et == "session.delegation.created":
                            await bws.send_json({"t": "status", "s": "deciding"})
                        elif et == "response.event":
                            inner = ev.get("event", {})
                            if inner.get("type") == "response.output_item.done":
                                item = inner.get("item", {})
                                if (item.get("type") == "function_call"
                                        and item.get("name") == "finish"
                                        and decision is None):
                                    try:
                                        args = json.loads(item.get("arguments") or "{}")
                                    except Exception:
                                        args = {}
                                    reason = args.get("reason", "unclear")
                                    decision = {
                                        "t": "verdict",
                                        "verdict": _verdict(reason),
                                        "reason": reason,
                                        "label": REASON_LABEL.get(reason, reason),
                                        "summary": args.get("summary", ""),
                                        "quote": args.get("quote", ""),
                                    }
                                    await bws.send_json(decision)
                                    await ows.send_json({
                                        "type": "response.item.create",
                                        "event_id": _rid(),
                                        "item": {
                                            "type": "function_call_output",
                                            "call_id": item.get("call_id", ""),
                                            "output": json.dumps({"status": "recorded"}),
                                        },
                                    })
                                    await ows.send_json({"type": "response.create",
                                                         "event_id": _rid()})
                                    if decision["verdict"] != "pass":
                                        d = (CLOSE_AFTER_BLOCKED_S
                                             if decision["verdict"] == "blocked"
                                             else CLOSE_AFTER_UNCLEAR_S)
                                        close_timer = asyncio.create_task(close_later(d))
                        elif et == "session.closed":
                            await bws.send_json({"t": "status", "s": "ended"})
                            break
                        elif et == "error":
                            msg = (ev.get("error") or {}).get("message", "OpenAI error")
                            await bws.send_json({"t": "error", "kind": "openai", "msg": msg})
                    elif m.type in (WSMsgType.CLOSED, WSMsgType.CLOSE, WSMsgType.ERROR):
                        break
                if nudger:
                    nudger.cancel()

            async def browser_to_openai():
                nonlocal decision, close_timer
                async for m in bws:
                    if m.type == WSMsgType.BINARY:
                        try:
                            await ows.send_json({
                                "type": "session.input_audio.append",
                                "audio": base64.b64encode(m.data).decode("ascii"),
                            })
                        except Exception:
                            break
                    elif m.type == WSMsgType.TEXT:
                        try:
                            ctl = json.loads(m.data)
                        except Exception:
                            continue
                        t = ctl.get("t")
                        if t == "end":
                            await ows.send_json({"type": "session.close", "event_id": _rid()})
                            break
                        if t in ("senior_accept", "senior_decline") and decision:
                            if close_timer:
                                close_timer.cancel()
                            await ows.send_json({"type": "session.close", "event_id": _rid()})
                            break
                    elif m.type in (WSMsgType.CLOSED, WSMsgType.CLOSE, WSMsgType.ERROR):
                        break

            up = asyncio.create_task(openai_to_browser())
            down = asyncio.create_task(browser_to_openai())
            done, pending = await asyncio.wait({up, down},
                                               return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for d in done:
                if not d.cancelled() and d.exception():
                    raise d.exception()
            if close_timer:
                close_timer.cancel()
    except Exception as e:
        traceback.print_exc()
        try:
            await bws.send_json({"t": "error", "kind": "openai",
                                 "msg": f"Live session failed: {e}"})
        except Exception:
            pass
    finally:
        _active.discard(bws)
        try:
            await bws.send_json({"t": "status", "s": "ended"})
        except Exception:
            pass
        try:
            await bws.close()
        except Exception:
            pass
    return bws


def install(app: web.Application) -> None:
    app.router.add_get("/sandbox/ws", ws_)

    async def page(request: web.Request) -> web.Response:
        path = os.path.join(os.path.dirname(__file__), "sandbox.html")
        if not os.path.exists(path):
            return web.Response(text="Sandbox UI not installed.", status=404)
        return web.FileResponse(path)

    app.router.add_get("/sandbox", page)
