import asyncio
import time
from aiogram import BaseMiddleware, Router, F
from aiogram.exceptions import TelegramBadRequest
import logging
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import CallbackQuery, Message
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import tg_bot_exfa.app as app
from tg_bot_exfa.exf_langue.strings import Translations
from tg_bot_exfa.keyboards.menus import Keyboards
from tg_bot_exfa.states.auth import StartFlow
from tg_bot_exfa.config import hash_password, password_needs_rehash, save_config, verify_password
from tg_bot_exfa.notify import send_security_auth_success, send_security_auth_blocked
from tg_bot_exfa.middleware import PrivateChatMiddleware
from tg_bot_exfa.paths import LOGS_PATH
from tg_bot_exfa.runtime import schedule_restart
from tg_bot_exfa.versioning import fetch_latest_tag, is_newer


router = Router()
router.message.outer_middleware(PrivateChatMiddleware())
tr = Translations()
kb = Keyboards()
log = logging.getLogger("exfador.handlers")
_password_work = asyncio.Semaphore(2)


async def _run_password_work(func, *args):
    async with _password_work:
        return await asyncio.to_thread(func, *args)


async def _reset_dialogs(state: FSMContext, user_ids: list[int]) -> None:
    for user_id in user_ids:
        key = StorageKey(bot_id=state.key.bot_id, chat_id=user_id, user_id=user_id)
        await state.storage.set_state(key, None)
        await state.storage.set_data(key, {})


class CommunityIntroMiddleware(BaseMiddleware):

    async def __call__(self, handler, event, data):
        callback = isinstance(event, CallbackQuery)
        message = event.message if callback else event
        if not isinstance(message, Message) or message.chat.type != "private" or not event.from_user:
            return await handler(event, data)
        uid = event.from_user.id
        db = app.app_context.db
        user = await db.get_user(uid)
        lang = user.get("language") or app.app_context.config.default_language
        if callback and event.data == "community:continue":
            if not await db.complete_community_intro(uid):
                await event.answer(tr.t(lang, "community_done"))
                return
            await event.answer()
            await _show_start(message, data["state"], user, edit=True)
            return
        if user["community_intro_completed"]:
            return await handler(event, data)
        if callback:
            await event.answer()
        await message.answer(
            tr.t(lang, "community_intro"),
            reply_markup=kb.community_intro(lambda k: tr.t(lang, k)).as_markup(),
        )


async def _show_start(message: Message, state: FSMContext, user: dict, *, edit: bool = False):
    lang = user.get("language") or app.app_context.config.default_language
    await state.clear()
    markup = None
    if user.get("blocked_until", 0) > int(time.time()):
        key = "start_blocked"
    elif not user.get("authorized"):
        key = "enter_password"
        await state.set_state(StartFlow.waiting_password)
    elif not user.get("language"):
        key = "choose_language"
        await state.set_state(StartFlow.choosing_language)
        markup = kb.language(lambda k: tr.t(lang, k)).as_markup()
    else:
        key = "main_menu"
        markup = kb.main_menu(lambda k: tr.t(lang, k)).as_markup()

    text = tr.t(lang, key)
    if edit:
        try:
            await message.edit_text(text, reply_markup=markup)
            message_id = message.message_id
        except TelegramBadRequest:
            edit = False
    if not edit:
        sent = await message.answer(text, reply_markup=markup)
        message_id = sent.message_id
    if key in ("enter_password", "choose_language"):
        await state.update_data(last_message_id=message_id)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    user = await app.app_context.db.get_user(message.from_user.id)
    await _show_start(message, state, user)


@router.message(Command("restart"))
async def cmd_restart(message: Message):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    if not user.get("authorized"):
        return
    lang = user.get("language") or cfg.default_language
    m = await message.answer(tr.t(lang, "restart_start"))

    schedule_restart()
    try:
        await m.edit_text(tr.t(lang, "restart_done"))
    except Exception:
        pass


@router.message(StartFlow.waiting_password, F.text)
async def on_password(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = user.get("language") or cfg.default_language
    data = await state.get_data()
    last_message_id = data.get("last_message_id")
    if not last_message_id:
        m = await message.answer(tr.t(lang, "enter_password"))
        await state.update_data(last_message_id=m.message_id)
        return
    password = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass
    password_valid = await _run_password_work(verify_password, password, cfg.password_md5)
    if password_valid:
        if password_needs_rehash(cfg.password_md5):
            cfg.password_md5 = await _run_password_work(hash_password, password)
            save_config(cfg)
        await db.reset_failed(message.from_user.id)
        await db.set_authorized(message.from_user.id, True)
        try:
            await send_security_auth_success(message.from_user.id, message.from_user.username)
        except Exception:
            pass
        await state.set_state(StartFlow.choosing_language)
        await message.bot.edit_message_text(
            tr.t(lang, "choose_language"),
            chat_id=message.chat.id,
            message_id=last_message_id,
            reply_markup=kb.language(lambda k: tr.t(lang, k)).as_markup(),
        )
        log.info(f"password_ok user_id={message.from_user.id}")
        return
    attempts = await db.increment_failed(message.from_user.id)
    left = max(0, 5 - attempts)
    if attempts >= 5:
        await db.set_blocked_until(message.from_user.id, int(time.time()) + 24 * 3600)
        await db.reset_failed(message.from_user.id)
        await message.bot.edit_message_text(
            tr.t(lang, "blocked_24h"),
            chat_id=message.chat.id,
            message_id=last_message_id,
        )
        try:
            await send_security_auth_blocked(message.from_user.id, message.from_user.username)
        except Exception:
            pass
        await state.clear()
        log.warning(f"blocked_24h user_id={message.from_user.id}")
        return
    await message.bot.edit_message_text(
        f"{tr.t(lang, 'wrong_password', left=left)}\n{tr.t(lang, 'enter_password')}",
        chat_id=message.chat.id,
        message_id=last_message_id,
    )
    log.debug(f"password_wrong user_id={message.from_user.id} left={left}")


@router.message(StartFlow.changing_password, F.text)
async def on_change_password(message: Message, state: FSMContext):
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    lang = user.get("language") or cfg.default_language
    data = await state.get_data()
    last_message_id = data.get("last_message_id") or message.message_id
    password = message.text
    try:
        await message.delete()
    except Exception:
        pass
    if not user.get("authorized"):
        await state.clear()
        await message.answer("Доступ запрещён. Используйте /start в личном чате.")
        log.warning(f"password_change_rejected_unauthorized user_id={message.from_user.id}")
        return
    cfg.password_md5 = await _run_password_work(hash_password, password)
    save_config(cfg)
    revoked = await db.revoke_authorized_users(except_user_id=message.from_user.id)
    try:
        await _reset_dialogs(state, revoked)
    except Exception as exc:
        log.warning(f"revoked_dialogs_reset_failed count={len(revoked)} error={exc}")
    await state.clear()
    await message.bot.edit_message_text(
        tr.t(lang, "password_changed"),
        chat_id=message.chat.id,
        message_id=last_message_id,
        reply_markup=kb.settings_menu(lambda k: tr.t(lang, k)).as_markup(),
    )
    log.info(f"password_changed user_id={message.from_user.id}")


@router.message(Command("update"))
async def cmd_update(message: Message):
    from version import VERSION
    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    if not user.get("authorized"):
        return
    lang = user.get("language") or cfg.default_language
    try:
        latest = await asyncio.to_thread(fetch_latest_tag)
    except Exception:
        latest = None
    lines = [tr.t(lang, "update_title"), tr.t(lang, "update_current", current=VERSION)]
    markup = None
    if latest and is_newer(latest, VERSION):
        lines.append(tr.t(lang, "update_available", latest=latest))
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=tr.t(lang, "btn_update"), callback_data=f"update:install:{latest}")]])
    else:
        lines.append(tr.t(lang, "update_none"))
    await message.answer("\n".join(lines), reply_markup=markup)


@router.message(Command("logs"))
async def cmd_logs(message: Message):
    import os
    import shutil
    import tempfile
    from pathlib import Path
    from aiogram.types import FSInputFile

    db = app.app_context.db
    cfg = app.app_context.config
    user = await db.get_user(message.from_user.id)
    if not user.get("authorized"):
        return

    logs_dir = LOGS_PATH

    if not logs_dir.exists():
        await message.answer("📂 Папка логов не найдена")
        return

    has_files = False
    for _ in logs_dir.rglob("*"):
        has_files = True
        break
    if not has_files:
        await message.answer("📂 Папка логов пуста")
        return

    status_msg = await message.answer("📦 Собираю архив логов…")

    try:
        tmp_dir = Path(tempfile.gettempdir())
        base_name = tmp_dir / f"logs_{int(time.time())}"
        archive_path = shutil.make_archive(str(base_name), "zip", root_dir=str(logs_dir))

        doc = FSInputFile(archive_path, filename=os.path.basename(archive_path))
        await message.answer_document(doc, caption="📦 Архив логов")
    except Exception as e:
        try:
            await status_msg.edit_text(f"❌ Не удалось создать архив логов: {e}")
        except Exception:
            pass
        return
    finally:
        try:
            if "archive_path" in locals() and os.path.exists(archive_path):
                os.remove(archive_path)
        except Exception:
            pass

    try:
        await status_msg.delete()
    except Exception:
        pass
