import asyncio
import html
import logging
from datetime import datetime, timezone, timedelta
from time import monotonic
from urllib.parse import quote

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from api.seller import Seller, SellerError, enabled
import tg_bot_exfa.app as app
from tg_bot_exfa.middleware import protect_router
from tg_bot_exfa.notify import _recipients

router = Router()
protect_router(router)
log = logging.getLogger("exfador.seller")
PAGE = 5
locks = {}
stats_lock = asyncio.Lock()
stats_cache = None


def money(raw):
    return f"{int(raw) / 100:,.2f} ₽".replace(",", " ")


def button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def money_of(order):
    return int(order.get("basePrice") or 0)


async def statistics(client, ru):
    global stats_cache
    async with stats_lock:
        if not stats_cache or monotonic() - stats_cache[0] > 120:
            orders, truncated = await client.sales()
            stats_cache = (monotonic(), orders, truncated)
        _, orders, truncated = stats_cache
    now = datetime.now(timezone.utc)
    lines = ["📊 <b>Статистика продаж</b>" if ru else "📊 <b>Sales statistics</b>",
             "По дате заказа · цены продавца" if ru else "By order date · seller prices"]
    counters = [("COMPLETED", "Завершено" if ru else "Completed"),
                ("CREATED", "В работе" if ru else "In progress"),
                ("REFUND", "Возвраты" if ru else "Refunded")]
    dates = []
    for order in orders:
        dt = datetime.fromisoformat(order["createdAt"].replace("Z", "+00:00"))
        dates.append((order, dt))
    period = "В выборке" if ru else "Fetched period"
    if not truncated:
        period = "За всё время" if ru else "All time"
    for days, label in ((1, "24 часа" if ru else "24 hours"), (7, "7 дней" if ru else "7 days"), (None, period)):
        lines.append(f"\n<b>{label}</b>")
        for status, title in counters:
            values = [money_of(o) for o, d in dates
                      if o["status"] == status and (days is None or d >= now - timedelta(days=days))]
            lines.append(f"{title} · {len(values)} · {money(sum(values))}")
    if truncated:
        lines.append("\n⚠️ Лимит истории API. Итоги неполные." if ru else "\n⚠️ API history limit. Partial totals.")
    lines.append("\nОбновление раз в 2 минуты" if ru else "\nRefreshes every 2 minutes")
    return "\n".join(lines)


def list_text(kind, rows, offset, ru):
    titles = {"orders": ("Продажи", "Sales"), "chats": ("Чаты", "Chats"), "reviews": ("Отзывы", "Reviews")}
    title = titles[kind][0 if ru else 1]
    icon = {"orders": "🛒", "chats": "💬", "reviews": "⭐"}[kind]
    page = "Страница" if ru else "Page"
    lines = [f"{icon} <b>{title}</b>  ·  {page} {offset // PAGE + 1}"]
    if not rows:
        lines.append("Здесь пока пусто." if ru else "Nothing here yet.")
    states = {"COMPLETED": "Завершён", "REFUND": "Возврат", "CREATED": "В работе",
              "FAILED": "Ошибка", "PRE_CREATED": "Ждёт оплаты"}
    for i, row in enumerate(rows, offset + 1):
        date = html.escape(str(row.get("createdAt") or "")[:10])
        if kind == "orders":
            status = str(row["status"])
            label = states.get(status, status) if ru else status.replace("_", " ").title()
            reference = html.escape(str(row.get("shortId") or i))
            title = f"{reference} · {html.escape(label)}"
            if row.get("id"):
                url = "https://starvell.com/order/" + quote(str(row["id"]), safe="")
                title = f'<a href="{url}">{title}</a>'
            lines.append(f"\n{title}\n{date} · {money(money_of(row))}")
        elif kind == "reviews":
            label = ("Отвечено" if ru else "Answered") if row.get("response") else ("Без ответа" if ru else "No reply")
            lines.append(f"\n{i}. ⭐ {html.escape(str(row.get('rating', '—')))} · {label}\n{date}")
        else:
            unread = int(row.get("unreadMessageCount") or 0)
            last = row.get("lastMessage") or {}
            date = html.escape(str(last.get("createdAt") or "—")[:10])
            label = f"Непрочитанных · {unread}" if ru else f"Unread · {unread}"
            lines.append(f"\n{i}. {label} · {date}")
    return "\n".join(lines)


async def screen(client, kind, offset, ru, origin=""):
    buttons = []
    if kind == "profile":
        profile = await client.profile()
        balance = await client.request("balance")
        name = html.escape(profile["username"])
        labels = ("Доступно", "В удержании", "К выводу") if ru else ("Available", "On hold", "Withdrawable")
        lines = [f"👤 <b>Starvell · {name}</b>\n"]
        for title, key in zip(labels, ("rubBalance", "heldRubBalance", "withdrawableRubBalance")):
            lines.append(f"{title} · <b>{money(balance[key])}</b>")
        lines.append("\nSeller API · только чтение" if ru else "\nSeller API · read only")
        text = "\n".join(lines)
    elif kind == "stats":
        text = await statistics(client, ru)
    else:
        rows, more = await client.page(kind, offset, PAGE)
        text = list_text(kind, rows, offset, ru)
        if kind == "chats":
            links = [
                InlineKeyboardButton(text=str(i), url="https://starvell.com/chat/" + quote(str(row["id"]), safe=""))
                for i, row in enumerate(rows, offset + 1) if row.get("id")
            ]
            if links:
                buttons.append(links)
        nav = []
        if offset:
            nav.append(previous_page(kind, offset, ru, origin))
        if more and offset + PAGE <= {"orders": 10000, "chats": 1200, "reviews": 600}[kind]:
            nav.append(button("→", f"seller:{kind}:{offset+PAGE}{origin}"))
        if nav:
            buttons.append(nav)
    urls = {"orders": "account/sells", "chats": "chat", "profile": "wallet"}
    if kind in urls:
        buttons.append([InlineKeyboardButton(text="🔗 Открыть на Starvell" if ru else "🔗 Open Starvell",
                                             url="https://starvell.com/" + urls[kind])])
    return text, buttons


def previous_page(kind, offset, ru, origin):
    return button("⬅️ Назад" if ru else "⬅️ Back", f"seller:{kind}:{max(0, offset-PAGE)}{origin}")


def notification_view(kind, changes, ru):
    label = {"orders": ("Изменения в продажах", "Sales updates"),
             "chats": ("Чаты с новыми сообщениями", "Chats with new messages")}[kind][not ru]
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        button("Открыть" if ru else "Open", f"seller:{kind}:0:n{changes}")]])
    return f"🔔 {label} · {changes}", markup


@router.callback_query(F.data.regexp(r"^seller:notice:(orders|chats):[0-9]{1,3}$"))
async def restore_notification(callback: CallbackQuery, state: FSMContext):
    _, _, kind, changes = callback.data.split(":")
    user = await app.app_context.db.get_user(callback.from_user.id)
    text, markup = notification_view(kind, int(changes), user.get("language") != "en")
    await callback.answer()
    await state.clear()
    await callback.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.regexp(r"^seller:(profile|orders|chats|reviews|stats):[0-9]{1,5}(?::n[0-9]{1,3})?$"))
async def open_screen(callback: CallbackQuery, state: FSMContext):
    user = await app.app_context.db.get_user(callback.from_user.id)
    ru = user.get("language") != "en"
    _, kind, raw, *source = callback.data.split(":")
    offset = int(raw)
    origin = ":" + source[0] if source and kind in ("orders", "chats") else ""
    lock = locks.setdefault(callback.from_user.id, asyncio.Lock())
    if lock.locked():
        await callback.answer("Идёт загрузка…" if ru else "Loading…")
        return
    async with lock:
        await callback.answer()
        await state.clear()
        if origin:
            label = ("К уведомлению" if ru else "Notification") if offset else ("⬅️ Назад" if ru else "⬅️ Back")
            back = [button(label, f"seller:notice:{kind}:{origin[2:]}")]
        else:
            back = [button("🏠 Главное меню" if ru else "🏠 Main menu", "back:main")]
        try:
            if kind == "stats":
                await callback.message.edit_text("📊 Считаю продажи…" if ru else "📊 Loading sales…")
            async with Seller() as client:
                text, buttons = await screen(client, kind, offset, ru, origin)
        except (SellerError, ValueError, KeyError, TypeError) as exc:
            log.warning("Seller screen %s unavailable: %s", kind, type(exc).__name__)
            text = "⚠️ Не удалось загрузить данные Starvell." if ru else "⚠️ Could not load Starvell data."
            buttons = [[button("Повторить" if ru else "Retry", callback.data)]]
            if offset:
                buttons.append([previous_page(kind, offset, ru, origin)])
        buttons.append(back)
        try:
            await callback.message.edit_text(
                text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise


async def watch():
    previous = {}
    while enabled():
        try:
            async with Seller() as client:
                for kind, field in (("orders", "notify_orders"), ("chats", "notify_chat")):
                    rows, _ = await client.page(kind, limit=50)
                    if kind == "chats":
                        current = {row["id"]: (row.get("lastMessage") or {}).get("id") for row in rows}
                        changes = sum(1 for row in rows if row.get("unreadMessageCount")
                                      and previous.get(kind, {}).get(row["id"]) != current[row["id"]])
                    else:
                        current = {row["id"]: row["status"] for row in rows}
                        changes = sum(1 for k, v in current.items() if previous.get(kind, {}).get(k) != v)
                    if kind in previous and changes:
                        for uid, lang in await _recipients(field):
                            text, markup = notification_view(kind, changes, lang != "en")
                            await app.app_context.bot.send_message(uid, text, reply_markup=markup)
                    previous[kind] = current
        except Exception as exc:
            log.warning("Seller polling failed: %s", type(exc).__name__)
        await asyncio.sleep(45)


@router.callback_query(F.data.in_({"menu:notifications", "seller:notify:chat", "seller:notify:orders"}))
async def notifications(callback: CallbackQuery, state: FSMContext):
    db = app.app_context.db
    uid = callback.from_user.id
    await state.clear()
    if callback.data == "seller:notify:chat":
        await db.toggle_notify_chat(uid)
    if callback.data == "seller:notify:orders":
        await db.toggle_notify_orders(uid)
    user = await db.get_user(uid)
    ru = user.get("language") != "en"
    lines = ["🔔 <b>Уведомления</b>\n\nПроверка каждые 45 секунд. Текст переписки не пересылается."
             if ru else "🔔 <b>Notifications</b>\n\nChecked every 45 seconds. Message text stays on Starvell."]
    buttons = []
    for field, label in (("chat", "Чаты" if ru else "Chats"), ("orders", "Продажи" if ru else "Sales")):
        active = user.get("notify_" + field)
        status = ("Вкл" if active else "Выкл") if ru else ("On" if active else "Off")
        icon = "🔔" if active else "🔕"
        buttons.append([button(f"{icon} {label} · {status}", "seller:notify:" + field)])
    buttons.append([button("⬅️ Назад" if ru else "⬅️ Back", "menu:settings")])
    await callback.answer()
    await callback.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
