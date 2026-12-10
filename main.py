#!/usr/bin/env python3
import asyncio
import json
import os
import re
from pathlib import Path

from aiohttp import web
from telethon import Button, TelegramClient, events, utils
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
SESSION_STRING = os.environ.get("SESSION_STRING", "").strip()

STATE_FILE = Path("state.json")
SESSION_FILE = Path("session.txt")

KEY_RE = re.compile(r"(сл[её]т|слетел|номер)", re.IGNORECASE)
PHONE_RE = re.compile(r"^\+\d{7,15}$")

STATE = {
    "stage": "wait_phone",
    "reply_text": None,
    "chat_id": None,
    "ignore_topics": [],
    "armed": False,
    "code_buf": "",
}
RUNTIME = {"phone": None, "hash": None}


def save():
    try:
        STATE_FILE.write_text(json.dumps(STATE, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print("save error:", e)


def load():
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        for k in STATE:
            if k in data:
                STATE[k] = data[k]
    except Exception as e:
        print("load error:", e)


def make_user_client():
    if SESSION_STRING:
        try:
            return TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
        except Exception:
            pass
    if SESSION_FILE.exists():
        try:
            s = SESSION_FILE.read_text(encoding="utf-8").strip()
            if s:
                return TelegramClient(StringSession(s), API_ID, API_HASH)
        except Exception:
            pass
    return TelegramClient(StringSession(), API_ID, API_HASH)


bot = TelegramClient(StringSession(), API_ID, API_HASH)
user = make_user_client()


async def say(text, kb=None):
    try:
        await bot.send_message(OWNER_ID, text, buttons=kb, link_preview=False)
    except Exception as e:
        print("say error:", e)


def code_kb():
    rows = [[Button.inline(d, f"d:{d}".encode()) for d in row] for row in ("123", "456", "789")]
    rows.append([Button.inline("0", b"d:0"), Button.inline("⌫", b"del"), Button.inline("✅ Готово", b"ok")])
    return rows


def help_text():
    return (
        "Бот отвечает в группе на сообщения со словами «слет», «слетел», «номер».\n\n"
        "/status — текущее состояние\n"
        "/reset — сбросить настройки\n\n"
        "Любое новое сообщение в ЛС заменяет текст-шаблон."
    )


def status_text():
    if STATE["stage"] in ("wait_phone", "login_code", "login_2fa"):
        return f"Стадия: вход в аккаунт ({STATE['stage']})."
    parts = [f"Стадия: {STATE['stage']}"]
    parts.append(f"Шаблон: {STATE['reply_text']!r}")
    parts.append(f"Группа: {STATE['chat_id']}")
    parts.append(f"Игнор-темы: {STATE['ignore_topics']}")
    parts.append(f"Взведён: {STATE['armed']}")
    return "\n".join(parts)


def normalize_phone(text):
    t = re.sub(r"[^\d+]", "", text)
    if t and not t.startswith("+"):
        t = "+" + t
    return t


def parse_topic(text):
    text = text.strip()
    m = re.search(r"t\.me/(?:c/)?[^/\s]+/(\d+)", text)
    if m:
        return int(m.group(1))
    if re.fullmatch(r"\d+", text):
        return int(text)
    return None


async def resolve_chat(text):
    text = text.strip()
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    m = re.search(r"t\.me/(?:c/)?([^/\s?#]+)", text)
    ref = m.group(1) if m else text
    if ref.startswith("@"):
        ref = ref[1:]
    if re.fullmatch(r"\d+", ref):
        return int("-100" + ref)
    ent = await user.get_entity(ref)
    return utils.get_peer_id(ent)


async def start_login(phone):
    try:
        sent = await user.send_code_request(phone)
    except PhoneNumberInvalidError:
        await say("Telegram не принял номер. Пришли в формате +79991234567")
        return
    except FloodWaitError as e:
        await say(f"Флуд-лимит Telegram, подожди {e.seconds} сек и пришли номер снова.")
        return
    except Exception as e:
        await say(f"Ошибка отправки кода: {e}")
        return
    RUNTIME["phone"] = phone
    RUNTIME["hash"] = sent.phone_code_hash
    STATE["code_buf"] = ""
    STATE["stage"] = "login_code"
    save()
    await say("Введи код из Telegram кнопками ниже (или просто пришли текстом):", kb=code_kb())


async def submit_code(code):
    try:
        await user.sign_in(phone=RUNTIME["phone"], code=code, phone_code_hash=RUNTIME["hash"])
    except SessionPasswordNeededError:
        STATE["stage"] = "login_2fa"
        save()
        await say("Включена двухфакторка. Пришли пароль 2FA сообщением.")
        return
    except PhoneCodeInvalidError:
        await say("Неверный код. Попробуй ещё раз.")
        return
    except PhoneCodeExpiredError:
        STATE["stage"] = "wait_phone"
        save()
        await say("Код истёк. Пришли номер заново.")
        return
    except Exception as e:
        await say(f"Ошибка входа: {e}")
        return
    await after_login()


async def submit_password(pw):
    try:
        await user.sign_in(password=pw)
    except PasswordHashInvalidError:
        await say("Неверный пароль 2FA.")
        return
    except Exception as e:
        await say(f"Ошибка входа: {e}")
        return
    await after_login()


async def after_login():
    me = await user.get_me()
    ss = StringSession.save(user.session)
    try:
        SESSION_FILE.write_text(ss, encoding="utf-8")
    except Exception:
        pass
    STATE["stage"] = "wait_text"
    STATE["armed"] = False
    save()
    await say(
        f"Вошёл как {me.first_name} (id {me.id}).\n\n"
        "Скопируй строку ниже в env-переменную SESSION_STRING на Render, чтобы сессия жила после перезапусков:\n\n"
        f"{ss}"
    )
    await say("Теперь пришли сообщение-шаблон, которым бот будет отвечать.")


@bot.on(events.NewMessage(from_users=OWNER_ID))
async def on_owner(event):
    text = (event.raw_text or "").strip()
    stage = STATE["stage"]

    if text.startswith("/"):
        cmd = text.split()[0].lower()
        if cmd == "/start":
            await say(help_text())
            return
        if cmd == "/status":
            await say(status_text())
            return
        if cmd == "/reset":
            STATE.update(stage="wait_text", reply_text=None, chat_id=None,
                         ignore_topics=[], armed=False, code_buf="")
            save()
            await say("Сбросил настройки. Пришли новый шаблон ответа.")
            return

    if stage == "wait_phone":
        phone = normalize_phone(text)
        if not PHONE_RE.match(phone):
            await say("Нужен номер в формате +79991234567")
            return
        await start_login(phone)
        return

    if stage == "login_code":
        code = re.sub(r"\D", "", text)
        if not code:
            await say("Пришли код цифрами или жми кнопки.")
            return
        await submit_code(code)
        return

    if stage == "login_2fa":
        if not text:
            await say("Пришли пароль 2FA текстом.")
            return
        await submit_password(text)
        return

    if not text:
        return

    if stage == "wait_text":
        STATE["reply_text"] = text
        STATE["stage"] = "wait_group"
        save()
        await say("Запомнил шаблон.\nТеперь пришли ID группы или канала: -1001234567890, @username или ссылку.")
        return

    if stage == "wait_group":
        try:
            chat_id = await resolve_chat(text)
        except Exception as e:
            await say(f"Не смог определить чат ({e}). Проверь, что аккаунт в нём состоит.")
            return
        STATE["chat_id"] = chat_id
        STATE["ignore_topics"] = []
        STATE["stage"] = "wait_topic1"
        save()
        await say(f"Группа: {chat_id}.\nПришли ссылку на ПЕРВУЮ тему, которую игнорировать.")
        return

    if stage == "wait_topic1":
        topic = parse_topic(text)
        if topic is None:
            await say("Нужна ссылка на тему вида https://t.me/group/123 или просто число.")
            return
        STATE["ignore_topics"] = [topic]
        STATE["stage"] = "wait_topic2"
        save()
        await say(f"Игнор: тема {topic}.\nПришли ссылку на ВТОРУЮ игнорируемую тему.")
        return

    if stage == "wait_topic2":
        topic = parse_topic(text)
        if topic is None:
            await say("Нужна ссылка на тему вида https://t.me/group/123 или просто число.")
            return
        if topic not in STATE["ignore_topics"]:
            STATE["ignore_topics"].append(topic)
        STATE["armed"] = True
        STATE["stage"] = "active"
        save()
        await say(
            f"Готово. Игнорирую темы: {STATE['ignore_topics']}.\n"
            "Мониторю остальные темы и отвечаю шаблоном на «слет/слетел/номер».\n"
            "После каждого ответа жду новый текст в ЛС."
        )
        return

    if stage in ("active", "cooldown"):
        STATE["reply_text"] = text
        STATE["armed"] = True
        STATE["stage"] = "active"
        save()
        await say("Шаблон обновлён, мониторю дальше.")


@bot.on(events.CallbackQuery(func=lambda e: e.sender_id == OWNER_ID))
async def on_cb(event):
    data = event.data.decode()
    if STATE["stage"] != "login_code":
        await event.answer("Уже не актуально")
        return
    if data == "ok":
        code = STATE["code_buf"]
        if not code:
            await event.answer("Пусто")
            return
        STATE["code_buf"] = ""
        await event.answer("Проверяю")
        await submit_code(code)
        return
    if data == "del":
        STATE["code_buf"] = STATE["code_buf"][:-1]
    elif data.startswith("d:"):
        STATE["code_buf"] += data[2:]
    await event.answer()
    try:
        await event.edit(f"Код: `{STATE['code_buf'] or '—'}`", buttons=code_kb(), parse_mode="md")
    except Exception:
        pass


@user.on(events.NewMessage())
async def on_new(event):
    if STATE["stage"] != "active" or not STATE["armed"]:
        return
    if event.out:
        return
    if not STATE["chat_id"] or event.chat_id != STATE["chat_id"]:
        return
    msg = event.message
    text = msg.raw_text or ""
    if not KEY_RE.search(text):
        return
    reply = getattr(msg, "reply_to", None)
    top = getattr(reply, "reply_to_top_id", None)
    if top is None and getattr(reply, "forum_topic", False):
        top = getattr(msg, "reply_to_msg_id", None)
    if top is not None and top in STATE["ignore_topics"]:
        return
    if not STATE["reply_text"]:
        return
    STATE["armed"] = False
    STATE["stage"] = "cooldown"
    save()
    try:
        await user.send_message(event.chat_id, STATE["reply_text"], reply_to=msg.id)
    except Exception as e:
        STATE["armed"] = True
        STATE["stage"] = "active"
        save()
        await say(f"Не смог отправить ответ: {e}")
        return
    await say(f"Ответил в теме {top if top is not None else '—'} на сообщение {msg.id}.\nЖду новый текст в ЛС.")


async def ping(request):
    return web.Response(text="ok")


async def start_web():
    app = web.Application()
    app.router.add_get("/", ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", "8080"))
    await web.TCPSite(runner, "0.0.0.0", port).start()


async def main():
    await start_web()
    await bot.start(bot_token=BOT_TOKEN)
    load()

    try:
        await user.connect()
    except Exception as e:
        print("user connect error:", e)

    if await user.is_user_authorized():
        if STATE.get("reply_text") and STATE.get("chat_id"):
            STATE["stage"] = "active"
            STATE["armed"] = True
            save()
            await say("Сессия жива, настройки восстановлены. Мониторю дальше.")
        else:
            STATE["stage"] = "wait_text"
            save()
            await say("Сессия жива. Пришли сообщение-шаблон для ответов.")
    else:
        STATE["stage"] = "wait_phone"
        save()
        await say("Нет активной сессии. Пришли номер телефона в формате +79991234567")

    await asyncio.gather(
        bot.run_until_disconnected(),
        user.run_until_disconnected(),
    )


if __name__ == "__main__":
    asyncio.run(main())
