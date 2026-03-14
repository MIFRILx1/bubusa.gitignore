import os
import asyncio
import datetime
import json
import re
from typing import Optional, Dict, Any

import aiosqlite
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import BufferedInputFile
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

from telethon import TelegramClient
from telethon.tl.types import Channel, Chat, User
from telethon.errors import (
    UsernameNotOccupiedError,
    UsernameInvalidError,
    ChannelPrivateError,
    UserPrivacyRestrictedError
)

# --------------------
# CONFIG (ПОЛНАЯ)
# --------------------
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_ID_raw = os.getenv("API_ID")
API_HASH = os.getenv("API_HASH")

# 🔧 ПРОВЕРКА
missing_vars = []
if not BOT_TOKEN: missing_vars.append("BOT_TOKEN")
if not API_ID_raw: missing_vars.append("API_ID")
if not API_HASH: missing_vars.append("API_HASH")

if missing_vars:
    print("\n🚨 Создайте .env файл:")
    for var in missing_vars:
        print(f"{var}=your_value_here")
    input("Нажмите Enter...")
    exit(1)

try:
    API_ID = int(API_ID_raw)
except:
    print("🚨 API_ID должен быть ЧИСЛОМ!")
    exit(1)

# ✅ ОБЪЕКТЫ
bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
client = TelegramClient("session", API_ID, API_HASH)
DB_FILE = "telegram_analyzer.db"  # ← ГЛАВНОЕ!

print("✅ Конфигурация OK!")
print(f"   API_ID: {API_ID}")

# FSM для ввода username
class CheckStates(StatesGroup):
    waiting_username = State()

# --------------------
# DATABASE
# --------------------
async def init_db():
    """Инициализация базы данных"""
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS scans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                result TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(username, created_at)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_username ON scans(username)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_created_at ON scans(created_at)")
        await db.commit()

async def save_scan(username: str, result: Dict[str, Any]):
    """Сохранение результата сканирования"""
    async with aiosqlite.connect(DB_FILE) as db:
        await db.execute("""
            INSERT OR REPLACE INTO scans(username, result, created_at)
            VALUES(?, ?, ?)
        """, (username, json.dumps(result), str(datetime.datetime.now())))
        await db.commit()

async def get_recent_scans(limit: int = 5) -> list:
    """Получение последних сканирований"""
    async with aiosqlite.connect(DB_FILE) as db:
        cursor = await db.execute(
            "SELECT username, result FROM scans ORDER BY created_at DESC LIMIT ?",
            (limit,)
        )
        return await cursor.fetchall()

# --------------------
# VALIDATION
# --------------------
def validate_username(username: str) -> bool:
    """Валидация username"""
    return bool(re.match(r'^[a-zA-Z0-9_]{5,32}$', username))

# --------------------
# PROFILE ANALYSIS
# --------------------
async def analyze_profile(username: str) -> Optional[Dict[str, Any]]:
    """Анализ профиля пользователя"""
    try:
        user = await client.get_entity(username)

        if isinstance(user, User):
            return {
                "id": user.id,
                "username": user.username,
                "first_name": user.first_name,
                "last_name": user.last_name or "",
                "full_name": f"{user.first_name or ''} {user.last_name or ''}".strip(),
                "bot": user.bot,
                "verified": user.verified,
                "premium": getattr(user, "premium", False),
                "phone_calls_available": getattr(user, "phone_calls_available", False),
                "phone_calls_private": getattr(user, "phone_calls_private", False)
            }
        return None
    except (UsernameNotOccupiedError, UsernameInvalidError, UserPrivacyRestrictedError):
        return None
    except Exception as e:
        print(f"Ошибка анализа профиля {username}: {e}")
        return None

# --------------------
# MESSAGE ANALYSIS
# --------------------
async def analyze_messages(username: str) -> Dict[str, int]:
    """Анализ сообщений"""
    stats = {
        "total": 0,
        "links": 0,
        "mentions": 0,
        "media": 0,
        "avg_chars": 0,
        "days_active": 0
    }

    try:
        messages = []
        async for msg in client.iter_messages(username, limit=200):
            messages.append(msg)

        if not messages:
            return stats

        stats["total"] = len(messages)
        first_date = min(msg.date for msg in messages if msg.date)
        last_date = max(msg.date for msg in messages if msg.date)
        stats["days_active"] = (last_date - first_date).days + 1 if first_date and last_date else 0

        texts = []
        for msg in messages:
            if msg.text:
                texts.append(msg.text)
                stats["avg_chars"] += len(msg.text)

                if re.search(r'http[s]?://', msg.text, re.IGNORECASE):
                    stats["links"] += 1
                if '@' in msg.text:
                    stats["mentions"] += 1
            elif msg.media:
                stats["media"] += 1

        if texts:
            stats["avg_chars"] = round(stats["avg_chars"] / len(texts), 1)

        return stats

    except (ChannelPrivateError, UserPrivacyRestrictedError):
        stats["private"] = True
        return stats
    except Exception as e:
        print(f"Ошибка анализа сообщений {username}: {e}")
        return stats

# --------------------
# CHANNEL ANALYSIS
# --------------------
async def analyze_channel(username: str) -> Optional[Dict[str, Any]]:
    """Анализ канала/группы"""
    try:
        entity = await client.get_entity(username)
        if isinstance(entity, (Channel, Chat)):
            participants_count = getattr(entity, 'participants_count', 0)
            return {
                "title": entity.title,
                "id": entity.id,
                "type": "channel" if isinstance(entity, Channel) else "chat",
                "participants": participants_count,
                "broadcast": getattr(entity, 'broadcast', False),
                "megagroup": getattr(entity, 'megagroup', False)
            }
        return None
    except (ChannelPrivateError, UsernameNotOccupiedError):
        return None
    except Exception as e:
        print(f"Ошибка анализа канала {username}: {e}")
        return None

# --------------------
# REPUTATION SYSTEM
# --------------------
def calculate_reputation(profile: Optional[Dict], stats: Dict) -> Dict[str, Any]:
    """Расчет репутации"""
    score = 50

    # Профиль
    if profile:
        score += 15
        if profile.get("verified"):
            score += 25
        if profile.get("premium"):
            score += 10
        if profile["bot"]:
            score -= 35
        if profile.get("phone_calls_private"):
            score -= 10

    # Активность
    if stats.get("total", 0) > 100:
        score += 15
    elif stats.get("total", 0) > 30:
        score += 8

    if stats.get("days_active", 0) > 30:
        score += 10

    # Риски
    if stats.get("links", 0) / max(stats.get("total", 1), 1) > 0.3:
        score -= 20
    if stats.get("mentions", 0) / max(stats.get("total", 1), 1) > 0.4:
        score -= 15

    score = max(0, min(100, score))

    risk_level = "LOW" if score >= 70 else "MEDIUM" if score >= 40 else "HIGH"

    return {
        "score": score,
        "risk": risk_level,
        "factors": {
            "profile": bool(profile),
            "activity": stats.get("total", 0) > 10,
            "suspicious_links": stats.get("links", 0) / max(stats.get("total", 1), 1) > 0.3
        }
    }

# --------------------
# BOT COMMANDS
# --------------------
@dp.message(Command("start"))
async def start_cmd(message: types.Message):
    text = """
🔍 **Telegram Public Analyzer**

Анализирую публичные профили, каналы и чаты Telegram.

**Команды:**
- `/check @username` - Анализ профиля
- `/history` - Последние проверки
- `/help` - Помощь

**Пример:** `/check @durov`
    """
    await message.answer(text, parse_mode="Markdown")

@dp.message(Command("help"))
async def help_cmd(message: types.Message):
    text = """
**Как пользоваться:**

1. Убедитесь, что профиль/канал **публичный**
2. Используйте команду: `/check @username`
3. Получите полный анализ с рейтингом доверия

**Что анализируется:**
✅ Профиль (бот/проверенный/премиум)
✅ Активность сообщений
📊 Статистика ссылок/упоминаний
🎯 Рейтинг доверия (0-100)
⚠️ Уровень риска
    """
    await message.answer(text, parse_mode="Markdown")

@dp.message(Command("check"))
async def check_cmd(message: types.Message, state: FSMContext):
    args = message.text.split()
    if len(args) < 2:
        await message.answer("❌ Укажите username!\n\n**Пример:** `/check @username`", parse_mode="Markdown")
        await state.set_state(CheckStates.waiting_username)
        return

    username = args[1].replace("@", "")
    if not validate_username(username):
        await message.answer("❌ Неверный формат username!")
        return

    await message.answer(f"🔄 Анализирую @{username}...")
    await perform_analysis(message, username)

@dp.message(CheckStates.waiting_username)
async def process_username_state(message: types.Message, state: FSMContext):
    username = message.text.strip().replace("@", "")
    if not validate_username(username):
        await message.answer("❌ Неверный формат username!")
        return
    await message.answer(f"🔄 Анализирую @{username}...")
    await perform_analysis(message, username)
    await state.clear()

@dp.message(Command("history"))
async def history_cmd(message: types.Message):
    scans = await get_recent_scans(10)
    if not scans:
        await message.answer("📋 История пуста")
        return

    text = "📋 **Последние проверки:**\n\n"
    for username, result_json in scans:
        try:
            result = json.loads(result_json)
            score = result.get("reputation", {}).get("score", "N/A")
            risk = result.get("reputation", {}).get("risk", "N/A")
            text += f"• @{username} — {score}/100 ({risk})\n"
        except:
            text += f"• @{username} — данные недоступны\n"

    await message.answer(text, parse_mode="Markdown")

async def perform_analysis(message: types.Message, username: str):
    """Выполнение полного анализа"""
    try:
        profile = await analyze_profile(username)
        stats = await analyze_messages(username)
        channel = await analyze_channel(username)
        reputation_data = calculate_reputation(profile, stats)

        result = {
            "username": username,
            "profile": profile,
            "stats": stats,
            "channel": channel,
            "reputation": reputation_data,
            "analyzed_at": str(datetime.datetime.now())
        }

        await save_scan(username, result)

        # Формирование красивого отчета
        report = await format_report(result)
        await message.answer(report, parse_mode="Markdown")

    except Exception as e:
        await message.answer(f"❌ Ошибка анализа: {str(e)}")
        print(f"Критическая ошибка: {e}")

async def format_report(result: Dict) -> str:
    """Форматирование отчета"""
    username = result["username"]
    profile = result["profile"]
    stats = result["stats"]
    channel = result["channel"]
    rep = result["reputation"]

    # Эмодзи для риска
    risk_emojis = {"HIGH": "🔴", "MEDIUM": "🟡", "LOW": "🟢"}
    emoji = risk_emojis.get(rep["risk"], "⚪")

    text = f"""
{emoji} **Анализ @{username}**

**🎯 Рейтинг доверия:** `{rep["score"]}/100`
**⚠️ Уровень риска:** `{rep["risk"]}`
"""

    if profile:
        bot_status = "🤖 Бот" if profile["bot"] else "👤 Пользователь"
        verified = "✅ Проверенный" if profile["verified"] else ""
        premium = "⭐ Премиум" if profile["premium"] else ""

        text += f"""
**👤 Профиль:**
`{profile["full_name"] or 'Без имени'}`
{bot_status} {verified} {premium}
"""

    text += f"""
**📊 Статистика сообщений:**
- Всего: `{stats.get("total", 0)}`
- Ссылки: `{stats.get("links", 0)}`
- Упоминания: `{stats.get("mentions", 0)}`
- Медиа: `{stats.get("media", 0)}`
- Дней активности: `{stats.get("days_active", 0)}`
"""

    if channel:
        text += f"""
**🏢 Канал/Группа:**
`{channel["title"]}`
Участников: `{channel.get("participants", 0)}`
"""

    text += f"""
**📈 Факторы оценки:**
- Профиль: {'✅' if rep["factors"]["profile"] else '❌'}
- Активность: {'✅' if rep["factors"]["activity"] else '❌'}
- Подозрительные ссылки: {'⚠️' if rep["factors"]["suspicious_links"] else '✅'}
"""

    return text.strip()

# --------------------
# MAIN (100% Windows совместимая)
# --------------------
import sys
import asyncio
import os

async def main():
    # Инициализация
    await init_db()
    await client.start()
    print("🚀 Bot запущен!")
    print("📊 База данных инициализирована")

    # 🔥 WINDOWS FIX - ДО polling!
    if sys.platform == "win32":
        print("🔧 Windows: Установка SelectorEventLoop...")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    print("🎯 Бот готов! Найдите его в Telegram.")
    print("📱 Команды: /start, /check @username")

    # Запуск
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        # 🔥 ГЛАВНЫЙ FIX для Windows
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n👋 Остановка...")
    except Exception as e:
        print(f"❌ Ошибка: {e}")
