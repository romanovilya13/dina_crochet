#!/usr/bin/env python3
"""Telegram-бот приёма заявок на вязаные изделия.

Работает на одной лишь стандартной библиотеке Python 3.9+ (без pip install).
Запуск:  BOT_TOKEN=... OWNER_ID=... python3 bot.py
"""
import html
import json
import logging
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import config

log = logging.getLogger("crochet-bot")

MAX_TEXT = 800  # максимум символов в одном ответе клиента

STATUS_LABELS = {
    "new": "🆕 новая",
    "accepted": "✅ принята",
    "clarify": "❓ нужны уточнения",
    "rejected": "❌ отклонена",
    "done": "🎁 готова",
}

CLIENT_NOTES = {
    "accepted": "✅ Мастерица приняла вашу заявку №{id} и скоро напишет вам про цену и сроки.",
    "clarify": "❓ По заявке №{id} у мастерицы есть уточняющие вопросы — она напишет вам в личные сообщения.",
    "rejected": "К сожалению, взять заявку №{id} сейчас не получится. Спасибо, что обратились! 🤍",
    "done": "🎁 Ваше изделие по заявке №{id} готово! Мастерица свяжется с вами, чтобы договориться о передаче.",
}

DEADLINES = {"free": "Не срочно", "month": "В течение месяца", "date": "К определённой дате"}

STATUS_ORDER = ["new", "accepted", "clarify", "done", "rejected"]
FILTERS = {
    "all": "📋 Все заявки",
    "new": "🆕 Новые",
    "accepted": "✅ Принятые",
    "clarify": "❓ На уточнении",
    "done": "🎁 Готовые",
    "rejected": "❌ Отказ",
}
PAGE_SIZE = 8
MENU_BTN = "🏠 Главное меню"
ADMIN_BTN = "🛠 Админ-панель"


class APIError(Exception):
    pass


class TelegramAPI:
    """Тонкая обёртка над Bot API (JSON поверх HTTPS, только urllib)."""

    def __init__(self, token, base_url="https://api.telegram.org"):
        self.base = "%s/bot%s/" % (base_url.rstrip("/"), token)

    def call(self, method, _socket_timeout=45, **params):
        params = {k: v for k, v in params.items() if v is not None}
        req = urllib.request.Request(
            self.base + method,
            data=json.dumps(params).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=_socket_timeout) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                data = json.load(e)
            except Exception:
                data = {"ok": False, "description": "HTTP %s" % e.code}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise APIError("network: %s" % e)
        if not data.get("ok"):
            raise APIError(data.get("description", "unknown error"))
        return data["result"]


class DB:
    def __init__(self, path):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                item TEXT, colors TEXT, details TEXT, deadline TEXT, comment TEXT,
                photo_file_id TEXT,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS state(
                user_id INTEGER PRIMARY KEY,
                step TEXT NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS consents(
                user_id INTEGER PRIMARY KEY,
                version TEXT NOT NULL,
                given_at TEXT NOT NULL,
                revoked_at TEXT
            );
            """
        )
        # миграция старых баз: время последнего изменения диалога (для автоочистки незавершённых)
        cols = [r["name"] for r in self.conn.execute("PRAGMA table_info(state)")]
        if "updated_at" not in cols:
            self.conn.execute("ALTER TABLE state ADD COLUMN updated_at TEXT")
        self.conn.commit()

    # --- состояние диалога ---
    def get_state(self, uid):
        row = self.conn.execute("SELECT step, data FROM state WHERE user_id=?", (uid,)).fetchone()
        if not row:
            return None
        return {"step": row["step"], "data": json.loads(row["data"])}

    def set_state(self, uid, step, data):
        self.conn.execute(
            "INSERT INTO state(user_id, step, data, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET step=excluded.step, data=excluded.data, updated_at=excluded.updated_at",
            (uid, step, json.dumps(data, ensure_ascii=False), now_iso()),
        )
        self.conn.commit()

    def clear_state(self, uid):
        self.conn.execute("DELETE FROM state WHERE user_id=?", (uid,))
        self.conn.commit()

    # --- заявки ---
    def create_order(self, user, data):
        cur = self.conn.execute(
            "INSERT INTO orders(user_id, username, full_name, item, colors, details, deadline, comment,"
            " photo_file_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                user["id"],
                user.get("username"),
                " ".join(filter(None, [user.get("first_name"), user.get("last_name")])),
                data.get("item"),
                data.get("colors"),
                data.get("details"),
                data.get("deadline"),
                data.get("comment"),
                data.get("photo"),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_order(self, oid):
        return self.conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()

    def set_status(self, oid, status):
        self.conn.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
        self.conn.commit()

    def recent_orders(self, user_id=None, open_only=False, limit=10):
        sql = "SELECT * FROM orders"
        where, args = [], []
        if user_id is not None:
            where.append("user_id=?")
            args.append(user_id)
        if open_only:
            where.append("status IN ('new','accepted','clarify')")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return self.conn.execute(sql, args).fetchall()

    def count_since(self, user_id, since):
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM orders WHERE user_id=? AND created_at>=?",
            (user_id, since.isoformat()),
        ).fetchone()
        return row["n"]

    def list_orders(self, status=None, limit=PAGE_SIZE, offset=0):
        sql, args = "SELECT * FROM orders", []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        return self.conn.execute(sql, args + [limit, offset]).fetchall()

    def count_orders(self, status=None):
        if status:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM orders WHERE status=?", (status,)).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()
        return row["n"]

    def stats(self):
        rows = self.conn.execute("SELECT status, COUNT(*) AS n FROM orders GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    # --- согласия и удаление данных (ФЗ-152) ---
    def give_consent(self, uid, version):
        self.conn.execute(
            "INSERT INTO consents(user_id, version, given_at, revoked_at) VALUES(?,?,?,NULL) "
            "ON CONFLICT(user_id) DO UPDATE SET version=excluded.version, given_at=excluded.given_at, revoked_at=NULL",
            (uid, version, now_iso()),
        )
        self.conn.commit()

    def consent_row(self, uid):
        return self.conn.execute("SELECT * FROM consents WHERE user_id=?", (uid,)).fetchone()

    def consent_valid(self, uid, version):
        row = self.consent_row(uid)
        return bool(row) and row["revoked_at"] is None and row["version"] == version

    def delete_user_data(self, uid):
        """Удалить заявки и диалог пользователя, отозвать согласие. Возвращает номера удалённых заявок."""
        ids = [r["id"] for r in self.conn.execute("SELECT id FROM orders WHERE user_id=?", (uid,))]
        self.conn.execute("DELETE FROM orders WHERE user_id=?", (uid,))
        self.conn.execute("DELETE FROM state WHERE user_id=?", (uid,))
        self.conn.execute("UPDATE consents SET revoked_at=? WHERE user_id=?", (now_iso(), uid))
        self.conn.commit()
        return ids

    def delete_order(self, oid):
        cur = self.conn.execute("DELETE FROM orders WHERE id=?", (oid,))
        self.conn.commit()
        return cur.rowcount

    def purge_orders_older(self, cutoff):
        cur = self.conn.execute("DELETE FROM orders WHERE created_at < ?", (cutoff.isoformat(),))
        self.conn.commit()
        return cur.rowcount

    def purge_states_older(self, cutoff):
        cur = self.conn.execute("DELETE FROM state WHERE updated_at IS NULL OR updated_at < ?", (cutoff.isoformat(),))
        self.conn.commit()
        return cur.rowcount


# ---------- вспомогательные функции ----------
def now_iso():
    return datetime.now(timezone.utc).isoformat()


def esc(s):
    return html.escape(s or "", quote=False)


def clip(s):
    return (s or "").strip()[:MAX_TEXT]


def btn(text, data=None, url=None):
    b = {"text": text}
    if url:
        b["url"] = url
    else:
        b["callback_data"] = data
    return b


def kb(*rows):
    return {"inline_keyboard": [list(r) for r in rows]}


def menu_kb(admin=False):
    rows = [
        [btn("🧶 Каталог", "cat")],
        [btn("✍️ Заказать своё изделие", "order:custom")],
        [btn("📦 Мои заявки", "my"), btn("ℹ️ Как заказать", "how")],
        [btn("🔒 Конфиденциальность", "priv")],
    ]
    if admin:
        rows.append([btn(ADMIN_BTN, "adm")])
    return kb(*rows)


def reply_kb(admin=False):
    """Постоянная кнопка внизу экрана (остаётся, пока пользователь её не скроет)."""
    row = [{"text": MENU_BTN}]
    if admin:
        row.append({"text": ADMIN_BTN})
    return {"keyboard": [row], "resize_keyboard": True, "is_persistent": True}


class Bot:
    def __init__(self, api, db, cfg=config):
        self.api = api
        self.db = db
        self.cfg = cfg
        self.catalog = {i["id"]: i for i in cfg.CATALOG}

    # ----- отправка -----
    def send(self, chat_id, text, markup=None, photo=None):
        try:
            if photo:
                try:
                    return self.api.call(
                        "sendPhoto", chat_id=chat_id, photo=photo,
                        caption=text[:1000], parse_mode="HTML", reply_markup=markup,
                    )
                except APIError as e:
                    log.warning("sendPhoto failed (%s), sending text instead", e)
            return self.api.call(
                "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                reply_markup=markup, disable_web_page_preview=True,
            )
        except APIError as e:
            log.warning("send to %s failed: %s", chat_id, e)
            return None

    def answer_cb(self, cb_id, text=None):
        try:
            self.api.call("answerCallbackQuery", callback_query_id=cb_id, text=text)
        except APIError:
            pass

    # ----- маршрутизация -----
    def process_update(self, upd):
        if "callback_query" in upd:
            self.handle_callback(upd["callback_query"])
        elif "message" in upd:
            self.handle_message(upd["message"])

    def admin_ids(self):
        ids = [self.cfg.OWNER_ID] + list(getattr(self.cfg, "ADMIN_IDS", []))
        return {i for i in ids if i}

    def is_admin(self, uid):
        return uid in self.admin_ids()

    def menu(self, chat_id):
        """Главное меню; администраторам добавляется кнопка админ-панели (в личке chat_id == user_id)."""
        return menu_kb(self.is_admin(chat_id))

    # ----- сообщения -----
    def handle_message(self, m):
        if m["chat"].get("type") != "private" or "from" not in m:
            return
        chat = m["chat"]["id"]
        user = m["from"]
        uid = user["id"]
        text = (m.get("text") or "").strip()

        if text == MENU_BTN:
            had_order = self.db.get_state(uid) is not None
            self.db.clear_state(uid)
            return self.send(chat, "Заявка отменена. Чем могу помочь?" if had_order else "Чем могу помочь?", self.menu(chat))
        if text == ADMIN_BTN and self.is_admin(uid):
            self.db.clear_state(uid)
            return self.show_admin(chat)

        if text.startswith("/"):
            return self.handle_command(m, text)

        st = self.db.get_state(uid)
        if not st:
            if m.get("photo") and self.is_admin(uid):
                fid = m["photo"][-1]["file_id"]
                self.send(chat, "file_id этой фотографии (вставьте в поле photo в config.py):\n<code>%s</code>" % esc(fid))
            else:
                self.send(chat, "Нажмите кнопку ниже 👇", self.menu(chat))
            return

        step, data = st["step"], st["data"]
        photo = m["photo"][-1]["file_id"] if m.get("photo") else None

        if step == "comment":
            comment = clip(text or m.get("caption"))
            if not comment and not photo:
                return self.send(chat, "Пришлите текст или фото, либо нажмите «Пропустить».", self.skip_kb())
            data["comment"] = comment
            if photo:
                data["photo"] = photo
            return self.show_confirm(chat, uid, data)

        if step == "confirm":
            return self.send(chat, "Нажмите «Отправить» или «Отмена» под заявкой 👆")
        if step == "consent":
            return self.send(chat, "Нажмите «Согласен(на)» или «Не согласен(на)» под текстом согласия 👆")

        if not text:
            return self.send(chat, "Пожалуйста, ответьте текстом 🙂")
        text = clip(text)

        if step == "custom_desc":
            data["item"] = "Своё изделие: " + text
            self.next_step(chat, uid, data, "colors")
        elif step == "colors":
            data["colors"] = text
            self.next_step(chat, uid, data, "details")
        elif step == "details":
            data["details"] = text
            self.next_step(chat, uid, data, "deadline")
        elif step in ("deadline", "deadline_text"):
            data["deadline"] = text
            self.next_step(chat, uid, data, "comment")

    def handle_command(self, m, text):
        chat = m["chat"]["id"]
        uid = m["from"]["id"]
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()

        if cmd == "/start":
            self.db.clear_state(uid)
            payload = parts[1] if len(parts) > 1 else ""
            reply = reply_kb(self.is_admin(uid))
            if payload.startswith("item_") and payload[5:] in self.catalog:
                self.show_item(chat, payload[5:])
                return self.send(chat, "Меню всегда под рукой 👇", reply)
            self.send(chat, self.cfg.WELCOME.format(shop=esc(self.cfg.SHOP_NAME)), reply)
            return self.send(chat, "Что хотите сделать?", self.menu(chat))
        if cmd == "/id":
            return self.send(chat, "Ваш Telegram ID: <code>%d</code>" % uid)
        if cmd == "/cancel":
            self.db.clear_state(uid)
            return self.send(chat, "Хорошо, отменила. Возвращаемся в меню.", self.menu(chat))
        if cmd == "/admin" and self.is_admin(uid):
            return self.show_admin(chat)
        if cmd == "/orders" and self.is_admin(uid):
            return self.show_admin_list(chat, "new", 0)
        if cmd == "/order" and self.is_admin(uid):
            if len(parts) > 1 and parts[1].lstrip("№#").isdigit():
                return self.show_admin_order(chat, int(parts[1].lstrip("№#")), "all", 0)
            return self.send(chat, "Укажите номер: /order 12")
        if cmd == "/myorders":
            return self.show_my_orders(chat, uid)
        if cmd == "/privacy":
            return self.show_privacy(chat)
        if cmd == "/mydata":
            return self.show_mydata(chat, uid)
        if cmd == "/delete":
            return self.confirm_delete(chat)
        if cmd == "/forget" and self.is_admin(uid):
            arg = parts[1] if len(parts) > 1 else ""
            if not arg.isdigit():
                return self.send(chat, "Укажите Telegram ID клиента: /forget 123456789")
            ids = self.db.delete_user_data(int(arg))
            return self.send(chat, "Удалено заявок: %d. Согласие клиента отозвано, диалог очищен." % len(ids))
        return self.send(chat, "Не знаю такой команды. Нажмите кнопку ниже 👇", self.menu(chat))

    # ----- коллбэки -----
    def handle_callback(self, cb):
        data = cb.get("data") or ""
        user = cb["from"]
        uid = user["id"]
        msg = cb.get("message")
        if not msg:
            return self.answer_cb(cb["id"])
        chat = msg["chat"]["id"]

        if data.startswith("st:"):
            return self.owner_status(cb, data)
        if data == "adm" or data.startswith(("al:", "ao:", "as:", "ap:", "ad:", "ay:")):
            return self.admin_callback(cb, data)

        self.answer_cb(cb["id"])

        if data == "menu":
            self.db.clear_state(uid)
            self.send(chat, "Чем могу помочь?", self.menu(chat))
        elif data == "cat":
            self.show_catalog(chat)
        elif data.startswith("item:"):
            self.show_item(chat, data[5:])
        elif data.startswith("order:"):
            self.start_order(chat, user, data[6:])
        elif data.startswith("dl:"):
            self.pick_deadline(chat, uid, data[3:])
        elif data == "skip":
            st = self.db.get_state(uid)
            if st and st["step"] == "comment":
                self.show_confirm(chat, uid, st["data"])
        elif data == "ok":
            self.confirm_order(chat, user)
        elif data == "cancel":
            self.db.clear_state(uid)
            self.send(chat, "Заявка отменена. Возвращаемся в меню.", self.menu(chat))
        elif data == "consent:yes":
            self.answer_consent(chat, user, True)
        elif data == "consent:no":
            self.answer_consent(chat, user, False)
        elif data == "priv":
            self.show_privacy(chat)
        elif data == "mydata":
            self.show_mydata(chat, uid)
        elif data == "delete":
            self.confirm_delete(chat)
        elif data == "del:yes":
            self.do_delete(chat, uid)
        elif data == "my":
            self.show_my_orders(chat, uid)
        elif data == "how":
            self.send(chat, self.cfg.HOW_IT_WORKS, kb(
                [btn("🧶 Каталог", "cat")], [btn("✍️ Заказать своё", "order:custom")], [btn(MENU_BTN, "menu")]))

    # ----- каталог -----
    def show_catalog(self, chat):
        rows = [[btn("%s · от %s %s" % (i["title"], i["price_from"], self.cfg.CURRENCY), "item:" + i["id"])] for i in self.cfg.CATALOG]
        rows.append([btn("✍️ Нужно что-то особенное", "order:custom")])
        rows.append([btn(MENU_BTN, "menu")])
        self.send(chat, "<b>Каталог</b>\nВыберите изделие, чтобы посмотреть подробности:", kb(*rows))

    def show_item(self, chat, item_id):
        item = self.catalog.get(item_id)
        if not item:
            return self.send(chat, "Это изделие больше не в каталоге.", self.menu(chat))
        text = "<b>%s</b>\n%s\n\n💰 от %s %s (ориентир — точную цену назовёт мастерица)" % (
            esc(item["title"]), esc(item["desc"]), item["price_from"], self.cfg.CURRENCY)
        markup = kb([btn("🧶 Заказать такое", "order:" + item_id)], [btn("← Каталог", "cat")], [btn(MENU_BTN, "menu")])
        self.send(chat, text, markup, photo=item.get("photo") or None)

    # ----- оформление заявки -----
    def start_order(self, chat, user, what):
        uid = user["id"]
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        if self.db.count_since(uid, since) >= self.cfg.MAX_ORDERS_PER_DAY:
            return self.send(chat, "Вы уже отправили несколько заявок за сутки — мастерица скоро ответит. Попробуйте завтра 🙂", self.menu(chat))
        if not self.has_consent(uid):
            return self.ask_consent(chat, uid, what)
        if what == "custom":
            self.db.set_state(uid, "custom_desc", {})
            return self.send(chat, "Расскажите, что хотите связать: что это за изделие, для кого, в каком стиле?\n(Отменить: /cancel)")
        item = self.catalog.get(what)
        if not item:
            return self.send(chat, "Это изделие больше не в каталоге.", self.menu(chat))
        self.next_step(chat, uid, {"item": item["title"]}, "colors")

    def next_step(self, chat, uid, data, step):
        self.db.set_state(uid, step, data)
        if step == "colors":
            self.send(chat, "В каких цветах хотите изделие? Опишите словами, например: «молочный и мятный».")
        elif step == "details":
            self.send(chat, "Размер и параметры? Например: рост игрушки, обхват головы, длина изделия. Если не знаете — напишите «не знаю», мастерица подскажет.")
        elif step == "deadline":
            self.send(chat, "К какому сроку нужно?", kb(
                [btn(DEADLINES["free"], "dl:free")],
                [btn(DEADLINES["month"], "dl:month")],
                [btn(DEADLINES["date"], "dl:date")],
            ))
        elif step == "comment":
            self.send(chat, "Есть пожелания или фото-референс? Пришлите текст или фото — либо нажмите «Пропустить».", self.skip_kb())

    def skip_kb(self):
        return kb([btn("Пропустить →", "skip")])

    def pick_deadline(self, chat, uid, code):
        st = self.db.get_state(uid)
        if not st or st["step"] not in ("deadline", "deadline_text") or code not in DEADLINES:
            return
        data = st["data"]
        if code == "date":
            self.db.set_state(uid, "deadline_text", data)
            return self.send(chat, "Напишите дату или месяц, к которому нужно изделие.")
        data["deadline"] = DEADLINES[code]
        self.next_step(chat, uid, data, "comment")

    def summary(self, d, title):
        lines = [
            title,
            "🎁 Изделие: %s" % esc(d.get("item")),
            "🎨 Цвета: %s" % esc(d.get("colors")),
            "📏 Параметры: %s" % esc(d.get("details")),
            "⏳ Срок: %s" % esc(d.get("deadline")),
            "💬 Пожелания: %s" % (esc(d.get("comment")) or "—"),
        ]
        if d.get("photo"):
            lines.append("📷 Фото-референс прикреплено")
        return "\n".join(lines)

    def show_confirm(self, chat, uid, data):
        self.db.set_state(uid, "confirm", data)
        self.send(chat, self.summary(data, "<b>Проверьте заявку:</b>"), kb(
            [btn("✅ Отправить мастерице", "ok")],
            [btn("✖️ Отмена", "cancel")],
        ))

    def confirm_order(self, chat, user):
        uid = user["id"]
        st = self.db.get_state(uid)
        if not st or st["step"] != "confirm":
            return
        oid = self.db.create_order(user, st["data"])
        self.db.clear_state(uid)
        self.send(chat, "Заявка №%d отправлена! 🧶 Мастерица ответит вам в ближайшее время — следите за сообщениями в этом чате." % oid, self.menu(chat))
        self.notify_owner(self.db.get_order(oid))

    # ----- мастерица -----
    def order_text(self, o):
        who = esc(o["full_name"]) or "Без имени"
        if o["username"]:
            who += " (@%s)" % esc(o["username"])
        lines = [
            "🧶 <b>Заявка №%d</b> · %s" % (o["id"], STATUS_LABELS[o["status"]]),
            "👤 %s" % who,
            "🎁 Изделие: %s" % esc(o["item"]),
            "🎨 Цвета: %s" % esc(o["colors"]),
            "📏 Параметры: %s" % esc(o["details"]),
            "⏳ Срок: %s" % esc(o["deadline"]),
            "💬 Пожелания: %s" % (esc(o["comment"]) or "—"),
        ]
        created = datetime.fromisoformat(o["created_at"]).astimezone(timezone(timedelta(hours=self.cfg.TIMEZONE_HOURS)))
        lines.append("🕐 %s" % created.strftime("%d.%m.%Y %H:%M"))
        return "\n".join(lines)

    def owner_kb(self, o):
        link = "https://t.me/%s" % o["username"] if o["username"] else "tg://user?id=%d" % o["user_id"]
        oid = o["id"]
        return kb(
            [btn("✅ Принять", "st:%d:accepted" % oid), btn("❓ Уточнить", "st:%d:clarify" % oid)],
            [btn("🎁 Готово", "st:%d:done" % oid), btn("❌ Отказать", "st:%d:rejected" % oid)],
            [btn("💬 Написать клиенту", url=link)],
        )

    def notify_owner(self, o):
        admins = self.admin_ids()
        if not admins:
            log.warning("OWNER_ID/ADMIN_IDS не заданы — заявка №%d сохранена, но уведомление не отправлено", o["id"])
            return
        for admin in sorted(admins):
            self.send(admin, self.order_text(o), self.owner_kb(o))
            if o["photo_file_id"]:
                try:
                    self.api.call("sendPhoto", chat_id=admin, photo=o["photo_file_id"], caption="Референс к заявке №%d" % o["id"])
                except APIError as e:
                    log.warning("не удалось отправить фото: %s", e)

    def owner_status(self, cb, data):
        if not self.is_admin(cb["from"]["id"]):
            return self.answer_cb(cb["id"], "Эта кнопка только для мастерицы")
        try:
            _, oid, status = data.split(":")
            oid = int(oid)
        except ValueError:
            return self.answer_cb(cb["id"])
        o = self.db.get_order(oid)
        if not o or status not in CLIENT_NOTES:
            return self.answer_cb(cb["id"], "Заявка не найдена")
        if o["status"] == status:
            return self.answer_cb(cb["id"], "Этот статус уже стоит")
        self.db.set_status(oid, status)
        o = self.db.get_order(oid)
        self.answer_cb(cb["id"], "Статус обновлён")
        msg = cb["message"]
        try:
            self.api.call("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                          text=self.order_text(o), parse_mode="HTML", reply_markup=self.owner_kb(o))
        except APIError as e:
            log.warning("edit failed: %s", e)
        self.notify_client(o, status)

    # ----- персональные данные (ФЗ-152) -----
    def fmt_time(self, iso):
        tz = timezone(timedelta(hours=self.cfg.TIMEZONE_HOURS))
        return datetime.fromisoformat(iso).astimezone(tz).strftime("%d.%m.%Y %H:%M")

    def has_consent(self, uid):
        return self.db.consent_valid(uid, self.cfg.CONSENT_VERSION)

    def ask_consent(self, chat, uid, pending):
        """Согласие показывается отдельным сообщением и принимается отдельным нажатием кнопки."""
        c = self.cfg
        self.db.set_state(uid, "consent", {"pending": pending})
        rows = [[btn("✅ Согласен(на) на обработку данных", "consent:yes")]]
        if c.PRIVACY_URL:
            rows.append([btn("📄 Политика обработки данных", url=c.PRIVACY_URL)])
        rows.append([btn("✖️ Не согласен(на)", "consent:no")])
        text = c.CONSENT_TEXT.format(operator=esc(c.OPERATOR_NAME), contact=esc(c.OPERATOR_CONTACT), days=c.RETENTION_DAYS)
        self.send(chat, text, kb(*rows))

    def answer_consent(self, chat, user, agreed):
        uid = user["id"]
        st = self.db.get_state(uid)
        if not st or st["step"] != "consent":
            return self.send(chat, "Нажмите «Заказать» ещё раз, чтобы увидеть условия.", self.menu(chat))
        self.db.clear_state(uid)
        if not agreed:
            return self.send(
                chat,
                "Без согласия на обработку данных мы не можем принять заявку. Каталог можно смотреть и так. "
                "Если удобнее — свяжитесь напрямую: %s" % esc(self.cfg.OPERATOR_CONTACT),
                self.menu(chat),
            )
        self.db.give_consent(uid, self.cfg.CONSENT_VERSION)
        self.start_order(chat, user, st["data"].get("pending", "custom"))

    def show_privacy(self, chat):
        c = self.cfg
        text = c.PRIVACY_SUMMARY.format(operator=esc(c.OPERATOR_NAME), contact=esc(c.OPERATOR_CONTACT),
                                        days=c.RETENTION_DAYS, place=esc(c.STORAGE_PLACE))
        rows = []
        if c.PRIVACY_URL:
            rows.append([btn("📄 Полная политика", url=c.PRIVACY_URL)])
        rows.append([btn("📋 Мои данные", "mydata"), btn("🗑 Удалить мои данные", "delete")])
        rows.append([btn(MENU_BTN, "menu")])
        self.send(chat, text, kb(*rows))

    def show_mydata(self, chat, uid):
        row = self.db.consent_row(uid)
        orders = self.db.recent_orders(user_id=uid, limit=20)
        if not row and not orders:
            return self.send(chat, "Мы не храним о вас никаких данных.", self.menu(chat))
        if row and not row["revoked_at"]:
            head = "Согласие на обработку: дано %s (версия %s)." % (self.fmt_time(row["given_at"]), esc(row["version"]))
        elif row:
            head = "Согласие отозвано %s." % self.fmt_time(row["revoked_at"])
        else:
            head = "Согласие не давалось."
        self.send(chat, "<b>Что мы храним о вас</b>\n%s\nЗаявок: %d." % (head, len(orders)))
        for o in orders:
            self.send(chat, self.order_text(o))
        self.send(chat, "Удалить все эти данные и отозвать согласие?", kb(
            [btn("🗑 Удалить мои данные", "delete")], [btn(MENU_BTN, "menu")]))

    def confirm_delete(self, chat):
        self.send(chat, "Удалить все ваши данные? Ваши заявки (в том числе ещё не выполненные) будут безвозвратно "
                        "удалены, согласие на обработку будет отозвано.", kb(
            [btn("🗑 Да, удалить", "del:yes")], [btn("Отмена", "menu")]))

    def do_delete(self, chat, uid):
        ids = self.db.delete_user_data(uid)
        self.send(chat, "Готово: ваши данные удалены, согласие отозвано. Если захотите сделать заказ позже — "
                        "просто начните заново.", self.menu(chat))
        if ids:
            note = ("ℹ️ Клиент отозвал согласие на обработку данных. Заявки удалены из базы: %s.\n"
                    "Удалите и связанные сообщения в своём чате с ботом." % ", ".join("№%d" % i for i in ids))
            for admin in sorted(self.admin_ids()):
                self.send(admin, note)

    def housekeeping(self):
        """Автоудаление: заявки старше RETENTION_DAYS и забытые незавершённые диалоги (старше суток)."""
        now = datetime.now(timezone.utc)
        orders = 0
        if self.cfg.RETENTION_DAYS:
            orders = self.db.purge_orders_older(now - timedelta(days=self.cfg.RETENTION_DAYS))
        states = self.db.purge_states_older(now - timedelta(hours=24))
        if orders or states:
            log.info("Очистка: удалено заявок %d, незавершённых диалогов %d", orders, states)
        return orders, states

    def notify_client(self, o, status):
        """Уведомить клиента о смене статуса (для возврата в «новая» уведомления нет)."""
        note = CLIENT_NOTES.get(status)
        if note:
            self.send(o["user_id"], note.format(id=o["id"]), self.menu(o["user_id"]))

    # ----- админ-панель -----
    def show_admin(self, chat):
        s = self.db.stats()
        total = sum(s.values())
        lines = ["<b>🛠 Админ-панель</b>", "Всего заявок: %d" % total]
        lines += ["%s: %d" % (STATUS_LABELS[k], s.get(k, 0)) for k in STATUS_ORDER]
        self.send(chat, "\n".join(lines), kb(
            [btn("🆕 Новые (%d)" % s.get("new", 0), "al:new:0"), btn("📋 Все (%d)" % total, "al:all:0")],
            [btn("✅ Принятые", "al:accepted:0"), btn("❓ Уточнение", "al:clarify:0")],
            [btn("🎁 Готовые", "al:done:0"), btn("❌ Отказ", "al:rejected:0")],
            [btn(MENU_BTN, "menu")],
        ))

    def show_admin_list(self, chat, flt, page):
        if flt not in FILTERS:
            flt = "all"
        status = None if flt == "all" else flt
        total = self.db.count_orders(status)
        if not total:
            return self.send(chat, "<b>%s</b>\nЗаявок нет." % FILTERS[flt], kb([btn("← Админ-панель", "adm")]))
        pages = -(-total // PAGE_SIZE)
        page = min(max(page, 0), pages - 1)
        rows = self.db.list_orders(status, PAGE_SIZE, page * PAGE_SIZE)
        lines = ["<b>%s</b> · стр. %d из %d" % (FILTERS[flt], page + 1, pages)]
        for r in rows:
            lines.append("№%d · %s · %s · %s" % (
                r["id"], STATUS_LABELS[r["status"]].split()[0], esc(r["full_name"]) or "—", esc(r["item"])[:40]))
        lines.append("\nНажмите номер заявки, чтобы открыть её.")
        buttons = [btn("№%d" % r["id"], "ao:%d:%s:%d" % (r["id"], flt, page)) for r in rows]
        markup = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
        nav = []
        if page > 0:
            nav.append(btn("← Назад", "al:%s:%d" % (flt, page - 1)))
        if page < pages - 1:
            nav.append(btn("Вперёд →", "al:%s:%d" % (flt, page + 1)))
        if nav:
            markup.append(nav)
        markup.append([btn("← Админ-панель", "adm")])
        self.send(chat, "\n".join(lines), kb(*markup))

    def admin_order_view(self, oid, flt, page):
        """Текст и кнопки карточки заявки в админ-панели (или None, если заявки нет)."""
        o = self.db.get_order(oid)
        if not o:
            return None, None
        sb = [btn(("• " if o["status"] == s else "") + STATUS_LABELS[s], "as:%d:%s:%s:%d" % (oid, s, flt, page))
              for s in STATUS_ORDER]
        link = "https://t.me/%s" % o["username"] if o["username"] else "tg://user?id=%d" % o["user_id"]
        rows = [sb[0:2], sb[2:4], sb[4:], [btn("💬 Написать клиенту", url=link)]]
        if o["photo_file_id"]:
            rows.append([btn("📷 Показать фото-референс", "ap:%d" % oid)])
        rows.append([btn("🗑 Удалить заявку", "ad:%d:%s:%d" % (oid, flt, page))])
        rows.append([btn("← К списку", "al:%s:%d" % (flt, page)), btn("🛠 Панель", "adm")])
        text = self.order_text(o) + "\n\n<i>Смена статуса уведомит клиента (кроме возврата в «новая»).</i>"
        return text, kb(*rows)

    def show_admin_order(self, chat, oid, flt, page):
        text, markup = self.admin_order_view(oid, flt, page)
        if text is None:
            return self.send(chat, "Заявка №%d не найдена." % oid)
        self.send(chat, text, markup)

    def admin_callback(self, cb, data):
        if not self.is_admin(cb["from"]["id"]):
            return self.answer_cb(cb["id"], "Только для администратора")
        chat = cb["message"]["chat"]["id"]
        parts = data.split(":")
        try:
            if data == "adm":
                self.answer_cb(cb["id"])
                self.show_admin(chat)
            elif parts[0] == "al":
                self.answer_cb(cb["id"])
                self.show_admin_list(chat, parts[1], int(parts[2]))
            elif parts[0] == "ao":
                self.answer_cb(cb["id"])
                self.show_admin_order(chat, int(parts[1]), parts[2], int(parts[3]))
            elif parts[0] == "ap":
                self.answer_cb(cb["id"])
                o = self.db.get_order(int(parts[1]))
                if o and o["photo_file_id"]:
                    try:
                        self.api.call("sendPhoto", chat_id=chat, photo=o["photo_file_id"],
                                      caption="Референс к заявке №%d" % o["id"])
                    except APIError as e:
                        self.send(chat, "Не удалось показать фото: %s" % esc(str(e)))
            elif parts[0] == "ad":
                self.answer_cb(cb["id"])
                oid, flt, page = int(parts[1]), parts[2], int(parts[3])
                self.send(chat, "Удалить заявку №%d безвозвратно? Это удалит и данные клиента из этой заявки." % oid, kb(
                    [btn("🗑 Да, удалить", "ay:%d:%s:%d" % (oid, flt, page))],
                    [btn("Отмена", "ao:%d:%s:%d" % (oid, flt, page))],
                ))
            elif parts[0] == "ay":
                oid, flt, page = int(parts[1]), parts[2], int(parts[3])
                deleted = self.db.delete_order(oid)
                self.answer_cb(cb["id"], "Заявка удалена" if deleted else "Заявка не найдена")
                self.show_admin_list(chat, flt, page)
            elif parts[0] == "as":
                oid, status, flt, page = int(parts[1]), parts[2], parts[3], int(parts[4])
                o = self.db.get_order(oid)
                if not o or status not in STATUS_LABELS:
                    return self.answer_cb(cb["id"], "Заявка не найдена")
                if o["status"] == status:
                    return self.answer_cb(cb["id"], "Этот статус уже стоит")
                self.db.set_status(oid, status)
                self.answer_cb(cb["id"], "Статус обновлён" + ("" if status in CLIENT_NOTES else " (клиент не уведомлён)"))
                self.notify_client(self.db.get_order(oid), status)
                text, markup = self.admin_order_view(oid, flt, page)
                try:
                    self.api.call("editMessageText", chat_id=chat, message_id=cb["message"]["message_id"],
                                  text=text, parse_mode="HTML", reply_markup=markup)
                except APIError as e:
                    log.warning("edit failed: %s", e)
        except (ValueError, IndexError):
            self.answer_cb(cb["id"])

    def show_my_orders(self, chat, uid):
        rows = self.db.recent_orders(user_id=uid, limit=5)
        if not rows:
            return self.send(chat, "У вас пока нет заявок.", self.menu(chat))
        lines = ["<b>Ваши заявки</b>"]
        for r in rows:
            lines.append("№%d · %s · %s" % (r["id"], STATUS_LABELS[r["status"]], esc(r["item"])[:60]))
        self.send(chat, "\n".join(lines), self.menu(chat))


def run():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not config.BOT_TOKEN:
        sys.exit("Не задан BOT_TOKEN (переменная окружения). Токен выдаёт @BotFather.")
    if not config.OWNER_ID and not config.ADMIN_IDS:
        log.warning("Администраторы не заданы: напишите боту /id, затем перезапустите с OWNER_ID=<ваш id> "
                    "(и при необходимости ADMIN_IDS=id1,id2)")
    api = TelegramAPI(config.BOT_TOKEN, config.API_URL)
    bot = Bot(api, DB(config.DB_PATH))
    if "ЗАПОЛНИТЕ" in config.OPERATOR_NAME or "ЗАПОЛНИТЕ" in config.OPERATOR_CONTACT:
        log.warning("В config.py не заполнены данные оператора (OPERATOR_NAME / OPERATOR_CONTACT) — "
                    "до запуска для клиентов заполните их, иначе согласие будет неполным")
    if not config.PRIVACY_URL:
        log.warning("PRIVACY_URL не задан: опубликуйте политику обработки персональных данных и укажите ссылку")
    try:
        api.call("deleteWebhook")
        me = api.call("getMe")
        log.info("Бот запущен: @%s", me.get("username"))
    except APIError as e:
        sys.exit("Не удалось подключиться к Telegram: %s" % e)

    offset = None
    last_cleanup = 0.0
    while True:
        if time.time() - last_cleanup > 3600:  # автоудаление по сроку хранения — раз в час
            last_cleanup = time.time()
            try:
                bot.housekeeping()
            except Exception:
                log.exception("Ошибка автоочистки")
        try:
            # timeout=30 — долгий опрос на стороне Telegram; сокет ждёт чуть дольше (45 с)
            updates = api.call("getUpdates", offset=offset, timeout=30,
                               allowed_updates=["message", "callback_query"])
        except APIError as e:
            log.warning("getUpdates: %s", e)
            time.sleep(3)
            continue
        for upd in updates:
            offset = upd["update_id"] + 1
            try:
                bot.process_update(upd)
            except Exception:
                log.exception("Ошибка при обработке обновления %s", upd.get("update_id"))


if __name__ == "__main__":
    run()
