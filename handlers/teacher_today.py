"""
Панель преподавателя: «Мои занятия сегодня» и «Список группы» с отметками.

Отметка посещения НЕ списывает часы (они уже списаны при записи).
Возврат часов — только через отмену записи клиентом.
"""
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from db.connection import get_connection
from db.models import Booking, EventCache, User, UserRole
from handlers.helpers import (
    _format_time,
    _require_teacher,
    _safe_edit,
    _short_name,
    safe_answer,
)
from services.visits import list_group_for_event, mark_visit, unmark_visit

logger = logging.getLogger(__name__)


def _get_event_today(em_event_id: int):
    """Событие из events_cache по em_event_id + start_date = CURDATE()."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM events_cache
                   WHERE em_event_id = %s AND start_date = CURDATE()
                   LIMIT 1""",
                (em_event_id,),
            )
            return cur.fetchone()


def _is_admin(user: dict) -> bool:
    """Пользователь — admin/super_admin (может смотреть любые занятия)."""
    roles = UserRole.get_active_roles(user["id"])
    return "admin" in roles or "super_admin" in roles


def _sub_label(sub) -> str:
    """Короткая подпись абонемента: «8ч» / «безлимит» / «нет абона»."""
    if not sub:
        return "нет абона"
    hours = sub.get("hours_left")
    if hours is None:
        return "безлимит"
    return f"{float(hours):g}ч"


def _marker(row: dict) -> str:
    """Маркер статуса ученика: ✅ был / ⏳ записан / —."""
    if row.get("visit_status") == "present":
        return "\u2705 был"
    if row.get("booking_status") in ("registered", "pending", "confirmed"):
        return "\u23f3 записан"
    return "—"


# ----------------------------------------------------------------------
# Мои занятия сегодня
# ----------------------------------------------------------------------
async def show_teacher_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Занятия преподавателя на сегодня (events_cache: start_date=CURDATE(), teacher_id=me)."""
    teacher = await _require_teacher(update, context)
    if not teacher:
        return
    query = update.callback_query

    events = EventCache.get_by_teacher_today(teacher["id"])
    if not events:
        text = "\U0001f4c5 Мои занятия сегодня\n\nУ вас нет занятий на сегодня."
        keyboard = [
            [InlineKeyboardButton("\U0001f519 Назад", callback_data="teacher_panel")]
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    lines = ["\U0001f4c5 Мои занятия сегодня", ""]
    keyboard = []
    for ev in events:
        time_str = _format_time(ev.get("start_time"))
        name = ev.get("name") or "Занятие"
        em_id = ev.get("em_event_id")
        lines.append(f"\U0001f555 {time_str} — {name}")
        if em_id:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        "\U0001f465 Список группы",
                        callback_data=f"teacher_class_{em_id}",
                    )
                ]
            )

    keyboard.append(
        [InlineKeyboardButton("\U0001f519 Назад", callback_data="teacher_panel")]
    )
    await _safe_edit(query, "\n".join(lines), InlineKeyboardMarkup(keyboard))


# ----------------------------------------------------------------------
# Список группы
# ----------------------------------------------------------------------
async def show_teacher_class(
    update: Update, context: ContextTypes.DEFAULT_TYPE, em_event_id: int
):
    """Список группы: ученики + кнопки [✓ Отметить] [✗ Снять] [💳 Продать]."""
    teacher = await _require_teacher(update, context)
    if not teacher:
        return
    query = update.callback_query

    ev = _get_event_today(em_event_id)
    if not ev:
        await safe_answer(query, "Занятие не найдено на сегодня", show_alert=True)
        return
    # Для обычного преподавателя — только свои занятия
    if not _is_admin(teacher) and ev.get("teacher_id") != teacher["id"]:
        await safe_answer(query, "Это не ваше занятие", show_alert=True)
        return

    rows = await list_group_for_event(em_event_id, teacher["id"])
    time_str = _format_time(ev.get("start_time"))
    ev_name = ev.get("name") or "Занятие"

    lines = [f"\U0001f465 Группа на {time_str} {ev_name} ({len(rows)} чел.)", ""]
    keyboard = []
    for r in rows:
        name = _short_name(r.get("full_name") or f"ID {r['user_id']}")
        sub = _sub_label(r.get("subscription"))
        lines.append(f"{name} · {sub} · {_marker(r)}")

        btns = [
            InlineKeyboardButton(
                "\u2705 Отметить",
                callback_data=f"teacher_mark_{em_event_id}_{r['user_id']}",
            )
        ]
        if r.get("visit_status") == "present":
            btns.append(
                InlineKeyboardButton(
                    "\u274c Снять",
                    callback_data=f"teacher_unmark_{em_event_id}_{r['user_id']}",
                )
            )
        btns.append(
            InlineKeyboardButton(
                "\U0001f4b3 Продать",
                callback_data=f"teacher_sell_{r['user_id']}",
            )
        )
        keyboard.append(btns)

    if not rows:
        lines.append("Нет учеников в группе.")

    keyboard.append(
        [InlineKeyboardButton("\U0001f519 Назад", callback_data="teacher_today")]
    )
    await _safe_edit(query, "\n".join(lines), InlineKeyboardMarkup(keyboard))


# ----------------------------------------------------------------------
# Отметка / снятие / постпеймент
# ----------------------------------------------------------------------
async def teacher_mark(
    update: Update, context: ContextTypes.DEFAULT_TYPE, em_event_id: int, user_id: int
):
    """Отметить посещение. Если записи нет — предложить продажу или postpayment."""
    teacher = await _require_teacher(update, context)
    if not teacher:
        return
    query = update.callback_query

    booking = Booking.get_by_user_and_event(user_id, em_event_id)
    if not booking:
        await safe_answer(query)
        text = "У ученика нет записи на это занятие. Что сделать?"
        keyboard = [
            [
                InlineKeyboardButton(
                    "\U0001f4b3 Оформить/Продать",
                    callback_data=f"teacher_sell_{user_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    "Отметить без абонемента (postpayment)",
                    callback_data=f"teacher_postpay_{em_event_id}_{user_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    "\U0001f519 Назад",
                    callback_data=f"teacher_class_{em_event_id}",
                )
            ],
        ]
        await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))
        return

    result = await mark_visit(
        user_id, em_event_id, marked_by=teacher["id"], method="manual_teacher"
    )
    if result["status"] == "ok":
        msg = "\u2705 Посещение отмечено"
        if result.get("hours_left_after") is not None:
            msg += f". Остаток: {result['hours_left_after']:g} ч."
        await safe_answer(query, msg, show_alert=True)
    elif result["status"] == "already":
        await safe_answer(query, "Уже отмечено", show_alert=True)
    else:
        await safe_answer(query, result.get("message", "Ошибка"), show_alert=True)
    await show_teacher_class(update, context, em_event_id)


async def teacher_unmark(
    update: Update, context: ContextTypes.DEFAULT_TYPE, em_event_id: int, user_id: int
):
    """Подтверждение снятия отметки (2 шага)."""
    teacher = await _require_teacher(update, context)
    if not teacher:
        return
    query = update.callback_query
    await safe_answer(query)

    text = "Снять отметку посещения? Часы не возвращаются."
    keyboard = [
        [
            InlineKeyboardButton(
                "\u2705 Да, снять",
                callback_data=f"teacher_unmark_confirm_{em_event_id}_{user_id}",
            )
        ],
        [
            InlineKeyboardButton(
                "\U0001f519 Назад",
                callback_data=f"teacher_class_{em_event_id}",
            )
        ],
    ]
    await _safe_edit(query, text, InlineKeyboardMarkup(keyboard))


async def teacher_unmark_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE, em_event_id: int, user_id: int
):
    """Снять отметку (unmark_visit, часы не возвращаются)."""
    teacher = await _require_teacher(update, context)
    if not teacher:
        return
    query = update.callback_query

    result = await unmark_visit(user_id, em_event_id, by_user_id=teacher["id"])
    if result["status"] == "ok":
        await safe_answer(query, "\u2705 Отметка снята", show_alert=True)
    elif result["status"] == "not_found":
        await safe_answer(query, "Активная отметка не найдена", show_alert=True)
    else:
        await safe_answer(query, result.get("message", "Ошибка"), show_alert=True)
    await show_teacher_class(update, context, em_event_id)


async def teacher_postpay(
    update: Update, context: ContextTypes.DEFAULT_TYPE, em_event_id: int, user_id: int
):
    """Отметить без абонемента (postpayment, hours_charged=NULL)."""
    teacher = await _require_teacher(update, context)
    if not teacher:
        return
    query = update.callback_query

    result = await mark_visit(
        user_id,
        em_event_id,
        marked_by=teacher["id"],
        method="manual_teacher",
        allow_postpayment=True,
    )
    if result["status"] == "ok" and result.get("postpayment"):
        await safe_answer(
            query, "\u2705 Отмечено без абонемента (postpayment)", show_alert=True
        )
    elif result["status"] == "already":
        await safe_answer(query, "Уже отмечено", show_alert=True)
    else:
        await safe_answer(query, result.get("message", "Ошибка"), show_alert=True)
    await show_teacher_class(update, context, em_event_id)
