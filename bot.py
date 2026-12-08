import asyncio
import hashlib
import json
import os
import threading
import hmac
import time
from urllib.parse import parse_qsl
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import firebase_admin
from firebase_admin import credentials, firestore
from google.api_core.exceptions import AlreadyExists
from telegram import Bot, Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ===== SERVER SOZLAMALARI =====
BOT_TOKEN = os.environ.get("BOT_TOKEN")
FIREBASE_JSON = os.environ.get("FIREBASE_JSON")
ADMIN_TG_ID = os.environ.get("ADMIN_TG_ID", "7163499875")
TZ = ZoneInfo("Asia/Tashkent")

if not BOT_TOKEN or not FIREBASE_JSON:
    raise RuntimeError("BOT_TOKEN yoki FIREBASE_JSON Render Environment'da topilmadi")

try:
    cred_dict = json.loads(FIREBASE_JSON)
    firebase_admin.initialize_app(credentials.Certificate(cred_dict))
    db = firestore.client()
    doc_ref = db.document("chess/state")
    print("Firebase'ga muvaffaqiyatli ulandi.")
except Exception as exc:
    raise RuntimeError(f"Firebase'ga ulanishda xatolik: {exc}") from exc

bot = Bot(token=BOT_TOKEN)
event_loop = None
last_state = {"posts": set(), "matches_done": set(), "week_done": None, "final_done": set(), "inquiries": set(), "inquiries_pending": set(), "inquiry_replies": set(), "inquiry_replies_pending": set()}
snapshot_initialized = False
health_state = {
    "telegram_polling": False,
    "firebase_listener": False,
    "last_snapshot": None,
    "last_heartbeat": None,
}


async def send_to_all(data, message):
    print(f"Yuborilmoqda: {message[:50]}...")
    for player in data.get("players", []):
        tg_id = player.get("tg")
        if not tg_id or str(tg_id).startswith("dev"):
            continue
        try:
            await bot.send_message(chat_id=tg_id, text=message)
        except Exception as exc:
            print(f"Xabar yuborilmadi ({player.get('name')}): {exc}")


def schedule_message(data, message):
    if event_loop and not event_loop.is_closed():
        asyncio.run_coroutine_threadsafe(send_to_all(data, message), event_loop)


async def send_inquiry_to_admin(inquiry):
    inquiry_id = str(inquiry.get("id") or "")
    try:
        player_name = str(inquiry.get("playerName") or "Noma'lum")
        player_tg = str(inquiry.get("tg") or "ko'rsatilmagan")
        message_text = str(inquiry.get("text") or "").strip()
        if not message_text:
            return
        date_value = inquiry.get("date")
        try:
            sent_at = datetime.fromtimestamp(float(date_value) / 1000, TZ).strftime("%d.%m.%Y %H:%M")
        except (TypeError, ValueError, OSError):
            sent_at = "Vaqt ko'rsatilmagan"
        await bot.send_message(
            chat_id=ADMIN_TG_ID,
            text=(
                "📩 YANGI MUROJAAT\n\n"
                f"👤 O'yinchi: {player_name}\n"
                f"🕒 Vaqt: {sent_at}\n"
                f"🆔 Telegram ID: {player_tg}\n\n"
                f"💬 Xabar:\n{message_text}"
            ),
        )
        last_state["inquiries"].add(inquiry_id)
        print(f"Yangi murojaat adminga yuborildi: {inquiry_id}")
    except Exception as exc:
        print(f"Murojaat adminga yuborilmadi ({inquiry_id}): {exc}")
    finally:
        last_state["inquiries_pending"].discard(inquiry_id)


def schedule_inquiry(inquiry):
    inquiry_id = str(inquiry.get("id") or "")
    if not inquiry_id or inquiry_id in last_state["inquiries"] or inquiry_id in last_state["inquiries_pending"]:
        return
    if event_loop and not event_loop.is_closed():
        last_state["inquiries_pending"].add(inquiry_id)
        asyncio.run_coroutine_threadsafe(send_inquiry_to_admin(inquiry), event_loop)

async def send_inquiry_reply_to_player(inquiry, reply_key):
    try:
        player_tg = str(inquiry.get("tg") or "").strip()
        reply_text = str(inquiry.get("reply") or "").strip()
        if not player_tg or player_tg.startswith("dev") or not reply_text:
            return
        await bot.send_message(
            chat_id=player_tg,
            text="✉️ SHAXMAT LIGA — ADMIN JAVOBI\n\n" + reply_text + "\n\nJavobni Mini App ichidagi «Murojaat» bo‘limidan ham ko‘rishingiz mumkin.",
        )
        last_state["inquiry_replies"].add(reply_key)
        print(f"Admin javobi o‘yinchiga yuborildi: {inquiry.get('id')}")
    except Exception as exc:
        print(f"Admin javobi Telegram orqali yuborilmadi ({inquiry.get('id')}): {exc}")
    finally:
        last_state["inquiry_replies_pending"].discard(reply_key)


def schedule_inquiry_reply(inquiry):
    inquiry_id = str(inquiry.get("id") or "")
    reply_text = str(inquiry.get("reply") or "").strip()
    if not inquiry_id or not reply_text:
        return
    reply_key = inquiry_id + ":" + str(inquiry.get("replyDate") or reply_text)
    if reply_key in last_state["inquiry_replies"] or reply_key in last_state["inquiry_replies_pending"]:
        return
    if event_loop and not event_loop.is_closed():
        last_state["inquiry_replies_pending"].add(reply_key)
        asyncio.run_coroutine_threadsafe(send_inquiry_reply_to_player(inquiry, reply_key), event_loop)

def on_snapshot(doc_snapshot, changes, read_time):
    global snapshot_initialized
    health_state["firebase_listener"] = True
    health_state["last_snapshot"] = datetime.now(TZ).isoformat()
    # Birinchi snapshot faqat mavjud tarixni belgilaydi; eski xabarlar qayta yuborilmaydi.
    for snapshot in doc_snapshot:
        if not snapshot.exists:
            continue
        data = snapshot.to_dict() or {}
        if not snapshot_initialized:
            for post in data.get("posts", []):
                if post.get("id"):
                    last_state["posts"].add(post["id"])
            for inquiry in data.get("inquiries", []):
                if inquiry.get("id"):
                    last_state["inquiries"].add(str(inquiry["id"]))
                if str(inquiry.get("reply") or "").strip():
                    reply_key = str(inquiry.get("id") or "") + ":" + str(inquiry.get("replyDate") or inquiry.get("reply"))
                    last_state["inquiry_replies"].add(reply_key)
            week = data.get("week") or {}
            if week.get("done"):
                last_state["week_done"] = week.get("n")
            for match in week.get("matches", []):
                if match.get("r") and match.get("id"):
                    last_state["matches_done"].add(str(week.get("n")) + ":" + str(match["id"]))
            final = week.get("final") or {}
            if final.get("r"):
                last_state["final_done"].add(str(week.get("n")))
            snapshot_initialized = True
            print("Mavjud Firestore tarixi belgilandi; eski xabarlar qayta yuborilmaydi.")
            continue
        for inquiry in data.get("inquiries", []):
            inquiry_id = str(inquiry.get("id") or "")
            if inquiry_id and inquiry_id not in last_state["inquiries"]:
                schedule_inquiry(inquiry)
            if str(inquiry.get("reply") or "").strip():
                schedule_inquiry_reply(inquiry)

        posts = data.get("posts", [])
        if posts:
            last_post = posts[-1]
            post_id = last_post.get("id")
            if post_id and post_id not in last_state["posts"]:
                schedule_message(data, f"📢 Admin e'loni:\n\n{last_post.get('text', '')}")
                last_state["posts"].add(post_id)

        week = data.get("week")
        if not week:
            continue

        if week.get("done") and last_state["week_done"] != week.get("n"):
            # Natija xabari Mini App bildirishnomasida ko‘rinadi; Telegram'ga yuborilmaydi.
            last_state["week_done"] = week.get("n")

        final = week.get("final") or {}
        final_key = str(week.get("n"))
        if final.get("r") in ("a", "b") and final_key not in last_state["final_done"]:
            # Final natijasi ham faqat Mini App ichida ko‘rsatiladi.
            last_state["final_done"].add(final_key)

        for match in week.get("matches", []):
            match_id = match.get("id")
            match_key = str(week.get("n")) + ":" + str(match_id)
            if match.get("r") and match_key not in last_state["matches_done"]:
                # Liga o‘yini natijasi Telegram bot orqali tarqatilmaydi.
                if match_id:
                    last_state["matches_done"].add(match_key)


def claim_reminder(key):
    # .create() atomar: Render qayta ishga tushsa ham shu eslatma ikkinchi marta ketmaydi.
    marker_id = hashlib.sha256(key.encode("utf-8")).hexdigest()
    marker_ref = db.collection("chess_bot_reminders").document(marker_id)
    try:
        marker_ref.create({"sentAt": firestore.SERVER_TIMESTAMP})
        return True
    except AlreadyExists:
        return False


async def send_daily_reminders(slot):
    snapshot = doc_ref.get()
    if not snapshot.exists:
        return
    data = snapshot.to_dict() or {}
    week = data.get("week")
    if not week or week.get("done"):
        return

    now = datetime.now(TZ)
    weekday = now.weekday()  # Dushanba=0 ... Yakshanba=6
    players = {str(p.get("id")): p for p in data.get("players", [])}
    sent_count = 0

    for match in week.get("matches", []):
        if match.get("r") or match.get("f"):
            continue
        try:
            match_day = int(match.get("d", 0))
        except (TypeError, ValueError):
            match_day = 0
        # Eslatma faqat uchrashuv belgilangan kunida yuboriladi.
        if weekday != match_day:
            continue

        player_a = players.get(str(match.get("a")))
        player_b = players.get(str(match.get("b")))
        if not player_a or not player_b:
            continue

        for player, opponent in ((player_a, player_b), (player_b, player_a)):
            tg_id = player.get("tg")
            if not tg_id or str(tg_id).startswith("dev"):
                continue

            key = (
                f"{week.get('n')}|{now.date().isoformat()}|{slot}|"
                f"{match.get('id')}|{player.get('id')}"
            )
            marker_id = hashlib.sha256(key.encode("utf-8")).hexdigest()
            marker_ref = db.collection("chess_bot_reminders").document(marker_id)
            if marker_ref.get().exists:
                continue

            if slot == "morning":
                message = (
                    f"♟️ Bugun Shaxmat Liga uchrashuvingiz bor!\n\n"
                    f"Raqibingiz: {opponent.get('avatar', '')} {opponent.get('name', 'Raqib')}\n\n"
                    "Bugun o'yinni kelishib o'ynang. Tugagach, Mini App'da natijani kiriting."
                )
            else:
                message = (
                    f"⏰ Shaxmat Liga eslatmasi\n\n"
                    f"Bugungi raqibingiz: {opponent.get('avatar', '')} {opponent.get('name', 'Raqib')}\n\n"
                    "Uchrashuv natijasi hali kiritilmagan. O'yinni yakunlab, natijani Mini App'da belgilang."
                )
            try:
                await bot.send_message(chat_id=tg_id, text=message)
                # Faqat Telegram muvaffaqiyatli qabul qilgandan keyin yuborilgan deb belgilaymiz.
                marker_ref.create({"sentAt": firestore.SERVER_TIMESTAMP})
                sent_count += 1
            except Exception as exc:
                print(f"Eslatma yuborilmadi ({player.get('name')}): {exc}")

    print(f"{slot} eslatmalari: {sent_count} ta xabar yuborildi.")


def current_reminder_slot(now):
    # Vaqtlar Toshkent vaqti bilan. 15 daqiqalik oraliq Render qayta ishga tushsa ham ushlab qoladi.
    minute_of_day = now.hour * 60 + now.minute
    if 9 * 60 <= minute_of_day < 9 * 60 + 15:
        return "morning"
    if 20 * 60 <= minute_of_day < 20 * 60 + 15:
        return "evening"
    return None



# LIGA_AI_BACKEND_V2: TryFlama OpenAI-compatible proxy; never expose API key to Mini App.
TRYFLAMA_KEY = os.environ.get("TRYFLAMA_KEY", "").strip()
TRYFLAMA_MODEL = os.environ.get("TRYFLAMA_MODEL", "deepseek-v4.1-flash-1017").strip()
LIGA_AI_PLAYER_LIMIT = 10
LIGA_AI_ADMIN_LIMIT = 30
LIGA_AI_MAX_HISTORY = 16


def verify_telegram_init_data(init_data):
    if not init_data or not BOT_TOKEN:
        return None
    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = values.pop("hash", "")
        if not received_hash:
            return None
        data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated_hash, received_hash):
            return None
        auth_date = int(values.get("auth_date", "0"))
        if auth_date <= 0 or time.time() - auth_date > 86400 or auth_date > time.time() + 60:
            return None
        user = json.loads(values.get("user", "{}"))
        user_id = str(user.get("id") or "")
        return user_id or None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def reserve_liga_ai_request(user_id, day_key, daily_limit):
    usage_ref = db.collection("liga_ai_usage").document(f"{user_id}_{day_key}")
    transaction = db.transaction()

    @firestore.transactional
    def reserve(tx):
        snapshot = usage_ref.get(transaction=tx)
        used = int((snapshot.to_dict() or {}).get("count", 0)) if snapshot.exists else 0
        if used >= daily_limit:
            return False, used
        tx.set(usage_ref, {"count": used + 1, "date": day_key}, merge=True)
        return True, used + 1

    return reserve(transaction)


def release_liga_ai_request(user_id, day_key):
    usage_ref = db.collection("liga_ai_usage").document(f"{user_id}_{day_key}")
    transaction = db.transaction()

    @firestore.transactional
    def release(tx):
        snapshot = usage_ref.get(transaction=tx)
        if snapshot.exists:
            used = int((snapshot.to_dict() or {}).get("count", 0))
            tx.set(usage_ref, {"count": max(0, used - 1), "date": day_key}, merge=True)

    release(transaction)


def build_liga_ai_context(data, user_id, is_admin):
    players = data.get("players", []) or []
    week = data.get("week") or {}
    if is_admin:
        public_players = []
        for player in players:
            public_players.append({key: player.get(key) for key in ("name", "avatar", "points", "score", "wins", "losses", "draws", "w", "l", "d") if player.get(key) is not None})
        completed = sum(1 for match in week.get("matches", []) if match.get("r"))
        total = len([match for match in week.get("matches", []) if not match.get("f")])
        return ("Siz Shaxmat Liga adminisiz. Faqat tahlil va maslahat bering; hech qanday natijani, jadvalni yoki o‘yinchini o‘zgartirmang. "
                f"Hafta: {week.get('n', 'noma’lum')}; yakunlangan liga o‘yinlari: {completed}/{total}; o‘yinchilar ma’lumoti: "
                + json.dumps(public_players, ensure_ascii=False))
    player = next((p for p in players if str(p.get("tg", "")) == user_id), None)
    if not player:
        raise PermissionError("O‘yinchi profili topilmadi. Avval Shaxmat Liga profiliga kiring.")
    safe_player = {key: player.get(key) for key in ("name", "avatar", "points", "score", "wins", "losses", "draws", "w", "l", "d") if player.get(key) is not None}
    other_names = [str(p.get("name", "O‘yinchi")) for p in players if str(p.get("tg", "")) != user_id]
    return ("Siz Shaxmat Liga o‘yinchisiga yordam beruvchi assistantsiz. Faqat shu o‘yinchining shaxsiy ma’lumotlari va umumiy qoidalar haqida gapiring. "
            "Boshqa o‘yinchilarning shaxsiy yoki maxfiy ma’lumotlarini oshkor qilmang. Natijalarni o‘zgartirmang. "
            f"Foydalanuvchi profili: {json.dumps(safe_player, ensure_ascii=False)}. Raqiblar nomlari: {json.dumps(other_names, ensure_ascii=False)}. "
            f"Joriy hafta: {week.get('n', 'noma’lum')}.")


def call_tryflama(contents, system_text):
    if not TRYFLAMA_KEY:
        raise RuntimeError("Liga AI hali ulanmagan. Render sozlamalariga TRYFLAMA_KEY kalitini qo‘shish kerak.")
    messages = [{"role": "system", "content": system_text}]
    for item in contents:
        role = "assistant" if item.get("role") == "model" else item.get("role", "user")
        text_value = "\n".join(part.get("text", "") for part in item.get("parts", []) if part.get("text"))
        if text_value:
            messages.append({"role": role, "content": text_value})
    payload = {
        "model": TRYFLAMA_MODEL,
        "messages": messages,
        "temperature": 0.55,
        "max_tokens": 550,
        "stream": False,
    }
    request = Request(
        "https://ai.tryflama.com/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TRYFLAMA_KEY}"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=55) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:1200]
        if exc.code == 429:
            raise RuntimeError("TryFlama bepul so‘rov limiti yoki tezlik cheklovi tugadi. Keyinroq yana urinib ko‘ring.") from exc
        if exc.code in (401, 403):
            print(f"TryFlama API autentifikatsiya xatosi {exc.code}: {detail}")
            raise RuntimeError("TryFlama API kaliti noto‘g‘ri yoki ruxsati yo‘q. Render’dagi TRYFLAMA_KEY qiymatini tekshiring.") from exc
        if exc.code == 503:
            raise RuntimeError("AI serveri hozir band. Birozdan keyin qayta urinib ko‘ring.") from exc
        print(f"TryFlama API xatosi {exc.code}: {detail}")
        raise RuntimeError("AI xizmatiga ulanishda xatolik yuz berdi. Keyinroq urinib ko‘ring.") from exc
    except (URLError, TimeoutError) as exc:
        raise RuntimeError("AI serveridan javob kelmadi. Birozdan keyin urinib ko‘ring.") from exc
    choices = result.get("choices") or []
    message = choices[0].get("message", {}) if choices else {}
    answer = message.get("content", "") if isinstance(message, dict) else ""
    if isinstance(answer, list):
        answer = "\n".join(part.get("text", "") for part in answer if isinstance(part, dict) and part.get("text"))
    if not isinstance(answer, str) or not answer.strip():
        raise RuntimeError("AI hozircha javob qaytarmadi. Yana bir marta urinib ko‘ring.")
    return answer.strip()


def handle_liga_ai(payload):
    user_id = verify_telegram_init_data(str(payload.get("initData") or ""))
    if not user_id:
        return 401, {"message": "Telegram tasdiqlash muddati tugagan. Mini App’ni qayta oching."}
    is_admin = user_id == str(ADMIN_TG_ID)
    snapshot = doc_ref.get()
    data = snapshot.to_dict() if snapshot.exists else {}
    try:
        system_text = build_liga_ai_context(data or {}, user_id, is_admin)
    except PermissionError as exc:
        return 403, {"message": str(exc)}
    daily_limit = LIGA_AI_ADMIN_LIMIT if is_admin else LIGA_AI_PLAYER_LIMIT
    day_key = datetime.now(TZ).date().isoformat()
    usage_ref = db.collection("liga_ai_usage").document(f"{user_id}_{day_key}")
    used = int((usage_ref.get().to_dict() or {}).get("count", 0)) if usage_ref.get().exists else 0
    action = str(payload.get("action") or "chat")
    chat_ref = db.collection("liga_ai_chats").document(user_id)
    chat_snapshot = chat_ref.get()
    history = (chat_snapshot.to_dict() or {}).get("history", []) if chat_snapshot.exists else []
    history = [item for item in history if item.get("role") in ("user", "model") and isinstance(item.get("text"), str)][-LIGA_AI_MAX_HISTORY:]
    if action == "history":
        return 200, {"history": [{"role": "assistant" if item["role"] == "model" else "user", "text": item["text"]} for item in history],
                     "limit": daily_limit, "remaining": max(0, daily_limit - used), "limitReached": used >= daily_limit,
                     "message": "Bugungi bepul limit tugadi. Ertaga yana suhbatlashamiz!" if used >= daily_limit else ""}
    question = str(payload.get("text") or "").strip()
    if not question:
        return 400, {"message": "Savol matni bo‘sh."}
    if len(question) > 1000:
        return 400, {"message": "Savol 1000 belgidan oshmasin."}
    if not TRYFLAMA_KEY:
        return 503, {"message": "Liga AI hali ulanmagan. Render’ga TRYFLAMA_KEY kalitini qo‘shish kerak."}
    reserved, new_used = reserve_liga_ai_request(user_id, day_key, daily_limit)
    if not reserved:
        return 429, {"limitReached": True, "remaining": 0, "message": "Bugungi bepul limit tugadi. Ertaga yana suhbatlashamiz!"}
    contents = [{"role": item["role"], "parts": [{"text": item["text"]}]} for item in history]
    contents.append({"role": "user", "parts": [{"text": question}]})
    try:
        answer = call_tryflama(contents, system_text)
    except RuntimeError as exc:
        release_liga_ai_request(user_id, day_key)
        message = str(exc)
        provider_limit = "limiti" in message.lower() or "tezlik cheklovi" in message.lower()
        return (429 if provider_limit else 503), {"providerLimit": provider_limit, "message": message}
    history.extend([{"role": "user", "text": question}, {"role": "model", "text": answer}])
    history = history[-LIGA_AI_MAX_HISTORY:]
    chat_ref.set({"history": history, "updatedAt": firestore.SERVER_TIMESTAMP}, merge=True)
    return 200, {"reply": answer, "history": [{"role": "assistant" if item["role"] == "model" else "user", "text": item["text"]} for item in history],
                 "limit": daily_limit, "remaining": max(0, daily_limit - new_used)}


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?", 1)[0] != "/health":
            self.send_response(404)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            return

        payload = {
            "service": "ok",
            "telegram": "polling" if health_state["telegram_polling"] else "starting",
            "firebase": "connected" if health_state["firebase_listener"] else "waiting",
            "last_snapshot": health_state["last_snapshot"],
            "last_heartbeat": health_state["last_heartbeat"],
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/liga-ai":
            self.send_json(404, {"message": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 12000:
                self.send_json(413, {"message": "So‘rov hajmi noto‘g‘ri."})
                return
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            status, result = handle_liga_ai(payload if isinstance(payload, dict) else {})
            self.send_json(status, result)
        except Exception as exc:
            print(f"Liga AI endpoint xatosi: {exc}")
            self.send_json(500, {"message": "Liga AI serverida xatolik. Keyinroq urinib ko‘ring."})

    def log_message(self, format, *args):
        return


def run_health_check():
    port = int(os.environ.get("PORT", 8080))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()


async def test_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # /test buyruği faqat buyruq yuborgan foydalanuvchiga javob beradi.
    if update.effective_message:
        await update.effective_message.reply_text(
            "✅ Test muvaffaqiyatli! Shaxmat Liga bot ishlayapti.\n"
            "Telegram bilan aloqa joyida."
        )


async def main():
    global event_loop
    event_loop = asyncio.get_running_loop()

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("test", test_command))
    await application.initialize()
    await application.start()
    if application.updater:
        await application.updater.start_polling(drop_pending_updates=True)
        health_state["telegram_polling"] = True

    await bot.initialize()
    print("Bot ishga tushdi. /test buyrug'i va kunlik eslatmalar faol.")
    doc_ref.on_snapshot(on_snapshot)

    last_checked_slot = None
    try:
        while True:
            health_state["last_heartbeat"] = datetime.now(TZ).isoformat()
            health_state["telegram_polling"] = bool(application.updater and application.updater.running)
            now = datetime.now(TZ)
            slot = current_reminder_slot(now)
            day_slot = f"{now.date().isoformat()}-{slot}" if slot else None
            if slot and day_slot != last_checked_slot:
                last_checked_slot = day_slot
                try:
                    await send_daily_reminders(slot)
                except Exception as exc:
                    print(f"Kunlik eslatma tekshiruvida xatolik: {exc}")
            await asyncio.sleep(30)
    finally:
        if application.updater and application.updater.running:
            await application.updater.stop()
        await application.stop()
        await application.shutdown()
        await bot.shutdown()


if __name__ == "__main__":
    threading.Thread(target=run_health_check, daemon=True).start()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Bot to'xtatildi.")
