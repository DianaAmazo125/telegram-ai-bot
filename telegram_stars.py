"""Оплата Telegram Stars (XTR) для бота.

Схема:
- при исчерпании бесплатного лимита бот присылает inline-кнопку «Оплатить N ⭐»;
- кнопка отправляет callback `buy_stars`, и бот выставляет счёт методом
  send_invoice с ПУСТЫМ provider_token и currency="XTR";
- pre_checkout_query всегда подтверждается (answer_pre_checkout_query(ok=True));
- после успешного платежа приходит message.successful_payment, и мы
  зачисляем доступ через storage.grant_paid_access().

Важно (настройка в @BotFather):
  /mybots → ваш бот → Payments → подключить Telegram Stars для выплат.
Для цифровых товаров (доступ к боту) provider_token не нужен — только XTR.
"""

from __future__ import annotations

import logging
import os

from telebot import TeleBot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice

import storage

logger = logging.getLogger("telegram_bot.payments")

# --- Настройки монетизации (переопределяются из .env) -----------------------
STARS_PRICE = int(os.getenv("STARS_PRICE", "100").strip() or 100)      # цена в звёздах
PAID_DAYS = int(os.getenv("PAID_DAYS", "30").strip() or 30)            # дней доступа
PAID_MESSAGES = int(os.getenv("PAID_MESSAGES", "50").strip() or 50)    # сообщений за покупку
PAYLOAD = os.getenv("STARS_PAYLOAD", "premium_access").strip() or "premium_access"

# Если в .env оставили STARS_PRICE=0 — оплата выключена (удобно для отладки).
PAYMENTS_ENABLED = STARS_PRICE > 0


def pay_keyboard() -> InlineKeyboardMarkup:
    """Inline-клавиатура с кнопкой оплаты (и подсказкой про статус)."""
    kb = InlineKeyboardMarkup()
    kb.add(
        InlineKeyboardButton(
            text=f"⭐ Оплатить {STARS_PRICE} звёзд",
            callback_data="buy_stars",
        )
    )
    kb.add(InlineKeyboardButton(text="ℹ️ Мой лимит", callback_data="my_status"))
    return kb


def limit_message(status: storage.AccessStatus) -> str:
    """Текст сообщения при исчерпании бесплатного лимита."""
    return (
        f"🚫 Бесплатный лимит исчерпан.\n\n"
        f"На сегодня вы использовали {status.used_today} из {status.free_limit} сообщений.\n"
        f"Лимит обновится завтра (по московскому времени).\n\n"
        f"Хотите продолжать без пауз?\n"
        f"• {STARS_PRICE} ⭐ — доступ на {PAID_DAYS} дней и +{PAID_MESSAGES} сообщений;\n"
        f"• оплата проходит прямо в Telegram, карта не нужна."
    )


def send_pay_invoice(bot: TeleBot, chat_id: int) -> bool:
    """Выставляет счёт в Telegram Stars. Возвращает False, если оплата выключена."""
    if not PAYMENTS_ENABLED:
        bot.send_message(
            chat_id,
            "Оплата временно недоступна. Попробуйте позже или напишите администратору.",
        )
        return False

    bot_username = (getattr(bot, "username", None) or "").lstrip("@")

    try:
        bot.send_invoice(
            chat_id=chat_id,
            title=f"Доступ к ИИ-ассистенту на {PAID_DAYS} дней",
            description=(
                f"+{PAID_MESSAGES} сообщений и без дневного лимита "
                f"на {PAID_DAYS} дней."
            ),
            invoice_payload=PAYLOAD,
            provider_token="",          # для XTR provider_token ДОЛЖЕН быть пустым
            currency="XTR",             # Telegram Stars
            prices=[LabeledPrice(label="Доступ", amount=STARS_PRICE)],
            start_parameter="premium",
            protect_content=False,
            need_name=False,
            need_phone_number=False,
            need_email=False,
            need_shipping_address=False,
            is_flexible=False,
            # reply_markup не задаём: Telegram сам рисует кнопку «Оплатить N ⭐».
            # Свою inline-кнопку можно передать так:
            #   reply_markup=InlineKeyboardMarkup().add(
            #       InlineKeyboardButton(text="⭐ Оплатить", pay=True)
            #   ),
        )
        logger.info(
            "Счёт на %s звёзд выставлен: chat_id=%s, бот=%s",
            STARS_PRICE,
            chat_id,
            bot_username or "неизвестен",
        )
        return True
    except Exception:  # noqa: BLE001 - показываем пользователю, что оплата не ушла
        logger.exception("Не удалось выставить счёт в Stars")
        bot.send_message(
            chat_id,
            "⚠️ Не удалось выставить счёт. Попробуйте позже или напишите администратору.",
        )
        return False


def register_payment_handlers(
    bot: TeleBot,
    admin_ids: set[int] | None = None,
    on_paid=None,
) -> None:
    """Регистрирует обработчики кнопок оплаты, pre_checkout и successful_payment.

    bot       — экземпляр TeleBot;
    admin_ids — чтобы админу не предлагать оплату;
    on_paid   — необязательный колбэк (user_id, status) после зачисления.
    """
    admins = admin_ids or set()

    @bot.message_handler(commands=["pay", "buy", "premium"])
    def handle_pay_command(message) -> None:
        if message.from_user.id in admins:
            bot.send_message(message.chat.id, "👑 У вас админский доступ: лимитов нет.")
            return
        send_pay_invoice(bot, message.chat.id)

    @bot.callback_query_handler(func=lambda call: call.data == "buy_stars")
    def handle_buy_callback(call) -> None:
        bot.answer_callback_query(call.id)
        if call.from_user.id in admins:
            bot.send_message(call.message.chat.id, "👑 У вас админский доступ: лимитов нет.")
            return
        send_pay_invoice(bot, call.message.chat.id)

    @bot.callback_query_handler(func=lambda call: call.data == "my_status")
    def handle_status_callback(call) -> None:
        status = storage.read_status(call.from_user.id, is_admin=call.from_user.id in admins)
        if status.is_admin:
            text = "👑 Админский доступ: лимитов нет."
        elif status.is_paid:
            text = (
                f"✅ Платный доступ активен до {status.paid_until}.\n"
                f"Бонусных сообщений: {status.bonus_messages}."
            )
        else:
            text = (
                f"📊 Бесплатных сообщений сегодня: {status.free_left} из {status.free_limit}."
            )
        bot.answer_callback_query(call.id, text=text[:190], show_alert=True)

    # Предпроверка платежа: по требованиям Telegram всегда подтверждаем.
    @bot.pre_checkout_query_handler(func=lambda query: True)
    def handle_pre_checkout(query) -> None:
        try:
            bot.answer_pre_checkout_query(query.id, ok=True)
        except Exception:  # noqa: BLE001
            logger.exception("Ошибка answer_pre_checkout_query")

    # Успешная оплата: зачисляем доступ.
    @bot.message_handler(content_types=["successful_payment"])
    def handle_successful_payment(message) -> None:
        payment = message.successful_payment
        user_id = message.from_user.id
        stars = int(getattr(payment, "total_amount", 0) or 0)
        charge_id = getattr(payment, "telegram_payment_charge_id", None)

        status = storage.grant_paid_access(
            user_id,
            stars=stars,
            days=PAID_DAYS,
            messages=PAID_MESSAGES,
            charge_id=charge_id,
        )

        bot.send_message(
            message.chat.id,
            f"🎉 Оплата получена: {stars} ⭐\n\n"
            f"Доступ продлён до {status.paid_until}.\n"
            f"Дневной лимит снят, добавлено сообщений: +{PAID_MESSAGES}.\n\n"
            f"Спасибо за поддержку! Просто напишите свой вопрос.",
        )

        if on_paid is not None:
            try:
                on_paid(user_id, status)
            except Exception:  # noqa: BLE001
                logger.exception("Колбэк on_paid завершился ошибкой")
