"""Хранилище данных для монетизации бота (SQLite).

Модуль ничего не знает про Telegram: только учёт лимитов и оплат.
Основная таблица — users(user_id, last_date, used_today, is_paid).
При первом запуске к ней автоматически добавляются служебные колонки
(paid_until, bonus_messages, total_paid_stars, updated_at), поэтому
существующая база не ломается.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

logger = logging.getLogger("telegram_bot.storage")

# --- Настройки по умолчанию (переопределяются в bot.py из .env) -------------
DEFAULT_DB_PATH = os.getenv("DB_PATH", "bot.sqlite3").strip() or "bot.sqlite3"
FREE_DAILY_LIMIT = 5          # бесплатных сообщений в день
PAID_ACCESS_DAYS = 30         # на сколько дней продлевается доступ после оплаты
PAID_MESSAGES_QUOTA = 50      # сколько сообщений даёт одна покупка

# Часовой пояс, по которому определяется «новый день» для лимита.
# На Windows нужен пакет tzdata (см. requirements.txt).
try:
    MOSCOW_TZ: tzinfo = ZoneInfo(os.getenv("BOT_TIMEZONE", "").strip() or "Europe/Moscow")
except Exception:  # noqa: BLE001 - нет tzdata: работаем по фиксированному UTC+3
    logger.warning(
        "Не найдена база таймзон (pip install tzdata), используется фиксированный UTC+3"
    )
    MOSCOW_TZ = timezone(timedelta(hours=3))

# Одно соединение + блокировка: TeleBot опрашивает апдейты в нескольких потоках.
# RLock, а не Lock: init_db() и check_access() берут блокировку, а внутри
# вызывают _get_conn(), который берёт её повторно.
_CONN_LOCK = threading.RLock()
_connection: sqlite3.Connection | None = None


def _get_conn() -> sqlite3.Connection:
    """Отдаёт единственное соединение с БД (ленивая инициализация)."""
    global _connection
    if _connection is None:
        with _CONN_LOCK:
            if _connection is None:
                conn = sqlite3.connect(DEFAULT_DB_PATH, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                _connection = conn
    return _connection


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def init_db() -> None:
    """Создаёт таблицу users и добавляет недостающие служебные колонки."""
    with _CONN_LOCK:
        conn = _get_conn()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id         INTEGER PRIMARY KEY,
                last_date       TEXT,
                used_today      INTEGER NOT NULL DEFAULT 0,
                is_paid         INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        # Мягкая миграция: колонки из задания остаются, служебные дописываются.
        existing = _columns(conn, "users")
        migrations = {
            "paid_until": "ALTER TABLE users ADD COLUMN paid_until TEXT",
            "bonus_messages": (
                "ALTER TABLE users ADD COLUMN bonus_messages INTEGER NOT NULL DEFAULT 0"
            ),
            "total_paid_stars": (
                "ALTER TABLE users ADD COLUMN total_paid_stars INTEGER NOT NULL DEFAULT 0"
            ),
            "updated_at": "ALTER TABLE users ADD COLUMN updated_at TEXT",
        }
        for column, sql in migrations.items():
            if column not in existing:
                conn.execute(sql)
                logger.info("Миграция users: добавлена колонка %s", column)

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_users_paid_until ON users(paid_until)"
        )
        conn.commit()


# --- Время ------------------------------------------------------------------
def today_str(now: datetime | None = None) -> str:
    """Текущая дата лимита в формате YYYY-MM-DD (по BOT_TIMEZONE)."""
    return (now or datetime.now(MOSCOW_TZ)).astimezone(MOSCOW_TZ).date().isoformat()


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


# --- Статус пользователя -----------------------------------------------------
@dataclass
class AccessStatus:
    """Результат проверки доступа: можно ли пропустить сообщение дальше."""

    allowed: bool
    is_admin: bool = False
    is_paid: bool = False
    used_today: int = 0
    free_limit: int = FREE_DAILY_LIMIT
    free_left: int = 0
    paid_until: str | None = None
    bonus_messages: int = 0
    reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _row_to_status(row: sqlite3.Row | None, user_id: int, is_admin: bool) -> AccessStatus:
    today = today_str()
    is_paid = bool(row["is_paid"]) if row else False
    used_today = int(row["used_today"] or 0) if row else 0
    if not row or row["last_date"] != today:
        used_today = 0

    paid_until = row["paid_until"] if row else None
    until_date = _parse_date(paid_until)
    paid_active = is_paid and (until_date is None or until_date >= date.fromisoformat(today))

    return AccessStatus(
        allowed=True,
        is_admin=is_admin,
        is_paid=paid_active,
        used_today=used_today,
        free_limit=FREE_DAILY_LIMIT,
        free_left=max(0, FREE_DAILY_LIMIT - used_today),
        paid_until=paid_until if paid_active else None,
        bonus_messages=int(row["bonus_messages"] or 0) if row else 0,
    )


def read_status(user_id: int, is_admin: bool = False) -> AccessStatus:
    """Только читает статус, НЕ списывая сообщение.

    Нужен для команды /status и кнопки «Мой лимит»: они не должны съедать
    бесплатное сообщение. Для учёта используйте check_access().
    """
    init_db()
    with _CONN_LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()

    if is_admin:
        status = _row_to_status(row, user_id, is_admin=True)
        status.is_paid = True
        status.reason = "admin"
        return status

    return _row_to_status(row, user_id, is_admin=False)


def check_access(user_id: int, is_admin: bool = False) -> AccessStatus:
    """Проверяет квоту и, если лимит не исчерпан, списывает одно сообщение.

    Возвращает AccessStatus: allowed=False только когда бесплатный лимит
    на сегодня исчерпан и активной оплаты нет.
    """
    init_db()
    today = today_str()

    with _CONN_LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()

        if row is None:
            conn.execute(
                """
                INSERT INTO users (user_id, last_date, used_today, is_paid, updated_at)
                VALUES (?, ?, 0, 0, ?)
                """,
                (user_id, today, _now_iso()),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()

        # Админ: без лимитов и без оплаты.
        if is_admin:
            conn.execute(
                "UPDATE users SET last_date = ?, is_paid = 1, updated_at = ? WHERE user_id = ?",
                (today, _now_iso(), user_id),
            )
            conn.commit()
            status = _row_to_status(row, user_id, is_admin=True)
            status.is_paid = True
            status.reason = "admin"
            return status

        status = _row_to_status(row, user_id, is_admin=False)

        # Платный доступ: лимит не проверяем вовсе.
        if status.is_paid:
            conn.execute(
                "UPDATE users SET last_date = ?, updated_at = ? WHERE user_id = ?",
                (today, _now_iso(), user_id),
            )
            conn.commit()
            status.reason = "paid"
            return status

        # Новый день — сбрасываем дневной счётчик.
        if row["last_date"] != today:
            conn.execute(
                "UPDATE users SET last_date = ?, used_today = 0, updated_at = ? WHERE user_id = ?",
                (today, _now_iso(), user_id),
            )
            conn.commit()
            status.used_today = 0
            status.free_left = FREE_DAILY_LIMIT

        if status.used_today >= FREE_DAILY_LIMIT:
            status.allowed = False
            status.reason = "limit"
            return status

        # Списываем сообщение.
        used = status.used_today + 1
        conn.execute(
            """
            UPDATE users
               SET last_date = ?, used_today = ?, updated_at = ?
             WHERE user_id = ?
            """,
            (today, used, _now_iso(), user_id),
        )
        conn.commit()
        status.used_today = used
        status.free_left = max(0, FREE_DAILY_LIMIT - used)
        status.reason = "free"
        return status


def grant_paid_access(
    user_id: int,
    stars: int = 0,
    days: int = PAID_ACCESS_DAYS,
    messages: int = PAID_MESSAGES_QUOTA,
    charge_id: str | None = None,
) -> AccessStatus:
    """Зачисляет оплату: is_paid=1, продлевает доступ и обнуляет дневной счётчик."""
    init_db()
    now = datetime.now(timezone.utc)

    with _CONN_LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()

        today = today_str()
        if row is None:
            conn.execute(
                """
                INSERT INTO users (user_id, last_date, used_today, is_paid, updated_at)
                VALUES (?, ?, 0, 1, ?)
                """,
                (user_id, today, _now_iso()),
            )
            row = conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()

        # Продлеваем от текущей даты окончания, если она ещё в будущем.
        current_until = _parse_date(row["paid_until"]) if row else None
        base = current_until if current_until and current_until > now.date() else now.date()
        new_until = base + timedelta(days=days)

        premium = (int(row["bonus_messages"] or 0) if row else 0) + max(0, messages)
        total = (int(row["total_paid_stars"] or 0) if row else 0) + max(0, stars)

        conn.execute(
            """
            UPDATE users
               SET is_paid = 1,
                   paid_until = ?,
                   bonus_messages = ?,
                   total_paid_stars = ?,
                   used_today = 0,
                   last_date = ?,
                   updated_at = ?
             WHERE user_id = ?
            """,
            (new_until.isoformat(), premium, total, today, _now_iso(), user_id),
        )

        # Журнал платежей — полезен для поддержки и отладки.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payments (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL,
                charge_id    TEXT,
                stars        INTEGER NOT NULL DEFAULT 0,
                days         INTEGER NOT NULL DEFAULT 0,
                messages     INTEGER NOT NULL DEFAULT 0,
                created_at   TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO payments (user_id, charge_id, stars, days, messages, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, charge_id, int(stars or 0), int(days or 0), int(messages or 0), _now_iso()),
        )
        conn.commit()

        updated = conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()

    status = _row_to_status(updated, user_id, is_admin=False)
    status.is_paid = True
    status.reason = "payment"
    logger.info(
        "Оплата зачислена: user_id=%s stars=%s до %s (+%s сообщений)",
        user_id,
        stars,
        new_until.isoformat(),
        messages,
    )
    return status


def reset_today(user_id: int) -> None:
    """Сбрасывает дневной счётчик (используется админами для проверки лимита)."""
    init_db()
    with _CONN_LOCK:
        conn = _get_conn()
        conn.execute(
            "UPDATE users SET last_date = ?, used_today = 0, updated_at = ? WHERE user_id = ?",
            (today_str(), _now_iso(), user_id),
        )
        conn.commit()


def stats() -> dict:
    """Короткая сводка по базе для логов при старте."""
    init_db()
    with _CONN_LOCK:
        conn = _get_conn()
        total = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        paid = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE is_paid = 1"
        ).fetchone()["c"]
        stars = conn.execute(
            "SELECT COALESCE(SUM(total_paid_stars), 0) AS s FROM users"
        ).fetchone()["s"]
    return {"users": total, "paid": paid, "stars": stars, "db": DEFAULT_DB_PATH}


if __name__ == "__main__":  # быстрая самопроверка: python storage.py
    logging.basicConfig(level=logging.INFO)
    print("БД:", DEFAULT_DB_PATH, "| день:", today_str())
    probe = 999_000_001
    reset_today(probe)
    for i in range(FREE_DAILY_LIMIT + 1):
        st = check_access(probe)
        print(f"  попытка {i + 1}: allowed={st.allowed} осталось={st.free_left} причина={st.reason}")
    print("  read_status (без списания):", read_status(probe).to_dict())
    grant_paid_access(probe, stars=100)
    st = check_access(probe)
    print("  после оплаты:", st.allowed, st.is_paid, "до", st.paid_until)
    print("  сводка:", stats())
