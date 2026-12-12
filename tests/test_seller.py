import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import tg_bot_exfa.app as app
from api.bump import normalize_bump_response
from api.seller import Seller, SellerError
from tg_bot_exfa.config import BotConfig, save_config
from tg_bot_exfa.exf_langue.strings import Translations
from tg_bot_exfa.handlers import seller, callbacks
from tg_bot_exfa.keyboards.menus import Keyboards
from tg_bot_exfa import monitor


class SellerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_read_routes_are_allowed(self):
        for route in ["messages/send", "orders/refund", "offers/bump", "chats/read"]:
            with self.assertRaises(ValueError):
                await Seller().request(route)

    async def test_sales_paging_and_overlap(self):
        client = Seller()
        client.request = AsyncMock(side_effect=[
            {"data": [{"id": "a", "basePrice": 100}], "hasMore": True},
            {"data": [{"id": "a", "basePrice": 200}, {"id": "b"}], "hasMore": False},
        ])
        with patch("api.seller.asyncio.sleep", AsyncMock()):
            rows, incomplete = await client.sales()
        self.assertEqual(len(rows), 2)
        self.assertFalse(incomplete)
        self.assertEqual(rows[0]["basePrice"], 200)
        client.request.assert_awaited_with("orders/list", {"limit": 200, "offset": 1})

    async def test_incomplete_response_is_not_empty_sales(self):
        client = Seller()
        for value in ({"items": []}, {"data": []}, {"data": [], "hasMore": True}):
            client.request = AsyncMock(return_value=value)
            with self.assertRaises(SellerError):
                await client.sales()

    async def test_message_boundary_uses_oldest_id(self):
        client = Seller()
        client.request = AsyncMock(return_value={"data": [{"id": "3"}, {"id": "2"}], "hasMoreBefore": True})
        _, cursor = await client.history("chat")
        self.assertEqual(cursor, "2")
        with self.assertRaises(SellerError):
            await client.history("chat", cursor)

    async def test_stats_use_seller_amount_and_refunds_are_distinct(self):
        data = [dict(createdAt="2026-01-01T00:00:00Z", basePrice=15000, totalPrice=16000, status=status)
                for status in ("COMPLETED", "REFUND")]
        client = SimpleNamespace(sales=AsyncMock(return_value=(data, True)))
        with patch.object(seller, "stats_cache", None):
            text = await seller.statistics(client, True)
            self.assertIn("Завершено · 1 · 150.00 ₽", text)
            self.assertIn("Возвраты · 1 · 150.00 ₽", text)
            self.assertIn("неполные", text)
            self.assertNotIn("160.00", text)

    async def test_profile_and_list_screens(self):
        client = SimpleNamespace(
            profile=AsyncMock(return_value={"username": "<demo>"}),
            request=AsyncMock(return_value=dict(rubBalance=10, heldRubBalance=20, withdrawableRubBalance=30)),
            page=AsyncMock(return_value=([], False)))
        for ru in (True, False):
            text, _ = await seller.screen(client, "profile", 0, ru)
            self.assertIn("&lt;demo&gt;", text)
            self.assertIn("0.30", text)
            for name in ("chats", "reviews", "orders"):
                text, buttons = await seller.screen(client, name, 5, ru)
                self.assertIn("2", text)
                self.assertEqual(buttons[0][0].callback_data, f"seller:{name}:0")

    async def test_chat_counters_are_plain_and_buttons_match_row_numbers(self):
        rows = [dict(id="chat/a", unreadMessageCount=0), {}, dict(id="chat-b", unreadMessageCount=4)]
        client = SimpleNamespace(page=AsyncMock(return_value=(rows, True)))
        for ru, label in ((True, "Непрочитанных"), (False, "Unread")):
            text, buttons = await seller.screen(client, "chats", 5, ru)
            self.assertIn(f"6. {label} · 0", text)
            self.assertIn(f"8. {label} · 4", text)
            self.assertNotIn("<a ", text)
            self.assertNotIn("<u>", text)
            self.assertEqual([(b.text, b.url) for b in buttons[0]], [
                ("6", "https://starvell.com/chat/chat%2Fa"),
                ("8", "https://starvell.com/chat/chat-b"),
            ])
            self.assertEqual([b.callback_data for b in buttons[1]], ["seller:chats:0", "seller:chats:10"])
            self.assertEqual(buttons[-1][0].url, "https://starvell.com/chat")

    async def test_no_message_text_in_chat_listing(self):
        row = dict(lastMessage={"content": "PRIVATE", "createdAt": None}, unreadMessageCount=4)
        text = seller.list_text("chats", [row], 0, True)
        self.assertIn("4", text)
        self.assertNotIn("PRIVATE", text)

    async def test_read_only_menu_both_languages(self):
        with patch.dict(os.environ, {"STARVELL_API_KEY": "test"}):
            tr = Translations()
            for lang in ("ru", "en"):
                kb = Keyboards()
                t = lambda key: tr.t(lang, key)
                title, update, status = t("main_menu").split("\n\n")
                self.assertIn("Starvell", title)
                self.assertIn("<b>45 ", update)
                self.assertTrue(status.startswith("<blockquote><b>"))
                self.assertIn("</b>\n", status)
                menu = list(kb.main_menu(t).buttons)
                self.assertEqual(len(menu), 8)
                settings = list(kb.settings_menu(t).buttons)
                self.assertEqual(len({b.callback_data for b in menu + settings}), 16)
                for item in menu + settings:
                    self.assertLessEqual(len(item.callback_data.encode()), 64)
                    self.assertFalse(item.text.startswith("btn_"))
                self.assertEqual([b.callback_data for b in kb.settings_menu(t).buttons],
                                 ["menu:notifications", "menu:lang", "menu:templates", "menu:welcome",
                                  "menu:prefix", "menu:info", "settings:change_password", "back:main"])

    async def test_persistence_does_not_copy_environment_token(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"BOT_TOKEN": "dummy"}):
            path = Path(tmp) / "config.json"
            save_config(BotConfig("dummy", "hash", "ru", str(path)))
            self.assertNotIn("BOT_TOKEN", json.loads(path.read_text(encoding="utf-8")))

    async def test_html_is_not_bump_success(self):
        self.assertFalse(normalize_bump_response(200, "text/html", "<html>offline</html>")["success"])
        self.assertTrue(normalize_bump_response(204, "", "")["success"])

    async def test_failed_history_does_not_commit_newest_id(self):
        chat = dict(id="chat", unreadMessageCount=2, lastMessage={"id": "2", "content": "last", "authorId": 2})
        db = SimpleNamespace(get_last_notified_message=AsyncMock(return_value="0"), set_last_notified_message=AsyncMock())
        with (patch.object(monitor, "fetch_chats", AsyncMock(return_value={"pageProps": {"chats": [chat]}})),
              patch.object(monitor, "load_config", return_value={"AUTO_READ_CHATS": True}),
              patch.object(monitor, "fetch_chat_messages_page", AsyncMock(side_effect=RuntimeError("offline"))),
              patch.object(monitor, "mark_chat_read", AsyncMock()) as mark,
              patch.object(monitor, "send_chat_notification", AsyncMock()) as notify,
              self.assertLogs("exfador.monitor", level="WARNING")):
            await monitor._check_chats("test", db, user_id=1)
        db.set_last_notified_message.assert_not_awaited()
        notify.assert_not_awaited()
        mark.assert_not_awaited()

    async def test_201_messages_pass_old_page_boundary(self):
        pages = [dict(items=[{"id": str(j)} for j in range(i, max(i-50, -1), -1)],
                      next_cursor=str(i-49), has_more_before=i>50) for i in [201,151,101,51,1]]
        with patch.object(monitor, "fetch_chat_messages_page", AsyncMock(side_effect=pages)):
            messages = await monitor._scan_new_messages("test", "chat", None, "0", 201)
        self.assertEqual(len(messages), 202)
        self.assertEqual(messages[-1]["id"], "0")
