import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl

import chess
import firebase_admin
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import credentials, firestore

BOT_TOKEN = os.environ.get("BOT_TOKEN")
FIREBASE_JSON = os.environ.get("FIREBASE_JSON")
db = None
state_ref = None


def ensure_firebase():
    global db, state_ref
    if not BOT_TOKEN or not FIREBASE_JSON:
        raise HTTPException(503, "Server sozlamalari tugallanmagan. Administrator Render Environment'da BOT_TOKEN va FIREBASE_JSON ni kiritsin.")
    if db is None:
        try:
            if not firebase_admin._apps:
                firebase_admin.initialize_app(credentials.Certificate(json.loads(FIREBASE_JSON)))
            db = firestore.client()
            state_ref = db.document("chess/state")
        except Exception:
            raise HTTPException(503, "Firebase ulanish sozlamasi noto'g'ri. Administrator Render Environment'ni tekshirsin.")
    return db

app = FastAPI(title="Shaxmat Liga Online Chess", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

TIME_CONTROL_MS = 30 * 60 * 1000  # 30+0
MAX_AUTH_AGE_SECONDS = 24 * 60 * 60
connections = defaultdict(set)


def verify_telegram_init_data(init_data: str) -> dict:
    if not BOT_TOKEN:
        raise HTTPException(503, "Server sozlamalari hali yakunlanmagan.")
    if not init_data or len(init_data) > 8192:
        raise HTTPException(401, "Telegram sessiyasi topilmadi. Mini App ichidan kiring.")
    values = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = values.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Telegram imzo ma'lumoti yo'q.")
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise HTTPException(401, "Telegram sessiyasi tasdiqlanmadi.")
    try:
        auth_date = int(values.get("auth_date", "0"))
        user = json.loads(values.get("user", "{}"))
        telegram_id = str(user["id"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise HTTPException(401, "Telegram foydalanuvchi ma'lumoti noto'g'ri.")
    if auth_date > int(time.time()) + 60 or int(time.time()) - auth_date > MAX_AUTH_AGE_SECONDS:
        raise HTTPException(401, "Telegram sessiyasi eskirgan. Mini App'ni qayta oching.")
    return {"tg": telegram_id, "user": user}


def player_for_tg(data: dict, telegram_id: str) -> dict:
    player = next((p for p in data.get("players", []) if str(p.get("tg")) == telegram_id), None)
    if not player:
        raise HTTPException(403, "Bu Telegram hisobi Shaxmat Liga o'yinchisiga ulanmagan.")
    return player


def safe_game_id(week_number, match_id):
    raw_match = str(match_id)
    match_part = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_match)[:48]
    suffix = hashlib.sha256(raw_match.encode("utf-8")).hexdigest()[:12]
    return f"week_{week_number}_match_{match_part}_{suffix}"


def get_official_match(data: dict, week_number: int, match_id: str, telegram_id: str):
    week = data.get("week") or {}
    if week.get("done") or int(week.get("n", -1)) != int(week_number):
        raise HTTPException(409, "Bu haftalik turnir faol emas.")
    player = player_for_tg(data, telegram_id)
    match = next((m for m in week.get("matches", []) if str(m.get("id")) == str(match_id)), None)
    if not match or match.get("f"):
        raise HTTPException(404, "Jadvalda bunday rasmiy match yo'q.")
    try:
        scheduled_day = int(match.get("d", 0))
    except (TypeError, ValueError):
        raise HTTPException(409, "Match kuni jadvalda noto'g'ri ko'rsatilgan.")
    if datetime.now(ZoneInfo("Asia/Tashkent")).weekday() < scheduled_day:
        raise HTTPException(409, "Bu match kuni hali kelmagan.")
    if str(player.get("id")) not in (str(match.get("a")), str(match.get("b"))):
        raise HTTPException(403, "Bu match sizga biriktirilmagan.")
    if match.get("r"):
        raise HTTPException(409, "Bu match natijasi allaqachon qayd etilgan.")
    return player, match


def public_state(game: dict) -> dict:
    result = {k: game.get(k) for k in (
        "id", "week", "match_id", "status", "white", "black", "fen",
        "moves", "result", "reason", "version"
    )}
    result["clock"] = dict(game.get("clock") or {})
    if game.get("status") == "active":
        elapsed = max(0, int((time.time() - float(game.get("turn_started_at", time.time()))) * 1000))
        turn = game.get("turn", "white")
        result["clock"][turn] = max(0, int(result["clock"].get(turn, 0)) - elapsed)
    return result


def join_game_transaction(week_number, match_id, telegram_id):
    game_id = safe_game_id(week_number, match_id)
    game_ref = db.collection("online_chess_games").document(game_id)
    transaction = db.transaction()

    @firestore.transactional
    def apply(tx):
        state_snap = state_ref.get(transaction=tx)
        if not state_snap.exists:
            raise HTTPException(404, "Liga bazasi topilmadi.")
        data = state_snap.to_dict() or {}
        player, match = get_official_match(data, week_number, match_id, telegram_id)
        game_snap = game_ref.get(transaction=tx)
        now = time.time()
        if not game_snap.exists:
            game = {
                "id": game_id, "week": int(week_number), "match_id": str(match_id),
                "white": str(match["a"]), "black": str(match["b"]),
                "ready": [], "status": "waiting", "fen": chess.STARTING_FEN,
                "moves": [], "turn": "white",
                "clock": {"white": TIME_CONTROL_MS, "black": TIME_CONTROL_MS},
                "turn_started_at": None, "created_at": firestore.SERVER_TIMESTAMP,
                "version": 0, "result": None, "reason": None, "league_applied": False,
            }
        else:
            game = game_snap.to_dict() or {}
            if game.get("status") == "finished":
                raise HTTPException(409, "Bu partiya yakunlangan.")
            if game.get("white") != str(match["a"]) or game.get("black") != str(match["b"]):
                raise HTTPException(409, "Match juftligi o'zgargan. Yangi partiya ochib bo'lmaydi.")
        ready = set(str(x) for x in game.get("ready", []))
        ready.add(str(player["id"]))
        game["ready"] = sorted(ready)
        if len(ready) == 2 and game.get("status") == "waiting":
            game["status"] = "active"
            game["turn_started_at"] = now
        tx.set(game_ref, game)
        return game

    return apply(transaction)


def apply_result_to_league(tx, game, result_code):
    state_snap = state_ref.get(transaction=tx)
    if not state_snap.exists:
        raise HTTPException(404, "Liga bazasi topilmadi.")
    data = state_snap.to_dict() or {}
    week = data.get("week") or {}
    if int(week.get("n", -1)) != int(game["week"]) or week.get("done"):
        raise HTTPException(409, "Haftalik liga o'zgargan; natija jadvalga yozilmadi.")
    match = next((m for m in week.get("matches", []) if str(m.get("id")) == str(game["match_id"])), None)
    if not match or match.get("f"):
        raise HTTPException(409, "Rasmiy match topilmadi; natija jadvalga yozilmadi.")
    if match.get("r"):
        if match.get("r") == result_code:
            return
        raise HTTPException(409, "Match natijasi avval boshqa qiymat bilan qayd etilgan.")
    match["r"] = result_code
    tx.update(state_ref, {"week": week})


def commit_move(game_id, telegram_id, uci):
    if not re.fullmatch(r"[a-h][1-8][a-h][1-8][qrbn]?", str(uci or "")):
        raise HTTPException(400, "Yurish formati noto'g'ri.")
    game_ref = db.collection("online_chess_games").document(game_id)
    transaction = db.transaction()

    @firestore.transactional
    def apply(tx):
        snap = game_ref.get(transaction=tx)
        if not snap.exists:
            raise HTTPException(404, "Partiya topilmadi.")
        game = snap.to_dict() or {}
        if game.get("status") != "active":
            raise HTTPException(409, "Partiya hozir yurish qabul qilmaydi.")
        state_snap = state_ref.get(transaction=tx)
        if not state_snap.exists:
            raise HTTPException(404, "Liga bazasi topilmadi.")
        league = state_snap.to_dict() or {}
        player = player_for_tg(league, telegram_id)
        color = "white" if str(player.get("id")) == str(game.get("white")) else (
            "black" if str(player.get("id")) == str(game.get("black")) else None
        )
        if not color:
            raise HTTPException(403, "Siz bu partiya ishtirokchisi emassiz.")
        if color != game.get("turn"):
            raise HTTPException(409, "Hozir raqibning navbati.")
        now = time.time()
        elapsed = max(0, int((now - float(game.get("turn_started_at") or now)) * 1000))
        clock = dict(game.get("clock") or {})
        clock[color] = max(0, int(clock.get(color, 0)) - elapsed)
        if clock[color] <= 0:
            winner_color = "black" if color == "white" else "white"
            game.update({
                "status": "finished",
                "result": "1-0" if winner_color == "white" else "0-1",
                "reason": "time",
                "clock": clock,
                "version": int(game.get("version", 0)) + 1,
            })
            league_result = "a" if winner_color == "white" else "b"
            apply_result_to_league(tx, game, league_result)
            tx.set(game_ref, game)
            return game
        board = chess.Board(game.get("fen", chess.STARTING_FEN))
        try:
            move = chess.Move.from_uci(uci)
        except ValueError:
            raise HTTPException(400, "Shaxmat yurishi noto'g'ri.")
        if move not in board.legal_moves:
            raise HTTPException(400, "Bu yurish shaxmat qoidalariga mos emas.")
        board.push(move)
        moves = list(game.get("moves") or [])
        moves.append(move.uci())
        next_turn = "black" if color == "white" else "white"
        game.update({
            "fen": board.fen(), "moves": moves, "turn": next_turn,
            "turn_started_at": now, "clock": clock,
            "version": int(game.get("version", 0)) + 1,
        })
        if board.is_game_over(claim_draw=True):
            outcome = board.outcome(claim_draw=True)
            game["status"] = "finished"
            game["result"] = outcome.result() if outcome else "1/2-1/2"
            game["reason"] = outcome.termination.name.lower() if outcome else "draw"
            if game["result"] == "1-0":
                league_result = "a"
            elif game["result"] == "0-1":
                league_result = "b"
            else:
                league_result = "d"
            apply_result_to_league(tx, game, league_result)
        tx.set(game_ref, game)
        return game

    return apply(transaction)


def finish_resignation(game_id, telegram_id):
    game_ref = db.collection("online_chess_games").document(game_id)
    transaction = db.transaction()

    @firestore.transactional
    def apply(tx):
        snap = game_ref.get(transaction=tx)
        if not snap.exists:
            raise HTTPException(404, "Partiya topilmadi.")
        game = snap.to_dict() or {}
        if game.get("status") != "active":
            raise HTTPException(409, "Partiya yakunlangan yoki hali boshlanmagan.")
        state_snap = state_ref.get(transaction=tx)
        league = state_snap.to_dict() or {}
        player = player_for_tg(league, telegram_id)
        player_id = str(player.get("id"))
        if player_id not in (str(game.get("white")), str(game.get("black"))):
            raise HTTPException(403, "Siz bu partiya ishtirokchisi emassiz.")
        winner = "black" if player_id == str(game["white"]) else "white"
        game.update({
            "status": "finished",
            "result": "0-1" if winner == "black" else "1-0",
            "reason": "resignation",
            "version": int(game.get("version", 0)) + 1,
        })
        apply_result_to_league(tx, game, "a" if winner == "white" else "b")
        tx.set(game_ref, game)
        return game

    return apply(transaction)


def timeout_game(game_id):
    game_ref = db.collection("online_chess_games").document(game_id)
    transaction = db.transaction()

    @firestore.transactional
    def apply(tx):
        snap = game_ref.get(transaction=tx)
        if not snap.exists:
            return None
        game = snap.to_dict() or {}
        if game.get("status") != "active":
            return game
        turn = game.get("turn", "white")
        elapsed = max(0, int((time.time() - float(game.get("turn_started_at") or time.time())) * 1000))
        clock = dict(game.get("clock") or {})
        remaining = max(0, int(clock.get(turn, 0)) - elapsed)
        if remaining > 0:
            return game
        clock[turn] = 0
        winner = "black" if turn == "white" else "white"
        game.update({
            "status": "finished", "clock": clock,
            "result": "0-1" if winner == "black" else "1-0",
            "reason": "time", "version": int(game.get("version", 0)) + 1,
        })
        apply_result_to_league(tx, game, "a" if winner == "white" else "b")
        tx.set(game_ref, game)
        return game

    return apply(transaction)


async def broadcast(game_id, game):
    payload = {"type": "state", "game": public_state(game)}
    dead = []
    for socket in list(connections[game_id]):
        try:
            await socket.send_json(payload)
        except Exception:
            dead.append(socket)
    for socket in dead:
        connections[game_id].discard(socket)


@app.get("/health")
def health():
    configured = bool(BOT_TOKEN and FIREBASE_JSON)
    return {
        "service": "online-chess",
        "status": "ok" if configured else "configuration_required",
        "engine": "python-chess",
        "time_control": "30+0",
        "configured": configured,
    }


@app.post("/api/my-match")
def my_match(payload: dict):
    ensure_firebase()
    auth = verify_telegram_init_data(payload.get("initData", ""))
    snap = state_ref.get()
    if not snap.exists:
        raise HTTPException(404, "Liga bazasi topilmadi.")
    data = snap.to_dict() or {}
    week = data.get("week") or {}
    player = player_for_tg(data, auth["tg"])
    matches = []
    today = datetime.now(ZoneInfo("Asia/Tashkent")).weekday()
    if not week.get("done"):
        for match in week.get("matches", []):
            try:
                scheduled_day = int(match.get("d", 0))
            except (TypeError, ValueError):
                continue
            if today < scheduled_day:
                continue
            if not match.get("f") and not match.get("r") and str(player["id"]) in (
                str(match.get("a")), str(match.get("b"))
            ):
                opponent_id = match.get("b") if str(match.get("a")) == str(player["id"]) else match.get("a")
                opponent = next((p for p in data.get("players", []) if str(p.get("id")) == str(opponent_id)), {})
                matches.append({
                    "week": week.get("n"), "match_id": match.get("id"),
                    "opponent": opponent.get("name", "Raqib"),
                    "game_id": safe_game_id(week.get("n"), match.get("id")),
                })
    return {"player": {"id": player.get("id"), "name": player.get("name")}, "matches": matches}


@app.post("/api/join/{week_number}/{match_id}")
async def join(week_number: int, match_id: str, payload: dict):
    ensure_firebase()
    auth = verify_telegram_init_data(payload.get("initData", ""))
    game = join_game_transaction(week_number, match_id, auth["tg"])
    await broadcast(game["id"], game)
    return {"game": public_state(game), "ready": game.get("ready", [])}


@app.websocket("/ws/{game_id}")
async def game_socket(websocket: WebSocket, game_id: str, initData: str = ""):
    try:
        ensure_firebase()
        auth = verify_telegram_init_data(initData)
    except HTTPException:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    socket_set = connections[game_id]
    socket_set.add(websocket)
    telegram_id = auth["tg"]
    try:
        game_ref = db.collection("online_chess_games").document(game_id)
        snap = game_ref.get()
        if not snap.exists:
            await websocket.send_json({"type": "error", "message": "Partiya topilmadi."})
            await websocket.close()
            return
        game = snap.to_dict() or {}
        league_snap = state_ref.get()
        league = league_snap.to_dict() if league_snap.exists else {}
        player = next((p for p in league.get("players", []) if str(p.get("tg")) == telegram_id), None)
        if not player or str(player.get("id")) not in (str(game.get("white")), str(game.get("black"))):
            await websocket.send_json({"type": "error", "message": "Siz bu partiya ishtirokchisi emassiz."})
            await websocket.close(code=4403)
            return
        await broadcast(game_id, game)
        while True:
            try:
                message = await asyncio.wait_for(websocket.receive_json(), timeout=1.0)
                kind = message.get("type")
                if kind == "move":
                    game = await asyncio.to_thread(commit_move, game_id, telegram_id, message.get("uci"))
                    await broadcast(game_id, game)
                elif kind == "resign":
                    game = await asyncio.to_thread(finish_resignation, game_id, telegram_id)
                    await broadcast(game_id, game)
                elif kind == "ping":
                    await websocket.send_json({"type": "pong"})
                else:
                    await websocket.send_json({"type": "error", "message": "Noma'lum buyruq."})
            except asyncio.TimeoutError:
                game = await asyncio.to_thread(timeout_game, game_id)
                if game:
                    await websocket.send_json({"type": "clock", "game": public_state(game)})
                    if game.get("status") == "finished":
                        await broadcast(game_id, game)
    except WebSocketDisconnect:
        pass
    except HTTPException as exc:
        try:
            await websocket.send_json({"type": "error", "message": exc.detail})
        except Exception:
            pass
    finally:
        socket_set.discard(websocket)
