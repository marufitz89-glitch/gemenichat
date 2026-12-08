"""BotHive Phase 4: dynamic Aiogram polling runtime.

This runtime executes the platform's declarative command/reply configuration.
It intentionally does NOT execute arbitrary user-uploaded Python files.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import Message
from cryptography.fernet import Fernet, InvalidToken
from firebase_admin import firestore

log = logging.getLogger("bothive.runtime")


def utcnow():
    return datetime.now(timezone.utc)


class RuntimeErrorBase(Exception):
    pass


class BotRuntimeManager:
    def __init__(self, db, fernet: Fernet, *, max_bots: int = 5):
        self.db = db
        self.fernet = fernet
        self.max_bots = max_bots
        self._tasks: dict[str, asyncio.Task] = {}
        self._bots: dict[str, Bot] = {}
        self._dispatchers: dict[str, Dispatcher] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._closing = False

    def _lock(self, bot_id: str) -> asyncio.Lock:
        return self._locks.setdefault(bot_id, asyncio.Lock())

    def _bot_ref(self, bot_id: str):
        return self.db.collection("bots").document(bot_id)

    def _write_status(self, bot_id: str, status: str, **extra):
        self._bot_ref(bot_id).set(
            {"status": status, "runtime_updated_at": utcnow(), **extra},
            merge=True,
        )

    def _write_log(self, bot_id: str, level: str, message: str):
        # Keep messages short; never log bot tokens or full update payloads.
        ref = self._bot_ref(bot_id).collection("runtime_logs").document()
        ref.set({
            "level": level,
            "message": str(message)[:1000],
            "created_at": utcnow(),
        })

    async def _load_bot(self, bot_id: str) -> dict[str, Any]:
        snap = await asyncio.to_thread(self._bot_ref(bot_id).get)
        if not snap.exists:
            raise RuntimeErrorBase("Bot not found.")
        data = snap.to_dict() or {}
        if data.get("deleted"):
            raise RuntimeErrorBase("Deleted bots cannot be started.")
        return data

    def _build_dispatcher(self, bot_id: str, commands: list[dict]) -> Dispatcher:
        dp = Dispatcher()

        @dp.message(Command("start"))
        async def start_handler(message: Message):
            reply = self._find_reply(commands, "/start")
            await message.answer(reply or "Welcome! Your bot is live.")

        @dp.message(Command("help"))
        async def help_handler(message: Message):
            reply = self._find_reply(commands, "/help")
            await message.answer(reply or "Available commands: /start, /help")

        @dp.message()
        async def text_handler(message: Message):
            text = (message.text or "").strip()
            if not text:
                return
            reply = self._find_reply(commands, text.split()[0].split("@")[0])
            if reply:
                await message.answer(reply)
            else:
                await message.answer("I do not know that command. Try /help.")

        return dp

    @staticmethod
    def _find_reply(commands: list[dict], trigger: str):
        trigger = trigger.lower()
        for item in commands or []:
            if str(item.get("trigger", "")).lower() == trigger:
                return str(item.get("reply", ""))[:4096]
        for item in commands or []:
            if item.get("trigger") == "*":
                return str(item.get("reply", ""))[:4096]
        return None

    async def start(self, bot_id: str) -> dict:
        async with self._lock(bot_id):
            task = self._tasks.get(bot_id)
            if task and not task.done():
                return {"bot_id": bot_id, "status": "running", "message": "Already running."}

            if len([t for t in self._tasks.values() if not t.done()]) >= self.max_bots:
                raise RuntimeErrorBase(f"Runtime bot limit reached ({self.max_bots}).")

            data = await self._load_bot(bot_id)
            encrypted = data.get("token_enc")
            if not encrypted:
                raise RuntimeErrorBase("Bot token is missing.")
            try:
                token = self.fernet.decrypt(encrypted.encode()).decode()
            except (InvalidToken, ValueError):
                raise RuntimeErrorBase("Bot token cannot be decrypted. Check ENCRYPTION_KEY.")

            bot = Bot(token=token)
            dp = self._build_dispatcher(bot_id, data.get("commands", []))
            try:
                # Long polling and webhooks cannot be active simultaneously.
                await bot.delete_webhook(drop_pending_updates=False)
                me = await bot.get_me()
            except Exception:
                await bot.session.close()
                raise

            self._bots[bot_id] = bot
            self._dispatchers[bot_id] = dp
            self._write_status(
                bot_id, "starting", desired_state="running",
                runtime_username=me.username,
            )
            self._write_log(bot_id, "INFO", "Aiogram polling is starting.")

            task = asyncio.create_task(
                self._poll(bot_id, bot, dp),
                name=f"bothive-bot-{bot_id}",
            )
            self._tasks[bot_id] = task
            # Let the task enter polling before reporting success.
            await asyncio.sleep(0)
            return {"bot_id": bot_id, "status": "starting"}

    async def _poll(self, bot_id: str, bot: Bot, dp: Dispatcher):
        try:
            self._write_status(bot_id, "running", desired_state="running",
                               started_at=utcnow(), last_error=None)
            self._write_log(bot_id, "INFO", "Bot polling started.")
            await dp.start_polling(
                bot,
                handle_signals=False,
                close_bot_session=False,
                allowed_updates=dp.resolve_used_update_types(),
            )
        except asyncio.CancelledError:
            self._write_log(bot_id, "INFO", "Polling task stopped.")
            raise
        except Exception as exc:
            log.exception("Bot runtime crashed: %s", bot_id)
            self._write_status(bot_id, "crashed", last_error=str(exc)[:500])
            self._write_log(bot_id, "ERROR", f"Runtime crashed: {type(exc).__name__}: {exc}")
        finally:
            try:
                await bot.session.close()
            except Exception:
                pass
            self._bots.pop(bot_id, None)
            self._dispatchers.pop(bot_id, None)
            current = self._tasks.get(bot_id)
            if current is asyncio.current_task():
                self._tasks.pop(bot_id, None)
            if not self._closing:
                # Do not silently restart forever. Admin/user can explicitly restart.
                snap = await asyncio.to_thread(self._bot_ref(bot_id).get)
                if snap.exists and not snap.to_dict().get("deleted"):
                    status = snap.to_dict().get("status")
                    if status not in ("crashed", "stopped", "paused"):
                        self._write_status(bot_id, "stopped", desired_state="stopped")

    async def stop(self, bot_id: str) -> dict:
        async with self._lock(bot_id):
            task = self._tasks.get(bot_id)
            if not task or task.done():
                self._write_status(bot_id, "stopped", desired_state="stopped")
                return {"bot_id": bot_id, "status": "stopped", "message": "Already stopped."}

            self._write_status(bot_id, "stopping", desired_state="stopped")
            dp = self._dispatchers.get(bot_id)
            if dp:
                await dp.stop_polling()
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=10)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            self._tasks.pop(bot_id, None)
            self._write_status(bot_id, "stopped", desired_state="stopped",
                               stopped_at=utcnow())
            self._write_log(bot_id, "INFO", "Bot stopped by owner/admin.")
            return {"bot_id": bot_id, "status": "stopped"}

    async def restart(self, bot_id: str) -> dict:
        await self.stop(bot_id)
        return await self.start(bot_id)

    def status(self, bot_id: str) -> dict:
        task = self._tasks.get(bot_id)
        running = bool(task and not task.done())
        return {
            "bot_id": bot_id,
            "status": "running" if running else "stopped",
            "pid": None,  # in-process async task; not an OS subprocess
        }

    async def restore_desired_bots(self):
        """Resume bots marked desired_state=running after API process restart."""
        docs = await asyncio.to_thread(
            lambda: list(self.db.collection("bots")
                         .where("deleted", "==", False)
                         .where("desired_state", "==", "running").stream())
        )
        for doc in docs:
            try:
                await self.start(doc.id)
            except Exception as exc:
                self._write_status(doc.id, "crashed", last_error=str(exc)[:500])
                self._write_log(doc.id, "ERROR", f"Startup recovery failed: {exc}")

    async def shutdown(self):
        self._closing = True
        ids = list(self._tasks)
        for bot_id in ids:
            try:
                await self.stop(bot_id)
            except Exception:
                log.exception("Failed stopping bot %s during shutdown", bot_id)
        self._closing = False
