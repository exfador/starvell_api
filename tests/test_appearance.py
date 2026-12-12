import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from tg_bot_exfa import app, config
from tg_bot_exfa.appearance import TelegramAppearance, animated, has_icons, render
from tg_bot_exfa.exf_langue.strings import Translations
from tg_bot_exfa.handlers import callbacks, plugins, seller, start
from tg_bot_exfa.keyboards.menus import Keyboards
from tg_bot_exfa.middleware import protect_router
from tg_bot_exfa.storage.db import Database


class AppearanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ui = TelegramAppearance()
        self.method = SendMessage(chat_id=17, text="👋 Hello\n<code>💎 A&amp;B</code>", parse_mode="HTML",
                                  reply_markup=Keyboards().community_intro(lambda k: Translations().t("ru", k)).as_markup())

    async def test_intro_icons_and_colors_are_independent_of_recipient(self):
        sender = AsyncMock(return_value=True)
        for uid in (17, 18):
            await self.ui(sender, None, self.method.model_copy(update={"chat_id":uid}))
            out = sender.await_args.args[1]
            self.assertIn('<tg-emoji emoji-id=', out.text)
            self.assertTrue(out.text.endswith("<code>💎 A&amp;B</code>"))
            buttons = [b for row in out.reply_markup.inline_keyboard for b in row]
            self.assertTrue(all(b.icon_custom_emoji_id for b in buttons))
            self.assertEqual([b.style for b in buttons], ["primary", "primary", "success"])
        self.assertFalse(animated(self.method))

    async def test_emoji_rejection_retries_plain_once(self):
        send = AsyncMock(side_effect=[TelegramBadRequest(self.method, "CUSTOM_EMOJI_INVALID"), True, True])
        with self.assertLogs("exfador.appearance", level="WARNING"):
            await self.ui(send, None, self.method)
        await self.ui(send, None, self.method)
        self.assertEqual([animated(call.args[1]) for call in send.await_args_list], [True, False, False])
        self.assertEqual(send.await_args.args[1].reply_markup.inline_keyboard[1][0].style, "success")

    async def test_no_resend_on_timeout_or_unrelated_rejection(self):
        for error in (TimeoutError(), TelegramBadRequest(self.method, "message is not modified")):
            send = AsyncMock(side_effect=error)
            with self.assertRaises(type(error)):
                await self.ui(send, None, self.method)
            send.assert_awaited_once()

    async def test_silently_removed_icons_repair_only_the_keyboard(self):
        sent = Message(message_id=55, date=1, chat=Chat(id=17,type="private"), text="Hello")
        send = AsyncMock(side_effect=[sent, True])
        with self.assertLogs("exfador.appearance", level="WARNING"):
            await self.ui(send, None, self.method)
        repair = send.await_args.args[1]
        self.assertIsInstance(repair, EditMessageReplyMarkup)
        self.assertEqual(repair.message_id, 55)
        self.assertFalse(has_icons(repair.reply_markup))
        self.assertEqual(repair.reply_markup.inline_keyboard[0][0].text, "💬 Чат")

    def test_explicit_plain_text_and_entities_unchanged(self):
        plain = self.method.model_copy(update={"parse_mode": None})
        self.assertEqual(render(plain, True).text, plain.text)
        self.assertEqual(render(self.method.model_copy(update={"entities":[1]}), True).text, self.method.text)


class MenuIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {"STARVELL_API_KEY":"test"}))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = self.db = Database(str(Path(tmp.name) / "test.sqlite"))
        await db.init()
        await db.get_user(5)
        await db.set_authorized(5, True)
        await db.complete_community_intro(5)
        cfg = config.BotConfig("123:dummy", "hash", "ru", str(Path(tmp.name) / "config.json"))
        self.pm = SimpleNamespace(plugins={}, remove=MagicMock())
        ctx = SimpleNamespace(config=cfg, db=db, plugin_manager=self.pm)
        self.enterContext(patch.object(app, "app_context", ctx))
        self.enterContext(patch.object(config, "load_config", return_value=cfg))
        self.enterContext(patch.object(callbacks, "fetch_latest_tag", return_value="1.0"))
        self.enterContext(patch.object(seller, "stats_cache", None))
        self.enterContext(patch.object(seller, "locks", {}))
        client = self.enterContext(patch.object(seller, "Seller")).return_value.__aenter__.return_value
        client.profile = AsyncMock(return_value={"username":"A&B"})
        client.request = AsyncMock(return_value=dict(rubBalance=10, heldRubBalance=0, withdrawableRubBalance=10))
        client.sales = AsyncMock(return_value=([],False))
        client.page = AsyncMock(return_value=([],False))
        self.client = client
        self.bot = Bot(cfg.token, default=DefaultBotProperties(parse_mode="HTML"))
        self.addAsyncCleanup(self.bot.session.close)
        self.sent = []
        async def transport(make_request, bot, method):
            self.sent.append(method)
            return True
        self.bot.session.middleware(TelegramAppearance())
        self.bot.session.middleware(transport)
        self.dp = Dispatcher()
        self.dp.callback_query.outer_middleware(start.CommunityIntroMiddleware())
        self.tr = Translations()
        for module in (start, callbacks, plugins):
            self.enterContext(patch.object(module, "tr", self.tr))
        for module in (seller, callbacks, plugins):
            router = Router()
            protect_router(router)
            router.callback_query.handlers.extend(module.router.callback_query.handlers)
            for middleware in module.router.callback_query.middleware:
                router.callback_query.middleware(middleware)
            self.dp.include_router(router)
        self.n = 0

    async def click(self, action):
        self.n += 1
        self.sent.clear()
        sender = User(id=5, first_name="Test", is_bot=False, is_premium=self.premium)
        msg = Message(message_id=3, date=1, chat=Chat(id=5, type="private"), text="Menu",
                      from_user=User(id=self.bot.id, first_name="Desk", is_bot=True))
        cb = CallbackQuery(id=str(self.n), from_user=sender, chat_instance="local", data=action, message=msg)
        await self.dp.feed_update(self.bot, Update(update_id=self.n,callback_query=cb))
        self.assertTrue(any(isinstance(m, AnswerCallbackQuery) for m in self.sent), action)
        edits = [m for m in self.sent if isinstance(m, EditMessageText)]
        self.assertTrue(edits, action)
        last = edits[-1]
        self.assertNotIn("⚠️ Не удалось", last.text)
        self.assertNotIn("Could not load", last.text)
        self.assertLessEqual(len(last.text),4096)
        self.assertIsNotNone(last.reply_markup, action)
        buttons = [b for row in last.reply_markup.inline_keyboard for b in row]
        for b in buttons:
            self.assertTrue(b.text.strip(), action)
            self.assertLessEqual(len((b.callback_data or "").encode()),64)
            self.assertFalse(b.text.startswith("btn_"))
            if b.callback_data == "back:main":
                self.assertIn(b.text, {"Главное меню", "Main menu"})
        return last, buttons

    async def test_every_section_for_both_languages_and_subscription_states(self):
        for lang, self.premium in (("ru",None), ("en",True)):
            await self.db.set_language(5,lang)
            for page in ("back:main","menu:settings"):
                root, buttons = await self.click(page)
                self.assertIn("<tg-emoji",root.text)
                self.assertEqual(len(buttons),8)
                self.assertTrue(all(b.icon_custom_emoji_id for b in buttons))
                for b in buttons:
                    action = b.callback_data
                    with self.subTest(lang=lang, action=action):
                        result, sub = await self.click(action)
                        self.assertIn("<tg-emoji", result.text, action)
                        if action in ("menu:plugins","menu:info"):
                            self.assertTrue(any(t.url=="https://coxerhub.com" and t.style=="success" for t in sub))
                        if action == "back:main":
                            continue
                        if action == "settings:change_password":
                            self.assertEqual(sub[-1].callback_data,"settings:cancel")
                        else:
                            self.assertEqual(sub[-1].callback_data,page)
                        returned, _ = await self.click(sub[-1].callback_data)
                        self.assertEqual(returned.text,root.text)

    async def test_plugin_and_template_confirmation(self):
        self.premium = None
        self.pm.plugins["item"] = SimpleNamespace(name="A&B")
        prompt, buttons = await self.click("plugins:remove:item")
        self.pm.remove.assert_not_called()
        self.assertIn("A&amp;B",prompt.text)
        self.assertEqual(buttons[-1].callback_data,"plugins:confirm:item")
        self.assertEqual(buttons[-1].style,"danger")
        tid = await self.db.add_template("Hello <you>")
        prompt, buttons = await self.click(f"templates:delete_item:{tid}:1")
        self.assertIn("&lt;you&gt;",prompt.text)
        self.assertEqual(await self.db.count_templates(), 1)
        await self.click(buttons[0].callback_data)
        self.assertEqual(await self.db.count_templates(), 1)
        await self.click(f"templates:delete_item:{tid}:1")
        await self.click(buttons[-1].callback_data)
        self.assertEqual(await self.db.count_templates(), 0)

    async def test_language_and_toggle_roundtrips_on_local_data(self):
        self.premium = None
        for lang in ("en", "ru"):
            await self.click("menu:lang")
            menu, buttons = await self.click("lang:" + lang)
            self.assertEqual((await self.db.get_user(5))["language"], lang)
            self.assertEqual(buttons[0].text, "Продажи" if lang == "ru" else "Sales")
            self.assertIn("<tg-emoji", menu.text)
        for action, field in (("prefix:toggle","watermark_on"), ("welcome:toggle","welcome_enabled")):
            before = getattr(app.app_context.config, field)
            await self.click(action)
            self.assertNotEqual(getattr(app.app_context.config, field), before)
            await self.click(action)
            self.assertEqual(getattr(app.app_context.config, field), before)
        for key in ("chat","orders"):
            before = (await self.db.get_user(5))["notify_" + key]
            for expected in (not before, before):
                await self.click("seller:notify:" + key)
                self.assertEqual((await self.db.get_user(5))["notify_" + key], expected)

    async def test_cancel_every_edit_and_clear_state(self):
        self.premium = None
        for action, parent in (
            ("ad:add","menu:ad"), ("plugins:add","menu:plugins"),
            ("templates:add","menu:templates"), ("settings:change_password","menu:settings"),
            ("prefix:change","menu:prefix"), ("welcome:change_text","menu:welcome"),
            ("welcome:change_cooldown","menu:welcome"),
        ):
            with self.subTest(action=action):
                original, _ = await self.click(parent)
                _, buttons = await self.click(action)
                state = self.dp.fsm.get_context(bot=self.bot,chat_id=5,user_id=5)
                self.assertIsNotNone(await state.get_state())
                result, _ = await self.click(buttons[-1].callback_data)
                self.assertEqual(result.text,original.text)
                self.assertIsNone(await state.get_state())

    async def test_plugin_toggle_and_removal_with_a_fake_manager(self):
        self.premium = None
        item = SimpleNamespace(name="Test", uuid="id", enabled=True, version="1", credits="", description="",
                               module=object(), load_error=None)
        self.pm.plugins["id"] = item
        self.pm.enable = lambda key: setattr(self.pm.plugins[key],"enabled",True)
        self.pm.disable = lambda key: setattr(self.pm.plugins[key],"enabled",False)
        self.pm.remove.side_effect = self.pm.plugins.pop
        with (patch.object(plugins, "sync_bot_commands", AsyncMock()),
              patch.object(plugins, "asyncio", SimpleNamespace(sleep=AsyncMock()))):
            for expected in (False,True):
                _, buttons = await self.click("plugins:item:id")
                await self.click(buttons[0].callback_data)
                self.assertEqual(item.enabled, expected)
            _, buttons = await self.click("plugins:remove:id")
            await self.click(buttons[0].callback_data)
            self.pm.remove.assert_not_called()
            _, buttons = await self.click("plugins:remove:id")
            await self.click(buttons[1].callback_data)
            await self.click(buttons[1].callback_data)
            self.pm.remove.assert_called_once_with("id")

    def back_action(self, buttons):
        matches = [b.callback_data for b in buttons if b.text.removeprefix("⬅️ ") in ("Назад", "Back")]
        self.assertEqual(len(matches), 1)
        self.assertNotEqual(matches[0],"back:main")
        return matches[0]

    async def test_paged_seller_lists_and_notification_origin(self):
        self.premium = None
        self.client.page.return_value = ([], True)
        for lang in ("ru", "en"):
            await self.db.set_language(5, lang)
            for kind in ("chats", "orders", "reviews"):
                first, one = await self.click(f"seller:{kind}:0")
                second, two = await self.click(next(b.callback_data for b in one if b.text == "→"))
                _, three = await self.click(next(b.callback_data for b in two if b.text == "→"))
                step, previous = await self.click(self.back_action(three))
                self.assertEqual(step.text, second.text)
                step, root = await self.click(self.back_action(previous))
                self.assertEqual(step.text, first.text)
                self.assertEqual(root[-1].callback_data, "back:main")
                if kind == "reviews":
                    continue
                _, markup = seller.notification_view(kind, 4, lang == "ru")
                launch = markup.inline_keyboard[0][0].callback_data
                _, notice_first = await self.click(launch)
                _, notice_second = await self.click(next(b.callback_data for b in notice_first if b.text == "→"))
                await self.click(f"seller:{kind}:0")
                _, returned = await self.click(self.back_action(notice_second))
                notice, reopen = await self.click(self.back_action(returned))
                self.assertTrue(notice.text.endswith("· 4"))
                self.assertEqual(reopen[0].callback_data, launch)

    async def test_template_pages_and_cancel_delete_restore_exact_list(self):
        self.premium = None
        for i in range(11):
            await self.db.add_template(f"Reply {i}")
        for view in ("list","delete"):
            _, first = await self.click(f"templates:{view}:1")
            second, buttons = await self.click(next(b.callback_data for b in first if b.callback_data.endswith(":2")))
            _, third = await self.click(next(b.callback_data for b in buttons if b.callback_data.endswith(":3")))
            result, buttons = await self.click(self.back_action(third))
            self.assertEqual(result.text, second.text)
            if view == "delete":
                _, confirm = await self.click(buttons[0].callback_data)
                result, buttons = await self.click(confirm[0].callback_data)
                self.assertEqual(result.text, second.text)
            self.assertEqual(self.back_action(buttons), f"templates:{view}:1")
            self.assertEqual(self.back_action(first), "menu:templates")
        self.assertEqual(await self.db.count_templates(), 11)

    async def test_plugin_card_back_and_cancel_keep_installed_page(self):
        self.premium = None
        empty, buttons = await self.click("plugins:list")
        _, upload = await self.click(next(b.callback_data for b in buttons if b.callback_data and b.callback_data.startswith("plugins:add")))
        result, buttons = await self.click(upload[-1].callback_data)
        self.assertEqual(result.text, empty.text)
        self.assertEqual(self.back_action(buttons), "menu:plugins")
        self.assertIsNone(await self.dp.fsm.get_context(bot=self.bot,chat_id=5,user_id=5).get_state())
        for i in range(10):
            key = f"plugin-{i:02d}"
            self.pm.plugins[key] = SimpleNamespace(name=key, uuid=key, enabled=True, version="1", credits="",
                                                   description="", module=object(), load_error=None)
        second, buttons = await self.click("plugins:list:2")
        _, item = await self.click(buttons[0].callback_data)
        _, confirm = await self.click(item[1].callback_data)
        _, item = await self.click(confirm[0].callback_data)
        returned, buttons = await self.click(self.back_action(item))
        self.assertEqual(returned.text,second.text)
        _, first = await self.click(self.back_action(buttons))
        self.assertEqual(self.back_action(first),"menu:plugins")
        self.pm.remove.assert_not_called()

    async def test_stock_back_from_item_and_cancellation(self):
        self.premium = None
        await self.db.add_autodelivery_items("Test", ["example"])
        stock, buttons = await self.click("menu:ad")
        listing, items = await self.click(buttons[0].callback_data)
        item, actions = await self.click(items[0].callback_data)
        for action in (actions[0],actions[1]):
            _, form = await self.click(action.callback_data)
            result, actions = await self.click(form[-1].callback_data)
            self.assertEqual(result.text, item.text)
        result, parents = await self.click(self.back_action(actions))
        self.assertEqual(result.text,listing.text)
        result, _ = await self.click(self.back_action(parents))
        self.assertEqual(result.text,stock.text)
