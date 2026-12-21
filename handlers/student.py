"""
Хендлеры ученика: меню, расписание, профиль, абонемент, регистрация
и главный диспетчер инлайн-кнопок.
"""
import asyncio
import json
import logging
import math
import os
import re
import warnings
from datetime import date, datetime, time, timedelta
from itertools import zip_longest
from typing import Optional

import aiohttp
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from db.connection import get_connection
from db.constants import CONSENT_TEXT, CONSENT_TEXT_VERSION
from db.models import (
    AuditLog,
    Booking,
    EventCache,
    Freeze,
    Subscription,
    SubscriptionType,
    User,
    UserRole,
    Visit,
)
from handlers.admin import (
    admin_sub_cancel_handler,
    admin_sub_cancel_yes_handler,
    admin_sub_create_handler,
    admin_sub_delete_handler,
    admin_sub_delete_yes_handler,
    admin_sub_edit_handler,
    admin_sub_expires_handler,
    admin_sub_type_handler,
    admin_sub_visit_handler,
    admin_sub_visit_hours_handler,
    freeze_custom_start,
    handle_admin_sub_add_days,
    handle_admin_sub_reset_freezes,
    handle_admin_sub_reset_manual,
    handle_admin_sub_unfreeze,
    handle_freeze_approve,
    handle_freeze_quick,
    handle_freeze_reject,
    handle_sub_add_hours,
    handle_sub_sub_hours,
    show_admin_panel,
    show_admin_sub_manage,
    show_admin_user_subs,
)
from handlers.admin_slots import (
    handle_admin_slot_delete,
    handle_admin_slot_delete_do,
    handle_admin_slot_delete_yes,
    handle_admin_slot_link_do,
    handle_admin_slots_clear_empty,
    handle_admin_slots_sync,
    handle_admin_slot_set_teacher,
    show_admin_slot_assign,
    show_admin_slots_delete_menu,
    show_admin_slot_link,
    show_admin_slot_manage,
    show_admin_slots,
)
from handlers.admin_types import (
    admin_type_add_start,
    admin_type_edit_hours_start,
    admin_type_edit_price_start,
    handle_admin_type_toggle,
    show_admin_type_manage,
    show_admin_types,
)
from handlers.admin_users import (
    show_admin_clients, show_admin_teachers, show_admin_admins,
    show_admin_user_card, show_admin_roles, show_admin_user_roles,
    show_admin_role_grant, show_admin_role_revoke,
    show_admin_user_manage, handle_admin_user_block,
    handle_admin_user_unblock, admin_user_edit_start,
    admin_user_add_start, admin_user_delete_confirm, admin_user_delete_do,
    show_admin_user_delete_list, handle_admin_user_swap_name,
    show_admin_user_history, show_admin_subscription_history,
    show_admin_profile_menu, admin_profile_roles,
    admin_sub_history_clear_old, admin_sub_history_clear_old_yes,
    admin_sub_history_clear_all, admin_sub_history_clear_all_yes,
)
from handlers.helpers import (
    FREEZE_MAX_DAYS,
    RULES_URL,
    _calc_freeze_period,
    _extract_int,
    _extract_two_ints,
    _format_date,
    _format_time,
    _format_user_line,
    _get_user_and_active_sub,
    _parse_sub_hours,
    _plural_days,
    _safe_edit,
    _short_name,
    check_and_complete_freeze,
    notify_admin,
    safe_answer,
)
from handlers.teacher import (
    show_teacher_client_manage,
    show_teacher_clients,
    show_teacher_panel,
    show_teacher_week,
)
from handlers.teacher_today import (
    show_teacher_class,
    show_teacher_today,
    teacher_mark,
    teacher_postpay,
    teacher_unmark,
    teacher_unmark_confirm,
)
from services.sales import PAYMENT_METHOD_LABELS
from services.visits import mark_visit
from rag_agent import ask

# Подавляем предупреждение PTBUserWarning от ConversationHandler
# (per_message=False по умолчанию, но для нашего диалога это неважно)
warnings.filterwarnings(
    "ignore",
    message=".*If 'per_message=False'.*",
    category=UserWarning,
)

load_dotenv()
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")

# WordPress API
WP_URL = os.getenv("WP_URL", "https://soul.by")
WP_USER = os.getenv("WP_USER", "")
WP_APP_PASSWORD = os.getenv("WP_APP_PASSWORD", "")

logger = logging.getLogger(__name__)

# Состояния для диалога регистрации
CONSENT, FULL_NAME, PHONE = range(3)

# Состояния для диалога редактирования профиля
PROFILE_FULL_NAME, PROFILE_PHONE = range(2)

# Маппинг slug -> эмодзи
CATEGORY_EMOJI = {
    "bachata": "\U0001f483",
    "yoga": "\U0001f9d8",
    "tribal": "\U0001f525",
    "stretching": "\U0001f938",
}

WEEKDAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

# Маппинг: slug направления → slug тега в Events Manager
# Если тег ещё не создан — ставим None
DIRECTION_TO_TAG = {
    "bachata": "bachata",
    "tribal": "tribal",
    "yoga": "yoga",
    "pilates": "pilates",
    "stretching": None,
    "qigong": "qigong",
    "oriental": "vostok",
    "indian": "indian",
    "historical": "historical",
}

# Обратный маппинг: tag_slug → название направления
TAG_TO_NAME = {
    "bachata": "Бачата",
    "tribal": "Трайбл",
    "yoga": "Йога",
    "pilates": "Пилатес",
    "stretching": "Стретчинг",
    "qigong": "Цигун",
    "vostok": "Восточный танец",
    "indian": "Индийский танец",
    "historical": "Исторический танец",
}

# Обратный маппинг: tag_slug → direction_slug (для кнопки "К направлению")
TAG_TO_DIRECTION = {v: k for k, v in DIRECTION_TO_TAG.items() if v}

# Маппинг: callback_data_info -> (slug, эмодзи, короткое имя)
# Используется для построения кнопок расписания в описании направления
DIRECTION_META = {
    "tribal_info": ("tribal", "\U0001f525", "Трайбл фьюжн"),
    "oriental_info": ("oriental", "\U0001fa70", "Восточный танец"),
    "yoga_info": ("yoga", "\U0001f9d8", "Йога"),
    "bachata_info": ("bachata", "\U0001f483", "Бачата"),
    "qigong_info": ("qigong", "\U0001f33f", "Цигун"),
    "indian_info": ("indian", "\U0001f1ee\U0001f1f3", "Индийский танец"),
    "historical_info": ("historical", "\U0001f3db\ufe0f", "Исторический танец"),
    "pilates_info": ("pilates", "\U0001f9d8", "Пилатес"),
}

# ---------------------------------------------------------------------------
# Названия месяцев в родительном падеже
# ---------------------------------------------------------------------------
MONTHS_GENITIVE = [
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]


# ---------------------------------------------------------------------------
# WordPress API: получение и форматирование расписания
# ---------------------------------------------------------------------------
async def get_upcoming_events() -> list[dict]:
    """
    GET /wp-json/events-manager/v1/events
    Возвращает список событий или [] при ошибке.
    """
    url = f"{WP_URL}/wp-json/events-manager/v1/events"
    auth = (
        aiohttp.BasicAuth(WP_USER, WP_APP_PASSWORD)
        if WP_USER and WP_APP_PASSWORD
        else None
    )

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                auth=auth,
                timeout=10,
                params={
                    "scope": "future",
                    "limit": 100,
                    "orderby": "event_start_date",
                    "order": "ASC",
                },
            ) as resp:
                data = await resp.json()
                items = data.get("items", [])
                logger.info("WP Events: получено %d событий", len(items))
                return items
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.error("Ошибка при получении расписания из WP: %s", e)
        return []


async def sync_events_cache() -> int:
    """
    Синхронизирует events_cache с EM API: получает события, определяет
    teacher_id (по email или имени владельца события), upsert в кэш.
    Возвращает количество обработанных событий.
    """
    events = await get_upcoming_events()
    if not events:
        return 0

    count = 0
    # Уникальные преподаватели, которых не удалось привязать (сводка в конце)
    not_found_teachers = set()
    for ev in events:
        em_id = ev.get("id")
        if not em_id:
            continue

        name = ev.get("name") or ""
        # EM API отдаёт даты вложенно в when (плоские ключи — страховка)
        when = ev.get("when") or {}
        start_date = when.get("start_date") or ev.get("event_start_date")
        start_time = when.get("start_time") or ev.get("event_start_time")
        end_time = when.get("end_time") or ev.get("event_end_time")
        category_slug = ev.get("category_slug") or ""
        # Локация: EM API отдаёт вложенно (location: {id, name}), плоские ключи — страховка
        loc = ev.get("location")
        if isinstance(loc, dict):
            location_id = loc.get("id") or ev.get("location_id")
            location_name = loc.get("name") or ""
        else:
            location_id = ev.get("location_id")
            location_name = ev.get("location_name") or ""

        # Пропускаем битые события без даты (черновики, старые записи)
        if not start_date:
            continue

        # Recurring Events: если есть массив дат — создаём запись на каждую дату
        recurrence = ev.get("recurrence") or {}
        dates = recurrence.get("dates") if isinstance(recurrence, dict) else None
        date_list = [d for d in dates if d] if dates else [start_date]
        # ID набора повторений (set_id) — ключ для группировки слотов,
        # чтобы классы с одинаковым названием/временем, но разными днями не склеивались
        recurrence_id = None
        if isinstance(recurrence, dict):
            recurrence_id = recurrence.get("set_id") or recurrence.get("event_id")

        # Владелец события из EM (API может не отдавать email — тогда ищем по имени)
        owner_email = None
        owner_name = None
        owner = ev.get("owner") or {}
        if isinstance(owner, dict):
            owner_email = (owner.get("email") or "").strip() or None
            owner_name = owner.get("name") or owner.get("display_name")
        elif isinstance(owner, str) and owner:
            owner = owner.strip()
            if "@" in owner:
                owner_email = owner
            else:
                owner_name = owner
        # Страховка: email может лежать в других полях события
        if not owner_email:
            for k in ("contact_email", "event_owner_email", "user_email"):
                val = ev.get(k)
                if isinstance(val, str) and "@" in val:
                    owner_email = val.strip()
                    break

        # Находим преподавателя: сначала по email, затем по имени
        teacher_id = None
        if owner_email or owner_name:
            teacher_id = User.find_teacher_id(owner_email, owner_name)
        if not teacher_id:
            # Не спамим лог на каждое событие — копим имена для сводки в конце
            if owner_name:
                not_found_teachers.add(owner_name)
            elif owner_email:
                not_found_teachers.add(owner_email)

        # Upsert в кэш — по одной записи на каждую дату
        for d in date_list:
            try:
                EventCache.upsert(
                    em_event_id=em_id,
                    name=name,
                    start_date=d,
                    start_time=start_time,
                    end_time=end_time,
                    location_id=location_id,
                    location_name=location_name,
                    category_slug=category_slug,
                    teacher_id=teacher_id,
                    recurrence_id=recurrence_id,
                )
                count += 1
            except Exception as e:
                logger.error("Ошибка при сохранении события %s: %s", em_id, e)

    logger.info(f"Синхронизация: получено {len(events)} событий, сохранено {count}")
    if not_found_teachers:
        logger.warning(
            f"Не удалось привязать преподавателей: {', '.join(sorted(not_found_teachers))}"
        )
    return count


def filter_events_by_period(events: list[dict], period: str) -> list[dict]:
    """
    Фильтрует события по when.start_date.
    period: 'today' | 'tomorrow' | 'week' | 'next7'
    Возвращает отсортированный по (дата, время) список.
    """
    today = date.today()

    if period == "today":
        cutoff_start = today
        cutoff_end = today + timedelta(days=1)
    elif period == "tomorrow":
        cutoff_start = today + timedelta(days=1)
        cutoff_end = today + timedelta(days=2)
    elif period == "week":
        # от сегодня до воскресенья включительно
        days_until_sun = (6 - today.weekday()) % 7
        cutoff_start = today
        cutoff_end = today + timedelta(days=days_until_sun + 1)
    elif period == "next7":
        cutoff_start = today
        cutoff_end = today + timedelta(days=7)
    else:
        return []

    filtered = []
    for ev in events:
        start_date_str = ev.get("when", {}).get("start_date", "")
        if not start_date_str:
            continue
        try:
            ev_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        if cutoff_start <= ev_date < cutoff_end:
            filtered.append(ev)

    # Сортировка: сначала по дате, потом по времени
    def sort_key(ev):
        when = ev.get("when", {})
        d = when.get("start_date", "")
        t = when.get("start_time", "00:00:00")
        return (d, t)

    filtered.sort(key=sort_key)
    return filtered


def filter_events_by_category(events: list[dict], slug: str) -> list[dict]:
    """
    Фильтрует события по slug категории (регистронезависимо).
    """
    slug_lower = slug.lower()
    result = []
    for ev in events:
        for cat in ev.get("categories", []):
            if cat.get("slug", "").lower() == slug_lower:
                result.append(ev)
                break
    return result


def format_event(ev: dict) -> str:
    """Форматирует одно событие в строку для Telegram."""
    when = ev.get("when", {})
    start_date_str = when.get("start_date", "")
    start_time_str = when.get("start_time", "")

    # Дата: только день недели "Пн"
    try:
        dt = datetime.strptime(start_date_str, "%Y-%m-%d")
        day_name = WEEKDAYS_RU[dt.weekday()]
        date_line = day_name
    except ValueError:
        date_line = start_date_str

    # Время: "16:30"
    time_line = start_time_str[:5] if start_time_str else ""

    # Эмодзи по первой категории
    categories = ev.get("categories", [])
    slug = categories[0].get("slug", "") if categories else ""
    emoji = CATEGORY_EMOJI.get(slug, "\U0001f3ab")

    # Название
    name = ev.get("name", "Без названия")

    # Места
    bookings = ev.get("bookings", {})
    if bookings.get("enabled"):
        available = bookings.get("available_spaces", 0)
        if available > 0:
            spaces_str = f"· {available} мест"
        else:
            spaces_str = "· ❌ мест нет"
    else:
        spaces_str = ""

    # Локация
    location_str = ""
    location = ev.get("location")
    if location and isinstance(location, dict) and location.get("name"):
        location_str = f"· \U0001f4cd {location['name']}"

    parts = [
        f"{date_line} \u00b7 {time_line}" if time_line else date_line,
        f"{emoji} {name}",
    ]
    if location_str:
        parts.append(location_str)
    if spaces_str:
        parts.append(spaces_str)

    return " \u00b7 ".join(parts)


# ---------------------------------------------------------------------------
# Построение ряда кнопок дней (скользящее окно 7 дней)
# ---------------------------------------------------------------------------
def build_days_keyboard(
    selected_date: date = None, tag_slug: str = None
) -> list[list[InlineKeyboardButton]]:
    """
    Строит ряд из 7 inline-кнопок: сегодня + 6 следующих дней.
    Если tag_slug указан — добавляет '#slug' к callback_data.
    """
    today = date.today()
    if selected_date is None:
        selected_date = today

    suffix = f"#{tag_slug}" if tag_slug else ""

    row = []
    for i in range(7):
        day = today + timedelta(days=i)
        day_name = WEEKDAYS_RU[day.weekday()]
        day_num = day.day

        if day == selected_date:
            if day == today:
                label = f"[\u00b7{day_name} {day_num}\u00b7]"
            else:
                label = f"[{day_name} {day_num}]"
        elif day == today:
            label = f"\u00b7{day_name}\u00b7"
        else:
            label = day_name

        row.append(
            InlineKeyboardButton(
                label,
                callback_data=f"schedule_day_{day.isoformat()}{suffix}",
            )
        )

    return [row]


# ---------------------------------------------------------------------------
# Показ расписания на конкретный день (плоский экран, глубина 1)
# ---------------------------------------------------------------------------
async def show_schedule_day(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    date_str: str = None,
    tag_slug: str = None,
):
    """
    Показывает расписание на один день.
    Если tag_slug задан — показывает только события с этим тегом.
    """
    query = update.callback_query
    await safe_answer(query)

    user = User.get_by_telegram_id(update.effective_user.id)
    user_id = user["id"] if user else None

    # Определяем выбранную дату
    if date_str:
        try:
            selected_date = date.fromisoformat(date_str)
        except ValueError:
            selected_date = date.today()
    else:
        selected_date = date.today()

    # Контекст для корзины: чтобы cart_add/cart_remove могли перерисовать этот экран
    context.user_data["schedule_ctx"] = {"date_str": date_str, "tag_slug": tag_slug}
    context.user_data["last_screen"] = "schedule"

    today = date.today()

    # Получаем события
    events = await get_upcoming_events()

    # Фильтр по тегу (если задан)
    if tag_slug:
        tag_slug_lower = tag_slug.lower()
        before = len(events)
        events = [
            ev
            for ev in events
            if any(
                t.get("slug", "").lower() == tag_slug_lower for t in ev.get("tags", [])
            )
        ]
        logger.info(
            "Фильтр по тегу '%s': до=%d, после=%d",
            tag_slug,
            before,
            len(events),
        )

    day_events = []
    target_str = selected_date.isoformat()
    for ev in events:
        w = ev.get("when", {})
        if w.get("start_date") == target_str:
            day_events.append(ev)

    # Имена преподавателей из БД (events_cache LEFT JOIN users по teacher_id)
    teacher_names = EventCache.get_teacher_names_for_date(selected_date)

    def _loc_name(ev):
        loc = ev.get("location")
        if loc and isinstance(loc, dict) and loc.get("name"):
            return loc["name"]
        return ""

    # Сортировка: сначала по названию зала, затем по времени начала
    day_events.sort(
        key=lambda ev: (_loc_name(ev), ev.get("when", {}).get("start_time", ""))
    )

    # Заголовок верхний (с тегом, если есть)
    if tag_slug:
        tag_name = TAG_TO_NAME.get(tag_slug, tag_slug.capitalize())
        top_title = f"\U0001f4c5 Расписание \u00b7 {tag_name}"
    else:
        top_title = "\U0001f4c5 Расписание"

    lines = [top_title, ""]

    if not day_events:
        if tag_slug:
            tag_name = TAG_TO_NAME.get(tag_slug, tag_slug.capitalize())
            lines.append(f"Пока нет занятий по направлению {tag_name} в этот день.")
        else:
            lines.append("Пока нет занятий в этот день.")
    else:
        for ev in day_events:
            when = ev.get("when", {})
            time_str = when.get("start_time", "")[:5]
            name = ev.get("name", "Без названия")

            hall = _loc_name(ev) or "Зал —"
            teacher_name = teacher_names.get(ev.get("id"), "") or ""

            line = f"{hall} \u00b7 \U0001f555{time_str} \u00b7 {name}"
            if teacher_name:
                line += f" \u00b7 {teacher_name}"
            lines.append(line)

    # Заголовок дня — ПОСЛЕ списка событий
    weekday_name = WEEKDAYS_RU[selected_date.weekday()]
    month_name = MONTHS_GENITIVE[selected_date.month]
    header = f"\U0001f5d3 {weekday_name}, {selected_date.day} {month_name}"
    if selected_date == today:
        header += " \u00b7 \U0001f5d3 Сегодня"
    lines.append("")
    lines.append(header)

    text = "\n".join(lines)

    # Клавиатура
    keyboard = build_days_keyboard(selected_date, tag_slug)

    # Корзина записи (context.user_data['cart'])
    cart = context.user_data.get("cart") or {}

    # Кнопки записи: 2 столбца (Зал 1 слева, Зал 2 справа)
    left_events = []
    right_events = []
    for ev in day_events:
        loc = ev.get("location")
        loc_name = ""
        if loc and isinstance(loc, dict) and loc.get("name"):
            loc_name = loc["name"]
        if "Зал 2" in loc_name:
            right_events.append(ev)
        else:
            left_events.append(ev)

    max_len = max(len(left_events), len(right_events))
    for i in range(max_len):
        left_btn = None
        right_btn = None

        if i < len(left_events):
            ev = left_events[i]
            ev_norm = {
                "em_event_id": ev["id"],
                "name": ev.get("name", ""),
                "start_date": ev.get("when", {}).get("start_date"),
                "start_time": ev.get("when", {}).get("start_time"),
            }
            label, cb = _event_button_state(context, user_id, ev_norm)
            left_btn = InlineKeyboardButton(label, callback_data=cb)
        if i < len(right_events):
            ev = right_events[i]
            ev_norm = {
                "em_event_id": ev["id"],
                "name": ev.get("name", ""),
                "start_date": ev.get("when", {}).get("start_date"),
                "start_time": ev.get("when", {}).get("start_time"),
            }
            label, cb = _event_button_state(context, user_id, ev_norm)
            right_btn = InlineKeyboardButton(label, callback_data=cb)

        row = []
        if left_btn:
            row.append(left_btn)
        else:
            row.append(InlineKeyboardButton(" ", callback_data="noop"))
        if right_btn:
            row.append(right_btn)
        else:
            row.append(InlineKeyboardButton(" ", callback_data="noop"))
        keyboard.append(row)

    # Кнопка оформления корзины
    if cart:
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"\U0001f6d2 Записаться ({len(cart)})", callback_data="cart_checkout"
                )
            ]
        )

    # Навигация
    if tag_slug:
        # direction_slug для кнопки возврата
        direction_slug = TAG_TO_DIRECTION.get(tag_slug)
        if direction_slug:
            # Ищем callback_key в DIRECTION_META
            back_to_direction = None
            for c_key, (c_slug, c_emoji, c_name) in DIRECTION_META.items():
                if c_slug == direction_slug:
                    back_to_direction = c_key
                    break
            if back_to_direction is None:
                back_to_direction = f"direction_{direction_slug}"

            keyboard.append(
                [
                    InlineKeyboardButton(
                        "\U0001f519 К направлению", callback_data=back_to_direction
                    ),
                    InlineKeyboardButton(
                        "\U0001f3e0 Главное меню", callback_data="back_to_main"
                    ),
                ]
            )
        else:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        "\U0001f3e0 Главное меню", callback_data="back_to_main"
                    )
                ]
            )
    else:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "\U0001f3e0 Главное меню", callback_data="back_to_main"
                )
            ]
        )

    await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))


def _event_duration(ev: Optional[dict]) -> float:
    """Длительность занятия в часах (end_time - start_time); 1.0, если неизвестна."""
    if not ev:
        return 1.0
    start, end = ev.get("start_time"), ev.get("end_time")
    if not start or not end:
        return 1.0
    try:
        if hasattr(start, "total_seconds") and hasattr(end, "total_seconds"):
            # TIME из MySQL приходит как timedelta
            hours = (end - start).total_seconds() / 3600
        else:
            # Страховка: строковый формат "HH:MM[:SS]"
            def _to_sec(v):
                parts = str(v).split(":")
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + (
                    int(parts[2]) if len(parts) > 2 else 0
                )

            hours = (_to_sec(end) - _to_sec(start)) / 3600
        return round(hours, 1) if hours > 0 else 1.0
    except (TypeError, ValueError, IndexError):
        return 1.0


async def book_event(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: int
):
    """Обработка нажатия «Записаться» на занятие — запись по абонементу."""
    query = update.callback_query

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    status = user["status"] if user else "new"

    if status in ("new", "deleted_data"):
        # Гость — предлагаем регистрацию
        await safe_answer(query)
        context.user_data["pending_event_id"] = event_id
        text = (
            "\u26a0\ufe0f Чтобы записаться на занятие, нужно пройти регистрацию.\n\n"
            "После регистрации вы сразу сможете записаться на это занятие.\n"
            "Продолжить?"
        )
        keyboard = [
            [
                InlineKeyboardButton(
                    "\u270d\ufe0f Зарегистрироваться", callback_data="book"
                )
            ],
            [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # Окно регистрации: открыто за 24 часа до занятия, закрыто за 2 часа
    ev = EventCache.get_by_em_event(event_id)
    hours_until = _hours_until_event(ev)
    if hours_until is not None:
        if hours_until < 2:
            await safe_answer(
                query,
                "Регистрация закрыта (менее 2 часов до занятия)",
                show_alert=True,
            )
            return
        if hours_until > 24:
            await safe_answer(
                query,
                "Регистрация откроется за 24 часа до начала.",
                show_alert=True,
            )
            return

    await safe_answer(query)

    # 2. Активный абонемент (есть часы или безлимит)
    sub = Subscription.get_active_for_user(user["id"])
    if not sub:
        text = "\u26a0\ufe0f Нет активного абонемента."
        keyboard = [
            [
                InlineKeyboardButton(
                    "\U0001f6cd\ufe0f Купить абонемент", callback_data="prices"
                )
            ],
            [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # 3. Уже записан на это занятие?
    existing = Booking.get_by_user_and_event(user["id"], event_id)
    if existing:
        text = "\u2705 Вы уже записаны на это занятие."
        keyboard = [
            [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # 4. Длительность занятия из events_cache (по умолчанию 1.0)
    duration = _event_duration(ev)

    # 5. Хватает ли часов
    hours_left = sub.get("hours_left")
    if hours_left is not None and float(hours_left) < duration:
        text = (
            f"\u26a0\ufe0f Недостаточно часов на абонементе.\n"
            f"Нужно: {duration:g} ч., остаток: {float(hours_left):g} ч."
        )
        keyboard = [
            [
                InlineKeyboardButton(
                    "\U0001f6cd\ufe0f Купить абонемент", callback_data="prices"
                )
            ],
            [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # 6. Списываем часы
    if not Subscription.deduct_hours(sub["id"], duration):
        text = "\u26a0\ufe0f Не удалось списать часы. Попробуйте позже."
        keyboard = [
            [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # 7. Создаём запись (если есть отменённая/прошедшая — восстанавливаем её,
    #    т.к. на (user_id, em_event_id) стоит UNIQUE-индекс)
    prev = Booking.get_any_by_user_and_event(user["id"], event_id)
    if prev:
        Booking.update(
            prev["id"],
            status="registered",
            hours_charged=duration,
            event_date=ev["start_date"] if ev else None,
            event_time=ev["start_time"] if ev else None,
            refunded=0,
            cancelled_at=None,
        )
    else:
        Booking.create(
            user_id=user["id"],
            em_event_id=event_id,
            status="registered",
            hours_charged=duration,
            event_date=ev["start_date"] if ev else None,
            event_time=ev["start_time"] if ev else None,
        )

    # 8. Сообщение клиенту
    event_name = ev["name"] if ev else f"занятие #{event_id}"
    event_time_str = _format_time(ev["start_time"]) if ev else "—"
    if hours_left is None:
        remaining_str = "безлимит"
    else:
        remaining_str = f"{float(hours_left) - duration:g} ч."
    text = (
        f"\u2705 Вы записаны на {event_name} в {event_time_str}.\n"
        f"Списано {duration:g} ч. Остаток: {remaining_str}."
    )
    keyboard = [
        [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
    ]
    await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))

    # --- Уведомления: админ + преподаватель ---
    await _notify_booking(context, user, ev, event_id)


async def _notify_booking(
    context: ContextTypes.DEFAULT_TYPE,
    user: dict,
    ev: Optional[dict],
    event_id: Optional[int] = None,
):
    """Уведомления админу и преподавателю о новой записи."""
    client_name = user.get("full_name") or user.get("username") or f"ID {user.get('telegram_id')}"
    if ev:
        event_name = ev.get("name") or f"Событие #{ev.get('em_event_id')}"
        date_str = _format_date(ev.get("start_date"))
        time_str = _format_time(ev.get("start_time"))
        teacher_id = ev.get("teacher_id")
    else:
        event_name = f"Событие #{event_id}"
        date_str = "—"
        time_str = "—"
        teacher_id = None

    admin_msg = (
        f"\U0001f514 Новая запись: {client_name} на {event_name} "
        f"({date_str} {time_str})."
    )
    await notify_admin(context, admin_msg)

    if teacher_id:
        teacher = User.get_by_id(teacher_id)
        teacher_tg = teacher.get("telegram_id") if teacher else None
        if teacher_tg:
            teacher_msg = (
                f"\U0001f514 {client_name} записался к вам на {event_name} "
                f"({date_str} {time_str})."
            )
            try:
                await context.bot.send_message(chat_id=teacher_tg, text=teacher_msg)
            except Exception as e:
                logger.error(
                    "Не удалось уведомить преподавателя %s: %s", teacher_id, e
                )


async def show_direction_schedule(
    update: Update, context: ContextTypes.DEFAULT_TYPE, slug: str
):
    """
    Показывает расписание по направлению (slug) на ближайшие 7 дней.
    """
    query = update.callback_query
    await safe_answer(query)

    # Определяем meta по slug (обратный поиск)
    callback_key = None
    name = slug.capitalize()
    emoji = "\U0001f3ab"
    for c_key, (c_slug, c_emoji, c_name) in DIRECTION_META.items():
        if c_slug == slug:
            callback_key = c_key
            name = c_name
            emoji = c_emoji
            break

    # Получаем и фильтруем события
    events = await get_upcoming_events()
    cat_events = filter_events_by_category(events, slug)
    filtered = filter_events_by_period(cat_events, "next7")

    title = f"{emoji} {name} — ближайшие 7 дней"

    if not filtered:
        text = f"{title}\n\nПока нет занятий по направлению {name} в ближайшие 7 дней."
        keyboard = [
            [
                InlineKeyboardButton(
                    "\U0001f519 Назад",
                    callback_data=callback_key or f"direction_{slug}",
                )
            ],
            [
                InlineKeyboardButton(
                    "\U0001f3e0 Главное меню", callback_data="back_to_main"
                )
            ],
        ]
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))
        return

    # Сортируем (filter_events_by_period уже сортирует, но подстрахуемся)
    def sort_key(ev):
        w = ev.get("when", {})
        return (w.get("start_date", ""), w.get("start_time", ""))

    filtered.sort(key=sort_key)

    lines = [f"**{title}**\n"]
    for ev in filtered:
        lines.append(format_event(ev))

    text = "\n\n".join(lines)

    keyboard = []
    for ev in filtered:
        ev_id = ev.get("id", 0)
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"\u2705 Записаться — {ev.get('name', '')}",
                    callback_data=f"book_event_{ev_id}",
                )
            ]
        )

    back_btn = callback_key if callback_key else f"direction_{slug}"
    keyboard.append(
        [
            InlineKeyboardButton("\U0001f519 Назад", callback_data=back_btn),
            InlineKeyboardButton(
                "\U0001f3e0 Главное меню", callback_data="back_to_main"
            ),
        ]
    )

    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def show_main_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str = None
):
    """Отправляет (или редактирует) главное меню."""
    keyboard = [
        [InlineKeyboardButton("📅 Расписание и запись", callback_data="schedule")],
        [InlineKeyboardButton("💰 Абонементы и цены", callback_data="prices")],
        [InlineKeyboardButton("📍 О студии", callback_data="info")],
        [InlineKeyboardButton("🧭 Направления", callback_data="directions")],
        [InlineKeyboardButton("💬 Задать вопрос", callback_data="support")],
        [InlineKeyboardButton("✍️ Записаться на занятие", callback_data="book")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    if text is None:
        text = "Выберите действие в меню ниже:"

    # Если это callback — редактируем сообщение, иначе — отправляем новое
    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=reply_markup)
    else:
        await update.message.reply_text(text, reply_markup=reply_markup)


# ----------------------------------------------------------------------
# Инфо-меню для гостя (status='new')
# ----------------------------------------------------------------------
async def show_info_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str = None
):
    """Меню для гостя (status='new'/'deleted_data')."""
    keyboard = [
        [InlineKeyboardButton("\U0001f4c5 Расписание", callback_data="schedule")],
        [InlineKeyboardButton("\U0001f9ed Направления", callback_data="directions")],
        [InlineKeyboardButton("\U0001f4b0 Абонементы и цены", callback_data="prices")],
        [InlineKeyboardButton("\u2139\ufe0f О студии", callback_data="info")],
        [InlineKeyboardButton("\U0001f4ac Задать вопрос", callback_data="support")],
        [InlineKeyboardButton("\u270d\ufe0f Регистрация", callback_data="book")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    if text is None:
        text = "\U0001f3e0 Меню"

    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=reply_markup)
    else:
        await update.message.reply_text(text, reply_markup=reply_markup)


# ----------------------------------------------------------------------
# Меню по статусу пользователя
# ----------------------------------------------------------------------
async def show_menu_by_role(
    update: Update, context: ContextTypes.DEFAULT_TYPE, user: dict, text: str = None
):
    """
    Отображает меню в зависимости от статуса пользователя и его ролей.
    Для new/deleted_data — инфо-меню, для остальных — меню ученика.
    """
    # Если статус new или deleted_data — инфо-меню
    if user["status"] in ("new", "deleted_data"):
        await show_info_menu(update, context, text=text or "\U0001f3e0 Меню")
        return

    user_id = user["id"]
    roles = User.get_roles(user_id)

    keyboard = []

    # Роли (админ/преподаватель) добавляются сверху, если есть
    if "super_admin" in roles or "admin" in roles:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "\U0001f527 Панель админа", callback_data="admin_panel"
                )
            ]
        )
    if "teacher" in roles:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "\U0001f9d1\u200d\U0001f3eb Панель преподавателя",
                    callback_data="teacher_panel",
                )
            ]
        )

    # Ученик (active / expired / archived / inactive)
    keyboard.append(
        [
            InlineKeyboardButton(
                "\U0001f4b0 Мой абонемент", callback_data="my_subscription"
            )
        ]
    )
    keyboard.append(
        [
            InlineKeyboardButton(
                "\U0001f4c5 Расписание и запись", callback_data="schedule"
            )
        ]
    )
    keyboard.append(
        [InlineKeyboardButton("\U0001f9ed Направления", callback_data="directions")]
    )
    keyboard.append(
        [InlineKeyboardButton("\U0001f464 Профиль", callback_data="profile")]
    )
    keyboard.append(
        [InlineKeyboardButton("\u2139\ufe0f О студии", callback_data="info")]
    )
    keyboard.append(
        [InlineKeyboardButton("\U0001f4ac Поддержка", callback_data="support")]
    )

    reply_markup = InlineKeyboardMarkup(keyboard)

    if text is None:
        text = "\U0001f3e0 Меню"

    if update.callback_query:
        await update.callback_query.edit_message_text(text, reply_markup=reply_markup)
    else:
        await update.message.reply_text(text, reply_markup=reply_markup)


# ----------------------------------------------------------------------
# Профиль пользователя
# ----------------------------------------------------------------------
async def show_profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает профиль пользователя (работает и от кнопки, и из диалога)."""
    query = update.callback_query
    if query:
        await safe_answer(query)

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    if not user:
        if query:
            await query.edit_message_text("Ошибка загрузки профиля. Нажмите /start.")
        else:
            await update.message.reply_text("Ошибка загрузки профиля. Нажмите /start.")
        return

    # Поля могут быть пустыми строками '' — трактуем как «не указано»
    full_name = user.get("full_name") or ""
    phone = user.get("phone") or ""

    roles = UserRole.get_active_roles(user["id"])
    roles_str = ", ".join(roles) if roles else "—"

    text = (
        "\U0001f464 Профиль\n\n"
        f"ФИО: {full_name or 'не указано'}\n"
        f"Телефон: {phone or 'не указан'}\n"
        f"Telegram: @{user.get('username') or user.get('telegram_id')}\n"
        f"Статус: {user.get('status')}\n"
        f"Роли: {roles_str}\n"
        f"Зарегистрирован: {_format_date(user.get('registered_at'))}"
    )
    keyboard = [
        [InlineKeyboardButton("\u270f\ufe0f Изменить данные", callback_data="profile_edit")],
        [
            InlineKeyboardButton(
                "\U0001f5d1\ufe0f Удалить данные", callback_data="confirm_delete"
            )
        ],
        [InlineKeyboardButton("\U0001f519 В меню", callback_data="back_to_main")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    if query:
        await query.edit_message_text(text, reply_markup=reply_markup)
    else:
        await update.message.reply_text(text, reply_markup=reply_markup)


async def confirm_delete_data(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Запрос подтверждения удаления данных."""
    query = update.callback_query
    await safe_answer(query)

    text = (
        "\u26a0\ufe0f Удалить ФИО и телефон?\n\n"
        "Обезличенная запись (telegram_id, username) останется для истории.\n"
        "Вы сможете зарегистрироваться снова в любой момент."
    )
    keyboard = [
        [
            InlineKeyboardButton(
                "\u2705 Да, удалить", callback_data="profile_delete_yes"
            )
        ],
        [InlineKeyboardButton("\u274c Отмена", callback_data="profile")],
    ]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def profile_delete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Окончательное удаление данных пользователя."""
    query = update.callback_query
    await safe_answer(query)

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    if user:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """UPDATE users SET
                        full_name = '',
                        phone = '',
                        consent_given = 0,
                        consent_date = NULL,
                        consent_text_version = NULL,
                        status = 'deleted_data'
                    WHERE id = %s""",
                    (user["id"],),
                )
                conn.commit()
        logger.info("Пользователь %s удалил свои данные", user["id"])

    await query.edit_message_text(
        "\U0001f5d1\ufe0f Ваши данные удалены.\n\n"
        "Вы можете зарегистрироваться снова через меню."
    )
    await show_info_menu(update, context)


# ----------------------------------------------------------------------
# Абонемент пользователя
# ----------------------------------------------------------------------
async def show_my_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает информацию об абонементе пользователя."""
    query = update.callback_query
    await safe_answer(query)

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    if not user:
        await _safe_edit(query, "Ошибка загрузки. Нажмите /start.")
        return

    sub = Subscription.get_active_for_user(user["id"])

    # --- Нет активного абонемента ---
    if not sub:
        text = "\U0001f4b0 Абонемент\n\nУ вас нет активного абонемента."
        keyboard = [
            [
                InlineKeyboardButton(
                    "\U0001f6d2 Купить абонемент", callback_data="sub_buy_menu"
                )
            ],
            [InlineKeyboardButton("\U0001f4d6 Правила пользования", url=RULES_URL)],
            [InlineKeyboardButton("\U0001f519 В меню", callback_data="back_to_main")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # --- Есть активный абонемент ---
    sub_type = SubscriptionType.get_by_id(sub["type_id"]) if sub.get("type_id") else None
    type_name = sub_type["name"] if sub_type else "Абонемент"

    hours_left = sub.get("hours_left")
    lines = [
        "\U0001f4b0 Мой абонемент",
        "",
        f"\U0001f4ca {type_name}",
    ]
    if hours_left is None:
        # NULL допустим только у безлимитного тарифа; иначе — ошибка данных
        if sub_type and "безлимит" in (sub_type.get("name") or "").lower():
            lines.append("\u23f3 Безлимит")
        else:
            lines.append("\u23f3 Осталось: 0ч (ошибка данных)")
    else:
        # DECIMAL из MySQL приходит как Decimal — перед математикой приводим к float
        hours_left_f = float(hours_left)
        n_one = math.floor(hours_left_f / 1.0)
        n_half = math.floor(hours_left_f / 1.5)
        lines.append(f"Осталось: {hours_left_f} часов")
        lines.append(f"≈ {n_one} занятий по 1ч или {n_half} по 1.5ч")

    # Активная заморозка — определяем заранее (для пометки у «Действует до»)
    active_freeze = Freeze.get_active_for_subscription(sub["id"])

    expires_at = sub.get("expires_at")
    if expires_at:
        days_left = (expires_at.date() - date.today()).days
        freeze_note = " (с учётом заморозки)" if active_freeze else ""
        lines.append(
            f"Действует до: {_format_date(expires_at)} ({days_left} дней){freeze_note}"
        )
    else:
        lines.append("Действует до: без ограничений")

    freeze_used = sub.get("freeze_used") or 0
    freeze_count_max = sub_type["freeze_count_max"] if sub_type else 0
    lines.append(
        f"Использовано заморозок: {freeze_used} из {freeze_count_max}"
    )
    text = "\n".join(lines)

    # --- Регистрации на занятия ---
    last_booking = Booking.get_last_for_user(user["id"])
    active_bookings = Booking.get_active_for_user(user["id"])

    if last_booking:
        last_name = last_booking.get("event_name") or f"Событие #{last_booking['em_event_id']}"
        text += (
            "\n\n\U0001f4dd Последняя запись: "
            f"{last_name} ({_format_date(last_booking.get('event_date'))})"
        )
    else:
        text += "\n\n\U0001f4dd Последняя запись: —"
    if active_bookings:
        active = active_bookings[0]
        active_name = active.get("event_name") or f"Событие #{active['em_event_id']}"
        text += (
            f"\n\u2705 Активная запись: {active_name} "
            f"({_format_date(active.get('event_date'))})"
        )
        # Отмена доступна только более чем за 2 часа до занятия
        hours_until = _hours_until_event(active)
        if hours_until is not None and hours_until < 2:
            text += "\nОтмена недоступна (менее 2 часов до занятия)"
    else:
        text += "\n\u2705 Активная запись: Нет"

    keyboard = [
        [InlineKeyboardButton("\U0001f4c5 История посещений", callback_data="sub_history")],
    ]
    keyboard.append(
        [
            InlineKeyboardButton(
                "\U0001f4c5 Регистрация на занятие",
                callback_data="sub_register_menu",
            )
        ]
    )
    if active_bookings:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "\U0001f4dd Мои записи",
                    callback_data="my_bookings",
                )
            ]
        )

    # Кнопки заморозки — только если ещё не использована
    if (sub.get("freeze_used") or 0) == 0:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "\U0001f9ca Заморозить сейчас", callback_data="freeze_quick"
                ),
                InlineKeyboardButton(
                    "\U0001f4c5 Заморозить на даты", callback_data="freeze_custom"
                ),
            ]
        )

    keyboard.append(
        [
            InlineKeyboardButton(
                "\U0001f6d2 Купить абонемент", callback_data="sub_buy_menu"
            )
        ]
    )
    keyboard.append(
        [InlineKeyboardButton("\U0001f4d6 Правила пользования", url=RULES_URL)]
    )

    # Активная заморозка — дополнительный блок и кнопка отмены
    if active_freeze:
        freeze_days_left = (active_freeze["end_date"] - date.today()).days
        text += (
            "\n\n\U0001f9ca Активная заморозка: "
            f"с {_format_date(active_freeze['start_date'])} "
            f"по {_format_date(active_freeze['end_date'])}\n"
            f"(осталось {freeze_days_left} дней)"
        )
        keyboard.append(
            [
                InlineKeyboardButton(
                    "\u274c Отменить заморозку", callback_data="sub_freeze_cancel"
                )
            ]
        )

    keyboard.append(
        [InlineKeyboardButton("\U0001f519 В меню", callback_data="back_to_main")]
    )
    await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))


def _event_datetime(row: Optional[dict]) -> Optional[datetime]:
    """
    Дата-время занятия из строки (event_date/event_time — booking,
    start_date/start_time — events_cache); None, если даты нет.
    """
    if not row:
        return None
    event_date = row.get("event_date") or row.get("start_date")
    if not event_date:
        return None
    if isinstance(event_date, str):
        # Из API дата приходит строкой "YYYY-MM-DD"
        try:
            event_date = date.fromisoformat(event_date[:10])
        except ValueError:
            return None
    event_time = row.get("event_time") or row.get("start_time")
    if event_time is None:
        return datetime.combine(event_date, time.min)
    if isinstance(event_time, timedelta):
        # TIME из MySQL приходит как timedelta
        return datetime.combine(event_date, (datetime.min + event_time).time())
    if hasattr(event_time, "strftime"):
        return datetime.combine(event_date, event_time)
    # Страховка: строка "HH:MM[:SS]"
    parts = str(event_time).split(":")
    try:
        return datetime.combine(event_date, time(int(parts[0]), int(parts[1])))
    except (ValueError, IndexError):
        return datetime.combine(event_date, time.min)


def _hours_until_event(row: Optional[dict]) -> Optional[float]:
    """Часы до начала занятия; None, если дату вычислить нельзя."""
    event_dt = _event_datetime(row)
    if not event_dt:
        return None
    return (event_dt - datetime.now()).total_seconds() / 3600


def _can_self_checkin(booking: dict) -> bool:
    """
    Можно ли отметиться самому: занятие сегодня, есть активная запись,
    сейчас в окне [start-15мин, start+2ч].
    """
    if booking.get("status") not in ("registered", "confirmed"):
        return False
    event_dt = _event_datetime(booking)
    if not event_dt:
        return False
    if event_dt.date() != date.today():
        return False
    delta_min = (datetime.now() - event_dt).total_seconds() / 60
    return -15 <= delta_min <= 120


def _event_button_state(
    context: ContextTypes.DEFAULT_TYPE, user_id: Optional[int], ev: dict
) -> tuple[str, str]:
    """
    Статус кнопки занятия: (текст, callback).
    ✅ — уже записан (noop), 🛒 — в корзине (cart_remove),
    🔒 — больше 24 часов / 🚫 — меньше 2 часов (book_event покажет alert),
    ➕ — доступно (cart_add).
    """
    time_str = _format_time(ev.get("start_time"))
    name = (ev.get("name") or "Занятие")[:10]
    ev_id = ev["em_event_id"]

    # 1. Уже записан
    if user_id and Booking.get_by_user_and_event(user_id, ev_id):
        return f"\u2705 {time_str} {name}", "noop"
    # 2. В корзине
    cart = context.user_data.get("cart") or {}
    if ev_id in cart:
        return f"\U0001f6d2 {time_str} {name}", f"cart_remove_{ev_id}"
    # 3-4. Окно регистрации (book_event покажет нужный alert)
    hours_until = _hours_until_event(ev)
    if hours_until is not None:
        if hours_until > 24:
            return f"\U0001f512 {time_str} {name}", f"book_event_{ev_id}"
        if hours_until < 2:
            return f"\U0001f6ab {time_str} {name}", f"book_event_{ev_id}"
    # 5. Доступно для записи
    return f"\u2795 {time_str} {name}", f"cart_add_{ev_id}"


def _smart_reregister_button(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> Optional[InlineKeyboardButton]:
    """
    Кнопка «Записаться опять»: следующее занятие из последнего посещения.
    None, если истории нет или расписание закончилось.
    """
    last = Booking.get_last_for_user(user_id)
    if not last:
        return None
    next_ev = Booking.get_next_occurrence(last["em_event_id"])
    if not next_ev:
        return None
    short_name = (next_ev.get("name") or "Занятие")[:10]
    teacher_name = next_ev.get("teacher_name") or ""
    teacher_short = teacher_name.split()[0] if teacher_name.strip() else ""
    label = (
        f"\U0001f501 {_format_date(next_ev.get('start_date'))} "
        f"{_format_time(next_ev.get('start_time'))} {short_name}"
    )
    if teacher_short:
        label += f" {teacher_short}"
    return InlineKeyboardButton(
        label, callback_data=f"book_event_{next_ev['em_event_id']}"
    )


async def _render_registration_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    events: list[dict],
    title: str,
    user_id: Optional[int],
):
    """Рендер экрана «Регистрация на занятие»: сетка занятий в 2 столбца + корзина."""
    query = update.callback_query
    context.user_data["reg_events"] = events
    context.user_data["reg_title"] = title
    context.user_data["last_screen"] = "reg_menu"

    lines = [title, ""]
    if not events:
        lines.append("Пока нет занятий в ближайшие 24 часа.")

    keyboard = []

    # Умная кнопка «Записаться опять» (если есть история и следующее занятие)
    smart_btn = _smart_reregister_button(context, user_id) if user_id else None
    if smart_btn:
        keyboard.append([smart_btn])

    # Сетка в два столбца: Зал 1 слева, Зал 2 справа (по названию зала)
    hall1 = []
    hall2 = []
    for ev in events:
        loc = ev.get("location_name") or ""
        if "Зал 2" in loc:
            hall2.append(ev)
        else:
            hall1.append(ev)
    hall1.sort(key=lambda e: e.get("start_time") or "")
    hall2.sort(key=lambda e: e.get("start_time") or "")

    # Заголовки залов
    keyboard.append(
        [
            InlineKeyboardButton("\U0001f3e0 Зал 1", callback_data="noop"),
            InlineKeyboardButton("\U0001f3e1 Зал 2", callback_data="noop"),
        ]
    )

    # Кнопки занятий с учётом статусов (✅, 🛒, 🔒, 🚫, ➕)
    for ev1, ev2 in zip_longest(hall1, hall2):
        row = []
        if ev1:
            label, cb = _event_button_state(context, user_id, ev1)
            row.append(InlineKeyboardButton(label, callback_data=cb))
        else:
            row.append(InlineKeyboardButton(" ", callback_data="noop"))
        if ev2:
            label, cb = _event_button_state(context, user_id, ev2)
            row.append(InlineKeyboardButton(label, callback_data=cb))
        else:
            row.append(InlineKeyboardButton(" ", callback_data="noop"))
        keyboard.append(row)

    cart = context.user_data.get("cart") or {}
    if cart:
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"\U0001f6d2 Записаться ({len(cart)})", callback_data="cart_checkout"
                )
            ]
        )
    keyboard.append(
        [InlineKeyboardButton("\U0001f519 Назад", callback_data="my_subscription")]
    )
    await _safe_edit(query, "\n".join(lines), InlineKeyboardMarkup(keyboard))


async def show_registration_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Экран «Регистрация на занятие»: занятия на ближайшие 24 часа."""
    query = update.callback_query
    await safe_answer(query)
    user = User.get_by_telegram_id(update.effective_user.id)
    user_id = user["id"] if user else None
    events = EventCache.get_next_24h()
    await _render_registration_menu(
        update,
        context,
        events,
        "\U0001f4c5 Доступные занятия на ближайшие 24 часа:",
        user_id,
    )


async def _rerender_after_cart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Перерисовывает экран, с которого было добавлено/убрано занятие в корзину."""
    if context.user_data.get("last_screen") == "reg_menu":
        events = context.user_data.get("reg_events") or EventCache.get_next_24h()
        title = context.user_data.get("reg_title") or (
            "\U0001f4c5 Доступные занятия на ближайшие 24 часа:"
        )
        user = User.get_by_telegram_id(update.effective_user.id)
        user_id = user["id"] if user else None
        await _render_registration_menu(update, context, events, title, user_id)
    else:
        ctx = context.user_data.get("schedule_ctx") or {}
        await show_schedule_day(update, context, ctx.get("date_str"), ctx.get("tag_slug"))


async def cart_add(update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: int):
    """Добавить занятие в корзину записи."""
    query = update.callback_query
    ev = EventCache.get_by_em_event(event_id)
    if not ev:
        await safe_answer(query, "Занятие не найдено", show_alert=True)
        return
    await safe_answer(query)
    cart = context.user_data.setdefault("cart", {})
    cart[event_id] = {
        "name": ev["name"],
        "start_date": ev["start_date"],
        "start_time": ev["start_time"],
    }
    await _rerender_after_cart(update, context)


async def cart_remove(update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: int):
    """Убрать занятие из корзины записи."""
    query = update.callback_query
    await safe_answer(query)
    cart = context.user_data.get("cart") or {}
    cart.pop(event_id, None)
    context.user_data["cart"] = cart
    await _rerender_after_cart(update, context)


async def cart_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Оформление корзины записи: проверки 24ч/2ч, часы, списание, создание записей."""
    query = update.callback_query
    await safe_answer(query)

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    if not user:
        await _safe_edit(query, "Ошибка загрузки. Нажмите /start.")
        return

    cart = context.user_data.get("cart") or {}
    if not cart:
        await _safe_edit(query, "\U0001f6d2 Корзина пуста.")
        return

    # Проверяем каждое занятие: окно 2–24 часа, не записан ли уже
    valid = {}
    skipped = []
    for event_id in list(cart.keys()):
        ev = EventCache.get_by_em_event(event_id)
        hours_until = _hours_until_event(ev)
        if not ev or hours_until is None:
            skipped.append(f"Событие #{event_id} — недоступно")
            cart.pop(event_id, None)
            continue
        if hours_until < 2:
            skipped.append(f"{ev['name']} — регистрация закрыта")
            cart.pop(event_id, None)
            continue
        if hours_until > 24:
            skipped.append(f"{ev['name']} — регистрация откроется за 24 часа")
            cart.pop(event_id, None)
            continue
        if Booking.get_by_user_and_event(user["id"], event_id):
            skipped.append(f"{ev['name']} — вы уже записаны")
            cart.pop(event_id, None)
            continue
        valid[event_id] = ev

    if not valid:
        text = "Ничего не записано."
        if skipped:
            text += "\n\n" + "\n".join(f"• {s}" for s in skipped)
        keyboard = [
            [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # Активный абонемент
    sub = Subscription.get_active_for_user(user["id"])
    if not sub:
        text = "\u26a0\ufe0f Нет активного абонемента."
        keyboard = [
            [
                InlineKeyboardButton(
                    "\U0001f6cd\ufe0f Купить абонемент", callback_data="prices"
                )
            ],
            [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # Суммарные часы
    total = sum(_event_duration(ev) for ev in valid.values())
    hours_left = sub.get("hours_left")
    if hours_left is not None and float(hours_left) < total:
        text = (
            f"\u26a0\ufe0f Недостаточно часов на абонементе.\n"
            f"Нужно: {total:g} ч., остаток: {float(hours_left):g} ч."
        )
        keyboard = [
            [
                InlineKeyboardButton(
                    "\U0001f6cd\ufe0f Купить абонемент", callback_data="prices"
                )
            ],
            [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    # Списываем часы
    if not Subscription.deduct_hours(sub["id"], total):
        await _safe_edit(query, "\u26a0\ufe0f Не удалось списать часы. Попробуйте позже.")
        return

    # Создаём записи (отменённые/прошедшие — восстанавливаем из-за UNIQUE-индекса)
    booked = []
    for event_id, ev in valid.items():
        duration = _event_duration(ev)
        prev = Booking.get_any_by_user_and_event(user["id"], event_id)
        if prev:
            Booking.update(
                prev["id"],
                status="registered",
                hours_charged=duration,
                event_date=ev["start_date"],
                event_time=ev["start_time"],
                refunded=0,
                cancelled_at=None,
            )
        else:
            Booking.create(
                user_id=user["id"],
                em_event_id=event_id,
                status="registered",
                hours_charged=duration,
                event_date=ev["start_date"],
                event_time=ev["start_time"],
            )
        booked.append(ev)

    context.user_data["cart"] = {}

    # Отчёт
    if hours_left is None:
        remaining_str = "безлимит"
    else:
        remaining_str = f"{float(hours_left) - total:g} ч."
    lines = ["\u2705 Вы записаны:"]
    for ev in booked:
        lines.append(
            f"• {_format_time(ev['start_time'])} {ev['name']} "
            f"({_format_date(ev['start_date'])})"
        )
    lines.append(f"Списано {total:g} ч. Остаток: {remaining_str}.")
    if skipped:
        lines.append("")
        lines.append("Не записано:")
        lines.extend(f"• {s}" for s in skipped)
    text = "\n".join(lines)
    keyboard = [
        [InlineKeyboardButton("\U0001f519 К расписанию", callback_data="schedule")],
    ]
    await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))

    # Уведомления админу и преподавателям
    for ev in booked:
        await _notify_booking(context, user, ev)


async def _cancel_booking(
    context: ContextTypes.DEFAULT_TYPE, user: dict, booking: dict
) -> bool:
    """
    Отменяет запись: возврат часов, статус 'cancelled', refunded=1, AuditLog,
    уведомления админу и преподавателю. Возвращает False, если отмена невозможна
    (менее 2 часов до занятия).
    """
    hours_until = _hours_until_event(booking)
    if hours_until is not None and hours_until < 2:
        return False

    hours_charged = booking.get("hours_charged")
    if hours_charged:
        sub = Subscription.get_active_for_user(user["id"])
        if sub:
            Subscription.refund_hours(sub["id"], float(hours_charged))

    Booking.update(
        booking["id"],
        status="cancelled",
        cancelled_at=datetime.now(),
        refunded=1,
    )

    try:
        AuditLog.create(
            user_id=user["id"],
            action="cancel_booking",
            table_name="bookings",
            record_id=booking["id"],
            new_value=json.dumps(
                {
                    "em_event_id": booking["em_event_id"],
                    "status": "cancelled",
                    "refunded": 1,
                    "hours_charged": float(hours_charged) if hours_charged else None,
                },
                ensure_ascii=False,
            ),
        )
    except Exception as e:
        logger.error("Не удалось записать audit_log: %s", e)

    ev = EventCache.get_by_em_event(booking["em_event_id"])
    event_name = ev["name"] if ev else f"Событие #{booking['em_event_id']}"
    client_name = (
        user.get("full_name") or user.get("username") or f"ID {user.get('telegram_id')}"
    )
    date_str = _format_date(booking.get("event_date"))
    time_str = _format_time(booking.get("event_time"))

    admin_msg = (
        f"\u274c Клиент {client_name} отменил запись на {event_name} "
        f"({date_str} {time_str}). Часы возвращены."
    )
    await notify_admin(context, admin_msg)

    teacher_id = ev.get("teacher_id") if ev else None
    if teacher_id:
        teacher = User.get_by_id(teacher_id)
        teacher_tg = teacher.get("telegram_id") if teacher else None
        if teacher_tg:
            teacher_msg = (
                f"\u274c Клиент {client_name} отменил запись к вам на {event_name} "
                f"({date_str} {time_str})."
            )
            try:
                await context.bot.send_message(chat_id=teacher_tg, text=teacher_msg)
            except Exception as e:
                logger.error(
                    "Не удалось уведомить преподавателя %s: %s", teacher_id, e
                )
    return True


async def show_my_bookings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Экран «Мои записи»: активные записи + корзина отмены."""
    query = update.callback_query
    await safe_answer(query)

    user = User.get_by_telegram_id(update.effective_user.id)
    if not user:
        await _safe_edit(query, "Ошибка загрузки. Нажмите /start.")
        return

    bookings = Booking.get_active_for_user(user["id"])
    cancel_cart = context.user_data.get("cancel_cart") or {}

    lines = ["\U0001f4dd Мои записи", ""]
    if not bookings:
        lines.append("У вас нет активных записей.")
    keyboard = []
    for b in bookings:
        name = b.get("event_name") or f"Событие #{b['em_event_id']}"
        time_str = _format_time(b.get("event_time"))
        date_str = _format_date(b.get("event_date"))
        hours_until = _hours_until_event(b)
        if hours_until is not None and hours_until < 2:
            lines.append(f"• {time_str} {name} ({date_str}) — отмена недоступна")
            continue
        lines.append(f"• {time_str} {name} ({date_str})")
        short_name = name[:10]
        if b["id"] in cancel_cart:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        f"\u2705 {time_str} {short_name}",
                        callback_data=f"cart_cancel_remove_{b['id']}",
                    )
                ]
            )
        else:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        f"\u2796 {time_str} {short_name}",
                        callback_data=f"cart_cancel_add_{b['id']}",
                    )
                ]
            )
        # Самостоятельная отметка — только для занятия сегодня в окне [start-15мин, start+2ч]
        if _can_self_checkin(b):
            keyboard.append(
                [
                    InlineKeyboardButton(
                        f"\u2705 Отметиться {time_str} {short_name}",
                        callback_data=f"visit_self_{b['em_event_id']}",
                    )
                ]
            )

    if cancel_cart:
        keyboard.append(
            [
                InlineKeyboardButton(
                    f"\u274c Отменить выбранные ({len(cancel_cart)})",
                    callback_data="cart_cancel_checkout",
                )
            ]
        )
    keyboard.append(
        [InlineKeyboardButton("\U0001f519 Назад", callback_data="my_subscription")]
    )
    await _safe_edit(query, "\n".join(lines), InlineKeyboardMarkup(keyboard))


async def visit_self(update: Update, context: ContextTypes.DEFAULT_TYPE, em_event_id: int):
    """Самостоятельная отметка посещения учеником (method='self')."""
    query = update.callback_query
    user = User.get_by_telegram_id(update.effective_user.id)
    if not user:
        await safe_answer(query, "Ошибка загрузки. Нажмите /start.", show_alert=True)
        return

    result = await mark_visit(
        user["id"], em_event_id, marked_by=user["id"], method="self"
    )
    if result["status"] == "ok":
        if result.get("hours_left_after") is not None:
            text = f"\u2705 Отмечено. Осталось {result['hours_left_after']:g} ч."
        else:
            text = "\u2705 Отмечено. Нет активного абонемента — обратитесь к преподавателю."
        await safe_answer(query, text, show_alert=True)
    elif result["status"] == "already":
        await safe_answer(query, "Вы уже отмечены на это занятие.", show_alert=True)
    elif result["status"] == "need_booking":
        await safe_answer(query, "Нет записи на это занятие.", show_alert=True)
    else:
        await safe_answer(query, result.get("message", "Ошибка"), show_alert=True)

    await show_my_bookings(update, context)


async def cart_cancel_add(
    update: Update, context: ContextTypes.DEFAULT_TYPE, booking_id: int
):
    """Добавить запись в корзину отмены."""
    query = update.callback_query
    booking = Booking.get_by_id(booking_id)
    if not booking:
        await safe_answer(query, "Запись не найдена", show_alert=True)
        return
    hours_until = _hours_until_event(booking)
    if hours_until is not None and hours_until < 2:
        await safe_answer(
            query,
            "Отмена невозможна (менее 2 часов до занятия)",
            show_alert=True,
        )
        return
    await safe_answer(query)
    cancel_cart = context.user_data.setdefault("cancel_cart", {})
    cancel_cart[booking_id] = booking
    await show_my_bookings(update, context)


async def cart_cancel_remove(
    update: Update, context: ContextTypes.DEFAULT_TYPE, booking_id: int
):
    """Убрать запись из корзины отмены."""
    query = update.callback_query
    await safe_answer(query)
    cancel_cart = context.user_data.get("cancel_cart") or {}
    cancel_cart.pop(booking_id, None)
    context.user_data["cancel_cart"] = cancel_cart
    await show_my_bookings(update, context)


async def cart_cancel_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отмена выбранных записей: проверка > 2 часов, возврат часов."""
    query = update.callback_query
    await safe_answer(query)

    user = User.get_by_telegram_id(update.effective_user.id)
    if not user:
        await _safe_edit(query, "Ошибка загрузки. Нажмите /start.")
        return

    cancel_cart = context.user_data.get("cancel_cart") or {}
    if not cancel_cart:
        await _safe_edit(query, "Ничего не выбрано для отмены.")
        return

    cancelled = []
    blocked = []
    for booking_id in list(cancel_cart.keys()):
        booking = Booking.get_by_id(booking_id)
        if (
            not booking
            or booking["user_id"] != user["id"]
            or booking["status"] != "registered"
        ):
            blocked.append(f"Запись #{booking_id} — уже недоступна")
            continue
        if not await _cancel_booking(context, user, booking):
            name = booking.get("event_name") or f"Событие #{booking['em_event_id']}"
            blocked.append(f"{name} — менее 2 часов до занятия")
            continue
        cancelled.append(booking)

    context.user_data["cancel_cart"] = {}

    lines = []
    if cancelled:
        lines.append("\u2705 Отменено:")
        for b in cancelled:
            name = b.get("event_name") or f"Событие #{b['em_event_id']}"
            lines.append(
                f"• {_format_time(b.get('event_time'))} {name} — часы возвращены"
            )
    if blocked:
        lines.append("")
        lines.append("\u26a0\ufe0f Не отменено:")
        lines.extend(f"• {s}" for s in blocked)
    text = "\n".join(lines) if lines else "Ничего не отменено."
    await _safe_edit(query, text)
    await show_my_bookings(update, context)


async def sub_cancel_active(
    update: Update, context: ContextTypes.DEFAULT_TYPE, booking_id: int
):
    """Отмена регистрации: только более чем за 2 часа до занятия (возврат часов)."""
    query = update.callback_query

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    if not user:
        await safe_answer(query)
        await _safe_edit(query, "Ошибка загрузки. Нажмите /start.")
        return

    booking = Booking.get_by_id(booking_id)
    if not booking or booking["user_id"] != user["id"]:
        await safe_answer(query)
        await _safe_edit(query, "\u26a0\ufe0f Запись не найдена.")
        return
    if booking["status"] != "registered":
        await safe_answer(query)
        await _safe_edit(query, "\u26a0\ufe0f Эта запись уже отменена.")
        return

    # Отмена возможна только более чем за 2 часа до занятия
    hours_until = _hours_until_event(booking)
    if hours_until is not None and hours_until < 2:
        await safe_answer(
            query,
            "Отмена невозможна (менее 2 часов до занятия). Свяжитесь с админом.",
            show_alert=True,
        )
        return

    await safe_answer(query)
    if await _cancel_booking(context, user, booking):
        await _safe_edit(
            query, "\u2705 Регистрация отменена. Часы возвращены на абонемент."
        )
    # Обновляем экран абонемента
    await show_my_subscription(update, context)


async def send_reminders_24h(bot):
    """
    Напоминания о занятиях за ~24 часа (запускается ежечасно из JobQueue).
    Находит записи, до начала которых от 23.5 до 24.5 часов, и пишет клиенту.
    """
    now = datetime.now()
    with get_connection() as conn:
        # DictCursor настроен глобально в db/connection.py
        with conn.cursor() as cur:
            cur.execute(
                """SELECT b.id, b.user_id, b.em_event_id, b.event_date, b.event_time,
                          e.name AS event_name, u.telegram_id
                   FROM bookings b
                   JOIN users u ON u.id = b.user_id
                   LEFT JOIN events_cache e ON e.em_event_id = b.em_event_id
                   WHERE b.status = 'registered'
                     AND b.event_date IS NOT NULL
                     AND b.event_time IS NOT NULL
                     AND TIMESTAMP(b.event_date, b.event_time)
                         BETWEEN NOW() - INTERVAL 2 HOUR AND NOW() + INTERVAL 48 HOUR""",
            )
            rows = cur.fetchall()

    sent = 0
    for row in rows:
        # Точная фильтрация через datetime (не строки)
        hours_until = _hours_until_event(row)
        if hours_until is None or not (23.5 <= hours_until <= 24.5):
            continue
        telegram_id = row.get("telegram_id")
        if not telegram_id:
            continue
        event_name = row.get("event_name") or f"Событие #{row['em_event_id']}"
        time_str = _format_time(row.get("event_time"))
        text = (
            f"\U0001f514 Напоминаем: завтра в {time_str} у вас {event_name}. "
            "Если не сможете прийти, отмените запись заранее."
        )
        try:
            await bot.send_message(chat_id=telegram_id, text=text)
            sent += 1
        except Exception as e:
            logger.error("Не удалось отправить напоминание %s: %s", telegram_id, e)
    logger.info("Напоминания за 24 часа: отправлено %d", sent)
    return sent


async def show_subscription_history(
    update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 1
):
    """Объединённая история: покупки, заморозки, посещения (с пагинацией)."""
    query = update.callback_query
    await safe_answer(query)

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    if not user:
        await query.edit_message_text("Ошибка загрузки. Нажмите /start.")
        return

    items = User.get_history(user["id"], limit=500)

    # Пагинация по 20 записей
    HISTORY_PER_PAGE = 20
    total_pages = max(1, math.ceil(len(items) / HISTORY_PER_PAGE))
    page = max(1, min(page, total_pages))
    page_items = items[(page - 1) * HISTORY_PER_PAGE : page * HISTORY_PER_PAGE]

    if not items:
        text = "\U0001f4c5 История\n\nПока нет записей."
    else:
        lines = [f"\U0001f4c5 История (стр. {page} из {total_pages})", ""]
        for item in page_items:
            date_str = _format_date(item.get("date"))
            item_type = item.get("type")

            if item_type == "purchase":
                type_name = item.get("type_name") or "Абонемент"
                hours = item.get("hours")
                hours_str = f"{hours}ч" if hours is not None else "безлимит"
                lines.append(
                    f"\U0001f4e6 {date_str} · Куплен абонемент \"{type_name}\" ({hours_str})"
                )
            elif item_type == "freeze":
                reason = item.get("reason") or "—"
                days = item.get("days")
                days_str = f"{days} дней" if days is not None else "—"
                lines.append(
                    f"\U0001f9ca {date_str} · Заморозка: {reason} ({days_str})"
                )
            elif item_type == "audit":
                # Действия администратора (audit_log): например, изменение срока
                line = f"\U0001f6e0\ufe0f {date_str} · Действие администратора"
                try:
                    payload = json.loads(item.get("new_value") or "{}")
                except (ValueError, TypeError):
                    payload = {}
                delta = payload.get("delta")
                if isinstance(delta, (int, float)):
                    line = (
                        f"\U0001f6e0\ufe0f {date_str} · Админ изменил срок "
                        f"({delta:+g} {_plural_days(int(delta))})"
                    )
                lines.append(line)
            elif item_type == "payment":
                # Оплата из payments (только status='paid')
                amount = item.get("amount")
                method = PAYMENT_METHOD_LABELS.get(item.get("method"), item.get("method") or "—")
                type_name = item.get("type_name") or "Абонемент"
                amount_str = f"{amount} BYN" if amount is not None else "—"
                lines.append(
                    f"\U0001f4b3 {date_str} · Оплата: {amount_str} ({method}) · {type_name}"
                )
            elif item_type == "booking":
                # Записи на занятия: регистрации и отмены
                booking_status = (item.get("status") or "").lower()
                event_name = item.get("event_name") or f"Событие #{item.get('em_event_id')}"
                if booking_status == "registered":
                    lines.append(f"\U0001f4dd {date_str} · Запись на {event_name}")
                else:
                    # cancelled / late_cancel
                    lines.append(f"\u274c {date_str} · Отмена записи на {event_name}")
            else:
                # — visit —
                visit_status = (item.get("status") or "").lower()
                em_event_id = item.get("em_event_id")
                # em_event_id == 0 — ручная отметка админом (без события из EM)
                manual = not em_event_id
                hours = item.get("hours")
                hours_str = f"{hours}ч" if hours is not None else "—"

                if visit_status in ("present", "attended", "registered"):
                    icon = "\u2705"
                    if manual:
                        line = f"{date_str} · \u270d\ufe0f Ручное списание · {hours_str}"
                    else:
                        event_name = item.get("event_name") or f"Событие #{em_event_id}"
                        line = f"{date_str} · {event_name} · {hours_str}"
                elif manual:
                    # Ручная отметка с пропуском
                    icon = "\u26a0\ufe0f"
                    line = f"{date_str} · \u270d\ufe0f Ручной пропуск"
                elif visit_status == "cancelled":
                    icon = "\u274c"
                    event_name = item.get("event_name") or f"Событие #{em_event_id}"
                    line = f"{date_str} · {event_name} · отменено"
                else:
                    # absent / no_show / late_cancel / skipped
                    icon = "\u26a0\ufe0f"
                    event_name = item.get("event_name") or f"Событие #{em_event_id}"
                    line = f"{date_str} · {event_name} · пропуск"
                lines.append(f"{icon} {line}")
        text = "\n".join(lines)

    keyboard = []
    # Пагинация
    nav = []
    if page > 1:
        nav.append(
            InlineKeyboardButton(
                "\u2b05\ufe0f", callback_data=f"sub_history_page_{page - 1}"
            )
        )
    nav.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data="noop"))
    if page < total_pages:
        nav.append(
            InlineKeyboardButton(
                "\u27a1\ufe0f", callback_data=f"sub_history_page_{page + 1}"
            )
        )
    keyboard.append(nav)
    keyboard.append(
        [InlineKeyboardButton("\U0001f519 Назад", callback_data="my_subscription")]
    )
    await _safe_edit(update, text, InlineKeyboardMarkup(keyboard))


async def show_sub_freeze_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отмена активной заморозки клиентом: дни возвращаются к сроку абонемента."""
    query = update.callback_query
    await safe_answer(query)

    user, sub = _get_user_and_active_sub(update)
    if not user or not sub:
        await query.edit_message_text("\u26a0\ufe0f Активный абонемент не найден.")
        return

    freeze = Freeze.get_active_for_subscription(sub["id"])
    if not freeze:
        text = "У вас нет активной заморозки."
    else:
        # Завершаем заморозку: фактические дни возвращаются к сроку,
        # счётчик использованных заморозок сбрасывается
        Freeze.complete_and_revert(freeze["id"], date.today())
        logger.info(
            "Пользователь %s отменил заморозку %s (дни возвращены к сроку)",
            user["id"],
            freeze["id"],
        )
        text = "\u274c Заморозка отменена. Дни возвращены к сроку абонемента."

    keyboard = [
        [InlineKeyboardButton("\U0001f519 В меню", callback_data="my_subscription")]
    ]
    await _safe_edit(update, text, InlineKeyboardMarkup(keyboard))


async def show_sub_buy_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Подменю «Купить абонемент»: способы покупки."""
    query = update.callback_query
    await safe_answer(query)

    text = "\U0001f6d2 Купить абонемент\n\nВыберите способ покупки:"
    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f3e2 Заявка на покупку в студии", callback_data="sub_buy_offline"
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f4b3 Оплатить онлайн", callback_data="sub_buy_online_stub"
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f4f1 Покупка по ЕРИП", callback_data="sub_buy_online"
            )
        ],
        [InlineKeyboardButton("\U0001f4d6 Правила пользования", url=RULES_URL)],
        [InlineKeyboardButton("\U0001f519 В меню", callback_data="my_subscription")],
    ]
    await _safe_edit(update, text, InlineKeyboardMarkup(keyboard))


async def show_sub_buy_online_stub(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Оплата онлайн — заглушка (интеграция позже)."""
    query = update.callback_query
    await safe_answer(
        query, "Оплата онлайн скоро будет доступна", show_alert=True
    )


async def show_sub_buy_offline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Заявка на покупку (или продление) абонемента в студии."""
    query = update.callback_query
    await safe_answer(query)

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)

    # Определяем: продление текущего абонемента или покупка нового
    purchase_text = "Новый абонемент"
    if user:
        sub = Subscription.get_active_for_user(user["id"])
        if sub:
            sub_type = (
                SubscriptionType.get_by_id(sub["type_id"])
                if sub.get("type_id")
                else None
            )
            purchase_text = (
                f"Продление: {sub_type['name'] if sub_type else 'текущий абонемент'}"
            )

    # Уведомление администратору
    if user:
        admin_msg = (
            "\U0001f3e2 Заявка на покупку абонемента\n\n"
            f"Клиент: {user.get('full_name') or '—'} (ID {telegram_id})\n"
            f"Телефон: {user.get('phone') or '—'}\n"
            f"Абонемент: {purchase_text}\n\n"
            "Свяжитесь для оформления (нал/безнал)."
        )
        await notify_admin(context, admin_msg)
        logger.info("Заявка на покупку абонемента от пользователя %s", user["id"])

    text = (
        "\u2705 Заявка отправлена.\n\n"
        "Администратор свяжется с вами для оформления "
        "и уточнения оплаты."
    )
    keyboard = [[InlineKeyboardButton("\U0001f519 В меню", callback_data="back_to_main")]]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def show_sub_buy_online(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Онлайн-оплата через ЕРИП — заглушка (интеграция позже)."""
    query = update.callback_query
    await safe_answer(query)

    text = (
        "\U0001f6d2 Онлайн-оплата временно недоступна.\n\n"
        "Скоро добавим оплату через ЕРИП. А пока — "
        "оформите покупку в студии."
    )
    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f3e2 Заявка в студии", callback_data="sub_buy_offline"
            )
        ],
        [InlineKeyboardButton("\U0001f519 В меню", callback_data="sub_buy_menu")],
    ]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


# ----------------------------------------------------------------------
# Редактирование профиля (ConversationHandler)
# ----------------------------------------------------------------------
async def profile_edit_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Шаг 1 — показываем текущие данные, просим новое ФИО."""
    query = update.callback_query
    await safe_answer(query)

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    if not user:
        await query.edit_message_text("Ошибка. Нажмите /start.")
        return ConversationHandler.END

    context.user_data["profile_edit_user_id"] = user["id"]
    context.user_data["profile_edit_old"] = {
        "full_name": user.get("full_name") or "",
        "phone": user.get("phone") or "",
    }

    text = (
        "\u270f\ufe0f Изменение данных\n\n"
        f"Текущее ФИО: {user.get('full_name') or 'не указано'}\n"
        f"Текущий телефон: {user.get('phone') or 'не указан'}\n\n"
        "Введите новое ФИО (или «-» чтобы оставить):"
    )
    keyboard = [[InlineKeyboardButton("\U0001f519 Отмена", callback_data="profile_cancel")]]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))
    return PROFILE_FULL_NAME


async def profile_edit_full_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Шаг 2 — сохраняем ФИО, запрашиваем телефон."""
    new_name = update.message.text.strip()

    if new_name != "-":
        if len(new_name) < 3:
            await update.message.reply_text(
                "\u26a0\ufe0f ФИО должно содержать минимум 3 символа. "
                "Попробуйте ещё раз (или «-» чтобы оставить текущее):"
            )
            return PROFILE_FULL_NAME
        context.user_data["profile_edit_new_name"] = new_name
    else:
        context.user_data["profile_edit_new_name"] = None

    await update.message.reply_text(
        "Введите новый телефон (или «-» чтобы оставить без изменений):"
    )
    return PROFILE_PHONE


async def profile_edit_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Шаг 3 — валидация телефона, сохранение, уведомление админу."""
    new_phone = update.message.text.strip()

    if new_phone != "-":
        digits = re.sub(r"\D", "", new_phone)
        if len(digits) < 7:
            await update.message.reply_text(
                "\u26a0\ufe0f В телефоне должно быть минимум 7 цифр "
                "(можно с + и пробелами). Попробуйте ещё раз "
                "(или «-» чтобы оставить текущий):"
            )
            return PROFILE_PHONE
        context.user_data["profile_edit_new_phone"] = new_phone
    else:
        context.user_data["profile_edit_new_phone"] = None

    user_id = context.user_data.get("profile_edit_user_id")
    old = context.user_data.get("profile_edit_old", {})
    old_name = old.get("full_name") or ""
    old_phone = old.get("phone") or ""

    # «-» означает «оставить текущее значение»
    new_name = context.user_data.get("profile_edit_new_name") or old_name
    new_phone_val = context.user_data.get("profile_edit_new_phone") or old_phone

    User.update_contacts(user_id, new_name, new_phone_val)
    logger.info(
        "Пользователь %s обновил профиль: %s -> %s, %s -> %s",
        user_id,
        old_name,
        new_name,
        old_phone,
        new_phone_val,
    )

    # Уведомление админу о смене данных
    telegram_id = update.effective_user.id
    admin_msg = (
        "\u270f\ufe0f Смена данных профиля\n\n"
        f"Клиент: {old_name or '—'} (ID {telegram_id})\n"
        f"Было: {old_name or '—'}, {old_phone or '—'}\n"
        f"Стало: {new_name or '—'}, {new_phone_val or '—'}"
    )
    await notify_admin(context, admin_msg)

    await update.message.reply_text("\u2705 Данные обновлены.")
    # Возвращаем экран профиля
    await show_profile(update, context)
    return ConversationHandler.END


async def profile_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отмена редактирования профиля (кнопка profile_cancel или /cancel)."""
    # Очищаем временные данные диалога
    for key in list(context.user_data):
        if key.startswith("profile_edit_"):
            context.user_data.pop(key, None)

    if update.callback_query:
        await safe_answer(update.callback_query)
        await update.callback_query.edit_message_text(
            "\u270f\ufe0f Изменение данных отменено."
        )
    else:
        await update.message.reply_text("\u270f\ufe0f Изменение данных отменено.")

    # Показываем профиль (или меню, если нет пользователя)
    user = User.get_by_telegram_id(update.effective_user.id)
    if user:
        await show_profile(update, context)
    else:
        await show_info_menu(update, context)
    return ConversationHandler.END


# ----------------------------------------------------------------------
# Подменю "Направления"
# ----------------------------------------------------------------------
async def show_directions_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показывает подменю со всеми направлениями."""
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [InlineKeyboardButton("\U0001f525 Трайбл фьюжн", callback_data="tribal_info")],
        [InlineKeyboardButton("\U0001fa70 Восточный танец", callback_data="oriental_info")],
        [InlineKeyboardButton("\U0001f9d8 Йога", callback_data="yoga_info")],
        [InlineKeyboardButton("\U0001f483 Бачата (для пар)", callback_data="bachata_info")],
        [InlineKeyboardButton("\U0001f33f Цигун", callback_data="qigong_info")],
        [InlineKeyboardButton("\U0001f1ee\U0001f1f3 Индийский танец", callback_data="indian_info")],
        [InlineKeyboardButton("🇮🇳 Индийский танец", callback_data="indian_info")],
        [InlineKeyboardButton("🏛️ Исторический танец", callback_data="historical_info")],
        [InlineKeyboardButton("🧘 Пилатес", callback_data="pilates_info")],
        [InlineKeyboardButton("🔙 Назад", callback_data="back_to_main")],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_text(
        "🧭 Направления студии Soul:\n\nВыберите направление, чтобы узнать подробнее:",
        reply_markup=reply_markup,
    )


# ----------------------------------------------------------------------
# Описания направлений
# ----------------------------------------------------------------------
async def show_tribal_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f4c5 Ближайшие 7 дней",
                callback_data="direction_schedule_tribal",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад к направлениям", callback_data="directions"
            )
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "\U0001f525 Трайбл фьюжн (Tribal Fusion)\n\n"
        "Новый виток развития восточного танца. Это медитативность, "
        "поиск себя и искусное владение телом. Техника сочетает элементы "
        "восточного, испанского, индийского и других танцев, предоставляя "
        "большую свободу для самовыражения.\n\n"
        "Подробнее: http://soul.by/index.php/tribal/"
    )
    await query.edit_message_text(text, reply_markup=reply_markup)


async def show_oriental_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f4c5 Ближайшие 7 дней",
                callback_data="direction_schedule_oriental",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад к направлениям", callback_data="directions"
            )
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "\U0001fa70 Восточный танец (Беллиданс)\n\n"
        "Древнейшая танцевальная техника, которая помогает раскрыть "
        "женственность, мягкость и сексуальность. Учит находить баланс "
        "между напряжением и расслаблением, избавляет от последствий стресса.\n\n"
        "Подробнее: http://soul.by/index.php/vostocniy-tanec/"
    )
    await query.edit_message_text(text, reply_markup=reply_markup)


async def show_yoga_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f4c5 Ближайшие 7 дней",
                callback_data="direction_schedule_yoga",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад к направлениям", callback_data="directions"
            )
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "\U0001f9d8 Йога\n\n"
        "Практика, направленная на оздоровление организма, поиск его "
        "скрытых возможностей и создание правильного умственного и "
        "эмоционального настроя. В студии преподают хатха-йогу, "
        "адаптированную к нуждам современного человека.\n\n"
        "Подробнее: http://soul.by/index.php/yoga-minsk/"
    )
    await query.edit_message_text(text, reply_markup=reply_markup)


async def show_bachata_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f4c5 Ближайшие 7 дней",
                callback_data="direction_schedule_bachata",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад к направлениям", callback_data="directions"
            )
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "\U0001f483 Бачата (для пар)\n\n"
        "Бачата — это диалог тел, разговор без слов. В студии предлагают "
        "уникальный формат, где пары проходят весь путь обучения вместе, "
        "не меняя партнёров. Это идеальный способ укрепить отношения, "
        "раскрыть новый уровень доверия и гармонии, а также устроить "
        "необычное свидание. Обучение ведётся с нуля в комфортной и "
        "дружеской атмосфере.\n\n"
        "Подробнее: https://soul.by/bachata-minsk/"
    )
    await query.edit_message_text(text, reply_markup=reply_markup)


async def show_qigong_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f4c5 Ближайшие 7 дней",
                callback_data="direction_schedule_qigong",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад к направлениям", callback_data="directions"
            )
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "\U0001f33f Цигун\n\n"
        "\u00abЦи\u00bb — поток жизненной энергии, \u00abГун\u00bb — работа. Это система "
        "плавных, контролируемых движений, управления дыханием и вниманием, "
        "выросшая из китайской народной медицины. Занятия цигун наполняют "
        "энергией, дарят здоровье и долголетие, а также способствуют "
        "спокойствию ума и внутреннему равновесию.\n\n"
        "Подробнее: https://soul.by/cigun-minsk/"
    )
    await query.edit_message_text(text, reply_markup=reply_markup)


async def show_indian_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f4c5 Ближайшие 7 дней",
                callback_data="direction_schedule_indian",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад к направлениям", callback_data="directions"
            )
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "\U0001f1ee\U0001f1f3 Индийский танец\n\n"
        "Индийский танец — это не просто искусство, а духовная практика, "
        "воплощающая древнюю мудрость. Подобно йоге, он способен погрузить "
        "танцора в состояние транса, раскрывая внутреннюю сущность. "
        "В студии преподают как классический индийский танец, так и "
        "современный и яркий стиль \u00abБолливуд\u00bb, а также другие стили: "
        "Гарба, Дандия, Лавани и Бхангра.\n\n"
        "Подробнее: https://soul.by/indian-dance-minsk/"
    )
    await query.edit_message_text(text, reply_markup=reply_markup)


async def show_historical_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f4c5 Ближайшие 7 дней",
                callback_data="direction_schedule_historical",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад к направлениям", callback_data="directions"
            )
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "\U0001f3db\ufe0f Исторический танец\n\n"
        "Это прекрасная возможность погрузиться в миры любимых книг и "
        "фильмов, узнать много нового об истории и культуре, завести "
        "интересные знакомства. Значительную часть исторических танцев "
        "можно танцевать без особенной физической подготовки, ведь они "
        "были придуманы для того, чтобы совершенно обычные люди могли "
        "весело и интересно провести вечер. Вас ожидает: изучение схем "
        "танцев из исторических сборников, освоение нескольких видов "
        "вальса, участие в балах и пикниках, основы бального этикета.\n\n"
        "Подробнее: https://soul.by/historical-dance/"
    )
    await query.edit_message_text(text, reply_markup=reply_markup)


async def show_pilates_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton(
                "\U0001f4c5 Ближайшие 7 дней",
                callback_data="direction_schedule_pilates",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад к направлениям", callback_data="directions"
            )
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    text = (
        "\U0001f9d8 Пилатес\n\n"
        "Пилатес — это уникальная система физических упражнений, которая "
        "направлена на оздоровление организма и восстановление естественного "
        "положения тела в пространстве. Это одна из наиболее щадящих форм "
        "воздействия на организм, разработанная для реабилитации людей "
        "после травм позвоночника, поэтому она не имеет практически "
        "никаких противопоказаний. Пилатес доступен людям любого уровня "
        "подготовки. Занятия включают работу с основными принципами "
        "пилатеса: концентрация, мышечный контроль, правильное дыхание, "
        "плавность движений, а также проработку глубинных мышц, "
        "служащих \u00abкаркасом\u00bb для позвоночника.\n\n"
        "Подробнее: https://soul.by/pilates/"
    )
    await query.edit_message_text(text, reply_markup=reply_markup)


# ----------------------------------------------------------------------
# /start
# ----------------------------------------------------------------------
async def _start_registration_flow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Deep-link регистрация (reg_<source>): согласие → ФИО → телефон.
    Мини-поток вне ConversationHandler (в него нельзя войти из /start-сообщения),
    шаги ФИО/телефон переиспользуют book_full_name / book_phone.
    """
    context.user_data["booking_active"] = True
    context.user_data["reg_flow"] = "consent"

    text = (
        "\u270d\ufe0f Регистрация в студии Soul\n\n"
        "Перед регистрацией нам нужно ваше согласие на обработку "
        "персональных данных:\n\n"
        f"{CONSENT_TEXT}\n\n"
        'Нажмите "\u2705 Согласен", чтобы продолжить, '
        "или /cancel чтобы отменить."
    )
    keyboard = [
        [InlineKeyboardButton("\u2705 Согласен", callback_data="consent_agree")],
    ]
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /start — создаёт/возвращает пользователя и показывает меню
    в зависимости от статуса.

    Deep-link: /start reg_<source> (например, reg_studio, reg_t5, reg_instagram) —
    сохраняет источник в users.utm_source и сразу запускает регистрацию
    (согласие → ФИО → телефон), минуя главное меню.
    """
    tg_user = update.effective_user
    raw_arg = context.args[0] if context.args else None
    reg_source = None
    if raw_arg and raw_arg.startswith("reg_"):
        reg_source = raw_arg[4:]

    telegram_id = tg_user.id
    username = tg_user.username

    # Создаём или получаем пользователя
    user = User.create_or_get(telegram_id, username)

    # Обновляем активность
    User.update_activity(user["id"])

    # Автозавершение заморозки: если клиент вернулся во время/после неё —
    # фиксируем факт и продлеваем expires_at абонемента
    check_and_complete_freeze(user["id"])

    # Deep-link с источником: сохраняем utm_source и запускаем регистрацию
    if reg_source:
        User.set_utm_source(user["id"], reg_source)
        logger.info("Пользователь %s пришёл по deep-link reg_%s", user["id"], reg_source)
        await _start_registration_flow(update, context)
        return

    # --- Приветствие ---
    welcome = f"\U0001f44b Привет, {tg_user.first_name}!"
    if raw_arg == "bachata":
        welcome += "\n\nРады видеть вас на странице Бачаты! \U0001f483"
    else:
        welcome += "\n\nДобро пожаловать в нашу студию танцев и йоги! \U0001f9d8"

    # Меню по статусу
    if user["status"] == "new" or not user["consent_given"]:
        await show_info_menu(update, context, text=welcome)
    else:
        await show_menu_by_role(update, context, user, text=welcome)


# ----------------------------------------------------------------------
# /ask — вопрос к RAG-агенту
# ----------------------------------------------------------------------
async def ask_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /ask <вопрос> — возвращает ответ RAG-агента."""
    question = " ".join(context.args)

    if not question:
        await update.message.reply_text(
            "💡 Как задать вопрос:\n\n"
            "Просто напишите: /ask <ваш вопрос>\n\n"
            "Например:\n/ask что такое бачата?\n/ask сколько стоят абонементы?"
        )
        return

    # Ответ с индикатором "печатает..."
    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action="typing"
    )

    # RAG-агент: поиск по базе знаний + генерация ответа LLM
    answer = await asyncio.to_thread(ask, question, update.effective_user.id)
    await update.message.reply_text(answer)


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Если пользователь написал просто текст — тоже отвечаем через RAG."""
    # Deep-link регистрация (reg_): мини-диалог согласие → ФИО → телефон.
    # Шаги ФИО/телефон переиспользуют существующие book_full_name / book_phone.
    reg_flow = context.user_data.get("reg_flow")
    if reg_flow == "full_name":
        await book_full_name(update, context)
        context.user_data["reg_flow"] = "phone"
        return
    if reg_flow == "phone":
        await book_phone(update, context)
        context.user_data.pop("reg_flow", None)
        context.user_data["booking_active"] = False
        return

    # Игнорируем сообщения внутри диалога записи (их ловит ConversationHandler)
    if context.user_data.get("booking_active"):
        return

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id, action="typing"
    )

    answer = await asyncio.to_thread(ask, update.message.text, update.effective_user.id)
    await update.message.reply_text(answer)


# ----------------------------------------------------------------------
# /cancel — отмена любого диалога
# ----------------------------------------------------------------------
async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отменяет диалог и возвращает информационное меню."""
    context.user_data["booking_active"] = False
    context.user_data.pop("reg_flow", None)
    await show_info_menu(
        update, context, text="\u274c Регистрация отменена. Возвращаюсь в меню."
    )
    return ConversationHandler.END


# ----------------------------------------------------------------------
# ConversationHandler: запись на занятие
# ----------------------------------------------------------------------
async def book_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Шаг 1 регистрации — показать согласие на ПДн.
    """
    context.user_data["booking_active"] = True
    await safe_answer(update.callback_query)

    text = (
        "\u270d\ufe0f Регистрация в студии Soul\n\n"
        "Перед регистрацией нам нужно ваше согласие на обработку "
        "персональных данных:\n\n"
        f"{CONSENT_TEXT}\n\n"
        'Нажмите "\u2705 Согласен", чтобы продолжить, '
        "или /cancel чтобы отменить."
    )
    keyboard = [
        [InlineKeyboardButton("\u2705 Согласен", callback_data="consent_agree")],
    ]
    await update.callback_query.edit_message_text(
        text, reply_markup=InlineKeyboardMarkup(keyboard)
    )
    return CONSENT


async def book_consent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Обработчик согласия — после нажатия кнопки.
    Вызывается внутри ConversationHandler.
    """
    query = update.callback_query
    await safe_answer(query)

    telegram_id = update.effective_user.id
    user = User.get_by_telegram_id(telegram_id)
    if user:
        User.set_consent(user["id"], CONSENT_TEXT_VERSION)
        context.user_data["user_id"] = user["id"]

    await query.edit_message_text(
        "\u2705 Спасибо! Согласие зафиксировано.\n\n"
        "Шаг 1 из 2. Как вас зовут? (напишите имя и фамилию)\n\n"
        "Или нажмите /cancel чтобы отменить регистрацию."
    )
    return FULL_NAME


async def book_full_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Шаг 2 — сохраняем имя, запрашиваем телефон."""
    full_name = update.message.text.strip()
    if not full_name:
        await update.message.reply_text("Пожалуйста, напишите ваше имя.")
        return FULL_NAME

    context.user_data["full_name"] = full_name
    await update.message.reply_text(
        f"Отлично, {full_name}!\n\n"
        "Шаг 2 из 2. Укажите ваш номер телефона, чтобы мы могли с вами связаться:\n\n"
        "Или нажмите /cancel чтобы отменить регистрацию."
    )
    return PHONE


async def book_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Финал — сохраняем телефон, обновляем статус, уведомляем админа."""
    phone = update.message.text.strip()
    if not phone:
        await update.message.reply_text("Пожалуйста, напишите ваш номер телефона.")
        return PHONE

    full_name = context.user_data.get("full_name", "")
    telegram_id = update.effective_user.id

    # Получаем или создаём пользователя
    user = User.get_by_telegram_id(telegram_id)
    if not user:
        user = User.create_or_get(telegram_id, update.effective_user.username)

    user_id = user["id"]

    # Сохраняем контакты
    User.update_contacts(user_id, full_name, phone)
    # Меняем статус на active
    User.set_status(user_id, "active")
    # Если согласие ещё не дано — ставим (на случай, если bypass)
    if not user.get("consent_given"):
        User.set_consent(user_id, CONSENT_TEXT_VERSION)

    # Уведомление администратору
    if ADMIN_CHAT_ID:
        admin_message = (
            f"\U0001f389 Новый клиент зарегистрирован!\n\n"
            f"Имя: {full_name}\n"
            f"Телефон: {phone}\n"
            f"Telegram ID: {telegram_id}\n"
            f"Username: @{update.effective_user.username or '—'}"
        )
        try:
            await context.bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=admin_message,
            )
        except Exception as e:
            logging.error(f"Не удалось отправить уведомление админу: {e}")

    # Показываем подтверждение и меню ученика
    await update.message.reply_text(
        f"\u2705 Регистрация завершена!\n\n"
        f"Имя: {full_name}\n"
        f"Телефон: {phone}\n\n"
        "Добро пожаловать в студию Soul!"
    )
    context.user_data["booking_active"] = False
    # Перезагружаем пользователя из БД (там уже active)
    user = User.get_by_telegram_id(telegram_id)
    await show_menu_by_role(update, context, user)
    return ConversationHandler.END


# ----------------------------------------------------------------------
# Обработчик инлайн-кнопок (все, кроме book, который перехватывается
# ConversationHandler)
# ----------------------------------------------------------------------
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    data = query.data

    # Логируем все callback_data для отладки
    logger.info("Callback: %s", data)

    # --- Согласие на обработку ПДн ---
    if data == "consent_agree":
        tg_user = update.effective_user
        user = User.get_by_telegram_id(tg_user.id)
        if user:
            User.set_consent(user["id"], CONSENT_TEXT_VERSION)
            logger.info(
                "Пользователь %s дал согласие на ПДн (версия %s)",
                user["id"],
                CONSENT_TEXT_VERSION,
            )
            # Deep-link регистрация (reg_): продолжаем поток — запрашиваем ФИО
            if context.user_data.get("reg_flow") == "consent":
                context.user_data["reg_flow"] = "full_name"
                await query.edit_message_text(
                    "\u2705 Спасибо! Согласие зафиксировано.\n\n"
                    "Шаг 1 из 2. Как вас зовут? (напишите имя и фамилию)\n\n"
                    "Или нажмите /cancel чтобы отменить регистрацию."
                )
                return
            await show_menu_by_role(
                update,
                context,
                user,
                text="\u2705 Спасибо! Согласие зафиксировано. Выберите действие:",
            )
        else:
            await query.edit_message_text(
                "\u26a0\ufe0f Что-то пошло не так. Нажмите /start, чтобы продолжить."
            )
        return

    # --- Расписание: плоский показ на выбранный день ---
    if data == "schedule":
        await show_schedule_day(update, context, None)
        return

    # --- Расписание: переключение дня по schedule_day_YYYY-MM-DD[#tag] ---
    if data.startswith("schedule_day_"):
        raw = data[len("schedule_day_") :]
        if "#" in raw:
            date_str, tag_slug = raw.split("#", 1)
        else:
            date_str, tag_slug = raw, None
        await show_schedule_day(update, context, date_str, tag_slug)
        return

    # --- Расписание по направлению: direction_schedule_{direction_slug} ---
    if data.startswith("direction_schedule_"):
        direction_slug = data.replace("direction_schedule_", "")
        tag_slug = DIRECTION_TO_TAG.get(direction_slug)
        if not tag_slug:
            await query.edit_message_text(
                "Расписание по этому направлению пока недоступно."
            )
            return
        await show_schedule_day(update, context, None, tag_slug=tag_slug)
        return

    # --- Запись на событие ---
    if data.startswith("book_event_"):
        try:
            event_id = int(data[len("book_event_") :])
        except ValueError:
            event_id = 0
        await book_event(update, context, event_id)
        return

    # --- Подменю "Направления" ---
    if data == "directions":
        await show_directions_menu(update, context)
        return

    # --- Описания направлений ---
    if data == "tribal_info":
        await show_tribal_info(update, context)
        return
    if data == "oriental_info":
        await show_oriental_info(update, context)
        return
    if data == "yoga_info":
        await show_yoga_info(update, context)
        return
    if data == "bachata_info":
        await show_bachata_info(update, context)
        return
    if data == "qigong_info":
        await show_qigong_info(update, context)
        return
    if data == "indian_info":
        await show_indian_info(update, context)
        return
    if data == "historical_info":
        await show_historical_info(update, context)
        return
    if data == "pilates_info":
        await show_pilates_info(update, context)
        return

    # --- Профиль ---
    if data == "profile":
        await show_profile(update, context)
        return
    if data == "confirm_delete":
        await confirm_delete_data(update, context)
        return
    if data == "profile_delete_yes":
        await profile_delete_confirm(update, context)
        return

    # --- Возврат в меню ---
    if data == "back_to_main":
        telegram_id = update.effective_user.id
        user = User.get_by_telegram_id(telegram_id)
        if user:
            await show_menu_by_role(update, context, user)
        else:
            await show_info_menu(update, context)
        return

    # --- Абонемент ---
    if data == "my_subscription":
        await show_my_subscription(update, context)
        return

    if data == "sub_history":
        await show_subscription_history(update, context)
        return

    if data.startswith("sub_history_page_"):
        try:
            page = int(data[len("sub_history_page_"):])
            await show_subscription_history(update, context, page)
            return
        except ValueError:
            pass

    # --- Регистрация на занятие ---
    if data == "sub_register_menu":
        await show_registration_menu(update, context)
        return

    # --- Корзина записи ---
    if data == "cart_checkout":
        await cart_checkout(update, context)
        return

    if data.startswith("cart_add_"):
        eid = _extract_int(data, "cart_add_")
        if eid is not None:
            await cart_add(update, context, eid)
            return

    if data.startswith("cart_remove_"):
        eid = _extract_int(data, "cart_remove_")
        if eid is not None:
            await cart_remove(update, context, eid)
            return

    # --- Мои записи / корзина отмены ---
    if data == "my_bookings":
        await show_my_bookings(update, context)
        return

    # Самостоятельная отметка посещения
    if data.startswith("visit_self_"):
        eid = _extract_int(data, "visit_self_")
        if eid is not None:
            await visit_self(update, context, eid)
            return

    if data == "cart_cancel_checkout":
        await cart_cancel_checkout(update, context)
        return

    if data.startswith("cart_cancel_add_"):
        bid = _extract_int(data, "cart_cancel_add_")
        if bid is not None:
            await cart_cancel_add(update, context, bid)
            return

    if data.startswith("cart_cancel_remove_"):
        bid = _extract_int(data, "cart_cancel_remove_")
        if bid is not None:
            await cart_cancel_remove(update, context, bid)
            return

    # --- Отмена регистрации (одиночная, запасной путь) ---
    if data.startswith("sub_cancel_active_"):
        bid = _extract_int(data, "sub_cancel_active_")
        if bid is not None:
            await sub_cancel_active(update, context, bid)
            return

    # Клиент: быстрая заморозка (без sub_id — берём активный абонемент)
    if data == "freeze_quick":
        await handle_freeze_quick(update, context)
        return

    # Клиент: кастомная заморозка (без sub_id — ConversationHandler)
    if data == "freeze_custom":
        await freeze_custom_start(update, context)
        return

    # Админ: одобрение/отклонение заявки (из чата администратора)
    if data.startswith("freeze_approve_"):
        fid = _extract_int(data, "freeze_approve_")
        if fid is not None:
            await handle_freeze_approve(update, context, fid)
            return

    if data.startswith("freeze_reject_"):
        fid = _extract_int(data, "freeze_reject_")
        if fid is not None:
            await handle_freeze_reject(update, context, fid)
            return

    # --- Остальные пункты ---
    if data == "sub_buy_menu":
        await show_sub_buy_menu(update, context)
        return

    if data == "sub_buy_online_stub":
        await show_sub_buy_online_stub(update, context)
        return

    if data == "sub_buy_offline":
        await show_sub_buy_offline(update, context)
        return

    if data == "sub_buy_online":
        await show_sub_buy_online(update, context)
        return

    if data == "sub_freeze_cancel":
        await show_sub_freeze_cancel(update, context)
        return

    # --- Админ-панель ---
    if data == "admin_panel":
        await show_admin_panel(update, context)
        return

    # --- Админка: клиенты с пагинацией ---
    if data == "admin_clients":
        await show_admin_clients(update, context)
        return

    if data.startswith("admin_clients_page_"):
        # Формат: admin_clients_page_{page}_{filter}
        parts = data[len("admin_clients_page_"):].split("_", 1)
        try:
            page = int(parts[0])
        except (ValueError, IndexError):
            page = 1
        if page < 1:
            # Некорректный номер страницы — сбрасываем на первую
            page = 1
        status_filter = parts[1] if len(parts) == 2 and parts[1] in ("new", "active", "all", "inactive", "30_days") else "all"
        await show_admin_clients(update, context, page=page, status_filter=status_filter)
        return

    if data == "admin_teachers":
        await show_admin_teachers(update, context)
        return

    if data == "admin_admins":
        await show_admin_admins(update, context)
        return

    # --- Админка: слоты ---
    if data == "admin_slots":
        await show_admin_slots(update, context)
        return

    if data.startswith("admin_slots_page_"):
        try:
            page = int(data[len("admin_slots_page_"):])
        except ValueError:
            page = 1
        if page < 1:
            page = 1
        await show_admin_slots(update, context, page=page)
        return

    if data.startswith("admin_slot_manage_"):
        sid = _extract_int(data, "admin_slot_manage_")
        if sid is not None:
            await show_admin_slot_manage(update, context, sid)
            return

    if data.startswith("admin_slot_assign_"):
        sid = _extract_int(data, "admin_slot_assign_")
        if sid is not None:
            await show_admin_slot_assign(update, context, sid)
            return

    if data.startswith("admin_slot_set_teacher_"):
        # Формат: admin_slot_set_teacher_{slot_id}_{teacher_id}
        parts = data[len("admin_slot_set_teacher_"):].split("_", 1)
        if len(parts) == 2:
            try:
                sid = int(parts[0])
                tid = int(parts[1])
                await handle_admin_slot_set_teacher(update, context, sid, tid)
                return
            except ValueError:
                pass

    if data == "admin_slots_sync":
        await handle_admin_slots_sync(update, context)
        return

    if data == "admin_slots_delete_menu":
        await show_admin_slots_delete_menu(update, context)
        return

    if data == "admin_slots_clear_empty":
        await handle_admin_slots_clear_empty(update, context)
        return

    if data.startswith("admin_slot_delete_do_"):
        sid = _extract_int(data, "admin_slot_delete_do_")
        if sid is not None:
            await handle_admin_slot_delete_do(update, context, sid)
            return

    if data == "admin_types":
        await show_admin_types(update, context)
        return

    if data.startswith("admin_type_manage_"):
        tid = _extract_int(data, "admin_type_manage_")
        if tid is not None:
            await show_admin_type_manage(update, context, tid)
            return

    if data.startswith("admin_type_toggle_"):
        tid = _extract_int(data, "admin_type_toggle_")
        if tid is not None:
            await handle_admin_type_toggle(update, context, tid)
            return

    if data.startswith("admin_type_edit_price_"):
        await admin_type_edit_price_start(update, context)
        return

    if data.startswith("admin_type_edit_hours_"):
        await admin_type_edit_hours_start(update, context)
        return

    if data == "admin_type_add":
        await admin_type_add_start(update, context)
        return

    if data.startswith("admin_slot_link_do_"):
        # admin_slot_link_do_{new_slot_id}_{old_slot_id}
        parsed = _extract_two_ints(data, "admin_slot_link_do_")
        if parsed:
            new_sid, old_sid = parsed
            await handle_admin_slot_link_do(update, context, new_sid, old_sid)
            return

    if data.startswith("admin_slot_link_"):
        sid = _extract_int(data, "admin_slot_link_")
        if sid is not None:
            await show_admin_slot_link(update, context, sid)
            return

    if data.startswith("admin_slot_delete_yes_"):
        sid = _extract_int(data, "admin_slot_delete_yes_")
        if sid is not None:
            await handle_admin_slot_delete_yes(update, context, sid)
            return

    if data.startswith("admin_slot_delete_"):
        sid = _extract_int(data, "admin_slot_delete_")
        if sid is not None:
            await handle_admin_slot_delete(update, context, sid)
            return

    # Заглушка для неинтерактивных кнопок-индикаторов
    if data == "noop":
        return

    if data == "admin_roles":
        await show_admin_roles(update, context)
        return

    # Управление пользователем (админ-карточка с CRUD)
    if data.startswith("admin_user_manage_"):
        uid = _extract_int(data, "admin_user_manage_")
        if uid is not None:
            await show_admin_user_manage(update, context, uid)
            return

    # Подменю «Редактировать профиль»
    if data.startswith("admin_profile_menu_"):
        uid = _extract_int(data, "admin_profile_menu_")
        if uid is not None:
            await show_admin_profile_menu(update, context, uid)
            return

    # Роли из подменю профиля (возврат в подменю)
    if data.startswith("admin_profile_roles_"):
        uid = _extract_int(data, "admin_profile_roles_")
        if uid is not None:
            await admin_profile_roles(update, context, uid)
            return

    if data.startswith("admin_user_block_"):
        uid = _extract_int(data, "admin_user_block_")
        if uid is not None:
            await handle_admin_user_block(update, context, uid)
            return

    if data.startswith("admin_user_unblock_"):
        uid = _extract_int(data, "admin_user_unblock_")
        if uid is not None:
            await handle_admin_user_unblock(update, context, uid)
            return

    if data.startswith("admin_user_edit_"):
        await admin_user_edit_start(update, context)
        return

    # Добавление пользователя (вход диалога — обычно перехватывает ConversationHandler)
    if data == "admin_user_add":
        await admin_user_add_start(update, context)
        return

    # Удаление заблокированных
    if data == "admin_user_delete_list":
        await show_admin_user_delete_list(update, context)
        return

    if data.startswith("admin_user_delete_confirm_"):
        uid = _extract_int(data, "admin_user_delete_confirm_")
        if uid is not None:
            await admin_user_delete_confirm(update, context, uid)
            return

    if data.startswith("admin_user_delete_do_"):
        uid = _extract_int(data, "admin_user_delete_do_")
        if uid is not None:
            await admin_user_delete_do(update, context, uid)
            return

    if data.startswith("admin_user_swap_name_"):
        uid = _extract_int(data, "admin_user_swap_name_")
        if uid is not None:
            await handle_admin_user_swap_name(update, context, uid)
            return

    # Карточка пользователя
    # Управление ролями пользователя — проверяем ДО admin_user_
    if data.startswith("admin_user_roles_"):
        try:
            uid = int(data[len("admin_user_roles_"):])
            # Вход из карточки — возврат в список ролей, а не в подменю профиля
            context.user_data.pop("roles_back", None)
            await show_admin_user_roles(update, context, uid)
            return
        except (ValueError, IndexError):
            pass

    # Абонементы пользователя — проверяем ДО admin_user_
    if data.startswith("admin_user_subs_"):
        uid = _extract_int(data, "admin_user_subs_")
        if uid is not None:
            await show_admin_user_subs(update, context, uid)
            return

    # История операций по клиенту — проверяем ДО admin_user_
    if data.startswith("admin_user_history_"):
        uid = _extract_int(data, "admin_user_history_")
        if uid is not None:
            await show_admin_user_history(update, context, uid)
            return

    # История абонемента (только админ) — проверяем ДО admin_user_
    if data.startswith("admin_sub_history_clear_old_yes_"):
        uid = _extract_int(data, "admin_sub_history_clear_old_yes_")
        if uid is not None:
            await admin_sub_history_clear_old_yes(update, context, uid)
            return

    if data.startswith("admin_sub_history_clear_old_"):
        uid = _extract_int(data, "admin_sub_history_clear_old_")
        if uid is not None:
            await admin_sub_history_clear_old(update, context, uid)
            return

    if data.startswith("admin_sub_history_clear_all_yes_"):
        uid = _extract_int(data, "admin_sub_history_clear_all_yes_")
        if uid is not None:
            await admin_sub_history_clear_all_yes(update, context, uid)
            return

    if data.startswith("admin_sub_history_clear_all_"):
        uid = _extract_int(data, "admin_sub_history_clear_all_")
        if uid is not None:
            await admin_sub_history_clear_all(update, context, uid)
            return

    if data.startswith("admin_sub_history_page_"):
        # admin_sub_history_page_{user_id}_{page}
        parts = data[len("admin_sub_history_page_"):].split("_", 1)
        if len(parts) == 2:
            try:
                uid = int(parts[0])
                page = int(parts[1])
                await show_admin_subscription_history(update, context, uid, page)
                return
            except ValueError:
                pass

    if data.startswith("admin_sub_history_"):
        uid = _extract_int(data, "admin_sub_history_")
        if uid is not None:
            await show_admin_subscription_history(update, context, uid)
            return

    # Подменю «Изменить абонемент» (админка)
    if data.startswith("admin_sub_edit_"):
        uid = _extract_int(data, "admin_sub_edit_")
        if uid is not None:
            await admin_sub_edit_handler(update, context, uid)
            return

    # Карточка пользователя
    if data.startswith("admin_user_"):
        try:
            uid = int(data[len("admin_user_"):])
            await show_admin_user_card(update, context, uid)
            return
        except ValueError:
            pass

    # Выдать роль
    if data.startswith("admin_role_grant_"):
        # Формат: admin_role_grant_{role}_{user_id}
        parts = data.split("_")
        # parts = ['admin', 'role', 'grant', 'teacher', '42']
        if len(parts) >= 5:
            role = parts[3]
            try:
                uid = int(parts[4])
                await show_admin_role_grant(update, context, role, uid)
                return
            except ValueError:
                pass

    # Снять роль
    if data.startswith("admin_role_revoke_"):
        parts = data.split("_")
        if len(parts) >= 5:
            role = parts[3]
            try:
                uid = int(parts[4])
                await show_admin_role_revoke(update, context, role, uid)
                return
            except ValueError:
                pass

    # --- Абонементы: экран управления (админка) ---
    if data.startswith("admin_sub_manage_"):
        sid = _extract_int(data, "admin_sub_manage_")
        if sid is not None:
            # Вход из списка абонементов — возврат в список, а не в карточку клиента
            context.user_data.pop("sub_back", None)
            await show_admin_sub_manage(update, context, sid)
            return

    # Выдача нового абонемента: выбор тарифа
    if data.startswith("admin_sub_create_"):
        uid = _extract_int(data, "admin_sub_create_")
        if uid is not None:
            await admin_sub_create_handler(update, context, uid)
            return

    # Выдача нового абонемента: подтверждение созданием
    if data.startswith("admin_sub_type_"):
        parsed = _extract_two_ints(data, "admin_sub_type_")
        if parsed:
            uid, tid = parsed
            await admin_sub_type_handler(update, context, uid, tid)
            return

    # Быстрое изменение часов: admin_sub_add_hours_{sub_id}_{hours}
    if data.startswith("admin_sub_add_hours_"):
        parsed = _parse_sub_hours(data, "admin_sub_add_hours_")
        if parsed:
            sid, hours = parsed
            await handle_sub_add_hours(update, context, sid, hours)
            return

    if data.startswith("admin_sub_sub_hours_"):
        parsed = _parse_sub_hours(data, "admin_sub_sub_hours_")
        if parsed:
            sid, hours = parsed
            await handle_sub_sub_hours(update, context, sid, hours)
            return

    # Изменение срока: admin_sub_add_days_{sub_id}_{delta} (delta может быть отрицательным)
    if data.startswith("admin_sub_add_days_"):
        parsed = _extract_two_ints(data, "admin_sub_add_days_")
        if parsed:
            sid, delta = parsed
            await handle_admin_sub_add_days(update, context, sid, delta)
            return

    # Админ: быстрая заморозка (freeze_quick_{sub_id})
    if data.startswith("freeze_quick_"):
        sid = _extract_int(data, "freeze_quick_")
        if sid is not None:
            await handle_freeze_quick(update, context, sid)
            return

    # Админ: кастомная заморозка (freeze_custom_{sub_id} — ConversationHandler)
    if data.startswith("freeze_custom_"):
        sid = _extract_int(data, "freeze_custom_")
        if sid is not None:
            await freeze_custom_start(update, context)
            return

    if data.startswith("admin_sub_unfreeze_"):
        sid = _extract_int(data, "admin_sub_unfreeze_")
        if sid is not None:
            await handle_admin_sub_unfreeze(update, context, sid)
            return

    if data.startswith("admin_sub_reset_freezes_"):
        sid = _extract_int(data, "admin_sub_reset_freezes_")
        if sid is not None:
            await handle_admin_sub_reset_freezes(update, context, sid)
            return

    if data.startswith("admin_sub_reset_manual_"):
        sid = _extract_int(data, "admin_sub_reset_manual_")
        if sid is not None:
            await handle_admin_sub_reset_manual(update, context, sid)
            return

    # Смена даты окончания (обычно перехватывает ConversationHandler)
    if data.startswith("admin_sub_expires_"):
        sid = _extract_int(data, "admin_sub_expires_")
        if sid is not None:
            await admin_sub_expires_handler(update, context)
            return

    # Отметка посещения: выбор часов (1 / 1.5)
    if data.startswith("admin_sub_visit_hours_"):
        parts = data[len("admin_sub_visit_hours_"):].split("_", 1)
        if len(parts) == 2:
            try:
                sid = int(parts[0])
                hours = float(parts[1])
                await admin_sub_visit_hours_handler(update, context, sid, hours)
                return
            except ValueError:
                pass

    if data.startswith("admin_sub_visit_"):
        sid = _extract_int(data, "admin_sub_visit_")
        if sid is not None:
            await admin_sub_visit_handler(update, context, sid)
            return

    # Отмена абонемента (сначала — подтверждение, затем — исполнение)
    if data.startswith("admin_sub_cancel_yes_"):
        sid = _extract_int(data, "admin_sub_cancel_yes_")
        if sid is not None:
            await admin_sub_cancel_yes_handler(update, context, sid)
            return

    if data.startswith("admin_sub_cancel_"):
        sid = _extract_int(data, "admin_sub_cancel_")
        if sid is not None:
            await admin_sub_cancel_handler(update, context, sid)
            return

    # Удаление (обнуление) абонемента: сначала подтверждение, затем исполнение
    if data.startswith("admin_sub_delete_yes_"):
        sid = _extract_int(data, "admin_sub_delete_yes_")
        if sid is not None:
            await admin_sub_delete_yes_handler(update, context, sid)
            return

    if data.startswith("admin_sub_delete_"):
        sid = _extract_int(data, "admin_sub_delete_")
        if sid is not None:
            await admin_sub_delete_handler(update, context, sid)
            return

    # --- Панель преподавателя ---
    if data == "teacher_panel":
        await show_teacher_panel(update, context)
        return

    # Клиенты преподавателя: список и карточка
    if data == "teacher_clients":
        await show_teacher_clients(update, context, 1)
        return

    if data.startswith("teacher_clients_page_"):
        page = _extract_int(data, "teacher_clients_page_")
        if page is not None:
            await show_teacher_clients(update, context, page)
            return

    if data.startswith("teacher_client_manage_"):
        uid = _extract_int(data, "teacher_client_manage_")
        if uid is not None:
            await show_teacher_client_manage(update, context, uid)
            return

    if data == "teacher_today":
        await show_teacher_today(update, context)
        return

    if data == "teacher_week":
        await show_teacher_week(update, context)
        return

    if data.startswith("teacher_class_"):
        eid = _extract_int(data, "teacher_class_")
        if eid is not None:
            await show_teacher_class(update, context, eid)
            return

    # Отметка/снятие/постпеймент (формат: teacher_*_{event_id}_{user_id})
    if data.startswith("teacher_unmark_confirm_"):
        parsed = _extract_two_ints(data, "teacher_unmark_confirm_")
        if parsed:
            await teacher_unmark_confirm(update, context, parsed[0], parsed[1])
            return

    if data.startswith("teacher_unmark_"):
        parsed = _extract_two_ints(data, "teacher_unmark_")
        if parsed:
            await teacher_unmark(update, context, parsed[0], parsed[1])
            return

    if data.startswith("teacher_postpay_"):
        parsed = _extract_two_ints(data, "teacher_postpay_")
        if parsed:
            await teacher_postpay(update, context, parsed[0], parsed[1])
            return

    if data.startswith("teacher_mark_"):
        parsed = _extract_two_ints(data, "teacher_mark_")
        if parsed:
            await teacher_mark(update, context, parsed[0], parsed[1])
            return
        # Устаревший формат (только booking_id) — просим открыть список заново
        await safe_answer(
            query, "Устаревшая кнопка. Откройте список группы заново.", show_alert=True
        )
        return

    # --- Остальные пункты ---
    if data == "prices":
        text = (
            "💰 СТОИМОСТЬ АБОНЕМЕНТОВ:\n\n"
            "▫️ 25 / 30 руб — Разовое (1 / 1.5 часа)\n"
            "▫️ 90 / 110 руб — 4 занятия (1 / 1.5 часа)\n"
            "▫️ 145 / 185 руб — 8 занятий (1 / 1.5 часа)\n"
            "▫️ 185 / 235 руб — 12 занятий (1 / 1.5 часа)"
        )
    elif data == "info":
        text = (
            "📍 О СТУДИИ\n\n"
            "📞 Телефоны:\n"
            "Тел.: +375 (29) 351 23 61\n"
            "Тел.: +375 (29) 751 23 61\n\n"
            "🏠 Адреса:\n"
            "Шорная 20-12Н — https://soul.by/zal1/\n"
            "Шорная 20-4Н — https://soul.by/zal2/\n\n"
            "🗺️ Карта:\n"
            "https://yandex.by/maps/?ll=27.54178400,53.90070400&z=17"
        )
    elif data == "support":
        text = (
            "💬 Задать вопрос\n\n"
            "Просто напишите ваш вопрос сюда — я отвечу!\n\n"
            "Или используйте команду: /ask <вопрос>"
        )
    elif data == "book":
        # Этот случай обрабатывается ConversationHandler, но на случай
        # если он не сработал — покажем сообщение
        text = "✍️ Запись на занятие..."
        await query.edit_message_text(text)
        return
    else:
        text = "Неизвестная команда."

    # Под каждым информационным сообщением — кнопка возврата в главное меню
    back_keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔙 Назад", callback_data="back_to_main")],
        ]
    )
    await query.edit_message_text(text, reply_markup=back_keyboard)
