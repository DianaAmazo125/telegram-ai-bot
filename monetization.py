"""Слой монетизации поверх существующих хэндлеров.

Файл намеренно отделён от bot.py: здесь только проверка лимитов и отправка
сообщения-заглушки с кнопкой оплаты. Никакой логики ИИ и истории диалога.

Как устроено (важная деталь pyTelegramBotAPI):

- `@bot.message_handler(func=...)` — это ФИЛЬТР, а не обработчик: библиотека
  вызывает его один раз при создании хэндлера и запоминает результат в
  `handler['filters']['func']`. Значит вернуть из него «разрешение» один раз
  и «запрет» потом по одному и тому же хэндлеру невозможно.
- Если хэндлер вернул `ContinueHandling()`, библиотека передаёт сообщение
  СЛЕДУЮЩЕМУ хэндлеру; иначе цепочка на нём останавливается.

Поэтому используются две функции:

1. `make_limit_guard()` — фильтр-привратник. Проверяет лимит, при исчерпании
   сам отправляет кнопку оплаты и возвращает ложное значение, из-за чего
   хэндлер-привратник не срабатывает и сообщение дальше не идёт.
2. `make_access_gate()` — сам хэндлер-привратник: если привратник разрешил
   сообщение, возвращает `ContinueHandling()`, и запрос уходит в обычный
   `handle_text` с логикой ИИ. Если не разрешил — останавливает цепочку.
"""

from __future__ import annotations

import logging

from telebot import ContinueHandling

from storage import AccessStatus, FREE_DAILY_LIMIT, check_access

logger = logging.getLogger("telegram_bot.monetization")

# Признак «привратник разрешил это сообщение». Ставится фильтром на объект
# сообщения и проверяется фильтром основного хэндлера.
GATE_FLAG = "_monetization_allowed"


def make_limit_guard(bot, admin_ids: set[int] | None = None, pay_module=None):
    """Возвращает фильтр `func=` для хэндлера-привратника.

    Возвращает истинное значение, только если сообщение разрешено; при
    исчерпанном лимите отправляет предложение оплатить и возвращает None.
    """
    admins = admin_ids or set()

    def limit_guard(message):
        user = message.from_user
        if user is None:  # каналы и анонимные апдейты без юзера не считаем
            return True

        is_admin = user.id in admins
        status: AccessStatus = check_access(user.id, is_admin=is_admin)

        if status.allowed:
            # Помечаем сообщение как разрешённое: основной хэндлер проверяет эту
            # метку своим фильтром, потому что результат фильтра-привратника
            # запоминается библиотекой один раз и не может меняться.
            setattr(message, GATE_FLAG, True)

            if not is_admin and not status.is_paid and status.free_left == 0:
                # Это было последнее разрешённое сообщение: мягко предупреждаем.
                try:
                    bot.send_message(
                        message.chat.id,
                        "ℹ️ Это было ваше последнее бесплатное сообщение на сегодня. "
                        f"Завтра лимит ({FREE_DAILY_LIMIT}) обновится.",
                    )
                except Exception:  # noqa: BLE001 - предупреждение не критично
                    logger.debug("Не удалось отправить предупреждение о лимите")
            return True

        # Лимит исчерпан: отправляем предложение оплатить и НЕ пускаем к ИИ.
        logger.info("Лимит исчерпан: user_id=%s использовано=%s", user.id, status.used_today)
        try:
            if pay_module is not None:
                bot.send_message(
                    message.chat.id,
                    pay_module.limit_message(status),
                    reply_markup=pay_module.pay_keyboard(),
                )
            else:
                bot.send_message(
                    message.chat.id,
                    f"🚫 Бесплатный лимит исчерпан: {status.used_today}/{status.free_limit}. "
                    f"Лимит обновится завтра.",
                )
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось отправить сообщение о лимите")
        return None

    return limit_guard


def make_access_gate():
    """Возвращает сам хэндлер-привратник (без собственной проверки лимита).

    Он выполняется только тогда, когда фильтр `make_limit_guard` разрешил
    сообщение, и передаёт его дальше — в основной хэндлер с ИИ.
    """

    def access_gate(message):
        return ContinueHandling()

    return access_gate


def approved_filter(message) -> bool:
    """Фильтр для `func=` основного хэндлера: пропускает только разрешённые.

    Возвращает False, если привратник не пометил сообщение (лимит исчерпан
    или сообщение пришло в обход привратника) — тогда ИИ не вызывается.
    """
    return bool(getattr(message, GATE_FLAG, False))
