"""
Бот для отписей команд.

- Админы создают матчи (команды, 🔑 кто делает приват, время матча, за сколько минут до него публиковать приглашение).
- Бот сам публикует «Приглашение на отписи» в нужной группе.
- Кнопка «Отправить результаты»: игрок присылает 2 скриншота с подписью -> бот пересылает их в группу результатов.
- Назначать админов может только владелец (OWNER_ID).

Переменные окружения:
  BOT_TOKEN        токен от @BotFather                       (обязательно)
  OWNER_ID         ваш Telegram ID, только цифры              (обязательно)
  TIMEZONE         часовой пояс, по умолчанию Europe/Moscow
  POSTS_CHAT_ID    (необязательно) id группы для приглашений
  RESULTS_CHAT_ID  (необязательно) id группы для результатов
  GIST_ID, GIST_TOKEN  (необязательно) облачная копия данных
  REPORT_USER      (необязательно) куда отписываться, по умолчанию @SeriAAAA_bot
  PORT             порт для Render (подставляется сам)
"""
import copy
import html
import json
import logging
import os
import re
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("signup-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
TZ_NAME = os.getenv("TIMEZONE", "Europe/Moscow")
TZ = ZoneInfo(TZ_NAME)
REPORT_DEFAULT = os.getenv("REPORT_USER", "@SeriAAAA_bot")  # куда отписываться
GIST_ID = os.getenv("GIST_ID", "")
GIST_TOKEN = os.getenv("GIST_TOKEN", "")
DATA_FILE = "data.json"
HTML = ParseMode.HTML

# ───────────────────────── хранилище ─────────────────────────

DEFAULT_DB = {
    "admins": [],
    "users": {},
    "matches": [],
    "next_id": 1,
    "posts_chat": None,
    "results_chat": None,
    "report_user": None,
}
db = copy.deepcopy(DEFAULT_DB)
_lock = threading.Lock()


def gist_pull():
    if not (GIST_ID and GIST_TOKEN):
        return None
    try:
        req = urllib.request.Request(
            f"https://api.github.com/gists/{GIST_ID}",
            headers={
                "Authorization": f"Bearer {GIST_TOKEN}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "signup-bot",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            files = json.load(r)["files"]
        content = files.get("data.json", {}).get("content")
        return json.loads(content) if content else None
    except Exception:
        log.exception("Не удалось загрузить данные из Gist")
        return None


def gist_push(payload: str):
    try:
        body = json.dumps({"files": {"data.json": {"content": payload}}}).encode()
        req = urllib.request.Request(
            f"https://api.github.com/gists/{GIST_ID}",
            data=body,
            method="PATCH",
            headers={
                "Authorization": f"Bearer {GIST_TOKEN}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "signup-bot",
            },
        )
        urllib.request.urlopen(req, timeout=15).close()
    except Exception:
        log.exception("Не удалось сохранить данные в Gist")


def load():
    global db
    data = gist_pull()
    if data is None and os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            log.exception("Не удалось прочитать %s", DATA_FILE)
    db = {**copy.deepcopy(DEFAULT_DB), **(data or {})}


def save():
    with _lock:
        payload = json.dumps(db, ensure_ascii=False, indent=1)
        try:
            with open(DATA_FILE, "w", encoding="utf-8") as f:
                f.write(payload)
        except Exception:
            log.exception("Не удалось записать %s", DATA_FILE)
    if GIST_ID and GIST_TOKEN:
        threading.Thread(target=gist_push, args=(payload,), daemon=True).start()


# ───────────────────────── утилиты ─────────────────────────


def esc(s) -> str:
    return html.escape(str(s))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def from_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


def fmt(s: str) -> str:
    return from_iso(s).astimezone(TZ).strftime("%d.%m %H:%M")


def is_owner(uid: int) -> bool:
    return uid == OWNER_ID


def is_admin(uid: int) -> bool:
    return is_owner(uid) or uid in db["admins"]


def _env_chat(name: str):
    v = (os.getenv(name) or "").strip()
    if not v:
        return None
    return v if v.startswith("@") else int(v)  # можно @username канала или числовой ID


def posts_chat():
    return db.get("posts_chat") or _env_chat("POSTS_CHAT_ID")


def results_chat():
    return db.get("results_chat") or _env_chat("RESULTS_CHAT_ID")


def parse_when(text: str):
    """'21:30' (сегодня/завтра), '05.12 21:30' или '05.12.2026 21:30' -> datetime в TZ или None."""
    t = text.strip()
    now = datetime.now(TZ)
    try:
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", t)
        if m:
            dt = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
            return dt if dt > now else dt + timedelta(days=1)
        m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\s+(\d{1,2})[:.](\d{2})", t)
        if m:
            y = int(m[3]) if m[3] else now.year
            if y < 100:
                y += 2000
            return datetime(y, int(m[2]), int(m[1]), int(m[4]), int(m[5]), tzinfo=TZ)
    except ValueError:
        return None
    return None


def invite_text(m: dict, bot_username: str) -> str:
    target = db.get("report_user") or REPORT_DEFAULT
    key1 = " 🔑" if m["key"] == 1 else ""
    key2 = " 🔑" if m["key"] == 2 else ""
    return (
        "<b>Приглашение на отписи</b>\n\n"
        f"{esc(m['t1'])} - ✅ или ❌{key1}\n\n"
        f"{esc(m['t2'])} - ✅ или ❌{key2}\n\n"
        "🔑 — команда создаёт приватный сервер\n\n"
        f"{esc(target)} куда отписываться"
    )


def match_line(m: dict) -> str:
    if m["posted"] is True:
        st = "✅ опубликовано"
    elif m["posted"] == "skipped":
        st = "⏭ пропущено"
    else:
        st = "⏳ ждёт"
    key = {1: m["t1"], 2: m["t2"]}.get(m["key"])
    key_s = f"\n🔑 приват: {esc(key)}" if key else ""
    return (
        f"#{m['id']} <b>{esc(m['t1'])}</b> 🆚 <b>{esc(m['t2'])}</b>{key_s}\n"
        f"🕒 матч {fmt(m['start'])}, приглашение {fmt(m['publish_at'])} — {st}"
    )


def touch(update: Update):
    u = update.effective_user
    if not u:
        return
    rec = {"name": u.full_name, "username": u.username}
    if db["users"].get(str(u.id)) != rec:
        db["users"][str(u.id)] = rec
        save()


def resolve_user(arg: str):
    arg = arg.strip()
    if re.fullmatch(r"\d+", arg):
        return int(arg)
    uname = arg.lstrip("@").lower()
    for uid, u in db["users"].items():
        if (u.get("username") or "").lower() == uname:
            return int(uid)
    return None


def main_menu(uid: int) -> InlineKeyboardMarkup:
    rows = [[Btn("📸 Отправить результаты", callback_data="res")]]
    if is_admin(uid):
        rows += [
            [Btn("➕ Создать матч", callback_data="new")],
            [Btn("📋 Матчи", callback_data="list")],
            [Btn("⚙️ Настройки", callback_data="settings")],
        ]
    if is_owner(uid):
        rows.append([Btn("👑 Админы", callback_data="admins")])
    return InlineKeyboardMarkup(rows)


BACK_KB = InlineKeyboardMarkup([[Btn("⬅️ Меню", callback_data="menu")]])
CANCEL_KB = InlineKeyboardMarkup([[Btn("✖️ Отмена", callback_data="cancel")]])


async def show(update: Update, text: str, kb=None):
    q = update.callback_query
    if q:
        try:
            await q.edit_message_text(text, reply_markup=kb, parse_mode=HTML)
        except BadRequest:
            pass
    else:
        await update.effective_message.reply_text(text, reply_markup=kb, parse_mode=HTML)


async def send_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str, kb=None):
    await ctx.bot.send_message(update.effective_chat.id, text, reply_markup=kb, parse_mode=HTML)


# ───────────────────────── меню ─────────────────────────


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    touch(update)
    uid = update.effective_user.id
    role = "👑 владелец" if is_owner(uid) else ("🛠 админ" if is_admin(uid) else "игрок")
    await update.message.reply_text(
        f"Привет! Ваша роль: {role}\n\nВыберите действие:",
        reply_markup=main_menu(uid),
    )


async def on_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = q.data
    uid = q.from_user.id

    if d == "menu":
        ctx.user_data.clear()
        await show(update, "Выберите действие:", main_menu(uid))

    elif d == "list":
        if not is_admin(uid):
            return
        if not db["matches"]:
            await show(update, "Матчей пока нет.", BACK_KB)
            return
        ms = sorted(db["matches"], key=lambda m: m["start"])
        text = "📋 <b>Матчи</b>\n\n" + "\n\n".join(match_line(m) for m in ms)
        rows = [
            [Btn(f"📣 #{m['id']} сейчас", callback_data=f"pub:{m['id']}"), Btn(f"🗑 #{m['id']}", callback_data=f"del:{m['id']}")]
            for m in ms
        ]
        rows.append([Btn("⬅️ Меню", callback_data="menu")])
        await show(update, text, InlineKeyboardMarkup(rows))

    elif d.startswith("del:"):
        if not is_admin(uid):
            return
        mid = int(d[4:])
        db["matches"] = [m for m in db["matches"] if m["id"] != mid]
        save()
        q.data = "list"
        await on_cb(update, ctx)

    elif d.startswith("pub:"):
        if not is_admin(uid):
            return
        mid = int(d[4:])
        m = next((x for x in db["matches"] if x["id"] == mid), None)
        if not m:
            return
        try:
            await post_invite(ctx, m)
            m["posted"] = True
            save()
            await q.answer("Опубликовано ✅", show_alert=True)
        except Exception as e:
            await q.answer(f"Не удалось: {e}", show_alert=True)
        q.data = "list"
        await on_cb(update, ctx)

    elif d == "settings":
        if not is_admin(uid):
            return
        pc, rc = posts_chat(), results_chat()
        text = (
            "⚙️ <b>Настройки</b>\n\n"
            f"Группа приглашений: <code>{pc or 'не задана'}</code>\n"
            f"Группа результатов: <code>{rc or 'не задана'}</code>\n"
            f"Куда отписываться: {esc(db.get('report_user') or REPORT_DEFAULT)}\n"
            f"Часовой пояс: {esc(TZ_NAME)}\n\n"
            "Как настроить:\n"
            "• Добавьте бота в группу и отправьте там "
            f"<code>/setposts@{ctx.bot.username}</code> — сюда пойдут приглашения.\n"
            f"• В группе результатов отправьте <code>/setresults@{ctx.bot.username}</code>.\n"
            "• <code>/setuser @username</code> — какой юз писать в приглашении "
            "(<code>/setuser -</code> вернуть @SeriAAAA_bot)."
        )
        await show(update, text, BACK_KB)

    elif d == "admins":
        if not is_owner(uid):
            return
        await show(update, admins_text(), BACK_KB)


def admins_text() -> str:
    lines = []
    for a in db["admins"]:
        u = db["users"].get(str(a), {})
        un = f" @{u['username']}" if u.get("username") else ""
        lines.append(f"• {esc(u.get('name') or '—')}{esc(un)} — <code>{a}</code>")
    body = "\n".join(lines) if lines else "Пока нет."
    return (
        "👑 <b>Админы</b>\n\n" + body + "\n\n"
        "<code>/addadmin 123456789</code> — добавить по ID\n"
        "<code>/addadmin @username</code> — если человек уже нажимал /start в боте\n"
        "Или ответьте командой <code>/addadmin</code> на сообщение человека.\n"
        "<code>/deladmin</code> — убрать (так же).\n"
        "<code>/admins</code> — список."
    )


# ───────────────────────── админы / настройки (команды) ─────────────────────────


def target_from(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if ctx.args:
        return resolve_user(ctx.args[0])
    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        db["users"][str(u.id)] = {"name": u.full_name, "username": u.username}
        return u.id
    return None


async def cmd_addadmin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    uid = target_from(update, ctx)
    if not uid:
        await update.message.reply_text(
            "Не нашёл пользователя. Укажите числовой ID, либо пусть человек нажмёт /start в боте, "
            "либо ответьте командой на его сообщение."
        )
        return
    if uid not in db["admins"] and uid != OWNER_ID:
        db["admins"].append(uid)
    save()
    await update.message.reply_text(f"✅ Админ добавлен: <code>{uid}</code>", parse_mode=HTML)


async def cmd_deladmin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    uid = target_from(update, ctx)
    if not uid or uid not in db["admins"]:
        await update.message.reply_text("Такого админа нет в списке.")
        return
    db["admins"].remove(uid)
    save()
    await update.message.reply_text(f"✅ Админ удалён: <code>{uid}</code>", parse_mode=HTML)


async def cmd_admins(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    await update.message.reply_text(admins_text(), parse_mode=HTML)


async def _set_chat(update: Update, key: str, label: str):
    uid = update.effective_user.id
    if not is_admin(uid):
        hint = ""
        if uid == 1087968824:
            hint = "\nВы пишете как анонимный админ группы — отключите «Остаться анонимным» и повторите."
        await update.message.reply_text(
            f"⛔ Нет прав. Ваш ID: {uid}. Он должен совпадать с OWNER_ID на Render (или вы должны быть добавлены админом).{hint}"
        )
        return
    if update.effective_chat.type == "private":
        await update.message.reply_text("Эту команду нужно отправить в самой группе (бот должен в ней состоять).")
        return
    db[key] = update.effective_chat.id
    save()
    await update.message.reply_text(f"✅ Эта группа выбрана {label}.")


async def cmd_setposts(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _set_chat(update, "posts_chat", "для приглашений на отписи")


async def cmd_setresults(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _set_chat(update, "results_chat", "для результатов матчей")


async def cmd_setuser(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not ctx.args:
        cur = db.get("report_user") or REPORT_DEFAULT
        await update.message.reply_text(f"Сейчас в приглашении: {cur}\nЧтобы изменить: /setuser @username")
        return
    val = ctx.args[0]
    if val == "-":
        db["report_user"] = None
    else:
        db["report_user"] = val if val.startswith("@") else "@" + val
    save()
    await update.message.reply_text(f"✅ Теперь в приглашении: {db['report_user'] or REPORT_DEFAULT}")


# ───────────────────────── создание матча ─────────────────────────

T1, T2, KEY, WHEN, LEAD = range(5)


async def new_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer("Нет доступа", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    ctx.user_data["m"] = {}
    await show(update, "➕ <b>Новый матч</b>\n\nНазвание первой команды?", CANCEL_KB)
    return T1


async def got_t1(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["m"]["t1"] = update.message.text.strip()[:40]
    await update.message.reply_text("Название второй команды?", reply_markup=CANCEL_KB)
    return T2


async def got_t2(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = ctx.user_data["m"]
    m["t2"] = update.message.text.strip()[:40]
    kb = InlineKeyboardMarkup(
        [
            [Btn(f"🔑 {m['t1']}", callback_data="key:1")],
            [Btn(f"🔑 {m['t2']}", callback_data="key:2")],
            [Btn("Не указывать", callback_data="key:0")],
            [Btn("✖️ Отмена", callback_data="cancel")],
        ]
    )
    await update.message.reply_text("Какая команда создаёт приватный сервер (🔑)?", reply_markup=kb)
    return KEY


async def got_key(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    ctx.user_data["m"]["key"] = int(q.data.split(":")[1])
    await show(
        update,
        "Во сколько матч?\n\nФормат: <code>21:30</code> или <code>05.12 21:30</code>\n"
        f"Часовой пояс: {esc(TZ_NAME)}",
        CANCEL_KB,
    )
    return WHEN


async def got_when(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    dt = parse_when(update.message.text)
    if not dt:
        await update.message.reply_text("Не понял время. Пример: 21:30 или 05.12 21:30", reply_markup=CANCEL_KB)
        return WHEN
    if dt <= datetime.now(TZ):
        await update.message.reply_text("Это время уже прошло. Введите другое.", reply_markup=CANCEL_KB)
        return WHEN
    ctx.user_data["m"]["start"] = to_iso(dt)
    kb = InlineKeyboardMarkup(
        [
            [Btn(f"{n} мин", callback_data=f"lead:{n}") for n in (5, 10, 15, 20, 30)],
            [Btn("✖️ Отмена", callback_data="cancel")],
        ]
    )
    await update.message.reply_text(
        "За сколько минут до матча публиковать приглашение на отписи?\n"
        "Выберите кнопкой или напишите число.",
        reply_markup=kb,
    )
    return LEAD


async def got_lead_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    return await finish_match(update, ctx, int(q.data.split(":")[1]))


async def got_lead_txt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    t = update.message.text.strip()
    if not t.isdigit() or not 0 <= int(t) <= 1440:
        await update.message.reply_text("Нужно число минут от 0 до 1440.", reply_markup=CANCEL_KB)
        return LEAD
    return await finish_match(update, ctx, int(t))


async def finish_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE, lead: int):
    uid = update.effective_user.id
    d = ctx.user_data.pop("m")
    start = from_iso(d["start"])
    m = {
        "id": db["next_id"],
        "t1": d["t1"],
        "t2": d["t2"],
        "key": d.get("key", 0),
        "start": d["start"],
        "lead": lead,
        "publish_at": to_iso(start - timedelta(minutes=lead)),
        "posted": False,
        "fails": 0,
        "by": uid,
    }
    db["next_id"] += 1
    db["matches"].append(m)
    save()
    warn = ""
    if not posts_chat():
        warn = f"\n\n⚠️ Группа для приглашений не задана: отправьте <code>/setposts@{ctx.bot.username}</code> в нужной группе."
    await send_new(update, ctx, "✅ <b>Матч создан</b>\n\n" + match_line(m) + warn, main_menu(uid))
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    uid = update.effective_user.id
    if update.callback_query:
        await update.callback_query.answer()
        await show(update, "Отменено.", main_menu(uid))
    else:
        await update.message.reply_text("Отменено.", reply_markup=main_menu(uid))
    return ConversationHandler.END


# ───────────────────────── публикация приглашений ─────────────────────────


async def post_invite(ctx: ContextTypes.DEFAULT_TYPE, m: dict):
    chat = posts_chat()
    if not chat:
        raise RuntimeError("группа для приглашений не задана")
    await ctx.bot.send_message(chat, invite_text(m, ctx.bot.username), parse_mode=HTML)


async def tick(ctx: ContextTypes.DEFAULT_TYPE):
    now = now_utc()
    changed = False
    for m in list(db["matches"]):
        start = from_iso(m["start"])
        if now - start > timedelta(days=2):
            db["matches"].remove(m)
            changed = True
            continue
        if m["posted"] or now < from_iso(m["publish_at"]):
            continue
        if now > start + timedelta(minutes=30):
            m["posted"] = "skipped"
            changed = True
            continue
        try:
            await post_invite(ctx, m)
            m["posted"] = True
            changed = True
        except Exception as e:
            m["fails"] = m.get("fails", 0) + 1
            changed = True
            log.exception("Не удалось опубликовать приглашение #%s", m["id"])
            if m["fails"] >= 3:
                m["posted"] = "skipped"
                try:
                    await ctx.bot.send_message(
                        m["by"], f"⚠️ Не удалось опубликовать приглашение для матча #{m['id']}: {e}"
                    )
                except Exception:
                    pass
    if changed:
        save()


# ───────────────────────── результаты ─────────────────────────

R_PHOTOS, R_CAPTION = range(10, 12)


async def res_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not results_chat():
        await q.answer("Группа для результатов ещё не настроена. Сообщите админу.", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    touch(update)
    ctx.user_data["shots"] = []
    ctx.user_data["caption"] = None
    await show(
        update,
        "📸 <b>Отправка результатов</b>\n\n"
        "Пришлите <b>2 скриншота</b> с подписью (можно одним альбомом, подпись — к фото).\n"
        "Отправляйте как фото, не как файл.",
        CANCEL_KB,
    )
    return R_PHOTOS


async def res_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    shots = ctx.user_data.setdefault("shots", [])
    if len(shots) < 2:
        shots.append(msg.photo[-1].file_id)
    if msg.caption:
        ctx.user_data["caption"] = msg.caption
    if len(shots) < 2:
        if not msg.media_group_id:
            await msg.reply_text("Принят 1 из 2. Пришлите второй скриншот.", reply_markup=CANCEL_KB)
        return R_PHOTOS
    if ctx.user_data.get("caption"):
        return await res_send(update, ctx)
    await msg.reply_text("Теперь напишите подпись текстом (например: «Ливерпуль 3:1 Барселона»).", reply_markup=CANCEL_KB)
    return R_CAPTION


async def res_caption(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["caption"] = update.message.text
    return await res_send(update, ctx)


async def res_send(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    shots = ctx.user_data.get("shots", [])
    caption = (ctx.user_data.get("caption") or "")[:800]
    who = f'<a href="tg://user?id={u.id}">{esc(u.full_name)}</a>'
    if u.username:
        who += f" (@{esc(u.username)})"
    cap = f"{esc(caption)}\n\n👤 {who}"
    try:
        await ctx.bot.send_media_group(
            results_chat(),
            [InputMediaPhoto(shots[0], caption=cap, parse_mode=HTML), InputMediaPhoto(shots[1])],
        )
        await send_new(update, ctx, "✅ Результаты отправлены.", main_menu(u.id))
    except Exception:
        log.exception("Не удалось отправить результаты")
        await send_new(update, ctx, "⚠️ Не удалось отправить результаты. Сообщите админу.", main_menu(u.id))
    ctx.user_data.clear()
    return ConversationHandler.END


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Ошибка в обработчике", exc_info=ctx.error)


# ───────────────────────── запуск ─────────────────────────


class _Ping(BaseHTTPRequestHandler):
    def _ok(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()

    def do_GET(self):
        self._ok()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self._ok()

    def log_message(self, *args):
        pass


def keepalive():
    port = int(os.getenv("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), _Ping).serve_forever()


def main():
    if not BOT_TOKEN or not OWNER_ID:
        raise SystemExit("Задайте переменные окружения BOT_TOKEN и OWNER_ID")
    load()
    threading.Thread(target=keepalive, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).build()
    private = filters.ChatType.PRIVATE
    text_only = filters.TEXT & ~filters.COMMAND & private
    cancel_fallbacks = [
        CommandHandler("cancel", cancel),
        CallbackQueryHandler(cancel, pattern="^(cancel|menu)$"),
    ]

    app.add_handler(
        ConversationHandler(
            entry_points=[CallbackQueryHandler(new_start, pattern="^new$")],
            states={
                T1: [MessageHandler(text_only, got_t1)],
                T2: [MessageHandler(text_only, got_t2)],
                KEY: [CallbackQueryHandler(got_key, pattern=r"^key:[012]$")],
                WHEN: [MessageHandler(text_only, got_when)],
                LEAD: [
                    CallbackQueryHandler(got_lead_cb, pattern=r"^lead:\d+$"),
                    MessageHandler(text_only, got_lead_txt),
                ],
            },
            fallbacks=cancel_fallbacks,
            allow_reentry=True,
        )
    )
    app.add_handler(
        ConversationHandler(
            entry_points=[CallbackQueryHandler(res_start, pattern="^res$")],
            states={
                R_PHOTOS: [MessageHandler(filters.PHOTO & private, res_photo)],
                R_CAPTION: [MessageHandler(text_only, res_caption)],
            },
            fallbacks=cancel_fallbacks,
            allow_reentry=True,
        )
    )

    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("addadmin", cmd_addadmin))
    app.add_handler(CommandHandler("deladmin", cmd_deladmin))
    app.add_handler(CommandHandler("admins", cmd_admins))
    app.add_handler(CommandHandler("setposts", cmd_setposts))
    app.add_handler(CommandHandler("setresults", cmd_setresults))
    app.add_handler(CommandHandler("setuser", cmd_setuser))
    app.add_handler(CallbackQueryHandler(on_cb, pattern=r"^(menu|list|settings|admins|del:\d+|pub:\d+)$"))
    app.add_error_handler(on_error)

    app.job_queue.run_repeating(tick, interval=15, first=5)
    log.info("Бот запущен")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
