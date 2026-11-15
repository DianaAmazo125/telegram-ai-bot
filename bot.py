"""ИИ-ассистент в Telegram на базе DeepSeek через ProxyAPI.

Особенности:
- Telegram API ходит через локальный прокси (Happ) из BOT_PROXY;
- ответы генерирует DeepSeek (openai-совместимый клиент + ProxyAPI);
- хранится история последних 10 сообщений пользователя;
- пока модель думает, показывается статус «печатает...»;
- длинные ответы автоматически разбиваются под лимит Telegram (4096 символов).
"""

import logging
import os
from collections import defaultdict, deque

import telebot
from dotenv import load_dotenv
from telebot import apihelper

try:  # openai>=1.0
    from openai import OpenAI
except ImportError:  # pragma: no cover - подсказка при неполной установке
    OpenAI = None

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
BOT_PROXY = os.getenv("BOT_PROXY", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/v1").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "deepseek/deepseek-chat").strip()

# Лимит одного сообщения Telegram и запас под разбиение длинных ответов.
TELEGRAM_LIMIT = 4096
SAFE_CHUNK = 4000

# Сколько последних сообщений пользователя помним (по 2 записи на пару: вопрос + ответ).
HISTORY_USER_MESSAGES = 10
HISTORY_TURNS = HISTORY_USER_MESSAGES * 2
HISTORY: dict[int, deque] = defaultdict(lambda: deque(maxlen=HISTORY_TURNS))

SYSTEM_PROMPT = (
    "Ты — вежливый и полезный ИИ-ассистент в Telegram. "
    "Отвечай по-русски, кратко и по делу, используй обычный текст без Markdown-таблиц. "
    "Если не уверен в факте — честно скажи об этом."
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("telegram_bot")


def build_ai_client():
    """Создаёт клиент ProxyAPI (OpenAI-совместимый)."""
    if OpenAI is None:
        raise SystemExit("Пакет openai не установлен: pip install -r requirements.txt")
    if not OPENAI_API_KEY:
        raise SystemExit(
            "OPENAI_API_KEY не задан. Скопируйте .env.example в .env и укажите ключ ProxyAPI."
        )
    return OpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)


if not BOT_TOKEN:
    raise SystemExit(
        "BOT_TOKEN не задан. Скопируйте .env.example в .env и укажите токен бота."
    )

# Telegram API идёт через локальный прокси, если он настроен.
if BOT_PROXY:
    apihelper.proxy = {"http": BOT_PROXY, "https": BOT_PROXY}
    logger.info("Telegram API использует прокси %s", BOT_PROXY)

bot = telebot.TeleBot(BOT_TOKEN)
ai = build_ai_client()


def split_message(text: str, limit: int = SAFE_CHUNK) -> list[str]:
    """Режет длинный текст на части, не превышающие лимит Telegram."""
    text = (text or "").strip()
    if not text:
        return ["(пустой ответ)"]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        # Ищем ближайший перенос строки, затем пробел, иначе режем жёстко.
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return chunks


def send_long(chat_id: int, text: str) -> None:
    """Отправляет текст, разбивая его под лимит 4096 символов."""
    for chunk in split_message(text):
        bot.send_message(chat_id, chunk[:TELEGRAM_LIMIT])


def ask_deepseek(user_id: int, user_text: str) -> str:
    """Отправляет запрос в DeepSeek через ProxyAPI с учётом истории диалога."""
    history = HISTORY[user_id]
    history.append({"role": "user", "content": user_text})

    messages = [{"role": "system", "content": SYSTEM_PROMPT}, *history]
    try:
        response = ai.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,
            temperature=0.7,
            max_tokens=1500,
            timeout=60,
        )
        answer = (response.choices[0].message.content or "").strip()
        if not answer:
            answer = "Модель вернула пустой ответ, попробуйте переформулировать вопрос."
    except Exception as exc:  # noqa: BLE001 - показываем пользователю понятную причину
        logger.exception("Ошибка обращения к ProxyAPI")
        history.pop()  # не сохраняем неудачный вопрос в истории
        return f"⚠️ Не удалось получить ответ от ИИ: {exc}"

    history.append({"role": "assistant", "content": answer})
    return answer


@bot.message_handler(commands=["start"])
def handle_start(message) -> None:
    bot.send_message(
        message.chat.id,
        "👋 Привет! Я ИИ-ассистент на базе DeepSeek (через ProxyAPI).\n\n"
        "Что я умею:\n"
        "• отвечать на любые вопросы — просто напишите сообщение;\n"
        "• помнить контекст последних 10 сообщений диалога;\n"
        "• помогать с текстами, кодом, планами и разбором задач.\n\n"
        "Команды:\n"
        "/start — это приветствие\n"
        "/reset — очистить историю диалога\n\n"
        "Напишите вопрос — и начнём!",
    )


@bot.message_handler(commands=["reset"])
def handle_reset(message) -> None:
    HISTORY.pop(message.from_user.id, None)
    bot.send_message(
        message.chat.id,
        "🧹 История диалога очищена. Начинаем с чистого листа!",
    )


@bot.message_handler(func=lambda message: True, content_types=["text"])
def handle_text(message) -> None:
    user_text = (message.text or "").strip()
    if not user_text:
        return

    try:
        bot.send_chat_action(message.chat.id, "typing")
    except Exception:  # noqa: BLE001 - индикатор не критичен для ответа
        logger.debug("Не удалось показать статус «печатает...»")

    answer = ask_deepseek(message.from_user.id, user_text)
    send_long(message.chat.id, answer)


if __name__ == "__main__":
    logger.info("Бот подключён к прокси %s и слушает команды...", BOT_PROXY or "без прокси")
    bot.infinity_polling(timeout=30, long_polling_timeout=25)
