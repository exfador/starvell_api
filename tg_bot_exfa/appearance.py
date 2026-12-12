import logging
import re
import time

from aiogram.client.default import Default
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, EditMessageCaption, EditMessageReplyMarkup, SendMessage, SendPhoto, SendDocument
from aiogram.types import InlineKeyboardMarkup, Message

log = logging.getLogger("exfador.appearance")

ICONS = {
    "💎": "5309958691854754293", "💼": "5348227245599105972", "🪪": "5418115271267197333",
    "🛒": "5431492767249342908", "💬": "5417915203100613993", "⭐": "5235579393115438657",
    "📈": "5350305691942788490", "💰": "5350452584119279096", "🛍": "5350699789551935589",
    "📣": "5309984423003823246", "📁": "5357315181649076022", "📝": "5373251851074415873",
    "💡": "5312536423851630001", "⚡": "5312016608254762256", "💻": "5350554349074391003",
    "🎉": "5310228579009699834", "🏠": "5312486108309757006", "🤖": "5309832892262654231",
    "✅": "5237699328843200968", "❗": "5379748062124056162", "✍": "5238156910363950406",
    "📚": "5350481781306958339", "📆": "5433614043006903194", "🎨": "5310039132297242441",
    "🗣": "5370870893004203704", "📰": "5434144690511290129", "💸": "5309929258443874898",
    "🔎": "5309965701241379366", "❤️": "5312138559556164615", "✈": "5348436127038579546",
}
ALIASES = {
    "📊": "📈", "🔔": "📣", "📢": "📣", "👤": "🪪", "🌐": "🗣", "🧩": "⚡",
    "📦": "💼", "🗂": "📁", "👋": "🎉", "ℹ": "💡", "🏷": "🎨", "⚙": "💻",
    "🗑": "❗", "🔑": "🪪", "✏": "✍", "➕": "✍", "📄": "📝", "⏱": "📆", "⚠": "❗",
    "📩": "💬", "✉": "✈", "🔗": "🔎", "🛠": "💻", "🔐": "🪪", "🔕": "📰",
}
PREFIX = re.compile(r"^(" + "|".join(map(re.escape, [*ICONS, *ALIASES])) + r")\ufe0f?(?=\s)")
METHODS = (SendMessage, EditMessageText, EditMessageReplyMarkup, EditMessageCaption, SendPhoto, SendDocument)


def style_for(btn):
    action = btn.callback_data or ""
    if btn.style:
        return btn.style
    if action.startswith(("ad:del_", "templates:delete_item:", "plugins:remove:", "plugins:confirm:",
                          "order:refund:", "order:refund_yes:")):
        return "danger"
    if action == "templates:delete:1" and btn.text.startswith("🗑"):
        return "danger"
    if action.startswith(("community:continue", "ad:add", "ad:item_add:", "templates:add", "plugins:add")):
        return "success"
    if action in ("seller:orders:0", "seller:chats:0", "menu:stats"):
        return "primary"
    if action.startswith(("seller:notify:", "notif:toggle:")):
        return "success" if btn.text.startswith("🔔") else None
    if action.startswith(("welcome:change", "prefix:change", "settings:change", "chat:reply:", "plugins:toggle:")):
        return "primary"
    if btn.url:
        return "success" if btn.url == "https://coxerhub.com" else "primary"
    return None


def decorate_button(btn, premium):
    changes = {"style": style_for(btn)}
    if premium and not btn.icon_custom_emoji_id:
        match = PREFIX.match(btn.text)
        if match and not (btn.callback_data or "").startswith(("ad:item:", "plugins:item:", "tplsel:pick:", "templates:delete_item:")):
            icon = ALIASES.get(match[1], match[1])
            changes.update(icon_custom_emoji_id=ICONS[icon], text=btn.text[match.end():].lstrip())
        elif btn.callback_data == "community:continue":
            changes["icon_custom_emoji_id"] = ICONS["✅"]
        elif btn.text.startswith("⬅️ ") and btn.callback_data == "menu:settings":
            changes.update(icon_custom_emoji_id=ICONS["💻"], text=btn.text.removeprefix("⬅️ "))
        elif btn.callback_data == "back:main":
            changes.update(icon_custom_emoji_id=ICONS["🏠"], text=btn.text.removeprefix("⬅️ "))
    return btn.model_copy(update=changes)


def decorate_text(text):
    match = PREFIX.match(text)
    if not match:
        return text
    icon = ALIASES.get(match[1], match[1])
    return f'<tg-emoji emoji-id="{ICONS[icon]}">{icon}</tg-emoji>' + text[match.end():]


def render(method, premium):
    changes = {}
    markup = getattr(method, "reply_markup", None)
    if isinstance(markup, InlineKeyboardMarkup):
        rows = [[decorate_button(btn, premium) for btn in row] for row in markup.inline_keyboard]
        changes["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=rows)
    if premium:
        mode = getattr(method, "parse_mode", None)
        if isinstance(mode, Default) or mode == "HTML":
            for key, entities in (("text", "entities"), ("caption", "caption_entities")):
                value = getattr(method, key, None)
                if value and not getattr(method, entities, None) and "<tg-emoji" not in value:
                    changes[key] = decorate_text(value)
    return method.model_copy(update=changes)


def has_icons(markup):
    return isinstance(markup, InlineKeyboardMarkup) and any(
        btn.icon_custom_emoji_id for row in markup.inline_keyboard for btn in row
    )


def animated(method):
    return (any("<tg-emoji" in (getattr(method, key, None) or "") for key in ("text", "caption"))
            or has_icons(getattr(method, "reply_markup", None)))


class TelegramAppearance(BaseRequestMiddleware):
    def __init__(self):
        self.confirmed = False
        self.retry_after = 0.0

    async def __call__(self, make_request, bot, method):
        if not isinstance(method, METHODS) or not isinstance(method.chat_id, int) or method.chat_id <= 0:
            return await make_request(bot, method)
        premium = time.monotonic() >= self.retry_after
        presented = render(method, premium)
        try:
            result = await make_request(bot, presented)
        except TelegramBadRequest as exc:
            detail = exc.message.lower()
            if not (premium and animated(presented) and any(
                word in detail for word in ("emoji", "premium", "document_invalid", "entity_bounds_invalid")
            )):
                raise
            self.retry_after = time.monotonic() + 300
            log.warning("Custom emoji unavailable. Using standard icons.")
            return await make_request(bot, render(method, False))
        if premium and isinstance(result, Message) and animated(presented):
            has_emoji = any(e.type == "custom_emoji" for e in (result.entities or result.caption_entities or []))
            if not self.confirmed and has_emoji and has_icons(result.reply_markup):
                self.confirmed = True
                icon_count = sum(bool(b.icon_custom_emoji_id) for row in result.reply_markup.inline_keyboard for b in row)
                log.info("Telegram confirmed custom emoji in text and %d buttons", icon_count)
            if has_icons(presented.reply_markup) and not has_icons(result.reply_markup):
                self.retry_after = time.monotonic() + 300
                log.warning("Telegram returned a keyboard without custom emoji")
                plain = render(method, False)
                try:
                    await make_request(bot, EditMessageReplyMarkup(chat_id=method.chat_id, message_id=result.message_id,
                                                                   reply_markup=plain.reply_markup))
                except TelegramBadRequest:
                    log.info("The standard keyboard was already in place")
        return result
