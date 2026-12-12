import asyncio
import html
import logging
import math
import io
import re
import time

from aiogram import Router, F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.exceptions import TelegramBadRequest

import tg_bot_exfa.app as app
from api.auth import fetch_homepage_data
from api.chats import mark_chat_read
from api.find_lots_user import find_user_lots
from api.orders import refund_order, fetch_sells_all, fetch_seller_orders_all
from api.send_message import send_chat_message, send_chat_image
from tg_bot_exfa.exf_langue.strings import Translations
from tg_bot_exfa.keyboards.menus import Keyboards
from tg_bot_exfa.states.auth import StartFlow
from tg_bot_exfa.states.chat import ChatReply
from tg_bot_exfa.states.templates import TemplatesFlow
from tg_bot_exfa.states.orders import OrderRefund
from tg_bot_exfa.states.autodelivery import AutodeliveryFlow
from tg_bot_exfa.monitor import load_config as load_osnova_config
from tg_bot_exfa.config import save_config, update_config_values
from tg_bot_exfa.middleware import protect_router
from tg_bot_exfa.paths import CONFIG_PATH, PROJECT_ROOT
from tg_bot_exfa.runtime import schedule_restart
from tg_bot_exfa.template_renderer import render_template
from tg_bot_exfa.versioning import fetch_latest_tag
from tg_bot_exfa.updater import (
    apply_update_tree,
    install_requirements_if_needed,
    locate_repository_root,
    safe_extract_zip,
)


router = Router()
protect_router(router)
tr = Translations()
kb = Keyboards()
log = logging.getLogger("exfador.handlers")

TEMPLATES_PAGE_SIZE = 5
TEMPLATE_LIST_PREVIEW = 120
TEMPLATE_BUTTON_PREVIEW = 40
MAX_AUTODELIVERY_FILE_BYTES = 2_000_000
MAX_AUTODELIVERY_LINES = 20_000
MAX_AUTODELIVERY_ITEMS = 100_000
MAX_AUTODELIVERY_REPEAT = 10_000
MAX_CHAT_IMAGE_BYTES = 10_000_000
STATS_CACHE_SECONDS = 300

_stats_lock = asyncio.Lock()
_stats_cache: tuple[str, float, list[dict]] | None = None
_refunds_in_flight: set[str] = set()


async def _sells_for_stats(session_cookie: str) -> list[dict]:
    global _stats_cache
    async with _stats_lock:
        if _stats_cache is not None:
            cached_session, loaded_at, orders = _stats_cache
            if cached_session == session_cookie and time.monotonic() - loaded_at < STATS_CACHE_SECONDS:
                return orders
        try:
            orders = await fetch_seller_orders_all(session_cookie)
            if orders and not any(order.get("createdAt") or order.get("sortAt") for order in orders):
                raise ValueError("orders have no dates")
        except Exception as exc:
            log.warning("stats_orders_list_failed error=%s; falling back to sells pages", exc)
            orders = await fetch_sells_all(session_cookie)
        _stats_cache = (session_cookie, time.monotonic(), orders)
        return orders


def _parse_autodelivery_values(raw: str) -> list[str]:
    lines = raw.splitlines()
    if len(lines) > MAX_AUTODELIVERY_LINES:
        raise ValueError("too many lines")
    parsed: list[tuple[str, int]] = []
    total = 0
    for line in lines:
        value = (line or "").strip()
        if not value:
            continue
        count = 1
        left, separator, right = value.rpartition(":")
        if separator and right.strip().isdigit():
            count = int(right.strip())
            value = left.strip()
        if not value:
            continue
        if count < 1 or count > MAX_AUTODELIVERY_REPEAT:
            raise ValueError("invalid repeat count")
        total += count
        if total > MAX_AUTODELIVERY_ITEMS:
            raise ValueError("too many inventory items")
        parsed.append((value, count))
    return [value for value, count in parsed for _ in range(count)]


def _preview_text(text: str | None, limit: int) -> str:
    raw = (text or "").strip()
    if not raw:
        return "(empty)"
    raw = " ".join(raw.split())
    if len(raw) > limit:
        raw = raw[: max(0, limit - 3)] + "..."
    return raw


def _templates_menu_text(lang: str) -> str:
    return f"{tr.t(lang, 'templates_title')}\n{tr.t(lang, 'templates_intro')}"


def _format_template_lines(templates: list[dict], start_index: int, preview_limit: int) -> list[str]:
    lines: list[str] = []
    for idx, tpl in enumerate(templates, start=start_index):
        preview = html.escape(_preview_text(tpl.get("content"), preview_limit))
        lines.append(f"{idx}. <code>{preview}</code>")
    return lines


def _template_button_label(tpl: dict) -> str:
    tpl_id = tpl.get("id")
    tpl_id_str = str(tpl_id)
    preview = _preview_text(tpl.get("content"), TEMPLATE_BUTTON_PREVIEW)
    return f"{tpl_id_str} · {preview}"


def _original_payload_from_message(message: Message) -> tuple[str, str]:

    try:
        if message.text is not None:
            return "text", (getattr(message, "html_text", None) or message.text or "")
        return "caption", (getattr(message, "html_caption", None) or message.caption or "")
    except Exception:
        return "caption", ""


async def _safe_edit_callback_message(message: Message, text: str, reply_markup) -> None:

    is_media = bool(
        getattr(message, "photo", None)
        or getattr(message, "document", None)
        or getattr(message, "video", None)
        or getattr(message, "animation", None)
        or getattr(message, "audio", None)
        or getattr(message, "voice", None)
        or getattr(message, "video_note", None)
        or getattr(message, "sticker", None)
    )
    if not is_media and message.text is not None:
        try:
            await message.edit_text(text or " ", reply_markup=reply_markup)
            return
        except TelegramBadRequest as exc:
            if "no text in the message to edit" not in str(exc).lower():
                raise
    await message.edit_caption(caption=text or " ", reply_markup=reply_markup)


async def _mark_read_quietly(session_cookie: str, chat_id: str, my_games_cookie: str | None = None) -> None:
    try:
        await mark_chat_read(session_cookie, chat_id, my_games_cookie=my_games_cookie)
    except Exception as exc:
        log.warning("chat_mark_read_failed chat_id=%s error=%s", chat_id, exc)


async def _send_reply_from_state(
    bot,
    state: FSMContext,
    lang: str,
    content: str,
    default_chat_id: int,
    default_message_id: int | None,
    user_id: int,
):
    data = await state.get_data()
    chat_id = data.get("reply_chat_id")
    if not chat_id:
        await state.clear()
        return False, "context_missing", None
    try:
        session_cfg = load_osnova_config()
    except Exception as exc:
        return False, str(exc), chat_id
    session_cookie = session_cfg.get("SESSION_COOKIE", "")
    if not session_cookie:
        return False, "SESSION_COOKIE missing", chat_id
    sid_cookie = None
    my_games_cookie = None
    try:
        auth = await fetch_homepage_data(session_cookie)
        sid_cookie = (auth or {}).get("sid")
        my_games_cookie = (auth or {}).get("my_games")
        if not my_games_cookie:
            uid = ((auth or {}).get("user") or {}).get("id")
            try:
                uid_int = int(uid)
            except Exception:
                uid_int = None
            if uid_int:
                auth_user = (auth or {}).get("user") or {}
                username = auth_user.get("username") or auth_user.get("login")
                lots_data = await find_user_lots(
                    session_cookie,
                    sid_cookie or "",
                    uid_int,
                    username=username,
                )
                my_games_cookie = (lots_data or {}).get("my_games") or my_games_cookie
    except Exception:
        sid_cookie = None
        my_games_cookie = None
    try:
        cfg = app.app_context.config
        if getattr(cfg, "watermark_on", True):
            prefix = str(getattr(cfg, "watermark_text", "[CXH BOT]")) or "[CXH BOT]"
            content = f"{prefix}\n\n{content}"
    except Exception:
        pass
    try:
        await send_chat_message(session_cookie, chat_id, content, my_games_cookie=my_games_cookie)
    except Exception as exc:
        return False, str(exc), chat_id
    await _mark_read_quietly(session_cookie, chat_id, my_games_cookie)
    notification_chat_id = data.get("notification_chat_id") or default_chat_id
    notification_message_id = data.get("notification_message_id") or default_message_id
    original_kind = data.get("original_kind") or "text"
    original_text = data.get("original_text") or ""
    original_lang = data.get("original_lang") or lang
    try:
        markup = kb.chat_notification(
            lambda k: tr.t(original_lang, k),
            chat_id,
            f"https://starvell.com/chat/{chat_id}",
        ).as_markup()
        if original_kind == "caption":
            try:
                await bot.edit_message_caption(
                    chat_id=notification_chat_id,
                    message_id=notification_message_id,
                    caption=original_text or " ",
                    reply_markup=markup,
                )
            except TelegramBadRequest:
                await bot.edit_message_text(
                    original_text or " ",
                    chat_id=notification_chat_id,
                    message_id=notification_message_id,
                    reply_markup=markup,
                )
        else:
            try:
                await bot.edit_message_text(
                    original_text or " ",
                    chat_id=notification_chat_id,
                    message_id=notification_message_id,
                    reply_markup=markup,
                )
            except TelegramBadRequest:
                await bot.edit_message_caption(
                    chat_id=notification_chat_id,
                    message_id=notification_message_id,
                    caption=original_text or " ",
                    reply_markup=markup,
                )
    except Exception as exc:
        log.warning(
            "chat_reply_restore_failed user_id=%s chat_id=%s error=%s",
            user_id,
            chat_id,
            exc,
        )
    await state.clear()
    return True, None, chat_id


async def _send_reply_image_from_state(
    bot,
    state: FSMContext,
    lang: str,
    image_bytes: bytes,
    filename: str,
    content_type: str,
    caption: str | None,
    default_chat_id: int,
    default_message_id: int | None,
    user_id: int,
):
    data = await state.get_data()
    chat_id = data.get("reply_chat_id")
    if not chat_id:
        await state.clear()
        return False, "context_missing", None
    try:
        session_cfg = load_osnova_config()
    except Exception as exc:
        return False, str(exc), chat_id
    session_cookie = session_cfg.get("SESSION_COOKIE", "")
    if not session_cookie:
        return False, "SESSION_COOKIE missing", chat_id
    sid_cookie = None
    my_games_cookie = None
    try:
        auth = await fetch_homepage_data(session_cookie)
        sid_cookie = (auth or {}).get("sid")
        my_games_cookie = (auth or {}).get("my_games")
        if not my_games_cookie:
            uid = ((auth or {}).get("user") or {}).get("id")
            try:
                uid_int = int(uid)
            except Exception:
                uid_int = None
            if uid_int:
                auth_user = (auth or {}).get("user") or {}
                username = auth_user.get("username") or auth_user.get("login")
                lots_data = await find_user_lots(
                    session_cookie,
                    sid_cookie or "",
                    uid_int,
                    username=username,
                )
                my_games_cookie = (lots_data or {}).get("my_games") or my_games_cookie
    except Exception:
        sid_cookie = None
        my_games_cookie = None
    try:
        cfg = app.app_context.config
        if caption and getattr(cfg, "watermark_on", True):
            prefix = str(getattr(cfg, "watermark_text", "[CXH BOT]")) or "[CXH BOT]"
            caption = f"{prefix}\n\n{caption}"
    except Exception:
        pass
    try:
        await send_chat_image(
            session_cookie,
            chat_id,
            image_bytes=image_bytes,
            filename=filename,
            content_type=content_type,
            content=None,
            sid_cookie=sid_cookie,
            my_games_cookie=my_games_cookie,
        )
    except Exception as exc:
        return False, str(exc), chat_id
    await _mark_read_quietly(session_cookie, chat_id, my_games_cookie)
    caption_error = None
    if caption:
        try:
            await send_chat_message(
                session_cookie,
                chat_id,
                caption,
                my_games_cookie=my_games_cookie,
            )
        except Exception as exc:
            caption_error = str(exc)
    notification_chat_id = data.get("notification_chat_id") or default_chat_id
    notification_message_id = data.get("notification_message_id") or default_message_id
    original_kind = data.get("original_kind") or "text"
    original_text = data.get("original_text") or ""
    original_lang = data.get("original_lang") or lang
    try:
        markup = kb.chat_notification(
            lambda k: tr.t(original_lang, k),
            chat_id,
            f"https://starvell.com/chat/{chat_id}",
        ).as_markup()
        if original_kind == "caption":
            try:
                await bot.edit_message_caption(
                    chat_id=notification_chat_id,
                    message_id=notification_message_id,
                    caption=original_text or " ",
                    reply_markup=markup,
                )
            except TelegramBadRequest:
                await bot.edit_message_text(
                    original_text or " ",
                    chat_id=notification_chat_id,
                    message_id=notification_message_id,
                    reply_markup=markup,
                )
        else:
            try:
                await bot.edit_message_text(
                    original_text or " ",
                    chat_id=notification_chat_id,
                    message_id=notification_message_id,
                    reply_markup=markup,
                )
            except TelegramBadRequest:
                await bot.edit_message_caption(
                    chat_id=notification_chat_id,
                    message_id=notification_message_id,
                    caption=original_text or " ",
                    reply_markup=markup,
                )
    except Exception as exc:
        log.warning(
            "chat_reply_restore_failed user_id=%s chat_id=%s error=%s",
            user_id,
            chat_id,
            exc,
        )
    await state.clear()
    return True, caption_error, chat_id


async def _lang_of(user, cfg):
    return user.get("language") or cfg.default_language


def _template_navigation(buttons, lang, view, page_index, total_pages):
    nav = []
    if page_index:
        nav.append(InlineKeyboardButton(text=tr.t(lang, "btn_back"), callback_data=f"templates:{view}:{page_index}"))
    if page_index + 1 < total_pages:
        nav.append(InlineKeyboardButton(text=tr.t(lang, "btn_next_page"), callback_data=f"templates:{view}:{page_index + 2}"))
    if nav:
        buttons.append(nav)
    label = "btn_to_templates" if page_index else "btn_back"
    buttons.append([InlineKeyboardButton(text=tr.t(lang, label), callback_data="menu:templates")])


async def _show_templates_list(callback: CallbackQuery, lang: str, page_index: int) -> tuple[int, int]:
    db = app.app_context.db
    total = await db.count_templates()
    total_pages = 1 if total == 0 else max(1, math.ceil(total / TEMPLATES_PAGE_SIZE))
    if total_pages <= 0:
        total_pages = 1
    page_index = max(0, min(page_index, total_pages - 1))
    templates = await db.list_templates(offset=page_index * TEMPLATES_PAGE_SIZE, limit=TEMPLATES_PAGE_SIZE)
    lines = [tr.t(lang, "templates_title")]
    if not templates:
        lines.append(tr.t(lang, "templates_empty"))
    else:
        lines.append(tr.t(lang, "templates_list_total", count=total))
        start_index = page_index * TEMPLATES_PAGE_SIZE + 1
        lines.extend(_format_template_lines(templates, start_index, TEMPLATE_LIST_PREVIEW))
        if total_pages > 1:
            lines.append(tr.t(lang, "templates_page", current=page_index + 1, total=total_pages))
    text = "\n".join(lines)
    buttons: list[list[InlineKeyboardButton]] = []
    _template_navigation(buttons, lang, "list", page_index, total_pages)
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except Exception as exc:
        log.warning("templates_list_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    return total, total_pages


@router.callback_query(F.data == "menu:stats")
async def open_stats(callback: CallbackQuery):
    from datetime import datetime, timedelta, timezone

    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    try:
        await callback.answer()
    except Exception:
        pass
    back = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=tr.t(lang, "btn_home"), callback_data="back:main")]])
    try:
        await callback.message.edit_text(tr.t(lang, "stats_loading"))
    except Exception:
        pass
    try:
        session_cfg = load_osnova_config()
        session_cookie = session_cfg.get("SESSION_COOKIE", "")
        if not session_cookie:
            try:
                await callback.message.edit_text(tr.t(lang, "session_change_failed", error="Starvell"), reply_markup=back)
            except Exception:
                pass
            return
        orders = await _sells_for_stats(session_cookie)
    except Exception as exc:
        try:
            await callback.message.edit_text(tr.t(lang, "reply_failed", error=html.escape(str(exc))), reply_markup=back)
        except Exception:
            pass
        return

    now = datetime.now(timezone.utc)

    def parse_dt(ts: str | None) -> datetime | None:
        if not ts:
            return None
        try:
            if ts.endswith("Z"):
                return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
            return datetime.fromisoformat(ts).astimezone(timezone.utc)
        except Exception:
            return None

    periods = {
        "day": now - timedelta(days=1),
        "week": now - timedelta(days=7),
        "all": datetime.min.replace(tzinfo=timezone.utc),
    }

    counts: dict[str, dict[str, int]] = {k: {"COMPLETED": 0, "REFUND": 0, "CREATED": 0} for k in periods.keys()}
    sums: dict[str, dict[str, int]] = {k: {"COMPLETED": 0, "REFUND": 0, "CREATED": 0} for k in periods.keys()}

    for order in orders:
        status = (order or {}).get("status") or ""
        created_at = parse_dt((order or {}).get("createdAt") or (order or {}).get("sortAt"))
        price_raw = (order or {}).get("totalPrice") or (order or {}).get("basePrice") or 0
        try:
            price_val = int(price_raw)
        except Exception:
            try:
                price_val = int(float(price_raw))
            except Exception:
                price_val = 0
        if created_at is None:
            continue
        for key, since in periods.items():
            if created_at >= since:
                if status in counts[key]:
                    counts[key][status] += 1
                    sums[key][status] += price_val

    def fmt_rub(value_int: int) -> str:
        try:
            return f"{(value_int or 0)/100:.2f}"
        except Exception:
            return "0.00"

    lines: list[str] = [tr.t(lang, "stats_title")]
    lines.append("")
    lines.append(f"<b>{tr.t(lang, 'stats_period_day')}:</b>")
    lines.append(tr.t(
        lang,
        "stats_line_with_sums",
        completed=counts["day"]["COMPLETED"],
        refund=counts["day"]["REFUND"],
        created=counts["day"]["CREATED"],
        sum_completed=fmt_rub(sums["day"]["COMPLETED"]),
        sum_refund=fmt_rub(sums["day"]["REFUND"]),
        sum_created=fmt_rub(sums["day"]["CREATED"]),
    ))
    lines.append("")
    lines.append(f"<b>{tr.t(lang, 'stats_period_week')}:</b>")
    lines.append(tr.t(
        lang,
        "stats_line_with_sums",
        completed=counts["week"]["COMPLETED"],
        refund=counts["week"]["REFUND"],
        created=counts["week"]["CREATED"],
        sum_completed=fmt_rub(sums["week"]["COMPLETED"]),
        sum_refund=fmt_rub(sums["week"]["REFUND"]),
        sum_created=fmt_rub(sums["week"]["CREATED"]),
    ))
    lines.append("")
    lines.append(f"<b>{tr.t(lang, 'stats_period_all')}:</b>")
    lines.append(tr.t(
        lang,
        "stats_line_with_sums",
        completed=counts["all"]["COMPLETED"],
        refund=counts["all"]["REFUND"],
        created=counts["all"]["CREATED"],
        sum_completed=fmt_rub(sums["all"]["COMPLETED"]),
        sum_refund=fmt_rub(sums["all"]["REFUND"]),
        sum_created=fmt_rub(sums["all"]["CREATED"]),
    ))

    net_all = fmt_rub(sums["all"]["COMPLETED"] - sums["all"]["REFUND"]) 
    waiting_all = fmt_rub(sums["all"]["CREATED"])
    lines.append("")
    lines.append(tr.t(lang, "stats_summary_net", net=net_all))
    lines.append(tr.t(lang, "stats_summary_waiting", waiting=waiting_all))

    text = "\n".join(lines)
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=tr.t(lang, "btn_home"), callback_data="back:main")]])
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except Exception as exc:
        log.warning("stats_edit_failed user_id=%s error=%s", callback.from_user.id, exc)

async def _show_templates_delete(callback: CallbackQuery, lang: str, page_index: int) -> tuple[int, int]:
    db = app.app_context.db
    total = await db.count_templates()
    total_pages = 1 if total == 0 else max(1, math.ceil(total / TEMPLATES_PAGE_SIZE))
    page_index = max(0, min(page_index, total_pages - 1))
    templates = await db.list_templates(offset=page_index * TEMPLATES_PAGE_SIZE, limit=TEMPLATES_PAGE_SIZE)
    if not templates and total > 0 and page_index > 0:
        page_index = total_pages - 1
        templates = await db.list_templates(offset=page_index * TEMPLATES_PAGE_SIZE, limit=TEMPLATES_PAGE_SIZE)
    lines = [tr.t(lang, "templates_title")]
    if not templates:
        lines.append(tr.t(lang, "templates_empty"))
    else:
        lines.append(tr.t(lang, "templates_delete_choose"))
        start_index = page_index * TEMPLATES_PAGE_SIZE + 1
        lines.extend(_format_template_lines(templates, start_index, TEMPLATE_LIST_PREVIEW))
        if total_pages > 1:
            lines.append(tr.t(lang, "templates_page", current=page_index + 1, total=total_pages))
    text = "\n".join(lines)
    buttons: list[list[InlineKeyboardButton]] = []
    if templates:
        for tpl in templates:
            tpl_id = tpl.get("id")
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=_template_button_label(tpl),
                        callback_data=f"templates:delete_item:{tpl_id}:{page_index + 1}",
                    )
                ]
            )
    _template_navigation(buttons, lang, "delete", page_index, total_pages)
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except Exception as exc:
        log.warning("templates_delete_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    return total, total_pages


async def _show_template_selection(
    callback: CallbackQuery,
    state: FSMContext,
    lang: str,
    page_index: int,
) -> tuple[int, int]:
    db = app.app_context.db
    total = await db.count_templates()
    data = await state.get_data()
    chat_id = data.get("reply_chat_id")
    if not chat_id:
        await state.clear()
        return 0, 0
    if total == 0:
        text = tr.t(lang, "templates_reply_empty")
        markup = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=tr.t(lang, "btn_cancel"), callback_data=f"chat:reply_cancel:{chat_id}")]]
        )
        try:
            await _safe_edit_callback_message(callback.message, text, markup)
        except Exception as exc:
            log.warning("templates_selection_empty_failed user_id=%s chat_id=%s error=%s", callback.from_user.id, chat_id, exc)
        await state.update_data(template_page=0)
        return total, 1
    total_pages = max(1, math.ceil(total / TEMPLATES_PAGE_SIZE))
    page_index = max(0, min(page_index, total_pages - 1))
    templates = await db.list_templates(offset=page_index * TEMPLATES_PAGE_SIZE, limit=TEMPLATES_PAGE_SIZE)
    if not templates and page_index > 0:
        page_index = total_pages - 1
        templates = await db.list_templates(offset=page_index * TEMPLATES_PAGE_SIZE, limit=TEMPLATES_PAGE_SIZE)
    start_index = page_index * TEMPLATES_PAGE_SIZE + 1
    lines = [tr.t(lang, "templates_reply_title")]
    if templates:
        lines.extend(_format_template_lines(templates, start_index, TEMPLATE_LIST_PREVIEW))
        if total_pages > 1:
            lines.append(tr.t(lang, "templates_page", current=page_index + 1, total=total_pages))
    else:
        lines.append(tr.t(lang, "templates_reply_empty"))
    buttons: list[list[InlineKeyboardButton]] = []
    for tpl in templates:
        tpl_id = tpl.get("id")
        buttons.append([
            InlineKeyboardButton(
                text=_template_button_label(tpl),
                callback_data=f"tplsel:pick:{tpl_id}",
            )
        ])
    if total_pages > 1 and templates:
        nav_row: list[InlineKeyboardButton] = []
        if page_index > 0:
            nav_row.append(InlineKeyboardButton(text=tr.t(lang, "btn_prev_page"), callback_data=f"tplsel:page:{page_index}"))
        if page_index < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text=tr.t(lang, "btn_next_page"), callback_data=f"tplsel:page:{page_index + 2}"))
        if nav_row:
            buttons.append(nav_row)
    buttons.append([InlineKeyboardButton(text=tr.t(lang, "btn_cancel"), callback_data=f"chat:reply_cancel:{chat_id}")])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    try:
        await _safe_edit_callback_message(callback.message, "\n".join(lines), markup)
    except Exception as exc:
        log.warning(
            "templates_selection_edit_failed user_id=%s chat_id=%s error=%s",
            callback.from_user.id,
            chat_id,
            exc,
        )
    await state.update_data(template_page=page_index)
    return total, total_pages


@router.callback_query(F.data.startswith("lang:"), StartFlow.choosing_language)
async def choose_language(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    lang_code = callback.data.split(":", 1)[1]
    await db.set_language(callback.from_user.id, lang_code)
    await callback.message.edit_text(tr.t(lang_code, "main_menu"), reply_markup=kb.main_menu(lambda k: tr.t(lang_code, k)).as_markup())
    await state.clear()
    await callback.answer()
    log.info(f"language_selected user_id={callback.from_user.id} lang={lang_code}")


@router.callback_query(F.data == "menu:lang")
async def open_language(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(StartFlow.choosing_language)
    await callback.message.edit_text(tr.t(lang, "choose_language"), reply_markup=kb.language_with_back(lambda k: tr.t(lang, k)).as_markup())
    await callback.answer()
    log.debug(f"open_language user_id={callback.from_user.id}")


@router.callback_query(F.data.startswith("lang:"))
async def choose_language_any(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    lang_code = callback.data.split(":", 1)[1]
    await db.set_language(callback.from_user.id, lang_code)
    await callback.message.edit_text(tr.t(lang_code, "main_menu"), reply_markup=kb.main_menu(lambda k: tr.t(lang_code, k)).as_markup())
    await state.clear()
    await callback.answer()
    log.info(f"language_selected user_id={callback.from_user.id} lang={lang_code}")


@router.callback_query(F.data == "menu:settings")
async def open_settings(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await callback.message.edit_text(
        tr.t(lang, "settings_title"),
        reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
    )
    await callback.answer()
    log.debug(f"open_settings user_id={callback.from_user.id}")


@router.callback_query(F.data == "menu:welcome")
async def open_welcome(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    enabled = bool(getattr(cfg, "welcome_enabled", True))
    text = str(
        getattr(
            cfg,
            "welcome_text",
            "CXH BOT это автоматический бот по заказам / cообщения с сайта starvell, наш бот может многое",
        )
    ) or "-"
    cooldown = int(getattr(cfg, "welcome_cooldown_minutes", 1900) or 1900)
    lines = [tr.t(lang, "welcome_title")]
    lines.append(tr.t(lang, "welcome_status_on" if enabled else "welcome_status_off"))
    lines.append(tr.t(lang, "welcome_current_text", text=html.escape(text)))
    lines.append(tr.t(lang, "welcome_cooldown_line", minutes=cooldown))
    try:
        await callback.message.edit_text(
            "\n".join(lines),
            reply_markup=kb.welcome_menu(lambda k: tr.t(lang, k), enabled).as_markup(),
        )
    except Exception as exc:
        log.warning("open_welcome_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()
    log.debug("open_welcome user_id=%s", callback.from_user.id)


@router.callback_query(F.data == "menu:prefix")
async def open_prefix(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    enabled = bool(getattr(cfg, "watermark_on", True))
    lines = [tr.t(lang, "prefix_title")]
    try:
        if enabled:
            lines.append(tr.t(lang, "prefix_current", text=html.escape(str(getattr(cfg, "watermark_text", "")) or "-")))
        else:
            lines.append(tr.t(lang, "prefix_off"))
    except Exception:
        pass
    await callback.message.edit_text(
        "\n".join(lines),
        reply_markup=kb.prefix_menu(lambda k: tr.t(lang, k), enabled).as_markup(),
    )
    await callback.answer()
    log.debug("open_prefix user_id=%s", callback.from_user.id)


@router.callback_query(F.data == "prefix:toggle")
async def toggle_prefix(callback: CallbackQuery, state: FSMContext):
    cfg = app.app_context.config
    current = bool(getattr(cfg, "watermark_on", True))
    setattr(cfg, "watermark_on", not current)
    save_config(cfg)
    await open_prefix(callback, state)
    log.info("prefix_toggled user_id=%s enabled=%s", callback.from_user.id, not current)


@router.callback_query(F.data == "welcome:toggle")
async def toggle_welcome(callback: CallbackQuery, state: FSMContext):
    cfg = app.app_context.config
    current = bool(getattr(cfg, "welcome_enabled", True))
    setattr(cfg, "welcome_enabled", not current)
    save_config(cfg)
    await open_welcome(callback, state)
    log.info("welcome_toggled user_id=%s enabled=%s", callback.from_user.id, not current)


@router.callback_query(F.data == "prefix:change")
async def change_prefix(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(StartFlow.changing_prefix)
    await state.update_data(last_message_id=callback.message.message_id)
    await callback.message.edit_text(
        tr.t(lang, "prefix_prompt"),
        reply_markup=kb.cancel_custom(lambda k: tr.t(lang, k), "prefix:cancel").as_markup(),
    )
    await callback.answer()
    log.debug("change_prefix_prompt user_id=%s", callback.from_user.id)


@router.callback_query(F.data == "welcome:change_text")
async def change_welcome_text(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(StartFlow.changing_welcome_text)
    await state.update_data(last_message_id=callback.message.message_id)
    try:
        await callback.message.edit_text(
            tr.t(lang, "welcome_prompt_text"),
            reply_markup=kb.cancel_custom(lambda k: tr.t(lang, k), "welcome:cancel").as_markup(),
        )
    except Exception as exc:
        log.warning("change_welcome_text_prompt_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()
    log.debug("change_welcome_text_prompt user_id=%s", callback.from_user.id)


@router.message(StartFlow.changing_prefix, F.text)
async def on_change_prefix(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    data = await state.get_data()
    last_message_id = data.get("last_message_id") or message.message_id
    new_prefix = (message.text or "").strip()
    if not new_prefix or len(new_prefix) > 100:
        await message.answer("Введите от 1 до 100 символов." if lang == "ru" else "Enter 1 to 100 characters.")
        return
    cfg.watermark_text = new_prefix
    save_config(cfg)
    await message.bot.edit_message_text(
        tr.t(lang, "prefix_changed"),
        chat_id=message.chat.id,
        message_id=last_message_id,
        reply_markup=kb.prefix_menu(lambda k: tr.t(lang, k), bool(getattr(cfg, "watermark_on", True))).as_markup(),
    )
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    log.info("prefix_changed user_id=%s", message.from_user.id)


@router.message(StartFlow.changing_welcome_text, F.text)
async def on_change_welcome_text(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    data = await state.get_data()
    last_message_id = data.get("last_message_id") or message.message_id
    new_text = (message.text or "").strip()
    if not new_text:
        await message.bot.edit_message_text(
            tr.t(lang, "welcome_prompt_text"),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.cancel_custom(lambda k: tr.t(lang, k), "welcome:cancel").as_markup(),
        )
        return
    if len(new_text) > 1000:
        await message.answer("Максимум 1000 символов." if lang == "ru" else "Maximum 1000 characters.")
        return
    cfg.welcome_text = new_text
    save_config(cfg)
    enabled = bool(getattr(cfg, "welcome_enabled", True))
    cooldown = int(getattr(cfg, "welcome_cooldown_minutes", 1900) or 1900)
    lines = [tr.t(lang, "welcome_title")]
    lines.append(tr.t(lang, "welcome_status_on" if enabled else "welcome_status_off"))
    lines.append(tr.t(lang, "welcome_current_text", text=html.escape(new_text)))
    lines.append(tr.t(lang, "welcome_cooldown_line", minutes=cooldown))
    await message.bot.edit_message_text(
        "\n".join(lines),
        chat_id=message.chat.id,
        message_id=last_message_id,
        reply_markup=kb.welcome_menu(lambda k: tr.t(lang, k), enabled).as_markup(),
    )
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    log.info("welcome_text_changed user_id=%s", message.from_user.id)


@router.callback_query(F.data == "welcome:change_cooldown")
async def change_welcome_cooldown(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(StartFlow.changing_welcome_cooldown)
    await state.update_data(last_message_id=callback.message.message_id)
    try:
        await callback.message.edit_text(
            tr.t(lang, "welcome_prompt_cooldown"),
            reply_markup=kb.cancel_custom(lambda k: tr.t(lang, k), "welcome:cancel").as_markup(),
        )
    except Exception as exc:
        log.warning("change_welcome_cooldown_prompt_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()
    log.debug("change_welcome_cooldown_prompt user_id=%s", callback.from_user.id)


@router.message(StartFlow.changing_welcome_cooldown, F.text)
async def on_change_welcome_cooldown(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    data = await state.get_data()
    last_message_id = data.get("last_message_id") or message.message_id
    raw = (message.text or "").strip()
    try:
        minutes = int(raw)
        if minutes <= 0:
            raise ValueError("non-positive")
    except Exception:
        await message.bot.edit_message_text(
            tr.t(lang, "welcome_cooldown_invalid"),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.cancel_custom(lambda k: tr.t(lang, k), "welcome:cancel").as_markup(),
        )
        return
    cfg.welcome_cooldown_minutes = minutes
    save_config(cfg)
    enabled = bool(getattr(cfg, "welcome_enabled", True))
    text = str(
        getattr(
            cfg,
            "welcome_text",
            "CXH BOT это автоматический бот по заказам / cообщения с сайта starvell, наш бот может многое",
        )
    ) or "-"
    lines = [tr.t(lang, "welcome_title")]
    lines.append(tr.t(lang, "welcome_status_on" if enabled else "welcome_status_off"))
    lines.append(tr.t(lang, "welcome_current_text", text=html.escape(text)))
    lines.append(tr.t(lang, "welcome_cooldown_line", minutes=minutes))
    await message.bot.edit_message_text(
        "\n".join(lines),
        chat_id=message.chat.id,
        message_id=last_message_id,
        reply_markup=kb.welcome_menu(lambda k: tr.t(lang, k), enabled).as_markup(),
    )
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    log.info("welcome_cooldown_changed user_id=%s minutes=%s", message.from_user.id, minutes)


@router.callback_query(F.data == "welcome:cancel")
async def cancel_welcome_edit(callback: CallbackQuery, state: FSMContext):
    await open_welcome(callback, state)
    log.debug("welcome_edit_cancel user_id=%s", callback.from_user.id)


@router.callback_query(F.data == "prefix:cancel")
async def cancel_prefix(callback: CallbackQuery, state: FSMContext):
    await open_prefix(callback, state)
    log.debug("change_prefix_cancel user_id=%s", callback.from_user.id)

@router.callback_query(F.data == "settings:change_password")
async def change_password(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(StartFlow.changing_password)
    await state.update_data(last_message_id=callback.message.message_id)
    await callback.message.edit_text(
        tr.t(lang, "password_prompt"),
        reply_markup=kb.cancel(lambda k: tr.t(lang, k)).as_markup(),
    )
    await callback.answer()
    log.debug(f"change_password_prompt user_id={callback.from_user.id}")


@router.callback_query(F.data == "settings:change_session")
async def change_session(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(StartFlow.changing_session)
    await state.update_data(last_message_id=callback.message.message_id)
    await callback.message.edit_text(
        tr.t(lang, "session_prompt"),
        reply_markup=kb.cancel(lambda k: tr.t(lang, k)).as_markup(),
    )
    await callback.answer()
    log.debug("change_session_prompt user_id=%s", callback.from_user.id)


@router.callback_query(F.data == "settings:change_token")
async def change_token(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(StartFlow.changing_token)
    await state.update_data(last_message_id=callback.message.message_id)
    await callback.message.edit_text(
        tr.t(lang, "token_prompt"),
        reply_markup=kb.cancel(lambda k: tr.t(lang, k)).as_markup(),
    )
    await callback.answer()
    log.debug("change_token_prompt user_id=%s", callback.from_user.id)


@router.callback_query(F.data == "settings:cancel")
async def cancel_change(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await callback.message.edit_text(
        tr.t(lang, "settings_title"),
        reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
    )
    await callback.answer()
    log.debug(f"change_password_cancel user_id={callback.from_user.id}")


@router.message(StartFlow.changing_session, F.text)
async def on_change_session(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    data = await state.get_data()
    last_message_id = data.get("last_message_id") or message.message_id
    new_session = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not new_session:
        await message.bot.edit_message_text(
            tr.t(lang, "session_change_failed", error="empty"),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
        await state.clear()
        return
    try:
        auth = await fetch_homepage_data(new_session)
        if not (auth.get("authorized") and auth.get("user")):
            raise ValueError("Starvell rejected this session")
        update_config_values(CONFIG_PATH, SESSION_COOKIE=new_session)
    except Exception as exc:
        await message.bot.edit_message_text(
            tr.t(lang, "session_change_failed", error=str(exc)),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
        await state.clear()
        return
    account = auth.get("user") or {}
    account_name = html.escape(str(account.get("username") or account.get("id") or "-"))
    await message.bot.edit_message_text(
        f"{tr.t(lang, 'session_changed')}\nStarvell: <code>{account_name}</code>",
        chat_id=message.chat.id,
        message_id=last_message_id,
        reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
    )
    await state.clear()
    log.info("session_updated user_id=%s", message.from_user.id)


@router.message(StartFlow.changing_token, F.text)
async def on_change_token(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    data = await state.get_data()
    last_message_id = data.get("last_message_id") or message.message_id
    new_token = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not new_token:
        await message.bot.edit_message_text(
            tr.t(lang, "token_change_failed", error="empty"),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
        await state.clear()
        return
    try:
        from aiogram import Bot

        probe = Bot(token=new_token)
        try:
            await probe.get_me()
        finally:
            await probe.session.close()
        previous_token = cfg.token
        cfg.token = new_token
        try:
            save_config(cfg)
        except Exception:
            cfg.token = previous_token
            raise
    except Exception as exc:
        await message.bot.edit_message_text(
            tr.t(lang, "token_change_failed", error=str(exc)),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
        await state.clear()
        return
    await message.bot.edit_message_text(
        f"{tr.t(lang, 'token_changed')}\nПерезапускаю бота…",
        chat_id=message.chat.id,
        message_id=last_message_id,
        reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
    )
    await state.clear()
    log.info("token_updated user_id=%s", message.from_user.id)
    schedule_restart(1.5)


@router.callback_query(F.data == "menu:notifications")
async def open_notifications(callback: CallbackQuery):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    auth_on = bool(user.get("notify_auth", 1))
    bump_on = bool(user.get("notify_bump", 1))
    chat_on = bool(user.get("notify_chat", 1))
    orders_on = bool(user.get("notify_orders", 1))
    title = tr.t(lang, "notifications_title")
    line1 = tr.t(lang, "notify_auth_on" if auth_on else "notify_auth_off")
    line2 = tr.t(lang, "notify_bump_on" if bump_on else "notify_bump_off")
    line3 = tr.t(lang, "notify_chat_on" if chat_on else "notify_chat_off")
    line4 = tr.t(lang, "notify_orders_on" if orders_on else "notify_orders_off")
    auth_btn_text = tr.t(lang, "btn_turn_auth_off" if auth_on else "btn_turn_auth_on")
    bump_btn_text = tr.t(lang, "btn_turn_bump_off" if bump_on else "btn_turn_bump_on")
    chat_btn_text = tr.t(lang, "btn_turn_chat_off" if chat_on else "btn_turn_chat_on")
    orders_btn_text = tr.t(lang, "btn_turn_orders_off" if orders_on else "btn_turn_orders_on")
    await callback.message.edit_text(
        f"{title}\n{line1}\n{line2}\n{line3}\n{line4}",
        reply_markup=kb.notifications(
            lambda k: tr.t(lang, k),
            auth_on,
            bump_on,
            chat_on,
            orders_on,
            auth_btn_text,
            bump_btn_text,
            chat_btn_text,
            orders_btn_text,
        ).as_markup(),
    )
    await callback.answer()
    log.debug(f"open_notifications user_id={callback.from_user.id}")


@router.callback_query(F.data == "notif:toggle:auth")
async def toggle_auth(callback: CallbackQuery):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    val = await db.toggle_notify_auth(callback.from_user.id)
    auth_on = bool(val)
    bump_on = bool(user.get("notify_bump", 1))
    chat_on = bool(user.get("notify_chat", 1))
    orders_on = bool(user.get("notify_orders", 1))
    title = tr.t(lang, "notifications_title")
    line1 = tr.t(lang, "notify_auth_on" if auth_on else "notify_auth_off")
    line2 = tr.t(lang, "notify_bump_on" if bump_on else "notify_bump_off")
    line3 = tr.t(lang, "notify_chat_on" if chat_on else "notify_chat_off")
    auth_btn_text = tr.t(lang, "btn_turn_auth_off" if auth_on else "btn_turn_auth_on")
    bump_btn_text = tr.t(lang, "btn_turn_bump_off" if bump_on else "btn_turn_bump_on")
    chat_btn_text = tr.t(lang, "btn_turn_chat_off" if chat_on else "btn_turn_chat_on")
    orders_btn_text = tr.t(lang, "btn_turn_orders_off" if orders_on else "btn_turn_orders_on")
    await callback.message.edit_text(
        f"{title}\n{line1}\n{line2}\n{line3}\n{tr.t(lang, 'notify_orders_on' if orders_on else 'notify_orders_off')}",
        reply_markup=kb.notifications(
            lambda k: tr.t(lang, k),
            auth_on,
            bump_on,
            chat_on,
            orders_on,
            auth_btn_text,
            bump_btn_text,
            chat_btn_text,
            orders_btn_text,
        ).as_markup(),
    )
    await callback.answer()
    log.info(f"toggle_auth user_id={callback.from_user.id} value={auth_on}")


@router.callback_query(F.data == "notif:toggle:bump")
async def toggle_bump(callback: CallbackQuery):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    val = await db.toggle_notify_bump(callback.from_user.id)
    bump_on = bool(val)
    auth_on = bool(user.get("notify_auth", 1))
    chat_on = bool(user.get("notify_chat", 1))
    orders_on = bool(user.get("notify_orders", 1))
    title = tr.t(lang, "notifications_title")
    line1 = tr.t(lang, "notify_auth_on" if auth_on else "notify_auth_off")
    line2 = tr.t(lang, "notify_bump_on" if bump_on else "notify_bump_off")
    line3 = tr.t(lang, "notify_chat_on" if chat_on else "notify_chat_off")
    auth_btn_text = tr.t(lang, "btn_turn_auth_off" if auth_on else "btn_turn_auth_on")
    bump_btn_text = tr.t(lang, "btn_turn_bump_off" if bump_on else "btn_turn_bump_on")
    chat_btn_text = tr.t(lang, "btn_turn_chat_off" if chat_on else "btn_turn_chat_on")
    orders_btn_text = tr.t(lang, "btn_turn_orders_off" if orders_on else "btn_turn_orders_on")
    await callback.message.edit_text(
        f"{title}\n{line1}\n{line2}\n{line3}\n{tr.t(lang, 'notify_orders_on' if orders_on else 'notify_orders_off')}",
        reply_markup=kb.notifications(
            lambda k: tr.t(lang, k),
            auth_on,
            bump_on,
            chat_on,
            orders_on,
            auth_btn_text,
            bump_btn_text,
            chat_btn_text,
            orders_btn_text,
        ).as_markup(),
    )
    await callback.answer()
    log.info(f"toggle_bump user_id={callback.from_user.id} value={bump_on}")


@router.callback_query(F.data == "notif:toggle:chat")
async def toggle_chat(callback: CallbackQuery):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    val = await db.toggle_notify_chat(callback.from_user.id)
    chat_on = bool(val)
    auth_on = bool(user.get("notify_auth", 1))
    bump_on = bool(user.get("notify_bump", 1))
    orders_on = bool(user.get("notify_orders", 1))
    title = tr.t(lang, "notifications_title")
    line1 = tr.t(lang, "notify_auth_on" if auth_on else "notify_auth_off")
    line2 = tr.t(lang, "notify_bump_on" if bump_on else "notify_bump_off")
    line3 = tr.t(lang, "notify_chat_on" if chat_on else "notify_chat_off")
    auth_btn_text = tr.t(lang, "btn_turn_auth_off" if auth_on else "btn_turn_auth_on")
    bump_btn_text = tr.t(lang, "btn_turn_bump_off" if bump_on else "btn_turn_bump_on")
    chat_btn_text = tr.t(lang, "btn_turn_chat_off" if chat_on else "btn_turn_chat_on")
    orders_btn_text = tr.t(lang, "btn_turn_orders_off" if orders_on else "btn_turn_orders_on")
    await callback.message.edit_text(
        f"{title}\n{line1}\n{line2}\n{line3}\n{tr.t(lang, 'notify_orders_on' if orders_on else 'notify_orders_off')}",
        reply_markup=kb.notifications(
            lambda k: tr.t(lang, k),
            auth_on,
            bump_on,
            chat_on,
            orders_on,
            auth_btn_text,
            bump_btn_text,
            chat_btn_text,
            orders_btn_text,
        ).as_markup(),
    )
    await callback.answer()
    log.info(f"toggle_chat user_id={callback.from_user.id} value={chat_on}")


@router.callback_query(F.data == "notif:toggle:orders")
async def toggle_orders(callback: CallbackQuery):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    val = await db.toggle_notify_orders(callback.from_user.id)
    orders_on = bool(val)
    auth_on = bool(user.get("notify_auth", 1))
    bump_on = bool(user.get("notify_bump", 1))
    chat_on = bool(user.get("notify_chat", 1))
    title = tr.t(lang, "notifications_title")
    line1 = tr.t(lang, "notify_auth_on" if auth_on else "notify_auth_off")
    line2 = tr.t(lang, "notify_bump_on" if bump_on else "notify_bump_off")
    line3 = tr.t(lang, "notify_chat_on" if chat_on else "notify_chat_off")
    line4 = tr.t(lang, "notify_orders_on" if orders_on else "notify_orders_off")
    auth_btn_text = tr.t(lang, "btn_turn_auth_off" if auth_on else "btn_turn_auth_on")
    bump_btn_text = tr.t(lang, "btn_turn_bump_off" if bump_on else "btn_turn_bump_on")
    chat_btn_text = tr.t(lang, "btn_turn_chat_off" if chat_on else "btn_turn_chat_on")
    orders_btn_text = tr.t(lang, "btn_turn_orders_off" if orders_on else "btn_turn_orders_on")
    await callback.message.edit_text(
        f"{title}\n{line1}\n{line2}\n{line3}\n{line4}",
        reply_markup=kb.notifications(
            lambda k: tr.t(lang, k),
            auth_on,
            bump_on,
            chat_on,
            orders_on,
            auth_btn_text,
            bump_btn_text,
            chat_btn_text,
            orders_btn_text,
        ).as_markup(),
    )
    await callback.answer()
    log.info(f"toggle_orders user_id={callback.from_user.id} value={orders_on}")

@router.callback_query(F.data == "menu:templates")
async def open_templates_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    try:
        await callback.message.edit_text(
            _templates_menu_text(lang),
            reply_markup=kb.templates_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
    except Exception as exc:
        log.warning("templates_menu_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()
    log.debug("templates_menu_open user_id=%s", callback.from_user.id)


 


@router.callback_query(F.data == "menu:ad")
async def open_autodelivery(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    try:
        await callback.message.edit_text(
            tr.t(lang, "ad_title"),
            reply_markup=kb.ad_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
    except Exception as exc:
        log.warning("ad_menu_open_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()
    log.debug("ad_menu_open user_id=%s", callback.from_user.id)


@router.callback_query(F.data == "ad:cancel")
async def ad_cancel(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.clear()
    try:
        await callback.message.edit_text(
            tr.t(lang, "ad_title"),
            reply_markup=kb.ad_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
    except Exception as exc:
        log.warning("ad_cancel_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()
    log.debug("ad_cancel user_id=%s", callback.from_user.id)

@router.callback_query(F.data == "ad:add")
async def ad_add_start(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(AutodeliveryFlow.adding_name)
    await state.update_data(last_message_id=callback.message.message_id)
    try:
        await callback.message.edit_text(
            tr.t(lang, "ad_add_prompt_name"),
            reply_markup=kb.ad_add(lambda k: tr.t(lang, k)).as_markup(),
        )
    except Exception as exc:
        log.warning("ad_add_open_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()


@router.message(AutodeliveryFlow.adding_name, F.text)
async def ad_on_name(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    name = (message.text or "").strip()
    if len(name) > 120:
        await message.answer("Максимум 120 символов." if lang == "ru" else "Maximum 120 characters.")
        return
    if not name:
        await message.answer(tr.t(lang, "ad_add_prompt_name"))
        return
    data = await state.get_data()
    last_message_id = data.get("last_message_id") or message.message_id
    await state.update_data(ad_name=name, last_message_id=last_message_id)
    await state.set_state(AutodeliveryFlow.waiting_file)
    await message.bot.edit_message_text(
        tr.t(lang, "ad_add_prompt_file"),
        chat_id=message.chat.id,
        message_id=last_message_id,
        reply_markup=kb.ad_add(lambda k: tr.t(lang, k)).as_markup(),
    )

@router.message(AutodeliveryFlow.waiting_file, F.document)
async def ad_on_file(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    data = await state.get_data()
    name = data.get("ad_name") or ""
    last_message_id = data.get("last_message_id") or message.message_id
    return_item_id = data.get("ad_return_item_id")
    if not message.document:
        await message.bot.edit_message_text(
            tr.t(lang, "ad_add_prompt_file"),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=(
                kb.ad_add_to_item(lambda k: tr.t(lang, k), return_item_id).as_markup()
                if return_item_id else
                kb.ad_add(lambda k: tr.t(lang, k)).as_markup()
            ),
        )
        return
    if int(message.document.file_size or 0) > MAX_AUTODELIVERY_FILE_BYTES:
        await message.answer("Файл слишком большой.")
        return
    buf = io.BytesIO()
    try:
        await message.bot.download(message.document, destination=buf)
    except Exception:
        await message.bot.edit_message_text(
            tr.t(lang, "ad_add_prompt_file"),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=(
                kb.ad_add_to_item(lambda k: tr.t(lang, k), return_item_id).as_markup()
                if return_item_id else
                kb.ad_add(lambda k: tr.t(lang, k)).as_markup()
            ),
        )
        return
    if buf.getbuffer().nbytes > MAX_AUTODELIVERY_FILE_BYTES:
        await message.answer("Файл слишком большой.")
        return
    try:
        raw = buf.getvalue().decode("utf-8", errors="strict")
        values = _parse_autodelivery_values(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        await message.answer(f"Файл отклонён: {html.escape(str(exc))}")
        return
    added = await db.add_autodelivery_items(name, values)
    if return_item_id:
        left = await db.count_autodelivery(name)
        await state.set_state(None)
        await state.update_data(ad_return_item_id=None, ad_name=None)
        await message.bot.edit_message_text(
            tr.t(lang, "ad_item_title", name=html.escape(name), left=left),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.ad_item(lambda k: tr.t(lang, k), return_item_id).as_markup(),
        )
    else:
        await state.clear()
        await message.bot.edit_message_text(
            tr.t(lang, "ad_added_result", count=added, name=html.escape(name)),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.ad_menu(lambda k: tr.t(lang, k)).as_markup(),
        )

@router.callback_query(F.data == "ad:list")
async def ad_list(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    items = await db.list_autodelivery_products()
    await state.clear()
    mapping: dict[str, str] = {}
    buttons: list[tuple[str, str]] = []
    for idx, (name, cnt) in enumerate(items, start=1):
        item_id = str(idx)
        mapping[item_id] = name
        label = f"{name} · {cnt}"
        buttons.append((item_id, label))
    await state.update_data(ad_map=mapping)
    text = tr.t(lang, "ad_list_title") if items else f"{tr.t(lang, 'ad_list_title')}\n{tr.t(lang, 'ad_list_empty')}"
    try:
        await callback.message.edit_text(text, reply_markup=kb.ad_list(lambda k: tr.t(lang, k), buttons).as_markup())
    except Exception as exc:
        log.warning("ad_list_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()


@router.callback_query(F.data.startswith("ad:item:"))
async def ad_item(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    parts = callback.data.split(":", 2)
    item_id = parts[2] if len(parts) >= 3 else ""
    data = await state.get_data()
    mapping = data.get("ad_map") or {}
    name = str(mapping.get(item_id) or "")
    if not name:
        await ad_list(callback, state)
        return
    left = await db.count_autodelivery(name)
    await state.set_state(None)
    text = tr.t(lang, "ad_item_title", name=html.escape(name), left=left)
    try:
        await callback.message.edit_text(text, reply_markup=kb.ad_item(lambda k: tr.t(lang, k), item_id).as_markup())
    except Exception as exc:
        log.warning("ad_item_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()


@router.callback_query(F.data.startswith("ad:item_add:"))
async def ad_item_add(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    parts = callback.data.split(":", 2)
    item_id = parts[2] if len(parts) >= 3 else ""
    data = await state.get_data()
    mapping = data.get("ad_map") or {}
    name = str(mapping.get(item_id) or "")
    if not name:
        await ad_list(callback, state)
        return
    await state.set_state(AutodeliveryFlow.waiting_file)
    await state.update_data(ad_name=name, last_message_id=callback.message.message_id, ad_return_item_id=item_id)
    try:
        await callback.message.edit_text(
            tr.t(lang, "ad_add_prompt_file"),
            reply_markup=kb.ad_add_to_item(lambda k: tr.t(lang, k), item_id).as_markup(),
        )
    except Exception as exc:
        log.warning("ad_item_add_prompt_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()


@router.callback_query(F.data.startswith("ad:del_confirm:"))
async def ad_del_confirm(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    parts = callback.data.split(":", 2)
    item_id = parts[2] if len(parts) >= 3 else ""
    data = await state.get_data()
    mapping = data.get("ad_map") or {}
    name = str(mapping.get(item_id) or "")
    if not name:
        await ad_list(callback, state)
        return
    left = await db.count_autodelivery(name)
    text = tr.t(lang, "ad_delete_confirm", name=html.escape(name), left=left)
    try:
        await callback.message.edit_text(text, reply_markup=kb.ad_delete_confirm(lambda k: tr.t(lang, k), item_id).as_markup())
    except Exception as exc:
        log.warning("ad_del_confirm_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()


@router.callback_query(F.data.startswith("ad:del_yes:"))
async def ad_del_yes(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    parts = callback.data.split(":", 2)
    item_id = parts[2] if len(parts) >= 3 else ""
    data = await state.get_data()
    mapping = data.get("ad_map") or {}
    name = str(mapping.get(item_id) or "")
    if not name:
        await ad_list(callback, state)
        return
    deleted = await db.delete_autodelivery_product(name)
    try:
        await callback.message.edit_text(
            tr.t(lang, "ad_deleted", deleted=deleted, name=html.escape(name)),
            reply_markup=kb.ad_list(lambda k: tr.t(lang, k), []).as_markup(),
        )
    except Exception as exc:
        log.warning("ad_del_yes_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    await ad_list(callback, state)

@router.callback_query(F.data == "menu:info")
async def open_info(callback: CallbackQuery):
    import os
    import time
    from pathlib import Path
    from version import VERSION
    from tg_bot_exfa.config import load_config
    db = app.app_context.db
    cfg_global = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg_global)

    await callback.answer()
    start = time.perf_counter()
    try:
        await callback.message.bot.get_me()
    except Exception:
        pass
    ping_ms = int((time.perf_counter() - start) * 1000)

    def _get_process_rss_bytes() -> int | None:
        try:
            import psutil  
            return int(psutil.Process(os.getpid()).memory_info().rss)
        except Exception:
            pass
        if os.name == "nt":
            try:
                import ctypes
                import ctypes.wintypes as wt
                class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                    _fields_ = [
                        ("cb", wt.DWORD),
                        ("PageFaultCount", wt.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t),
                    ]
                GetCurrentProcess = ctypes.windll.kernel32.GetCurrentProcess
                GetProcessMemoryInfo = ctypes.windll.psapi.GetProcessMemoryInfo
                counters = PROCESS_MEMORY_COUNTERS()
                counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
                if GetProcessMemoryInfo(GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                    return int(counters.WorkingSetSize)
            except Exception:
                return None
        return None

    rss_bytes = _get_process_rss_bytes() or 0
    ram_mb = max(0.0, rss_bytes / (1024 * 1024))

    def _calc_project_size_bytes(root: Path) -> int:
        total = 0
        skip_dirs = {".git", "__pycache__", "venv", ".venv", "logs"}
        for base, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for name in files:
                try:
                    fp = Path(base) / name
                    total += fp.stat().st_size
                except Exception:
                    continue
        return total

    root = Path(__file__).resolve().parents[2]
    size_bytes = await asyncio.to_thread(_calc_project_size_bytes, root)
    size_mb = max(0.0, size_bytes / (1024 * 1024))

    try:
        latest = await asyncio.to_thread(fetch_latest_tag, 5) or "—"
    except Exception:
        latest = "—"

    cfg_links = None
    try:
        cfg_links = load_config()
    except Exception:
        cfg_links = None
    author_url = None
    channel_url = None
    chat_url = None
    if cfg_links:
        author = str(cfg_links.author_username or "").strip()
        if author:
            author = author[1:] if author.startswith("@") else author
            author_url = f"https://t.me/{author}"
        channel_url = str(cfg_links.channel_url or "").strip() or None
        chat_url = str(cfg_links.chat_url or "").strip() or None

    lines: list[str] = [tr.t(lang, "info_title")]
    lines.append(tr.t(lang, "info_current_version", current=VERSION))
    lines.append(tr.t(lang, "info_latest_version", latest=latest))
    lines.append(tr.t(lang, "info_ram", ram_mb=f"{ram_mb:.1f}"))
    lines.append(tr.t(lang, "info_size", size_mb=f"{size_mb:.1f}"))
    lines.append(tr.t(lang, "info_ping", ping_ms=ping_ms))
    lines.append("")
    lines.append(tr.t(lang, "info_links_hint"))
    text = "\n".join(lines)

    try:
        await callback.message.edit_text(
            text,
            reply_markup=kb.info_links(lambda k: tr.t(lang, k), author_url, channel_url, chat_url).as_markup(),
        )
    except Exception as exc:
        log.warning("info_menu_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    log.debug("info_menu_open user_id=%s", callback.from_user.id)



@router.callback_query(F.data == "templates:add")
async def start_template_add(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.set_state(TemplatesFlow.adding)
    await state.update_data(templates_message_id=callback.message.message_id)
    try:
        await callback.message.edit_text(
            tr.t(lang, "templates_add_prompt"),
            reply_markup=kb.templates_cancel(lambda k: tr.t(lang, k)).as_markup(),
        )
    except Exception as exc:
        log.warning("templates_add_prompt_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer()
    log.debug("templates_add_prompt user_id=%s", callback.from_user.id)


@router.callback_query(F.data == "templates:cancel")
async def cancel_template_action(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    try:
        await callback.message.edit_text(
            _templates_menu_text(lang),
            reply_markup=kb.templates_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
    except Exception as exc:
        log.warning("templates_cancel_edit_failed user_id=%s error=%s", callback.from_user.id, exc)
    await callback.answer(tr.t(lang, "templates_cancelled"))
    log.debug("templates_action_cancelled user_id=%s", callback.from_user.id)


@router.callback_query(F.data.startswith("templates:list"))
async def show_templates_list(callback: CallbackQuery):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    parts = callback.data.split(":")
    page_index = 0
    if len(parts) >= 3:
        try:
            page_index = max(1, int(parts[2])) - 1
        except ValueError:
            page_index = 0
    await _show_templates_list(callback, lang, page_index)
    await callback.answer()
    log.debug("templates_list user_id=%s page=%s", callback.from_user.id, page_index + 1)


@router.callback_query(F.data.startswith("templates:delete_item:"))
@router.callback_query(F.data.startswith("templates:confirm:"))
async def delete_template_item(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) < 4:
        await callback.answer()
        return
    try:
        template_id = int(parts[2])
    except ValueError:
        await callback.answer()
        return
    try:
        page_index = max(1, int(parts[3])) - 1
    except ValueError:
        page_index = 0
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    if parts[1] == "delete_item":
        template = await db.get_template(template_id)
        if not template:
            await callback.answer(tr.t(lang, "templates_delete_not_found"), show_alert=True)
            return
        preview = html.escape(template["content"][:250])
        buttons = [[
            InlineKeyboardButton(text=tr.t(lang, "btn_cancel"), callback_data=f"templates:delete:{page_index + 1}"),
            InlineKeyboardButton(text=tr.t(lang, "btn_templates_delete"),
                                 callback_data=f"templates:confirm:{template_id}:{page_index + 1}", style="danger"),
        ]]
        await callback.answer()
        await callback.message.edit_text(
            tr.t(lang, "templates_confirm", preview=preview),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
        return
    deleted = await db.delete_template(template_id)
    if deleted:
        await callback.answer(tr.t(lang, "templates_delete_success"))
        log.info("template_deleted user_id=%s template_id=%s", callback.from_user.id, template_id)
    else:
        await callback.answer(tr.t(lang, "templates_delete_not_found"), show_alert=True)
    await _show_templates_delete(callback, lang, page_index)


@router.callback_query(F.data.startswith("templates:delete"))
async def show_templates_delete(callback: CallbackQuery):
    if callback.data.startswith("templates:delete_item:"):
        return
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    parts = callback.data.split(":")
    page_index = 0
    if len(parts) >= 3:
        try:
            page_index = max(1, int(parts[2])) - 1
        except ValueError:
            page_index = 0
    await _show_templates_delete(callback, lang, page_index)
    await callback.answer()
    log.debug("templates_delete_menu user_id=%s page=%s", callback.from_user.id, page_index + 1)


@router.callback_query(F.data.startswith("order:refund:"))
async def start_order_refund(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    order_id = callback.data.split(":", 2)[2]
    original_text = callback.message.html_text or callback.message.text or ""
    await state.set_state(OrderRefund.confirming)
    await state.update_data(
        order_id=order_id,
        order_original_text=original_text,
        order_original_lang=lang,
        order_message_chat_id=callback.message.chat.id,
        order_message_id=callback.message.message_id,
        order_url=f"https://starvell.com/order/{order_id}",
    )
    prompt = tr.t(lang, "order_refund_prompt", order_id=order_id)
    try:
        await callback.message.edit_text(
            prompt,
            reply_markup=kb.order_refund_confirm(lambda k: tr.t(lang, k), order_id).as_markup(),
        )
    except Exception as exc:
        log.warning("order_refund_prompt_edit_failed user_id=%s order_id=%s error=%s", callback.from_user.id, order_id, exc)
    await callback.answer()
    log.debug("order_refund_prompt user_id=%s order_id=%s", callback.from_user.id, order_id)


@router.callback_query(F.data.startswith("order:refund_no:"), OrderRefund.confirming)
async def cancel_order_refund(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    order_id = callback.data.split(":", 2)[2]
    if data.get("order_id") != order_id:
        await callback.answer()
        return
    order_text = data.get("order_original_text") or ""
    order_lang = data.get("order_original_lang") or "ru"
    order_url = data.get("order_url") or f"https://starvell.com/order/{order_id}"
    try:
        await callback.message.edit_text(
            order_text,
            reply_markup=kb.order_notification(lambda k: tr.t(order_lang, k), order_id, order_url).as_markup(),
        )
    except Exception as exc:
        log.warning("order_refund_cancel_edit_failed user_id=%s order_id=%s error=%s", callback.from_user.id, order_id, exc)
    await state.clear()
    await callback.answer(tr.t(order_lang, "order_refund_cancelled"))
    log.debug("order_refund_cancel user_id=%s order_id=%s", callback.from_user.id, order_id)


@router.callback_query(F.data.startswith("order:refund_yes:"), OrderRefund.confirming)
async def confirm_order_refund(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    order_id = callback.data.split(":", 2)[2]
    if data.get("order_id") != order_id:
        await callback.answer()
        return
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    try:
        session_cfg = load_osnova_config()
    except Exception as exc:
        await callback.answer(tr.t(lang, "order_refund_failed", error=str(exc)), show_alert=True)
        return
    session_cookie = session_cfg.get("SESSION_COOKIE", "")
    sid_cookie = session_cfg.get("SID_COOKIE")
    if not session_cookie:
        await callback.answer(tr.t(lang, "order_refund_failed", error="SESSION_COOKIE missing"), show_alert=True)
        return
    if order_id in _refunds_in_flight:
        await callback.answer(tr.t(lang, "order_refund_failed", error="refund is already in progress"), show_alert=True)
        return
    _refunds_in_flight.add(order_id)
    try:
        await refund_order(session_cookie, order_id, sid_cookie)
    except Exception as exc:
        log.warning("order_refund_request_failed user_id=%s order_id=%s error=%s", callback.from_user.id, order_id, exc)
        await callback.answer(tr.t(lang, "order_refund_failed", error=str(exc)), show_alert=True)
        return
    finally:
        _refunds_in_flight.discard(order_id)
    order_text = data.get("order_original_text") or ""
    order_lang = data.get("order_original_lang") or lang
    order_url = data.get("order_url") or f"https://starvell.com/order/{order_id}"
    try:
        success_note = tr.t(order_lang, "order_refund_success")
        new_text = f"{order_text}\n\n{success_note}" if success_note not in order_text else order_text
        await callback.message.edit_text(
            new_text,
            reply_markup=kb.order_notification_view(lambda k: tr.t(order_lang, k), order_id, order_url).as_markup(),
        )
    except Exception as exc:
        log.warning("order_refund_success_edit_failed user_id=%s order_id=%s error=%s", callback.from_user.id, order_id, exc)
    await state.clear()
    await callback.answer(tr.t(order_lang, "order_refund_success"))
    log.info("order_refund_success user_id=%s order_id=%s", callback.from_user.id, order_id)
    try:
        logging.getLogger("exfador.pretty.order").info(f"↩️ Возврат по заказу {order_id} выполнен")
    except Exception:
        pass


@router.message(TemplatesFlow.adding, F.text)
async def handle_template_add_text(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    content = (message.text or "").strip()
    if not content:
        await message.answer(tr.t(lang, "templates_add_prompt"))
        return
    data = await state.get_data()
    target_message_id = data.get("templates_message_id") or data.get("last_message_id") or message.message_id
    template_id = await db.add_template(content)
    await state.clear()
    response_text = f"{tr.t(lang, 'templates_add_success')}\n\n{tr.t(lang, 'templates_intro')}"
    try:
        await message.bot.edit_message_text(
            response_text,
            chat_id=message.chat.id,
            message_id=target_message_id,
            reply_markup=kb.templates_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
    except Exception as exc:
        log.warning("templates_add_edit_failed user_id=%s error=%s", message.from_user.id, exc)
        await message.answer(tr.t(lang, "templates_add_success"))
        await message.answer(
            _templates_menu_text(lang),
            reply_markup=kb.templates_menu(lambda k: tr.t(lang, k)).as_markup(),
        )
    try:
        await message.delete()
    except Exception:
        pass
    log.info("template_added user_id=%s template_id=%s", message.from_user.id, template_id)


@router.message(TemplatesFlow.adding)
async def handle_template_add_invalid(message: Message):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    await message.answer(tr.t(lang, "templates_add_prompt"))


@router.callback_query(F.data.startswith("chat:reply:"))
async def start_chat_reply(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    chat_id = callback.data.split(":", 2)[2]
    original_kind, original_text = _original_payload_from_message(callback.message)
    await state.set_state(ChatReply.waiting_text)
    await state.update_data(
        reply_chat_id=chat_id,
        notification_chat_id=callback.message.chat.id,
        notification_message_id=callback.message.message_id,
        original_text=original_text,
        original_kind=original_kind,
        original_lang=lang,
        user_id=callback.from_user.id,
    )
    prompt = tr.t(lang, "reply_prompt")
    await _safe_edit_callback_message(
        callback.message,
        prompt,
        kb.chat_reply_cancel(lambda k: tr.t(lang, k), chat_id).as_markup(),
    )
    await callback.answer()
    log.debug(f"chat_reply_start user_id={callback.from_user.id} chat_id={chat_id}")


@router.callback_query(F.data.startswith("chat:read:"))
async def mark_chat_read_from_notification(callback: CallbackQuery):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    chat_id = callback.data.split(":", 2)[2]
    try:
        session_cookie = load_osnova_config().get("SESSION_COOKIE", "")
        if not session_cookie:
            raise RuntimeError("SESSION_COOKIE missing")
        await mark_chat_read(session_cookie, chat_id)
    except Exception as exc:
        log.warning("chat_mark_read_failed user_id=%s chat_id=%s error=%s", callback.from_user.id, chat_id, exc)
        await callback.answer(tr.t(lang, "chat_mark_read_failed", error=str(exc)[:150]), show_alert=True)
        return
    await callback.answer(tr.t(lang, "chat_marked_read"))
    log.info("chat_marked_read user_id=%s chat_id=%s", callback.from_user.id, chat_id)


@router.callback_query(F.data.startswith("chat:templates:"))
async def open_chat_templates(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    chat_id = callback.data.split(":", 2)[2]
    original_kind, original_text = _original_payload_from_message(callback.message)
    await state.set_state(ChatReply.choosing_template)
    await state.update_data(
        reply_chat_id=chat_id,
        notification_chat_id=callback.message.chat.id,
        notification_message_id=callback.message.message_id,
        original_text=original_text,
        original_kind=original_kind,
        original_lang=lang,
        user_id=callback.from_user.id,
    )
    await _show_template_selection(callback, state, lang, 0)
    await callback.answer()
    log.debug("chat_templates_menu user_id=%s chat_id=%s", callback.from_user.id, chat_id)


@router.callback_query(F.data.startswith("tplsel:page:"))
async def paginate_template_selection(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("reply_chat_id"):
        await state.clear()
        await callback.answer()
        return
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    parts = callback.data.split(":")
    page_index = 0
    if len(parts) >= 3:
        try:
            page_index = max(1, int(parts[2])) - 1
        except ValueError:
            page_index = 0
    await _show_template_selection(callback, state, lang, page_index)
    await callback.answer()


@router.callback_query(F.data.startswith("tplsel:pick:"))
async def pick_template(callback: CallbackQuery, state: FSMContext):
    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer()
        return
    try:
        template_id = int(parts[2])
    except ValueError:
        await callback.answer()
        return
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    data = await state.get_data()
    chat_id = data.get("reply_chat_id")
    if not chat_id:
        await state.clear()
        await callback.answer(tr.t(lang, "templates_cancelled"))
        return
    template = await db.get_template(template_id)
    if not template:
        await callback.answer(tr.t(lang, "templates_delete_not_found"), show_alert=True)
        page_index = data.get("template_page", 0)
        await _show_template_selection(callback, state, lang, page_index)
        return
    content = render_template(
        template.get("content") or "",
        {
            "chat_id": chat_id,
        },
    )
    default_chat_id = data.get("notification_chat_id") or callback.message.chat.id
    default_message_id = data.get("notification_message_id")
    success, error, sent_chat_id = await _send_reply_from_state(
        callback.message.bot,
        state,
        lang,
        content,
        default_chat_id,
        default_message_id,
        callback.from_user.id,
    )
    if success:
        await callback.answer(tr.t(lang, "reply_sent"))
        await callback.message.answer(tr.t(lang, "reply_sent"))
        log.info(
            "chat_reply_template_sent user_id=%s chat_id=%s template_id=%s",
            callback.from_user.id,
            sent_chat_id,
            template_id,
        )
    else:
        if error == "context_missing":
            await callback.answer(tr.t(lang, "templates_cancelled"), show_alert=True)
            log.warning(
                "chat_reply_template_context_missing user_id=%s template_id=%s",
                callback.from_user.id,
                template_id,
            )
        else:
            await callback.answer(tr.t(lang, "reply_failed", error=str(error)), show_alert=True)
            page_index = data.get("template_page", 0)
            await _show_template_selection(callback, state, lang, page_index)
            log.warning(
                "chat_reply_template_failed user_id=%s chat_id=%s template_id=%s error=%s",
                callback.from_user.id,
                chat_id,
                template_id,
                error,
            )


@router.callback_query(F.data.startswith("chat:reply_cancel:"))
async def cancel_chat_reply(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    chat_id = callback.data.split(":", 2)[2]
    if data.get("reply_chat_id") != chat_id:
        await callback.answer()
        return
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    original_text = data.get("original_text") or ""
    original_kind = data.get("original_kind") or "text"
    original_lang = data.get("original_lang") or lang
    try:
        markup = kb.chat_notification(
            lambda k: tr.t(original_lang, k),
            chat_id,
            f"https://starvell.com/chat/{chat_id}",
        ).as_markup()
        if original_kind == "caption":
            try:
                await callback.message.edit_caption(caption=original_text or " ", reply_markup=markup)
            except TelegramBadRequest:
                await callback.message.edit_text(original_text or " ", reply_markup=markup)
        else:
            try:
                await callback.message.edit_text(original_text or " ", reply_markup=markup)
            except TelegramBadRequest:
                await callback.message.edit_caption(caption=original_text or " ", reply_markup=markup)
    except Exception as exc:
        log.warning(f"chat_reply_cancel_edit_failed user_id={callback.from_user.id} error={exc}")
    await state.clear()
    await callback.answer(tr.t(lang, "reply_cancelled"))
    log.debug(f"chat_reply_cancel user_id={callback.from_user.id} chat_id={chat_id}")


@router.message(ChatReply.waiting_text, F.text)
async def handle_chat_reply_text(message: Message, state: FSMContext):
    data = await state.get_data()
    chat_id = data.get("reply_chat_id")
    if not chat_id:
        await state.clear()
        return
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    content = message.text or ""
    default_chat_id = data.get("notification_chat_id") or message.chat.id
    default_message_id = data.get("notification_message_id")
    success, error, sent_chat_id = await _send_reply_from_state(
        message.bot,
        state,
        lang,
        content,
        default_chat_id,
        default_message_id,
        message.from_user.id,
    )
    if success:
        await message.answer(tr.t(lang, "reply_sent"))
        log.info("chat_reply_sent user_id=%s chat_id=%s", message.from_user.id, sent_chat_id)
    else:
        if error == "context_missing":
            await message.answer(tr.t(lang, "reply_failed", error="context missing"))
            log.warning("chat_reply_context_missing user_id=%s", message.from_user.id)
        else:
            await message.answer(tr.t(lang, "reply_failed", error=str(error)))
            log.warning(
                "chat_reply_send_failed user_id=%s chat_id=%s error=%s",
                message.from_user.id,
                chat_id,
                error,
            )


@router.message(ChatReply.waiting_text, F.photo)
async def handle_chat_reply_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    chat_id = data.get("reply_chat_id")
    if not chat_id:
        await state.clear()
        return
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    photos = message.photo or []
    if not photos:
        await message.answer(tr.t(lang, "reply_prompt"))
        return
    best = photos[-1]
    if int(getattr(best, "file_size", 0) or 0) > MAX_CHAT_IMAGE_BYTES:
        await message.answer(tr.t(lang, "reply_failed", error="image is too large"))
        return
    buf = io.BytesIO()
    try:
        await message.bot.download(best, destination=buf)
    except Exception as exc:
        await message.answer(tr.t(lang, "reply_failed", error=str(exc)))
        return
    if buf.getbuffer().nbytes > MAX_CHAT_IMAGE_BYTES:
        await message.answer(tr.t(lang, "reply_failed", error="image is too large"))
        return
    caption = message.caption or None
    default_chat_id = data.get("notification_chat_id") or message.chat.id
    default_message_id = data.get("notification_message_id")
    success, error, sent_chat_id = await _send_reply_image_from_state(
        message.bot,
        state,
        lang,
        image_bytes=buf.getvalue(),
        filename="image.jpg",
        content_type="image/jpeg",
        caption=caption,
        default_chat_id=default_chat_id,
        default_message_id=default_message_id,
        user_id=message.from_user.id,
    )
    if success:
        if error:
            await message.answer(tr.t(lang, "reply_image_caption_failed", error=html.escape(str(error))))
        else:
            await message.answer(tr.t(lang, "reply_sent"))
        log.info("chat_reply_image_sent user_id=%s chat_id=%s", message.from_user.id, sent_chat_id)
    else:
        await message.answer(tr.t(lang, "reply_failed", error=str(error)))
        log.warning("chat_reply_image_failed user_id=%s chat_id=%s error=%s", message.from_user.id, chat_id, error)


@router.message(ChatReply.waiting_text, F.document)
async def handle_chat_reply_document(message: Message, state: FSMContext):
    data = await state.get_data()
    chat_id = data.get("reply_chat_id")
    if not chat_id:
        await state.clear()
        return
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    doc = message.document
    if not doc:
        await message.answer(tr.t(lang, "reply_prompt"))
        return
    mime = str(getattr(doc, "mime_type", "") or "")
    if not mime.startswith("image/"):
        await message.answer(tr.t(lang, "reply_failed", error="unsupported file type"))
        return
    if int(getattr(doc, "file_size", 0) or 0) > MAX_CHAT_IMAGE_BYTES:
        await message.answer(tr.t(lang, "reply_failed", error="image is too large"))
        return
    buf = io.BytesIO()
    try:
        await message.bot.download(doc, destination=buf)
    except Exception as exc:
        await message.answer(tr.t(lang, "reply_failed", error=str(exc)))
        return
    if buf.getbuffer().nbytes > MAX_CHAT_IMAGE_BYTES:
        await message.answer(tr.t(lang, "reply_failed", error="image is too large"))
        return
    caption = message.caption or None
    filename = str(getattr(doc, "file_name", "") or "").strip() or "image"
    default_chat_id = data.get("notification_chat_id") or message.chat.id
    default_message_id = data.get("notification_message_id")
    success, error, sent_chat_id = await _send_reply_image_from_state(
        message.bot,
        state,
        lang,
        image_bytes=buf.getvalue(),
        filename=filename,
        content_type=mime or "application/octet-stream",
        caption=caption,
        default_chat_id=default_chat_id,
        default_message_id=default_message_id,
        user_id=message.from_user.id,
    )
    if success:
        if error:
            await message.answer(tr.t(lang, "reply_image_caption_failed", error=html.escape(str(error))))
        else:
            await message.answer(tr.t(lang, "reply_sent"))
        log.info("chat_reply_image_sent user_id=%s chat_id=%s", message.from_user.id, sent_chat_id)
    else:
        await message.answer(tr.t(lang, "reply_failed", error=str(error)))
        log.warning("chat_reply_image_failed user_id=%s chat_id=%s error=%s", message.from_user.id, chat_id, error)


@router.message(ChatReply.waiting_text)
async def handle_chat_reply_unsupported(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = await _lang_of(user, cfg)
    await message.answer(tr.t(lang, "reply_prompt"))


@router.callback_query(F.data == "back:main")
async def back_main(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(callback.from_user.id)
    lang = await _lang_of(user, cfg)
    await state.clear()
    await callback.message.edit_text(tr.t(lang, "main_menu"), reply_markup=kb.main_menu(lambda k: tr.t(lang, k)).as_markup())
    await callback.answer()
    log.debug(f"back_main user_id={callback.from_user.id}")




@router.callback_query(F.data.startswith("update:install:"))
async def install_update(callback: CallbackQuery):
    import aiohttp
    import tempfile
    import shutil
    from pathlib import Path
    db = app.app_context.db
    user = await db.get_user(callback.from_user.id)
    if not user.get("authorized"):
        await callback.answer()
        return
    parts = callback.data.split(":", 2)
    if len(parts) < 3:
        await callback.answer()
        return
    tag_name = parts[2]
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", tag_name):
        await callback.answer("Некорректная версия", show_alert=True)
        return
    try:
        await callback.message.edit_text(f"Скачиваю обновление {tag_name}…")
    except Exception:
        pass
    zip_url = None
    try:
        import requests
        r = await asyncio.to_thread(
            requests.get,
            "https://api.github.com/repos/exfador/starvell_api/tags?page=1",
            headers={"accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            timeout=10,
        )
        if r.status_code == 200:
            for it in r.json() or []:
                if str((it or {}).get("name") or "").strip() == tag_name:
                    zip_url = str((it or {}).get("zipball_url") or "").strip()
                    break
    except Exception:
        zip_url = None
    if not zip_url:
        await callback.answer("Не удалось получить ссылку", show_alert=True)
        return
    tmp_dir = Path(tempfile.mkdtemp(prefix="upd_"))
    zip_path = tmp_dir / "repo.zip"
    max_archive_bytes = 100_000_000
    try:
        timeout = aiohttp.ClientTimeout(total=120, connect=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(zip_url) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"download HTTP {resp.status}")
                if int(resp.content_length or 0) > max_archive_bytes:
                    raise RuntimeError("archive is too large")
                downloaded = 0
                with zip_path.open("wb") as archive_file:
                    while True:
                        chunk = await resp.content.read(65536)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > max_archive_bytes:
                            raise RuntimeError("archive is too large")
                        archive_file.write(chunk)
        extracted_dir = tmp_dir / "extracted"
        extracted_dir.mkdir()
        await asyncio.to_thread(safe_extract_zip, zip_path, extracted_dir)
        repo_root = locate_repository_root(extracted_dir)
        await asyncio.to_thread(install_requirements_if_needed, repo_root, PROJECT_ROOT)
        changes = await asyncio.to_thread(apply_update_tree, repo_root, PROJECT_ROOT)
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        log.exception("update_install_failed tag=%s", tag_name)
        try:
            await callback.message.edit_text(f"Обновление не установлено: {html.escape(str(exc))}")
        except Exception:
            pass
        await callback.answer("Обновление отменено без частичной замены", show_alert=True)
        return
    shutil.rmtree(tmp_dir, ignore_errors=True)
    try:
        lines = [
            f"Обновление установлено: {tag_name}",
            f"Новые: {len(changes['new'])} | Обновлены: {len(changes['updated'])} | Удалены: {len(changes['deleted'])}",
            "Перезапускаю бота…",
        ]
        await callback.message.edit_text("\n".join(lines))
    except Exception:
        pass
    try:
        ulog = logging.getLogger("exfador.update")
        for x in changes["new"]:
            ulog.info(f"NEW {x}")
        for x in changes["updated"]:
            ulog.info(f"UPDATED {x}")
        for x in changes["deleted"]:
            ulog.info(f"DELETED {x}")
    except Exception:
        pass
    await callback.answer()
    schedule_restart(1.5)
