import asyncio
import logging
import os
import random
import string
import aiosqlite
from itertools import cycle
from typing import List

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.client.default import DefaultBotProperties
from dotenv import load_dotenv
from google import genai
from google.genai import types as genai_types

# Загрузка переменных окружения
load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_KEYS_STR = os.getenv("GEMINI_KEYS", "")
GEMINI_KEYS = [k.strip() for k in GEMINI_KEYS_STR.split(",") if k.strip()]
DB_PATH = "bot_data.db"

if not TELEGRAM_TOKEN or not GEMINI_KEYS:
    print("ОШИБКА: Проверьте токены в .env")
    exit(1)

keys_iterator = cycle(GEMINI_KEYS)
bot = Bot(token=TELEGRAM_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
MODEL_NAME = "gemini-3-flash-preview"

# ==================== БАЗА ДАННЫХ ====================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                workspace_id TEXT,
                user_name TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS workspaces (
                workspace_id TEXT PRIMARY KEY,
                creator_id INTEGER
            )
        """)
        await db.commit()

async def get_user_workspace(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT workspace_id FROM users WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None

async def get_workspace_members(workspace_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id FROM users WHERE workspace_id = ?", (workspace_id,)) as cursor:
            rows = await cursor.fetchall()
            return [r[0] for r in rows]

# ==================== ЛОГИКА GEMINI ====================
AI_PROMPT = """
Проанализируй фото (манифест, CMR, этикетки, живой груз). 
Ищи данные в графах CMR (1, 2, 3, 6-12), коды ТН ВЭД, стикеры, логотипы. 
Оценивай количество палет, тип поддонов (EUR/FIN), наличие 2-го яруса.

Соблюдай строгие правила оформления (parse_mode HTML):
1. Запрещено использовать символы #, *, жирный шрифт через **, вступления и пояснения. 
2. Между каждой позицией обязательно ставь пустую строку, чтобы карточки не сливались.
3. Перед названием каждой страны обязательно ставь её эмодзи-флаг (например: 🇮🇹 Италия, 🇩🇪 Германия, 🇸🇪 Швеция, 🇵🇱 Польша, 🇨🇿 Чехия, 🇦🇹 Австрия и т.д.).

4. Каждую позицию оформляй строго по этому шаблону (используй только HTML-тег <b> для первой строки):
<b>[№]. [Флаг страны] [Страна, город откуда] ➔ [Флаг страны] [Страна, город/города куда]</b>
📦 [кол-во палет], [вес в кг]
🔍 [Название фирмы]: [точное название груза, категория груза, либо «Вероятно: 1–2 конкретных варианта товара по профилю фирмы и весу»]

5. Логика объединения:
- Если один груз едет в несколько мест выгрузки — объединяй в одну карточку, перечисляя города назначения (с флагами стран) через запятую.
- Позиции с одинаковым маршрутом и фирмой тоже объединяй, суммируя палеты и вес.
- Запрещено писать «Не указано» — всегда указывай фирму (если есть) и предлагай наиболее вероятные варианты товара.

6. В самом конце после пустой строки обязательно добавь блок подведения итогов, сгруппировав грузы по общим категориям (например: Промышленное оборудование, Автокомпоненты, Одежда и текстиль, Продукты питания, Химия и т.д.):
📊 Итоги по рейсу (по категориям):
• [Название категории]: [Название фирмы 1] ([товар]), [Название фирмы 2] ([товар])
"""

async def analyze_image(image_bytes: bytes) -> str:
    for _ in range(len(GEMINI_KEYS)):
        current_key = next(keys_iterator)
        try:
            client = genai.Client(api_key=current_key)
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=[AI_PROMPT, genai_types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg")]
            )
            return response.text
        except Exception as e:
            if "429" in str(e): continue
            return f"⚠️ Ошибка Gemini: {e}"
    return "❌ Лимиты исчерпаны."

# ==================== УТИЛИТЫ ====================

async def safe_send_message(user_id: int, text: str):
    """Безопасная отправка длинных сообщений с разбивкой по 4000 символов"""
    if len(text) <= 4000:
        await bot.send_message(user_id, text)
        return

    lines = text.split('\n')
    current_chunk = ""
    for line in lines:
        if len(current_chunk) + len(line) + 1 > 4000:
            await bot.send_message(user_id, current_chunk)
            current_chunk = line + '\n'
        else:
            current_chunk += line + '\n'
    if current_chunk:
        await bot.send_message(user_id, current_chunk)

# ==================== ОБРАБОТЧИКИ ====================

@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 <b>Добро пожаловать в ИИ-Штурман!</b>\n\n"
        "Чтобы работать вместе с другом:\n"
        "1. Напиши /create — создай общий кабинет.\n"
        "2. Передай другу код доступа.\n"
        "3. Друг напишет /join [код] и вы будете видеть запросы друг друга!"
    )

@dp.message(Command("create"))
async def cmd_create(message: types.Message):
    ws_id = ''.join(random.choices(string.digits, k=6))
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO workspaces (workspace_id, creator_id) VALUES (?, ?)", (ws_id, message.from_user.id))
        await db.execute("INSERT OR REPLACE INTO users (user_id, workspace_id, user_name) VALUES (?, ?, ?)", 
                         (message.from_user.id, ws_id, message.from_user.first_name))
        await db.commit()
    await message.answer(f"✅ Кабинет создан! Код для друга: <code>{ws_id}</code>\nТеперь всё, что ты отправишь, увидит участник кабинета.")

@dp.message(Command("join"))
async def cmd_join(message: types.Message):
    parts = message.text.split()
    if len(parts) < 2:
        return await message.answer("Введи код, например: <code>/join 123456</code>")
    
    ws_id = parts[1]
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT workspace_id FROM workspaces WHERE workspace_id = ?", (ws_id,)) as cursor:
            if not await cursor.fetchone():
                return await message.answer("❌ Код не найден.")
        await db.execute("INSERT OR REPLACE INTO users (user_id, workspace_id, user_name) VALUES (?, ?, ?)", 
                         (message.from_user.id, ws_id, message.from_user.first_name))
        await db.commit()
    await message.answer(f"🎉 Вы успешно вошли в кабинет <code>{ws_id}</code>! Теперь вы работаете вместе.")

@dp.message(F.photo)
async def handle_photo(message: types.Message):
    user_ws = await get_user_workspace(message.from_user.id)
    user_name = message.from_user.first_name
    status = await message.reply("🔍 Читаю данные...")
    
    try:
        file = await bot.get_file(message.photo[-1].file_id)
        image_io = await bot.download_file(file.file_path)
        image_bytes = image_io.read()
        
        result = await analyze_image(image_bytes)
        
        # Удаляем статусное сообщение и шлем результат отдельно
        await status.delete()
        await safe_send_message(message.from_user.id, result)
        
        # Если есть общая сессия - шлем партнеру
        if user_ws:
            members = await get_workspace_members(user_ws)
            for m_id in members:
                if m_id != message.from_user.id:
                    # Сначала фото с короткой подписью
                    await bot.send_photo(
                        m_id, 
                        message.photo[-1].file_id, 
                        caption=f"📸 Новое фото от <b>{user_name}</b>"
                    )
                    # Затем результат анализа отдельным сообщением
                    final_text = f"👤 <b>Результат анализа для {user_name}:</b>\n\n{result}"
                    await safe_send_message(m_id, final_text)
    except Exception as e:
        try:
            await status.edit_text(f"❌ Ошибка: {e}")
        except:
            await message.answer(f"❌ Ошибка: {e}")

@dp.message(F.document)
async def handle_document(message: types.Message):
    if not message.document.mime_type or not message.document.mime_type.startswith("image/"):
        return
        
    user_ws = await get_user_workspace(message.from_user.id)
    user_name = message.from_user.first_name
    status = await message.reply("🔍 Читаю данные из файла...")
    
    try:
        file = await bot.get_file(message.document.file_id)
        image_io = await bot.download_file(file.file_path)
        image_bytes = image_io.read()
        
        result = await analyze_image(image_bytes)
        
        await status.delete()
        await safe_send_message(message.from_user.id, result)
        
        if user_ws:
            members = await get_workspace_members(user_ws)
            for m_id in members:
                if m_id != message.from_user.id:
                    # Сначала файл с короткой подписью
                    await bot.send_document(
                        m_id, 
                        message.document.file_id, 
                        caption=f"📄 Новый файл от <b>{user_name}</b>"
                    )
                    final_text = f"👤 <b>Результат анализа для {user_name}:</b>\n\n{result}"
                    await safe_send_message(m_id, final_text)
    except Exception as e:
        try:
            await status.edit_text(f"❌ Ошибка: {e}")
        except:
            await message.answer(f"❌ Ошибка: {e}")

@dp.message(F.text & ~F.text.startswith("/"))
async def handle_text_relay(message: types.Message):
    """Пересылка обычных сообщений между участниками кабинета"""
    ws_id = await get_user_workspace(message.from_user.id)
    if not ws_id: return 

    members = await get_workspace_members(ws_id)
    if len(members) < 2: return 

    user_name = message.from_user.first_name
    for m_id in members:
        if m_id != message.from_user.id:
            await bot.send_message(m_id, f"💬 <b>{user_name}:</b> {message.text}")

async def main():
    logging.basicConfig(level=logging.INFO)
    await init_db()
    print(f"Бот запущен. Модель: {MODEL_NAME}")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Бот остановлен.")
