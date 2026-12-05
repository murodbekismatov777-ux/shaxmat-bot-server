# Shaxmat Liga — Online Chess service (isolated foundation)

This service is intentionally separate from the existing Telegram bot process and the current Mini App. It does not change the existing `chess/state` schema except for setting the official match's existing `week.matches[].r` field after a server-validated game ends.

## Render service

Create a **new Web Service** from this repository and select branch `feature/online-chess`.

- Runtime: Python
- Build command: `pip install -r requirements-online-chess.txt`
- Start command: `uvicorn online_chess:app --host 0.0.0.0 --port $PORT`
- Environment variables: reuse the existing bot service's `BOT_TOKEN` and `FIREBASE_JSON` values.

Do not replace or modify the existing bot service. Keep this service at one instance until a shared realtime connection layer is introduced.

## Current foundation

- Verifies Telegram Mini App `initData` server-side with the bot token.
- Allows only the two players already assigned to an unfinished, non-friendly weekly match.
- Creates one deterministic game document per official week/match; it cannot create extra league matches.
- Starts only after both assigned players join.
- Uses python-chess on the server for legal move validation.
- Uses a 5+0 clock measured by server time.
- Stores game state in Firestore and writes the existing weekly match result exactly once when the game finishes.
- Supports reconnecting to the same persisted game and resignation.

## Not yet connected to the Mini App

The production Mini App has not been changed. The next stage is to add the polished board UI and connect it to this service only after the new Render service is deployed and its health endpoint is verified. Until then, current manual league reporting remains unchanged.

## Important deployment note

Firestore Admin credentials are server-only. Never put `BOT_TOKEN`, `FIREBASE_JSON`, or service-account credentials in the browser. Configure Firestore access and Render environment variables before exposing the endpoint to players.
