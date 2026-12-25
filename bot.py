# -*- coding: utf-8 -*-
"""Telegram-бот для заказов. Нужен только Python 3.8+, библиотеки не нужны.
Запуск: python bot.py  (при первом запуске спросит токен от @BotFather)"""
import html
import http.client
import json
import os
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# ===================== НАСТРОЙКИ =====================
ADMIN_USERNAME = "avlvdeni"   # кому приходят заказы (без @)
# Кто может подключить бота к группе (без @). Другим нельзя: в заказах есть контакты.
GROUP_OWNERS = ["avlvdeni", "Claower"]
CURRENCY = "₪"

# Код товара (слева) должен быть уникальным. Не меняйте его у старых товаров.
CATALOG = {
    "monster": ("🟢 Monster", 14, {
        "m1": "Monster Original",
        "m2": "Monster Ultra White",
        "m3": "Monster Mango Loco",
        "m4": "Monster Pipeline Punch",
        "m5": "Monster Ultra Paradise",
        "m6": "Monster Ultra Rosa",
        "m7": "Monster Ultra Fiesta",
        "m8": "Monster Ultra Watermelon",
        "m9": "Monster Full Throttle Zero Sugar",
    }),
    "xl": ("🔵 XL Energy", 6, {
        "x1": "XL Energy Drink 250 мл",
    }),
    "cola": ("🔴 Кола", 3, {
        "c1": "Coca-Cola",
        "c2": "Coca-Cola Zero",
    }),
}

# Сколько штук есть. 0 - товар скрыт. Если товара тут нет - без ограничений.
# Бот сам вычитает заказанное и возвращает при отмене.
# Привезли новые - впиши новое число и перезапусти бота.
STOCK = {
    "m1": 0, "m2": 0, "m3": 0, "m4": 0, "m5": 0, "m6": 0, "m7": 0, "m8": 0,
    "c1": 0,
}
# =====================================================

HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, "token.txt")
# На Railway база лежит на подключённом диске (Volume), дома - рядом с ботом
DATA_DIR = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or HERE
DB_FILE = os.path.join(DATA_DIR, "orders.db")
# Картинки: images/<код товара>.jpg (или .png) 
IMAGES = os.path.join(HERE, "images")
API_URL = "https://api.telegram.org"
MAX_QTY = 99
MAX_WISHES = 20

PRODUCTS = {code: (name, price, cat)
            for cat, (_, price, items) in CATALOG.items()
            for code, name in items.items()}
STATUS = {"new": "🆕 новый", "ok": "✅ принят", "done": "📦 выполнен", "no": "❌ отменён"}

TOKEN = ""
db = None
local = threading.local()                 # у каждого потока своё соединение
pool = ThreadPoolExecutor(max_workers=2)  # быстрые ответы на нажатия


class ApiError(Exception):
    pass


def post(path, body, ctype):
    """POST-запрос. Соединение не закрывается, поэтому ответы быстрее."""
    headers = {"Content-Type": ctype}
    if urllib.request.getproxies().get("https"):   # в системе включён прокси
        req = urllib.request.Request(API_URL + path, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
    while True:
        conn = getattr(local, "conn", None)
        reused = conn is not None
        if not reused:
            url = urllib.parse.urlsplit(API_URL)
            cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
            conn = local.conn = cls(url.netloc, timeout=60)
        try:
            conn.request("POST", path, body, headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            local.conn = None
            # старое соединение могло закрыться само - тогда пробуем ещё раз
            if reused and isinstance(e, (ConnectionError, http.client.RemoteDisconnected,
                                         http.client.CannotSendRequest)):
                continue
            raise OSError("%s %s" % (type(e).__name__, e)) from None


def api(method, _file=None, **params):
    """_file - путь к картинке, которую надо загрузить вместе с запросом."""
    if _file:
        mark = "----bot" + os.urandom(12).hex()
        body = b""
        for k, v in params.items():
            v = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            body += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
                     % (mark, k, v)).encode("utf-8")
        with open(_file, "rb") as f:
            body += ('--%s\r\nContent-Disposition: form-data; name="pic"; filename="pic%s"\r\n'
                     'Content-Type: application/octet-stream\r\n\r\n'
                     % (mark, os.path.splitext(_file)[1])).encode() + f.read()
        body += ("\r\n--%s--\r\n" % mark).encode()
        ctype = "multipart/form-data; boundary=" + mark
    else:
        body, ctype = json.dumps(params).encode("utf-8"), "application/json"
    for attempt in range(2):
        status, raw = post("/bot%s/%s" % (TOKEN, method), body, ctype)
        try:
            data = json.loads(raw)
        except ValueError:
            data = {}
        if data.get("ok"):
            return data["result"]
        wait = data.get("parameters", {}).get("retry_after", 0)
        if status == 429 and attempt == 0 and wait <= 5:
            time.sleep(wait)
            continue
        raise ApiError("%s: %s" % (status, data.get("description", "ошибка")))


def answer(callback_id, note=""):
    """Сразу убирает «часики» с кнопки, не задерживая остальное."""
    def run():
        try:
            api("answerCallbackQuery", callback_query_id=callback_id, text=note)
        except (ApiError, OSError):
            pass  # кнопку нажали слишком давно
    pool.submit(run)


# ---------- база ----------
def open_db(path):
    global db
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, state TEXT, cart TEXT,
                                     wishes TEXT, comment TEXT);
    CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
        who TEXT, items TEXT, wishes TEXT, comment TEXT, total INTEGER,
        status TEXT DEFAULT 'new', sent INTEGER DEFAULT 0, created INTEGER);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS stock(code TEXT PRIMARY KEY, cfg INTEGER, n INTEGER);
    """)
    init_stock()


def init_stock():
    """Остаток сбрасывается, только если число в STOCK поменяли."""
    with db:
        for code, n in STOCK.items():
            r = db.execute("SELECT cfg FROM stock WHERE code=?", (code,)).fetchone()
            if not r or r["cfg"] != n:
                db.execute("REPLACE INTO stock VALUES(?,?,?)", (code, n, n))


def left(code):
    """Сколько можно заказать."""
    if code not in STOCK:
        return MAX_QTY
    r = db.execute("SELECT n FROM stock WHERE code=?", (code,)).fetchone()
    return max(0, min(r["n"], MAX_QTY))


def in_stock(cat):
    return [c for c in CATALOG[cat][2] if left(c) > 0]


def get_user(uid):
    r = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not r:
        return {"id": uid, "state": "", "cart": {}, "wishes": [], "comment": "", "cut": False}
    old = json.loads(r["cart"])
    # если товар успели раскупить, корзина уменьшается до остатка
    cart = {k: min(v, left(k)) for k, v in old.items() if k in PRODUCTS and left(k) > 0}
    return {"id": uid, "state": r["state"], "cart": cart,
            "wishes": json.loads(r["wishes"]), "comment": r["comment"], "cut": cart != old}


def save_user(u):
    with db:
        db.execute("REPLACE INTO users VALUES(?,?,?,?,?)",
                   (u["id"], u["state"], json.dumps(u["cart"]),
                    json.dumps(u["wishes"], ensure_ascii=False), u["comment"]))


def admin_id():
    r = db.execute("SELECT v FROM settings WHERE k='admin'").fetchone()
    return int(r["v"]) if r else None


# ---------- экраны ----------
def btn(text, data):
    return {"text": text, "callback_data": data}


def send(chat, text, rows=None):
    p = {"chat_id": chat, "text": text, "parse_mode": "HTML"}
    if rows:
        p["reply_markup"] = {"inline_keyboard": rows}
    return api("sendMessage", **p)


def find_image(code):
    for ext in (".jpg", ".jpeg", ".png"):
        path = os.path.join(IMAGES, code + ext)
        if os.path.exists(path):
            return path
    return None


def photo_call(method, code, path, build):
    """Загружает картинку один раз, дальше использует её id в Telegram."""
    key = pic_key(path)
    r = db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
    if r:
        try:
            return api(method, **build(r["v"]))
        except ApiError as e:
            if "file" not in str(e).lower():
                raise
    res = api(method, _file=path, **build("attach://pic"))
    if isinstance(res, dict) and res.get("photo"):
        with db:
            db.execute("REPLACE INTO settings VALUES(?,?)", (key, res["photo"][-1]["file_id"]))
    return res


def pic_key(path):
    return "pic:%s:%s:%d" % (TOKEN.split(":")[0], os.path.basename(path), os.path.getmtime(path))


def trash(uid):
    r = db.execute("SELECT v FROM settings WHERE k=?", ("feed:%d" % uid,)).fetchone()
    return set(json.loads(r["v"])) if r else set()


def set_trash(uid, ids):
    with db:
        db.execute("REPLACE INTO settings VALUES(?,?)", ("feed:%d" % uid, json.dumps(sorted(ids)[-500:])))


def track(uid, msg):
    """Запоминает временное сообщение, чтобы потом его убрать."""
    msg_id = msg.get("message_id") if isinstance(msg, dict) else msg
    if msg_id:
        set_trash(uid, trash(uid) | {msg_id})
    return msg


def clean(uid):
    """Удаляет из чата всё временное: витрину, корзину, переписку."""
    ids = sorted(trash(uid))
    for i in range(0, len(ids), 100):
        try:
            api("deleteMessages", chat_id=uid, message_ids=ids[i:i + 100])
        except ApiError as e:
            print("Не всё удалилось из чата:", e)
    set_trash(uid, [])


def show(chat, msg_id, text, rows, pic=None, temp=True):
    """Меняет текущее сообщение, а если нельзя - заменяет его новым."""
    path = find_image(pic) if pic else None
    kb = {"inline_keyboard": rows}
    if msg_id:
        try:
            if path:
                return photo_call("editMessageMedia", pic, path, lambda f: dict(
                    chat_id=chat, message_id=msg_id, reply_markup=kb,
                    media={"type": "photo", "media": f, "caption": text, "parse_mode": "HTML"}))
            return api("editMessageText", chat_id=chat, message_id=msg_id, text=text,
                       parse_mode="HTML", reply_markup=kb)
        except ApiError as e:
            if "not modified" in str(e) or str(e).startswith("429"):
                return None
        try:
            api("deleteMessage", chat_id=chat, message_id=msg_id)
        except ApiError:
            pass
    if path:
        try:
            m = photo_call("sendPhoto", pic, path, lambda f: dict(
                chat_id=chat, photo=f, caption=text, parse_mode="HTML", reply_markup=kb))
            return track(chat, m) if temp else m
        except ApiError as e:
            print("Картинка %s не отправилась: %s" % (pic, e))
    m = send(chat, text, rows)
    return track(chat, m) if temp else m


def total(u):
    return sum(PRODUCTS[c][1] * q for c, q in u["cart"].items())


def cart_text(u):
    lines = ["• %s × %d = %d %s" % (html.escape(PRODUCTS[c][0]), q, PRODUCTS[c][1] * q, CURRENCY)
             for c, q in u["cart"].items()]
    lines += ["• ✍️ %s (цена по договорённости)" % html.escape(w) for w in u["wishes"]]
    return "\n".join(lines) + "\n\n<b>Итого: %d %s</b>%s" % (
        total(u), CURRENCY, " + хотелки" if u["wishes"] else "")


def card(u, code):
    """Товар: картинка, цена и количество под ней."""
    name, price, _ = PRODUCTS[code]
    n = u["cart"].get(code, 0)
    text = "<b>%s</b> — %d %s" % (html.escape(name), price, CURRENCY)
    if left(code) <= 0:
        return text + "\nЗакончился 😔", [], code
    if code in STOCK:
        text += "\nВ наличии: %d шт." % left(code)
    if n:
        text += "\n🛒 В корзине: %d шт. = %d %s" % (n, n * price, CURRENCY)
    return text, [[btn("➖", "sub:" + code), btn("%d шт." % n, "noop"), btn("➕", "add:" + code)]], code


def storefront(uid, u, msg_id=None):
    """Витрина: каждый товар отдельной картинкой. Старая витрина удаляется."""
    track(uid, msg_id)
    clean(uid)
    for cat in CATALOG:
        for code in in_stock(cat):
            show(uid, None, *card(u, code))
    show(uid, None, "👆 Нажимай ➕ под картинкой, потом открывай корзину",
         [[btn("🛒 Корзина", "cart")], [btn("✍️ Своя хотелка", "wish")]])


def cart(u):
    if not u["cart"] and not u["wishes"]:
        return "🛒 Корзина пустая", [[btn("⬅️ К товарам", "menu")]]
    return "🛒 <b>Корзина</b>\n\n" + cart_text(u), [
        [btn("✅ Оформить", "checkout")],
        [btn("⬅️ Добавить ещё", "menu"), btn("🗑 Очистить", "clear")]]


def confirm(u):
    text = "<b>Проверь заказ</b>\n\n" + cart_text(u)
    if u["comment"]:
        text += "\n\n💬 " + html.escape(u["comment"])
    return text, [[btn("🚀 Отправить заказ", "send")],
                  [btn("⬅️ Изменить", "cart")]]


# ---------- заказы ----------
def order_text(o):
    lines = ["• %s × %d = %d %s" % (html.escape(n), q, p * q, CURRENCY)
             for n, p, q in json.loads(o["items"])]
    lines += ["• ✍️ " + html.escape(w) for w in json.loads(o["wishes"])]
    text = "<b>Заказ №%d</b> — %s\n👤 %s\n\n%s\n\n<b>Итого: %d %s</b>" % (
        o["id"], STATUS[o["status"]], o["who"], "\n".join(lines), o["total"], CURRENCY)
    if o["comment"]:
        text += "\n💬 " + html.escape(o["comment"])
    return text


def order_rows(o):
    if o["status"] == "new":
        return [[btn("✅ Принять", "st:ok:%d" % o["id"]), btn("❌ Отменить", "st:no:%d" % o["id"])]]
    if o["status"] == "ok":
        return [[btn("📦 Выполнен", "st:done:%d" % o["id"]), btn("❌ Отменить", "st:no:%d" % o["id"])]]
    return []


def get_order(oid):
    return db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()


def deliver_orders():
    """Отправляет админу все ещё не доставленные заказы."""
    admin = admin_id()
    if not admin:
        return
    for o in db.execute("SELECT * FROM orders WHERE sent=0 ORDER BY id").fetchall():
        try:
            send(admin, order_text(o), order_rows(o))
        except (ApiError, OSError) as e:
            print("Заказ №%d пока не доставлен: %s" % (o["id"], e))
            return
        with db:
            db.execute("UPDATE orders SET sent=1 WHERE id=?", (o["id"],))


def setting(key, value=None):
    """Читает настройку, а если передано значение - записывает."""
    if value is not None:
        with db:
            db.execute("REPLACE INTO settings VALUES(?,?)", (key, str(value)))
        return str(value)
    r = db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
    return r["v"] if r else ""


def deliver_group():
    """Дублирует новые заказы в группу. Сбой в группе не мешает получателю."""
    group = setting("group")
    if not group:
        return
    for o in db.execute("SELECT * FROM orders WHERE id>? ORDER BY id",
                        (int(setting("group_last") or 0),)).fetchall():
        try:
            m = send(int(group), order_text(o))
        except (ApiError, OSError) as e:
            print("Заказ №%d не ушёл в группу: %s" % (o["id"], e))
            return
        setting("group_msg:%d" % o["id"], "%s:%s" % (group, m["message_id"]))
        setting("group_last", o["id"])


def update_group(o):
    """Обновляет статус заказа в группе."""
    chat, _, msg_id = setting("group_msg:%d" % o["id"]).partition(":")
    if chat:
        try:
            api("editMessageText", chat_id=int(chat), message_id=int(msg_id),
                text=order_text(o), parse_mode="HTML")
        except (ApiError, OSError) as e:
            print("Статус в группе не обновился:", e)


def bind_group(chat, frm):
    if (frm.get("username") or "").lower() not in [x.lower() for x in GROUP_OWNERS]:
        print("Группу «%s» пытался подключить посторонний" % chat.get("title", ""))
        return
    if setting("group") == str(chat["id"]):
        return
    last = db.execute("SELECT MAX(id) FROM orders").fetchone()[0] or 0
    setting("group", chat["id"])
    setting("group_last", last)     # старые заказы в группу не шлём
    send(chat["id"], "✅ Группа подключена. Новые заказы будут приходить и сюда.")


def on_member(m):
    """Бота добавили в группу или удалили из неё."""
    chat, status = m["chat"], m["new_chat_member"]["status"]
    if chat["type"] not in ("group", "supergroup"):
        return
    if status in ("member", "administrator"):
        bind_group(chat, m["from"])
    elif status in ("left", "kicked") and setting("group") == str(chat["id"]):
        with db:
            db.execute("DELETE FROM settings WHERE k='group'")


def on_group_message(m):
    if m.get("migrate_to_chat_id"):      # группа стала супергруппой, у неё новый id
        if setting("group") == str(m["chat"]["id"]):
            setting("group", m["migrate_to_chat_id"])
    elif (m.get("text") or "").split("@")[0].strip() == "/group" and "from" in m:
        bind_group(m["chat"], m["from"])


def create_order(u, frm):
    name = html.escape((frm.get("first_name", "") + " " + frm.get("last_name", "")).strip() or "Без имени")
    who = '<a href="tg://user?id=%d">%s</a>' % (frm["id"], name)
    if frm.get("username"):
        who += " (@%s)" % frm["username"]
    items = [(PRODUCTS[c][0], PRODUCTS[c][1], q) for c, q in u["cart"].items()]
    with db:
        cur = db.execute(
            "INSERT INTO orders(user_id,who,items,wishes,comment,total,created) VALUES(?,?,?,?,?,?,?)",
            (u["id"], who, json.dumps(items, ensure_ascii=False),
             json.dumps(u["wishes"], ensure_ascii=False), u["comment"], total(u), int(time.time())))
        for c, q in u["cart"].items():
            db.execute("UPDATE stock SET n=n-? WHERE code=?", (q, c))
    u.update(cart={}, wishes=[], comment="", state="")
    save_user(u)
    return cur.lastrowid


def shopping_list():
    """Общий список по всем открытым заказам."""
    orders = db.execute("SELECT * FROM orders WHERE status IN ('new','ok') ORDER BY id").fetchall()
    if not orders:
        return "Открытых заказов нет 👌"
    count, wishes = {}, []
    for o in orders:
        for n, _, q in json.loads(o["items"]):
            count[n] = count.get(n, 0) + q
        wishes += ["• ✍️ %s (№%d)" % (html.escape(w), o["id"]) for w in json.loads(o["wishes"])]
    lines = ["• %s × %d" % (html.escape(n), q) for n, q in count.items()] + wishes
    head = "🛍 <b>Общий список</b> (заказов: %d)\n\n" % len(orders)
    tail = "\n\n<b>На сумму: %d %s</b>" % (sum(o["total"] for o in orders), CURRENCY)
    body = ""
    for i, line in enumerate(lines):          # у Telegram лимит 4096 символов
        if len(body) + len(line) > 3500:
            body += "… и ещё позиций: %d" % (len(lines) - i)
            break
        body += line + "\n"
    return head + body.rstrip() + tail


# ---------- обработка ----------
def bind_admin(frm):
    """Запоминает получателя заказов по его @username при любом действии в боте."""
    if admin_id() is None and (frm.get("username") or "").lower() == ADMIN_USERNAME.lower():
        with db:
            db.execute("REPLACE INTO settings VALUES('admin',?)", (str(frm["id"]),))
        print("Получатель заказов подключён: @%s" % ADMIN_USERNAME)
        send(frm["id"], "✅ Готово! Ты получатель заказов, новые заказы будут приходить сюда.")
        deliver_orders()


def open_orders():
    return db.execute("SELECT * FROM orders WHERE status IN ('new','ok') ORDER BY id").fetchall()


def admin_panel(uid):
    n = len(open_orders())
    send(uid, "👑 <b>Ты получатель заказов</b>\n\nНовые заказы приходят сюда сами, с кнопками "
              "«Принять» и «Отменить».\n\nОткрытых заказов сейчас: <b>%d</b>" % n,
         [[btn("📦 Показать открытые заказы", "orders")],
          [btn("🛍 Что купить (общий список)", "list")],
          [btn("🥤 Открыть витрину", "new")]])


def on_message(m):
    if m["chat"]["type"] in ("group", "supergroup"):
        on_group_message(m)
        return
    if m["chat"]["type"] != "private" or "from" not in m:
        return
    frm, uid = m["from"], m["from"]["id"]
    text = (m.get("text") or "").strip()
    u = get_user(uid)

    bind_admin(frm)
    if text == "/list" and uid == admin_id():
        send(uid, shopping_list())
        return
    track(uid, m)
    if text.startswith("/"):
        u["state"] = ""
        save_user(u)
        if text == "/cart":
            show(uid, None, *cart(u))
        elif uid == admin_id() and text != "/shop":
            clean(uid)
            admin_panel(uid)
        else:
            storefront(uid, u)
        return
    if not text:
        show(uid, None, "Напиши, пожалуйста, текстом 🙂", [])
        return

    if u["state"] == "wish":
        u["state"] = ""
        if len(u["wishes"]) < MAX_WISHES:
            u["wishes"].append(text[:100])
        save_user(u)
        show(uid, None, *cart(u))
    elif u["state"] == "comment":
        u["state"], u["comment"] = "", text[:300]
        save_user(u)
        show(uid, None, *confirm(u))
    else:
        storefront(uid, u)


def on_callback(q, draw=True):
    data, frm = q.get("data", ""), q["from"]
    uid = frm["id"]
    msg_id = (q.get("message") or {}).get("message_id")
    note = ""
    u = get_user(uid)
    has_items = bool(u["cart"] or u["wishes"])
    act, _, arg = data.partition(":")
    bind_admin(frm)
    if act not in ("st", "new", "orders", "list"):      # сообщения о заказах не удаляем
        track(uid, msg_id)

    if act in ("orders", "list"):
        if uid != admin_id():
            note = "Нет доступа"
        elif act == "list":
            send(uid, shopping_list())
        else:
            found = open_orders()
            for o in found[-20:]:
                send(uid, order_text(o), order_rows(o))
            if not found:
                note = "Открытых заказов нет"
    elif act == "st":
        note = change_status(uid, msg_id, arg)
    elif act in ("add", "sub") and arg in PRODUCTS:
        n = u["cart"].get(arg, 0) + (1 if act == "add" else -1)
        if n > left(arg):
            n = left(arg)
            note = "Этот товар закончился"
            if n:
                note = ("Больше нет: в наличии %d шт." if arg in STOCK else "Максимум %d шт. за заказ") % n
        if n <= 0:
            u["cart"].pop(arg, None)
        else:
            u["cart"][arg] = n
        save_user(u)
        answer(q["id"], note)
        if draw:
            show_qty(uid, q.get("message") or {}, u, arg)
        return
    elif act == "wish":
        u["state"] = "wish"
        save_user(u)
        show(uid, msg_id, "✍️ Напиши, что хочешь (название, вкус, количество):",
             [[btn("⬅️ К товарам", "menu")]])
    elif act == "checkout" and has_items:
        u["state"] = "comment"
        save_user(u)
        show(uid, msg_id, "💬 Напиши, куда и когда привезти, или другой комментарий:",
             [[btn("Пропустить", "skip")], [btn("⬅️ Корзина", "cart")]])
    elif act == "skip" and has_items:
        u["state"], u["comment"] = "", ""
        save_user(u)
        show(uid, msg_id, *confirm(u))
    elif act == "send" and u["cut"]:
        save_user(u)
        note = "Часть товаров закончилась, проверь корзину"
        show(uid, msg_id, *cart(u))
    elif act == "send" and has_items:
        text = cart_text(u) + ("\n💬 " + html.escape(u["comment"]) if u["comment"] else "")
        oid = create_order(u, frm)
        deliver_orders()
        deliver_group()
        if get_order(oid)["sent"]:
            info = "✅ Передал @%s. Напишу, когда заказ примут." % ADMIN_USERNAME
        else:
            info = ("⏳ Заказ сохранён, но @%s ещё не подключился к боту. "
                    "Передам, как только он нажмёт Start." % ADMIN_USERNAME)
        send(uid, "🎉 <b>Заказ №%d оформлен!</b>\n\n%s\n\n%s" % (oid, text, info),
             [[btn("🛍 Новый заказ", "new")]])
        clean(uid)
    elif act == "new":
        storefront(uid, u)
    elif act == "send":
        note = "Корзина пустая: заказ уже оформлен"
    elif act == "noop":
        pass
    else:
        if act == "clear":
            u["cart"], u["wishes"], u["comment"] = {}, [], ""
        u["state"] = ""
        save_user(u)
        if act in ("cart", "clear", "checkout", "skip"):
            show(uid, msg_id, *cart(u))
        else:
            storefront(uid, u, msg_id)

    answer(q["id"], note)


def show_qty(uid, message, u, code):
    """Меняет только количество, картинку заново не отправляет."""
    text, rows, pic = card(u, code)
    if message.get("photo"):
        try:
            api("editMessageCaption", chat_id=uid, message_id=message["message_id"], caption=text,
                parse_mode="HTML", reply_markup={"inline_keyboard": rows})
            return
        except ApiError as e:
            if "not modified" in str(e) or str(e).startswith("429"):
                return
    show(uid, message.get("message_id"), text, rows, pic)


def change_status(uid, msg_id, arg):
    if uid != admin_id():
        return "Нет доступа"
    new, _, oid = arg.partition(":")
    o = get_order(int(oid))
    allowed = {"new": ("ok", "no"), "ok": ("done", "no")}
    if not o:
        return "Заказ не найден"
    if new not in allowed.get(o["status"], ()):
        show(uid, msg_id, order_text(o), order_rows(o), temp=False)
        return "Статус уже изменён"
    with db:
        db.execute("UPDATE orders SET status=? WHERE id=?", (new, o["id"]))
        if new == "no":        # отменили - возвращаем в наличие
            codes = {v[0]: c for c, v in PRODUCTS.items()}
            for name, _, q in json.loads(o["items"]):
                db.execute("UPDATE stock SET n=n+? WHERE code=?", (q, codes.get(name)))
    o = get_order(o["id"])
    show(uid, msg_id, order_text(o), order_rows(o), temp=False)
    update_group(o)
    try:
        send(o["user_id"], "Заказ №%d: %s" % (o["id"], STATUS[new]))
    except ApiError:
        return "Сохранено, но клиент заблокировал бота"
    return "Сохранено"


def qty_key(update):
    """Кто и на какой карточке нажал ➖/➕ (или None, если это другое действие)."""
    q = update.get("callback_query") or {}
    act, _, code = q.get("data", "").partition(":")
    if act in ("add", "sub"):
        return q["from"]["id"], (q.get("message") or {}).get("message_id"), code
    return None


def user_of(update):
    return ((update.get("callback_query") or update.get("message") or {}).get("from") or {}).get("id")


def handle(update, later=()):
    if "message" in update:
        on_message(update["message"])
    elif "my_chat_member" in update:
        on_member(update["my_chat_member"])
    elif "callback_query" in update:
        # при быстрых нажатиях считаем все, а экран обновляем один раз
        key = qty_key(update)
        nxt = next((x for x in later if user_of(x) == user_of(update)), None)
        on_callback(update["callback_query"], draw=not (key and nxt and qty_key(nxt) == key))


def load_token():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token and os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, encoding="utf-8-sig") as f:
            token = f.read().strip()
    if not token and os.environ.get("RAILWAY_ENVIRONMENT_NAME"):
        sys.exit("Нет токена: добавь переменную BOT_TOKEN в Railway (Variables).")
    if not token:
        token = input("Вставь токен от @BotFather и нажми Enter: ").strip()
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(token)
    return token


def code_changed(started):
    """True, если bot.py обновили и в новой версии нет ошибок."""
    path = os.path.abspath(__file__)
    try:
        if os.path.getmtime(path) == started:
            return False
        with open(path, encoding="utf-8") as f:
            compile(f.read(), path, "exec")
        return True
    except (OSError, SyntaxError, ValueError):
        return False


def main():
    global TOKEN
    TOKEN = load_token()
    open_db(DB_FILE)
    if os.environ.get("RAILWAY_ENVIRONMENT_NAME") and not os.environ.get("RAILWAY_VOLUME_MOUNT_PATH"):
        print("ВНИМАНИЕ: не подключён Volume, заказы пропадут при следующем обновлении!")
    while True:
        try:
            me = api("getMe")
            api("deleteWebhook")
            break
        except ApiError as e:
            if str(e).startswith(("401", "404")):
                if os.path.exists(TOKEN_FILE):
                    os.remove(TOKEN_FILE)
                print("Токен не подошёл. Запусти бота ещё раз и вставь правильный.")
                return
            print("Ошибка Telegram:", e)
        except OSError as e:
            print("Нет связи с Telegram, пробую снова:", e)
        time.sleep(5)
    print("Бот @%s работает. Не закрывай это окно." % me["username"])
    if not admin_id():
        print("Важно: @%s должен открыть бота и нажать Start." % ADMIN_USERNAME)

    offset, last_retry = 0, 0
    started = os.path.getmtime(os.path.abspath(__file__))
    while True:
        try:
            updates = api("getUpdates", offset=offset, timeout=30,
                          allowed_updates=["message", "callback_query", "my_chat_member"])
        except (ApiError, OSError, ValueError) as e:
            if str(e).startswith("409"):
                print("Бот запущен ещё где-то (другое окно или Railway). Оставь только один.")
            else:
                print("Нет связи, пробую снова:", e)
            time.sleep(5)
            continue
        for i, upd in enumerate(updates):
            offset = upd["update_id"] + 1
            try:
                handle(upd, updates[i + 1:])
            except Exception as e:  # одна ошибка не должна ронять бота
                print("Ошибка:", type(e).__name__, e)
        if time.time() - last_retry > 60:
            last_retry = time.time()
            deliver_orders()
            deliver_group()
        if code_changed(started):
            try:        # отмечаем обработанные сообщения, чтобы они не пришли снова
                api("getUpdates", offset=offset, timeout=0)
            except (ApiError, OSError):
                continue
            print("Вышла новая версия, перезапускаюсь...")
            db.close()
            sys.exit(3)     # start.bat увидит код 3 и запустит бота снова


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # Railway просит остановиться
    try:
        main()
    except KeyboardInterrupt:
        print("Бот остановлен.")
