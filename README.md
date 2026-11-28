# SilverVox — cellular screening pilot

[Private screening room](https://silvervox-zzxc.zo.computer). The browser demo uses scripted calls, not a microphone or GPT; Listen uses the device’s installed voices. Choose caller and senior languages independently. Scripted reports stay in local browser storage.
## Model phone sandbox (`/sandbox`)
A single live phone on the web page. The visitor presses Answer, speaks as the caller (scammer, clinic, delivery), and SilverVox answers in real time using OpenAI **GPT-Live-1.1** (full-duplex voice, PCM16 24 kHz over a server-side WebSocket bridge in `sandbox.py`). A Responses-delegated backend model (`gpt-6-luna`) classifies the call and calls the `finish` tool; the page shows the senior's verdict card, education line, and after-call report as the real app would. Audio is relayed, never stored.

Requires `OPENAI_API_KEY` in service secrets. Without it the page loads and shows a “not configured” note. Optional overrides: `SILVERVOX_LIVE_MODEL` (default `gpt-live-1.1`), `SILVERVOX_LIVE_BACKEND` (default `gpt-6-luna`), `SILVERVOX_VOICE` (default `marin`). Limits: 2 concurrent sandbox calls, 150 s per call. Cost is per minute of live audio plus backend tokens; keep the page private.

## Model phone sandbox (`/sandbox`)
A live voice demo of the same screening flow, no phone line needed. The visitor presses Answer, speaks as the caller into the mic, and SilverVox answers in full duplex using OpenAI **GPT-Live-1.1** (`wss://api.openai.com/v1/live/sessions`, PCM16 24 kHz in and out). A Responses-delegated backend model (`gpt-6-luna`) reads the live conversation, classifies it and calls the `finish` tool; the page renders the verdict card the senior would see (blocked / passed / could not verify), then a short after-call report.

- Requires `OPENAI_API_KEY` in service secrets. Until it is set, `/sandbox` loads but Answer shows a “not configured” note and `GET /healthz` reports `live:false`.
- Optional overrides: `SILVERVOX_LIVE_MODEL` (default `gpt-live-1.1`), `SILVERVOX_LIVE_BACKEND` (default `gpt-6-luna`), `SILVERVOX_VOICE` (default `marin`).
- Guard rails: 2 concurrent calls, 150 s per call, audio relayed only in memory; no audio or transcripts are stored server-side. Reports stay in the browser's local storage, like the scripted demo.
- Headphones are recommended to avoid echo; browser echo cancellation is requested.
- Files: `sandbox.py` (server bridge, WS at `/sandbox/ws`), `sandbox.html` (phone UI), installed from `server.py`.

## Real phone architecture (implemented; not carrier-tested)
Caller dials a dedicated Twilio voice number using the normal phone dialler. Twilio streams G.711 audio to the Python service, which relays it to OpenAI Realtime. A constrained model decision selects a risk reason, routine purpose, or uncertainty. The service, not the model, chooses what number to dial. Suspected scams end without ringing the senior. A signed final call-status callback creates one plain-language SQLite report. A caller who simply disconnects gets no scam report. No raw audio, names, numbers or transcripts are stored by this app; providers process audio separately. Live reports are stored in the project database, not the browser demo. No SMS/Telegram delivery is enabled.

For handoff, Twilio rings a separate cellular number and plays a private purpose briefing, noting the identity is unverified. Only pressing 1 connects. Decline, voicemail, and timeout do not consent. A service/AI timeout routes as uncertain, never as known safe. The live briefing uses limited purpose categories rather than repeating arbitrary caller statements. The code does not access handset contacts, intercept an existing SIM’s calls or forward only unknown numbers by itself. Do not unconditionally forward a number back to itself. To keep the senior’s existing public number, obtain carrier-supported routing and a distinct non-forwarded destination before changing any settings.

## Pilot setup
- Python 3.11+, aiohttp 3.x; `python server.py` serves `PORT` (default 4876). `python -m unittest -v` runs offline callback tests.
- Keep the demo private. Use a separate operator-approved public HTTPS/WSS pilot endpoint. Set `PUBLIC_BASE_URL` to the exact external HTTPS origin, `TWILIO_NUMBER` and `SENIOR_MOBILE` to different E.164 numbers, `SENIOR_LANGUAGE` to `en`, `zh`, or `ms`. Supply `OPENAI_API_KEY`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` via service secrets; never commit credentials. `SILVERVOX_DB` overrides the database path.
- In Twilio configure **incoming voice** POST `/voice/incoming` and **call status changes** POST `/voice/status`. The latter is required for reports. The service derives `/media` (WSS) and other callbacks automatically. Enable the intended destination in voice geo permissions. Verify trial restrictions, number eligibility, voice/language availability, call budget, and consent with pilot participants. No real number has been purchased or configured here.
- Inspect local reports with `sqlite3 calls.sqlite3 'SELECT created,lang,report FROM calls WHERE report IS NOT NULL ORDER BY created DESC;'` (times UTC). Limit database access and set a pilot retention/deletion policy. Do not expose the database as a web asset.
- Acceptance test on two consenting mobile phones: immediate hang-up (no ring/report), explicit code request (no ring; exactly one report after disconnect), clinic appointment (caller cannot hear briefing; 1 connects, 2 and silence do not). Repeat in all three languages. Test mixed-language interruptions and benign mentions such as “never share a code”; measure end-of-turn latency and wrong-block rates before inviting real users. Do not treat this prototype as the sole protection for an essential line.

Provider references: [OpenAI Realtime](https://developers.openai.com/api/docs/guides/realtime-conversations), [Twilio streams](https://www.twilio.com/docs/voice/twiml/stream), [private call screening](https://www.twilio.com/docs/voice/twiml/number).
