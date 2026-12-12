import asyncio
import hashlib
import json
import os
import threading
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
last_state = {"posts": set(), "matches_done": set(), "week_done": None, "final_done": set(), "inquiries": set(), "inquiries_pending": set(), "inquiry_replies": set(), "inquiry_replies_pending": set(), "week_n": None}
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

def avatar_display_name(avatar_id):
    """Mini App'da tanlangan avatar ID'sini xabarda o'qiladigan nomga aylantiradi."""
    names = {
        "king": "Qirol", "queen": "Malika", "rook": "Rux",
        "bishop": "Fil", "knight": "Ot", "pawn": "Piyoda",
        "lion": "Sher", "wolf": "Bo'ri", "tiger": "Yo'lbars",
        "fox": "Tulki", "bear": "Ayiq", "panther": "Qoplon",
        "owl": "Boyo'g'li", "eagle": "Burgut", "bull": "Buqa",
        "star": "Yulduz", "moon": "Oy", "sun": "Quyosh",
        "gem": "Gavhar", "crown": "Toj", "sword": "Qilich",
        "trophy": "Kubok", "bolt": "Chaqmoq", "flame": "Olov",
        "falcon": "Burgut", "raven": "Burgut", "dragon": "Bo'ri",
        "stag": "Buqa", "cobra": "Tulki", "dolphin": "Yulduz",
        "phoenix": "Olov", "comet": "Chaqmoq", "leaf": "Oy",
        "compass": "Quyosh", "shield": "Qilich",
    }
    return names.get(str(avatar_id or "").strip().lower(), "")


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
            last_state["week_n"] = week.get("n")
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

        current_week_n = week.get("n")
        previous_week_n = last_state.get("week_n")
        if previous_week_n is not None and current_week_n is not None and str(current_week_n) != str(previous_week_n):
            schedule_revenge_reminders(data, previous_week_n)
        last_state["week_n"] = current_week_n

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


async def send_revenge_reminders(data, previous_week_n):
    history = data.get("history", []) or []
    previous = next((h for h in history if str(h.get("n")) == str(previous_week_n)), None)
    current = data.get("week") or {}
    if not previous or not current:
        return
    players = {str(p.get("id")): p for p in data.get("players", [])}
    scheduled_pairs = {
        frozenset((str(m.get("a")), str(m.get("b"))))
        for m in current.get("matches", [])
        if not m.get("f")
    }
    sent = 0
    for old in previous.get("matches", []) or []:
        if old.get("f") or old.get("r") not in ("a", "b"):
            continue
        winner_id = str(old.get("a") if old.get("r") == "a" else old.get("b"))
        loser_id = str(old.get("b") if old.get("r") == "a" else old.get("a"))
        if frozenset((winner_id, loser_id)) not in scheduled_pairs:
            continue
        player, opponent = players.get(loser_id), players.get(winner_id)
        if not player or not opponent:
            continue
        tg_id = player.get("tg")
        if not tg_id or str(tg_id).startswith("dev"):
            continue
        key = "revenge|{}|{}|{}".format(current.get("n"), loser_id, winner_id)
        try:
            if not claim_reminder(key):
                continue
            await bot.send_message(
                chat_id=tg_id,
                text=(
                    "⚔️ QASOS VAQTI!\n\n"
                    + "O‘tgan hafta {}ga yutqazgandingiz.\n".format(opponent.get("name", "raqib"))
                    + "Bu hafta yana shu raqib bilan liga uchrashuvingiz bor.\n\n"
                    + "Javob qaytarish vaqti keldi! Uchrashuv Mini App’da «Qasos» belgisi bilan ko‘rsatiladi."
                ),
            )
            sent += 1
        except Exception as exc:
            print("Qasos eslatmasi yuborilmadi ({}): {}".format(player.get("name"), exc))
    print("Qasos eslatmalari: {} ta yuborildi.".format(sent))


def schedule_revenge_reminders(data, previous_week_n):
    if event_loop and not event_loop.is_closed():
        asyncio.run_coroutine_threadsafe(send_revenge_reminders(data, previous_week_n), event_loop)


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
                    f"Raqibingiz: {avatar_display_name(opponent.get('avatar')) + ' · ' if avatar_display_name(opponent.get('avatar')) else ''}{opponent.get('name', 'Raqib')}\n\n"
                    "Bugun o'yinni kelishib o'ynang. Tugagach, Mini App'da natijani kiriting."
                )
            else:
                message = (
                    f"⏰ Shaxmat Liga eslatmasi\n\n"
                    f"Bugungi raqibingiz: {avatar_display_name(opponent.get('avatar')) + ' · ' if avatar_display_name(opponent.get('avatar')) else ''}{opponent.get('name', 'Raqib')}\n\n"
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
