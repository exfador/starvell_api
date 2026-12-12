import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage, StorageKey

from tg_bot_exfa import app
from tg_bot_exfa.handlers import callbacks as cb
from tg_bot_exfa.handlers import seller
from tg_bot_exfa.states.autodelivery import AutodeliveryFlow
from tg_bot_exfa.storage.db import Database
from api.seller import SellerError


class InterfaceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Database(str(Path(temp.name) / "test.sqlite"))
        await self.db.init()
        await self.db.get_user(5)
        await self.db.set_authorized(5, True)
        ctx = Obj(config=Obj(default_language="ru"), db=self.db)
        self.enterContext(patch.object(app, "app_context", ctx))
        self.state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=5, user_id=5))
        self.bot = Obj(edit_message_text=AsyncMock(), download=AsyncMock())
        self.msg = Obj(message_id=3, chat=Obj(id=5), from_user=Obj(id=5), bot=self.bot,
                       edit_text=AsyncMock(), html_text="Test", text="Test", answer=AsyncMock(), delete=AsyncMock())
        self.cb = Obj(message=self.msg, from_user=self.msg.from_user, data="", answer=AsyncMock())

    async def test_refund_is_not_executed_when_cancelled(self):
        with patch.object(cb, "refund_order", AsyncMock()) as refund:
            self.cb.data = "order:refund:test"
            await cb.start_order_refund(self.cb, self.state)
            self.cb.data = "order:refund_no:test"
            await cb.cancel_order_refund(self.cb, self.state)
            refund.assert_not_awaited()
        self.assertIsNone(await self.state.get_state())

    async def test_mock_refund_confirmation_matches_pending_order_once(self):
        with (patch.object(cb, "refund_order", AsyncMock()) as refund,
              patch.object(cb, "load_osnova_config", return_value={"SESSION_COOKIE": "test"})):
            self.cb.data = "order:refund:test"
            await cb.start_order_refund(self.cb, self.state)
            self.cb.data = "order:refund_yes:other"
            await cb.confirm_order_refund(self.cb, self.state)
            refund.assert_not_awaited()
            self.cb.data = "order:refund_yes:test"
            await cb.confirm_order_refund(self.cb, self.state)
            await cb.confirm_order_refund(self.cb, self.state)
            refund.assert_awaited_once_with("test", "test", None)
        self.assertIsNone(await self.state.get_state())

    async def test_adding_and_listing_template_escapes_markup(self):
        await cb.start_template_add(self.cb, self.state)
        self.msg.text = "<template> & demo"
        await cb.handle_template_add_text(self.msg, self.state)
        self.assertIsNone(await self.state.get_state())
        self.cb.data = "templates:list:1"
        await cb.show_templates_list(self.cb)
        self.assertIn("&lt;template&gt; &amp; demo", self.msg.edit_text.await_args.args[0])
        self.assertEqual(await self.db.count_templates(), 1)

    async def test_stock_upload_and_cancel_clear_file_mode(self):
        async def download(doc, destination):
            destination.write(b"unit:2")
            destination.seek(0)
        self.bot.download.side_effect = download
        self.msg.document = Obj(file_size=6)
        await self.state.set_state(AutodeliveryFlow.waiting_file)
        await self.state.update_data(ad_map={"1": "A&B"}, ad_name="A&B", ad_return_item_id="1", last_message_id=3)
        await cb.ad_on_file(self.msg, self.state)
        self.assertEqual(await self.db.count_autodelivery("A&B"), 2)
        self.assertIn("A&amp;B", self.bot.edit_message_text.await_args.args[0])
        self.assertIsNone(await self.state.get_state())
        self.cb.data = "ad:item_add:1"
        await cb.ad_item_add(self.cb, self.state)
        self.cb.data = "ad:item:1"
        await cb.ad_item(self.cb, self.state)
        self.assertIsNone(await self.state.get_state())

    async def test_stats_failure_provides_retry_and_back(self):
        self.cb.data = "seller:stats:0"
        with (patch.object(seller.Seller, "__aenter__", AsyncMock(side_effect=SellerError("offline"))),
              self.assertLogs("exfador.seller", level="WARNING")):
            await seller.open_screen(self.cb, self.state)
        buttons = self.msg.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([row[0].callback_data for row in buttons], ["seller:stats:0", "back:main"])

    async def test_notification_toggle_persists_and_restores(self):
        for kind in ("chat", "orders"):
            self.cb.data = f"seller:notify:{kind}"
            for expected in (0, 1):
                await seller.notifications(self.cb, self.state)
                self.assertEqual((await self.db.get_user(5))["notify_" + kind], expected)

    async def test_image_caption_failure_reported_for_both_upload_types(self):
        await self.state.update_data(reply_chat_id="test")
        self.msg.document = Obj(file_size=1, mime_type="image/jpeg", file_name="test.jpg")
        self.msg.photo = [self.msg.document]
        self.msg.caption = "text"
        with patch.object(cb, "_send_reply_image_from_state", AsyncMock(return_value=(True, "failure", "test"))):
            await cb.handle_chat_reply_photo(self.msg, self.state)
            await cb.handle_chat_reply_document(self.msg, self.state)
        self.assertEqual(self.msg.answer.await_count, 2)
        for call in self.msg.answer.await_args_list:
            self.assertIn("failure", call.args[0])
