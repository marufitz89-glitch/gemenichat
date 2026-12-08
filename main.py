"""BotHive backend (Phase 2): auth, bots, recycle bin, dashboard, Telegram webhook."""
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone

import firebase_admin
import httpx
from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import auth, credentials, firestore
from pydantic import BaseModel, Field

# --- Config (set these as Render environment variables) ---------------------
PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")          # e.g. https://bothive-api.onrender.com
FRONTEND_ORIGIN = os.environ.get("FRONTEND_ORIGIN", "*")    # e.g. https://you.github.io
fernet = Fernet(os.environ["ENCRYPTION_KEY"])               # Fernet.generate_key()
firebase_admin.initialize_app(credentials.Certificate(json.loads(os.environ["FIREBASE_CREDENTIALS"])))
db = firestore.client()

app = FastAPI(title="BotHive API")
app.add_middleware(CORSMiddleware, allow_origins=[FRONTEND_ORIGIN],
                   allow_methods=["*"], allow_headers=["*"])

RESTORE_DAYS = 30
DEFAULT_COMMANDS = [
    {"trigger": "/start", "reply": "Welcome! Your bot is live."},
    {"trigger": "/help", "reply": "Send a message and I will reply."},
]


def now():
    return datetime.now(timezone.utc)


def current_user(authorization: str = Header(None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Sign in to continue.")
    try:
        return auth.verify_id_token(authorization[7:])["uid"]
    except Exception:
        raise HTTPException(401, "Your session expired. Sign in again.")


def own_bot(uid: str, bot_id: str) -> dict:
    snap = db.collection("bots").document(bot_id).get()
    if not snap.exists or snap.to_dict().get("owner") != uid:
        raise HTTPException(404, "Bot not found.")
    return snap.to_dict()


def public_bot(bot_id: str, b: dict) -> dict:
    return {"id": bot_id, "name": b["name"], "username": b["username"],
            "status": b.get("status", "working"), "commands": b.get("commands", [])}


# --- Bots --------------------------------------------------------------------
class NewBot(BaseModel):
    token: str = Field(min_length=20, max_length=80)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/bots")
def list_bots(uid: str = Depends(current_user)):
    docs = db.collection("bots").where("owner", "==", uid).where("deleted", "==", False).stream()
    return [public_bot(d.id, d.to_dict()) for d in docs]


@app.post("/api/bots")
async def create_bot(body: NewBot, uid: str = Depends(current_user)):
    async with httpx.AsyncClient(timeout=15) as http:
        me = (await http.get(f"https://api.telegram.org/bot{body.token}/getMe")).json()
        if not me.get("ok"):
            raise HTTPException(400, "Telegram rejected this token. Copy it again from BotFather.")
        ref = db.collection("bots").document()
        secret = secrets.token_urlsafe(32)
        hook = await http.post(f"https://api.telegram.org/bot{body.token}/setWebhook", json={
            "url": f"{PUBLIC_URL}/webhook/{ref.id}", "secret_token": secret,
            "allowed_updates": ["message"]})
        if not hook.json().get("ok"):
            raise HTTPException(502, "Could not connect the bot to Telegram. Try again.")
    data = {"owner": uid, "name": me["result"]["first_name"], "username": me["result"]["username"],
            "token_enc": fernet.encrypt(body.token.encode()).decode(), "webhook_secret": secret,
            "commands": DEFAULT_COMMANDS, "status": "working", "deleted": False,
            "created_at": now()}
    ref.set(data)
    return public_bot(ref.id, data)


@app.delete("/api/bots/{bot_id}")
def delete_bot(bot_id: str, uid: str = Depends(current_user)):
    own_bot(uid, bot_id)
    db.collection("bots").document(bot_id).update({"deleted": True, "deleted_at": now(), "status": "paused"})
    return {"ok": True}


@app.get("/api/recycle-bin")
def recycle_bin(uid: str = Depends(current_user)):
    cutoff = now() - timedelta(days=RESTORE_DAYS)
    out = []
    for d in db.collection("bots").where("owner", "==", uid).where("deleted", "==", True).stream():
        b = d.to_dict()
        if b["deleted_at"] >= cutoff:
            left = RESTORE_DAYS - (now() - b["deleted_at"]).days
            out.append({**public_bot(d.id, b), "days_left": left})
    return out


@app.post("/api/bots/{bot_id}/restore")
def restore_bot(bot_id: str, uid: str = Depends(current_user)):
    own_bot(uid, bot_id)
    db.collection("bots").document(bot_id).update(
        {"deleted": False, "deleted_at": firestore.DELETE_FIELD, "status": "working"})
    return {"ok": True}


# --- Dashboard ---------------------------------------------------------------
@app.get("/api/dashboard")
def dashboard(uid: str = Depends(current_user)):
    since = now() - timedelta(hours=24)
    bots = list(db.collection("bots").where("owner", "==", uid).where("deleted", "==", False).stream())
    hourly = [0] * 24
    commands, active_users, top = 0, set(), []
    for d in bots:
        users = db.collection("bots").document(d.id).collection("users") \
                  .where("last_seen", ">=", since).stream()
        ids = {u.id for u in users}
        active_users |= {f"{d.id}:{i}" for i in ids}
        top.append({"username": d.to_dict()["username"], "users": len(ids)})
        for s in db.collection("stats_hourly").where("bot_id", "==", d.id).where("hour", ">=", since).stream():
            st = s.to_dict()
            commands += st["commands"]
            hourly[int((now() - st["hour"]).total_seconds() // 3600)] += st["commands"]
    return {"active_users": len(active_users), "commands": commands,
            "working_bots": sum(1 for d in bots if d.to_dict().get("status") == "working"),
            "total_bots": len(bots), "activity": hourly[::-1],
            "top_bots": sorted(top, key=lambda t: -t["users"])[:5]}


# --- Telegram webhook (one endpoint serves every bot) -------------------------
def match_reply(commands: list, text: str) -> str:
    word = text.split()[0].split("@")[0].lower()
    for c in commands:
        if c["trigger"].lower() == word:
            return c["reply"]
    for c in commands:
        if c["trigger"] == "*":      # catch-all (AI handler arrives in Phase 4)
            return c["reply"]
    return "I do not know that command. Try /help."


@app.post("/webhook/{bot_id}")
async def webhook(bot_id: str, request: Request,
                  x_telegram_bot_api_secret_token: str = Header("")):
    snap = db.collection("bots").document(bot_id).get()
    if not snap.exists:
        raise HTTPException(404)
    bot = snap.to_dict()
    if bot.get("deleted") or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, bot["webhook_secret"]):
        raise HTTPException(403)
    msg = (await request.json()).get("message") or {}
    text, chat, sender = msg.get("text"), msg.get("chat", {}).get("id"), msg.get("from", {}).get("id")
    if not text or chat is None or sender is None:
        return {"ok": True}

    ref = db.collection("bots").document(bot_id)
    ref.collection("users").document(str(sender)).set({"last_seen": now()}, merge=True)
    hour = now().replace(minute=0, second=0, microsecond=0)
    db.collection("stats_hourly").document(f"{bot_id}_{hour:%Y%m%d%H}").set(
        {"bot_id": bot_id, "hour": hour, "commands": firestore.Increment(1)}, merge=True)

    token = fernet.decrypt(bot["token_enc"].encode()).decode()
    async with httpx.AsyncClient(timeout=15) as http:
        await http.post(f"https://api.telegram.org/bot{token}/sendMessage",
                        json={"chat_id": chat, "text": match_reply(bot.get("commands", []), text)})
    return {"ok": True}
