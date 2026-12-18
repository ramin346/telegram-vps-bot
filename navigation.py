from collections import OrderedDict
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from ipaddress import ip_interface
import re
import secrets
from pathlib import Path
import temporary_messages
from telegram.error import BadRequest, TelegramError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from telegram.ext import ExtBot

BACK = "nav:back"
MAIN = "nav:main"
NAV_ROW = (InlineKeyboardButton("⬅️ مرحلهٔ قبل", callback_data=BACK),
           InlineKeyboardButton("🏠 منوی اصلی", callback_data=MAIN))
NONCE_KEYS = {"nonce", "token", "servers_token", "picker"}
SENSITIVE_KEYS = {"client", "expiry_job", "password", "root_pass", "_ssh_key", "client_id", "document", "rows", "confirmation", "config_urls"}
ACTION_NONCE = re.compile(r"(?<=:)[0-9a-f]{12,16}(?=:|$)")
MAX_DEPTH = 16
MAX_CHATS = 128
CURRENT = ContextVar("navigation_scope", default=None)
HISTORY = OrderedDict()


@dataclass
class Page:
    text: str
    markup: InlineKeyboardMarkup | None
    state: dict

    def key(self):
        return comparable(self.state), tuple(
            (button.text, ACTION_NONCE.sub("", button.callback_data))
            for row in (self.markup.inline_keyboard if self.markup else ())
            for button in row if isinstance(button.callback_data, str)
        )


@dataclass
class Visit:
    frames: list
    on_page: bool = False


@dataclass
class Scope:
    chat_id: int
    state: dict
    candidate: Page | None = None
    active: bool = True
    main_message_id: int | None = None


def with_navigation(markup=None):
    if markup is not None and not isinstance(markup, InlineKeyboardMarkup):
        return markup
    rows = markup.inline_keyboard if markup else ()
    rows = [
        tuple(button for button in row if button.callback_data not in (BACK, MAIN))
        for row in rows
    ]
    return InlineKeyboardMarkup([*(row for row in rows if row), NAV_ROW])


def comparable(value):
    if isinstance(value, dict):
        return {key: comparable(child) for key, child in value.items() if key not in NONCE_KEYS}
    if isinstance(value, (list, tuple)):
        return tuple(comparable(item) for item in value)
    return value


def safe_state(value, budget):
    budget[0] -= 1
    if budget[0] < 0:
        return False
    if isinstance(value, dict):
        for key, child in value.items():
            if key in SENSITIVE_KEYS:
                return False
            if key == "step" and isinstance(child, str) and ("confirm" in child or child.endswith("review")):
                return False
            if not safe_state(child, budget):
                return False
        return True
    if isinstance(value, (tuple, list)):
        return all(safe_state(item, budget) for item in value)
    if isinstance(value, str):
        budget[0] -= len(value) // 128
        return budget[0] >= 0
    return value is None or type(value) in (bool, int, float)


def safe_keyboard(markup):
    if markup is None:
        return True
    if not isinstance(markup, InlineKeyboardMarkup):
        return False
    for row in markup.inline_keyboard:
        for button in row:
            data = button.callback_data
            if button.copy_text or (isinstance(data, str) and (
                {"confirm", "zone_confirm", "make", "apply", "rot_confirm", "rot_remove", "revoke", "keep", "auto"} & set(data.split(":"))
            )):
                return False
    return True


def remember(chat_id, text, markup, kwargs):
    scope = CURRENT.get()
    if not scope or not scope.active or scope.chat_id != chat_id:
        return
    # Do not replay command output, certificates, passwords or confirmation screens.
    if kwargs.get("protect_content") or kwargs.get("parse_mode") or kwargs.get("entities") or not safe_keyboard(markup):
        scope.candidate = None
        return
    if not scope.state and not markup:
        return
    if not safe_state(scope.state, [16000]):
        scope.candidate = None
        return
    scope.candidate = Page(text, markup, deepcopy(scope.state))


def reset(chat_id=None):
    if chat_id is None:
        HISTORY.clear()
    else:
        HISTORY.pop(chat_id, None)


async def like_message(update, context):
    message = update.message
    if message and message.chat.type == "private" and message.from_user and not message.from_user.is_bot:
        try:
            await message.set_reaction("👍", read_timeout=3, connect_timeout=3)
        except TelegramError:
            # The message may already have been deleted (e.g. a password).
            pass


async def show_sticker(context, chat_id, custom=None):
    try:
        sticker = custom or context.bot_data.get("menu_sticker") or Path(__file__).with_name("hermes.webp")
        message = await context.bot.send_sticker(chat_id, sticker, disable_notification=True,
                                                 read_timeout=3, write_timeout=3, connect_timeout=3)
        if not custom and message.sticker:
            context.bot_data["menu_sticker"] = message.sticker.file_id
        return message
    except (TelegramError, OSError) as exc:
        if custom and isinstance(exc, BadRequest):
            return await show_sticker(context, chat_id)
        context.bot_data.pop("menu_sticker", None)
        return None


async def remove_sticker(context):
    try:
        await context.job.data.delete(read_timeout=3, connect_timeout=3)
    except TelegramError:
        pass


def track(callback, can_navigate, stickers_enabled=lambda: True, custom_sticker=lambda: None):
    @wraps(callback)
    async def wrapped(update, context):
        chat = update.effective_chat
        if not chat or chat.type != "private" or not can_navigate(chat.id):
            return await callback(update, context)
        scope = Scope(chat.id, context.user_data)
        token = CURRENT.set(scope)
        try:
            query = update.callback_query
            markup = getattr(update.effective_message, "reply_markup", None)
            if query and markup:
                keys = {b.callback_data for row in markup.inline_keyboard for b in row}
                if {"my_servers", "datacenters", "global_ip"} <= keys and query.data in keys:
                    scope.main_message_id = getattr(update.effective_message, "message_id", None)
                if scope.main_message_id is not None and query.data not in (BACK, MAIN) and stickers_enabled():
                    sticker = await show_sticker(context, chat.id, custom_sticker())
                    if sticker is not None:
                        context.job_queue.run_once(remove_sticker, 5, data=sticker)
            return await callback(update, context)
        finally:
            scope.active = False
            CURRENT.reset(token)
            page = scope.candidate
            visit = HISTORY.get(chat.id)
            if page and page.state == scope.state:
                if visit is None:
                    visit = Visit([])
                    HISTORY[chat.id] = visit
                if not visit.frames or page.key() != visit.frames[-1].key():
                    visit.frames.append(page)
                    del visit.frames[:-MAX_DEPTH]
                elif page.markup:
                    visit.frames[-1] = page
                visit.on_page = True
                HISTORY.move_to_end(chat.id)
                if len(HISTORY) > MAX_CHATS:
                    HISTORY.popitem(last=False)
            elif visit:
                visit.on_page = False
    return wrapped


def previous(chat_id):
    visit = HISTORY.get(chat_id)
    if not visit:
        return None
    if visit.on_page and visit.frames:
        visit.frames.pop()
    if not visit.frames:
        reset(chat_id)
        return None
    visit.on_page = True
    return visit.frames[-1]


def reissue(page, bot):
    state = deepcopy(page.state)
    replacements = {}

    def renew(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in NONCE_KEYS and isinstance(item, str) and re.fullmatch("[0-9a-f]{12,16}", item):
                    value[key] = replacements.setdefault(item, secrets.token_hex(len(item) // 2))
                else:
                    renew(item)
        elif isinstance(value, (tuple, list)):
            for item in value:
                renew(item)

    renew(state)
    markup = page.markup
    if markup and replacements:
        data = markup.to_dict()
        for row in data["inline_keyboard"]:
            for button in row:
                action = button.get("callback_data")
                if isinstance(action, str):
                    button["callback_data"] = ":".join(replacements.get(part, part) for part in action.split(":"))
        markup = InlineKeyboardMarkup.de_json(data, bot)
    return state, markup


IPV4_TEXT = re.compile(r"(?<![\w.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:/[0-9]{1,3})?(?![\w]|\.[\w])")
IPV6_TEXT = re.compile(r"(?<![\w.:%])(?:[0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f:.]*(?:/[0-9]{1,3})?(?![\w:%])")
URL_TEXT = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


def with_ip_entities(text, kwargs):
    if kwargs.get("parse_mode") or kwargs.get("entities"):
        return kwargs
    urls = [match.span() for match in URL_TEXT.finditer(text)]
    matches = sorted([*IPV4_TEXT.finditer(text), *IPV6_TEXT.finditer(text)], key=lambda match: match.start())
    entities = []
    end = 0
    for match in matches:
        start = match.start()
        if start < end or any(a <= start < b for a, b in urls):
            continue
        value = match.group().rstrip(".")
        try:
            ip_interface(value)
        except ValueError:
            continue
        end = start + len(value)
        entities.append(MessageEntity(MessageEntity.CODE, start, len(value)))
        if len(entities) == 100:
            break
    if not entities:
        return kwargs
    return {**kwargs, "entities": MessageEntity.adjust_message_entities_to_utf_16(text, entities)}


def themed_markup(markup, theme):
    if not isinstance(markup, InlineKeyboardMarkup) or theme not in ("primary", "success", "danger", "plain"):
        return markup

    def apply(button):
        data = button.to_dict()
        if data.get("style") in ("danger", "success") or str(button.callback_data).startswith("lic:theme_"):
            return button
        if theme == "plain":
            data.pop("style", None)
        else:
            data["style"] = theme
        return InlineKeyboardButton.de_json(data, None)

    return InlineKeyboardMarkup([[apply(button) for button in row] for row in markup.inline_keyboard])


class NavigationBot(ExtBot):
    __slots__ = ("can_navigate", "theme", "cleanup_db")

    def __init__(self, token, can_navigate, theme=lambda: "original", cleanup_db=None, **kwargs):
        super().__init__(token, **kwargs)
        object.__setattr__(self, "can_navigate", can_navigate)
        object.__setattr__(self, "theme", theme)
        object.__setattr__(self, "cleanup_db", cleanup_db)

    def navigation_enabled(self, chat_id):
        return type(chat_id) is int and chat_id > 0 and self.can_navigate(chat_id)

    async def send_message(self, chat_id, text, **kwargs):
        enabled = self.navigation_enabled(chat_id)
        original = kwargs.get("reply_markup")
        if enabled:
            kwargs["reply_markup"] = themed_markup(with_navigation(original), self.theme())
        result = await super().send_message(chat_id, text, **with_ip_entities(text, kwargs))
        if enabled:
            remember(chat_id, text, original, kwargs)
            scope = CURRENT.get()
            temporary_messages.track_reply(
                self.cleanup_db, result, text, original,
                bool(scope and scope.active and scope.chat_id == chat_id), kwargs.get("protect_content"),
            )
            if scope and scope.active and scope.chat_id == chat_id and scope.main_message_id:
                old_id, scope.main_message_id = scope.main_message_id, None
                try:
                    await self.delete_message(chat_id, old_id)
                except TelegramError:
                    # Telegram may reject deletion of older menus.
                    try:
                        await self.edit_message_reply_markup(chat_id=chat_id, message_id=old_id, reply_markup=None)
                    except TelegramError:
                        pass
        return result

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kwargs):
        enabled = self.navigation_enabled(chat_id)
        original = kwargs.get("reply_markup")
        if enabled:
            kwargs["reply_markup"] = themed_markup(with_navigation(original), self.theme())
        result = await super().edit_message_text(
            text, chat_id=chat_id, message_id=message_id, **with_ip_entities(text, kwargs),
        )
        if enabled:
            remember(chat_id, text, original, kwargs)
            scope = CURRENT.get()
            temporary_messages.track_reply(
                self.cleanup_db, result, text, original,
                bool(scope and scope.active and scope.chat_id == chat_id), kwargs.get("protect_content"),
            )
        return result

    async def send_document(self, chat_id, document, **kwargs):
        if self.navigation_enabled(chat_id):
            scope = CURRENT.get()
            if scope and scope.active and scope.chat_id == chat_id:
                scope.candidate = None
            kwargs["reply_markup"] = themed_markup(with_navigation(kwargs.get("reply_markup")), self.theme())
        return await super().send_document(chat_id, document, **kwargs)
