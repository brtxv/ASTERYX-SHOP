import asyncio, os, json, time, hmac, hashlib, sqlite3, secrets, string
from urllib.parse import parse_qsl
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
SHOP_URL = "https://brtxv.github.io/ASTERYX-SHOP/"
ORIGIN = "https://brtxv.github.io"            # откуда разрешены запросы (мини-апп)
LOGO_FILE = "/opt/asteryx/logo_id.txt"
DB_FILE = "/opt/asteryx/shop.db"
DATA_URL = "https://api.github.com/repos/brtxv/ASTERYX-SHOP/contents/data.json"
MANAGER = "asteryx_help"
CUR = "₽"
ST = {"new": "В процессе", "processing": "В работе", "done": "Выполнено", "rejected": "Отклонён", "cancelled": "Отменён"}

GREETING = (
    "✨ Добро пожаловать в ASTERYX SHOP!\n\n"
    "Покупайте и продавайте цифровые товары безопасно.\n\n"
    "📢 Наш канал: @asteryxshop"
)

# ---------- база ----------
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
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
""")
db.commit()


def now():
    return int(time.time())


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
        if time.time() - int(d.get("auth_date", 0)) > 86400:
            return None
        return json.loads(d["user"])
    except Exception:
        return None


def auth(admin=False):
    def deco(fn):
        async def w(req):
            u = check_init(req.headers.get("X-Init-Data", ""))
            if not u:
                return fail("Откройте магазин через бота и попробуйте снова", 401)
            if admin and u["id"] != ADMIN_ID:
                return fail("Нет доступа", 403)
            try:
                return await fn(req, u)
            except (ValueError, KeyError, TypeError, AttributeError):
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
    r.headers["Access-Control-Allow-Origin"] = ORIGIN
    r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Init-Data"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    r.headers["Vary"] = "Origin"
    return r


# ---------- каталог (цены берём из data.json на GitHub, чтобы клиент не мог подменить) ----------
_cat = {"t": 0, "d": None}


async def catalog(force=False):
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


# ---------- вспомогательное ----------
def new_id():
    a = string.ascii_uppercase + string.digits
    while True:
        i = "A" + "".join(secrets.choice(a) for _ in range(5))
        if not one("SELECT 1 FROM orders WHERE id=?", (i,)):
            return i


def promo_calc(code, total):
    p = one("SELECT * FROM promos WHERE code=?", (code,))
    if not p or not p["active"]:
        return 0, "Промокод не найден"
    if p["max_uses"] and p["uses"] >= p["max_uses"]:
        return 0, "Промокод закончился"
    d = total * p["value"] // 100 if p["kind"] == "percent" else p["value"]
    return max(0, min(d, total)), None


def order_out(o):
    return {
        "id": o["id"], "user_id": o["user_id"], "username": o["username"], "name": o["name"],
        "items": json.loads(o["items"]), "total": o["total"], "discount": o["discount"],
        "promo": o["promo"], "status": o["status"], "reason": o["reason"], "comment": o["comment"],
        "created": o["created"],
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


async def set_status(oid, st):
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    if not o or st not in ("new", "processing", "done", "rejected") or o["status"] == "cancelled":
        return None
    db.execute("UPDATE orders SET status=?, updated=? WHERE id=?", (st, now(), oid))
    db.commit()
    msg = {
        "processing": f"⏳ Заказ №{oid} принят в работу.",
        "done": f"✅ Заказ №{oid} выполнен! Спасибо за покупку. Оставьте отзыв во вкладке «Заказы» в магазине.",
        "rejected": f"❌ Заказ №{oid} отклонён. Если есть вопросы, напишите менеджеру: @{MANAGER}",
    }.get(st)
    if msg:
        try:
            await bot.send_message(o["user_id"], msg)
        except Exception:
            pass
    return o


# ---------- API ----------
async def h_ping(req):
    u = check_init(req.headers.get("X-Init-Data", ""))
    return ok(auth=bool(u), admin=bool(u and u["id"] == ADMIN_ID))


@auth()
async def h_orders(req, u):
    return ok(orders=[order_out(o) for o in rows("SELECT * FROM orders WHERE user_id=? ORDER BY created DESC LIMIT 100", (u["id"],))])


@auth()
async def h_order(req, u):
    b = await req.json()
    cat = await catalog()
    items, total = [], 0
    for it in (b.get("items") or [])[:30]:
        pid, qty = int(it.get("id", 0)), int(it.get("qty", 0))
        if qty < 1 or qty > 99:
            continue
        if cat is not None and pid not in cat:
            cat = await catalog(force=True) or cat
        if cat is not None:
            p = cat.get(pid)
            if not p:
                continue
            name, price = str(p["name"])[:100], int(p["price"])
        else:  # каталог недоступен: верим клиенту
            name, price = str(it.get("name", ""))[:100], int(it.get("price", 0))
        if price <= 0:
            continue
        items.append({"id": pid, "name": name, "price": price, "qty": qty})
        total += price * qty
    if not items:
        return fail("Пустой заказ или товары не найдены")
    promo = (b.get("promo") or "").strip().upper()[:30]
    disc = 0
    if promo:
        disc, err = promo_calc(promo, total)
        if err:
            return fail(err)
        db.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (promo,))
    oid, t = new_id(), now()
    db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (oid, u["id"], u.get("username") or "", u.get("first_name") or "", json.dumps(items, ensure_ascii=False),
                total - disc, disc, promo if disc else "", "new", "", "", t, t))
    db.commit()
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    asyncio.create_task(notify_admin(order_text(o, "🆕 Новый заказ"), oid, u["id"], u.get("username")))
    return ok(id=oid, total=o["total"], discount=disc)


@auth()
async def h_cancel(req, u):
    b = await req.json()
    o = one("SELECT * FROM orders WHERE id=? AND user_id=?", (str(b["id"]).upper(), u["id"]))
    if not o:
        return fail("Заказ не найден", 404)
    if o["status"] not in ("new", "processing"):
        return fail("Этот заказ уже нельзя отменить")
    reason, comment = str(b.get("reason", ""))[:60], str(b.get("comment", ""))[:300]
    if not reason:
        return fail("Укажите причину")
    db.execute("UPDATE orders SET status='cancelled', reason=?, comment=?, updated=? WHERE id=?", (reason, comment, now(), o["id"]))
    db.commit()
    asyncio.create_task(notify_admin(f"⚠️ Клиент отменил заказ №{o['id']} ({who(o)})\nПричина: {reason}" + (f"\nКомментарий: {comment}" if comment else ""),
                                     None, u["id"], u.get("username")))
    return ok()


@auth()
async def h_promo(req, u):
    b = await req.json()
    d, err = promo_calc(str(b.get("code", "")).strip().upper(), int(b.get("total", 0)))
    return fail(err) if err else ok(discount=d)


async def h_reviews(req):
    out = [{"id": r["id"], "product": r["product_id"], "name": r["name"], "rating": r["rating"], "text": r["text"],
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


@dp.message(F.photo, F.caption.startswith("/setlogo"))
async def setlogo(m):
    if m.from_user.id != ADMIN_ID:
        return
    open(LOGO_FILE, "w").write(m.photo[-1].file_id)
    await m.answer("Логотип сохранён ✅ Отправь /start")


@dp.callback_query(F.data.startswith("st:"))
async def cb_status(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, oid, st = c.data.split(":")
    o = await set_status(oid, st)
    if not o:
        return await c.answer("Не удалось (заказ отменён клиентом?)", show_alert=True)
    await c.answer("Готово")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await c.message.answer(f"Заказ №{oid}: {ST[st]}")


@dp.callback_query(F.data.startswith("rd:"))
async def cb_review_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    db.execute("DELETE FROM reviews WHERE id=?", (int(c.data.split(":")[1]),))
    db.commit()
    await c.answer("Отзыв удалён")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


async def main():
    app = web.Application(middlewares=[cors])
    app.add_routes([
        web.get("/api/ping", h_ping),
        web.get("/api/orders", h_orders), web.post("/api/order", h_order), web.post("/api/cancel", h_cancel),
        web.post("/api/promo", h_promo),
        web.get("/api/reviews", h_reviews), web.post("/api/review", h_review),
        web.get("/api/admin/orders", h_a_orders), web.post("/api/admin/status", h_a_status),
        web.post("/api/admin/review_delete", h_a_review_del),
        web.get("/api/admin/promos", h_a_promos), web.post("/api/admin/promo", h_a_promo),
        web.post("/api/admin/promo_delete", h_a_promo_del),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8080).start()
    await dp.start_polling(bot)


asyncio.run(main())
import asyncio, os, json, time, hmac, hashlib, sqlite3, secrets, string
from urllib.parse import parse_qsl
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
SHOP_URL = "https://brtxv.github.io/ASTERYX-SHOP/"
ORIGIN = "https://brtxv.github.io"            # откуда разрешены запросы (мини-апп)
LOGO_FILE = "/opt/asteryx/logo_id.txt"
DB_FILE = "/opt/asteryx/shop.db"
DATA_URL = "https://api.github.com/repos/brtxv/ASTERYX-SHOP/contents/data.json"
MANAGER = "asteryx_help"
CUR = "₽"
ST = {"new": "В процессе", "processing": "В работе", "done": "Выполнено", "rejected": "Отклонён", "cancelled": "Отменён"}

GREETING = (
    "✨ Добро пожаловать в ASTERYX SHOP!\n\n"
    "Покупайте и продавайте цифровые товары безопасно.\n\n"
    "📢 Наш канал: @asteryxshop"
)

# ---------- база ----------
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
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
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, name TEXT, balance INTEGER DEFAULT 0, created INTEGER);
CREATE TABLE IF NOT EXISTS balance_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER, note TEXT, created INTEGER);
""")
db.commit()


def now():
    return int(time.time())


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
        if time.time() - int(d.get("auth_date", 0)) > 86400:
            return None
        return json.loads(d["user"])
    except Exception:
        return None


def auth(admin=False):
    def deco(fn):
        async def w(req):
            u = check_init(req.headers.get("X-Init-Data", ""))
            if not u:
                return fail("Откройте магазин через бота и попробуйте снова", 401)
            if admin and u["id"] != ADMIN_ID:
                return fail("Нет доступа", 403)
            try:
                return await fn(req, u)
            except (ValueError, KeyError, TypeError, AttributeError):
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
    r.headers["Access-Control-Allow-Origin"] = ORIGIN
    r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Init-Data"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    r.headers["Vary"] = "Origin"
    return r


# ---------- каталог (цены берём из data.json на GitHub, чтобы клиент не мог подменить) ----------
_cat = {"t": 0, "d": None}


async def catalog(force=False):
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


# ---------- вспомогательное ----------
def new_id():
    a = string.ascii_uppercase + string.digits
    while True:
        i = "A" + "".join(secrets.choice(a) for _ in range(5))
        if not one("SELECT 1 FROM orders WHERE id=?", (i,)):
            return i


def promo_calc(code, total):
    p = one("SELECT * FROM promos WHERE code=?", (code,))
    if not p or not p["active"]:
        return 0, "Промокод не найден"
    if p["max_uses"] and p["uses"] >= p["max_uses"]:
        return 0, "Промокод закончился"
    d = total * p["value"] // 100 if p["kind"] == "percent" else p["value"]
    return max(0, min(d, total)), None


def order_out(o):
    return {
        "id": o["id"], "user_id": o["user_id"], "username": o["username"], "name": o["name"],
        "items": json.loads(o["items"]), "total": o["total"], "discount": o["discount"],
        "promo": o["promo"], "status": o["status"], "reason": o["reason"], "comment": o["comment"],
        "created": o["created"],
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


async def set_status(oid, st):
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    if not o or st not in ("new", "processing", "done", "rejected") or o["status"] == "cancelled":
        return None
    db.execute("UPDATE orders SET status=?, updated=? WHERE id=?", (st, now(), oid))
    db.commit()
    msg = {
        "processing": f"⏳ Заказ №{oid} принят в работу.",
        "done": f"✅ Заказ №{oid} выполнен! Спасибо за покупку. Оставьте отзыв во вкладке «Заказы» в магазине.",
        "rejected": f"❌ Заказ №{oid} отклонён. Если есть вопросы, напишите менеджеру: @{MANAGER}",
    }.get(st)
    if msg:
        try:
            await bot.send_message(o["user_id"], msg)
        except Exception:
            pass
    return o


# ---------- API ----------
async def h_ping(req):
    u = check_init(req.headers.get("X-Init-Data", ""))
    return ok(auth=bool(u), admin=bool(u and u["id"] == ADMIN_ID))


@auth()
async def h_me(req, u):
    un, nm = u.get("username") or "", u.get("first_name") or ""
    db.execute("INSERT OR IGNORE INTO users(id,username,name,balance,created) VALUES(?,?,?,0,?)", (u["id"], un, nm, now()))
    db.execute("UPDATE users SET username=?, name=? WHERE id=?", (un, nm, u["id"]))
    db.commit()
    m = one("SELECT * FROM users WHERE id=?", (u["id"],))
    return ok(balance=m["balance"], created=m["created"],
              history=rows("SELECT amount,note,created FROM balance_log WHERE user_id=? ORDER BY id DESC LIMIT 50", (u["id"],)))


@auth()
async def h_orders(req, u):
    return ok(orders=[order_out(o) for o in rows("SELECT * FROM orders WHERE user_id=? ORDER BY created DESC LIMIT 100", (u["id"],))])


@auth()
async def h_order(req, u):
    b = await req.json()
    cat = await catalog()
    items, total = [], 0
    for it in (b.get("items") or [])[:30]:
        pid, qty = int(it.get("id", 0)), int(it.get("qty", 0))
        if qty < 1 or qty > 99:
            continue
        if cat is not None and pid not in cat:
            cat = await catalog(force=True) or cat
        if cat is not None:
            p = cat.get(pid)
            if not p:
                continue
            name, price = str(p["name"])[:100], int(p["price"])
        else:  # каталог недоступен: верим клиенту
            name, price = str(it.get("name", ""))[:100], int(it.get("price", 0))
        if price <= 0:
            continue
        items.append({"id": pid, "name": name, "price": price, "qty": qty})
        total += price * qty
    if not items:
        return fail("Пустой заказ или товары не найдены")
    promo = (b.get("promo") or "").strip().upper()[:30]
    disc = 0
    if promo:
        disc, err = promo_calc(promo, total)
        if err:
            return fail(err)
        db.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (promo,))
    oid, t = new_id(), now()
    db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (oid, u["id"], u.get("username") or "", u.get("first_name") or "", json.dumps(items, ensure_ascii=False),
                total - disc, disc, promo if disc else "", "new", "", "", t, t))
    db.commit()
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    asyncio.create_task(notify_admin(order_text(o, "🆕 Новый заказ"), oid, u["id"], u.get("username")))
    return ok(id=oid, total=o["total"], discount=disc)


@auth()
async def h_cancel(req, u):
    b = await req.json()
    o = one("SELECT * FROM orders WHERE id=? AND user_id=?", (str(b["id"]).upper(), u["id"]))
    if not o:
        return fail("Заказ не найден", 404)
    if o["status"] not in ("new", "processing"):
        return fail("Этот заказ уже нельзя отменить")
    reason, comment = str(b.get("reason", ""))[:60], str(b.get("comment", ""))[:300]
    if not reason:
        return fail("Укажите причину")
    db.execute("UPDATE orders SET status='cancelled', reason=?, comment=?, updated=? WHERE id=?", (reason, comment, now(), o["id"]))
    db.commit()
    asyncio.create_task(notify_admin(f"⚠️ Клиент отменил заказ №{o['id']} ({who(o)})\nПричина: {reason}" + (f"\nКомментарий: {comment}" if comment else ""),
                                     None, u["id"], u.get("username")))
    return ok()


@auth()
async def h_promo(req, u):
    b = await req.json()
    d, err = promo_calc(str(b.get("code", "")).strip().upper(), int(b.get("total", 0)))
    return fail(err) if err else ok(discount=d)


async def h_reviews(req):
    out = [{"id": r["id"], "product": r["product_id"], "name": r["name"], "rating": r["rating"], "text": r["text"],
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


@dp.message(Command("addbalance"))
async def addbalance(m):
    if m.from_user.id != ADMIN_ID:
        return
    try:
        _, uid, amt = m.text.split()
        uid, amt = int(uid), int(amt)
    except ValueError:
        return await m.answer("Формат: /addbalance ID СУММА")
    if not one("SELECT 1 FROM users WHERE id=?", (uid,)):
        return await m.answer("Пользователь не найден (он должен хотя бы раз открыть магазин)")
    db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, uid))
    db.execute("INSERT INTO balance_log(user_id,amount,note,created) VALUES(?,?,?,?)", (uid, amt, "Пополнение", now()))
    db.commit()
    await m.answer("Готово ✅")


@dp.message(F.photo, F.caption.startswith("/setlogo"))
async def setlogo(m):
    if m.from_user.id != ADMIN_ID:
        return
    open(LOGO_FILE, "w").write(m.photo[-1].file_id)
    await m.answer("Логотип сохранён ✅ Отправь /start")


@dp.callback_query(F.data.startswith("st:"))
async def cb_status(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, oid, st = c.data.split(":")
    o = await set_status(oid, st)
    if not o:
        return await c.answer("Не удалось (заказ отменён клиентом?)", show_alert=True)
    await c.answer("Готово")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await c.message.answer(f"Заказ №{oid}: {ST[st]}")


@dp.callback_query(F.data.startswith("rd:"))
async def cb_review_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    db.execute("DELETE FROM reviews WHERE id=?", (int(c.data.split(":")[1]),))
    db.commit()
    await c.answer("Отзыв удалён")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


async def main():
    app = web.Application(middlewares=[cors])
    app.add_routes([
        web.get("/api/ping", h_ping), web.get("/api/me", h_me),
        web.get("/api/orders", h_orders), web.post("/api/order", h_order), web.post("/api/cancel", h_cancel),
        web.post("/api/promo", h_promo),
        web.get("/api/reviews", h_reviews), web.post("/api/review", h_review),
        web.get("/api/admin/orders", h_a_orders), web.post("/api/admin/status", h_a_status),
        web.post("/api/admin/review_delete", h_a_review_del),
        web.get("/api/admin/promos", h_a_promos), web.post("/api/admin/promo", h_a_promo),
        web.post("/api/admin/promo_delete", h_a_promo_del),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8080).start()
    await dp.start_polling(bot)


asyncio.run(main())
import asyncio, os, json, time, hmac, hashlib, sqlite3, secrets, string
from urllib.parse import parse_qsl
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
SHOP_URL = "https://brtxv.github.io/ASTERYX-SHOP/"
ORIGIN = "https://brtxv.github.io"            # откуда разрешены запросы (мини-апп)
LOGO_FILE = "/opt/asteryx/logo_id.txt"
DB_FILE = "/opt/asteryx/shop.db"
DATA_URL = "https://api.github.com/repos/brtxv/ASTERYX-SHOP/contents/data.json"
MANAGER = "asteryx_help"
CUR = "₽"
ST = {"new": "В процессе", "processing": "В работе", "done": "Выполнено", "rejected": "Отклонён", "cancelled": "Отменён"}

GREETING = (
    "✨ Добро пожаловать в ASTERYX SHOP!\n\n"
    "Покупайте и продавайте цифровые товары безопасно.\n\n"
    "📢 Наш канал: @asteryxshop"
)

# ---------- база ----------
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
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
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, name TEXT, balance INTEGER DEFAULT 0, created INTEGER);
CREATE TABLE IF NOT EXISTS balance_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER, note TEXT, created INTEGER);
""")
db.commit()


def now():
    return int(time.time())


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
        if time.time() - int(d.get("auth_date", 0)) > 86400:
            return None
        return json.loads(d["user"])
    except Exception:
        return None


def auth(admin=False):
    def deco(fn):
        async def w(req):
            u = check_init(req.headers.get("X-Init-Data", ""))
            if not u:
                return fail("Откройте магазин через бота и попробуйте снова", 401)
            if admin and u["id"] != ADMIN_ID:
                return fail("Нет доступа", 403)
            try:
                return await fn(req, u)
            except (ValueError, KeyError, TypeError, AttributeError):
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
    r.headers["Access-Control-Allow-Origin"] = ORIGIN
    r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Init-Data"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    r.headers["Vary"] = "Origin"
    return r


# ---------- каталог (цены берём из data.json на GitHub, чтобы клиент не мог подменить) ----------
_cat = {"t": 0, "d": None}


async def catalog(force=False):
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


# ---------- вспомогательное ----------
def new_id():
    a = string.ascii_uppercase + string.digits
    while True:
        i = "A" + "".join(secrets.choice(a) for _ in range(5))
        if not one("SELECT 1 FROM orders WHERE id=?", (i,)):
            return i


def promo_calc(code, total):
    p = one("SELECT * FROM promos WHERE code=?", (code,))
    if not p or not p["active"]:
        return 0, "Промокод не найден"
    if p["max_uses"] and p["uses"] >= p["max_uses"]:
        return 0, "Промокод закончился"
    d = total * p["value"] // 100 if p["kind"] == "percent" else p["value"]
    return max(0, min(d, total)), None


def order_out(o):
    return {
        "id": o["id"], "user_id": o["user_id"], "username": o["username"], "name": o["name"],
        "items": json.loads(o["items"]), "total": o["total"], "discount": o["discount"],
        "promo": o["promo"], "status": o["status"], "reason": o["reason"], "comment": o["comment"],
        "created": o["created"],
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


async def set_status(oid, st):
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    if not o or st not in ("new", "processing", "done", "rejected") or o["status"] == "cancelled":
        return None
    db.execute("UPDATE orders SET status=?, updated=? WHERE id=?", (st, now(), oid))
    db.commit()
    msg = {
        "processing": f"⏳ Заказ №{oid} принят в работу.",
        "done": f"✅ Заказ №{oid} выполнен! Спасибо за покупку. Оставьте отзыв во вкладке «Заказы» в магазине.",
        "rejected": f"❌ Заказ №{oid} отклонён. Если есть вопросы, напишите менеджеру: @{MANAGER}",
    }.get(st)
    if msg:
        try:
            await bot.send_message(o["user_id"], msg)
        except Exception:
            pass
    return o


# ---------- API ----------
async def h_ping(req):
    u = check_init(req.headers.get("X-Init-Data", ""))
    return ok(auth=bool(u), admin=bool(u and u["id"] == ADMIN_ID))


@auth()
async def h_me(req, u):
    un, nm = u.get("username") or "", u.get("first_name") or ""
    db.execute("INSERT OR IGNORE INTO users(id,username,name,balance,created) VALUES(?,?,?,0,?)", (u["id"], un, nm, now()))
    db.execute("UPDATE users SET username=?, name=? WHERE id=?", (un, nm, u["id"]))
    db.commit()
    m = one("SELECT * FROM users WHERE id=?", (u["id"],))
    return ok(balance=m["balance"], created=m["created"],
              history=rows("SELECT amount,note,created FROM balance_log WHERE user_id=? ORDER BY id DESC LIMIT 50", (u["id"],)))


@auth()
async def h_orders(req, u):
    return ok(orders=[order_out(o) for o in rows("SELECT * FROM orders WHERE user_id=? ORDER BY created DESC LIMIT 100", (u["id"],))])


@auth()
async def h_order(req, u):
    b = await req.json()
    cat = await catalog()
    items, total = [], 0
    for it in (b.get("items") or [])[:30]:
        pid, qty = int(it.get("id", 0)), int(it.get("qty", 0))
        if qty < 1 or qty > 99:
            continue
        if cat is not None and pid not in cat:
            cat = await catalog(force=True) or cat
        if cat is not None:
            p = cat.get(pid)
            if not p:
                continue
            name, price = str(p["name"])[:100], int(p["price"])
        else:  # каталог недоступен: верим клиенту
            name, price = str(it.get("name", ""))[:100], int(it.get("price", 0))
        if price <= 0:
            continue
        items.append({"id": pid, "name": name, "price": price, "qty": qty})
        total += price * qty
    if not items:
        return fail("Пустой заказ или товары не найдены")
    promo = (b.get("promo") or "").strip().upper()[:30]
    disc = 0
    if promo:
        disc, err = promo_calc(promo, total)
        if err:
            return fail(err)
        db.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (promo,))
    oid, t = new_id(), now()
    db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (oid, u["id"], u.get("username") or "", u.get("first_name") or "", json.dumps(items, ensure_ascii=False),
                total - disc, disc, promo if disc else "", "new", "", "", t, t))
    db.commit()
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    asyncio.create_task(notify_admin(order_text(o, "🆕 Новый заказ"), oid, u["id"], u.get("username")))
    return ok(id=oid, total=o["total"], discount=disc)


@auth()
async def h_cancel(req, u):
    b = await req.json()
    o = one("SELECT * FROM orders WHERE id=? AND user_id=?", (str(b["id"]).upper(), u["id"]))
    if not o:
        return fail("Заказ не найден", 404)
    if o["status"] not in ("new", "processing"):
        return fail("Этот заказ уже нельзя отменить")
    reason, comment = str(b.get("reason", ""))[:60], str(b.get("comment", ""))[:300]
    if not reason:
        return fail("Укажите причину")
    db.execute("UPDATE orders SET status='cancelled', reason=?, comment=?, updated=? WHERE id=?", (reason, comment, now(), o["id"]))
    db.commit()
    asyncio.create_task(notify_admin(f"⚠️ Клиент отменил заказ №{o['id']} ({who(o)})\nПричина: {reason}" + (f"\nКомментарий: {comment}" if comment else ""),
                                     None, u["id"], u.get("username")))
    return ok()


@auth()
async def h_promo(req, u):
    b = await req.json()
    d, err = promo_calc(str(b.get("code", "")).strip().upper(), int(b.get("total", 0)))
    return fail(err) if err else ok(discount=d)


async def h_reviews(req):
    out = [{"id": r["id"], "product": r["product_id"], "name": r["name"], "rating": r["rating"], "text": r["text"],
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
    out = [{"id": r["id"], "seller": r["seller"], "name": r["name"], "rating": r["rating"], "text": r["text"],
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
    cat = await catalog() or {}
    sellers = {str(cat[i["id"]].get("seller") or "").lower() for i in json.loads(o["items"]) if i["id"] in cat}
    if not seller or seller not in sellers:
        return fail("В этом заказе нет товаров этого продавца")
    if not 1 <= rating <= 5:
        return fail("Оценка от 1 до 5")
    try:
        cur = db.execute("INSERT INTO seller_reviews(order_id,seller,user_id,name,rating,text,created) VALUES(?,?,?,?,?,?,?)",
                         (oid, seller, u["id"], u.get("first_name") or "Клиент", rating, text, now()))
        db.commit()
    except sqlite3.IntegrityError:
        return fail("Вы уже оценили этого продавца по этому заказу")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑 Удалить", callback_data=f"sd:{cur.lastrowid}")]])
    try:
        await bot.send_message(ADMIN_ID, f"⭐ Оценка продавца @{seller}: {rating}/5 от {u.get('first_name', '')} (заказ №{oid})\n{text}", reply_markup=kb)
    except Exception:
        pass
    return ok()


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


@dp.message(Command("addbalance"))
async def addbalance(m):
    if m.from_user.id != ADMIN_ID:
        return
    try:
        _, uid, amt = m.text.split()
        uid, amt = int(uid), int(amt)
    except ValueError:
        return await m.answer("Формат: /addbalance ID СУММА")
    if not one("SELECT 1 FROM users WHERE id=?", (uid,)):
        return await m.answer("Пользователь не найден (он должен хотя бы раз открыть магазин)")
    db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, uid))
    db.execute("INSERT INTO balance_log(user_id,amount,note,created) VALUES(?,?,?,?)", (uid, amt, "Пополнение", now()))
    db.commit()
    await m.answer("Готово ✅")


@dp.message(F.photo, F.caption.startswith("/setlogo"))
async def setlogo(m):
    if m.from_user.id != ADMIN_ID:
        return
    open(LOGO_FILE, "w").write(m.photo[-1].file_id)
    await m.answer("Логотип сохранён ✅ Отправь /start")


@dp.callback_query(F.data.startswith("st:"))
async def cb_status(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, oid, st = c.data.split(":")
    o = await set_status(oid, st)
    if not o:
        return await c.answer("Не удалось (заказ отменён клиентом?)", show_alert=True)
    await c.answer("Готово")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await c.message.answer(f"Заказ №{oid}: {ST[st]}")


@dp.callback_query(F.data.startswith("rd:"))
async def cb_review_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    db.execute("DELETE FROM reviews WHERE id=?", (int(c.data.split(":")[1]),))
    db.commit()
    await c.answer("Отзыв удалён")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("sd:"))
async def cb_sreview_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    db.execute("DELETE FROM seller_reviews WHERE id=?", (int(c.data.split(":")[1]),))
    db.commit()
    await c.answer("Удалено")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


async def main():
    app = web.Application(middlewares=[cors])
    app.add_routes([
        web.get("/api/ping", h_ping), web.get("/api/me", h_me),
        web.get("/api/orders", h_orders), web.post("/api/order", h_order), web.post("/api/cancel", h_cancel),
        web.post("/api/promo", h_promo),
        web.get("/api/reviews", h_reviews), web.post("/api/review", h_review),
        web.get("/api/seller_reviews", h_sreviews), web.post("/api/seller_review", h_sreview),
        web.get("/api/admin/orders", h_a_orders), web.post("/api/admin/status", h_a_status),
        web.post("/api/admin/review_delete", h_a_review_del),
        web.get("/api/admin/promos", h_a_promos), web.post("/api/admin/promo", h_a_promo),
        web.post("/api/admin/promo_delete", h_a_promo_del),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8080).start()
    await dp.start_polling(bot)


asyncio.run(main())
import asyncio, os, json, time, hmac, hashlib, sqlite3, secrets, string
from urllib.parse import parse_qsl
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
SHOP_URL = "https://brtxv.github.io/ASTERYX-SHOP/"
ORIGIN = "https://brtxv.github.io"            # откуда разрешены запросы (мини-апп)
LOGO_FILE = "/opt/asteryx/logo_id.txt"
DB_FILE = "/opt/asteryx/shop.db"
DATA_URL = "https://api.github.com/repos/brtxv/ASTERYX-SHOP/contents/data.json"
MANAGER = "asteryx_help"
CUR = "₽"
ST = {"new": "В процессе", "processing": "В работе", "done": "Выполнено", "rejected": "Отклонён", "cancelled": "Отменён"}

GREETING = (
    "✨ Добро пожаловать в ASTERYX SHOP!\n\n"
    "Покупайте и продавайте цифровые товары безопасно.\n\n"
    "📢 Наш канал: @asteryxshop"
)

# ---------- база ----------
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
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


def now():
    return int(time.time())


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
        if time.time() - int(d.get("auth_date", 0)) > 86400:
            return None
        return json.loads(d["user"])
    except Exception:
        return None


def auth(admin=False):
    def deco(fn):
        async def w(req):
            u = check_init(req.headers.get("X-Init-Data", ""))
            if not u:
                return fail("Откройте магазин через бота и попробуйте снова", 401)
            if admin and u["id"] != ADMIN_ID:
                return fail("Нет доступа", 403)
            try:
                return await fn(req, u)
            except (ValueError, KeyError, TypeError, AttributeError):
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
    r.headers["Access-Control-Allow-Origin"] = ORIGIN
    r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Init-Data"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    r.headers["Vary"] = "Origin"
    return r


# ---------- каталог (цены берём из data.json на GitHub, чтобы клиент не мог подменить) ----------
_cat = {"t": 0, "d": None}


async def catalog(force=False):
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


# ---------- вспомогательное ----------
def new_id():
    a = string.ascii_uppercase + string.digits
    while True:
        i = "A" + "".join(secrets.choice(a) for _ in range(5))
        if not one("SELECT 1 FROM orders WHERE id=?", (i,)):
            return i


def promo_calc(code, total):
    p = one("SELECT * FROM promos WHERE code=?", (code,))
    if not p or not p["active"]:
        return 0, "Промокод не найден"
    if p["max_uses"] and p["uses"] >= p["max_uses"]:
        return 0, "Промокод закончился"
    d = total * p["value"] // 100 if p["kind"] == "percent" else p["value"]
    return max(0, min(d, total)), None


def order_out(o):
    return {
        "id": o["id"], "user_id": o["user_id"], "username": o["username"], "name": o["name"],
        "items": json.loads(o["items"]), "total": o["total"], "discount": o["discount"],
        "promo": o["promo"], "status": o["status"], "reason": o["reason"], "comment": o["comment"],
        "created": o["created"],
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


async def set_status(oid, st):
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    if not o or st not in ("new", "processing", "done", "rejected") or o["status"] == "cancelled":
        return None
    db.execute("UPDATE orders SET status=?, updated=? WHERE id=?", (st, now(), oid))
    db.commit()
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
async def h_ping(req):
    u = check_init(req.headers.get("X-Init-Data", ""))
    return ok(auth=bool(u), admin=bool(u and u["id"] == ADMIN_ID))


@auth()
async def h_me(req, u):
    un, nm = u.get("username") or "", u.get("first_name") or ""
    new = db.execute("INSERT OR IGNORE INTO users(id,username,name,balance,created) VALUES(?,?,?,0,?)", (u["id"], un, nm, now())).rowcount
    if new:
        push(u["id"], "👋 Добро пожаловать в ASTERYX SHOP! Здесь вы увидите статусы заказов. Вопросы можно задать в чате «Поддержка».")
    db.execute("UPDATE users SET username=?, name=? WHERE id=?", (un, nm, u["id"]))
    db.commit()
    m = one("SELECT * FROM users WHERE id=?", (u["id"],))
    return ok(balance=m["balance"], created=m["created"],
              history=rows("SELECT amount,note,created FROM balance_log WHERE user_id=? ORDER BY id DESC LIMIT 50", (u["id"],)))


def can_access(uid, th):
    if th in (f"support:{uid}", f"notify:{uid}"):
        return True
    p = th.split(":")
    return len(p) == 3 and p[0] == "dm" and str(uid) in p[1:]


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


@auth()
async def h_chats(req, u):
    uid = u["id"]
    ths = [f"support:{uid}", f"notify:{uid}"] + [r["thread"] for r in rows(
        "SELECT DISTINCT thread FROM messages WHERE thread LIKE ? OR thread LIKE ?", (f"dm:{uid}:%", f"dm:%:{uid}"))]
    out = []
    for th in ths:
        last = one("SELECT text FROM messages WHERE thread=? ORDER BY id DESC LIMIT 1", (th,))
        rd = one("SELECT last_id FROM chat_reads WHERE user_id=? AND thread=?", (uid, th))
        un = one("SELECT COUNT(*) c FROM messages WHERE thread=? AND id>? AND sender_id!=?", (th, rd["last_id"] if rd else 0, uid))["c"]
        if th.startswith("dm:"):
            a, b = th.split(":")[1:]
            o = one("SELECT name,username FROM users WHERE id=?", (int(b) if int(a) == uid else int(a),)) or {}
            title = "💬 " + (o.get("name") or "Пользователь") + (f" (@{o['username']})" if o.get("username") else "")
        else:
            title = "🛟 Поддержка" if th.startswith("support") else "🔔 Уведомления"
        out.append({"id": th, "title": title, "last": (last or {}).get("text", "")[:60], "unread": un, "readonly": th.startswith("notify")})
    return ok(chats=out)


@auth()
async def h_chat(req, u):
    th = req.query.get("thread", "")
    if not can_access(u["id"], th):
        return fail("Нет доступа", 403)
    ms = rows("SELECT id,sender_id,name,text,created FROM messages WHERE thread=? ORDER BY id DESC LIMIT 100", (th,))[::-1]
    if ms:
        db.execute("INSERT INTO chat_reads(user_id,thread,last_id) VALUES(?,?,?) ON CONFLICT(user_id,thread) DO UPDATE SET last_id=excluded.last_id",
                   (u["id"], th, ms[-1]["id"]))
        db.commit()
    return ok(messages=[{**m, "mine": m["sender_id"] == u["id"]} for m in ms])


@auth()
async def h_chat_send(req, u):
    b = await req.json()
    th, text = str(b["thread"]), str(b["text"]).strip()[:1000]
    if not text or th.startswith("notify") or not can_access(u["id"], th):
        return fail("Нельзя отправить")
    name = u.get("first_name") or "Клиент"
    add_msg(th, u["id"], name, text)
    if th.startswith("support:"):
        asyncio.create_task(tell(ADMIN_ID, f"🛟 Поддержка · {name} (@{u.get('username') or '-'}) [uid:{u['id']}]\n{text}\n\nОтветьте реплаем на это сообщение."))
    else:
        a, c = th.split(":")[1:]
        asyncio.create_task(tell(int(c) if int(a) == u["id"] else int(a), f"💬 Новое сообщение от {name} в чате магазина"))
    return ok()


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
    items, total = [], 0
    for it in (b.get("items") or [])[:30]:
        pid, qty = int(it.get("id", 0)), int(it.get("qty", 0))
        if qty < 1 or qty > 99:
            continue
        if cat is not None and pid not in cat:
            cat = await catalog(force=True) or cat
        if cat is not None:
            p = cat.get(pid)
            if not p:
                continue
            name, price = str(p["name"])[:100], int(p["price"])
        else:  # каталог недоступен: верим клиенту
            name, price = str(it.get("name", ""))[:100], int(it.get("price", 0))
        if price <= 0:
            continue
        items.append({"id": pid, "name": name, "price": price, "qty": qty})
        total += price * qty
    if not items:
        return fail("Пустой заказ или товары не найдены")
    promo = (b.get("promo") or "").strip().upper()[:30]
    disc = 0
    if promo:
        disc, err = promo_calc(promo, total)
        if err:
            return fail(err)
        db.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (promo,))
    oid, t = new_id(), now()
    db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (oid, u["id"], u.get("username") or "", u.get("first_name") or "", json.dumps(items, ensure_ascii=False),
                total - disc, disc, promo if disc else "", "new", "", "", t, t))
    db.commit()
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    push(u["id"], f"🆕 Заказ №{oid} оформлен на {o['total']} {CUR}. Мы сообщим о статусе здесь.")
    asyncio.create_task(notify_admin(order_text(o, "🆕 Новый заказ"), oid, u["id"], u.get("username")))
    return ok(id=oid, total=o["total"], discount=disc)


@auth()
async def h_cancel(req, u):
    b = await req.json()
    o = one("SELECT * FROM orders WHERE id=? AND user_id=?", (str(b["id"]).upper(), u["id"]))
    if not o:
        return fail("Заказ не найден", 404)
    if o["status"] not in ("new", "processing"):
        return fail("Этот заказ уже нельзя отменить")
    reason, comment = str(b.get("reason", ""))[:60], str(b.get("comment", ""))[:300]
    if not reason:
        return fail("Укажите причину")
    db.execute("UPDATE orders SET status='cancelled', reason=?, comment=?, updated=? WHERE id=?", (reason, comment, now(), o["id"]))
    db.commit()
    asyncio.create_task(notify_admin(f"⚠️ Клиент отменил заказ №{o['id']} ({who(o)})\nПричина: {reason}" + (f"\nКомментарий: {comment}" if comment else ""),
                                     None, u["id"], u.get("username")))
    return ok()


@auth()
async def h_promo(req, u):
    b = await req.json()
    d, err = promo_calc(str(b.get("code", "")).strip().upper(), int(b.get("total", 0)))
    return fail(err) if err else ok(discount=d)


async def h_reviews(req):
    out = [{"id": r["id"], "product": r["product_id"], "name": r["name"], "rating": r["rating"], "text": r["text"],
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
    out = [{"id": r["id"], "seller": r["seller"], "name": r["name"], "rating": r["rating"], "text": r["text"],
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
    cat = await catalog() or {}
    sellers = {str(cat[i["id"]].get("seller") or "").lower() for i in json.loads(o["items"]) if i["id"] in cat}
    if not seller or seller not in sellers:
        return fail("В этом заказе нет товаров этого продавца")
    if not 1 <= rating <= 5:
        return fail("Оценка от 1 до 5")
    try:
        cur = db.execute("INSERT INTO seller_reviews(order_id,seller,user_id,name,rating,text,created) VALUES(?,?,?,?,?,?,?)",
                         (oid, seller, u["id"], u.get("first_name") or "Клиент", rating, text, now()))
        db.commit()
    except sqlite3.IntegrityError:
        return fail("Вы уже оценили этого продавца по этому заказу")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗑 Удалить", callback_data=f"sd:{cur.lastrowid}")]])
    try:
        await bot.send_message(ADMIN_ID, f"⭐ Оценка продавца @{seller}: {rating}/5 от {u.get('first_name', '')} (заказ №{oid})\n{text}", reply_markup=kb)
    except Exception:
        pass
    return ok()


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


@dp.message(Command("addbalance"))
async def addbalance(m):
    if m.from_user.id != ADMIN_ID:
        return
    try:
        _, uid, amt = m.text.split()
        uid, amt = int(uid), int(amt)
    except ValueError:
        return await m.answer("Формат: /addbalance ID СУММА")
    if not one("SELECT 1 FROM users WHERE id=?", (uid,)):
        return await m.answer("Пользователь не найден (он должен хотя бы раз открыть магазин)")
    db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, uid))
    db.execute("INSERT INTO balance_log(user_id,amount,note,created) VALUES(?,?,?,?)", (uid, amt, "Пополнение", now()))
    db.commit()
    await m.answer("Готово ✅")


@dp.message(F.photo, F.caption.startswith("/setlogo"))
async def setlogo(m):
    if m.from_user.id != ADMIN_ID:
        return
    open(LOGO_FILE, "w").write(m.photo[-1].file_id)
    await m.answer("Логотип сохранён ✅ Отправь /start")


@dp.callback_query(F.data.startswith("st:"))
async def cb_status(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, oid, st = c.data.split(":")
    o = await set_status(oid, st)
    if not o:
        return await c.answer("Не удалось (заказ отменён клиентом?)", show_alert=True)
    await c.answer("Готово")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await c.message.answer(f"Заказ №{oid}: {ST[st]}")


@dp.callback_query(F.data.startswith("rd:"))
async def cb_review_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    db.execute("DELETE FROM reviews WHERE id=?", (int(c.data.split(":")[1]),))
    db.commit()
    await c.answer("Отзыв удалён")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("sd:"))
async def cb_sreview_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    db.execute("DELETE FROM seller_reviews WHERE id=?", (int(c.data.split(":")[1]),))
    db.commit()
    await c.answer("Удалено")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@dp.message(F.reply_to_message, F.text)
async def admin_reply(m):
    if m.from_user.id != ADMIN_ID:
        return
    import re
    t = re.search(r"\[uid:(\d+)\]", m.reply_to_message.text or "")
    if not t:
        return
    uid = int(t.group(1))
    add_msg(f"support:{uid}", ADMIN_ID, "Поддержка", m.text)
    await tell(uid, "🛟 Поддержка ответила вам в чате магазина")
    await m.answer("Отправлено ✅")


async def main():
    app = web.Application(middlewares=[cors])
    app.add_routes([
        web.get("/api/ping", h_ping),
        web.get("/api/chats", h_chats), web.get("/api/chat", h_chat), web.post("/api/chat/send", h_chat_send), web.post("/api/chat/open", h_chat_open), web.get("/api/me", h_me),
        web.get("/api/orders", h_orders), web.post("/api/order", h_order), web.post("/api/cancel", h_cancel),
        web.post("/api/promo", h_promo),
        web.get("/api/reviews", h_reviews), web.post("/api/review", h_review),
        web.get("/api/seller_reviews", h_sreviews), web.post("/api/seller_review", h_sreview),
        web.get("/api/admin/orders", h_a_orders), web.post("/api/admin/status", h_a_status),
        web.post("/api/admin/review_delete", h_a_review_del),
        web.get("/api/admin/promos", h_a_promos), web.post("/api/admin/promo", h_a_promo),
        web.post("/api/admin/promo_delete", h_a_promo_del),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8080).start()
    await dp.start_polling(bot)


asyncio.run(main())
import asyncio, os, json, time, hmac, hashlib, sqlite3, secrets, string
from urllib.parse import parse_qsl
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
SHOP_URL = "https://brtxv.github.io/ASTERYX-SHOP/"
ORIGIN = "https://brtxv.github.io"            # откуда разрешены запросы (мини-апп)
LOGO_FILE = "/opt/asteryx/logo_id.txt"
DB_FILE = "/opt/asteryx/shop.db"
DATA_URL = "https://api.github.com/repos/brtxv/ASTERYX-SHOP/contents/data.json"
MANAGER = "asteryx_help"
CUR = "₽"
ST = {"new": "В процессе", "processing": "В работе", "done": "Выполнено", "rejected": "Отклонён", "cancelled": "Отменён", "delivered": "Ждёт подтверждения", "problem": "Проблема"}

GREETING = (
    "✨ Добро пожаловать в ASTERYX SHOP!\n\n"
    "Покупайте и продавайте цифровые товары безопасно.\n\n"
    "📢 Наш канал: @asteryxshop"
)

# ---------- база ----------
db = sqlite3.connect(DB_FILE, check_same_thread=False)
db.row_factory = sqlite3.Row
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


def now():
    return int(time.time())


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
        if time.time() - int(d.get("auth_date", 0)) > 86400:
            return None
        return json.loads(d["user"])
    except Exception:
        return None


def auth(admin=False):
    def deco(fn):
        async def w(req):
            u = check_init(req.headers.get("X-Init-Data", ""))
            if not u:
                return fail("Откройте магазин через бота и попробуйте снова", 401)
            if admin and u["id"] != ADMIN_ID:
                return fail("Нет доступа", 403)
            try:
                return await fn(req, u)
            except (ValueError, KeyError, TypeError, AttributeError):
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
    r.headers["Access-Control-Allow-Origin"] = ORIGIN
    r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Init-Data"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    r.headers["Vary"] = "Origin"
    return r


# ---------- каталог (цены берём из data.json на GitHub, чтобы клиент не мог подменить) ----------
_cat = {"t": 0, "d": None}


async def catalog(force=False):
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


# ---------- вспомогательное ----------
def new_id():
    a = string.ascii_uppercase + string.digits
    while True:
        i = "A" + "".join(secrets.choice(a) for _ in range(5))
        if not one("SELECT 1 FROM orders WHERE id=?", (i,)):
            return i


def promo_calc(code, total):
    p = one("SELECT * FROM promos WHERE code=?", (code,))
    if not p or not p["active"]:
        return 0, "Промокод не найден"
    if p["max_uses"] and p["uses"] >= p["max_uses"]:
        return 0, "Промокод закончился"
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


async def set_status(oid, st):
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    if not o or st not in ("new", "processing", "done", "rejected") or o["status"] == "cancelled":
        return None
    db.execute("UPDATE orders SET status=?, updated=? WHERE id=?", (st, now(), oid))
    db.commit()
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
async def h_ping(req):
    u = check_init(req.headers.get("X-Init-Data", ""))
    return ok(auth=bool(u), admin=bool(u and u["id"] == ADMIN_ID))


@auth()
async def h_me(req, u):
    un, nm = u.get("username") or "", u.get("first_name") or ""
    new = db.execute("INSERT OR IGNORE INTO users(id,username,name,balance,created) VALUES(?,?,?,0,?)", (u["id"], un, nm, now())).rowcount
    if new:
        push(u["id"], "👋 Добро пожаловать в ASTERYX SHOP! Здесь вы увидите статусы заказов. Вопросы можно задать в чате «Поддержка».")
    db.execute("UPDATE users SET username=?, name=? WHERE id=?", (un, nm, u["id"]))
    db.commit()
    m = one("SELECT * FROM users WHERE id=?", (u["id"],))
    return ok(balance=m["balance"], created=m["created"],
              history=rows("SELECT amount,note,created FROM balance_log WHERE user_id=? ORDER BY id DESC LIMIT 50", (u["id"],)))


def can_access(uid, th):
    if th in (f"support:{uid}", f"notify:{uid}"):
        return True
    if th.startswith("order:"):  # чат заказа: покупатель, продавец и админ
        o = one("SELECT * FROM orders WHERE id=?", (th[6:],))
        return bool(o and o["seller"] and (uid in (o["user_id"], ADMIN_ID) or uid == seller_uid(o)))
    p = th.split(":")
    return len(p) == 3 and p[0] == "dm" and str(uid) in p[1:]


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


@auth()
async def h_chats(req, u):
    uid = u["id"]
    ths = [f"support:{uid}", f"notify:{uid}"] + [r["thread"] for r in rows(
        "SELECT DISTINCT thread FROM messages WHERE thread LIKE ? OR thread LIKE ?", (f"dm:{uid}:%", f"dm:%:{uid}"))]
    nick = (u.get("username") or "").lower()
    ths += ["order:" + r["id"] for r in rows(
        "SELECT id FROM orders WHERE seller!='' AND (user_id=? OR (?!='' AND seller=?)) ORDER BY created DESC", (uid, nick, nick))]
    out = []
    for th in ths:
        last = one("SELECT text FROM messages WHERE thread=? ORDER BY id DESC LIMIT 1", (th,))
        rd = one("SELECT last_id FROM chat_reads WHERE user_id=? AND thread=?", (uid, th))
        un = one("SELECT COUNT(*) c FROM messages WHERE thread=? AND id>? AND sender_id!=?", (th, rd["last_id"] if rd else 0, uid))["c"]
        if th.startswith("dm:"):
            a, b = th.split(":")[1:]
            o = one("SELECT name,username FROM users WHERE id=?", (int(b) if int(a) == uid else int(a),)) or {}
            title = "💬 " + (o.get("name") or "Пользователь") + (f" (@{o['username']})" if o.get("username") else "")
        elif th.startswith("order:"):
            title = "📦 Заказ №" + th[6:]
        else:
            title = "🛟 Поддержка" if th.startswith("support") else "🔔 Уведомления"
        out.append({"id": th, "title": title, "last": (last or {}).get("text", "")[:60], "unread": un, "readonly": th.startswith("notify")})
    return ok(chats=out)


@auth()
async def h_chat(req, u):
    th = req.query.get("thread", "")
    if not can_access(u["id"], th):
        return fail("Нет доступа", 403)
    ms = rows("SELECT id,sender_id,name,text,created FROM messages WHERE thread=? ORDER BY id DESC LIMIT 100", (th,))[::-1]
    if ms:
        db.execute("INSERT INTO chat_reads(user_id,thread,last_id) VALUES(?,?,?) ON CONFLICT(user_id,thread) DO UPDATE SET last_id=excluded.last_id",
                   (u["id"], th, ms[-1]["id"]))
        db.commit()
    return ok(messages=[{**m, "mine": m["sender_id"] == u["id"]} for m in ms])


@auth()
async def h_chat_send(req, u):
    b = await req.json()
    th, text = str(b["thread"]), str(b["text"]).strip()[:1000]
    if not text or th.startswith("notify") or not can_access(u["id"], th):
        return fail("Нельзя отправить")
    name = u.get("first_name") or "Клиент"
    add_msg(th, u["id"], name, text)
    if th.startswith("support:"):
        asyncio.create_task(tell(ADMIN_ID, f"🛟 Поддержка · {name} (@{u.get('username') or '-'}) [uid:{u['id']}]\n{text}\n\nОтветьте реплаем на это сообщение."))
    elif th.startswith("order:"):
        o = one("SELECT * FROM orders WHERE id=?", (th[6:],))
        other = seller_uid(o) if u["id"] == o["user_id"] else o["user_id"]
        if other:
            asyncio.create_task(tell(other, f"💬 Новое сообщение по заказу №{o['id']} от {name}"))
    else:
        a, c = th.split(":")[1:]
        asyncio.create_task(tell(int(c) if int(a) == u["id"] else int(a), f"💬 Новое сообщение от {name} в чате магазина"))
    return ok()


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
    items, total, sellers = [], 0, set()
    for it in (b.get("items") or [])[:30]:
        pid, qty = int(it.get("id", 0)), int(it.get("qty", 0))
        if qty < 1 or qty > 99:
            continue
        if cat is not None and pid not in cat:
            cat = await catalog(force=True) or cat
        if cat is not None:
            p = cat.get(pid)
            if not p:
                continue
            name, price = str(p["name"])[:100], int(p["price"])
            sl = str(p.get("seller") or "").lower()
        else:  # каталог недоступен: верим клиенту
            name, price = str(it.get("name", ""))[:100], int(it.get("price", 0))
            sl = ""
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
    promo = (b.get("promo") or "").strip().upper()[:30]
    disc = 0
    if promo:
        disc, err = promo_calc(promo, total)
        if err:
            return fail(err)
        db.execute("UPDATE promos SET uses=uses+1 WHERE code=?", (promo,))
    oid, t = new_id(), now()
    db.execute("INSERT INTO orders(id,user_id,username,name,items,total,discount,promo,status,reason,comment,created,updated,seller) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (oid, u["id"], u.get("username") or "", u.get("first_name") or "", json.dumps(items, ensure_ascii=False),
                total - disc, disc, promo if disc else "", "new", "", "", t, t, seller))
    db.commit()
    o = one("SELECT * FROM orders WHERE id=?", (oid,))
    push(u["id"], f"🆕 Заказ №{oid} оформлен на {o['total']} {CUR}. Мы сообщим о статусе здесь.")
    asyncio.create_task(notify_admin(order_text(o, "🆕 Новый заказ"), oid, u["id"], u.get("username")))
    if seller:
        sys_msg(oid, f"🆕 Заказ №{oid} на {o['total']} {CUR}. Продавец, возьмите его в работу в разделе «Заказы».")
        sid = seller_uid(o)
        if sid:
            push(sid, f"🆕 Новый заказ №{oid} на {o['total']} {CUR}. Откройте «Заказы», чтобы взять его в работу.")
            asyncio.create_task(tell(sid, f"🆕 Новый заказ №{oid} на {o['total']} {CUR}. Откройте магазин → «Заказы»."))
    return ok(id=oid, total=o["total"], discount=disc)


@auth()
async def h_cancel(req, u):
    b = await req.json()
    o = one("SELECT * FROM orders WHERE id=? AND user_id=?", (str(b["id"]).upper(), u["id"]))
    if not o:
        return fail("Заказ не найден", 404)
    if o["status"] not in ("new", "processing"):
        return fail("Этот заказ уже нельзя отменить")
    reason, comment = str(b.get("reason", ""))[:60], str(b.get("comment", ""))[:300]
    if not reason:
        return fail("Укажите причину")
    db.execute("UPDATE orders SET status='cancelled', reason=?, comment=?, updated=? WHERE id=?", (reason, comment, now(), o["id"]))
    db.commit()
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
    d, err = promo_calc(str(b.get("code", "")).strip().upper(), int(b.get("total", 0)))
    return fail(err) if err else ok(discount=d)


async def h_reviews(req):
    out = [{"id": r["id"], "product": r["product_id"], "name": r["name"], "rating": r["rating"], "text": r["text"],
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
    out = [{"id": r["id"], "seller": r["seller"], "name": r["name"], "rating": r["rating"], "text": r["text"],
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
    cat = await catalog() or {}
    sellers = {str(cat[i["id"]].get("seller") or "").lower() for i in json.loads(o["items"]) if i["id"] in cat}
    if not seller or seller not in sellers:
        return fail("В этом заказе нет товаров этого продавца")
    if not 1 <= rating <= 5:
        return fail("Оценка от 1 до 5")
    try:
        cur = db.execute("INSERT INTO seller_reviews(order_id,seller,user_id,name,rating,text,created) VALUES(?,?,?,?,?,?,?)",
                         (oid, seller, u["id"], u.get("first_name") or "Клиент", rating, text, now()))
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
    if role == "seller" and (o["seller"] != (u.get("username") or "").lower() or o["user_id"] == u["id"]):
        return None, fail("Это не ваш заказ", 403)
    if role == "buyer" and o["user_id"] != u["id"]:
        return None, fail("Это не ваш заказ", 403)
    return o, None


@auth()
async def h_s_orders(req, u):  # заказы, где текущий пользователь — продавец
    nick = (u.get("username") or "").lower()
    if not nick:
        return ok(orders=[])
    return ok(orders=[order_out(o) for o in rows("SELECT * FROM orders WHERE seller=? ORDER BY created DESC LIMIT 100", (nick,))])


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
    sup = f"support:{u['id']}"
    add_msg(sup, u["id"], name, f"⚠️ Сообщаю о проблеме по заказу №{o['id']} (продавец @{o['seller']})")
    add_msg(sup, 0, "Поддержка", "Мы получили обращение. Опишите, пожалуйста, что случилось — поддержка ответит здесь.")
    sys_msg(o["id"], "⚠️ Покупатель сообщил о проблеме. Заказ передан в поддержку.")
    sid = seller_uid(o)
    if sid:
        asyncio.create_task(tell(sid, f"⚠️ По заказу №{o['id']} покупатель сообщил о проблеме. Им занимается поддержка."))
    asyncio.create_task(notify_admin(
        f"⚠️ ПРОБЛЕМА по заказу №{o['id']} · {o['total']} {CUR}\nПокупатель: {name} (@{u.get('username') or '-'}) [uid:{u['id']}]\n"
        f"Продавец: @{o['seller']}\n\nОтветьте реплаем на это сообщение — ответ придёт покупателю в чат поддержки.",
        o["id"], u["id"], u.get("username")))
    return ok(thread=sup)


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


@dp.message(Command("addbalance"))
async def addbalance(m):
    if m.from_user.id != ADMIN_ID:
        return
    try:
        _, uid, amt = m.text.split()
        uid, amt = int(uid), int(amt)
    except ValueError:
        return await m.answer("Формат: /addbalance ID СУММА")
    if not one("SELECT 1 FROM users WHERE id=?", (uid,)):
        return await m.answer("Пользователь не найден (он должен хотя бы раз открыть магазин)")
    db.execute("UPDATE users SET balance=balance+? WHERE id=?", (amt, uid))
    db.execute("INSERT INTO balance_log(user_id,amount,note,created) VALUES(?,?,?,?)", (uid, amt, "Пополнение", now()))
    db.commit()
    await m.answer("Готово ✅")


@dp.message(F.photo, F.caption.startswith("/setlogo"))
async def setlogo(m):
    if m.from_user.id != ADMIN_ID:
        return
    open(LOGO_FILE, "w").write(m.photo[-1].file_id)
    await m.answer("Логотип сохранён ✅ Отправь /start")


@dp.callback_query(F.data.startswith("st:"))
async def cb_status(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    _, oid, st = c.data.split(":")
    o = await set_status(oid, st)
    if not o:
        return await c.answer("Не удалось (заказ отменён клиентом?)", show_alert=True)
    await c.answer("Готово")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await c.message.answer(f"Заказ №{oid}: {ST[st]}")


@dp.callback_query(F.data.startswith("rd:"))
async def cb_review_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    db.execute("DELETE FROM reviews WHERE id=?", (int(c.data.split(":")[1]),))
    db.commit()
    await c.answer("Отзыв удалён")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@dp.callback_query(F.data.startswith("sd:"))
async def cb_sreview_del(c):
    if c.from_user.id != ADMIN_ID:
        return await c.answer("Нет доступа", show_alert=True)
    db.execute("DELETE FROM seller_reviews WHERE id=?", (int(c.data.split(":")[1]),))
    db.commit()
    await c.answer("Удалено")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@dp.message(F.reply_to_message, F.text)
async def admin_reply(m):
    if m.from_user.id != ADMIN_ID:
        return
    import re
    t = re.search(r"\[uid:(\d+)\]", m.reply_to_message.text or "")
    if not t:
        return
    uid = int(t.group(1))
    add_msg(f"support:{uid}", ADMIN_ID, "Поддержка", m.text)
    await tell(uid, "🛟 Поддержка ответила вам в чате магазина")
    await m.answer("Отправлено ✅")


async def main():
    app = web.Application(middlewares=[cors])
    app.add_routes([
        web.get("/api/ping", h_ping),
        web.get("/api/chats", h_chats), web.get("/api/chat", h_chat), web.post("/api/chat/send", h_chat_send), web.post("/api/chat/open", h_chat_open), web.get("/api/me", h_me),
        web.get("/api/orders", h_orders), web.post("/api/order", h_order), web.post("/api/cancel", h_cancel),
        web.post("/api/promo", h_promo),
        web.get("/api/seller/orders", h_s_orders), web.post("/api/seller/take", h_s_take), web.post("/api/seller/done", h_s_done),
        web.post("/api/confirm", h_confirm), web.post("/api/problem", h_problem),
        web.get("/api/reviews", h_reviews), web.post("/api/review", h_review),
        web.get("/api/seller_reviews", h_sreviews), web.post("/api/seller_review", h_sreview),
        web.get("/api/admin/orders", h_a_orders), web.post("/api/admin/status", h_a_status),
        web.post("/api/admin/review_delete", h_a_review_del),
        web.get("/api/admin/promos", h_a_promos), web.post("/api/admin/promo", h_a_promo),
        web.post("/api/admin/promo_delete", h_a_promo_del),
    ])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8080).start()
    await dp.start_polling(bot)


asyncio.run(main())
