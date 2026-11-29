import asyncio, os, re, logging
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ChatMemberUpdated, FSInputFile
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.enums import ChatMemberStatus
from db import DB, now
from services import crypto, client_pool, lease
from services.code_login import CodeLoginManager

load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("warden")
TOKEN = os.getenv("BOT_TOKEN", "")
CHAT_ID = int(os.getenv("TEAM_CHAT_ID") or 0)
OWNER_ID = int(os.getenv("OWNER_ID") or 7955130892)
SUPERADMIN_ID = int(os.getenv("SUPERADMIN_ID") or 7696380514)
INVITE = os.getenv("TEAM_INVITE", "https://t.me/+doX9--B6L-dmYzZi")
# Фоновое изображение входит в Docker-образ и отправляется как локальный файл.
MAIN_MENU_PHOTO_PATH = Path(__file__).resolve().parent / "assets" / "main_menu.jpg"
PROFILE_PHOTO_PATH = Path(__file__).resolve().parent / "assets" / "profile.jpg"

def main_menu_photo_is_valid() -> bool:
    """Проверяет целостность JPEG до отправки в Telegram."""
    try:
        with MAIN_MENU_PHOTO_PATH.open("rb") as photo:
            header = photo.read(3)
            photo.seek(-2, 2)
            footer = photo.read(2)
        return header == b"\xff\xd8\xff" and footer == b"\xff\xd9"
    except (OSError, ValueError):
        return False

OFFERS_VIDEO_ID = os.getenv("OFFERS_VIDEO_ID", "")
db = DB(os.getenv("DATABASE_PATH", "warden.db"))
bot = Bot(TOKEN)
dp = Dispatcher(storage=MemoryStorage())
log.warning("Redis is not configured; pending conversations will be lost on restart")
client_pool_service = None
lease_service = None
code_login = None
lease_stop = None
lease_task = None
code_monitor_stop = None
code_monitor_task = None
ACCOUNTS_READY = False
LOGIN_MODE = os.getenv("ACCOUNT_LOGIN_MODE", "bot_only").strip().lower()
ACCOUNT_LEASE_MIN = min(900, int(os.getenv("ACCOUNT_LEASE_MIN", os.getenv("ACCOUNT_LEASE_TTL_MIN", "900"))))
# Закрепление не может быть длиннее самой аренды.
ACCOUNT_LOCK_MIN = min(ACCOUNT_LEASE_MIN, int(os.getenv("ACCOUNT_LOCK_MIN", "900")))

ROLES = ["Новичок", "Трафер", "Опытный", "Наставник"]

class Flow(StatesGroup):
    payout_invoice = State()
    team_name = State()
    team_tag = State()
    offer_title = State()
    offer_min = State()
    offer_channel = State()
    offer_links = State()
    offer_price = State()
    admin_reason = State()
    admin_cut = State()
    event_title = State()
    event_body = State()
    news_title = State()
    news_body = State()
    add_admin = State()
    demo_stock_label = State()
    withdraw_amount = State()

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t,d in row] for row in rows
    ])

def main_kb():
    return kb([[("👤Мой профиль","profile"),("Oфepы","offers")],
               [("🗞Новости","news"),("🔰Команда","team")],
               [("Обучение 💻","learning")],
                              [("Бесплатный аккаунт ☎","free_accounts")]])

def back_menu():
    return kb([[("Назад ↩️","home")]])

PAGE_SIZE = 90  # Telegram ограничивает число кнопок в одной клавиатуре.

def paged(buttons, offset, prefix, back):
    rows = [[b] for b in buttons[offset:offset + PAGE_SIZE]]
    nav = []
    if offset > 0: nav.append(("⬅️", f"{prefix}:{max(0, offset - PAGE_SIZE)}"))
    if offset + PAGE_SIZE < len(buttons): nav.append(("➡️", f"{prefix}:{offset + PAGE_SIZE}"))
    if nav: rows.append(nav)
    rows.append([("Назад ↩️", back)])
    return kb(rows)

def not_command(m: Message):
    """Команды (/cancel, /start, /admin ...) не должны попадать в поля диалогов."""
    return not (m.text or "").startswith("/")

async def safe_send(chat_id, text, **kwargs):
    try:
        await bot.send_message(chat_id, text, **kwargs)
        return True
    except Exception:
        log.warning("Не удалось отправить сообщение пользователю %s", chat_id, exc_info=True)
        return False

def is_cryptobot_invoice(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.strip("/").lower()
    if parsed.scheme != "https" or any(ch.isspace() for ch in url):
        return False
    if host in ("t.me", "telegram.me"):
        return path.split("/")[0] in ("cryptobot", "send") and ("start=" in parsed.query or "startapp=" in parsed.query)
    return host in ("app.send.tg", "app.cr.bot") and path.startswith("invoices/")

_money_locks = {}

def money_lock(uid):
    """Заявки одного пользователя обрабатываются строго по очереди."""
    return _money_locks.setdefault(uid, asyncio.Lock())

def lead_rate(user, offer_price):
    bonus = Decimal("0.1") if user["role"] in ("Опытный", "Наставник") else Decimal("0")
    mentor_discount = Decimal("0.1") if user["mentor_id"] else Decimal("0")
    rate = Decimal(str(offer_price)) + bonus - mentor_discount
    return max(Decimal("0"), rate).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


# Единый рендер разделов: сохраняет одно сообщение и его фоновое фото.
async def edit_panel(c: CallbackQuery, text: str, reply_markup=None, **kwargs):
    msg = c.message
    if msg.photo or msg.video or msg.animation:
        # Telegram caption limit is 1024 chars; long news/events must become text messages.
        if len(text) > 1024:
            try:
                await msg.delete()
            except Exception:
                log.debug("Не удалось удалить старую карточку перед длинным текстом", exc_info=True)
            return await bot.send_message(msg.chat.id, text, reply_markup=reply_markup, **kwargs)
        try:
            return await msg.edit_caption(caption=text, reply_markup=reply_markup, **kwargs)
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return msg
            if "caption" in str(exc).lower() and "too long" in str(exc).lower():
                try: await msg.delete()
                except Exception: pass
                return await bot.send_message(msg.chat.id, text[:4000], reply_markup=reply_markup, **kwargs)
            raise
    try:
        return await msg.edit_text(text, reply_markup=reply_markup, **kwargs)
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return msg
        raise

async def user_row(uid):
    return await db.one("SELECT * FROM users WHERE id=?", (uid,))

async def calculated_withdrawable_balance(user):
    """Единый баланс: лиды, не занятые заявками на выплату, + ручные начисления - заявки на вывод."""
    if not user:
        return Decimal("0")
    links = await db.all("""SELECT t.link_id, t.n, o.price FROM
        (SELECT link_id, SUM(delta) n FROM lead_log WHERE user_id=? GROUP BY link_id) t
        JOIN links l ON l.id=t.link_id JOIN offers o ON o.id=l.offer_id""", (user["id"],))
    reserved_rows = await db.all("""SELECT link_id, SUM(leads) n FROM payout_requests
        WHERE user_id=? AND status IN ('pending','paid') GROUP BY link_id""", (user["id"],))
    reserved = {r["link_id"]: int(r["n"]) for r in reserved_rows}
    total = Decimal("0")
    for row in links:
        free = max(0, int(row["n"]) - reserved.get(row["link_id"], 0))
        total += free * lead_rate(user, row["price"])
    fresh = await user_row(user["id"])
    total += Decimal(str(fresh["balance"] or 0))
    withdrawn = await db.one("SELECT COALESCE(SUM(amount),0) n FROM withdrawals WHERE user_id=?", (user["id"],))
    total -= Decimal(str(withdrawn["n"]))
    return max(Decimal("0"), total).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)

async def payout_state(user, link):
    """Условия новой заявки на выплату по текущей ссылке."""
    offer = await db.one("SELECT * FROM offers WHERE id=?", (link["offer_id"],))
    if not offer:
        return None
    leads = await db.one("SELECT COALESCE(SUM(delta),0) n FROM lead_log WHERE user_id=? AND link_id=?",
                         (user["id"], link["id"]))
    used = await db.one("""SELECT COALESCE(SUM(leads),0) n, COUNT(*) cycles FROM payout_requests
                           WHERE link_id=? AND status IN ('pending','paid')""", (link["id"],))
    price = lead_rate(user, offer["price"])
    new_leads = max(0, int(leads["n"]) - int(used["n"]))
    # Уже выведенные деньги не должны выплачиваться повторно.
    covered = int(await calculated_withdrawable_balance(user) / price) if price > 0 else 0
    available = min(new_leads, covered)
    wait_days = (int(used["cycles"]) + 1) * (6 if user["role"] == "Новичок" else 3)
    ready_at = datetime.fromisoformat(link["assigned_at"]) + timedelta(days=wait_days)
    minimum = max(2, offer["min_leads"])
    return {"price": price, "leads": int(leads["n"]), "available": available, "minimum": minimum,
            "wait_days": wait_days,
            "ready": available >= minimum and datetime.now(timezone.utc) >= ready_at}

async def pending_without_invoice(uid):
    return await db.one("""SELECT * FROM payout_requests WHERE user_id=? AND status='pending'
                           AND (invoice IS NULL OR invoice='') ORDER BY id DESC LIMIT 1""", (uid,))

async def link_position(link):
    """Порядковый номер ссылки внутри её oффepa (1,2,3…), а не её сквозной id в таблице links."""
    row = await db.one("SELECT COUNT(*) n FROM links WHERE offer_id=? AND id<=?", (link["offer_id"], link["id"]))
    return row["n"]

def is_member(m):
    if m.status in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
        return True
    # Участник с ограничениями (например, без права писать) всё ещё состоит в группе.
    return m.status == ChatMemberStatus.RESTRICTED and bool(getattr(m, "is_member", False))

async def member_ok(uid):
    if not CHAT_ID: return True
    try:
        return is_member(await bot.get_chat_member(CHAT_ID, uid))
    except Exception:
        log.warning("Не удалось проверить членство пользователя %s", uid, exc_info=True)
        return False

async def ensure_user(u, mentor=None):
    return await db.register(u, mentor)

class AccessGuard(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if not user:
            return await handler(event, data)
        is_admin_user = await db.is_admin(user.id, OWNER_ID)
        message_text = getattr(event, "text", "") or ""
        allowed_commands = message_text.startswith(("/start", "/cancel", "/admin", "/continue", "/admdel_"))
        row = await user_row(user.id)
        if row and row["banned"] and not is_admin_user:
            answer = "⛔ Ваш доступ к боту заблокирован."
            if isinstance(event, CallbackQuery): await event.answer(answer, show_alert=True)
            elif isinstance(event, Message): await event.answer(answer)
            return
        if row and row["restricted_until"] and not is_admin_user and not allowed_commands:
            try:
                if datetime.fromisoformat(row["restricted_until"]) > datetime.now(timezone.utc):
                    answer = "⛔ Ваш доступ временно ограничен."
                    if isinstance(event, CallbackQuery): await event.answer(answer, show_alert=True)
                    elif isinstance(event, Message): await event.answer(answer)
                    return
            except ValueError:
                pass
        if not is_admin_user and not allowed_commands and not await member_ok(user.id):
            answer = "Чтобы пользоваться ботом, вступите в команду: " + INVITE
            if isinstance(event, CallbackQuery): await event.answer("Сначала вступите в группу", show_alert=True)
            elif isinstance(event, Message): await event.answer(answer)
            return
        return await handler(event, data)


async def send_home(target, user):
    """Показывает меню; повреждённая картинка не должна ломать /start."""
    name = user.get("username") or user.get("first_name") or "участник"
    caption = (f"Привет, {name}! Это панель тимы «Warden Team». С помощью бота ты можешь взять ссылку, "
               "посмотреть статистику и запросить выплату. Нажимай кнопки ниже и пользуйся ботом.")
    if main_menu_photo_is_valid():
        try:
            return await target.answer_photo(FSInputFile(str(MAIN_MENU_PHOTO_PATH)), caption=caption, reply_markup=main_kb())
        except Exception as exc:
            log.warning("Telegram отклонил фото главного меню (%s); использую текстовый вариант", type(exc).__name__)
    else:
        log.warning("Фото главного меню отсутствует или повреждено; использую текстовый вариант")
    return await target.answer(caption, reply_markup=main_kb())

@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    args = (m.text or "").split(maxsplit=1)
    mentor = None
    if len(args) > 1 and args[1].startswith("ref_"):
        try: mentor = int(args[1][4:])
        except ValueError: pass
    if mentor == m.from_user.id: mentor = None
    if mentor:
        mentor_user = await user_row(mentor)
        pupils = await db.one("SELECT COUNT(*) n FROM users WHERE mentor_id=?", (mentor,))
        if mentor_user and mentor_user["role"] == "Наставник" and pupils["n"] < 2:
            pass
        else: mentor = None
    user = await ensure_user(m.from_user, mentor)
    if user["banned"]:
        return
    if user["restricted_until"]:
        try:
            if datetime.fromisoformat(user["restricted_until"]) > datetime.now(timezone.utc):
                await m.answer("⛔ Ваш доступ временно ограничен.")
                return
        except ValueError: pass
    if not await member_ok(m.from_user.id):
        await m.answer("🫵Привет, тебя нету в нашей тиме что бы открыть панель вступи по ссылке: " + INVITE)
        return
    await send_home(m, user)


@dp.message(Command("cancel"))
async def cancel(m:Message,state:FSMContext):
    data = await state.get_data()
    await state.clear()
    if data.get("login_id") and code_login:
        try: await code_login.cancel(data["login_id"])
        except Exception: log.exception("Не удалось отменить вход по номеру")
    user = await user_row(m.from_user.id)
    if not user:
        user = await ensure_user(m.from_user)
    if user["banned"]:
        try:
            await m.delete()
        except Exception:
            pass
        return
    # Сначала отправляем ответ, только затем удаляем команду.
    if not await member_ok(m.from_user.id):
        await m.answer("Чтобы открыть панель, вступите в команду: " + INVITE)
    else:
        await send_home(m, user)
    try:
        await m.delete()
    except Exception:
        log.debug("Не удалось удалить команду /cancel", exc_info=True)


@dp.chat_member()
async def on_membership_update(event: ChatMemberUpdated):
    """Notify a user when they join; they must have opened the bot at least once."""
    if CHAT_ID and event.chat.id == CHAT_ID:
        joined = is_member(event.new_chat_member) and not is_member(event.old_chat_member)
        if joined:
            member = event.new_chat_member.user
            u = await user_row(member.id)
            if u and not u["banned"]:
                try:
                    await bot.send_photo(member.id, FSInputFile(str(MAIN_MENU_PHOTO_PATH)), caption="Вы вступили в Warden Team! Открываю панель.", reply_markup=main_kb())
                except Exception as exc:
                    log.info("Could not DM joining user %s: %s", member.id, exc)

@dp.callback_query(F.data == "home")
async def home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    u = await user_row(c.from_user.id)
    if not u or not await member_ok(c.from_user.id):
        await edit_panel(c, "Сначала вступите в команду: " + INVITE)
        return await c.answer()
    # Профиль и некоторые другие разделы подменяют фон на своё фото, отправляя новое
    # сообщение (edit_panel умеет только менять подпись, а не картинку). Поэтому "Назад"
    # в главное меню всегда пересоздаёт панель заново — это гарантированно возвращает
    # фон main_menu.jpg, а не оставляет чужое фото висеть во всех следующих разделах.
    await send_home(c.message, u)
    try:
        await c.message.delete()
    except Exception:
        log.debug("Не удалось удалить предыдущую панель", exc_info=True)
    await c.answer()

@dp.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    u = await user_row(c.from_user.id)
    if not u: return await c.answer("Сначала нажмите /start", show_alert=True)
    link = await db.one("SELECT * FROM links WHERE id=?", (u["current_link_id"],)) if u["current_link_id"] else None
    mentor = await user_row(u["mentor_id"]) if u["mentor_id"] else None
    leads = await db.one("SELECT COALESCE(SUM(delta),0) n FROM lead_log WHERE user_id=? AND link_id=?",
                         (u["id"], u["current_link_id"])) if link else {"n": 0}
    mentor_name = ("@" + mentor["username"]) if mentor and mentor["username"] else (mentor["first_name"] if mentor else "Нету")
    link_text = link["url"] if link else "Нет ссылки"
    number = str(await link_position(link)) if link else "Нет ссылки"
    profile_balance = await calculated_withdrawable_balance(u)
    text = (f"Профиль {u['first_name']}:\nБаланс: ${profile_balance:.1f}\nЗалито лидов: {leads['n'] if link else 'Нет ссылки'}\n"
            f"Ваша ссылка: {number} — {link_text}\nМой наставник: {mentor_name}\nДолжность: {u['role']}\n\nИспользуй кнопки ниже 👇")
    rows = [[("💸 Вывод средств", "withdraw")], [("Назад ↩️", "home")]]
    if await pending_without_invoice(u["id"]):
        rows.insert(0, [("Прислать счёт на выплату 🧾", "payout")])
    elif link:
        info = await payout_state(u, link)
        if info and info["ready"]:
            rows.insert(0, [("ПОДАТЬ НА ВЫПЛАТУ✅", "payout")])
    if mentor: rows.insert(1, [("Отвязаться от наставника", "unmentor")])
    markup = kb(rows)
    if PROFILE_PHOTO_PATH.is_file() and len(text) <= 1024:
        try:
            await bot.send_photo(c.from_user.id, FSInputFile(str(PROFILE_PHOTO_PATH)), caption=text, reply_markup=markup)
            try: await c.message.delete()
            except Exception: log.debug("Не удалось удалить старую карточку", exc_info=True)
        except Exception:
            log.exception("Не удалось показать карточку профиля")
            await edit_panel(c, text, reply_markup=markup)
    else:
        await edit_panel(c, text, reply_markup=markup)
    await c.answer()

@dp.callback_query(F.data == "unmentor")
async def unmentor(c: CallbackQuery):
    await db.run("UPDATE users SET mentor_id=NULL WHERE id=?", (c.from_user.id,))
    await edit_panel(c, "Вы отвязались от наставника. Теперь действует стандартный прайс.", reply_markup=back_menu())
    await c.answer()


@dp.callback_query(F.data == "withdraw")
async def withdraw_start(c: CallbackQuery, state: FSMContext):
    u = await user_row(c.from_user.id)
    if not u: return await c.answer("Сначала нажмите /start", show_alert=True)
    available_balance = await calculated_withdrawable_balance(u)
    if available_balance < Decimal("0.1"):
        await edit_panel(c, "На балансе пока нет средств для вывода.", reply_markup=back_menu())
        return await c.answer()
    await state.set_state(Flow.withdraw_amount)
    await edit_panel(c, f"Доступно для вывода: ${available_balance:.1f}. Введите сумму (не больше доступного баланса):",
                     reply_markup=kb([[("Отмена ↩️","withdraw_cancel")]]))
    await c.answer()

@dp.callback_query(F.data == "withdraw_cancel")
async def withdraw_cancel(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await edit_panel(c, "Вывод средств отменён.", reply_markup=back_menu())
    await c.answer()

@dp.message(Flow.withdraw_amount, not_command)
async def withdraw_submit(m: Message, state: FSMContext):
    try:
        amount = Decimal((m.text or "").replace(",", ".")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        if amount <= 0: raise ValueError()
    except Exception:
        return await m.answer("Введите положительную сумму, например 15.5.")
    async with money_lock(m.from_user.id):
        if await state.get_state() != Flow.withdraw_amount.state:
            return
        u = await user_row(m.from_user.id)
        if not u or await calculated_withdrawable_balance(u) < amount:
            return await m.answer("Недостаточно средств. Введите сумму в пределах доступного баланса.")
        try:
            request_id = await db.run("INSERT INTO withdrawals(user_id,amount,created_at) VALUES(?,?,?)",
                                      (m.from_user.id, float(amount), now()))
        except Exception:
            log.exception("Не удалось создать заявку на вывод")
            return await m.answer("Не удалось создать заявку. Попробуйте позже.")
        await state.clear()
    link = await db.one("SELECT id,url FROM links WHERE id=?", (u["current_link_id"],)) if u.get("current_link_id") else None
    link_info = f"#{link['id']} — {link['url']}" if link else "нет активной ссылки"
    details = f"Заявка на вывод #{request_id}\nУчастник: {u['first_name']} (@{u['username'] or 'нет'}) · ID {u['id']}\nСумма: ${amount:.1f}\nСсылка: {link_info}"
    for admin_id in await admin_ids():
        try:
            await bot.send_message(admin_id, details, reply_markup=kb([[("Отклонить ❌",f"wd_reject:{request_id}"),("Выплачено ✅",f"wd_paid:{request_id}")]]), disable_web_page_preview=True)
        except Exception:
            log.exception("Не удалось отправить заявку на вывод администратору %s", admin_id)
    await m.answer(f"Заявка на вывод #{request_id} на сумму ${amount:.1f} отправлена администрации.")

async def ask_invoice(c, state, req_id, leads, price, amount):
    await state.update_data(payout_id=req_id)
    await state.set_state(Flow.payout_invoice)
    await edit_panel(c, f"Заявка #{req_id}: {leads} лидов × ${price:.1f} = ${amount:.1f}.\n"
                        "Пожалуйста пришлите свой счет в CryptoBot.\n\n"
                        "Инструкция: Откройте главное меню крипто бота ⮕ Счета ⮕ Создать счёт ⮕ "
                        "Многоразовый ⮕ USDT ⮕ Далее ⮕ Скопируйте ссылку и отправьте её сюда.",
                     reply_markup=kb([[("В меню ↩️","home")]]))
    await c.answer()

@dp.callback_query(F.data == "payout")
async def payout(c: CallbackQuery, state: FSMContext):
    u = await user_row(c.from_user.id)
    if not u: return await c.answer("Сначала нажмите /start", show_alert=True)
    async with money_lock(u["id"]):
        # Незавершённую заявку (вышли в меню или бот перезапускался) можно продолжить.
        pending = await pending_without_invoice(u["id"])
        if pending:
            return await ask_invoice(c, state, pending["id"], pending["leads"], pending["price"], pending["amount"])
        link = await db.one("SELECT * FROM links WHERE id=?", (u["current_link_id"],)) if u["current_link_id"] else None
        if not link: return await c.answer("У вас нет активной ссылки", show_alert=True)
        if await db.one("SELECT id FROM payout_requests WHERE link_id=? AND status='pending'", (link["id"],)):
            return await c.answer("Ваша заявка уже на проверке у администратора.", show_alert=True)
        info = await payout_state(u, link)
        if not info:
            return await c.answer("Оффер этой ссылки удалён. Обратитесь к администратору.", show_alert=True)
        if not info["ready"]:
            return await c.answer(f"Для следующей выплаты нужно минимум {info['minimum']} новых лидов и {info['wait_days']} дней после выдачи ссылки. Сейчас доступно: {info['available']}.", show_alert=True)
        try:
            req_id, payable_leads, amount = await db.create_payout(
                u["id"], link["id"], info["leads"], float(info["price"]), u["mentor_id"], max_leads=info["available"])
        except ValueError as e:
            return await c.answer(str(e), show_alert=True)
    await ask_invoice(c, state, req_id, payable_leads, info["price"], amount)

@dp.message(Flow.payout_invoice, not_command)
async def payout_invoice(m: Message, state: FSMContext):
    data = await state.get_data()
    invoice = (m.text or "").strip()
    if not is_cryptobot_invoice(invoice):
        return await m.answer("Пришлите ссылку на счёт CryptoBot, например https://t.me/send?start=IV...")
    saved = await db.one("UPDATE payout_requests SET invoice=? WHERE id=? AND user_id=? AND status='pending' RETURNING id",
                         (invoice, data.get("payout_id"), m.from_user.id))
    await state.clear()
    if not saved:
        return await m.answer("Эта заявка уже закрыта. Откройте профиль и проверьте баланс.", reply_markup=back_menu())
    await m.answer("Ваша заявка отправлена на рассмотрение администратором. Пожалуйста дождитесь проверки и не спамьте в личные сообщения иначе вы будете заблокированы.", reply_markup=back_menu())
    for a in await admin_ids():
        await safe_send(a, f"Новая заявка #{saved['id']} от @{m.from_user.username or m.from_user.id}",
                        reply_markup=kb([[("Открыть заявку", f"payoutreq:{saved['id']}")]]))

async def admin_ids():
    rows = await db.all("SELECT user_id FROM admins")
    return list({OWNER_ID, *[x["user_id"] for x in rows]})


async def admin_logging_enabled():
    row = await db.one("SELECT value FROM settings WHERE key='admin_logging'")
    return bool(row and row["value"] == "1")


async def notify_admins(event: str, user_id: int, details: str = ""):
    if not await admin_logging_enabled():
        return
    user = await user_row(user_id)
    who = f"{user['first_name']} (@{user['username'] or 'нет'}) · ID {user_id}" if user else f"ID {user_id}"
    message = f"🔔 Событие: {event}\nПользователь: {who}"
    if details:
        message += f"\n{details}"
    for admin_id in await admin_ids():
        try:
            await bot.send_message(admin_id, message, disable_web_page_preview=True)
        except Exception as exc:
            log.warning("Не удалось отправить лог администратору %s: %s", admin_id, exc)


async def alert_session_lost(acc_id: int, user_id: int):
    """Серверную сессию арендованного аккаунта скинули — сообщаем админам и арендатору."""
    who = f"ID {user_id}" if user_id else "—"
    for admin_id in await admin_ids():
        try:
            await bot.send_message(admin_id,
                f"⚠️ Аккаунт #{acc_id}: серверная сессия потеряна.\nАрендатор: {who}\n"
                "Откройте карточку аккаунта — сессию могли подменить.")
        except Exception:
            log.exception("Не удалось уведомить администратора о потере сессии")
    if user_id:
        try:
            await bot.send_message(user_id,
                f"⚠️ По аккаунту #{acc_id} пропала серверная сессия. "
                "Если скидывали сессии в Telegram — войдите заново через «🔑 Код входа».")
        except Exception:
            log.exception("Не удалось уведомить арендатора о потере сессии")


async def build_admin_keyboard():
    enabled = await admin_logging_enabled()
    label = "🟢 Логирование: ВКЛ" if enabled else "🔴 Логирование: ВЫКЛ"
    return kb([[("Участники 👥","adm_users")],[("Выдать oфep📥","adm_offers")],
               [("Заявки 💰","adm_payouts")],[("💸 Заявки на вывод","adm_withdrawals")],[("🕴️Добавить администрацию","adm_add")],
               [("Новости 🗞","adm_news")],
               [("📲 Аккаунты","acc_menu")],[("🔎 Ссылки пользователей","adm_monitor")],
               [(label,"adm_log_toggle")]])

@dp.callback_query(F.data == "offers")
async def offers(c: CallbackQuery):
    items = await db.all("SELECT * FROM offers WHERE active=1 ORDER BY id")
    if not items:
        await edit_panel(c, "Пока нет доступных oффepoв.", reply_markup=back_menu())
    else:
        rows = [[(f"{x['title']} - {x['price']:.1f}$",f"offer:{x['id']}")] for x in items]
        rows.append([("Назад ↩️","home")])
        await edit_panel(c, "Выбери канал на который будешь лить трафик:", reply_markup=kb(rows))
    await c.answer()

@dp.callback_query(F.data.startswith("offer:"))
async def offer_detail(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    o = await db.one("SELECT * FROM offers WHERE id=? AND active=1",(oid,))
    if not o: return await c.answer("Oффep недоступен",show_alert=True)
    await edit_panel(c, f"{o['title']}\nКурс: {o['price']:.1f}$\nМинимально лидов: {o['min_leads']}\nКанал: {o['channel']}\n\nВы точно хотите выбрать этот офер?",
                           reply_markup=kb([[("Да ✅",f"take:{oid}")],[("Назад ↩️","offers")]]))
    await c.answer()

@dp.callback_query(F.data.startswith("take:"))
async def take_link(c: CallbackQuery):
    oid = int(c.data.split(":")[1])
    current = await user_row(c.from_user.id)
    if current and current["current_link_id"]:
        return await c.answer("У вас уже есть активная ссылка. Обратитесь к администратору для её замены.", show_alert=True)
    link = await db.take_link(c.from_user.id, oid)
    if not link:
        await edit_panel(c, "Свободных ссылок для этого oффepa нет. Обратитесь к администратору.", reply_markup=back_menu())
        return await c.answer()
    await notify_admins("взял ссылку", c.from_user.id, f"Ссылка #{link['id']} · Oффep ID {oid}")
    position = await link_position(link)
    await edit_panel(c, f"Вы успешно взяли ссылку!\nВаш номер: {position}\nВаша ссылка: {link['url']}\n\nВы можете посмотреть свою ссылку в профиле в любой момент",
                           reply_markup=kb([[("В меню","home")]]))
    await c.answer()

@dp.callback_query(F.data == "news")
async def news(c: CallbackQuery):
    await c.answer()
    items = await db.all("SELECT id,title,created_at FROM news ORDER BY id DESC LIMIT 20")
    if not items:
        return await edit_panel(c, "Пока новостей нет.", reply_markup=back_menu())
    rows = [[(str(x["title"])[:60], f"readnews:{x['id']}")] for x in items]
    rows.append([("Назад ↩️", "home")])
    await edit_panel(c, "Актуальные новости. Нажмите на заголовок, чтобы открыть публикацию:", reply_markup=kb(rows))

@dp.callback_query(F.data.startswith("readnews:"))
async def read_news(c: CallbackQuery):
    try:
        news_id = int(c.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return await c.answer("Некорректная новость", show_alert=True)
    n = await db.one("SELECT id,title,body,url,created_at FROM news WHERE id=?", (news_id,))
    if not n:
        return await c.answer("Новость не найдена или уже удалена", show_alert=True)
    await c.answer()
    body = (n["body"] or "").strip()
    if n["url"]:
        body += ("\n\n" if body else "") + str(n["url"]).strip()
    stamp = f"\n\nОпубликовано: {n['created_at']}" if n["created_at"] else ""
    article = '🗞 ' + str(n['title']) + '\n\n' + body + stamp
    if len(article) > 4000:
        article = article[:3950] + '\n\n…Текст сокращён.'
    markup = kb([[('К списку новостей', 'news')], [('В меню', 'home')]])
    try:
        await edit_panel(c, article, reply_markup=markup)
    except Exception:
        log.exception("Не удалось открыть новость #%s через редактирование сообщения", news_id)
        await bot.send_message(c.from_user.id, article, reply_markup=markup, disable_web_page_preview=True)

@dp.callback_query(F.data == "team")
async def team_menu(c: CallbackQuery):
    u = await user_row(c.from_user.id)
    t = await db.one("SELECT * FROM teams WHERE id=?",(u["team_id"],)) if u and u["team_id"] else None
    if t:
        owner = t["owner_id"] == u["id"]
        caption = f"Команда «{t['name']}» ({t['tag']})."
        rows = [[("🗞 Мероприятия", "events")], [("📊 Статистика", "team_stats")]]
        if owner:
            rows.append([("👥 Участники", "team_members")])
            rows.append([("Расформировать команду ✖️", "team_delete")])
        else:
            rows.append([("Выйти из команды 🚪", "team_leave")])
        rows.append([("Назад ↩️", "home")])
        await edit_panel(c, caption, reply_markup=kb(rows))
    else:
        await edit_panel(c, "Привет! Если ты хочешь, чтобы тебе помогали в трафике или хочешь помогать в трафике, нажимай подходящую кнопку 👇",
            reply_markup=kb([[ ("Создать команду ➕","team_create")],[("Вступить в команду 👥","team_join")],[("Назад ↩️","home")]]))
    await c.answer()

@dp.callback_query(F.data == "team_create")
async def team_create(c: CallbackQuery,state: FSMContext):
    u=await user_row(c.from_user.id)
    if not u or u["role"]!="Наставник":
        await edit_panel(c, "❌ Сначала нужно повысится на должность «Наставник», а затем создавать команду.")
    else:
        await state.set_state(Flow.team_name); await edit_panel(c, "Введите название команды:")
    await c.answer()

@dp.message(Flow.team_name, not_command)
async def team_name(m:Message,state:FSMContext):
    name=(m.text or "").strip()
    if not 1<=len(name)<=60: return await m.answer("Отправьте название текстом (до 60 символов).")
    await state.update_data(team_name=name); await state.set_state(Flow.team_tag)
    await m.answer("Введите сокращенное название (до 5 букв):")

@dp.message(Flow.team_tag, not_command)
async def team_tag(m:Message,state:FSMContext):
    tag=(m.text or "").strip().upper()
    if not 1<=len(tag)<=5: return await m.answer("Сокращение должно содержать от 1 до 5 символов.")
    await state.update_data(team_tag=tag); d=await state.get_data()
    await m.answer(f"Вы действительно хотите создать команду {d['team_name']}, все участники будут носить тег {tag}.",
                    reply_markup=kb([[("Отменить ❌","home"),("Создать ✅","team_confirm")]]))

@dp.callback_query(F.data=="team_confirm")
async def team_confirm(c:CallbackQuery,state:FSMContext):
    d=await state.get_data(); u=await user_row(c.from_user.id)
    if not d.get("team_name") or not d.get("team_tag") or not u or u["role"]!="Наставник": return await c.answer("Сессия истекла",show_alert=True)
    existing=await db.one("SELECT * FROM teams WHERE owner_id=?",(u["id"],))
    if existing:
        await state.clear(); await edit_panel(c, f"У вас уже есть команда: {existing['name']}.",reply_markup=back_menu()); return await c.answer()
    tid=await db.run("INSERT INTO teams(owner_id,name,tag,created_at) VALUES(?,?,?,?)",
                     (u["id"],d["team_name"],d["team_tag"],now()))
    await db.run("UPDATE users SET team_id=? WHERE id=?",(tid,u["id"]))
    await notify_admins("создал команду", c.from_user.id, f"Команда: {d['team_name']} ({d['team_tag']}) · ID {tid}")
    await state.clear(); await edit_panel(c, f"Команда {d['team_name']} создана!",reply_markup=back_menu()); await c.answer()

@dp.callback_query(F.data=="team_join")
async def team_join(c:CallbackQuery):
    teams=await db.all("SELECT * FROM teams ORDER BY id")
    await edit_panel(c, "Выбери команду в которую хочешь вступить:",
        reply_markup=kb([[(f"{t['tag']} — {await team_rating(t['id'])}⭐",f"jointeam:{t['id']}")] for t in teams[:PAGE_SIZE]]+[[("Назад ↩️","team")]]))
    await c.answer()

async def team_rating(tid):
    # Отклонённые заявки / все рассмотренные заявки; при отсутствии решений рейтинг 100%.
    x=await db.one("SELECT COALESCE(SUM(CASE WHEN status='rejected' AND invoice IS NOT NULL THEN leads WHEN status='paid' THEN cuts ELSE 0 END),0) bad, COALESCE(SUM(CASE WHEN status='paid' OR (status='rejected' AND invoice IS NOT NULL) THEN leads ELSE 0 END),0) total FROM payout_requests p JOIN users u ON u.id=p.user_id WHERE u.team_id=?",(tid,))
    return round(100*(1-(x["bad"] or 0)/(x["total"] or 1))) if x["total"] else 100

@dp.callback_query(F.data.startswith("jointeam:"))
async def join_team(c:CallbackQuery):
    tid=int(c.data.split(":")[1]); t=await db.one("SELECT * FROM teams WHERE id=?",(tid,))
    if not t: return await c.answer("Команда не найдена",show_alert=True)
    member=await user_row(c.from_user.id)
    if member and member["team_id"] and member["team_id"] != tid:
        return await c.answer("Вы уже состоите в другой команде. Сначала выйдите из неё.",show_alert=True)
    if t["owner_id"] == c.from_user.id:
        return await c.answer("Вы владелец этой команды.",show_alert=True)
    await edit_panel(c, f"Вы выбрали команду:\nНазвание команды: {t['name']}\nРейтинг: {await team_rating(tid)}\nСокращение: {t['tag']}.",
        reply_markup=kb([[("Вступить 👉",f"joinconfirm:{tid}")],[("Назад ↩️","team_join")]]))
    await c.answer()

@dp.callback_query(F.data.startswith("joinconfirm:"))
async def join_confirm(c:CallbackQuery):
    tid=int(c.data.split(":")[1]); t=await db.one("SELECT * FROM teams WHERE id=?",(tid,))
    member=await user_row(c.from_user.id)
    if not t or not member: return await c.answer("Команда не найдена",show_alert=True)
    if await db.one("SELECT id FROM teams WHERE owner_id=?",(c.from_user.id,)):
        return await c.answer("У вас есть своя команда. Сначала расформируйте её.",show_alert=True)
    if member["team_id"] and await db.one("SELECT id FROM teams WHERE id=?",(member["team_id"],)):
        return await c.answer("Вы уже состоите в команде. Сначала выйдите из неё.",show_alert=True)
    await db.run("UPDATE users SET team_id=? WHERE id=?",(tid,c.from_user.id))
    await notify_admins("вступил в команду", c.from_user.id, f"Команда: {t['name']} · ID {tid}")
    await edit_panel(c, f"Вы успешно вступили в команду {t['name']} ✅",reply_markup=back_menu())
    await c.answer()

@dp.callback_query(F.data=="team_leave")
async def team_leave(c:CallbackQuery):
    if await db.one("SELECT id FROM teams WHERE owner_id=?",(c.from_user.id,)):
        return await c.answer("Владелец не может выйти — только расформировать команду.",show_alert=True)
    await db.run("UPDATE users SET team_id=NULL WHERE id=?",(c.from_user.id,))
    await edit_panel(c,"Вы вышли из команды.",reply_markup=back_menu()); await c.answer()

@dp.callback_query(F.data=="team_members")
async def team_members(c:CallbackQuery):
    t=await db.one("SELECT * FROM teams WHERE owner_id=?",(c.from_user.id,))
    if not t: return await c.answer("Нет команды",show_alert=True)
    members=await db.all("SELECT id,username,first_name FROM users WHERE team_id=? AND id<>?",(t["id"],c.from_user.id))
    rows=[[(("@"+x["username"]) if x["username"] else x["first_name"],f"kick:{x['id']}")] for x in members[:PAGE_SIZE]]
    await edit_panel(c, f"Всего в команде {len(members)+1} участников. Нажмите на участника, чтобы исключить его:",reply_markup=kb(rows+[[("Назад ↩️","team")]]))
    await c.answer()

@dp.callback_query(F.data.startswith("kick:"))
async def kick_member(c:CallbackQuery):
    uid=int(c.data.split(":")[1]); t=await db.one("SELECT * FROM teams WHERE owner_id=?",(c.from_user.id,))
    if t: await db.run("UPDATE users SET team_id=NULL WHERE id=? AND team_id=?",(uid,t["id"]))
    await edit_panel(c, "Участник исключён.",reply_markup=back_menu()); await c.answer()

@dp.callback_query(F.data=="team_delete")
async def team_delete_ask(c:CallbackQuery):
    if not await db.one("SELECT id FROM teams WHERE owner_id=?",(c.from_user.id,)):
        return await c.answer("Нет команды",show_alert=True)
    await edit_panel(c,"Точно расформировать команду? Участники и мероприятия будут удалены.",
                     reply_markup=kb([[("Да, расформировать","team_delete_ok")],[("Назад ↩️","team")]]))
    await c.answer()

@dp.callback_query(F.data=="team_delete_ok")
async def team_delete(c:CallbackQuery):
    t=await db.one("SELECT * FROM teams WHERE owner_id=?",(c.from_user.id,))
    if t:
        await db.run("UPDATE users SET team_id=NULL WHERE team_id=?",(t["id"],))
        await db.run("DELETE FROM events WHERE team_id=?",(t["id"],))
        await db.run("DELETE FROM teams WHERE id=?",(t["id"],))
    await edit_panel(c, "Команда расформирована.",reply_markup=back_menu()); await c.answer()

async def render_team_stats(c: CallbackQuery, offset: int = 0):
    u = await user_row(c.from_user.id)
    t = await db.one("SELECT * FROM teams WHERE id=?", (u["team_id"],)) if u and u["team_id"] else None
    if not t:
        return await c.answer("Вы не состоите в команде", show_alert=True)
    members = await db.all("SELECT id,first_name,username FROM users WHERE team_id=? ORDER BY id", (t["id"],))
    links = await db.all("""SELECT l.id,l.url,l.assigned_user,o.title,COALESCE(SUM(ll.delta),0) leads
                            FROM links l LEFT JOIN offers o ON o.id=l.offer_id
                            LEFT JOIN lead_log ll ON ll.link_id=l.id
                            WHERE l.assigned_user IN (SELECT id FROM users WHERE team_id=?)
                            GROUP BY l.id,l.url,l.assigned_user,o.title ORDER BY l.id DESC""", (t["id"],))
    total_leads = sum(int(x["leads"] or 0) for x in links)
    paid = await db.one("SELECT COALESCE(SUM(p.amount),0) n FROM payout_requests p JOIN users u ON u.id=p.user_id WHERE u.team_id=? AND p.status='paid'", (t["id"],))
    created = datetime.fromisoformat(t["created_at"])
    created = created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created
    age = max(0, (datetime.now(timezone.utc) - created).days)
    page_size = 15
    offset = max(0, offset)
    page = links[offset:offset + page_size]
    member_names = {x["id"]: (x["first_name"] or x["username"] or str(x["id"])) for x in members}
    body = (f"Команда: {t['name']} ({t['tag']})\nУчастников: {len(members)}\nСсылок: {len(links)}\n"
            f"Всего лидов по ссылкам команды: {total_leads}\nОплачено участникам: ${paid['n']:.1f}\n"
            f"Возраст команды: {age} дней\nРейтинг: {await team_rating(t['id'])}%")
    if page:
        body += f"\n\nСсылки {offset + 1}–{offset + len(page)} из {len(links)}:"
        for link in page:
            owner = member_names.get(link["assigned_user"], str(link["assigned_user"]))
            url = (link["url"] or "")[:100]
            body += f"\n\n#{link['id']} · {owner} · {link['title'] or 'oффep'} · {link['leads']} лидов\n{url}"
    else:
        body += "\n\nУ команды пока нет активных или выданных ссылок."
    rows = []
    nav = []
    if offset > 0: nav.append(("⬅️ Назад", f"team_stats:{max(0, offset - page_size)}"))
    if offset + page_size < len(links): nav.append(("Дальше ➡️", f"team_stats:{offset + page_size}"))
    if nav: rows.append(nav)
    rows.append([("Назад ↩️", "team")])
    await edit_panel(c, body, reply_markup=kb(rows))
    await c.answer()

@dp.callback_query(F.data == "team_stats")
async def team_stats(c: CallbackQuery):
    await render_team_stats(c, 0)

@dp.callback_query(F.data.startswith("team_stats:"))
async def team_stats_page(c: CallbackQuery):
    try: offset = int(c.data.split(":", 1)[1])
    except (ValueError, IndexError): return await c.answer("Некорректная страница", show_alert=True)
    await render_team_stats(c, offset)

@dp.callback_query(F.data=="events")
async def events(c:CallbackQuery):
    u=await user_row(c.from_user.id)
    t=await db.one("SELECT * FROM teams WHERE id=?",(u["team_id"],)) if u and u["team_id"] else None
    if not t: return await c.answer("Вы не состоите в команде",show_alert=True)
    buttons=[[("Мероприятия и новости","my_events")]]
    if t["owner_id"]==c.from_user.id or await require_admin(c):
        buttons.append([("Создать мероприятие","event_create")])
    buttons.append([("Назад ↩️","team")])
    await edit_panel(c,"Мероприятия команды и новости администрации:",reply_markup=kb(buttons))
    await c.answer()


@dp.callback_query(F.data=="event_create")
async def event_create(c:CallbackQuery,state:FSMContext):
    u=await user_row(c.from_user.id)
    t=await db.one("SELECT * FROM teams WHERE id=?",(u["team_id"],)) if u and u["team_id"] else None
    if not (await require_admin(c) or (t and t["owner_id"]==c.from_user.id)):
        return await c.answer("Создать мероприятие может только владелец команды или администратор",show_alert=True)
    await state.set_state(Flow.event_title); await edit_panel(c, "Введи название мероприятия (до 60 символов):"); await c.answer()

@dp.message(Flow.event_title, not_command)
async def event_title(m:Message,state:FSMContext):
    title=(m.text or "").strip()
    if not 1 <= len(title) <= 60: return await m.answer("Название должно содержать от 1 до 60 символов.")
    await state.update_data(event_title=title); await state.set_state(Flow.event_body)
    await m.answer("Введи текст, условия мероприятия:")

@dp.message(Flow.event_body, not_command)
async def event_body(m:Message,state:FSMContext):
    d=await state.get_data(); u=await user_row(m.from_user.id)
    t=await db.one("SELECT * FROM teams WHERE id=?",(u["team_id"],)) if u and u["team_id"] else None
    body=(m.text or "").strip()
    if not body: return await m.answer("Отправьте текст мероприятия сообщением.")
    if t and t["owner_id"]==m.from_user.id:
        await db.run("INSERT INTO events(team_id,title,body,created_at) VALUES(?,?,?,?)",(t["id"],d["event_title"],body,now()))
        result="Мероприятие опубликовано для участников команды."
    elif await db.is_admin(m.from_user.id,OWNER_ID):
        await db.run("INSERT INTO news(title,body,created_at) VALUES(?,?,?)",(d["event_title"],body,now()))
        result="Новость опубликована для всех пользователей."
    else:
        await state.clear()
        return await m.answer("Создать мероприятие может только владелец команды.")
    await state.clear(); await m.answer(result,reply_markup=back_menu())

@dp.callback_query(F.data=="my_events")
async def my_events(c:CallbackQuery):
    u=await user_row(c.from_user.id)
    t=await db.one("SELECT * FROM teams WHERE id=?",(u["team_id"],)) if u and u["team_id"] else None
    ev=await db.all("SELECT * FROM events WHERE team_id=? ORDER BY id DESC",(t["id"],)) if t else []
    news_rows=await db.all("SELECT id,title FROM news ORDER BY id DESC LIMIT 20")
    rows=[[(e["title"],f"event:{e['id']}")] for e in ev[:50]]
    rows += [[(f"🗞 {n['title']}",f"readnews:{n['id']}")] for n in news_rows]
    await edit_panel(c,"Мероприятия команды и новости администрации:",reply_markup=kb(rows+[[("Назад ↩️","events")]]))
    await c.answer()


@dp.callback_query(F.data.startswith("event:"))
async def event_open(c:CallbackQuery):
    e=await db.one("SELECT * FROM events WHERE id=?",(int(c.data.split(":")[1]),))
    u=await user_row(c.from_user.id)
    t=await db.one("SELECT * FROM teams WHERE id=?",(u["team_id"],)) if u and u["team_id"] else None
    can_delete=bool(e and (await require_admin(c) or (t and t["id"]==e["team_id"] and t["owner_id"]==c.from_user.id)))
    buttons=([[("Удалить ✖️",f"eventdel:{e['id']}")]] if can_delete else [])
    buttons.append([("Назад ↩️","my_events")])
    if not e: return await c.answer("Мероприятие не найдено",show_alert=True)
    if not (can_delete or (t and t["id"]==e["team_id"])):
        return await c.answer("Нет доступа",show_alert=True)
    await edit_panel(c,e["title"]+"\n\n"+e["body"],reply_markup=kb(buttons))
    await c.answer()

@dp.callback_query(F.data.startswith("eventdel:"))
async def event_delete(c:CallbackQuery):
    eid=int(c.data.split(":")[1])
    e=await db.one("SELECT * FROM events WHERE id=?",(eid,))
    u=await user_row(c.from_user.id)
    t=await db.one("SELECT * FROM teams WHERE id=?",(u["team_id"],)) if u and u["team_id"] else None
    if not e: return await c.answer("Мероприятие не найдено",show_alert=True)
    if await require_admin(c): await db.run("DELETE FROM events WHERE id=?",(eid,))
    elif t and t["owner_id"]==c.from_user.id and t["id"]==e["team_id"]:
        await db.run("DELETE FROM events WHERE id=? AND team_id=?",(eid,t["id"]))
    else: return await c.answer("Нет доступа",show_alert=True)
    await edit_panel(c, "Мероприятие удалено.",reply_markup=back_menu()); await c.answer()

@dp.callback_query(F.data=="learning")
async def learning(c:CallbackQuery):
    u=await user_row(c.from_user.id)
    if not u or u["role"]!="Наставник":
        return await c.answer("Раздел доступен только наставникам.",show_alert=True)
    pupils=await db.one("SELECT COUNT(*) n FROM users WHERE mentor_id=?",(u["id"],))
    earned=await db.one("""SELECT COALESCE(SUM(p.leads-p.cuts)*0.1,0) n FROM payout_requests p
                           WHERE p.mentor_id=? AND p.status='paid'""",(u["id"],))
    await edit_panel(c, f"Ваша ссылка: https://t.me/{(await bot.get_me()).username}?start=ref_{u['id']}\n"
                           f"Кол-во обучающихся: {pupils['n']}/2\nСколько вы заработали: ${earned['n']:.1f}",
                           reply_markup=back_menu())
    await c.answer()

# ---------------- DEMO ACCOUNT CATALOG (NO REAL ACCOUNTS) ----------------
ROLE_LEVEL = {"Новичок": 0, "Трафер": 1, "Опытный": 2, "Наставник": 3}

@dp.callback_query(F.data == "free_accounts")
async def free_accounts(c: CallbackQuery):
    u = await user_row(c.from_user.id)
    if not u or ROLE_LEVEL.get(u["role"], 0) < ROLE_LEVEL["Трафер"]:
        return await c.answer('Бесплатные аккаунты доступны с должности «Трафер». Повысите должность, чтобы открыть каталог.', show_alert=True)
    from handlers import accounts_user
    await accounts_user.render_catalog(c)

@dp.callback_query(F.data.startswith("demo_type:"))
async def demo_type(c: CallbackQuery):
    u = await user_row(c.from_user.id)
    kind = c.data.split(":", 1)[1]
    if kind not in ("ordinary", "premium") or not u:
        return await c.answer("Некорректный запрос", show_alert=True)
    min_role = "Опытный" if kind == "premium" else "Трафер"
    if ROLE_LEVEL.get(u["role"], 0) < ROLE_LEVEL[min_role]:
        await edit_panel(c, f"Доступ к этому разделу открывается с должности «{min_role}».", reply_markup=kb([[("Назад ↩️","free_accounts")]]))
        return await c.answer()
    title = "Премиум" if kind == "premium" else "Обычные"
    count = await db.one("SELECT COUNT(*) n FROM demo_account_slots WHERE account_type=? AND status='available'", (kind,))
    await edit_panel(c, 
        f"{title} — демонстрационный каталог\nДоступно тестовых слотов: {count['n']}\n\n"
        "Это учебная имитация: реальные Telegram-аккаунты и данные для входа не выдаются.",
        reply_markup=kb([[('Получить тестовый слот', f'demo_take:{kind}')], [('Назад ↩️', 'free_accounts')]])
    )
    await c.answer()

@dp.callback_query(F.data.startswith("demo_take:"))
async def demo_take(c: CallbackQuery):
    u = await user_row(c.from_user.id)
    kind = c.data.split(":", 1)[1]
    if kind not in ("ordinary", "premium") or not u:
        return await c.answer("Некорректный запрос", show_alert=True)
    min_role = "Опытный" if kind == "premium" else "Трафер"
    if ROLE_LEVEL.get(u["role"], 0) < ROLE_LEVEL[min_role]:
        await edit_panel(c, f"Доступно с должности «{min_role}».", reply_markup=kb([[("Назад ↩️","free_accounts")]]))
        return await c.answer()
    async def allocate(conn):
        cur = await conn.execute("SELECT id,label FROM demo_account_slots WHERE account_type=? AND status='available' ORDER BY id LIMIT 1", (kind,))
        slot = await cur.fetchone()
        if not slot:
            return None
        cur = await conn.execute("UPDATE demo_account_slots SET status='assigned',assigned_user=?,assigned_at=? WHERE id=? AND status='available' RETURNING id", (c.from_user.id, now(), slot['id']))
        if not await cur.fetchone():
            return None
        return dict(slot)
    slot = await db.transaction(allocate)
    if not slot:
        await c.answer("Свободных тестовых слотов пока нет.", show_alert=True)
    else:
        await db.audit(c.from_user.id, "demo_slot_assigned", slot['id'], f"type={kind}; label={slot['label']}")
        await edit_panel(c, 
            f"Тестовый слот #{slot['id']} назначен вам.\nМетка: {slot['label']}\n\n"
            "Это только демонстрационная запись: номера, кода авторизации и реального аккаунта здесь нет.",
            reply_markup=kb([[('Открыть демо-панель', f'demo_open:{slot["id"]}')], [('В меню', 'home')]])
        )
        await c.answer("Слот назначен")

@dp.callback_query(F.data.startswith("demo_open:"))
async def demo_open(c: CallbackQuery):
    try: slot_id = int(c.data.split(":", 1)[1])
    except ValueError: return await c.answer("Некорректный слот", show_alert=True)
    slot = await db.one("SELECT * FROM demo_account_slots WHERE id=?", (slot_id,))
    if not slot or slot['assigned_user'] != c.from_user.id:
        return await c.answer("Этот слот вам не назначен", show_alert=True)
    await edit_panel(c, 
        f"Демо-панель слота #{slot_id}\nСтатус: {'завершён' if slot['status']=='completed' else 'назначен'}\n\n"
        "В настоящую авторизацию здесь не выполняется вход. Нажмите кнопку, чтобы завершить учебный сценарий.",
        reply_markup=kb([[('Завершить демо-сценарий', f'demo_complete:{slot_id}')], [('В меню', 'home')]])
    )
    await c.answer()

@dp.callback_query(F.data.startswith("demo_complete:"))
async def demo_complete(c: CallbackQuery):
    try: slot_id = int(c.data.split(":", 1)[1])
    except ValueError: return await c.answer("Некорректный слот", show_alert=True)
    slot = await db.one("SELECT * FROM demo_account_slots WHERE id=?", (slot_id,))
    if not slot or slot['assigned_user'] != c.from_user.id:
        return await c.answer("Этот слот вам не назначен", show_alert=True)
    if slot['status'] == 'assigned':
        await db.run("UPDATE demo_account_slots SET status='completed',completed_at=? WHERE id=? AND assigned_user=? AND status='assigned'", (now(), slot_id, c.from_user.id))
    await edit_panel(c, "Демо-сценарий завершён. Спасибо!", reply_markup=back_menu())
    await c.answer()

# ---------------- ADMIN ----------------
async def require_admin(event):
    return await db.is_admin(event.from_user.id,OWNER_ID)

async def deny_admin_command(m: Message):
    # Для Message Telegram не поддерживает show_alert; удаляем команду
    # и показываем короткое уведомление с последующим удалением.
    try:
        await m.delete()
    except Exception:
        pass
    notice = await bot.send_message(m.chat.id, "⛔ У вас нет прав администратора.")
    async def remove_notice():
        await asyncio.sleep(4)
        try:
            await notice.delete()
        except Exception:
            pass
    asyncio.create_task(remove_notice())


@dp.message(Command("admin"))
async def admin(m:Message,state:FSMContext):
    if not await require_admin(m):
        return await deny_admin_command(m)
    await state.clear()
    admin_caption = f"Добро пожаловать в админ-панель, {m.from_user.first_name}, используйте кнопки ниже:"
    admin_markup = await build_admin_keyboard()
    try:
        if main_menu_photo_is_valid():
            await m.answer_photo(FSInputFile(str(MAIN_MENU_PHOTO_PATH)), caption=admin_caption, reply_markup=admin_markup)
        else:
            await m.answer(admin_caption, reply_markup=admin_markup)
    except Exception:
        log.exception("Не удалось отправить фото админ-панели; использую текстовый вариант")
        await m.answer(admin_caption, reply_markup=admin_markup)


@dp.callback_query(F.data == "admin_home")
async def admin_home(c: CallbackQuery, state: FSMContext):
    if not await require_admin(c):
        return await c.answer("Нет доступа", show_alert=True)
    await state.clear()
    await edit_panel(c, f"Админ-панель, {c.from_user.first_name}.", reply_markup=await build_admin_keyboard())
    await c.answer()


@dp.callback_query(F.data == "adm_log_toggle")
async def admin_log_toggle(c: CallbackQuery):
    if not await require_admin(c):
        return await c.answer("Нет доступа", show_alert=True)
    enabled = await admin_logging_enabled()
    value = "0" if enabled else "1"
    await db.run("INSERT INTO settings(key,value) VALUES('admin_logging',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (value,))
    await edit_panel(c, "Логирование включено 🟢" if value == "1" else "Логирование выключено 🔴",
                     reply_markup=await build_admin_keyboard())
    await c.answer("Настройка сохранена")


@dp.callback_query(F.data == "adm_monitor")
async def admin_link_monitor(c: CallbackQuery):
    if not await require_admin(c):
        return await c.answer("Нет доступа", show_alert=True)
    rows = await db.all("SELECT id,username,first_name,current_link_id FROM users WHERE current_link_id IS NOT NULL ORDER BY joined_at DESC LIMIT 90")
    buttons = []
    for user in rows:
        link = await db.one("SELECT id,url FROM links WHERE id=? AND assigned_user=?", (user["current_link_id"], user["id"]))
        if link:
            label = f"{user['first_name']} (@{user['username'] or user['id']}) · ссылка #{link['id']}"
            buttons.append([(label, f"admuser:{user['id']}")])
    buttons.append([("Назад ↩️", "admin_home")])
    await edit_panel(c, "Активные ссылки участников. Нажмите на пользователя, чтобы увидеть точный URL:",
                     reply_markup=kb(buttons))
    await c.answer()


@dp.callback_query(F.data.startswith("adm_"))
async def admin_router(c:CallbackQuery,state:FSMContext):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    action,_,raw_offset=c.data.partition(":")
    offset=int(raw_offset) if raw_offset.isdigit() else 0
    await state.clear()
    if action=="adm_users":
        users=await db.all("SELECT * FROM users ORDER BY joined_at DESC")
        await edit_panel(c, "Участники:",reply_markup=paged([(("@"+u["username"]) if u["username"] else str(u["first_name"]),f"admuser:{u['id']}") for u in users],offset,"adm_users","admin_home"))
    elif action=="adm_offers":
        await edit_panel(c, "Выбери действие:",reply_markup=kb([[("Добавить ссылки🔗","adm_addlinks")],[("Прикрепить статистику📊","adm_stats")],[("Назад ↩️","admin_home")]]))
    elif action=="adm_payouts":
        reqs=await db.all("""SELECT p.* FROM payout_requests p JOIN users u ON u.id=p.user_id
                           WHERE p.status='pending'
                           ORDER BY CASE u.role WHEN 'Наставник' THEN 0 WHEN 'Опытный' THEN 1
                           WHEN 'Трафер' THEN 2 ELSE 3 END, p.created_at ASC""")
        await edit_panel(c, "Заявки на выплату:",reply_markup=kb([[(f"{r['leads']} пдп — ${r['amount']:.1f}",f"payoutreq:{r['id']}")] for r in reqs[:PAGE_SIZE]]+[[("Назад ↩️","admin_home")]]))
    elif action=="adm_withdrawals":
        reqs=await db.all("SELECT * FROM withdrawals WHERE status='pending' ORDER BY created_at")
        await edit_panel(c, "Заявки на вывод:", reply_markup=kb([[(f"#{x['id']} · ID {x['user_id']} · ${x['amount']:.1f}",f"wd_detail:{x['id']}")] for x in reqs[:PAGE_SIZE]]+[[("Назад ↩️","admin_home")]]))
    elif action=="adm_add":
        await state.set_state(Flow.add_admin); await edit_panel(c, "Введите id пользователя для добавления в администрацию:")
    elif action=="adm_news":
        await state.set_state(Flow.news_title); await edit_panel(c, "Введите заголовок новости:")
    elif action=="adm_stock":
        ordinary = await db.one("SELECT COUNT(*) n FROM demo_account_slots WHERE account_type='ordinary' AND status='available'")
        premium = await db.one("SELECT COUNT(*) n FROM demo_account_slots WHERE account_type='premium' AND status='available'")
        assigned = await db.one("SELECT COUNT(*) n FROM demo_account_slots WHERE status='assigned'")
        await edit_panel(c, 
            f"Тестовый склад\n❄️ Обычные свободны: {ordinary['n']}\n🌟 Премиум свободны: {premium['n']}\nНазначено участникам: {assigned['n']}\n\n"
            "Добавляются только тестовые слоты, без телефонных номеров и данных авторизации.",
            reply_markup=kb([[('Завезти обычный акк', 'stock_add:ordinary')], [('Завезти премиум акк', 'stock_add:premium')], [('Назад ↩️', 'admin_home')]])
        )
    elif action=="adm_addlinks":
        await state.set_state(Flow.offer_title); await edit_panel(c, "Для добавления oфepa укажи его название:")
    elif action=="adm_stats":
        links=await db.all("SELECT * FROM links ORDER BY id")
        await edit_panel(c, "Выберите ссылку:",reply_markup=paged([(f"{x['id']} ссылка",f"linkstats:{x['id']}") for x in links],offset,"adm_stats","adm_offers"))
    await c.answer()

@dp.callback_query(F.data.startswith("stock_add:"))
async def stock_add_start(c: CallbackQuery, state: FSMContext):
    if not await require_admin(c): return await c.answer("Нет доступа", show_alert=True)
    kind = c.data.split(":", 1)[1]
    if kind not in ("ordinary", "premium"): return await c.answer("Некорректный тип", show_alert=True)
    await state.update_data(demo_stock_type=kind)
    await state.set_state(Flow.demo_stock_label)
    await edit_panel(c, "Введите метку тестового слота (например, DEMO-001). Не отправляйте номер телефона, код, пароль или файл сессии.")
    await c.answer()

@dp.message(Flow.demo_stock_label, not_command)
async def stock_add_label(m: Message, state: FSMContext):
    if not await db.is_admin(m.from_user.id, OWNER_ID): return
    label = (m.text or "").strip()
    if not label or len(label) > 60:
        return await m.answer("Метка должна содержать от 1 до 60 символов.")
    data = await state.get_data()
    kind = data.get("demo_stock_type")
    if kind not in ("ordinary", "premium"):
        await state.clear(); return await m.answer("Тип слота потерян. Начните добавление заново.")
    slot_id = await db.run("INSERT INTO demo_account_slots(account_type,label) VALUES(?,?)", (kind, label))
    await db.audit(m.from_user.id, "demo_slot_added", slot_id, f"type={kind}; label={label}")
    await state.clear()
    await m.answer(f"Тестовый слот #{slot_id} добавлен на склад.", reply_markup=kb([[('Открыть склад', 'adm_stock')], [('В админ-панель', 'admin_home')]]))

@dp.callback_query(F.data.startswith("admuser:"))
async def admin_user(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    uid=int(c.data.split(":")[1]); u=await user_row(uid)
    if not u: return await c.answer("Пользователь не найден",show_alert=True)
    count=await db.one("SELECT COUNT(*) n FROM links WHERE assigned_user=?",(uid,))
    current_link = await db.one("SELECT id,url FROM links WHERE id=? AND assigned_user=?", (u["current_link_id"], uid)) if u["current_link_id"] else None
    paid=await db.one("SELECT COALESCE(SUM(amount),0) n FROM payout_requests WHERE user_id=? AND status='paid'",(uid,))
    link_info = f"\nТекущая ссылка: #{current_link['id']} — {current_link['url']}" if current_link else "\nТекущая ссылка: нет"
    restricted = False
    if u["restricted_until"]:
        try: restricted = datetime.fromisoformat(u["restricted_until"]) > datetime.now(timezone.utc)
        except ValueError: pass
    ban_button = ("Разбанить ✅",f"unban:{uid}") if u["banned"] else ("Бан ⛔",f"ban:{uid}")
    restrict_button = ("Снять ограничение ✅",f"unrestrict:{uid}") if restricted else ("Ограничить доступ ⚠️",f"restrict:{uid}")
    await edit_panel(c, f"Участник {u['first_name']} (@{u['username'] or 'нет'})\nID: {uid}\nРегистрация: {u['joined_at']}\nВзято ссылок: {count['n']}{link_info}\nЗаработал: ${paid['n']:.1f}\nБаланс: ${u.get('balance',0):.1f}\nДолжность: {u['role']}",
      reply_markup=kb([[ban_button],[restrict_button],
                       [("Забрать ссылку🫴",f"revoke:{uid}")],[("Управление должностью🚀",f"role:{uid}")],
                       [("Назад↩️","adm_users")]]))
    await c.answer()

@dp.callback_query(F.data.startswith("ban:"))
async def ban_user(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    uid=int(c.data.split(":")[1]); await db.run("UPDATE users SET banned=1 WHERE id=?",(uid,)); await db.audit(c.from_user.id,"user_banned",uid)
    await edit_panel(c, "Пользователь заблокирован.",reply_markup=kb([[("К участнику",f"admuser:{uid}")]])); await c.answer()

@dp.callback_query(F.data.startswith("unban:"))
async def unban_user(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    uid=int(c.data.split(":")[1]); await db.run("UPDATE users SET banned=0 WHERE id=?",(uid,)); await db.audit(c.from_user.id,"user_unbanned",uid)
    await edit_panel(c, "Пользователь разблокирован.",reply_markup=kb([[("К участнику",f"admuser:{uid}")]])); await c.answer()

@dp.callback_query(F.data.startswith("unrestrict:"))
async def unrestrict_user(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    uid=int(c.data.split(":")[1]); await db.run("UPDATE users SET restricted_until=NULL WHERE id=?",(uid,)); await db.audit(c.from_user.id,"user_unrestricted",uid)
    await edit_panel(c, "Ограничение снято.",reply_markup=kb([[("К участнику",f"admuser:{uid}")]])); await c.answer()

@dp.callback_query(F.data.startswith("restrict:"))
async def restrict(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    uid=int(c.data.split(":")[1])
    await edit_panel(c, "На какой срок ограничить доступ?",reply_markup=kb([[("1 час",f"restrictset:{uid}:1")],[("1 день",f"restrictset:{uid}:24")],[("Месяц",f"restrictset:{uid}:720")],[("Назад","adm_users")]]))
    await c.answer()

@dp.callback_query(F.data.startswith("restrictset:"))
async def restrict_set(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    _,uid,hours=c.data.split(":")
    until=(datetime.now(timezone.utc)+timedelta(hours=int(hours))).isoformat()
    await db.run("UPDATE users SET restricted_until=? WHERE id=?",(until,int(uid))); await db.audit(c.from_user.id,"user_restricted",int(uid),f"hours={hours}")
    await edit_panel(c, "Доступ ограничен.",reply_markup=kb([[("К участнику",f"admuser:{uid}")]])); await c.answer()

@dp.callback_query(F.data.startswith("revoke:"))
async def revoke(c:CallbackQuery,state:FSMContext):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    uid=int(c.data.split(":")[1]); u=await user_row(uid)
    if not u or not u["current_link_id"]: return await c.answer("У участника нет активной ссылки",show_alert=True)
    await state.update_data(revoke_uid=uid)
    await state.set_state(Flow.admin_reason)
    await edit_panel(c, "Введите причину по которой отбираете ссылку:",reply_markup=kb([[("Отмена ↩️","admin_home")]])); await c.answer()

@dp.message(Flow.admin_reason, not_command)
async def revoke_reason(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    reason=(m.text or "").strip()
    if not reason: return await m.answer("Отправьте причину текстом.")
    d=await state.get_data(); uid=d.get("revoke_uid")
    u=await user_row(uid) if uid else None
    await state.clear()
    if not u or not u["current_link_id"]:
        return await m.answer("У участника уже нет активной ссылки.",reply_markup=kb([[("В админ-панель","admin_home")]]))
    await db.run("UPDATE links SET active=0 WHERE id=?",(u["current_link_id"],))
    await db.run("UPDATE users SET current_link_id=NULL,current_offer_id=NULL WHERE id=?",(uid,))
    await db.audit(m.from_user.id,"link_revoked",uid,reason)
    sent=await safe_send(uid,f"Администрация забрала у вас ссылку ✊.\nПричина: {reason}")
    await m.answer("Ссылка отозвана." + ("" if sent else " Уведомить участника не удалось."),reply_markup=kb([[("В админ-панель","admin_home")]]))

@dp.callback_query(F.data.startswith("role:"))
async def role_menu(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    uid=int(c.data.split(":")[1]); u=await user_row(uid)
    if not u: return await c.answer("Пользователь не найден",show_alert=True)
    rows=[]
    if u["role"]!="Наставник": rows.append([("Повысить📈",f"roleup:{uid}")])
    if u["role"]!="Новичок": rows.append([("Понизить📉",f"roledown:{uid}")])
    rows.append([("Назад↩️","adm_users")])
    await edit_panel(c, "Выберите кнопку ниже, чтобы управлять должностью:",reply_markup=kb(rows)); await c.answer()

async def change_role(c,uid,up):
    u=await user_row(uid); idx=ROLES.index(u["role"])
    new=ROLES[min(3,idx+1) if up else max(0,idx-1)]
    await db.run("UPDATE users SET role=? WHERE id=?",(new,uid)); await db.audit(c.from_user.id,"role_changed",uid,f"{u['role']} -> {new}")
    if u["role"] == "Наставник" and new != "Наставник":
        # Existing pupils return to the standard price; historical paid commissions
        # remain attached to payout_requests.mentor_id for accurate accounting.
        await db.run("UPDATE users SET mentor_id=NULL WHERE mentor_id=?",(uid,))
        t=await db.one("SELECT * FROM teams WHERE owner_id=?",(uid,))
        if t:
            await db.run("UPDATE users SET team_id=NULL WHERE team_id=?",(t["id"],))
            await db.run("DELETE FROM events WHERE team_id=?",(t["id"],))
            await db.run("DELETE FROM teams WHERE id=?",(t["id"],))
    await safe_send(uid, f"Ваша должность изменена: {new}")
    await edit_panel(c, f"Новая должность: {new}",reply_markup=kb([[("К участнику",f"admuser:{uid}")]])); await c.answer()

@dp.callback_query(F.data.startswith("roleup:"))
async def role_up(c:CallbackQuery):
    if await require_admin(c): await change_role(c,int(c.data.split(":")[1]),True)
    else: await c.answer("Нет доступа",show_alert=True)

@dp.callback_query(F.data.startswith("roledown:"))
async def role_down(c:CallbackQuery):
    if await require_admin(c): await change_role(c,int(c.data.split(":")[1]),False)
    else: await c.answer("Нет доступа",show_alert=True)

@dp.message(Flow.offer_title, not_command)
async def offer_title(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    if not m.text or len(m.text.strip()) > 45: return await m.answer("Название oффepa должно быть не длиннее 45 символов.")
    await state.update_data(offer_title=m.text.strip()); await state.set_state(Flow.offer_min)
    await m.answer("Укажите минимальное число лидов для выплаты:")

@dp.message(Flow.offer_min, not_command)
async def offer_min(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    try: n=int(m.text); assert n>=1
    except: return await m.answer("Введите целое число больше нуля.")
    await state.update_data(offer_min=n,links=[]); await state.set_state(Flow.offer_channel)
    await m.answer("Укажите название канала/источника трафика для этого oффepa:")

@dp.message(Flow.offer_channel, not_command)
async def offer_channel(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    if not m.text or len(m.text)>100: return await m.answer("Название канала должно быть до 100 символов.")
    await state.update_data(offer_channel=m.text.strip()); await state.set_state(Flow.offer_links)
    await m.answer("Скидывайте ссылки для офера в формате: 1. https://...\n"
                   "Каждая ссылка отдельным сообщением. Когда закончите, нажмите /continue.")

@dp.message(Flow.offer_links, not_command)
async def offer_link_add(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    found=re.findall(r"https?://\S+",m.text or m.caption or "")
    if not found: return await m.answer("Не нашёл ссылку. Отправьте URL, начинающийся с http:// или https://.")
    d=await state.get_data(); links=list(d.get("links",[]))
    links.extend(url.rstrip(".,)") for url in found)
    await state.update_data(links=links)
    await m.answer(f"Получено ссылок *{len(links)}* ✅",parse_mode="Markdown")

@dp.message(Command("continue"))
async def continue_offer(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID):
        return await deny_admin_command(m)
    try:
        await m.delete()
    except Exception:
        pass
    if await state.get_state()!=Flow.offer_links.state: return
    d=await state.get_data()
    if not d.get("links"): return await m.answer("Добавьте хотя бы одну ссылку.")
    await state.set_state(Flow.offer_price); await m.answer("Укажите прайс за 1 лида (например 0.8):")

@dp.message(Flow.offer_price, not_command)
async def offer_price(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    try:
        if not m.text: raise ValueError()
        price=float(Decimal(m.text.replace(",",".")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)); assert price>0 and price <= 1000
    except: return await m.answer("Введите положительное число, например 0.8.")
    d=await state.get_data()
    oid=await db.run("INSERT INTO offers(title,min_leads,price,channel,created_at) VALUES(?,?,?,?,?)",
                     (d["offer_title"],d["offer_min"],price,d["offer_channel"],now()))
    added=0
    for url in d["links"]:
        try:
            await db.run("INSERT INTO links(offer_id,url) VALUES(?,?)",(oid,url)); added += 1
        except Exception:
            pass
    await state.clear(); await m.answer(f"Oффepa создан. Ссылок добавлено: {added} (дубликаты пропущены).",reply_markup=kb([[("В админ-панель", "admin_home")]]))

async def show_link_stats(c, lid, note=""):
    total=await db.one("SELECT COALESCE(SUM(delta),0) n FROM lead_log WHERE link_id=?",(lid,))
    await edit_panel(c, f"{note}Ссылка #{lid}. Лидов: {total['n']}\nВыберете что нужно сделать со ссылкой:",
        reply_markup=kb([[("+1 лид",f"lead:{lid}:1"),("+10",f"lead:{lid}:10")],[("-1 лид",f"lead:{lid}:-1"),("-10",f"lead:{lid}:-10")],[("Назад ↩️","adm_stats")]]))

@dp.callback_query(F.data.startswith("linkstats:"))
async def link_stats(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    lid=int(c.data.split(":")[1]); link=await db.one("SELECT * FROM links WHERE id=?",(lid,))
    if not link: return await c.answer("Ссылка не найдена")
    await show_link_stats(c, lid)
    await c.answer()

@dp.callback_query(F.data.startswith("lead:"))
async def lead_change(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    _,lid,delta=c.data.split(":"); lid=int(lid); delta=int(delta)
    link=await db.one("SELECT * FROM links WHERE id=?",(lid,))
    if not link or not link["assigned_user"]:
        return await c.answer("Ссылка ещё не выдана участнику.", show_alert=True)
    async with money_lock(link["assigned_user"]):
        current = await db.one("SELECT COALESCE(SUM(delta),0) n FROM lead_log WHERE link_id=?", (lid,))
        reserved = await db.one("SELECT COALESCE(SUM(leads),0) n FROM payout_requests WHERE link_id=? AND status IN ('pending','paid')", (lid,))
        if current["n"] + delta < 0:
            return await c.answer("Количество лидов не может быть отрицательным.", show_alert=True)
        if delta < 0 and current["n"] + delta < reserved["n"]:
            return await c.answer("Нельзя уменьшить лиды ниже уже поданных/оплаченных.", show_alert=True)
        await db.run("INSERT INTO lead_log(user_id,link_id,delta,created_at,admin_id) VALUES(?,?,?,?,?)",
                     (link["assigned_user"],lid,delta,now(),c.from_user.id))
    await db.audit(c.from_user.id,"lead_adjusted",link["assigned_user"],f"link={lid}; delta={delta}")
    await show_link_stats(c, lid, "Статистика обновлена.\n\n")
    await c.answer()



@dp.callback_query(F.data.startswith("wd_detail:"))
async def withdrawal_detail(c: CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа", show_alert=True)
    rid=int(c.data.split(":")[1])
    r=await db.one("SELECT * FROM withdrawals WHERE id=?",(rid,))
    u=await user_row(r["user_id"]) if r else None
    link=await db.one("SELECT id,url FROM links WHERE id=?",(u["current_link_id"],)) if u and u["current_link_id"] else None
    if not r or not u: return await c.answer("Заявка не найдена",show_alert=True)
    link_label = f"#{link['id']} — {link['url']}" if link else "нет"
    text_body=f"Заявка #{rid}\nУчастник: {u['first_name']} (@{u['username'] or 'нет'}) · ID {u['id']}\nСумма: ${r['amount']:.1f}\nСсылка: {link_label}"
    await edit_panel(c,text_body,reply_markup=kb([[("Отклонить ❌",f"wd_reject:{rid}"),("Выплачено ✅",f"wd_paid:{rid}")],[("Назад ↩️","adm_withdrawals")]]))
    await c.answer()

@dp.callback_query(F.data.startswith("wd_"))
async def withdrawal_review(c: CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа", show_alert=True)
    action, raw_id = c.data.split(":")
    request_id = int(raw_id)
    status = "paid" if action == "wd_paid" else "rejected"
    row = await db.one("UPDATE withdrawals SET status=?,reviewed_at=?,admin_id=? WHERE id=? AND status='pending' RETURNING user_id,amount",
                       (status, now(), c.from_user.id, request_id))
    if not row: return await c.answer("Заявка уже обработана", show_alert=True)
    user = await user_row(row["user_id"])
    if status == "paid":
        message = f"Заявка на вывод #{request_id} одобрена и отмечена как выплаченная. Сумма: ${row['amount']:.1f}."
    else:
        message = f"Заявка на вывод #{request_id} отклонена администрацией. Сумма ${row['amount']:.1f} не возвращается на баланс согласно правилам."
    try: await bot.send_message(row["user_id"], message)
    except Exception: log.exception("Не удалось уведомить пользователя о заявке на вывод")
    await db.audit(c.from_user.id, f"withdrawal_{status}", row["user_id"], f"request={request_id}; amount={row['amount']}")
    await edit_panel(c, f"Заявка на вывод #{request_id}: { 'выплачена' if status == 'paid' else 'отклонена'}.",
                     reply_markup=kb([[("К заявкам","adm_withdrawals")],[("В админ-панель","admin_home")]]))
    await c.answer("Решение сохранено")

@dp.callback_query(F.data.startswith("payoutreq:"))
async def payout_detail(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    rid=int(c.data.split(":")[1]); r=await db.one("SELECT * FROM payout_requests WHERE id=?",(rid,))
    u=await user_row(r["user_id"]) if r else None
    if not r or not u: return await c.answer("Заявка не найдена",show_alert=True)
    details = (f"Трафер: @{u['username'] or u['first_name']}\nНомер ссылки: {r['link_id']}\n"
        f"Кол-во лидов: {r['leads']}\nСумма к оплате: ${r['amount']:.1f}\nСчет для оплаты: {r['invoice'] or 'не прислан'}")
    if not r["invoice"]:
        await edit_panel(c, details + "\n\nОжидается ссылка на счёт CryptoBot от участника.", reply_markup=kb([[("Отклонить ❌",f"reject:{rid}")],[("Назад ↩️", "adm_payouts")]]))
    else:
        await edit_panel(c, details, reply_markup=kb([[ ("Оплачено ✅",f"paid:{rid}")],[ ("Срезать ✂️",f"cut:{rid}")],[ ("Отклонить ❌",f"reject:{rid}")],[ ("Назад ↩️","adm_payouts")]]))
    await c.answer()

@dp.callback_query(F.data.startswith("paid:"))
async def payout_paid(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    rid=int(c.data.split(":")[1]); r=await db.one("SELECT * FROM payout_requests WHERE id=?",(rid,))
    if not r or not r["invoice"]: return await c.answer("Счёт CryptoBot ещё не получен",show_alert=True)
    settled = await db.settle_payout(rid, c.from_user.id, "paid")
    if not settled: return await c.answer("Заявка уже обработана",show_alert=True)
    await db.audit(c.from_user.id,"payout_paid",settled["user_id"],f"request={rid}; amount={settled['amount']}")
    await safe_send(settled["user_id"],f"Вам пришла выплата в размере ${settled['amount']:.1f} на CryptoBot. Срезов нет")
    await edit_panel(c, "Заявка отмечена как оплаченная.",reply_markup=kb([[("В админ-панель","admin_home")]])); await c.answer()

@dp.callback_query(F.data.startswith("reject:"))
async def payout_reject(c:CallbackQuery):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    rid=int(c.data.split(":")[1]); r=await db.one("SELECT * FROM payout_requests WHERE id=?",(rid,))
    if not r: return await c.answer("Заявка не найдена",show_alert=True)
    settled = await db.settle_payout(rid, c.from_user.id, "rejected")
    if not settled: return await c.answer("Заявка уже обработана",show_alert=True)
    await db.audit(c.from_user.id,"payout_rejected",settled["user_id"],f"request={rid}")
    try: await bot.send_message(settled["user_id"],f"Ваша заявка на выплату #{rid} отклонена администрацией. Обратитесь к администратору за подробностями.")
    except Exception: pass
    await edit_panel(c, "Заявка отклонена; лиды не списаны и могут быть поданы повторно.",reply_markup=kb([[("В админ-панель","admin_home")]]))
    await c.answer()

@dp.callback_query(F.data.startswith("cut:"))
async def payout_cut(c:CallbackQuery,state:FSMContext):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    rid=int(c.data.split(":")[1]); req=await db.one("SELECT * FROM payout_requests WHERE id=?",(rid,))
    if not req or not req["invoice"]: return await c.answer("Счёт CryptoBot ещё не получен",show_alert=True)
    await state.update_data(cut_request=rid)
    await state.set_state(Flow.admin_cut); await edit_panel(c, "Сколько лидов срезать?",reply_markup=kb([[("Отмена ↩️","admin_home")]])); await c.answer()

@dp.message(Flow.admin_cut, not_command)
async def payout_cut_count(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    try: cuts=int(m.text)
    except: return await m.answer("Введите целое число.")
    d=await state.get_data(); r=await db.one("SELECT * FROM payout_requests WHERE id=?",(d["cut_request"],))
    if not r or r["status"]!="pending":
        await state.clear(); return await m.answer("Заявка уже обработана.")
    if cuts<0 or cuts>r["leads"]: return await m.answer(f"Введите число от 0 до {r['leads']}.")
    try: settled=await db.settle_payout(r["id"],m.from_user.id,"paid",cuts)
    except ValueError: return await m.answer("Некорректное число срезов.")
    if not settled:
        await state.clear(); return await m.answer("Заявка уже обработана другим администратором.")
    amount=settled["amount"]
    await db.audit(m.from_user.id,"payout_cut",settled["user_id"],f"request={r['id']}; cuts={cuts}; amount={amount}")
    await safe_send(settled["user_id"],f"Вам пришла выплата в размере: ${amount:.1f} на CryptoBot. Срезы: {cuts} пдп")
    await state.clear(); await m.answer("Выплата обработана.")

@dp.message(Flow.add_admin, not_command)
async def add_admin(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    try: uid=int(m.text)
    except: return await m.answer("Нужен числовой Telegram ID.")
    await state.update_data(new_admin=uid)
    await m.answer(f"Точно добавить id {uid}?",reply_markup=kb([[("Да", "addadmin_yes"),("Нет","addadmin_no")]]))

@dp.callback_query(F.data.in_({"addadmin_yes","addadmin_no"}))
async def add_admin_confirm(c:CallbackQuery,state:FSMContext):
    if not await require_admin(c): return await c.answer("Нет доступа",show_alert=True)
    d=await state.get_data(); uid=d.get("new_admin")
    if c.data=="addadmin_yes" and uid:
        await db.run("INSERT OR IGNORE INTO admins(user_id,added_at) VALUES(?,?)",(uid,now())); await db.audit(c.from_user.id,"admin_added",uid)
        await edit_panel(c, f"Пользователь {uid} теперь администратор! Для удаления используйте /admdel_{uid}")
        try: await bot.send_message(uid,"Поздравляем! Вы стали администратором!")
        except: pass
    else: await edit_panel(c, "Действие отменено.")
    await state.clear(); await c.answer()

@dp.message(F.text.regexp(r"^/admdel_\d+$"))
async def del_admin(m:Message):
    if m.from_user.id!=SUPERADMIN_ID:
        if await db.is_admin(m.from_user.id,OWNER_ID):
            await m.answer("Удалять администраторов может только суперадминистратор.")
        return
    uid=int(m.text.split("_",1)[1])
    await db.run("DELETE FROM admins WHERE user_id=?",(uid,)); await db.audit(m.from_user.id,"admin_removed",uid)
    await m.answer(f"Администратор {uid} удалён.")

@dp.message(Flow.news_title, not_command)
async def news_title(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    if not m.text or len(m.text.strip()) > 60: return await m.answer("Заголовок новости должен быть не длиннее 60 символов.")
    await state.update_data(news_title=m.text.strip()); await state.set_state(Flow.news_body)
    await m.answer("Введите текст новости:")

@dp.message(Flow.news_body, not_command)
async def news_body(m:Message,state:FSMContext):
    if not await db.is_admin(m.from_user.id,OWNER_ID): return
    d=await state.get_data(); body=(m.text or "").strip()
    if not body: return await m.answer("Отправьте текст новости сообщением.")
    await db.run("INSERT INTO news(title,body,created_at) VALUES(?,?,?)",(d["news_title"],body,now()))
    await state.clear(); await m.answer("Новость опубликована.")


@dp.message(Command("plus"))
async def balance_plus(m: Message):
    if not await require_admin(m): return await deny_admin_command(m)
    parts = (m.text or "").split()
    if len(parts) == 3 and parts[2].isdigit():
        raw_amount, uid = parts[1], int(parts[2])
    else:
        return await m.answer("Формат: /plus сумма ID_пользователя\nПример: /plus 10.5 123456789")
    try: amount = Decimal(raw_amount.replace(",", ".")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    except Exception: return await m.answer("Сумма должна быть числом, например /plus 10.5")
    if amount <= 0: return await m.answer("Сумма должна быть больше нуля.")
    await db.run("UPDATE users SET balance=balance+? WHERE id=?", (float(amount), uid))
    u = await user_row(uid)
    if not u: return await m.answer("Пользователь не найден.")
    await db.audit(m.from_user.id,"balance_plus",uid,str(amount))
    await m.answer(f"Баланс пользователя {uid} увеличен на ${amount:.1f}. Новый баланс: ${u['balance']:.1f}.")

@dp.message(Command("minus"))
async def balance_minus(m: Message):
    if not await require_admin(m): return await deny_admin_command(m)
    parts = (m.text or "").split()
    if len(parts) == 3 and parts[2].isdigit():
        raw_amount, uid = parts[1], int(parts[2])
    else:
        return await m.answer("Формат: /minus сумма ID_пользователя\nПример: /minus 10.5 123456789")
    try: amount = Decimal(raw_amount.replace(",", ".")).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    except Exception: return await m.answer("Сумма должна быть числом, например /minus 10.5")
    if amount <= 0: return await m.answer("Сумма должна быть больше нуля.")
    updated = await db.one("UPDATE users SET balance=balance-? WHERE id=? AND balance>=? RETURNING balance", (float(amount),uid,float(amount)))
    u = await user_row(uid)
    if not u: return await m.answer("Пользователь не найден.")
    if not updated: return await m.answer("Недостаточно средств на балансе пользователя.")
    await db.audit(m.from_user.id,"balance_minus",uid,str(amount))
    await m.answer(f"Баланс пользователя {uid}: ${updated['balance']:.1f}.")

async def health(request: web.Request):
    """Проверка доступности веб-сервиса Render."""
    return web.json_response({"status": "ok", "service": "warden-team-bot"})


async def on_startup(app: web.Application):
    if not TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения Render")

    # Каталог /var/data подключён как Persistent Disk в render.yaml.
    await db.init()
    global client_pool_service, lease_service, code_login, lease_stop, lease_task, ACCOUNTS_READY, code_monitor_stop, code_monitor_task
    try:
        crypto.validate_key()
        ACCOUNTS_READY = True
    except Exception as exc:
        ACCOUNTS_READY = False
        log.warning("Раздел аккаунтов отключён: %s", exc)
    client_pool_service = client_pool.configure(db)
    lease_service = lease.configure(db, client_pool_service, ACCOUNT_LEASE_MIN, ACCOUNT_LOCK_MIN, alert_session_lost)
    code_login = CodeLoginManager(db, client_pool_service)
    await code_login.cleanup_expired()
    lease_stop = asyncio.Event()
    lease_task = asyncio.create_task(lease_service.scheduler(lease_stop))
    from services.code_monitor import monitor_login_codes
    global code_monitor_stop, code_monitor_task
    code_monitor_stop = asyncio.Event()
    code_monitor_task = asyncio.create_task(monitor_login_codes(code_monitor_stop))
    guard = AccessGuard()
    dp.message.middleware(guard)
    dp.callback_query.middleware(guard)

    me = await bot.get_me()
    from aiogram.types import BotCommand
    await bot.set_my_commands([
        BotCommand(command="start", description="Открыть панель"),
        BotCommand(command="cancel", description="Отменить действие"),
    ])

    webhook_base = (os.getenv("WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    webhook_path = os.getenv("WEBHOOK_PATH", "/telegram/webhook")
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not webhook_base:
        raise RuntimeError("Render не передал RENDER_EXTERNAL_URL. Проверьте тип сервиса Web Service.")
    if not webhook_secret or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", webhook_secret):
        raise RuntimeError("Задайте WEBHOOK_SECRET: 1–256 символов A-Z, a-z, 0-9, _ или -.")
    if not webhook_path.startswith("/"):
        webhook_path = "/" + webhook_path

    await bot.set_webhook(
        url=f"{webhook_base}{webhook_path}",
        secret_token=webhook_secret,
        allowed_updates=dp.resolve_used_update_types(),
        drop_pending_updates=False,
    )
    await dp.emit_startup(bot=bot)

    log.info("Webhook запущен для @%s; URL=%s%s", me.username, webhook_base, webhook_path)


async def on_shutdown(app: web.Application):
    await dp.emit_shutdown(bot=bot)
    global lease_stop, lease_task
    if lease_stop:
        lease_stop.set()
    if lease_task:
        lease_task.cancel()
    if code_monitor_stop:
        code_monitor_stop.set()
    if code_monitor_task:
        code_monitor_task.cancel()
    if client_pool_service:
        await client_pool_service.shutdown()
    await bot.session.close()
    log.info("Warden Team Web Service остановлен")



async def run_polling_local():
    """Режим polling оставлен для локальной разработки; Render работает через webhook."""
    if not TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN")
    await db.init()
    global client_pool_service, lease_service, code_login, lease_stop, lease_task, ACCOUNTS_READY
    try:
        crypto.validate_key()
        ACCOUNTS_READY = True
    except Exception as exc:
        ACCOUNTS_READY = False
        log.warning("Раздел аккаунтов отключён: %s", exc)
    client_pool_service = client_pool.configure(db)
    lease_service = lease.configure(db, client_pool_service, ACCOUNT_LEASE_MIN, ACCOUNT_LOCK_MIN, alert_session_lost)
    code_login = CodeLoginManager(db, client_pool_service)
    await code_login.cleanup_expired()
    lease_stop = asyncio.Event()
    lease_task = asyncio.create_task(lease_service.scheduler(lease_stop))
    from services.code_monitor import monitor_login_codes
    code_monitor_stop = asyncio.Event()
    code_monitor_task = asyncio.create_task(monitor_login_codes(code_monitor_stop))
    dp.message.middleware(AccessGuard())
    dp.callback_query.middleware(AccessGuard())
    await bot.delete_webhook(drop_pending_updates=False)
    me = await bot.get_me()
    log.info("Локальный polling запущен для @%s (id=%s)", me.username, me.id)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if code_monitor_stop:
            code_monitor_stop.set()
        if code_monitor_task:
            code_monitor_task.cancel()
        if lease_stop:
            lease_stop.set()
        if lease_task:
            lease_task.cancel()
        if client_pool_service:
            await client_pool_service.shutdown()
        await bot.session.close()


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    webhook_path = os.getenv("WEBHOOK_PATH", "/telegram/webhook")
    if not webhook_path.startswith("/"):
        webhook_path = "/" + webhook_path
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=webhook_secret or None,
    ).register(app, path=webhook_path)

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app

if __name__ == "__main__":
    # Handler modules import bot as app; alias this running module to avoid a second bot instance.
    import sys
    sys.modules.setdefault("bot", sys.modules[__name__])

from handlers import accounts_admin, accounts_user as accounts_user_router
dp.include_router(accounts_admin.router)
dp.include_router(accounts_user_router.router)

if __name__ == "__main__":
    if os.getenv("BOT_MODE", "polling").lower() == "polling":
        asyncio.run(run_polling_local())
    else:
        port = int(os.getenv("PORT", "10000"))
        web.run_app(create_app(), host="0.0.0.0", port=port, access_log=log)

