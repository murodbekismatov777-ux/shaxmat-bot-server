import firebase_admin
from firebase_admin import credentials, firestore
from telegram import Bot
import asyncio
import os
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

# ====== SERVER UCHUN SOZLAMALAR ======
BOT_TOKEN = os.environ.get("BOT_TOKEN")
FIREBASE_JSON = os.environ.get("FIREBASE_JSON")

if not BOT_TOKEN or not FIREBASE_JSON:
    print("XATOLIK: BOT_TOKEN yoki FIREBASE_JSON topilmadi!")
    exit()

# Firebase'ga ulanish
try:
    cred_dict = json.loads(FIREBASE_JSON)
    cred = credentials.Certificate(cred_dict)
    firebase_admin.initialize_app(cred)
    db = firestore.client()
    doc_ref = db.document('chess/state')
    print("Firebase'ga muvaffaqiyatli ulandi.")
except Exception as e:
    print(f"Firebase'ga ulanishda xatolik: {e}")
    exit()

bot = Bot(token=BOT_TOKEN)

async def send_to_all(data, text):
    print(f"Yuborilmoqda: {text[:30]}...")
    for player in data.get('players', []):
        tg_id = player.get('tg')
        if tg_id and not str(tg_id).startswith('dev'):
            try:
                await bot.send_message(chat_id=tg_id, text=text)
            except Exception as e:
                print(f"Xatolik ({player.get('name')}): {e}")

def on_snapshot(doc_snapshot, changes, read_time):
    for doc in doc_snapshot:
        if not doc.exists: continue
        data = doc.to_dict()
        
        posts = data.get('posts', [])
        if posts:
            last_post = posts[-1]
            if last_post.get('id') not in last_state['posts']:
                asyncio.create_task(send_to_all(data, f"📢 Admin e'loni:\n\n{last_post['text']}"))
                last_state['posts'].append(last_post['id'])
        
        week = data.get('week')
        if week and week.get('done'):
            if last_state['week_done'] != week.get('n'):
                champion_id = week.get('champion')
                champion = next((p for p in data.get('players', []) if p['id'] == champion_id), None)
                if champion:
                    asyncio.create_task(send_to_all(data, f"🏆 {week['n']}-hafta yakunlandi!\n\nChempion: {champion.get('avatar', '')} {champion['name']}"))
                last_state['week_done'] = week.get('n')
        
        if week:
            for m in week.get('matches', []):
                if m.get('r') and m['id'] not in last_state['matches_done']:
                    winner_id = m['a'] if m['r'] == 'a' else m['b'] if m['r'] == 'b' else None
                    if winner_id:
                        winner = next((p for p in data.get('players', []) if p['id'] == winner_id), None)
                        loser_id = m['b'] if winner_id == m['a'] else m['a']
                        loser = next((p for p in data.get('players', []) if p['id'] == loser_id), None)
                        if winner and loser:
                            asyncio.create_task(send_to_all(data, f"⚔️ Natija:\n{winner.get('avatar', '')} {winner['name']} — {loser.get('avatar', '')} {loser['name']}\n\nG'olib: {winner['name']}"))
                    last_state['matches_done'].append(m['id'])

# ✅ RENDER UCHUN PORT OCHISH (Health Check)
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Bot ishlayapti")

def run_health_check():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
    server.serve_forever()

async def main():
    global last_state
    last_state = {'posts': [], 'matches_done': [], 'week_done': None}
    print("Bot ishga tushdi. O'zgarishlarni kuzatmoqda...")
    doc_ref.on_snapshot(on_snapshot)
    while True:
        await asyncio.sleep(60)

if __name__ == "__main__":
    # Render portni ko'rishi uchun orqa fonda kichik sayt ochamiz
    threading.Thread(target=run_health_check, daemon=True).start()
    # Botni ishga tushamiz
    asyncio.run(main())
