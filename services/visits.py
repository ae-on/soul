"""
Сервис отметок посещений: mark/unmark, список группы.

ВАЖНО про часы: часы уже списаны при записи (book_event / cart_checkout),
поэтому mark_visit НЕ списывает часы, а unmark_visit НЕ возвращает их.
Возврат часов — только через отмену записи (sub_cancel_active / cart_cancel_checkout).
"""
import json
import logging
from datetime import date, datetime, timedelta
from typing import Optional

from db.connection import get_connection
from db.models import AuditLog, Booking, Subscription, User, Visit

logger = logging.getLogger(__name__)


def _get_today_event(em_event_id: int, target_date=None) -> Optional[dict]:
    """
    Событие из events_cache по em_event_id И дате.
    НЕ используем EventCache.get_by_em_event (LIMIT 1 без сортировки —
    для повторяющихся событий вернёт произвольную дату).
    """
    target_date = target_date or date.today()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM events_cache
                   WHERE em_event_id = %s AND start_date = %s
                   LIMIT 1""",
                (em_event_id, target_date),
            )
            return cur.fetchone()


def _get_active_visit(user_id: int, em_event_id: int) -> Optional[dict]:
    """Активная (не отменённая) отметка посещения."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM visits
                   WHERE user_id = %s AND em_event_id = %s AND status != 'cancelled'
                   ORDER BY id DESC
                   LIMIT 1""",
                (user_id, em_event_id),
            )
            return cur.fetchone()


def _audit(user_id: int, action: str, record_id: int, payload: dict = None):
    """Запись в audit_log (не роняем бота при ошибке)."""
    try:
        AuditLog.create(
            user_id=user_id,
            action=action,
            table_name="visits",
            record_id=record_id,
            new_value=json.dumps(payload or {}, ensure_ascii=False),
        )
    except Exception as e:
        logger.error("Не удалось записать audit_log: %s", e)


async def mark_visit(
    user_id: int,
    em_event_id: int,
    marked_by: int,
    method: str = "manual_teacher",
    force: bool = False,
    allow_postpayment: bool = False,
) -> dict:
    """
    Отметить посещение. Часы НЕ списываются (уже списаны при записи).

    Возвращает:
      {status:'ok', visit_id, hours_left_after} — отмечено по записи/абонементу
      {status:'ok', postpayment:True, visit_id} — отмечено без абонемента
      {status:'already', visit_id} — уже есть активная отметка
      {status:'need_booking'} — нет записи на занятие (postpayment запрещён)
      {status:'error', message} — ошибка
    """
    try:
        ev = _get_today_event(em_event_id)
        if not ev:
            return {
                "status": "error",
                "message": "Занятие не найдено в расписании на сегодня",
            }

        # Идемпотентность: повторная отметка не создаёт вторую (force — обойти)
        existing = _get_active_visit(user_id, em_event_id)
        if existing and not force:
            return {"status": "already", "visit_id": existing["id"]}

        booking = Booking.get_by_user_and_event(user_id, em_event_id)
        if not booking:
            if allow_postpayment:
                visit_id = Visit.create(
                    user_id=user_id,
                    em_event_id=em_event_id,
                    subscription_id=None,
                    marked_at=datetime.now(),
                    marked_by=marked_by,
                    method=method,
                    visit_type="postpayment",
                    status="present",
                    hours_charged=None,
                )
                _audit(marked_by, "mark_visit", visit_id, {"postpayment": True})
                return {"status": "ok", "postpayment": True, "visit_id": visit_id}
            return {"status": "need_booking"}

        # Запись есть: подписка — только для информации, часы не трогаем
        sub = Subscription.get_active_for_user(user_id)
        visit_type = "subscription" if sub else "single"
        hours_charged = booking.get("hours_charged")

        visit_id = Visit.create(
            user_id=user_id,
            em_event_id=em_event_id,
            subscription_id=sub["id"] if sub else None,
            marked_at=datetime.now(),
            marked_by=marked_by,
            method=method,
            visit_type=visit_type,
            status="present",
            hours_charged=hours_charged,
        )

        # Booking -> attended
        if booking["status"] in ("registered", "pending", "confirmed"):
            Booking.update(booking["id"], status="attended")

        _audit(marked_by, "mark_visit", visit_id, {"booking_id": booking["id"]})

        hours_left_after = None
        if sub and sub.get("hours_left") is not None:
            hours_left_after = float(sub["hours_left"])

        return {"status": "ok", "visit_id": visit_id, "hours_left_after": hours_left_after}
    except Exception as e:
        logger.error(
            "Ошибка mark_visit: user=%s, event=%s: %s",
            user_id,
            em_event_id,
            e,
            exc_info=True,
        )
        return {"status": "error", "message": "Ошибка при отметке посещения"}


async def unmark_visit(user_id: int, em_event_id: int, by_user_id: int) -> dict:
    """
    Снять отметку посещения. Часы НЕ возвращаются.
    Возвращает {status:'ok'|'not_found'|'error', ...}.
    """
    try:
        visit = _get_active_visit(user_id, em_event_id)
        if not visit:
            return {"status": "not_found"}

        Visit.update(
            visit["id"],
            status="cancelled",
            comment="Снято преподавателем/админом",
            cancelled_by=by_user_id,
            cancelled_at=datetime.now(),
        )

        # Booking обратно в registered (если был attended)
        booking = Booking.get_any_by_user_and_event(user_id, em_event_id)
        if booking and booking["status"] == "attended":
            Booking.update(booking["id"], status="registered")

        _audit(
            by_user_id,
            "unmark_visit",
            visit["id"],
            {"booking_id": booking["id"] if booking else None},
        )
        return {"status": "ok", "visit_id": visit["id"]}
    except Exception as e:
        logger.error(
            "Ошибка unmark_visit: user=%s, event=%s: %s",
            user_id,
            em_event_id,
            e,
            exc_info=True,
        )
        return {"status": "error", "message": "Ошибка при снятии отметки"}


def _get_last_visit_for_slot(user_id: int, em_event_id: int) -> Optional[datetime]:
    """Последняя отметка пользователя на этот слот (max marked_at)."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT MAX(marked_at) AS last_at FROM visits
                   WHERE user_id = %s AND em_event_id = %s AND status != 'cancelled'""",
                (user_id, em_event_id),
            )
            row = cur.fetchone()
            return row["last_at"] if row else None


async def list_group_for_event(
    em_event_id: int, teacher_id: int, months: int = 3
) -> list[dict]:
    """
    Список группы на занятие:
      (a) записанные на это событие (bookings),
      (b) посещавшие этот слот за последние months месяцев (visits по category_slug + teacher_id).
    Для каждого: user_id, full_name, phone, абонемент, booking_status, visit_status, last_visit_at.
    """
    ev = _get_today_event(em_event_id)
    if not ev:
        return []
    category_slug = ev.get("category_slug")
    since = datetime.now() - timedelta(days=30 * months)

    user_ids = set()
    with get_connection() as conn:
        with conn.cursor() as cur:
            # (a) записанные на это событие
            cur.execute(
                """SELECT DISTINCT b.user_id
                   FROM bookings b
                   WHERE b.em_event_id = %s
                     AND b.status IN ('registered','pending','confirmed','attended','no_show')""",
                (em_event_id,),
            )
            user_ids.update(row["user_id"] for row in cur.fetchall())

            # (b) посещавшие этот слот
            if category_slug:
                cur.execute(
                    """SELECT DISTINCT v.user_id
                       FROM visits v
                       JOIN events_cache e ON e.em_event_id = v.em_event_id
                       WHERE e.category_slug = %s AND e.teacher_id = %s
                         AND v.status != 'cancelled'
                         AND v.marked_at >= %s""",
                    (category_slug, teacher_id, since),
                )
                user_ids.update(row["user_id"] for row in cur.fetchall())

    result = []
    for uid in user_ids:
        u = User.get_by_id(uid)
        if not u:
            continue
        sub = Subscription.get_active_for_user(uid)
        booking = Booking.get_by_user_and_event(uid, em_event_id)
        visit = _get_active_visit(uid, em_event_id)
        result.append(
            {
                "user_id": uid,
                "full_name": u.get("full_name") or u.get("username") or f"ID {uid}",
                "phone": u.get("phone") or "",
                "subscription": (
                    {
                        "hours_left": (
                            float(sub["hours_left"])
                            if sub.get("hours_left") is not None
                            else None
                        ),
                        "expires_at": sub.get("expires_at"),
                    }
                    if sub
                    else None
                ),
                "booking_status": booking["status"] if booking else None,
                "visit_status": visit["status"] if visit else None,
                "last_visit_at": _get_last_visit_for_slot(uid, em_event_id),
            }
        )

    result.sort(key=lambda r: (r["full_name"] or "").lower())
    return result
