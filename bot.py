import asyncio, os, json, time, hmac, hashlib, sqlite3, secrets, string, gzip, shutil, re
from urllib.parse import parse_qsl
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, FSInputFile, BotCommand, BotCommandScopeChat, MenuButtonWebApp
from dotenv import load_dotenv
import logging, traceback
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("asteryx")

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
AI_KEY = os.getenv("ANTHROPIC_API_KEY", "")  # пусто — поддержка работает без нейросети
AI_MODEL = os.getenv("AI_MODEL", "claude-haiku-5-5")
SHOP_URL = "https://brtxv.github.io/ASTERYX-SHOP/?v=3"
ORIGIN = "https://brtxv.github.io"            # откуда разрешены запросы (мини-апп)
LOGO_FILE = "/opt/asteryx/logo_id.txt"
DB_FILE = "/opt/asteryx/shop.db"
os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
DATA_URL = "https://api.github.com/repos/brtxv/ASTERYX-SHOP/contents/data.json"
MANAGER = "asteryx_help"
CUR = "₽"
SUPPORT_NICK = "asteryx_support"
FILES_DIR = "/opt/asteryx/chat_files"
os.makedirs(FILES_DIR, exist_ok=True)
WITHDRAW_FEE = 10  # комиссия удерживается только при выводе продавцом
MIN_PAYOUT = 500  # минимальная сумма вывода (до удержания комиссии)
ST = {"new": "В процессе", "processing": "В работе", "done": "Выполнено", "rejected": "Отклонён", "cancelled": "Отменён", "delivered": "Ждёт подтверждения", "problem": "Проблема"}

GREETING = (
    "✨ ASTERYX SHOP — покупайте и продавайте цифровые товары безопасно.\n\n"
    "1️⃣ Выберите товар и оформите заказ\n"
    "2️⃣ Оплата заморожена, пока вы не получите товар\n"
    "3️⃣ Подтвердите получение — продавец получит деньги\n\n"
    "👇 Нажмите «Открыть магазин»"
)

# ---------- база ----------
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")      # быстрее и безопаснее при сбое питания
db.execute("PRAGMA synchronous=NORMAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS orders(
  id TEXT PRIMARY KEY, user_id INTEGER, username TEXT, name TEXT, items TEXT,
  total INTEGER, discount INTEGER DEFAULT 0, promo TEXT, status TEXT,
  reason TEXT, comment TEXT, created INTEGER, updated INTEGER);
CREATE TABLE IF NOT EXISTS reviews(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, product_id INTEGER, user_id INTEGER,
  name TEXT, rating INTEGER, text TEXT, created INTEGER, UNIQUE(order_id, product_id));
CREATE TABLE IF NOT EXISTS promos(
  code TEXT PRIMARY KEY, kind TEXT, value INTEGER, max_uses INTEGER DEFAULT 0,
  uses INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS seller_reviews(
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, seller TEXT, user_id INTEGER,
  name TEXT, rating INTEGER, text TEXT, created INTEGER, UNIQUE(order_id, seller));
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread TEXT, sender_id INTEGER, name TEXT, text TEXT, created INTEGER);
CREATE TABLE IF NOT EXISTS chat_reads(
  user_id INTEGER, thread TEXT, last_id INTEGER DEFAULT 0, PRIMARY KEY(user_id, thread));
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, name TEXT, balance INTEGER DEFAULT 0, created INTEGER);
CREATE TABLE IF NOT EXISTS balance_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER, note TEXT, created INTEGER);
""")
db.commit()
try:  # новая колонка: ник продавца заказа
    db.execute("ALTER TABLE orders ADD COLUMN seller TEXT DEFAULT ''")
    db.commit()
except sqlite3.OperationalError:
    pass
for _q in ("ALTER TABLE orders ADD COLUMN paid INTEGER DEFAULT 0", "ALTER TABLE users ADD COLUMN earned INTEGER DEFAULT 0"):
    try:  # paid — деньги заказа в заморозке; earned — заработок продавца (можно вывести)
        db.execute(_q)
        db.commit()
    except sqlite3.OperationalError:
        pass
db.executescript("""
CREATE TABLE IF NOT EXISTS payouts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER,
  details TEXT, status TEXT DEFAULT 'pending', created INTEGER,
  fee INTEGER DEFAULT 0, net INTEGER DEFAULT 0, method TEXT DEFAULT 'card'
);
CREATE TABLE IF NOT EXISTS topups(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER,
  status TEXT DEFAULT 'pending', created INTEGER, method TEXT DEFAULT 'other'
);
CREATE TABLE IF NOT EXISTS app_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS platform_ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, amount INTEGER,
  ref TEXT, note TEXT, created INTEGER
);
""")
for _q in (
    "ALTER TABLE payouts ADD COLUMN fee INTEGER DEFAULT 0",
    "ALTER TABLE payouts ADD COLUMN net INTEGER DEFAULT 0",
    "ALTER TABLE payouts ADD COLUMN method TEXT DEFAULT 'card'",
    "ALTER TABLE topups ADD COLUMN method TEXT DEFAULT 'other'",
):
    try:
        db.execute(_q)
        db.commit()
    except sqlite3.OperationalError:
        pass
# Old payout records predate fee/net: preserve historical amounts without retroactive fee.
db.execute("UPDATE payouts SET net=amount WHERE net=0 AND status IN ('pending','paid')")
db.commit()

for _q in (  # индексы: чтобы база не тормозила, когда заказов и сообщений станет много
    "CREATE INDEX IF NOT EXISTS ix_orders_user ON orders(user_id)",
    "CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(status)",
    "CREATE INDEX IF NOT EXISTS ix_orders_seller ON orders(seller)",
    "CREATE INDEX IF NOT EXISTS ix_messages_thread ON messages(thread)",
    "CREATE INDEX IF NOT EXISTS ix_balance_log_user ON balance_log(user_id)",
    "CREATE INDEX IF NOT EXISTS ix_payouts_user ON payouts(user_id)",
    "CREATE INDEX IF NOT EXISTS ix_topups_user ON topups(user_id)",
):
    try:
        db.execute(_q)
        db.commit()
    except sqlite3.OperationalError:
        pass


def now():
    return int(time.time())


SEEN = {}  # user_id -> время последней активности (в памяти)
ONLINE_SEC = 90


def touch(uid):
    SEEN[uid] = time.time()


def is_online(uid):
    return time.time() - SEEN.get(uid, 0) < ONLINE_SEC


def online_count():
    t = time.time()
    return sum(1 for v in SEEN.values() if t - v < ONLINE_SEC)


def rows(q, a=()):
    return [dict(r) for r in db.execute(q, a).fetchall()]


def one(q, a=()):
    r = db.execute(q, a).fetchone()
    return dict(r) if r else None


def ok(**k):
    return web.json_response({"ok": True, **k})


def fail(msg, code=400):
    return web.json_response({"error": msg}, status=code)


# ---------- проверка подписи Telegram (initData) ----------
def check_init(init):
    try:
        d = dict(parse_qsl(init, keep_blank_values=True))
        h = d.pop("hash")
        s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
        key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h):
            return None
        auth_date = int(d.get("auth_date", 0))
        age = int(time.time()) - auth_date
        if auth_date <= 0 or age < -30 or age > 86400:
            return None
        return json.loads(d["user"])
    except Exception:
        return None


def active_ban(uid):
    return one("SELECT * FROM bans WHERE user_id=? AND (until=0 OR until>?)", (uid, now()))


def banned_nicks():
    t = now()
    s = {(r["username"] or "").lower() for r in rows("SELECT username FROM bans WHERE (until=0 OR until>?) AND username!=''", (t,))}
    s |= {r["username"].lower() for r in rows("SELECT username FROM users WHERE username!='' AND id IN (SELECT user_id FROM bans WHERE until=0 OR until>?)", (t,))}
    return s


RATE = {  # имя обработчика: [(запросов, за сколько секунд), ...]
    "h_order": [(6, 60), (60, 86400)],
    "h_chat_send": [(25, 60)],
    "h_upload": [(6, 60), (60, 86400)],
    "h_report": [(5, 300)],
    "h_topup": [(5, 300)],
    "h_withdraw": [(5, 300)],
    "h_p_add": [(5, 3600)],
    "ai": [(5, 60), (30, 86400)],
    "h_promo": [(10, 60), (100, 86400)],
}
RATE_DEFAULT = [(240, 60)]
_hits = {}
_err_seen = {}


def rate_ok(uid, name):
    t = time.time()
    lim = RATE.get(name, RATE_DEFAULT)
    if len(_hits) > 5000:
        for k in [k for k, q in _hits.items() if not q or q[-1] < t - k[2]]:
            del _hits[k]
    for n, sec in lim:
        q = _hits.setdefault((uid, name, sec), [])
        while q and q[0] < t - sec:
            q.pop(0)
        if len(q) >= n:
            return False
    for n, sec in lim:
        _hits[(uid, name, sec)].append(t)
    return True


def report_error(where, exc):
    log.error("%s: %r\n%s", where, exc, traceback.format_exc())
    key, t = (where, type(exc).__name__), time.time()
    if t - _err_seen.get(key, 0) < 600:
        return
    _err_seen[key] = t
    asyncio.create_task(tell(ADMIN_ID, f"⚠️ Ошибка на сервере\n{where}\n{type(exc).__name__}: {str(exc)[:200]}\n\nПодробности: journalctl -u asteryx -n 50 --no-pager"))


def auth(admin=False):
    def deco(fn):
        async def w(req):
            u = check_init(req.headers.get("X-Init-Data", ""))
            if not u:
                return fail("Откройте магазин через бота и попробуйте снова", 401)
            touch(u["id"])
            bn = active_ban(u["id"]) if u["id"] != ADMIN_ID else None
            if bn and bn["kind"] == "full":
                why = f" Причина: {bn['reason']}." if bn["reason"] else ""
                return web.json_response({"error": f"Аккаунт заблокирован.{why} Если это ошибка, напишите в поддержку: @{SUPPORT_NICK}", "banned": True}, status=403)
            if admin and u["id"] != ADMIN_ID:
                return fail("Нет доступа", 403)
            if u["id"] != ADMIN_ID and not rate_ok(u["id"], fn.__name__):
                return fail("Слишком часто, подождите минуту", 429)
            try:
                return await fn(req, u)
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                log.warning("bad request %s: %r", fn.__name__, e)
                return fail("Неверные данные")
        return w
    return deco


@web.middleware
async def cors(req, handler):
    if req.method == "OPTIONS":
        r = web.Response(status=204)
    else:
        try:
            r = await handler(req)
        except web.HTTPException as e:
            r = e
        except Exception as e:
            report_error(req.path, e)
            r = web.json_response({"error": "Ошибка сервера, попробуйте позже"}, status=500)
    r.headers["Access-Control-Allow-Origin"] = ORIGIN
    r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Init-Data"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    r.headers["Vary"] = "Origin"
    return r


db.execute("""CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, seller TEXT, name TEXT, price INTEGER,
  game TEXT, cat TEXT, about TEXT, status TEXT, reason TEXT DEFAULT '', created INTEGER, updated INTEGER)""")
db.execute("CREATE INDEX IF NOT EXISTS ix_products_status ON products(status)")
db.execute("CREATE TABLE IF NOT EXISTS verified(nick TEXT PRIMARY KEY)")
db.execute("""CREATE TABLE IF NOT EXISTS bans(
  user_id INTEGER PRIMARY KEY, username TEXT, kind TEXT, reason TEXT, until INTEGER DEFAULT 0, created INTEGER)""")
db.execute("""CREATE TABLE IF NOT EXISTS reports(
  id INTEGER PRIMARY KEY AUTOINCREMENT, reporter_id INTEGER, reporter_nick TEXT, kind TEXT, target TEXT,
  offender_id INTEGER, offender_nick TEXT, label TEXT, reason TEXT, text TEXT, status TEXT, created INTEGER,
  UNIQUE(reporter_id, kind, target))""")
db.commit()

try:  # продавец заказа по Telegram ID: ник можно сменить, ID нельзя
    db.execute("ALTER TABLE orders ADD COLUMN seller_id INTEGER DEFAULT 0")
except sqlite3.OperationalError:
    pass
for _o in db.execute("SELECT id,seller,items FROM orders WHERE seller!='' AND COALESCE(seller_id,0)=0").fetchall():
    _s = None
    for _i in json.loads(_o["items"]):
        if _i["id"] >= 1_000_000:
            _s = db.execute("SELECT user_id AS id FROM products WHERE id=?", (_i["id"] - 1_000_000,)).fetchone()
            break
    _s = _s or db.execute("SELECT id FROM users WHERE lower(username)=?", (_o["seller"],)).fetchone()
    if _s:
        db.execute("UPDATE orders SET seller_id=? WHERE id=?", (_s["id"], _o["id"]))
db.execute("CREATE INDEX IF NOT EXISTS ix_orders_seller_id ON orders(seller_id)")
db.commit()

for _q in ("ALTER TABLE seller_reviews ADD COLUMN seller_id INTEGER DEFAULT 0", "ALTER TABLE verified ADD COLUMN uid INTEGER DEFAULT 0"):
    try:
        db.execute(_q)
    except sqlite3.OperationalError:
        pass
db.execute("UPDATE seller_reviews SET seller_id=COALESCE((SELECT seller_id FROM orders WHERE orders.id=order_id),0) WHERE COALESCE(seller_id,0)=0")
db.execute("UPDATE verified SET uid=COALESCE((SELECT id FROM users WHERE lower(username)=nick),0) WHERE COALESCE(uid,0)=0")
db.commit()

db.execute("CREATE TABLE IF NOT EXISTS chat_clears(user_id INTEGER, thread TEXT, last_id INTEGER, PRIMARY KEY(user_id, thread))")
db.commit()
CHAT_HIDE_DAYS = 3    # чат закрытой сделки пропадает из списка
CHAT_DELETE_DAYS = 30  # переписка и файлы удаляются с сервера
CLOSED = "('done','rejected','cancelled')"


def cleared_id(uid, th):
    r = one("SELECT last_id FROM chat_clears WHERE user_id=? AND thread=?", (uid, th))
    return r["last_id"] if r else 0


def chat_visible(uid, th):
    last = one("SELECT MAX(id) n FROM messages WHERE thread=?", (th,))["n"] or 0
    if th.startswith("order:"):
        o = one("SELECT status,updated FROM orders WHERE id=?", (th[6:],))
        if o and o["status"] in ("done", "rejected", "cancelled"):
            if o["updated"] < now() - CHAT_HIDE_DAYS * 86400:
                return False
            return not cleared_id(uid, th) or last > cleared_id(uid, th)
        return True
    if th.startswith("dm:"):
        return last > cleared_id(uid, th)
    return True


def purge_chats():
    old = rows(f"SELECT id FROM orders WHERE status IN {CLOSED} AND updated<? "
               "AND id NOT IN (SELECT target FROM reports WHERE kind='order' AND status='new')", (now() - CHAT_DELETE_DAYS * 86400,))
    for o in old:
        th = "order:" + o["id"]
        for m in rows("SELECT text FROM messages WHERE thread=?", (th,)):
            for name in re.findall(r"[0-9a-f]{24}\.[a-z0-9]{1,10}", m["text"]):
                try:
                    os.remove(os.path.join(FILES_DIR, name))
                except OSError:
                    pass
        db.execute("DELETE FROM messages WHERE thread=?", (th,))
    db.execute("DELETE FROM messages WHERE thread LIKE 'notify:%' AND created<?", (now() - 14 * 86400,))
    db.commit()


@auth()
async def h_chats_clear(req, u):
    uid, nick = u["id"], (u.get("username") or "").lower()
    ths = [f"support:{uid}", f"notify:{uid}"]
    ths += [r["thread"] for r in rows("SELECT DISTINCT thread FROM messages WHERE thread LIKE ? OR thread LIKE ?", (f"dm:{uid}:%", f"dm:%:{uid}"))]
    ths += ["order:" + r["id"] for r in rows(
        f"SELECT id FROM orders WHERE status IN {CLOSED} AND (user_id=? OR seller_id=? OR (seller_id=0 AND ?!='' AND seller=?))", (uid, uid, nick, nick))]
    for th in ths:
        db.execute("INSERT OR REPLACE INTO chat_clears(user_id,thread,last_id) "
                   "VALUES(?,?,COALESCE((SELECT MAX(id) FROM messages WHERE thread=?),0))", (uid, th, th))
    db.commit()
    return ok()


# ---------- каталог (цены берём из data.json на GitHub, чтобы клиент не мог подменить) ----------
_cat = {"t": 0, "d": None}


async def _catalog_base(force=False):
    if not force and _cat["d"] is not None and time.time() - _cat["t"] < 60:
        return _cat["d"]
    try:
        async with ClientSession(timeout=ClientTimeout(total=8)) as s:
            async with s.get(DATA_URL, headers={"Accept": "application/vnd.github.raw"}) as r:
                if r.status == 200:
                    j = json.loads(await r.text())
                    _cat["d"] = {int(p["id"]): p for p in j.get("products", [])}
                    _cat["t"] = time.time()
    except Exception:
        pass
    return _cat["d"]


PID_BASE = 1_000_000  # id товаров продавцов = PID_BASE + номер в базе (чтобы не пересекаться с data.json)


def safe(t):
    return str(t or "").translate(str.maketrans({"<": "‹", ">": "›", '"': "”"}))


def srv_product(r):
    return {"id": PID_BASE + r["id"], "rid": r["id"], "name": safe(r["name"]), "price": r["price"], "game": safe(r["game"]),
            "cat": safe(r["cat"]), "emoji": "🛍", "about": r["about"], "seller": r["seller"], "srv": 1}


async def catalog(force=False, all_=False):
    """data.json + товары продавцов. all_=True добавляет скрытые/удалённые (нужно для отзывов о старых заказах)."""
    base = await _catalog_base(force)
    if base is None:
        return None
    out = dict(base)
    sts = ("approved", "hidden", "frozen", "deleted") if all_ else ("approved",)
    ban_sql = "" if all_ else " AND user_id NOT IN (SELECT user_id FROM bans WHERE until=0 OR until>%d)" % now()
    for r in rows("SELECT * FROM products WHERE status IN (%s)%s" % (",".join("?" * len(sts)), ban_sql), sts):
        p = srv_product(r)
        out[p["id"]] = p
    if not all_:
        bs = banned_nicks()
        if bs:
            out = {k: p for k, p in out.items() if str(p.get("seller") or "").lower() not in bs}
    return out


# ---------- вспомогательное ----------
def new_id():
    a = string.ascii_uppercase + string.digits
    while True:
        i = "A" + "".join(secrets.choice(a) for _ in range(5))
        if not one("SELECT 1 FROM orders WHERE id=?", (i,)):
            return i


def promo_calc(code, total, uid):
    p = one("SELECT * FROM promos WHERE code=?", (code,))
    if not p or not p["active"]:
        return 0, "Промокод не найден"
    if p["max_uses"] and p["uses"] >= p["max_uses"]:
        return 0, "Промокод закончился"
    if one("SELECT 1 FROM orders WHERE user_id=? AND promo=? AND status NOT IN ('cancelled','rejected')", (uid, code)):
        return 0, "Вы уже использовали этот промокод"
    d = total * p["value"] // 100 if p["kind"] == "percent" else p["value"]
    return max(0, min(d, total)), None


def order_out(o):
    return {
        "id": o["id"], "user_id": o["user_id"], "username": o["username"], "name": o["name"],
        "items": json.loads(o["items"]), "total": o["total"], "discount": o["discount"],
        "promo": o["promo"], "status": o["status"], "reason": o["reason"], "comment": o["comment"],
        "created": o["created"], "seller": o.get("seller") or "",
        "reviewed": [r["product_id"] for r in rows("SELECT product_id FROM reviews WHERE order_id=?", (o["id"],))],
    }


def who(o):
    return ("@" + o["username"]) if o["username"] else (o["name"] or str(o["user_id"]))


def order_text(o, head):
    its = "\n".join(f"• {i['name']} × {i['qty']} = {i['price'] * i['qty']} {CUR}" for i in json.loads(o["items"]))
    t = f"{head}\n№{o['id']} · {who(o)} (id {o['user_id']})\n{its}\n"
    if o["discount"]:
        t += f"Скидка: −{o['discount']} {CUR} ({o['promo']})\n"
    return t + f"Итого: {o['total']} {CUR}"


async def notify_admin(text, oid=None, uid=None, uname=None):
    if not ADMIN_ID:
        return
    base = []
    if oid:
        base.append([InlineKeyboardButton(text="⏳ В работу", callback_data=f"st:{oid}:processing"),
                     InlineKeyboardButton(text="✅ Выполнен", callback_data=f"st:{oid}:done")])
        base.append([InlineKeyboardButton(text="❌ Отклонить", callback_data=f"st:{oid}:rejected")])
        base.append([InlineKeyboardButton(text="🔎 Открыть чат заказа", web_app=WebAppInfo(url=f"{SHOP_URL}&o={oid}"))])
    link = f"https://t.me/{uname}" if uname else (f"tg://user?id={uid}" if uid else None)
    kbs = []
    if link:
        kbs.append(InlineKeyboardMarkup(inline_keyboard=base + [[InlineKeyboardButton(text="💬 Написать клиенту", url=link)]]))
    kbs.append(InlineKeyboardMarkup(inline_keyboard=base) if base else None)
    for kb in kbs:
        try:
            await bot.send_message(ADMIN_ID, text, reply_markup=kb)
            return
        except Exception:
            continue


def money(uid, amount, note):
    db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amount, uid))
    db.execute("INSERT INTO balance_log(user_id,amount,note,created) VALUES(?,?,?,?)", (uid, amount, note, now()))


def setting_int(key, default=0):
    r = one("SELECT value FROM app_settings WHERE key=?", (key,))
    try:
        return int(r["value"]) if r else default
    except (TypeError, ValueError):
        return default


def set_setting(key, value):
    db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(int(value))))


def finance_snapshot():
    # cash_on_hand is the actual amount the owner has ring-fenced for marketplace obligations.
    cash = setting_int("cash_on_hand", 0)
    wallets = one("SELECT COALESCE(SUM(balance),0) n FROM users")["n"]
    frozen = one("SELECT COALESCE(SUM(paid),0) n FROM orders")["n"]
    pending = one("SELECT COALESCE(SUM(CASE WHEN net>0 THEN net ELSE amount END),0) n "
                  "FROM payouts WHERE status='pending'")["n"]
    required = int(wallets or 0) + int(frozen or 0) + int(pending or 0)
    paid_out = one("SELECT COALESCE(SUM(CASE WHEN net>0 THEN net ELSE amount END),0) n "
                   "FROM payouts WHERE status='paid'")["n"]
    topups = one("SELECT COALESCE(SUM(amount),0) n FROM topups WHERE status='done'")["n"]
    income = one("SELECT COALESCE(SUM(amount),0) n FROM platform_ledger")["n"]
    return {
        "cash_on_hand": cash, "wallets": int(wallets or 0), "frozen": int(frozen or 0),
        "pending_payouts": int(pending or 0), "required": required,
        "available": cash - required, "shortfall": max(0, required - cash),
        "topups_confirmed": int(topups or 0), "paid_out": int(paid_out or 0),
        "platform_income": int(income or 0),
    }


def refund(o):  # вернуть покупателю замороженную оплату (срабатывает только один раз)
    amt = o.get("paid") or 0
    if amt <= 0 or db.execute("UPDATE orders SET paid=0 WHERE id=? AND paid=?", (o["id"], amt)).rowcount != 1:
        return 0
    money(o["user_id"], amt, f"Возврат за заказ №{o['id']}")
    if o.get("promo"):
        db.execute("UPDATE promos SET uses=MAX(uses-1,0) WHERE code=?", (o["promo"],))
    db.commit()
    push(o["user_id"], f"↩️ {amt} {CUR} возвращены на баланс (заказ №{o['id']}).")
    return amt


def release(o):  # зачислить продавцу после подтверждения; комиссия удерживается только при выводе
    amt = o.get("paid") or 0
    if amt <= 0:
        return 0
    sid = seller_uid(o) if o.get("seller") else None
    if o.get("seller") and not sid:
        return -1
    if db.execute("UPDATE orders SET paid=0 WHERE id=? AND paid=?", (o["id"], amt)).rowcount != 1:
        return 0
    if sid:
        disc = int(o.get("discount") or 0)
        if disc:  # скидка за счёт площадки: продавец получает полную цену
            amt += disc
            db.execute("INSERT INTO platform_ledger(kind,amount,ref,note,created) VALUES('promo_cost',?,?,?,?)",
                       (-disc, o["id"], f"Промокод по заказу №{o['id']}", now()))
        money(sid, amt, f"Продажа по заказу №{o['id']}")
        db.execute("UPDATE users SET earned=earned+? WHERE id=?", (amt, sid))
        push(sid, f"💰 +{amt} {CUR} за заказ №{o['id']}. Деньги на вашем балансе.")
    else:
        db.execute("INSERT INTO platform_ledger(kind,amount,ref,note,created) VALUES('shop_sale',?,?,?,?)",
                   (amt, o["id"], f"Продажа товара магазина по заказу №{o['id']}", now()))
    db.commit()
    return amt


async def set_status(oid, st, auto=False):
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    if not o or st not in ("new", "processing", "done", "rejected") or o["status"] in ("cancelled", "done", "rejected"):
        return None
    if st == "done" and o.get("seller") and o["status"] != "problem" and not (auto and o["status"] == "delivered"):
        return None  # сделку с продавцом завершает покупатель; вручную «Выполнен» работает только в споре
    if auto:  # автоподтверждение: атомарно, только из «Ждёт подтверждения»
        if st != "done" or not move(oid, ("delivered",), "done"):
            return None
        sys_msg(oid, "⏱ Покупатель не подтвердил получение за 48 часов. Сделка закрыта автоматически.")
        sid = seller_uid(o)
        if sid:
            push(sid, f"⏱ Заказ №{oid} закрыт автоматически: покупатель не ответил 48 часов.")
    else:
        db.execute("UPDATE orders SET status=?, updated=? WHERE id=?", (st, now(), oid))
        db.commit()
    if st == "done" and release(o) == -1:
        await tell(ADMIN_ID, f"⚠️ Заказ №{oid}: продавец @{o['seller']} ещё не заходил в магазин, выплата {o['paid']} {CUR} ждёт.")
    elif st == "rejected":
        refund(o)
    if o["status"] == "problem" and st in ("done", "rejected"):
        verdict = f"⚖️ Спор по заказу №{oid} решён: " + ("деньги переданы продавцу." if st == "done" else "деньги возвращены покупателю.")
        sys_msg(oid, verdict)
        if seller_uid(o):
            push(seller_uid(o), verdict)
            await tell(seller_uid(o), verdict)
    msg = {
        "processing": f"⏳ Заказ №{oid} принят в работу.",
        "done": f"✅ Заказ №{oid} выполнен! Спасибо за покупку. Оставьте отзыв во вкладке «Заказы» в магазине.",
        "rejected": f"❌ Заказ №{oid} отклонён. Если есть вопросы, напишите менеджеру: @{MANAGER}",
    }.get(st)
    if msg:
        push(o["user_id"], msg)
        try:
            await bot.send_message(o["user_id"], msg)
        except Exception:
            pass
    return o


# ---------- API ----------
LEVELS = [(0, "🌱", "Новичок"), (3, "🥉", "Проверенный"), (10, "🥈", "Надёжный"), (25, "🥇", "Топ-продавец"), (50, "🏆", "Эксперт"), (100, "💎", "Легенда")]


def seller_stats(nick):
    nick = nick.lower()
    n = one("SELECT COALESCE(SUM(MIN(c,3)),0) n FROM (SELECT COUNT(*) c FROM orders WHERE seller=? AND status='done' GROUP BY user_id)", (nick,))["n"]
    r = one("SELECT COUNT(*) c, AVG(rating) a FROM seller_reviews WHERE id IN (SELECT MAX(id) FROM seller_reviews WHERE seller=? GROUP BY user_id)", (nick,))
    lvl = max((l for l in LEVELS if n >= l[0]), key=lambda l: l[0])
    return {"seller": nick, "deals": n, "reviews": r["c"], "rating": round(r["a"], 1) if r["a"] else 0,
            "icon": lvl[1], "level": lvl[2]}


async def h_sellers(req):
    nicks = [r["seller"] for r in rows("SELECT DISTINCT seller FROM orders WHERE seller!=''")]
    nicks += [r["seller"] for r in rows("SELECT DISTINCT seller FROM seller_reviews")]
    nicks += [r["nick"] for r in rows("SELECT nick FROM verified")]
    out = []
    for nk in sorted(set(nicks)):
        st = seller_stats(nk)
        su = one("SELECT id FROM users WHERE lower(username)=?", (nk,))
        st["online"] = bool(su and is_online(su["id"]))
        st["verified"] = bool(one("SELECT 1 FROM verified WHERE nick=?", (nk,)))
        out.append(st)
    return ok(sellers=out, online=online_count())


async def h_ping(req):
    u = check_init(req.headers.get("X-Init-Data", ""))
    if u:
        touch(u["id"])
    return ok(auth=bool(u), admin=bool(u and u["id"] == ADMIN_ID), online=online_count())


@auth()
async def h_me(req, u):
    un, nm = u.get("username") or "", u.get("first_name") or ""
    new = db.execute("INSERT OR IGNORE INTO users(id,username,name,balance,created) VALUES(?,?,?,0,?)", (u["id"], un, nm, now())).rowcount
    if new:
        push(u["id"], "👋 Добро пожаловать в ASTERYX SHOP! Здесь вы увидите статусы заказов. Вопросы можно задать в чате «Поддержка».")
    db.execute("UPDATE users SET username=?, name=? WHERE id=?", (un, nm, u["id"]))
    if un:  # ник перешёл новому владельцу — у старой записи он больше не действует
        low = un.lower()
        for x in rows("SELECT id FROM users WHERE lower(username)=? AND id!=?", (low, u["id"])):
            old, tag = x["id"], f"id{x['id']}"  # прежний владелец ника: его репутация не переходит новому
            db.execute("UPDATE products SET seller=? WHERE user_id=? AND seller=?", (tag, old, low))
            db.execute("UPDATE orders SET seller=? WHERE seller_id=? AND seller=?", (tag, old, low))
            db.execute("UPDATE OR IGNORE seller_reviews SET seller=? WHERE seller_id=? AND seller=?", (tag, old, low))
            db.execute("UPDATE OR IGNORE verified SET nick=? WHERE uid=? AND nick=?", (tag, old, low))
        db.execute("UPDATE products SET seller=? WHERE user_id=?", (low, u["id"]))  # смена своего ника
        db.execute("UPDATE orders SET seller=? WHERE seller_id=? AND seller!=''", (low, u["id"]))
        db.execute("UPDATE OR IGNORE seller_reviews SET seller=? WHERE seller_id=?", (low, u["id"]))
        db.execute("UPDATE OR IGNORE verified SET nick=? WHERE uid=?", (low, u["id"]))
        db.execute("UPDATE users SET username='' WHERE lower(username)=? AND id!=?", (un.lower(), u["id"]))
        db.execute("UPDATE orders SET seller_id=? WHERE seller=? AND seller_id=0 AND user_id!=?", (u["id"], un.lower(), u["id"]))
    db.commit()
    for o in rows("SELECT * FROM orders WHERE seller_id=? AND status='done' AND paid>0", (u["id"],)):
        release(o)
    m = one("SELECT * FROM users WHERE id=?", (u["id"],))
    return ok(balance=m["balance"], earned=m.get("earned") or 0, created=m["created"], online=online_count(),
              history=rows("SELECT amount,note,created FROM balance_log WHERE user_id=? ORDER BY id DESC LIMIT 50", (u["id"],)))


def can_access(uid, th):
    if th in (f"support:{uid}", f"notify:{uid}"):
        return True
    if th.startswith("order:"):  # чат заказа: покупатель, продавец и админ
        o = one("SELECT * FROM orders WHERE id=?", (th[6:],))
        return bool(o and o["seller"] and (uid in (o["user_id"], ADMIN_ID) or uid == seller_uid(o)))
    p = th.split(":")
    return (len(p) == 3 and p[0] == "dm" and str(uid) in p[1:] and p[1] != p[2]
            and all(x.isdigit() and one("SELECT 1 FROM users WHERE id=?", (int(x),)) for x in p[1:]))


def add_msg(th, sid, name, text):
    cur = db.execute("INSERT INTO messages(thread,sender_id,name,text,created) VALUES(?,?,?,?,?)", (th, sid, name, text, now()))
    db.commit()
    return cur.lastrowid


def push(uid, text):  # уведомление в чат «Уведомления»
    add_msg(f"notify:{uid}", 0, "Уведомления", text)


async def tell(uid, text):
    try:
        await bot.send_message(uid, text)
    except Exception:
        pass


def clean(value, limit=500):
    return " ".join(str(value or "").replace("\x00", "").split())[:limit]


def clean_text(value, limit=500):
    return str(value or "").replace("\x00", "").strip()[:limit]


def seller_kb(oid, status="new"):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📦 Открыть заказ", web_app=WebAppInfo(url=f"{SHOP_URL}&o={oid}"))
    ]])


async def tell_kb(uid, text, kb):
    try:
        await bot.send_message(uid, text, reply_markup=kb)
    except Exception:
        pass


def peer_of(th, uid):
    """id собеседника в личном чате или в чате заказа (None для поддержки/уведомлений)."""
    if th.startswith("dm:"):
        a, b = th.split(":")[1:]
        return int(b) if int(a) == uid else int(a)
    if th.startswith("order:"):
        o = one("SELECT * FROM orders WHERE id=?", (th[6:],))
        if not o:
            return None
        return seller_uid(o) if uid == o["user_id"] else o["user_id"]
    return None


@auth()
async def h_chats(req, u):
    uid = u["id"]
    ths = [f"support:{uid}", f"notify:{uid}"] + [r["thread"] for r in rows(
        "SELECT DISTINCT thread FROM messages WHERE thread LIKE ? OR thread LIKE ?", (f"dm:{uid}:%", f"dm:%:{uid}"))]
    nick = (u.get("username") or "").lower()
    ths += ["order:" + r["id"] for r in rows(
        "SELECT id FROM orders WHERE seller!='' AND (user_id=? OR seller_id=? OR (seller_id=0 AND ?!='' AND seller=?)) ORDER BY created DESC", (uid, uid, nick, nick))]
    if uid == ADMIN_ID:
        ths += ["order:" + r["id"] for r in rows("SELECT id FROM orders WHERE status='problem' AND seller!='' ORDER BY updated DESC")]
    ths = [t for t in dict.fromkeys(ths) if chat_visible(uid, t)]
    out = []
    for th in ths:
        last = one("SELECT text FROM messages WHERE thread=? AND id>? ORDER BY id DESC LIMIT 1", (th, cleared_id(uid, th)))
        rd = one("SELECT last_id FROM chat_reads WHERE user_id=? AND thread=?", (uid, th))
        un = one("SELECT COUNT(*) c FROM messages WHERE thread=? AND id>? AND sender_id!=?", (th, max(rd["last_id"] if rd else 0, cleared_id(uid, th)), uid))["c"]
        if th.startswith("dm:"):
            a, b = th.split(":")[1:]
            o = one("SELECT name,username FROM users WHERE id=?", (int(b) if int(a) == uid else int(a),)) or {}
            title = "💬 " + (o.get("name") or "Пользователь") + (f" (@{o['username']})" if o.get("username") else "")
        elif th.startswith("order:"):
            od = one("SELECT status FROM orders WHERE id=?", (th[6:],))
            title = ("⚠️ Проблема · Заказ №" if od and od["status"] == "problem" else "📦 Заказ №") + th[6:]
        else:
            title = "🛟 Поддержка" if th.startswith("support") else "🔔 Уведомления"
        out.append({"id": th, "title": title, "last": (last or {}).get("text", "")[:60], "unread": un, "readonly": th.startswith("notify") and uid != ADMIN_ID})
    return ok(chats=out)


@auth()
async def h_chat(req, u):
    th = req.query.get("thread", "")
    if not can_access(u["id"], th):
        return fail("Нет доступа", 403)
    ms = rows("SELECT id,sender_id,name,text,created FROM messages WHERE thread=? AND id>? ORDER BY id DESC LIMIT 100", (th, cleared_id(u["id"], th)))[::-1]
    if ms:
        db.execute("INSERT INTO chat_reads(user_id,thread,last_id) VALUES(?,?,?) ON CONFLICT(user_id,thread) DO UPDATE SET last_id=excluded.last_id",
                   (u["id"], th, ms[-1]["id"]))
        db.commit()
    pid = peer_of(th, u["id"])
    peer = None
    if pid:
        pu = one("SELECT name,username FROM users WHERE id=?", (pid,)) or {}
        peer = {"online": is_online(pid), "name": pu.get("name") or "", "username": pu.get("username") or "",
                "seen": int(SEEN[pid]) if pid in SEEN else 0}
    od = None
    if th.startswith("order:"):
        oo = one("SELECT * FROM orders WHERE id=?", (th[6:],))
        role = "buyer" if u["id"] == oo["user_id"] else "seller" if u["id"] == seller_uid(oo) else "admin"
        od = {"id": oo["id"], "status": oo["status"], "total": oo["total"], "role": role}
    return ok(messages=[{**m, "text": sign_marker(m["text"]) if m["sender_id"] else m["text"], "mine": m["sender_id"] == u["id"], "official": m["sender_id"] == ADMIN_ID} for m in ms], peer=peer, order=od, peer_read=int((one("SELECT MAX(last_id) m FROM chat_reads WHERE thread=? AND user_id!=?", (th, u["id"])) or {}).get("m") or 0))


@auth()
async def h_chat_send(req, u):
    b = await req.json()
    th, text = str(b["thread"]), str(b["text"]).strip()[:1000]
    if text and u["id"] == ADMIN_ID and th == f"notify:{ADMIN_ID}":
        return ok(sent=await do_broadcast(text))
    if not text or text.startswith(("[img:", "[file:")) or th.startswith("notify") or not can_access(u["id"], th):
        return fail("Нельзя отправить")
    name = u.get("first_name") or "Клиент"
    add_msg(th, u["id"], name, text)
    if th.startswith("support:") and AI_KEY and u["id"] != ADMIN_ID:
        asyncio.create_task(ai_support(u, name, text))
    elif th.startswith("support:"):
        asyncio.create_task(tell(ADMIN_ID, f"🛟 Поддержка · {name} (@{u.get('username') or '-'}) [uid:{u['id']}]\n{text}\n\nОтветьте реплаем на это сообщение."))
    elif th.startswith("order:"):
        o = one("SELECT * FROM orders WHERE id=?", (th[6:],))
        targets = {o["user_id"], seller_uid(o)} - {u["id"], None}
        if o["status"] == "problem" or u["id"] == ADMIN_ID:
            targets.add(ADMIN_ID)
        for t_ in targets - {u["id"]}:
            asyncio.create_task(tell(t_, f"💬 Новое сообщение по заказу №{o['id']} от {name}"))
    else:
        a, c = th.split(":")[1:]
        asyncio.create_task(tell(int(c) if int(a) == u["id"] else int(a), f"💬 Новое сообщение от {name} в чате магазина"))
    return ok()


def ai_prompt(uid):
    orders = rows("SELECT id,status,total FROM orders WHERE user_id=? ORDER BY created DESC LIMIT 3", (uid,))
    mine = "; ".join(f"№{o['id']}: {ST.get(o['status'], o['status'])}, {o['total']} {CUR}" for o in orders) or "нет"
    return (
        "Ты ИИ-помощник поддержки ASTERYX SHOP, маркетплейса цифровых товаров. Отвечай кратко, вежливо, простым текстом "
        "на языке пользователя. Правила магазина:\n"
        f"- Пополнение от {MIN_TOPUP} {CUR}: заявка в профиле, перевод по реквизитам, кнопка «Я оплатил», проверяет администратор.\n"
        "- Оплата заказа заморожена, пока покупатель не подтвердит получение. Через 48 часов после выдачи заказ закрывается сам.\n"
        "- Если продавец не взял заказ за 12 часов, деньги возвращаются. Отменить можно только до взятия в работу.\n"
        "- Если с заказом проблема, кнопка «Сообщить о проблеме» во вкладке «Заказы» (до закрытия сделки).\n"
        f"- Выводить можно только заработанное на продажах, от {MIN_PAYOUT} {CUR}, комиссия {WITHDRAW_FEE}%.\n"
        "- Промокод действует один раз на человека.\n"
        f"Последние заказы этого пользователя: {mine}.\n"
        "Ты не можешь менять баланс или заказы и ничего не обещаешь от имени администратора. Не выдумывай. Не проси пароли, "
        "коды и данные карт. Если просят человека, речь о пропавших деньгах, возврате, споре, обмане или ты не знаешь ответа, "
        "скажи, что администратор посмотрит обращение, и добавь в конце [HUMAN].")


async def ask_ai(uid):
    msgs = []
    for m in rows("SELECT sender_id,text FROM messages WHERE thread=? ORDER BY id DESC LIMIT 10", (f"support:{uid}",))[::-1]:
        role = "user" if m["sender_id"] == uid else "assistant"
        if not msgs and role == "assistant":
            continue
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + m["text"]
        else:
            msgs.append({"role": role, "content": m["text"]})
    async with ClientSession(timeout=ClientTimeout(total=30)) as s:
        async with s.post("https://api.anthropic.com/v1/messages",
                          headers={"x-api-key": AI_KEY, "anthropic-version": "2023-06-01"},
                          json={"model": AI_MODEL, "max_tokens": 1024, "system": ai_prompt(uid), "messages": msgs}) as r:
            data = await r.json()
            if r.status != 200:
                raise RuntimeError(f"API {r.status}: {data.get('error', {}).get('message', '')}")
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()


async def ai_support(u, name, text):
    uid, answer, human = u["id"], "", True
    if rate_ok(uid, "ai"):
        try:
            answer = await ask_ai(uid)
            human = not answer or "[HUMAN]" in answer
            answer = answer.replace("[HUMAN]", "").strip()
        except Exception as e:
            report_error("ai_support", e)
    answer = answer or "Передал ваше сообщение администратору. Ответ придёт в этот чат."
    add_msg(f"support:{uid}", 0, "ИИ-помощник", answer)
    head = "🔴 Нужен человек" if human else "🤖 Ответил ИИ"
    card = (f"{head} · {name} (@{u.get('username') or '-'}) [uid:{uid}]\n{text}\n\nИИ: {answer[:1500]}\n\n"
            "Чтобы ответить самому, сделайте реплай.")
    try:  # обычные ответы приходят без звука
        await bot.send_message(ADMIN_ID, card, disable_notification=not human)
    except Exception:
        pass


@auth()
async def h_chat_open(req, u):
    b = await req.json()
    nick = str(b["seller"]).strip().lstrip("@").lower()
    s = one("SELECT id FROM users WHERE lower(username)=?", (nick,))
    if not s:
        return fail("Продавец ещё не заходил в магазин")
    if s["id"] == u["id"]:
        return fail("Это ваш профиль")
    a, c = sorted([u["id"], s["id"]])
    return ok(thread=f"dm:{a}:{c}")


@auth()
async def h_orders(req, u):
    return ok(orders=[order_out(o) for o in rows("SELECT * FROM orders WHERE user_id=? ORDER BY created DESC LIMIT 100", (u["id"],))])


@auth()
async def h_order(req, u):
    b = await req.json()
    cat = await catalog()
    if cat is None:
        return fail("Каталог временно недоступен. Попробуйте оформить заказ позже.", 503)
    items, total, sellers = [], 0, set()
    for it in (b.get("items") or [])[:30]:
        pid, qty = int(it.get("id", 0)), int(it.get("qty", 0))
        if qty < 1 or qty > 99:
            continue
        p = cat.get(pid)
        if not p:
            continue
        name, price = str(p["name"])[:100], int(p["price"])
        sl = str(p.get("seller") or "").lower()
        if price <= 0:
            continue
        items.append({"id": pid, "name": name, "price": price, "qty": qty})
        sellers.add(sl)
        total += price * qty
    if not items:
        return fail("Пустой заказ или товары не найдены")
    if len(sellers) > 1:
        return fail("В одном заказе могут быть товары только одного продавца. Оформите отдельными заказами")
    seller = next(iter(sellers), "")
    if seller and seller == (u.get("username") or "").lower():
        return fail("Нельзя заказать у самого себя")
    seller_id = 0
    if seller:
        pid0 = items[0]["id"]
        sr = one("SELECT user_id AS id FROM products WHERE id=?", (pid0 - PID_BASE,)) if pid0 >= PID_BASE else None
        sr = sr or one("SELECT id FROM users WHERE lower(username)=?", (seller,))
        seller_id = sr["id"] if sr else 0
        if seller_id == u["id"]:
            return fail("Нельзя заказать у самого себя")
    promo = (b.get("promo") or "").strip().upper()[:30]
    disc = 0
    if promo:
        disc, err = promo_calc(promo, total, u["id"])
        if err:
            return fail(err)
    pay = total - disc
    if not db.execute("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?", (pay, u["id"], pay)).rowcount:
        db.rollback()
        return fail(f"Недостаточно средств: нужно {pay} {CUR}. Пополните баланс в профиле")
    if promo and disc:
        db.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (promo,))
    oid, t = new_id(), now()
    db.execute("INSERT INTO balance_log(user_id,amount,note,created) VALUES(?,?,?,?)", (u["id"], -pay, f"Оплата заказа №{oid}", t))
    db.execute("INSERT INTO orders(id,user_id,username,name,items,total,discount,promo,status,reason,comment,created,updated,seller,paid,seller_id) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (oid, u["id"], u.get("username") or "", u.get("first_name") or "", json.dumps(items, ensure_ascii=False),
                total - disc, disc, promo if disc else "", "new", "", "", t, t, seller, pay, seller_id))
    db.commit()
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    push(u["id"], f"🆕 Заказ №{oid} оформлен на {o['total']} {CUR}. Мы сообщим о статусе здесь.")
    asyncio.create_task(notify_admin(order_text(o, "🆕 Новый заказ"), oid, u["id"], u.get("username")))
    if seller:
        sys_msg(oid, f"🆕 Заказ №{oid} на {o['total']} {CUR}. Продавец, возьмите его в работу в разделе «Заказы».")
        sid = seller_uid(o)
        if sid:
            push(sid, f"🆕 Новый заказ №{oid} на {o['total']} {CUR}. Откройте «Заказы», чтобы взять его в работу.")
            asyncio.create_task(tell_kb(sid, f"🆕 Новый заказ №{oid} на {o['total']} {CUR}. Возьмите его в работу:", seller_kb(oid, "new")))
    return ok(id=oid, total=o["total"], discount=disc)


@auth()
async def h_cancel(req, u):
    b = await req.json()
    o = one("SELECT * FROM orders WHERE id=? AND user_id=?", (str(b["id"]).upper(), u["id"]))
    if not o:
        return fail("Заказ не найден", 404)
    if o["status"] != "new":
        return fail("Заказ уже в работе, отменить нельзя. Нажмите «Проблема» или напишите в поддержку")
    reason, comment = str(b.get("reason", ""))[:60], str(b.get("comment", ""))[:300]
    if not reason:
        return fail("Укажите причину")
    if not move(o["id"], ("new",), "cancelled"):
        return fail("Этот заказ уже нельзя отменить")
    db.execute("UPDATE orders SET reason=?, comment=? WHERE id=?", (reason, comment, o["id"]))
    db.commit()
    refund(o)
    sid = seller_uid(o)
    if sid:
        sys_msg(o["id"], "Покупатель отменил заказ.")
        asyncio.create_task(tell(sid, f"⚠️ Покупатель отменил заказ №{o['id']}"))
    asyncio.create_task(notify_admin(f"⚠️ Клиент отменил заказ №{o['id']} ({who(o)})\nПричина: {reason}" + (f"\nКомментарий: {comment}" if comment else ""),
                                     None, u["id"], u.get("username")))
    return ok()


@auth()
async def h_promo(req, u):
    b = await req.json()
    d, err = promo_calc(str(b.get("code", "")).strip().upper(), int(b.get("total", 0)), u["id"])
    return fail(err) if err else ok(discount=d)


async def h_reviews(req):
    out = [{"id": r["id"], "product": r["product_id"], "name": safe(r["name"]), "rating": r["rating"], "text": safe(r["text"]),
            "date": time.strftime("%d.%m.%Y", time.localtime(r["created"]))}
           for r in rows("SELECT * FROM reviews ORDER BY created DESC LIMIT 200")]
    return ok(reviews=out)


@auth()
async def h_review(req, u):
    b = await req.json()
    oid, pid, rating = str(b["order_id"]).upper(), int(b["product_id"]), int(b["rating"])
    text = str(b.get("text", "")).strip()[:500]
    o = one("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, u["id"]))
    if not o or o["status"] != "done":
        return fail("Отзыв можно оставить после выполненного заказа")
    if pid not in [i["id"] for i in json.loads(o["items"])]:
        return fail("Этого товара нет в заказе")
    if not 1 <= rating <= 5:
        return fail("Оценка от 1 до 5")
    try:
        cur = db.execute("INSERT INTO reviews(order_id,product_id,user_id,name,rating,text,created) VALUES(?,?,?,?,?,?,?)",
                         (oid, pid, u["id"], u.get("first_name") or "Клиент", rating, text, now()))
        db.commit()
    except sqlite3.IntegrityError:
        return fail("Вы уже оставили отзыв на этот товар")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑 Удалить отзыв", callback_data=f"rd:{cur.lastrowid}")]])
    try:
        await bot.send_message(ADMIN_ID, f"⭐ Новый отзыв {rating}/5 от {u.get('first_name', '')} (заказ №{oid})\n{text}", reply_markup=kb)
    except Exception:
        pass
    return ok()


async def h_sreviews(req):
    out = [{"id": r["id"], "seller": r["seller"], "name": safe(r["name"]), "rating": r["rating"], "text": safe(r["text"]),
            "date": time.strftime("%d.%m.%Y", time.localtime(r["created"]))}
           for r in rows("SELECT * FROM seller_reviews ORDER BY created DESC LIMIT 300")]
    return ok(reviews=out)


@auth()
async def h_sreview(req, u):
    b = await req.json()
    oid, seller, rating = str(b["order_id"]).upper(), str(b["seller"]).strip().lstrip("@").lower(), int(b["rating"])
    text = str(b.get("text", "")).strip()[:500]
    o = one("SELECT * FROM orders WHERE id=? AND user_id=?", (oid, u["id"]))
    if not o or o["status"] != "done":
        return fail("Оценить продавца можно после выполненного заказа")
    cat = await catalog(all_=True) or {}
    sellers = {str(cat[i["id"]].get("seller") or "").lower() for i in json.loads(o["items"]) if i["id"] in cat}
    if not seller or seller not in sellers:
        return fail("В этом заказе нет товаров этого продавца")
    if not 1 <= rating <= 5:
        return fail("Оценка от 1 до 5")
    try:
        cur = db.execute("INSERT INTO seller_reviews(order_id,seller,user_id,name,rating,text,created) VALUES(?,?,?,?,?,?,?)",
                         (oid, seller, u["id"], u.get("first_name") or "Клиент", rating, text, now()))
        db.execute("UPDATE seller_reviews SET seller_id=? WHERE id=?", (o.get("seller_id") or 0, cur.lastrowid))
        db.commit()
    except sqlite3.IntegrityError:
        return fail("Вы уже оценили этого продавца по этому заказу")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑 Удалить", callback_data=f"sd:{cur.lastrowid}")]])
    try:
        await bot.send_message(ADMIN_ID, f"⭐ Оценка продавца @{seller}: {rating}/5 от {u.get('first_name', '')} (заказ №{oid})\n{text}", reply_markup=kb)
    except Exception:
        pass
    return ok()


def sys_msg(oid, text):  # системное сообщение в чате заказа
    add_msg(f"order:{oid}", 0, "Система", text)


def seller_uid(o):
    if not o.get("seller"):
        return None
    if o.get("seller_id"):
        return o["seller_id"]
    s = one("SELECT id FROM users WHERE lower(username)=?", (o["seller"],))
    return s["id"] if s else None


def move(oid, frm, to):  # атомарная смена статуса: сработает, только если статус сейчас один из frm
    cur = db.execute(f"UPDATE orders SET status=?, updated=? WHERE id=? AND status IN ({','.join('?' * len(frm))})",
                     (to, now(), oid, *frm))
    db.commit()
    return cur.rowcount > 0


def get_order(b, u, role):
    o = one("SELECT * FROM orders WHERE id=?", (str(b["id"]).upper(),))
    if not o or not o["seller"]:
        return None, fail("Заказ не найден", 404)
    if role == "seller" and (seller_uid(o) != u["id"] or o["user_id"] == u["id"]):
        return None, fail("Это не ваш заказ", 403)
    if role == "buyer" and o["user_id"] != u["id"]:
        return None, fail("Это не ваш заказ", 403)
    return o, None


@auth()
async def h_s_orders(req, u):  # заказы, где текущий пользователь — продавец
    nick = (u.get("username") or "").lower()
    return ok(orders=[order_out(o) for o in rows(
        "SELECT * FROM orders WHERE seller_id=? OR (seller_id=0 AND ?!='' AND seller=?) ORDER BY created DESC LIMIT 100", (u["id"], nick, nick))])


@auth()
async def h_s_take(req, u):
    o, err = get_order(await req.json(), u, "seller")
    if err:
        return err
    if not move(o["id"], ("new",), "processing"):
        return fail("Этот заказ уже нельзя взять в работу")
    sys_msg(o["id"], "⏳ Продавец взял заказ в работу. Здесь можно общаться напрямую.")
    msg = f"⏳ Заказ №{o['id']} принят продавцом в работу. Чат с продавцом — во вкладке «Чаты»."
    push(o["user_id"], msg)
    asyncio.create_task(tell(o["user_id"], msg))
    return ok()


@auth()
async def h_s_done(req, u):
    o, err = get_order(await req.json(), u, "seller")
    if err:
        return err
    if not move(o["id"], ("processing",), "delivered"):
        return fail("Сначала возьмите заказ в работу")
    sys_msg(o["id"], "✅ Продавец отметил заказ выполненным. Покупатель, проверьте и подтвердите получение (или сообщите о проблеме).")
    msg = f"✅ Продавец выполнил заказ №{o['id']}. Проверьте и нажмите «Подтвердить получение» во вкладке «Заказы»."
    push(o["user_id"], msg)
    asyncio.create_task(tell(o["user_id"], msg))
    return ok()


@auth()
async def h_confirm(req, u):
    o, err = get_order(await req.json(), u, "buyer")
    if err:
        return err
    if not move(o["id"], ("delivered",), "done"):
        return fail("Подтвердить можно после того, как продавец отметит заказ выполненным")
    if release(o) == -1:
        asyncio.create_task(tell(ADMIN_ID, f"⚠️ Заказ №{o['id']}: продавец @{o['seller']} ещё не заходил в магазин, выплата {o['paid']} {CUR} ждёт."))
    sys_msg(o["id"], "🎉 Покупатель подтвердил получение. Сделка завершена!")
    push(o["user_id"], f"🎉 Сделка по заказу №{o['id']} завершена. Оставьте отзыв о товаре и продавце во вкладке «Заказы».")
    sid = seller_uid(o)
    if sid:
        push(sid, f"🎉 Покупатель подтвердил получение по заказу №{o['id']}. Сделка завершена.")
        asyncio.create_task(tell(sid, f"🎉 Заказ №{o['id']} подтверждён покупателем. Сделка завершена!"))
    return ok()


@auth()
async def h_problem(req, u):
    o, err = get_order(await req.json(), u, "buyer")
    if err:
        return err
    if not move(o["id"], ("processing", "delivered"), "problem"):
        return fail("По этому заказу уже нельзя сообщить о проблеме")
    name = u.get("first_name") or "Клиент"
    sys_msg(o["id"], "⚠️ Покупатель сообщил о проблеме. Деньги заморожены, поддержка зайдёт в этот чат и разберёт ситуацию. Опишите, что случилось, и приложите скриншоты.")
    sid = seller_uid(o)
    if sid:
        asyncio.create_task(tell(sid, f"⚠️ По заказу №{o['id']} покупатель сообщил о проблеме. Им занимается поддержка."))
    asyncio.create_task(notify_admin(
        f"⚠️ ПРОБЛЕМА по заказу №{o['id']} · {o['total']} {CUR}\nПокупатель: {name} (@{u.get('username') or '-'}) [uid:{u['id']}]\n"
        f"Продавец: @{o['seller']}\n\nДеньги заморожены. «✅ Выполнен» — отдать продавцу, «❌ Отклонить» — вернуть покупателю.\nНажмите «🔎 Открыть чат заказа», чтобы прочитать переписку и ответить обеим сторонам. в чат поддержки.",
        o["id"], u["id"], u.get("username")))
    return ok(thread=f"order:{o['id']}")


PAY_FILE = "/opt/asteryx/pay.txt"  # реквизиты для пополнения (задаются командой /setpay)
MIN_TOPUP = 200


def pay_info():
    try:
        return open(PAY_FILE, encoding="utf-8").read().strip() or None
    except OSError:
        return None


@auth()
async def h_topup(req, u):
    b = await req.json()
    amt = int(b.get("amount", 0))
    method = str(b.get("method") or "other")[:30]
    if amt < MIN_TOPUP or amt > 100000:
        return fail(f"Сумма пополнения: от {MIN_TOPUP} до 100000 {CUR}")
    info = pay_info()
    if not info:
        return fail("Реквизиты для оплаты ещё не настроены. Напишите в поддержку")
    tid = db.execute("INSERT INTO topups(user_id,amount,status,created,method) VALUES(?,?,'pending',?,?)",
                     (u["id"], amt, now(), method)).lastrowid
    db.commit()
    return ok(id=tid, amount=amt, info=info, method=method, code=f"ASX{tid}")


@auth()
async def h_topup_cancel(req, u):
    tid = int((await req.json()).get("id", 0))
    changed = db.execute("UPDATE topups SET status='cancelled' WHERE id=? AND user_id=? AND status='pending'",
                         (tid, u["id"])).rowcount
    db.commit()
    return ok() if changed else fail("Эту заявку уже нельзя отменить")


@auth()
async def h_topup_paid(req, u):
    tid = int((await req.json())["id"])
    t = one("SELECT * FROM topups WHERE id=? AND user_id=?", (tid, u["id"]))
    if not t:
        return fail("Заявка не найдена", 404)
    if not db.execute("UPDATE topups SET status='claimed' WHERE id=? AND status='pending'", (tid,)).rowcount:
        return fail("Заявка уже отправлена")
    db.commit()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Зачислить", callback_data=f"tp:{tid}:ok"),
                                                InlineKeyboardButton(text="❌ Не пришло", callback_data=f"tp:{tid}:no")]])
    asyncio.create_task(_admin_kb(f"💳 Пополнение ASX{tid}: {t['amount']} {CUR}\nСпособ: {t.get('method') or '-'}\n{u.get('first_name') or ''} (@{u.get('username') or '-'}, id {u['id']})\n"
                                  "Пользователь сообщает, что оплатил. Проверьте фактическое поступление и нажмите кнопку.", kb))
    return ok()


async def _admin_kb(text, kb):
    try:
        await bot.send_message(ADMIN_ID, text, reply_markup=kb)
    except Exception:
        pass


@auth()
async def h_withdraw(req, u):
    if active_ban(u["id"]):
        return fail("Вывод недоступен: аккаунт ограничен. Напишите в поддержку")
    b = await req.json()
    amt = int(b.get("amount", 0))
    method = str(b.get("method") or "card")[:30]
    det = str(b.get("details", "")).strip()[:200]
    if amt < MIN_PAYOUT or amt > 10_000_000:
        return fail(f"Минимальная сумма вывода — {MIN_PAYOUT} {CUR}")
    if not det:
        return fail("Укажите реквизиты для выплаты")
    fee = amt * WITHDRAW_FEE // 100
    net = amt - fee
    try:
        db.execute("BEGIN IMMEDIATE")
        snap = finance_snapshot()
        if snap["available"] < 0:
            db.rollback()
            return fail(f"Вывод временно недоступен: резерв площадки меньше обязательств на {snap['shortfall']} {CUR}. Обратитесь к администратору.")
        if not db.execute("UPDATE users SET balance=balance-?, earned=earned-? WHERE id=? AND earned>=? AND balance>=?",
                          (amt, amt, u["id"], amt, amt)).rowcount:
            db.rollback()
            return fail("Вывести можно только заработанное на продажах и не больше доступного баланса")
        pid = db.execute(
            "INSERT INTO payouts(user_id,amount,details,status,created,fee,net,method) VALUES(?,?,?,'pending',?,?,?,?)",
            (u["id"], amt, det, now(), fee, net, method)
        ).lastrowid
        db.execute("INSERT INTO balance_log(user_id,amount,note,created) VALUES(?,?,?,?)",
                   (u["id"], -amt, f"Заявка на вывод №{pid} (комиссия {fee} {CUR}, к выплате {net} {CUR})", now()))
        db.commit()
    except Exception:
        db.rollback()
        raise
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Выплачено", callback_data=f"po:{pid}:paid"),
                                                InlineKeyboardButton(text="↩️ Отклонить", callback_data=f"po:{pid}:rej")]])
    asyncio.create_task(_admin_kb(
        f"💸 Заявка на вывод №{pid}\nСписывается с продавца: {amt} {CUR}\nКомиссия 10%: {fee} {CUR}\nК выплате: {net} {CUR}\n"
        f"Способ: {method}\n{u.get('first_name') or ''} (@{u.get('username') or '-'}, id {u['id']})\nРеквизиты: {det}\n"
        f"Проверьте резерв и отправьте ровно {net} {CUR} перед нажатием «Выплачено».", kb))
    return ok(id=pid, amount=amt, fee=fee, net=net)

@auth(admin=True)
async def h_a_finance(req, u):
    snap = finance_snapshot()
    snap["recent_topups"] = rows("SELECT id,user_id,amount,status,method,created FROM topups ORDER BY id DESC LIMIT 10")
    snap["recent_payouts"] = rows("SELECT id,user_id,amount,fee,net,method,status,created FROM payouts ORDER BY id DESC LIMIT 10")
    return ok(**snap)


@auth(admin=True)
async def h_a_orders(req, u):
    return ok(orders=[order_out(o) for o in rows("SELECT * FROM orders ORDER BY created DESC LIMIT 200")])


@auth(admin=True)
async def h_a_status(req, u):
    b = await req.json()
    o = await set_status(str(b["id"]).upper(), str(b["status"]))
    return ok() if o else fail("Не удалось изменить статус (возможно, заказ отменён клиентом)")


@auth(admin=True)
async def h_a_review_del(req, u):
    b = await req.json()
    db.execute("DELETE FROM reviews WHERE id=?", (int(b["id"]),))
    db.commit()
    return ok()


@auth(admin=True)
async def h_a_promos(req, u):
    return ok(promos=rows("SELECT * FROM promos ORDER BY code"))


@auth(admin=True)
async def h_a_promo(req, u):
    b = await req.json()
    code, kind, val = str(b["code"]).strip().upper()[:30], str(b["kind"]), int(b["value"])
    if not code or kind not in ("percent", "fixed") or val <= 0 or (kind == "percent" and val > 100):
        return fail("Проверьте код, тип и значение (процент до 100)")
    mx = max(0, int(b.get("max_uses") or 0))
    db.execute("INSERT INTO promos(code,kind,value,max_uses,uses,active) VALUES(?,?,?,?,0,1) "
               "ON CONFLICT(code) DO UPDATE SET kind=excluded.kind, value=excluded.value, max_uses=excluded.max_uses, active=1",
               (code, kind, val, mx))
    db.commit()
    return ok()


@auth(admin=True)
async def h_a_promo_del(req, u):
    b = await req.json()
    db.execute("DELETE FROM promos WHERE code=?", (str(b["code"]).strip().upper(),))
    db.commit()
    return ok()


# ---------- бот ----------
def get_logo():
    if os.path.exists(LOGO_FILE):
        return open(LOGO_FILE).read().strip()
    return None


@dp.message(CommandStart())
async def start(m):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛍 Открыть магазин", web_app=WebAppInfo(url=SHOP_URL))],
        [InlineKeyboardButton(text="📢 Наш канал", url="https://t.me/asteryxshop")],
        [InlineKeyboardButton(text="👤 Менеджер", url="https://t.me/asteryx_help"),
         InlineKeyboardButton(text="🛠 Поддержка", url="https://t.me/asteryx_support")],
    ])
    logo = get_logo()
    if logo:
        await m.answer_photo(logo, caption=GREETING, reply_markup=kb)
    else:
        await m.answer(GREETING, reply_markup=kb)


@dp.message(Command("myid"))
async def myid(m):
    await m.answer(str(m.from_user.id))


@dp.callback_query(F.data.startswith("tp:"))
async def cb_topup(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, tid, act = c.data.split(":")
    try:
        db.execute("BEGIN IMMEDIATE")
        t = one("SELECT * FROM topups WHERE id=?", (int(tid),))
        st = "done" if act == "ok" else "rejected"
        if not t or t["status"] not in ("pending", "claimed"):
            db.rollback()
            return await c.answer("Уже обработано", show_alert=True)
        db.execute("UPDATE topups SET status=? WHERE id=?", (st, t["id"]))
        if st == "done":
            money(t["user_id"], t["amount"], f"Пополнение ASX{t['id']}")
            set_setting("cash_on_hand", setting_int("cash_on_hand", 0) + int(t["amount"]))
        db.commit()
    except Exception:
        db.rollback()
        raise
    msg = f"💰 Баланс пополнен на {t['amount']} {CUR}." if st == "done" else f"❌ Платёж по заявке ASX{t['id']} не найден. Напишите в поддержку и приложите чек."
    push(t["user_id"], msg)
    await tell(t["user_id"], msg)
    await c.answer("Готово")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

@dp.callback_query(F.data.startswith("po:"))
async def cb_payout(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    try:
        _, raw_id, action = c.data.split(":")
        pid = int(raw_id)
    except Exception:
        return await c.answer("Некорректная заявка", show_alert=True)
    try:
        db.execute("BEGIN IMMEDIATE")
        p = one("SELECT * FROM payouts WHERE id=?", (pid,))
        if not p or p["status"] != "pending":
            db.rollback()
            return await c.answer("Заявка уже обработана", show_alert=True)
        if action == "paid":
            db.execute("UPDATE payouts SET status='paid' WHERE id=? AND status='pending'", (pid,))
            fee = int(p.get("fee") or 0)
            set_setting("cash_on_hand", max(0, setting_int("cash_on_hand", 0) - int(p.get("net") or p["amount"])))
            if fee:
                db.execute("INSERT INTO platform_ledger(kind,amount,ref,note,created) VALUES('withdraw_fee',?,?,?,?)",
                           (fee, f"payout:{pid}", f"Комиссия за вывод №{pid}", now()))
            message = f"✅ Вывод №{pid} выполнен. Переведено {p.get('net') or p['amount']} {CUR}. Комиссия: {fee} {CUR}."
        elif action == "rej":
            db.execute("UPDATE payouts SET status='rejected' WHERE id=? AND status='pending'", (pid,))
            db.execute("UPDATE users SET balance=balance+?, earned=earned+? WHERE id=?", (p["amount"], p["amount"], p["user_id"]))
            db.execute("INSERT INTO balance_log(user_id,amount,note,created) VALUES(?,?,?,?)",
                       (p["user_id"], p["amount"], f"Возврат отклонённого вывода №{pid}", now()))
            message = f"↩️ Заявка на вывод №{pid} отклонена. {p['amount']} {CUR} возвращены на баланс."
        else:
            db.rollback()
            return await c.answer("Неизвестное действие", show_alert=True)
        db.commit()
    except Exception:
        db.rollback()
        raise
    push(p["user_id"], message)
    await tell(p["user_id"], message)
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await c.answer("Готово")


@dp.message(Command("setpay"))
async def setpay(m):
    if m.from_user.id != ADMIN_ID:
        return
    txt = (m.text or "").partition(" ")[2].strip()
    if not txt:
        return await m.answer("Формат: /setpay реквизиты (карта, СБП, кошелёк). Этот текст увидят покупатели при пополнении.\n\nСейчас: " + (pay_info() or "не задано"))
    open(PAY_FILE, "w", encoding="utf-8").write(txt)
    await m.answer("Реквизиты сохранены ✅")


def admin_stats():
    t = now(); D = 86400
    n = lambda q, p=(): int(one(q, p)["n"] or 0)
    by = {r["status"]: r["c"] for r in rows("SELECT status, COUNT(*) c FROM orders GROUP BY status")}
    done_sum, done_cnt = n("SELECT COALESCE(SUM(total),0) n FROM orders WHERE status='done'"), by.get("done", 0)
    start = (t // D) * D - 13 * D
    days = [{"d": start + i * D, "orders": 0, "revenue": 0} for i in range(14)]
    for r in rows("SELECT created, total, status, updated FROM orders WHERE created>=? OR (status='done' AND updated>=?)", (start, start)):
        i = (r["created"] - start) // D
        if 0 <= i < 14:
            days[i]["orders"] += 1
        if r["status"] == "done":
            j = (r["updated"] - start) // D
            if 0 <= j < 14:
                days[j]["revenue"] += r["total"]
    sellers = [{"seller": r["seller"], "deals": r["deals"], "sum": r["sum"]} for r in rows(
        "SELECT seller, COUNT(*) deals, SUM(total) sum FROM orders WHERE status='done' AND seller!='' GROUP BY seller ORDER BY sum DESC LIMIT 5")]
    prods = {}
    for r in rows("SELECT items FROM orders WHERE status='done' ORDER BY updated DESC LIMIT 500"):
        try:
            items = json.loads(r["items"])
        except Exception:
            continue
        for it in items:
            q = int(it.get("qty", 1) or 1)
            p = prods.setdefault(str(it.get("name", "?")), [0, 0])
            p[0] += q
            p[1] += int(it.get("price", 0) or 0) * q
    top = [{"name": k, "qty": v[0], "sum": v[1]} for k, v in sorted(prods.items(), key=lambda kv: -kv[1][1])[:5]]
    return {
        "users": {"total": n("SELECT COUNT(*) n FROM users"), "day": n("SELECT COUNT(*) n FROM users WHERE created>=?", (t - D,)),
                  "week": n("SELECT COUNT(*) n FROM users WHERE created>=?", (t - 7 * D,)), "online": online_count(),
                  "banned": n("SELECT COUNT(*) n FROM bans WHERE until=0 OR until>?", (t,))},
        "orders": {"total": sum(by.values()), "day": n("SELECT COUNT(*) n FROM orders WHERE created>=?", (t - D,)), "by_status": by},
        "money": {"gmv": done_sum, "gmv_week": sum(d["revenue"] for d in days[-7:]), "avg_check": done_sum // done_cnt if done_cnt else 0,
                  "income": n("SELECT COALESCE(SUM(amount),0) n FROM platform_ledger"),
                  "income_week": n("SELECT COALESCE(SUM(amount),0) n FROM platform_ledger WHERE created>=?", (t - 7 * D,)),
                  "frozen": n("SELECT COALESCE(SUM(paid),0) n FROM orders")},
        "queues": {"payouts": n("SELECT COUNT(*) n FROM payouts WHERE status='pending'"),
                   "payouts_sum": n("SELECT COALESCE(SUM(CASE WHEN net>0 THEN net ELSE amount END),0) n FROM payouts WHERE status='pending'"),
                   "topups": n("SELECT COUNT(*) n FROM topups WHERE status='claimed'"), "disputes": by.get("problem", 0),
                   "products": n("SELECT COUNT(*) n FROM products WHERE status='pending'"),
                   "reports": n("SELECT COUNT(*) n FROM reports WHERE COALESCE(status,'new') NOT IN ('resolved','closed','done','rejected','dismissed')")},
        "days": days, "top_sellers": sellers, "top_products": top,
    }


@auth(admin=True)
async def h_a_stats(req, u):
    return ok(**admin_stats())


@dp.message(Command("stats"))
async def cmd_stats(m):
    if m.from_user.id != ADMIN_ID:
        return
    a = admin_stats(); u, o, mo, q = a["users"], a["orders"], a["money"], a["queues"]
    bs = o["by_status"]
    txt = (f"📊 Статистика ASTERYX\n\n👥 Пользователи: {u['total']} (+{u['day']} за 24 ч, +{u['week']} за 7 дн)\n🟢 Онлайн: {u['online']} · в бане: {u['banned']}\n\n"
           f"📦 Заказов: {o['total']} (+{o['day']} за 24 ч)\n   новые {bs.get('new', 0)} · в работе {bs.get('processing', 0)} · ждут подтверждения {bs.get('delivered', 0)} · "
           f"споры {bs.get('problem', 0)} · завершены {bs.get('done', 0)}\n\n💰 Оборот: {mo['gmv']} {CUR} (за 7 дн: {mo['gmv_week']})\n"
           f"🧾 Средний чек: {mo['avg_check']} {CUR}\n🏦 Доход площадки: {mo['income']} {CUR} (за 7 дн: {mo['income_week']})\n🔒 Заморожено в заказах: {mo['frozen']} {CUR}\n\n"
           f"⏳ Ждёт вас: выводов {q['payouts']} на {q['payouts_sum']} {CUR} · пополнений {q['topups']} · споров {q['disputes']} · товаров на проверке {q['products']} · жалоб {q['reports']}")
    if a["top_sellers"]:
        txt += "\n\n🏆 Топ продавцов:\n" + "\n".join(f"{i}. @{x['seller']}: {x['sum']} {CUR} ({x['deals']} сделок)" for i, x in enumerate(a["top_sellers"], 1))
    if a["top_products"]:
        txt += "\n\n🔥 Топ товаров:\n" + "\n".join(f"{i}. {x['name']}: {x['qty']} шт, {x['sum']} {CUR}" for i, x in enumerate(a["top_products"], 1))
    await m.answer(txt)


ST_RU = {"new": "🆕 новый", "processing": "⏳ в работе", "delivered": "📬 ждёт подтверждения", "problem": "⚠️ спор",
         "done": "✅ завершён", "cancelled": "🚫 отменён", "rejected": "❌ отклонён"}
ADMIN_MENU = [("admin", "Список всех команд"), ("stats", "Общая статистика"), ("finance", "Деньги площадки"), ("orders", "Последние заказы"),
              ("order", "Карточка заказа: /order НОМЕР"), ("disputes", "Споры по сделкам"), ("payouts", "Заявки на вывод"),
              ("topups", "Заявки на пополнение"), ("products", "Товары на проверке"), ("reports", "Жалобы"),
              ("user", "Профиль: /user @ник"), ("users", "Новые пользователи"), ("say", "Написать человеку: /say @ник текст"),
              ("addbalance", "Начислить баланс: /addbalance @ник сумма"), ("ban", "Заблокировать"), ("unban", "Разблокировать"),
              ("bans", "Список банов"), ("setpay", "Реквизиты для пополнения"), ("cash", "Записать резерв"),
              ("delproduct", "Убрать товар"), ("backup", "Копия базы"), ("myid", "Ваш ID")]
ADMIN_HELP = """🛠 Команды администратора ASTERYX

📊 СВОДКИ
/stats — общая статистика: пользователи, заказы, оборот, доход и что ждёт вас
/finance — деньги площадки: резерв, обязательства, дефицит
/cash СУММА — записать, сколько реальных денег вы держите в резерве

📦 ЗАКАЗЫ
/orders — последние 15 заказов
/orders СТАТУС — только с нужным статусом: new, processing, delivered, problem, done, cancelled
/order НОМЕР — карточка заказа с кнопками решения
/disputes — все споры по сделкам с кнопками решения

💰 ДЕНЬГИ
/payouts — заявки на вывод с кнопками «Выплачено» и «Отклонить»
/topups — заявки на пополнение с кнопкой «Зачислить»
/addbalance @ник СУММА — начислить баланс (с минусом — списать)
/setpay ТЕКСТ — реквизиты, которые видят при пополнении

👥 ЛЮДИ
/user @ник или ID — профиль: баланс, заказы, продажи, бан, онлайн
/users — последние 15 зарегистрированных
/say @ник ТЕКСТ — написать человеку от имени площадки
/ban @ник [sell] [дней] причина — заблокировать
/unban @ник — разблокировать
/bans — список активных банов

🛍 ТОВАРЫ И ЖАЛОБЫ
/products — товары на проверке с кнопками «Одобрить» и «Отклонить»
/delproduct НОМЕР — убрать товар из каталога
/reports — новые жалобы

⚙️ СЛУЖЕБНЫЕ
/backup — прислать копию базы прямо сейчас
/myid — ваш Telegram ID
/admin — этот список

Время в сообщениях указано по серверу (UTC)."""


def isadm(m):
    return m.from_user.id == ADMIN_ID


def fdt(ts):
    return time.strftime("%d.%m %H:%M", time.localtime(ts)) if ts else "—"


def find_user(arg):
    w = arg.lstrip("@")
    if w.lstrip("-").isdigit():
        return one("SELECT * FROM users WHERE id=?", (int(w),))
    return one("SELECT * FROM users WHERE lower(username)=?", (w.lower(),))


@dp.message(Command("admin"))
async def cmd_admin(m):
    if isadm(m):
        await m.answer(ADMIN_HELP)


@dp.message(Command("finance"))
async def cmd_finance(m):
    if not isadm(m): return
    x = finance_snapshot()
    await m.answer(f"🏦 Финансы ASTERYX\n\nРезерв: {x['cash_on_hand']} {CUR}\nБаланс пользователей: {x['wallets']} {CUR}\nЗаморожено в заказах: {x['frozen']} {CUR}\nОжидает выплат: {x['pending_payouts']} {CUR}\nОбязательства всего: {x['required']} {CUR}\nДоступно: {x['available']} {CUR}\nНедостача: {x['shortfall']} {CUR}\n\nДоход площадки: {x['platform_income']} {CUR}\nВыплачено продавцам: {x['paid_out']} {CUR}")


@dp.message(Command("cash"))
async def cmd_cash(m):
    if not isadm(m): return
    a = (m.text or "").split()
    if len(a) != 2 or not a[1].isdigit():
        return await m.answer("Формат: /cash СУММА — фактический резерв площадки")
    set_setting("cash_on_hand", int(a[1]))
    x = finance_snapshot()
    await m.answer(f"✅ Резерв обновлён: {x['cash_on_hand']} {CUR}.\nОбязательства: {x['required']} {CUR}.\nДоступно: {x['available']} {CUR}.")


@dp.message(Command("reports"))
async def cmd_reports(m):
    if not isadm(m): return
    rs = rows("SELECT * FROM reports WHERE status='new' ORDER BY created LIMIT 10")
    if not rs: return await m.answer("Новых жалоб нет")
    for r in rs:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✖ Отклонить", callback_data=f"rp:{r['id']}:no")]])
        await tell_kb(ADMIN_ID, f"🚩 Жалоба №{r['id']}\nТип: {r['kind']} · объект: {r['target']}\nПричина: {r['reason']}\nОт: @{r['reporter_nick'] or r['reporter_id']}\n{r['text'] or ''}", kb)


@dp.message(Command("user"))
async def cmd_user(m):
    if not isadm(m): return
    a = (m.text or "").split(maxsplit=1)
    if len(a) < 2: return await m.answer("Формат: /user @ник или ID")
    u = find_user(a[1])
    if not u: return await m.answer("Пользователь не найден")
    o = one("SELECT COUNT(*) c FROM orders WHERE user_id=?", (u['id'],))['c']
    p = one("SELECT COUNT(*) c FROM orders WHERE seller=? AND status='done'", ((u.get('username') or '').lower(),))['c']
    b = active_ban(u['id'])
    await m.answer(f"👤 {u.get('name') or 'Пользователь'} · @{u.get('username') or '—'}\nID: {u['id']}\nБаланс: {u['balance']} {CUR} · заработано доступно: {u.get('earned') or 0} {CUR}\nЗаказов покупателя: {o} · завершённых продаж: {p}\nБлокировка: {b['kind'] if b else 'нет'}")


@dp.message(Command("users"))
async def cmd_users(m):
    if not isadm(m): return
    rs = rows("SELECT id,username,name,created FROM users ORDER BY created DESC LIMIT 15")
    await m.answer("👥 Последние пользователи:\n" + ("\n".join(f"{x['name'] or '—'} · @{x['username'] or '—'} · {x['id']} · {fdt(x['created'])}" for x in rs) or "Пока нет"))


@dp.message(Command("say"))
async def cmd_say(m):
    if not isadm(m): return
    a = (m.text or "").split(maxsplit=2)
    if len(a) < 3: return await m.answer("Формат: /say @ник или ID текст")
    u = find_user(a[1])
    if not u: return await m.answer("Пользователь не найден")
    msg = "📢 Сообщение ASTERYX SHOP:\n\n" + a[2][:3000]
    await tell(u['id'], msg); push(u['id'], msg)
    await m.answer("Сообщение отправлено")


@dp.message(Command("addbalance"))
async def cmd_addbalance(m):
    if not isadm(m): return
    a = (m.text or "").split()
    if len(a) != 3: return await m.answer("Формат: /addbalance @ник или ID сумма")
    u = find_user(a[1])
    try: amount = int(a[2])
    except ValueError: amount = 0
    if not u or not amount or abs(amount) > 1_000_000: return await m.answer("Пользователь не найден или неверная сумма")
    if amount < 0 and u['balance'] < -amount: return await m.answer("Недостаточно средств на балансе пользователя")
    money(u['id'], amount, "Ручная корректировка администратором")
    db.commit()
    await tell(u['id'], f"Изменение баланса: {amount:+} {CUR}.")
    await m.answer(f"✅ Баланс @{u.get('username') or u['id']} изменён на {amount:+} {CUR}")


@dp.message(Command("orders"))
async def cmd_orders(m):
    if not isadm(m):
        return
    a = (m.text or "").split()[1:]
    st = a[0].lower() if a else None
    if st and st not in ST_RU:
        return await m.answer("Статусы: " + ", ".join(ST_RU))
    rs = rows("SELECT * FROM orders" + (" WHERE status=?" if st else "") + " ORDER BY created DESC LIMIT 15", (st,) if st else ())
    if not rs:
        return await m.answer("Заказов нет")
    await m.answer("📦 Последние заказы" + (f" · {ST_RU[st]}" if st else "") + "\n\n" + "\n".join(
        f"№{o['id']} · {ST_RU.get(o['status'], o['status'])} · {o['total']} {CUR}\n   {who(o)}" + (f" → @{o['seller']}" if o["seller"] else "") + f" · {fdt(o['created'])}"
        for o in rs) + "\n\nПодробнее: /order НОМЕР")


@dp.message(Command("order"))
async def cmd_order(m):
    if not isadm(m):
        return
    try:
        oid = (m.text or "").split()[1].upper()
    except IndexError:
        return await m.answer("Формат: /order НОМЕР (номер можно взять из /orders)")
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    if not o:
        return await m.answer("Заказ не найден")
    extra = (f"\nСтатус: {ST_RU.get(o['status'], o['status'])}\nПродавец: " + (f"@{o['seller']}" if o["seller"] else "магазин") +
             f"\nЗаморожено: {o['paid'] or 0} {CUR}\nСоздан: {fdt(o['created'])} · обновлён: {fdt(o['updated'])}")
    if o["reason"]:
        extra += f"\nПричина: {o['reason']}"
    await notify_admin(order_text(o, f"📦 Заказ №{oid}") + extra, oid, o["user_id"], o["username"])


@dp.message(Command("disputes"))
async def cmd_disputes(m):
    if not isadm(m):
        return
    rs = rows("SELECT * FROM orders WHERE status='problem' ORDER BY updated DESC LIMIT 10")
    if not rs:
        return await m.answer("Споров нет 🎉")
    for o in rs:
        await notify_admin(order_text(o, "⚠️ Спор") + f"\nПродавец: @{o['seller']} · заморожено {o['paid'] or 0} {CUR}\n«✅ Выполнен» — отдать продавцу, «❌ Отклонить» — вернуть покупателю.",
                           o["id"], o["user_id"], o["username"])


@dp.message(Command("payouts"))
async def cmd_payouts(m):
    if not isadm(m):
        return
    rs = rows("SELECT * FROM payouts WHERE status='pending' ORDER BY id LIMIT 10")
    if not rs:
        return await m.answer("Заявок на вывод нет")
    for p in rs:
        u = one("SELECT username FROM users WHERE id=?", (p["user_id"],)) or {}
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Выплачено", callback_data=f"po:{p['id']}:paid"),
                                                    InlineKeyboardButton(text="↩️ Отклонить", callback_data=f"po:{p['id']}:rej")]])
        await tell_kb(ADMIN_ID, f"💸 Вывод №{p['id']}: {p['amount']} {CUR}\nК выплате: {p['net'] or p['amount']} {CUR} (комиссия {p['fee'] or 0})\n"
                                f"@{u.get('username') or p['user_id']} · {p['method'] or 'card'}\nРеквизиты: {p['details']}\n{fdt(p['created'])}", kb)


@dp.message(Command("topups"))
async def cmd_topups(m):
    if not isadm(m):
        return
    rs = rows("SELECT * FROM topups WHERE status IN ('pending','claimed') ORDER BY id DESC LIMIT 10")
    if not rs:
        return await m.answer("Заявок на пополнение нет")
    for t in rs:
        u = one("SELECT username FROM users WHERE id=?", (t["user_id"],)) or {}
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Зачислить", callback_data=f"tp:{t['id']}:ok"),
                                                    InlineKeyboardButton(text="❌ Не пришло", callback_data=f"tp:{t['id']}:no")]])
        await tell_kb(ADMIN_ID, f"💳 Пополнение ASX{t['id']}: {t['amount']} {CUR}\n@{u.get('username') or t['user_id']} · "
                                f"{'говорит, что оплатил' if t['status'] == 'claimed' else 'ещё не нажал «Я оплатил»'}\n{fdt(t['created'])}", kb)


@dp.message(Command("products"))
async def cmd_products(m):
    if not isadm(m):
        return
    rs = rows("SELECT * FROM products WHERE status='pending' ORDER BY id LIMIT 10")
    if not rs:
        return await m.answer("Товаров на проверке нет")
    for p in rs:
        nick = p["seller"] or str(p["user_id"])
        inf = prod_seller_info(nick)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Одобрить", callback_data=f"pp:{p['id']}:ok"), InlineKeyboardButton(text="❌ Отклонить", callback_data=f"pp:{p['id']}:no")],
            [InlineKeyboardButton(text="👀 Открыть в приложении", web_app=WebAppInfo(url=f"{SHOP_URL}?mod={p['id']}"))],
        ])
        await tell_kb(ADMIN_ID, f"🆕 Новый товар №{p['id']} от @{nick}\n\n{p['name']}\n{p['price']} {CUR} · {p['game']} / {p['cat']}\n\n{p['about']}\n\nСделок: {inf['deals']}, рейтинг: {inf['rating'] or 'нет'}", kb)


@auth()
async def h_products(req, u):
    cat = await catalog()
    if cat is None:
        return fail("Каталог временно недоступен", 503)
    return ok(products=[p for p in cat.values() if p.get("srv")])


@auth()
async def h_my_products(req, u):
    rs = rows("SELECT * FROM products WHERE user_id=? AND status!='deleted' ORDER BY created DESC", (u["id"],))
    return ok(products=[{**srv_product(r), "status": r["status"], "reason": r["reason"]} for r in rs])


@auth()
async def h_p_add(req, u):
    b = await req.json()
    name = clean_text(b.get("name"), 80)
    game = clean_text(b.get("game"), 50)
    cat = clean_text(b.get("cat"), 40)
    about = clean_text(b.get("about"), 700)
    try:
        price = int(b.get("price", 0))
    except (TypeError, ValueError):
        price = 0
    if not u.get("username"):
        return fail("Для продажи установите username в Telegram")
    if len(name) < 3 or not game or not cat or len(about) < 10 or not 10 <= price <= 10_000_000:
        return fail("Проверьте название, цену (от 10 ₽), игру, раздел и описание")
    db.execute("INSERT OR IGNORE INTO users(id,username,name,balance,created) VALUES(?,?,?,0,?)",
               (u["id"], u.get("username", ""), u.get("first_name", ""), now()))
    cur = db.execute("INSERT INTO products(user_id,seller,name,price,game,cat,about,status,reason,created,updated) VALUES(?,?,?,?,?,?,?,'pending','',?,?)",
                     (u["id"], u["username"].lower(), name, price, game, cat, about, now(), now()))
    db.commit()
    asyncio.create_task(_admin_kb(f"🆕 Новый товар №{cur.lastrowid} от @{u['username']}\n{name}\n{price} {CUR} · {game} / {cat}\n\n{about}",
        InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть модерацию", web_app=WebAppInfo(url=f"{SHOP_URL}&mod={cur.lastrowid}"))]])))
    return ok(id=cur.lastrowid, status="pending")


@auth()
async def h_s_stats(req, u):
    nick = (u.get("username") or "").lower()
    if not nick:
        return fail("Установите username в Telegram")
    stats = seller_stats(nick)
    stats["orders"] = {r["status"]: r["c"] for r in rows("SELECT status,COUNT(*) c FROM orders WHERE seller_id=? OR (seller_id=0 AND seller=?) GROUP BY status", (u["id"], nick))}
    usr = one("SELECT balance,earned FROM users WHERE id=?", (u["id"],)) or {"balance": 0, "earned": 0}
    stats["balance"] = usr.get("balance", 0)
    stats["earned"] = usr.get("earned", 0)
    stats["products"] = one("SELECT COUNT(*) c FROM products WHERE user_id=? AND status!='deleted'", (u["id"],))["c"]
    stats["sales"] = rows("SELECT amount,note,created FROM balance_log WHERE user_id=? AND amount>0 AND note LIKE 'Продажа по заказу%' ORDER BY id DESC LIMIT 20", (u["id"],))
    stats["payouts"] = rows("SELECT amount,status,created FROM payouts WHERE user_id=? ORDER BY id DESC LIMIT 20", (u["id"],))
    return ok(**stats)


@auth()
async def h_upload(req, u):
    reader = await req.multipart()
    thread = ""
    file_part = None
    async for part in reader:
        if part.name == "thread":
            thread = (await part.text())[:100]
        elif part.name == "file":
            file_part = part
    if not thread or not can_access(u["id"], thread) or not file_part:
        return fail("Нет доступа к чату или файл не выбран", 403)
    name = os.path.basename(file_part.filename or "file")
    ext = "." + re.sub(r"[^a-z0-9]", "", os.path.splitext(name)[1].lower())[:10]
    if ext == ".":
        ext = ".bin"
    data = await file_part.read(decode=False)
    if not data or len(data) > 8 * 1024 * 1024:
        return fail("Файл пустой или больше 8 МБ")
    token = secrets.token_hex(12) + ext
    with open(os.path.join(FILES_DIR, token), "wb") as f:
        f.write(data)
    is_img = ext in SAFE_IMG
    marker = f"[{ 'img' if is_img else 'file' }:{token}|{clean_text(name,100)}]"
    add_msg(thread, u["id"], u.get("first_name") or u.get("username") or "Пользователь", marker)
    peer = peer_of(thread, u["id"])
    if peer:
        push(peer, "📎 Вам отправили файл в чате ASTERYX SHOP")
    return ok(name=name)


SAFE_IMG = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp")  # показываются прямо в чате; остальное — только скачивание


def file_sig(name, exp):
    return hmac.new(BOT_TOKEN.encode(), f"file:{name}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def sign_marker(text):
    m = re.match(r"^\[(img|file):([0-9a-f]{24}\.[a-z0-9]{1,10})\|", text or "")
    if not m:
        return text
    exp = (now() // 86400 + 2) * 86400
    return f"[{m[1]}:{m[2]}?k={exp}.{file_sig(m[2], exp)}|" + text[m.end():]


async def h_file(req):
    name = os.path.basename(req.match_info.get("name", ""))
    if not re.fullmatch(r"[0-9a-f]{24}\.[a-z0-9]{1,10}", name):
        raise web.HTTPNotFound()
    exp, _, sig = req.query.get("k", "").partition(".")
    if not exp.isdigit() or int(exp) < now() or not hmac.compare_digest(sig.encode(), file_sig(name, int(exp)).encode()):
        raise web.HTTPForbidden()
    path = os.path.join(FILES_DIR, name)
    if not os.path.isfile(path):
        raise web.HTTPNotFound()
    hd = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400"}
    if os.path.splitext(name)[1] not in SAFE_IMG:
        hd["Content-Disposition"] = f'attachment; filename="{name}"'
    return web.FileResponse(path, headers=hd)


@auth()
async def h_p_toggle(req, u):
    b = await req.json()
    r = one("SELECT * FROM products WHERE id=? AND user_id=?", (int(b["id"]), u["id"]))
    if not r or r["status"] not in ("approved", "hidden"):
        return fail("Этот товар нельзя изменить")
    st = "hidden" if r["status"] == "approved" else "approved"
    db.execute("UPDATE products SET status=?, updated=? WHERE id=?", (st, now(), r["id"]))
    db.commit()
    return ok(status=st)


@auth()
async def h_p_del(req, u):
    b = await req.json()
    r = one("SELECT * FROM products WHERE id=? AND user_id=? AND status!='deleted'", (int(b["id"]), u["id"]))
    if not r:
        return fail("Товар не найден")
    db.execute("UPDATE products SET status='deleted', updated=? WHERE id=?", (now(), r["id"]))
    db.commit()
    return ok()


@dp.callback_query(F.data.startswith("pp:"))
async def cb_prod(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, pid, act = c.data.split(":")
    r = one("SELECT * FROM products WHERE id=?", (int(pid),))
    if not r or r["status"] != "pending":
        return await c.answer("Уже обработано", show_alert=True)
    if act == "ok":
        db.execute("UPDATE products SET status='approved', updated=? WHERE id=?", (now(), r["id"]))
        msg, mark = f"✅ Ваш товар «{r['name']}» одобрен и появился в каталоге.", "\n\n✅ Одобрено"
    else:
        db.execute("UPDATE products SET status='rejected', reason='Не прошёл проверку', updated=? WHERE id=?", (now(), r["id"]))
        msg, mark = f"❌ Товар «{r['name']}» не прошёл проверку. Если есть вопросы, напишите в поддержку.", "\n\n❌ Отклонено"
    db.commit()
    push(r["user_id"], msg)
    await tell(r["user_id"], msg)
    try:
        await c.message.edit_text((c.message.text or "") + mark)
    except Exception:
        pass
    await c.answer("Готово")


@dp.message(Command("delproduct"))
async def delproduct(m):
    if m.from_user.id != ADMIN_ID:
        return
    try:
        pid = int((m.text or "").split()[1])
    except (IndexError, ValueError):
        return await m.answer("Формат: /delproduct номер_товара (номер из сообщения о новом товаре)")
    db.execute("UPDATE products SET status='deleted', updated=? WHERE id=?", (now(), pid))
    db.commit()
    await m.answer(f"Товар №{pid} убран из каталога")


# ---------- жалобы и баны ----------
REPORT_REASONS = {"scam": "Мошенничество / не выдал товар", "banned": "Запрещённый товар", "abuse": "Оскорбления", "other": "Другое"}


def do_ban(uid, nick, kind, days, reason):
    until = now() + days * 86400 if days else 0
    db.execute("INSERT OR REPLACE INTO bans(user_id,username,kind,reason,until,created) VALUES(?,?,?,?,?,?)",
               (uid, (nick or "").lower(), kind, reason, until, now()))
    db.commit()
    what = "Аккаунт заблокирован" if kind == "full" else "Вам закрыт доступ к продажам"
    msg = f"🚫 {what}" + (f" на {days} дн." if days else "") + (f". Причина: {reason}" if reason else "") + f". Вопросы: @{SUPPORT_NICK}"
    push(uid, msg)
    asyncio.create_task(tell(uid, msg))


@auth()
async def h_report(req, u):
    b = await req.json()
    kind, target = str(b["kind"]), str(b["target"]).strip().lstrip("@").lower()[:60]
    reason = str(b.get("reason", "other"))
    reason = reason if reason in REPORT_REASONS else "other"
    text = clean_text(b.get("text"), 400)
    if kind not in ("product", "seller", "order"):
        return fail("Неверные данные")
    off_id, off_nick, label, p = 0, "", "", None
    if kind == "product":
        p = (await catalog(all_=True) or {}).get(int(target))
        if not p:
            return fail("Товар не найден")
        target, off_nick, label = str(int(target)), str(p.get("seller") or "").lower(), "Товар: " + str(p["name"])[:80]
        if p.get("srv"):
            off_id = one("SELECT user_id FROM products WHERE id=?", (p["id"] - PID_BASE,))["user_id"]
    elif kind == "seller":
        off_nick, label = target, "Продавец: @" + target
    else:
        o = one("SELECT * FROM orders WHERE id=?", (target.upper(),))
        if not o or u["id"] not in (o["user_id"], seller_uid(o) or 0):
            return fail("Заказ не найден")
        target, label = o["id"], f"Заказ №{o['id']}"
        if o["user_id"] == u["id"]:
            off_nick = (o["seller"] or "").lower()
        else:
            off_id, off_nick = o["user_id"], (o["username"] or "").lower()
    if not off_id and off_nick:
        r = one("SELECT id FROM users WHERE lower(username)=?", (off_nick,))
        off_id = r["id"] if r else 0
    if off_id == u["id"] or (off_nick and off_nick == (u.get("username") or "").lower()):
        return fail("Нельзя пожаловаться на себя")
    if one("SELECT COUNT(*) n FROM reports WHERE reporter_id=? AND created>?", (u["id"], now() - 86400))["n"] >= 5:
        return fail("Не более 5 жалоб в сутки. Попробуйте завтра")
    try:
        rid = db.execute("INSERT INTO reports(reporter_id,reporter_nick,kind,target,offender_id,offender_nick,label,reason,text,status,created) VALUES(?,?,?,?,?,?,?,?,?,'new',?)",
                         (u["id"], (u.get("username") or "").lower(), kind, target, off_id, off_nick, label, reason, text, now())).lastrowid
        db.commit()
    except sqlite3.IntegrityError:
        return fail("Вы уже отправляли жалобу на это")
    srv = bool(p and p.get("srv"))
    if srv:
        n = one("SELECT COUNT(DISTINCT reporter_id) n FROM reports WHERE kind='product' AND target=? AND status='new' "
                "AND reporter_id IN (SELECT user_id FROM orders WHERE status='done')", (target,))["n"]
        if n >= 3 and db.execute("UPDATE products SET status='frozen', updated=? WHERE id=? AND status='approved'", (now(), p["id"] - PID_BASE)).rowcount:
            db.commit()
            asyncio.create_task(tell(ADMIN_ID, f"⚠️ {label} скрыт автоматически: 3 жалобы. Решите по карточке жалобы."))
    row = []
    if srv:
        row.append(InlineKeyboardButton(text="🙈 Скрыть товар", callback_data=f"rp:{rid}:hide"))
    row += [InlineKeyboardButton(text="🚫 Бан продаж", callback_data=f"rp:{rid}:ban"), InlineKeyboardButton(text="✖ Отклонить", callback_data=f"rp:{rid}:no")]
    who = f"@{u.get('username')}" if u.get("username") else f"id {u['id']}"
    card = (f"🚩 Жалоба №{rid}\n{label}" + (f" (@{off_nick})" if off_nick and kind != "seller" else "") +
            f"\nПричина: {REPORT_REASONS[reason]}\nОт: {who}" + (f"\n\n{text}" if text else ""))
    asyncio.create_task(tell_kb(ADMIN_ID, card, InlineKeyboardMarkup(inline_keyboard=[row])))
    return ok(id=rid)


@dp.callback_query(F.data.startswith("rp:"))
async def cb_report(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, rid, act = c.data.split(":")
    r = one("SELECT * FROM reports WHERE id=?", (int(rid),))
    if not r or r["status"] != "new":
        return await c.answer("Уже обработано", show_alert=True)
    if act == "ban":
        if not r["offender_id"] or r["offender_id"] == ADMIN_ID:
            return await c.answer("Не удалось определить нарушителя (или это владелец магазина)", show_alert=True)
        do_ban(r["offender_id"], r["offender_nick"], "sell", 0, REPORT_REASONS[r["reason"]])
        note = "🚫 Бан продаж выдан"
    elif act == "hide" and r["kind"] == "product":
        db.execute("UPDATE products SET status='frozen', updated=? WHERE id=? AND status IN ('approved','hidden')", (now(), int(r["target"]) - PID_BASE))
        note = "🙈 Товар скрыт"
    else:
        if r["kind"] == "product":
            db.execute("UPDATE products SET status='approved', updated=? WHERE id=? AND status='frozen'", (now(), int(r["target"]) - PID_BASE))
        note = "✖ Жалоба отклонена"
    db.execute("UPDATE reports SET status=? WHERE kind=? AND target=? AND status='new'", ("rejected" if act == "no" else "done", r["kind"], r["target"]))
    db.commit()
    try:
        await c.message.edit_text((c.message.text or "") + "\n\n" + note)
    except Exception:
        pass
    await c.answer("Готово")


@dp.message(Command("ban"))
async def cmd_ban(m):
    if m.from_user.id != ADMIN_ID:
        return
    a = (m.text or "").split()[1:]
    if not a:
        return await m.answer("Формат: /ban @ник [sell] [дней] причина\n\n/ban @ivan мошенничество — полный бан навсегда\n/ban @ivan sell 7 спам — на 7 дней только продажи")
    nick, kind, days, rest = a[0].lstrip("@").lower(), "full", 0, a[1:]
    if rest and rest[0] in ("sell", "full"):
        kind, rest = rest[0], rest[1:]
    if rest and rest[0].isdigit():
        days, rest = int(rest[0]), rest[1:]
    reason = " ".join(rest)[:200]
    u = one("SELECT id FROM users WHERE lower(username)=?", (nick,))
    if not u:
        return await m.answer("Такого пользователя нет в базе (он ни разу не открывал магазин)")
    if u["id"] == ADMIN_ID:
        return await m.answer("Владельца магазина забанить нельзя")
    do_ban(u["id"], nick, kind, days, reason)
    await m.answer(f"🚫 @{nick} — {'полный бан' if kind == 'full' else 'бан продаж'}, " + (f"{days} дн." if days else "навсегда") + (f". Причина: {reason}" if reason else ""))


@dp.message(Command("unban"))
async def cmd_unban(m):
    if m.from_user.id != ADMIN_ID:
        return
    a = (m.text or "").split()[1:]
    if not a:
        return await m.answer("Формат: /unban @ник")
    nick = a[0].lstrip("@").lower()
    u = one("SELECT id FROM users WHERE lower(username)=?", (nick,))
    if not u or not one("SELECT 1 FROM bans WHERE user_id=?", (u["id"],)):
        return await m.answer("У этого пользователя нет бана")
    db.execute("DELETE FROM bans WHERE user_id=?", (u["id"],))
    db.commit()
    push(u["id"], "✅ Блокировка снята. Добро пожаловать обратно!")
    await tell(u["id"], "✅ Блокировка снята. Добро пожаловать обратно!")
    await m.answer(f"✅ @{nick} разбанен")


@dp.message(Command("bans"))
async def cmd_bans(m):
    if m.from_user.id != ADMIN_ID:
        return
    rs = rows("SELECT * FROM bans WHERE until=0 OR until>? ORDER BY created DESC LIMIT 40", (now(),))
    if not rs:
        return await m.answer("Активных банов нет")
    out = []
    for r in rs:
        to = "навсегда" if not r["until"] else "до " + time.strftime("%d.%m.%Y", time.localtime(r["until"]))
        out.append(f"@{r['username'] or r['user_id']} · {'полный' if r['kind'] == 'full' else 'продажи'} · {to}" + (f" · {r['reason']}" if r["reason"] else ""))
    await m.answer("🚫 Баны:\n" + "\n".join(out))


# ---------- резервные копии базы ----------
BACKUP_DIR = "/opt/asteryx/backups"
BACKUP_KEEP = 14      # сколько последних копий хранить на сервере
BACKUP_HOUR = 3       # во сколько делать ночную копию (по времени сервера)
TG_FILE_LIMIT = 49 * 1024 * 1024


def make_backup():
    """Цельная проверенная копия базы (работает в отдельном потоке, бот при этом не останавливается)."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, time.strftime("shop_%Y-%m-%d_%H%M%S.db"))
    src, dst = sqlite3.connect(DB_FILE), sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    chk = sqlite3.connect(path)
    try:
        good = chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        chk.close()
    if not good:
        os.remove(path)
        raise RuntimeError("копия не прошла проверку целостности")
    with open(path, "rb") as f, gzip.open(path + ".gz", "wb") as g:
        shutil.copyfileobj(f, g)
    os.remove(path)
    files = sorted(x for x in os.listdir(BACKUP_DIR) if x.endswith(".db.gz"))
    for old in files[:-BACKUP_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, old))
    return path + ".gz"


async def run_backup(title):
    try:
        gz = await asyncio.to_thread(make_backup)
        size = os.path.getsize(gz)
        info = (f"{title}\n{os.path.basename(gz)} · {max(1, size // 1024)} КБ\n"
                f"Заказов: {one('SELECT COUNT(*) n FROM orders')['n']}, пользователей: {one('SELECT COUNT(*) n FROM users')['n']}, "
                f"сообщений: {one('SELECT COUNT(*) n FROM messages')['n']}")
        if size <= TG_FILE_LIMIT:
            await bot.send_document(ADMIN_ID, FSInputFile(gz), caption=info)
        else:
            await tell(ADMIN_ID, info + f"\n⚠️ Файл больше лимита Telegram, он сохранён только на сервере: {gz}")
        return True
    except Exception as e:
        report_error("backup", e)
        await tell(ADMIN_ID, f"❌ Не удалось сделать копию базы: {e}")
        return False


async def backup_loop():
    await asyncio.sleep(30)
    if not os.path.isdir(BACKUP_DIR) or not any(x.endswith(".db.gz") for x in os.listdir(BACKUP_DIR)):
        await run_backup("🆕 Первая копия базы")
    last = time.strftime("%Y-%m-%d") if time.localtime().tm_hour >= BACKUP_HOUR else None
    while True:
        await asyncio.sleep(60)
        day = time.strftime("%Y-%m-%d")
        if time.localtime().tm_hour == BACKUP_HOUR and last != day:
            last = day
            await run_backup("🌙 Ночная копия базы")


@dp.message(Command("backup"))
async def backup_now(m):
    if m.from_user.id != ADMIN_ID:
        return
    await m.answer("Делаю копию базы…")
    if await run_backup("💾 Копия по запросу"):
        await m.answer("Готово. Файл выше сохраните: это полная копия магазина.")


def prod_seller_info(nick):
    st = seller_stats(nick)
    su = one("SELECT created FROM users WHERE lower(username)=?", (nick,)) or {}
    return {**st, "since": su.get("created") or 0,
            "approved": one("SELECT COUNT(*) c FROM products WHERE seller=? AND status='approved'", (nick,))["c"],
            "rejected": one("SELECT COUNT(*) c FROM products WHERE seller=? AND status='rejected'", (nick,))["c"]}


async def do_broadcast(text):
    text = text[:1000]
    ids = [r["id"] for r in rows("SELECT id FROM users")]
    add_msg(f"notify:{ADMIN_ID}", ADMIN_ID, "Рассылка", f"📢 {text}")

    async def run():
        for uid in ids:
            if uid == ADMIN_ID:
                continue
            push(uid, f"📢 {text}")
            await tell(uid, f"📢 {text}")
            await asyncio.sleep(0.06)
    asyncio.create_task(run())
    return len(ids)


@dp.message(Command("broadcast"))
async def cmd_broadcast(m):
    if m.from_user.id != ADMIN_ID:
        return
    t = (m.text or "").partition(" ")[2].strip()
    if not t:
        return await m.answer("Формат: /broadcast текст сообщения (уйдёт всем пользователям)")
    await m.answer(f"Рассылка запущена: {await do_broadcast(t)} получателей")


@dp.message(Command("verify"))
async def cmd_verify(m):
    if m.from_user.id != ADMIN_ID:
        return
    nick = (m.text or "").partition(" ")[2].strip().lstrip("@").lower()
    if not nick:
        return await m.answer("Формат: /verify ник — выдать или снять галочку «Проверен»")
    if one("SELECT 1 FROM verified WHERE nick=?", (nick,)):
        db.execute("DELETE FROM verified WHERE nick=?", (nick,))
        txt = "снята"
    else:
        db.execute("INSERT INTO verified(nick,uid) VALUES(?,COALESCE((SELECT id FROM users WHERE lower(username)=?),0))", (nick, nick))
        txt = "выдана"
    db.commit()
    await m.answer(f"Галочка «Проверен» для @{nick} {txt}")


@auth(admin=True)
async def h_a_pending(req, u):
    return ok(products=[{**srv_product(r), "pid": r["id"], "created": r["created"], "info": prod_seller_info(r["seller"])}
                        for r in rows("SELECT * FROM products WHERE status='pending' ORDER BY id LIMIT 50")])


@auth(admin=True)
async def h_a_prod(req, u):
    b = await req.json()
    r = one("SELECT * FROM products WHERE id=?", (int(b["id"]),))
    if not r or r["status"] != "pending":
        return fail("Уже обработано")
    act, reason = str(b["action"]), clean(b.get("reason"), 200)
    if act == "ok":
        db.execute("UPDATE products SET status='approved', updated=? WHERE id=?", (now(), r["id"]))
        msg = f"✅ Ваш товар «{r['name']}» одобрен и появился в каталоге."
    elif act == "no":
        reason = reason or "Не прошёл проверку"
        db.execute("UPDATE products SET status='rejected', reason=?, updated=? WHERE id=?", (reason, now(), r["id"]))
        msg = f"❌ Товар «{r['name']}» отклонён. Причина: {reason}. Можно исправить и отправить заново."
    else:
        return fail("Неизвестное действие")
    db.commit()
    push(r["user_id"], msg)
    asyncio.create_task(tell(r["user_id"], msg))
    return ok()


async def watcher():
    """Автоматически закрывает просроченные сделки; споры не трогает."""
    while True:
        try:
            t = now()
            old_new = rows("SELECT id FROM orders WHERE status='new' AND created<=? LIMIT 100", (t - 12 * 3600,))
            for x in old_new:
                await set_status(x["id"], "rejected")
            old_delivered = rows("SELECT id FROM orders WHERE status='delivered' AND updated<=? LIMIT 100", (t - 48 * 3600,))
            for x in old_delivered:
                await set_status(x["id"], "done", auto=True)
        except Exception as e:
            report_error("watcher", e)  # без спама: не чаще раза в 10 минут
        await asyncio.sleep(60)


@auth(admin=True)
async def h_a_prod_del(req, u):
    b = await req.json()
    r = one("SELECT * FROM products WHERE id=?", (int(b["id"]),))
    if not r or r["status"] == "deleted":
        return fail("Товар уже удалён")
    db.execute("UPDATE products SET status='deleted', updated=? WHERE id=?", (now(), r["id"]))
    db.commit()
    msg = f"🗑 Ваш товар «{r['name']}» убран из каталога администратором. Вопросы — в поддержку."
    push(r["user_id"], msg)
    asyncio.create_task(tell(r["user_id"], msg))
    return ok()


RESET_WORD = "ПОДТВЕРЖДАЮ"


def reset_report():
    s = finance_snapshot()

    def n(q):
        return int(one(q)["n"] or 0)
    earned = n("SELECT COALESCE(SUM(earned),0) n FROM users")
    turnover = n("SELECT COALESCE(SUM(total),0) n FROM orders WHERE status='done'")
    orders = n("SELECT COUNT(*) n FROM orders")
    return (f"Балансы пользователей: {s['wallets']} {CUR}\n"
            f"Заработок продавцов: {earned} {CUR}\n"
            f"Резерв (заморожено в заказах): {s['frozen']} {CUR}\n"
            f"Ожидают выплаты: {s['pending_payouts']} {CUR}\n"
            f"Доход платформы: {s['platform_income']} {CUR}\n"
            f"Оборот (завершённые заказы): {turnover} {CUR}\n"
            f"Заказов всего: {orders}")


async def do_reset(m, full):
    if m.from_user.id != ADMIN_ID:
        return
    cmd = "resetall" if full else "resetmoney"
    parts = (m.text or "").split()
    if len(parts) < 2 or parts[1] != RESET_WORD:
        what = ("ВСЁ: деньги, заказы, оборот, сделки, отзывы, чаты заказов" if full
                else "ДЕНЬГИ: балансы, заработок, резерв, выплаты, пополнения, историю операций, доход. Активные заказы будут отменены (оборот по завершённым останется)")
        return await m.answer(f"⚠️ Будет обнулено: {what}.\n\nСейчас:\n{reset_report()}\n\n"
                              f"Пользователи, товары, баны и промокоды не затрагиваются. Перед сбросом я сохраню копию базы.\n\n"
                              f"Чтобы продолжить, отправьте:\n/{cmd} {RESET_WORD}")
    os.makedirs("/opt/asteryx/backups", exist_ok=True)
    path = "/opt/asteryx/backups/shop-" + time.strftime("%Y%m%d-%H%M%S") + ".db"
    dst = sqlite3.connect(path)
    db.backup(dst)
    dst.close()
    db.execute("UPDATE users SET balance=0, earned=0")
    db.execute("UPDATE orders SET paid=0")
    for t in ("balance_log", "platform_ledger", "payouts", "topups"):
        db.execute(f"DELETE FROM {t}")
    db.execute("DELETE FROM app_settings WHERE key='cash_on_hand'")
    if full:
        for t in ("reviews", "seller_reviews", "orders"):
            db.execute(f"DELETE FROM {t}")
        db.execute("DELETE FROM messages WHERE thread LIKE 'order:%'")
        db.execute("DELETE FROM chat_reads WHERE thread LIKE 'order:%'")
    else:
        db.execute("UPDATE orders SET status='cancelled', reason='Сброс данных', updated=? WHERE status IN ('new','processing','delivered','problem')", (now(),))
    db.commit()
    await m.answer(f"✅ Готово. Копия базы до сброса: {path}\n\nСейчас:\n{reset_report()}")


@dp.message(Command("resetmoney"))
async def cmd_resetmoney(m):
    await do_reset(m, False)


@dp.message(Command("resetall"))
async def cmd_resetall(m):
    await do_reset(m, True)


MAX_FILES_MB = 2000


def cleanup_files():
    try:
        fs = [(os.path.getmtime(p), os.path.getsize(p), p) for p in (os.path.join(FILES_DIR, n) for n in os.listdir(FILES_DIR)) if os.path.isfile(p)]
    except FileNotFoundError:
        return 0
    total, limit, removed = sum(f[1] for f in fs), MAX_FILES_MB * 1024 * 1024, 0
    if total > limit:
        keep = set()
        for r in rows("SELECT m.text FROM messages m JOIN orders o ON m.thread='order:'||o.id "
                      "WHERE o.status IN ('new','processing','delivered','problem') OR o.updated>?", (now() - 30 * 86400,)):
            keep.update(re.findall(r"[0-9a-f]{24}\.[a-z0-9]{1,10}", r["text"]))
        for _, size, p in sorted(fs):
            if os.path.basename(p) in keep:
                continue
            os.remove(p)
            total -= size
            removed += 1
            if total <= limit * 0.8:
                break
    return removed


async def files_loop():
    while True:
        await asyncio.sleep(3600)
        try:
            purge_chats()
            n = cleanup_files()
            if n:
                asyncio.create_task(tell(ADMIN_ID, f"🧹 Места под файлы чатов стало мало: удалил {n} самых старых файлов."))
        except Exception as e:
            report_error("files_loop", e)


@dp.callback_query(F.data.startswith("st:"))
async def cb_status(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, oid, st = c.data.split(":")
    if await set_status(oid, st):
        return await c.answer("Готово")
    await c.answer("Нельзя: заказ закрыт, или сделку с продавцом подтверждает покупатель", show_alert=True)


@dp.callback_query(F.data.startswith("rd:") | F.data.startswith("sd:"))
async def cb_review_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    kind, rid = c.data.split(":")
    table = "reviews" if kind == "rd" else "seller_reviews"
    n = db.execute(f"DELETE FROM {table} WHERE id=?", (int(rid),)).rowcount
    db.commit()
    await c.answer("Отзыв удалён" if n else "Уже удалён")


@dp.message(F.reply_to_message, F.text, ~F.text.startswith("/"))
async def support_reply(m):
    if m.from_user.id != ADMIN_ID:
        return
    uid = None
    for line in (m.reply_to_message.text or "").split("\n"):
        found = re.findall(r"\[uid:(\d+)\]", line)
        if found:  # последний в строке: имя пользователя стоит раньше настоящего ID
            uid = int(found[-1])
            break
    if not uid:
        return
    add_msg(f"support:{uid}", ADMIN_ID, "Поддержка", m.text[:1000])
    await tell(uid, f"🛟 Ответ поддержки:\n{m.text[:1000]}")
    await m.answer("✅ Отправлено")


async def main():
    app = web.Application(middlewares=[cors], client_max_size=10 * 1024 * 1024)
    app.add_routes([
        web.get("/api/ping", h_ping), web.get("/api/sellers", h_sellers),
        web.post("/api/chat/upload", h_upload), web.get("/api/file/{name}", h_file), web.get("/api/seller/stats", h_s_stats),
        web.get("/api/chats", h_chats), web.post("/api/chats/clear", h_chats_clear), web.get("/api/chat", h_chat), web.post("/api/chat/send", h_chat_send), web.post("/api/chat/open", h_chat_open), web.get("/api/me", h_me),
        web.get("/api/orders", h_orders), web.post("/api/order", h_order), web.post("/api/cancel", h_cancel),
        web.post("/api/promo", h_promo),
        web.get("/api/seller/orders", h_s_orders), web.post("/api/seller/take", h_s_take), web.post("/api/seller/done", h_s_done),
        web.post("/api/withdraw", h_withdraw), web.post("/api/topup", h_topup), web.post("/api/topup_paid", h_topup_paid), web.post("/api/topup_cancel", h_topup_cancel), web.post("/api/confirm", h_confirm), web.post("/api/problem", h_problem),
        web.get("/api/reviews", h_reviews), web.post("/api/review", h_review),
        web.get("/api/seller_reviews", h_sreviews), web.post("/api/seller_review", h_sreview),
        web.get("/api/admin/finance", h_a_finance), web.get("/api/admin/stats", h_a_stats), web.get("/api/admin/orders", h_a_orders), web.post("/api/admin/status", h_a_status),
        web.post("/api/admin/review_delete", h_a_review_del),
        web.get("/api/admin/promos", h_a_promos), web.post("/api/admin/promo", h_a_promo),
        web.post("/api/admin/promo_delete", h_a_promo_del),
        web.get("/api/products", h_products), web.get("/api/my/products", h_my_products),
        web.post("/api/seller/product", h_p_add), web.post("/api/seller/product/toggle", h_p_toggle), web.post("/api/seller/product/delete", h_p_del), web.post("/api/report", h_report), web.get("/api/admin/pending", h_a_pending), web.post("/api/admin/product", h_a_prod), web.post("/api/admin/product/delete", h_a_prod_del),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8080).start()
    asyncio.create_task(watcher())
    asyncio.create_task(files_loop())
    asyncio.create_task(backup_loop())
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Открыть магазин", web_app=WebAppInfo(url=SHOP_URL)))
    except Exception:
        pass
    try:  # меню команд «/» — только у администратора
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in ADMIN_MENU], scope=BotCommandScopeChat(chat_id=ADMIN_ID))
    except Exception:
        pass
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
