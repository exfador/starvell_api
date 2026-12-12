import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import tg_bot_exfa.app as app
from tg_bot_exfa.handlers.start import CommunityIntroMiddleware, cmd_start, tr
from tg_bot_exfa.states.auth import StartFlow
from tg_bot_exfa.storage.db import Database
from tg_bot_exfa.storage.fsm import SQLiteStorage


class FakeBot(Bot):
    def __init__(self):
        super().__init__("123456:mock")
        self.sent = []
        self.fail_edit = False

    async def __call__(self, method, request_timeout=None):
        self.sent.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, EditMessageText) and self.fail_edit:
            raise TelegramBadRequest(method, "message can't be edited")
        if not isinstance(method, (SendMessage, EditMessageText)):
            raise AssertionError(type(method))
        return Message(message_id=50, date=1, chat=Chat(id=method.chat_id, type="private"), text=method.text)


class CommunityIntroTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "bot.sqlite3")
        self.bot = FakeBot()
        self.addAsyncCleanup(self.bot.session.close)
        self.enterContext(patch.object(app, "app_context", SimpleNamespace(config=SimpleNamespace(default_language="ru"))))
        self.sequence = 0
        await self.restart()

    async def restart(self):
        self.db = Database(self.path)
        await self.db.init()
        app.app_context.db = self.db
        storage = SQLiteStorage(self.path)
        await storage.init()
        self.dp = Dispatcher(storage=storage)
        gate = CommunityIntroMiddleware()
        self.dp.message.outer_middleware(gate)
        self.dp.callback_query.outer_middleware(gate)
        self.dp.message.register(cmd_start, CommandStart())

    def state(self, uid=1):
        return self.dp.fsm.get_context(bot=self.bot, chat_id=uid, user_id=uid)

    async def dispatch(self, uid=1, *, text="/start", button=None, chat_type="private"):
        self.sequence += 1
        self.bot.sent.clear()
        sender = User(id=uid, first_name="User", is_bot=False)
        author = User(id=self.bot.id, first_name="Bot", is_bot=True) if button else sender
        msg = Message(message_id=17, date=1, chat=Chat(id=uid, type=chat_type), from_user=author, text=text)
        parts = {"message": msg}
        if button:
            parts = {"callback_query": CallbackQuery(id=str(self.sequence), from_user=sender,
                                                    chat_instance="local", message=msg, data=button)}
        await self.dp.feed_update(self.bot, Update(update_id=self.sequence, **parts))
        return self.bot.sent[-1] if self.bot.sent else None

    async def test_first_start_and_repeat_show_links_without_recording_consent(self):
        for _ in range(2):
            prompt = await self.dispatch()
            self.assertEqual(prompt.text, tr.t("ru", "community_intro"))
            top, bottom = prompt.reply_markup.inline_keyboard
            self.assertEqual([b.url for b in top], ["https://t.me/coxerhub_ch", "https://t.me/coxerhub"])
            self.assertEqual(len(bottom), 1)
            self.assertEqual(bottom[0].callback_data, "community:continue")
            self.assertFalse((await self.db.get_user(1))["community_intro_completed"])
            self.assertIsNone(await self.state().get_state())

    async def test_continue_before_password_is_not_authorization(self):
        await self.dispatch()
        prompt = await self.dispatch(button="community:continue")
        self.assertIsInstance(prompt, EditMessageText)
        self.assertEqual(prompt.text, tr.t("ru", "enter_password"))
        self.assertEqual((await self.state().get_data())["last_message_id"], 17)
        self.assertEqual(await self.state().get_state(), StartFlow.waiting_password.state)
        self.assertFalse((await self.db.get_user(1))["authorized"])
        self.assertTrue((await self.db.get_user(1))["community_intro_completed"])
        self.assertEqual((await self.dispatch(2)).text, tr.t("ru", "community_intro"))

    async def test_existing_user_old_button_then_restart_and_start(self):
        await self.db.get_user(1)
        await self.db.set_authorized(1, True)
        await self.db.set_language(1, "en")
        self.assertEqual((await self.dispatch(button="menu:stats")).text, tr.t("en", "community_intro"))
        result = await self.dispatch(button="community:continue")
        self.assertEqual(result.text, tr.t("en", "main_menu"))
        await self.restart()
        self.assertEqual((await self.dispatch()).text, tr.t("en", "main_menu"))

    async def test_user_without_language_gets_language_selection(self):
        await self.db.get_user(1)
        await self.db.set_authorized(1, True)
        prompt = await self.dispatch(button="community:continue")
        self.assertEqual(prompt.text, tr.t("ru", "choose_language"))
        self.assertEqual([b.callback_data for row in prompt.reply_markup.inline_keyboard for b in row],
                         ["lang:ru", "lang:en"])
        self.assertEqual(await self.state().get_state(), StartFlow.choosing_language.state)

    async def test_old_continue_does_not_reset_dialog(self):
        await self.dispatch(button="community:continue")
        await self.state().set_state("test:editing")
        self.assertIsInstance(await self.dispatch(button="community:continue"), AnswerCallbackQuery)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertEqual(await self.state().get_state(), "test:editing")

    async def test_locked_user_cannot_enter_via_continue(self):
        await self.db.get_user(1)
        await self.db.set_blocked_until(1, int(time.time()) + 60)
        self.assertEqual((await self.dispatch(button="community:continue")).text, tr.t("ru", "start_blocked"))
        self.assertIsNone(await self.state().get_state())

    async def test_old_message_falls_back_to_new_prompt(self):
        self.bot.fail_edit = True
        result = await self.dispatch(button="community:continue")
        self.assertIsInstance(result, SendMessage)
        self.assertEqual((await self.state().get_data())["last_message_id"], 50)

    async def test_group_callback_does_not_complete_private_intro(self):
        await self.dispatch(button="community:continue", chat_type="group")
        self.assertFalse((await self.db.get_user(1))["community_intro_completed"])

    async def test_legacy_migration_and_concurrent_clicks(self):
        legacy = self.path + ".legacy"
        with sqlite3.connect(legacy) as conn:
            conn.execute("CREATE TABLE users(user_id INTEGER PRIMARY KEY, language TEXT, authorized INTEGER)")
            conn.execute("INSERT INTO users VALUES (1, 'ru', 1)")
        conn.close()
        db = Database(legacy)
        await db.init()
        row = await db.get_user(1)
        self.assertEqual((row["language"], row["authorized"], row["community_intro_completed"]), ("ru", 1, 0))
        results = await asyncio.gather(db.complete_community_intro(1), Database(legacy).complete_community_intro(1))
        self.assertEqual(sorted(results), [False, True])
        await db.init()
        self.assertEqual((await db.get_user(1))["community_intro_completed"], 1)
