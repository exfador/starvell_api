import os
import asyncio
import sys
import tempfile
import html
from pathlib import Path
from aiogram import Router, F
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, CallbackQuery, LinkPreviewOptions
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.utils.callback_answer import CallbackAnswerMiddleware

import tg_bot_exfa.app as app
from tg_bot_exfa.exf_langue.strings import Translations
from tg_bot_exfa.keyboards.menus import Keyboards, PLUGIN_SHOP
from tg_bot_exfa.states.plugins import PluginsFlow
from tg_bot_exfa.commands import sync_bot_commands
from tg_bot_exfa.plugins import PluginContext
from tg_bot_exfa.middleware import protect_router
from tg_bot_exfa.paths import PLUGINS_PATH


router = Router()
protect_router(router)
router.callback_query.middleware(CallbackAnswerMiddleware(pre=True))
tr = Translations()
kb = Keyboards()
MAX_PLUGIN_BYTES = 1_000_000
PAGE_SIZE = 8


def _ordered_plugins(pm):
	return sorted(pm.plugins.values(), key=lambda m: (m.name or "").lower())


def _plugin_page(pm, uuid):
	for index, meta in enumerate(_ordered_plugins(pm)):
		if meta is pm.plugins.get(uuid):
			return index // PAGE_SIZE + 1
	return 1


@router.callback_query(F.data == "menu:plugins")
async def open_plugins_menu(callback: CallbackQuery, state: FSMContext):
	cfg = app.app_context.config
	user = await app.app_context.db.get_user(callback.from_user.id)
	lang = user.get("language") or cfg.default_language
	await state.clear()
	await callback.message.edit_text(tr.t(lang, "plugins_title"), reply_markup=kb.plugins_menu(lambda k: tr.t(lang, k)).as_markup())


@router.callback_query(F.data.in_({"plugins:add", "plugins:add:list"}))
async def start_add_plugin(callback: CallbackQuery, state: FSMContext):
	cfg = app.app_context.config
	user = await app.app_context.db.get_user(callback.from_user.id)
	lang = user.get("language") or cfg.default_language
	await state.set_state(PluginsFlow.waiting_upload)
	parent = "plugins:list" if callback.data == "plugins:add:list" else "menu:plugins"
	await state.update_data(last_message_id=callback.message.message_id, last_chat_id=callback.message.chat.id,
	                        plugin_parent=parent)
	builder = InlineKeyboardBuilder()
	builder.button(text=tr.t(lang, "btn_order_plugin"), url=PLUGIN_SHOP)
	builder.button(text=tr.t(lang, "btn_cancel"), callback_data=parent)
	builder.adjust(1)
	text = f"{tr.t(lang, 'plugins_add_prompt')}\n\n{tr.t(lang, 'plugins_add_warning')}"
	await callback.message.edit_text(text, reply_markup=builder.as_markup(), link_preview_options=LinkPreviewOptions(is_disabled=True))


@router.callback_query(F.data == "plugins:cancel")
async def cancel_add_plugin(callback: CallbackQuery, state: FSMContext):
	await state.clear()
	await open_plugins_menu(callback, state)


def _safe_file_name(name: str) -> str:
	base = os.path.basename(name).strip()
	allowed = []
	for ch in base:
		if ch.isalnum() or ch in ("-", "_", ".",):
			allowed.append(ch)
	file = "".join(allowed) or "plugin.py"
	if not file.lower().endswith(".py"):
		file += ".py"
	return file


async def _stage_and_load_plugin(bot, document, plugin_manager):
	file_name = str(getattr(document, "file_name", "") or "")
	if not file_name.lower().endswith(".py"):
		raise ValueError("wrong file")
	declared_size = int(getattr(document, "file_size", 0) or 0)
	if declared_size < 0 or declared_size > MAX_PLUGIN_BYTES:
		raise ValueError("file is too large")

	PLUGINS_PATH.mkdir(parents=True, exist_ok=True)
	dest_name = _safe_file_name(file_name or "plugin.py")
	dest_path = PLUGINS_PATH / dest_name
	if dest_path.exists():
		raise ValueError("plugin filename already exists")

	remote_file = await bot.get_file(document.file_id)
	meta = None
	with tempfile.TemporaryDirectory(prefix=".plugin-upload-", dir=str(PLUGINS_PATH.parent)) as staging_dir:
		staged_path = Path(staging_dir) / dest_name
		staging_root = os.path.abspath(staging_dir)
		await bot.download_file(remote_file.file_path, destination=str(staged_path))
		if not staged_path.is_file():
			raise RuntimeError("plugin download failed")
		if staged_path.stat().st_size > MAX_PLUGIN_BYTES:
			raise ValueError("file is too large")

		source = staged_path.read_bytes()
		compile(source, dest_name, "exec")
		meta_text = plugin_manager._extract_meta_text(str(staged_path))
		known_uuid = meta_text.get("UUID")
		if known_uuid and known_uuid in plugin_manager.plugins:
			raise ValueError(f"Duplicate UUID: {known_uuid}")

		try:
			meta = plugin_manager.load_one(str(staged_path))
			if meta.module is None or meta.load_error:
				raise RuntimeError(meta.load_error or "plugin failed to load")
			if dest_path.exists():
				raise ValueError("plugin filename already exists")
			os.replace(staged_path, dest_path)
			meta.path = str(dest_path)
			try:
				meta.module.__file__ = str(dest_path)
				if getattr(meta.module, "__spec__", None) is not None:
					meta.module.__spec__.origin = str(dest_path)
			except (AttributeError, TypeError):
				pass
			return meta
		except Exception:
			if meta is not None and plugin_manager.plugins.get(meta.uuid) is meta:
				plugin_manager.remove(meta.uuid)
			raise
		finally:
			while staging_root in sys.path:
				sys.path.remove(staging_root)


@router.message(PluginsFlow.waiting_upload, F.document)
async def handle_plugin_upload(message: Message, state: FSMContext):
	cfg = app.app_context.config
	user = await app.app_context.db.get_user(message.from_user.id)
	lang = user.get("language") or cfg.default_language
	doc = message.document
	if not doc or not str(doc.file_name or "").lower().endswith(".py"):
		await message.answer(tr.t(lang, "plugins_add_failed", error="wrong file"))
		return
	try:
		pm = app.app_context.plugin_manager
		meta = await _stage_and_load_plugin(message.bot, doc, pm)
	except Exception as e:
		await message.answer(tr.t(lang, "plugins_add_failed", error=html.escape(str(e))))
		return
	try:
		if not pm.enable(meta.uuid):
			raise RuntimeError("plugin could not be enabled")
		try:
			from tg_bot_exfa.monitor import load_config as load_osnova_config
			cfg2 = load_osnova_config()
		except Exception:
			cfg2 = {}
		ctx = PluginContext(session_cookie=(cfg2 or {}).get("SESSION_COOKIE", ""), db=app.app_context.db, config=cfg2 or {})
		await pm.dispatch_init(ctx)
		try:
			await sync_bot_commands(message.bot, pm)
		except Exception:
			pass
		data = await state.get_data()
		target_chat = data.get("last_chat_id") or message.chat.id
		target_msg = data.get("last_message_id") or message.message_id
		back_kb = InlineKeyboardBuilder()
		back_kb.button(text=tr.t(lang, "btn_back"), callback_data=data.get("plugin_parent", "menu:plugins"))
		try:
			await message.bot.edit_message_text(
				tr.t(lang, "plugins_add_success", name=meta.name, version=meta.version),
				chat_id=target_chat,
				message_id=target_msg,
				reply_markup=back_kb.as_markup(),
			)
		except Exception:
			await message.answer(tr.t(lang, "plugins_add_success", name=meta.name, version=meta.version), reply_markup=back_kb.as_markup())
	except Exception as e:
		try:
			if pm.plugins.get(meta.uuid) is meta:
				pm.remove(meta.uuid)
			else:
				Path(meta.path).unlink(missing_ok=True)
		except Exception:
			pass
		data = await state.get_data()
		target_chat = data.get("last_chat_id") or message.chat.id
		target_msg = data.get("last_message_id") or message.message_id
		back_kb = InlineKeyboardBuilder()
		back_kb.button(text=tr.t(lang, "btn_back"), callback_data=data.get("plugin_parent", "menu:plugins"))
		try:
			await message.bot.edit_message_text(
				tr.t(lang, "plugins_add_failed", error=str(e)),
				chat_id=target_chat,
				message_id=target_msg,
				reply_markup=back_kb.as_markup(),
			)
		except Exception:
			await message.answer(tr.t(lang, "plugins_add_failed", error=str(e)), reply_markup=back_kb.as_markup())
	await state.clear()


@router.callback_query(F.data.startswith("plugins:list"))
async def list_plugins(callback: CallbackQuery, state: FSMContext, *, page=None):
	await state.clear()
	cfg = app.app_context.config
	user = await app.app_context.db.get_user(callback.from_user.id)
	lang = user.get("language") or cfg.default_language
	pm = app.app_context.plugin_manager
	items_all = []
	for meta in _ordered_plugins(pm):
		status = tr.t(lang, "plugin_enabled") if meta.enabled else tr.t(lang, "plugin_disabled")
		if meta.module is None and meta.load_error:
			status = tr.t(lang, "plugin_load_failed")
		items_all.append((meta.uuid, f"{meta.name} v{meta.version} — {status}"))
	total = len(items_all)
	if page is None:
		raw = callback.data.removeprefix("plugins:list:")
		page = max(1, int(raw)) if raw.isascii() and raw.isdigit() else 1
	total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
	if page > total_pages:
		page = total_pages
	start = (page - 1) * PAGE_SIZE
	stop = start + PAGE_SIZE
	items = items_all[start:stop]
	if total == 0:
		builder = InlineKeyboardBuilder()
		builder.button(text=tr.t(lang, "btn_order_plugin"), url=PLUGIN_SHOP)
		builder.button(text=tr.t(lang, "btn_plugins_add"), callback_data="plugins:add:list")
		builder.button(text=tr.t(lang, "btn_back"), callback_data="menu:plugins")
		builder.adjust(1)
		await callback.message.edit_text(tr.t(lang, "plugins_list_empty"), reply_markup=builder.as_markup())
		return
	builder = InlineKeyboardBuilder()
	for uuid, label in items:
		builder.button(text=label, callback_data=f"plugins:item:{uuid}")
	nav_added = False
	if total_pages > 1:
		if page > 1:
			builder.button(text=tr.t(lang, "btn_back"), callback_data=f"plugins:list:{page-1}")
		if page < total_pages:
			builder.button(text=tr.t(lang, "btn_next_page"), callback_data=f"plugins:list:{page+1}")
		nav_added = True
	builder.button(text=tr.t(lang, "btn_to_plugins" if page > 1 else "btn_back"), callback_data="menu:plugins")
	nav_count = int(page > 1) + int(page < total_pages)
	builder.adjust(*([1] * len(items)), *([nav_count] if nav_added else []), 1)
	title_lines = [tr.t(lang, "plugins_list_title")]
	try:
		title_lines.append(tr.t(lang, "templates_page", current=page, total=total_pages))
	except Exception:
		pass
	await callback.message.edit_text("\n".join(title_lines), reply_markup=builder.as_markup())


@router.callback_query(F.data.startswith("plugins:item:"))
async def plugin_item(callback: CallbackQuery, state: FSMContext):
	cfg = app.app_context.config
	user = await app.app_context.db.get_user(callback.from_user.id)
	lang = user.get("language") or cfg.default_language
	uuid = callback.data.split(":", 2)[-1]
	pm = app.app_context.plugin_manager
	meta = pm.plugins.get(uuid)
	if not meta:
		await list_plugins(callback, state)
		return
	builder = InlineKeyboardBuilder()
	if meta.enabled:
		builder.button(text=tr.t(lang, "btn_plugin_disable"), callback_data=f"plugins:toggle:{uuid}")
	else:
		builder.button(text=tr.t(lang, "btn_plugin_enable"), callback_data=f"plugins:toggle:{uuid}")
	builder.button(text=tr.t(lang, "btn_plugin_remove"), callback_data=f"plugins:remove:{uuid}")
	builder.button(text=tr.t(lang, "btn_back"), callback_data=f"plugins:list:{_plugin_page(pm, uuid)}")
	builder.adjust(1, 1, 1)
	lines = []
	lines.append(f"{tr.t(lang, 'plugin_label_name')}: <code>{html.escape(meta.name)}</code>")
	lines.append(f"{tr.t(lang, 'plugin_label_uuid')}: <code>{html.escape(meta.uuid)}</code>")
	lines.append(f"{tr.t(lang, 'plugin_label_version')}: <code>{html.escape(meta.version)}</code>")
	lines.append(f"{tr.t(lang, 'plugin_label_creator')}: <code>{html.escape(meta.credits or '-')}</code>")
	desc = (meta.description or "").strip()
	text = "\n".join(lines) + ("\n\n" + html.escape(desc) if desc else "")
	await callback.message.edit_text(text, reply_markup=builder.as_markup())


@router.callback_query(F.data.startswith("plugins:toggle:"))
async def plugin_toggle(callback: CallbackQuery, state: FSMContext):
	cfg = app.app_context.config
	user = await app.app_context.db.get_user(callback.from_user.id)
	lang = user.get("language") or cfg.default_language
	uuid = callback.data.split(":", 2)[-1]
	pm = app.app_context.plugin_manager
	meta = pm.plugins.get(uuid)
	if not meta:
		await list_plugins(callback, state)
		return
	if meta.enabled:
		pm.disable(uuid)
		await callback.message.edit_text(tr.t(lang, "plugin_toggled_off"))
	else:
		pm.enable(uuid)
		await callback.message.edit_text(tr.t(lang, "plugin_toggled_on"))
	try:
		await sync_bot_commands(callback.message.bot, pm)
	except Exception:
		pass
	await asyncio.sleep(1)
	await list_plugins(callback, state, page=_plugin_page(pm, uuid))


@router.callback_query(F.data.startswith("plugins:remove:"))
async def confirm_plugin_remove(callback: CallbackQuery, state: FSMContext):
	user = await app.app_context.db.get_user(callback.from_user.id)
	lang = user.get("language") or app.app_context.config.default_language
	uuid = callback.data.split(":", 2)[-1]
	meta = app.app_context.plugin_manager.plugins.get(uuid)
	if not meta:
		await list_plugins(callback, state)
		return
	builder = InlineKeyboardBuilder()
	builder.button(text=tr.t(lang, "btn_cancel"), callback_data=f"plugins:item:{uuid}")
	builder.button(text=tr.t(lang, "btn_plugin_remove"), callback_data=f"plugins:confirm:{uuid}")
	await callback.message.edit_text(
		tr.t(lang, "plugin_confirm_remove", name=html.escape(meta.name)), reply_markup=builder.as_markup(),
	)


@router.callback_query(F.data.startswith("plugins:confirm:"))
async def plugin_remove(callback: CallbackQuery, state: FSMContext):
	cfg = app.app_context.config
	user = await app.app_context.db.get_user(callback.from_user.id)
	lang = user.get("language") or cfg.default_language
	uuid = callback.data.split(":", 2)[-1]
	pm = app.app_context.plugin_manager
	if uuid not in pm.plugins:
		await list_plugins(callback, state)
		return
	page = _plugin_page(pm, uuid)
	pm.remove(uuid)
	try:
		await sync_bot_commands(callback.message.bot, pm)
	except Exception:
		pass
	await callback.message.edit_text(tr.t(lang, "plugin_removed"))
	await asyncio.sleep(1)
	await list_plugins(callback, state, page=page)
