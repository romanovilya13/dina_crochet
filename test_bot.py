"""Проверка сценариев бота без сети: Telegram API заменён имитацией.
Запуск: python3 test_bot.py
"""
import os
import sqlite3
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone

import bot as botmod
import config


class FakeAPI:
    def __init__(self):
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "sendPhoto" and params.get("photo") == "BAD":
            raise botmod.APIError("wrong file identifier")
        return {"message_id": len(self.calls)}

    def sent(self, chat_id=None, method="sendMessage"):
        return [p for m, p in self.calls if m == method and (chat_id is None or p.get("chat_id") == chat_id)]


OWNER = 111
CLIENT = {"id": 222, "first_name": "Анна", "username": "anna"}


def make_cfg(**over):
    d = {k: getattr(config, k) for k in dir(config) if k.isupper()}
    d["OWNER_ID"] = OWNER
    d.update(over)
    return types.SimpleNamespace(**d)


def msg(user, text=None, photo=None, caption=None):
    m = {"chat": {"id": user["id"], "type": "private"}, "from": user}
    if text is not None:
        m["text"] = text
    if photo:
        m["photo"] = [{"file_id": "small"}, {"file_id": photo}]
    if caption:
        m["caption"] = caption
    return {"update_id": 1, "message": m}


def cb(user, data, message_id=7):
    return {"update_id": 1, "callback_query": {
        "id": "cb1", "from": user, "data": data,
        "message": {"message_id": message_id, "chat": {"id": user["id"], "type": "private"}}}}


class BotTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.cfg = make_cfg()
        self.db = botmod.DB(":memory:")
        self.bot = botmod.Bot(self.api, self.db, self.cfg)
        self.addCleanup(self.db.conn.close)
        # у тестовых клиентов согласие уже получено (отдельные тесты ниже проверяют сам процесс согласия)
        for uid in (CLIENT["id"], 333):
            self.db.give_consent(uid, self.cfg.CONSENT_VERSION)

    def place_catalog_order(self, user=CLIENT):
        b = self.bot
        b.process_update(cb(user, "order:toy-bunny"))
        b.process_update(msg(user, "молочный и мятный"))
        b.process_update(msg(user, "высота 20 см"))
        b.process_update(cb(user, "dl:month"))
        b.process_update(msg(user, photo="PHOTO_ID", caption="вот такой стиль"))
        b.process_update(cb(user, "ok"))

    def test_full_flow_and_owner_notification(self):
        self.place_catalog_order()
        o = self.db.get_order(1)
        self.assertEqual(o["item"], "Зайка-малыш")
        self.assertEqual(o["colors"], "молочный и мятный")
        self.assertEqual(o["deadline"], "В течение месяца")
        self.assertEqual(o["comment"], "вот такой стиль")
        self.assertEqual(o["photo_file_id"], "PHOTO_ID")
        self.assertIsNone(self.db.get_state(CLIENT["id"]))
        owner_msgs = self.api.sent(OWNER)
        self.assertTrue(any("Заявка №1" in p["text"] for p in owner_msgs))
        markup = owner_msgs[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual(markup[-1][0]["url"], "https://t.me/anna")
        self.assertEqual(len(self.api.sent(OWNER, "sendPhoto")), 1)
        client_texts = [p["text"] for p in self.api.sent(CLIENT["id"])]
        self.assertTrue(any("Заявка №1 отправлена" in t for t in client_texts))

    def test_owner_status_updates_client(self):
        self.place_catalog_order()
        self.bot.process_update(cb({"id": OWNER}, "st:1:accepted", message_id=42))
        self.assertEqual(self.db.get_order(1)["status"], "accepted")
        edit = [p for m, p in self.api.calls if m == "editMessageText"][0]
        self.assertEqual(edit["message_id"], 42)
        self.assertIn("принята", edit["text"])
        self.assertTrue(any("приняла вашу заявку №1" in p["text"] for p in self.api.sent(CLIENT["id"])))

    def test_non_owner_cannot_change_status(self):
        self.place_catalog_order()
        self.bot.process_update(cb(CLIENT, "st:1:done"))
        self.assertEqual(self.db.get_order(1)["status"], "new")

    def test_custom_order_and_skip_comment(self):
        b = self.bot
        b.process_update(cb(CLIENT, "order:custom"))
        b.process_update(msg(CLIENT, "плед в виде облака"))
        b.process_update(msg(CLIENT, "серо-голубой"))
        b.process_update(msg(CLIENT, "1.2 на 1.5 м"))
        b.process_update(cb(CLIENT, "dl:date"))
        b.process_update(msg(CLIENT, "к 25 декабря"))
        b.process_update(cb(CLIENT, "skip"))
        b.process_update(cb(CLIENT, "ok"))
        o = self.db.get_order(1)
        self.assertEqual(o["item"], "Своё изделие: плед в виде облака")
        self.assertEqual(o["deadline"], "к 25 декабря")
        self.assertFalse(o["comment"])

    def test_cancel_clears_state(self):
        self.bot.process_update(cb(CLIENT, "order:toy-bear"))
        self.assertIsNotNone(self.db.get_state(CLIENT["id"]))
        self.bot.process_update(msg(CLIENT, "/cancel"))
        self.assertIsNone(self.db.get_state(CLIENT["id"]))

    def test_rate_limit(self):
        for _ in range(3):
            self.place_catalog_order()
        self.api.calls.clear()
        self.bot.process_update(cb(CLIENT, "order:toy-bunny"))
        self.assertIsNone(self.db.get_state(CLIENT["id"]))
        self.assertIn("несколько заявок", self.api.sent(CLIENT["id"])[0]["text"])

    def test_html_is_escaped(self):
        evil = {"id": 333, "first_name": "<b>Хакер</b>"}
        b = self.bot
        b.process_update(cb(evil, "order:keychain"))
        b.process_update(msg(evil, "<script>alert(1)</script>"))
        b.process_update(msg(evil, "x"))
        b.process_update(cb(evil, "dl:free"))
        b.process_update(cb(evil, "skip"))
        b.process_update(cb(evil, "ok"))
        text = self.api.sent(OWNER)[0]["text"]
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("&lt;b&gt;Хакер", text)
        self.assertEqual(self.api.sent(OWNER)[0]["reply_markup"]["inline_keyboard"][-1][0]["url"], "tg://user?id=333")

    def test_photo_in_text_step_is_rejected_politely(self):
        self.bot.process_update(cb(CLIENT, "order:toy-bunny"))
        self.bot.process_update(msg(CLIENT, photo="P"))
        self.assertEqual(self.db.get_state(CLIENT["id"])["step"], "colors")
        self.assertIn("текстом", self.api.sent(CLIENT["id"])[-1]["text"])

    def test_commands(self):
        b = self.bot
        b.process_update(msg(CLIENT, "/id"))
        self.assertIn("222", self.api.sent(CLIENT["id"])[-1]["text"])
        b.process_update(msg(CLIENT, "/start item_toy-bear"))
        self.assertTrue(any("Мишка" in p["text"] for p in self.api.sent(CLIENT["id"])))
        self.place_catalog_order()
        b.process_update(msg({"id": OWNER}, "/orders"))
        self.assertIn("№1", self.api.sent(OWNER)[-1]["text"])
        b.process_update(msg(CLIENT, "/orders"))  # клиенту список недоступен
        self.assertNotIn("Открытые заявки", self.api.sent(CLIENT["id"])[-1]["text"])
        b.process_update(cb(CLIENT, "my"))
        self.assertIn("№1", self.api.sent(CLIENT["id"])[-1]["text"])

    def test_owner_photo_returns_file_id(self):
        self.bot.process_update(msg({"id": OWNER}, photo="FILE123"))
        self.assertIn("FILE123", self.api.sent(OWNER)[-1]["text"])

    def test_bad_catalog_photo_falls_back_to_text(self):
        self.cfg.CATALOG[0]["photo"] = "BAD"
        try:
            self.bot.process_update(cb(CLIENT, "item:toy-bunny"))
        finally:
            self.cfg.CATALOG[0]["photo"] = ""
        self.assertIn("Зайка-малыш", self.api.sent(CLIENT["id"])[-1]["text"])

    def test_missing_owner_id_does_not_crash(self):
        bot2 = botmod.Bot(self.api, self.db, make_cfg(OWNER_ID=0))
        bot2.process_update(cb(CLIENT, "order:toy-bunny"))
        for t in ("a", "b"):
            bot2.process_update(msg(CLIENT, t))
        bot2.process_update(cb(CLIENT, "dl:free"))
        bot2.process_update(cb(CLIENT, "skip"))
        bot2.process_update(cb(CLIENT, "ok"))
        self.assertEqual(self.db.get_order(1)["status"], "new")

    # ---------- главное меню ----------
    def test_start_sets_persistent_menu_button(self):
        self.bot.process_update(msg(CLIENT, "/start"))
        first = self.api.sent(CLIENT["id"])[0]
        kbd = first["reply_markup"]["keyboard"]
        self.assertEqual(kbd, [[{"text": "🏠 Главное меню"}]])
        self.assertTrue(first["reply_markup"]["is_persistent"])
        self.assertIn("inline_keyboard", self.api.sent(CLIENT["id"])[1]["reply_markup"])

    def test_admin_gets_admin_button(self):
        adm = {"id": OWNER, "first_name": "Дина"}
        self.bot.process_update(msg(adm, "/start"))
        sent = self.api.sent(OWNER)
        self.assertEqual(sent[0]["reply_markup"]["keyboard"][0][1]["text"], "🛠 Админ-панель")
        inline = [b["callback_data"] for row in sent[1]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("adm", inline)
        # обычному клиенту кнопки админки нет
        self.bot.process_update(msg(CLIENT, "/start"))
        inline_c = [b["callback_data"] for row in self.api.sent(CLIENT["id"])[1]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertNotIn("adm", inline_c)

    def test_menu_button_cancels_order_and_shows_menu(self):
        self.bot.process_update(cb(CLIENT, "order:toy-bunny"))
        self.bot.process_update(msg(CLIENT, "🏠 Главное меню"))
        self.assertIsNone(self.db.get_state(CLIENT["id"]))
        self.assertIn("Заявка отменена", self.api.sent(CLIENT["id"])[-1]["text"])
        self.bot.process_update(msg(CLIENT, "🏠 Главное меню"))
        self.assertEqual(self.api.sent(CLIENT["id"])[-1]["text"], "Чем могу помочь?")

    def test_inline_menu_button_on_catalog_and_item(self):
        self.bot.process_update(cb(CLIENT, "cat"))
        self.bot.process_update(cb(CLIENT, "item:toy-bunny"))
        for p in self.api.sent(CLIENT["id"]):
            data = [b["callback_data"] for row in p["reply_markup"]["inline_keyboard"] for b in row]
            self.assertIn("menu", data)

    # ---------- админ-панель ----------
    def test_admin_panel_requires_admin(self):
        self.place_catalog_order()
        self.api.calls.clear()
        self.bot.process_update(msg(CLIENT, "/admin"))
        self.assertNotIn("Админ-панель", self.api.sent(CLIENT["id"])[-1]["text"])
        self.bot.process_update(msg(CLIENT, "🛠 Админ-панель"))
        self.assertNotIn("Админ-панель", self.api.sent(CLIENT["id"])[-1]["text"])
        for data in ("adm", "al:all:0", "ao:1:all:0", "as:1:done:all:0", "ap:1"):
            self.bot.process_update(cb(CLIENT, data))
        self.assertEqual(self.db.get_order(1)["status"], "new")
        self.assertEqual([m for m, _ in self.api.calls if m == "editMessageText"], [])
        self.assertTrue(all("Админ" not in p.get("text", "") for p in self.api.sent(CLIENT["id"])))

    def test_admin_list_open_card_and_change_status(self):
        self.place_catalog_order()
        adm = {"id": OWNER}
        self.bot.process_update(msg(adm, "/admin"))
        self.assertIn("Всего заявок: 1", self.api.sent(OWNER)[-1]["text"])
        self.bot.process_update(cb(adm, "al:all:0"))
        lst = self.api.sent(OWNER)[-1]
        self.assertIn("№1", lst["text"])
        self.assertIn("Анна", lst["text"])
        self.bot.process_update(cb(adm, "ao:1:all:0"))
        card = self.api.sent(OWNER)[-1]
        data = [b.get("callback_data") for row in card["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("as:1:done:all:0", data)
        self.assertIn("ap:1", data)  # есть фото-референс
        # смена статуса: карточка редактируется на месте, клиент уведомлён
        self.api.calls.clear()
        self.bot.process_update(cb(adm, "as:1:done:all:0", message_id=55))
        self.assertEqual(self.db.get_order(1)["status"], "done")
        edit = [p for m, p in self.api.calls if m == "editMessageText"][0]
        self.assertEqual(edit["message_id"], 55)
        self.assertIn("готова", edit["text"])
        self.assertTrue(any("готово" in p["text"] for p in self.api.sent(CLIENT["id"])))
        # исправление ошибки: возврат в «новая» — без уведомления клиента
        self.api.calls.clear()
        self.bot.process_update(cb(adm, "as:1:new:all:0"))
        self.assertEqual(self.db.get_order(1)["status"], "new")
        self.assertEqual(self.api.sent(CLIENT["id"]), [])
        # повторное нажатие на тот же статус ничего не меняет
        self.bot.process_update(cb(adm, "as:1:new:all:0"))
        self.assertEqual(self.api.sent(CLIENT["id"]), [])

    def test_admin_photo_button_and_order_command(self):
        self.place_catalog_order()
        adm = {"id": OWNER}
        self.api.calls.clear()
        self.bot.process_update(cb(adm, "ap:1"))
        self.assertEqual(self.api.sent(OWNER, "sendPhoto")[0]["photo"], "PHOTO_ID")
        self.bot.process_update(msg(adm, "/order 1"))
        self.assertIn("Заявка №1", self.api.sent(OWNER)[-1]["text"])
        self.bot.process_update(msg(adm, "/order 99"))
        self.assertIn("не найдена", self.api.sent(OWNER)[-1]["text"])
        self.bot.process_update(msg(adm, "/order"))
        self.assertIn("Укажите номер", self.api.sent(OWNER)[-1]["text"])

    def test_admin_pagination_and_filters(self):
        for i in range(11):
            self.db.create_order({"id": 900 + i, "first_name": "К%d" % i},
                                 {"item": "Изделие %d" % i, "colors": "c", "details": "d", "deadline": "x"})
        self.db.set_status(11, "done")
        adm = {"id": OWNER}
        self.bot.process_update(cb(adm, "al:all:0"))
        p1 = self.api.sent(OWNER)[-1]
        self.assertIn("стр. 1 из 2", p1["text"])
        nums = [b["text"] for row in p1["reply_markup"]["inline_keyboard"] for b in row if b["text"].startswith("№")]
        self.assertEqual(nums, ["№%d" % n for n in range(11, 3, -1)])
        nav = [b["callback_data"] for row in p1["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("al:all:1", nav)
        self.bot.process_update(cb(adm, "al:all:1"))
        p2 = self.api.sent(OWNER)[-1]
        self.assertIn("стр. 2 из 2", p2["text"])
        self.assertIn("№1 ", p2["text"])
        self.bot.process_update(cb(adm, "al:done:0"))
        self.assertIn("№11", self.api.sent(OWNER)[-1]["text"])
        self.assertNotIn("№10", self.api.sent(OWNER)[-1]["text"])
        self.bot.process_update(cb(adm, "al:rejected:0"))
        self.assertIn("Заявок нет", self.api.sent(OWNER)[-1]["text"])
        # страница за пределами диапазона и мусорные данные не ломают бота
        self.bot.process_update(cb(adm, "al:all:99"))
        self.assertIn("стр. 2 из 2", self.api.sent(OWNER)[-1]["text"])
        for bad in ("al:all:x", "ao:abc", "as:1", "al"):
            self.bot.process_update(cb(adm, bad))

    def test_multiple_admins_via_admin_ids(self):
        cfg = make_cfg(ADMIN_IDS=[777])
        bot2 = botmod.Bot(self.api, self.db, cfg)
        for upd in [cb(CLIENT, "order:toy-bunny"), msg(CLIENT, "a"), msg(CLIENT, "b"),
                    cb(CLIENT, "dl:free"), cb(CLIENT, "skip"), cb(CLIENT, "ok")]:
            bot2.process_update(upd)
        self.assertEqual(len(self.api.sent(OWNER)), 1)
        self.assertEqual(len(self.api.sent(777)), 1)
        # второй админ тоже может менять статусы
        bot2.process_update(cb({"id": 777}, "as:1:accepted:all:0"))
        self.assertEqual(self.db.get_order(1)["status"], "accepted")

    def test_group_chats_ignored(self):
        m = msg(CLIENT, "/start")
        m["message"]["chat"]["type"] = "group"
        self.bot.process_update(m)
        self.assertEqual(self.api.calls, [])


NEWBIE = {"id": 555, "first_name": "Ольга", "username": "olga"}


class PersonalDataTest(unittest.TestCase):
    """ФЗ-152: согласие, права пользователя, срок хранения, локализация."""

    def setUp(self):
        self.api = FakeAPI()
        self.cfg = make_cfg(PRIVACY_URL="https://example.ru/privacy", OPERATOR_NAME="Иванова Дина",
                            OPERATOR_CONTACT="@dina_help")
        self.db = botmod.DB(":memory:")
        self.bot = botmod.Bot(self.api, self.db, self.cfg)
        self.addCleanup(self.db.conn.close)

    def texts(self, uid):
        return [p["text"] for p in self.api.sent(uid)]

    def fill_order(self, user=NEWBIE, what="toy-bunny"):
        b = self.bot
        b.process_update(cb(user, "order:" + what))
        return b

    def finish_order(self, user=NEWBIE):
        b = self.bot
        b.process_update(msg(user, "белый"))
        b.process_update(msg(user, "20 см"))
        b.process_update(cb(user, "dl:free"))
        b.process_update(cb(user, "skip"))
        b.process_update(cb(user, "ok"))

    def test_consent_required_before_any_data_is_collected(self):
        self.fill_order()
        last = self.api.sent(NEWBIE["id"])[-1]
        self.assertIn("Согласие на обработку персональных данных", last["text"])
        self.assertIn("Иванова Дина", last["text"])          # оператор
        self.assertIn("@dina_help", last["text"])            # контакты
        self.assertIn("365", last["text"])                   # срок
        self.assertIn("/delete", last["text"])               # способ отзыва
        data = [b.get("callback_data") or b.get("url") for row in last["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(data, ["consent:yes", "https://example.ru/privacy", "consent:no"])
        self.assertEqual(self.db.get_state(NEWBIE["id"])["step"], "consent")
        self.assertIsNone(self.db.consent_row(NEWBIE["id"]))  # молчание и текст — не согласие

    def test_typing_instead_of_pressing_button_is_not_consent(self):
        self.fill_order()
        self.bot.process_update(msg(NEWBIE, "да, согласна"))
        self.assertIsNone(self.db.consent_row(NEWBIE["id"]))
        self.assertIn("Нажмите «Согласен(на)»", self.texts(NEWBIE["id"])[-1])

    def test_consent_yes_is_logged_and_order_continues(self):
        self.fill_order()
        self.bot.process_update(cb(NEWBIE, "consent:yes"))
        row = self.db.consent_row(NEWBIE["id"])
        self.assertEqual(row["version"], self.cfg.CONSENT_VERSION)
        self.assertTrue(row["given_at"])
        self.assertIsNone(row["revoked_at"])
        self.assertEqual(self.db.get_state(NEWBIE["id"])["step"], "colors")
        self.finish_order()
        self.assertEqual(self.db.get_order(1)["user_id"], NEWBIE["id"])
        # второй заказ — без повторного запроса согласия
        self.api.calls.clear()
        self.fill_order(what="toy-bear")
        self.assertEqual(self.db.get_state(NEWBIE["id"])["step"], "colors")

    def test_consent_no_blocks_order_and_stores_nothing(self):
        self.fill_order()
        self.bot.process_update(cb(NEWBIE, "consent:no"))
        self.assertIsNone(self.db.get_state(NEWBIE["id"]))
        self.assertIsNone(self.db.consent_row(NEWBIE["id"]))
        self.assertIn("не можем принять заявку", self.texts(NEWBIE["id"])[-1])
        self.assertEqual(self.db.count_orders(), 0)

    def test_new_consent_version_asks_again(self):
        self.db.give_consent(NEWBIE["id"], "старая-версия")
        self.fill_order()
        self.assertEqual(self.db.get_state(NEWBIE["id"])["step"], "consent")

    def test_stale_consent_button_without_dialog_does_nothing_harmful(self):
        self.bot.process_update(cb(NEWBIE, "consent:yes"))
        self.assertIsNone(self.db.consent_row(NEWBIE["id"]))

    def test_privacy_summary(self):
        self.bot.process_update(msg(NEWBIE, "/privacy"))
        p = self.api.sent(NEWBIE["id"])[-1]
        self.assertIn("Иванова Дина", p["text"])
        self.assertIn("территории Российской Федерации", p["text"])
        self.assertIn("/delete", p["text"])
        urls = [b.get("url") for row in p["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("https://example.ru/privacy", urls)

    def test_menu_has_privacy_button_and_welcome_mentions_it(self):
        self.bot.process_update(msg(NEWBIE, "/start"))
        sent = self.api.sent(NEWBIE["id"])
        self.assertIn("/privacy", sent[0]["text"])
        data = [b["callback_data"] for row in sent[1]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("priv", data)

    def test_mydata_shows_only_own_data(self):
        self.db.give_consent(NEWBIE["id"], self.cfg.CONSENT_VERSION)
        self.db.give_consent(CLIENT["id"], self.cfg.CONSENT_VERSION)
        self.fill_order()
        self.finish_order()
        self.fill_order(CLIENT)
        self.finish_order(CLIENT)
        self.api.calls.clear()
        self.bot.process_update(msg(NEWBIE, "/mydata"))
        joined = "\n".join(self.texts(NEWBIE["id"]))
        self.assertIn("Согласие на обработку: дано", joined)
        self.assertIn("Ольга", joined)
        self.assertNotIn("Анна", joined)
        self.assertIn("Заявок: 1", joined)

    def test_mydata_when_nothing_stored(self):
        self.bot.process_update(msg(NEWBIE, "/mydata"))
        self.assertIn("не храним о вас никаких данных", self.texts(NEWBIE["id"])[-1])

    def test_delete_removes_everything_revokes_consent_and_warns_admin(self):
        self.db.give_consent(NEWBIE["id"], self.cfg.CONSENT_VERSION)
        self.fill_order()
        self.finish_order()
        self.fill_order(what="toy-bear")          # незавершённый диалог тоже должен исчезнуть
        self.api.calls.clear()
        self.bot.process_update(msg(NEWBIE, "/delete"))
        self.assertEqual(self.db.count_orders(), 1)   # пока только запрос подтверждения
        self.bot.process_update(cb(NEWBIE, "del:yes"))
        self.assertEqual(self.db.count_orders(), 0)
        self.assertIsNone(self.db.get_state(NEWBIE["id"]))
        self.assertIsNotNone(self.db.consent_row(NEWBIE["id"])["revoked_at"])
        self.assertFalse(self.bot.has_consent(NEWBIE["id"]))
        note = self.api.sent(OWNER)[-1]["text"]
        self.assertIn("№1", note)
        self.assertNotIn("Ольга", note)   # в уведомлении админу персональных данных нет
        # после отзыва новый заказ снова требует согласия
        self.fill_order()
        self.assertEqual(self.db.get_state(NEWBIE["id"])["step"], "consent")

    def test_delete_requires_confirmation(self):
        self.db.give_consent(NEWBIE["id"], self.cfg.CONSENT_VERSION)
        self.fill_order()
        self.finish_order()
        self.bot.process_update(msg(NEWBIE, "/delete"))
        self.bot.process_update(cb(NEWBIE, "menu"))
        self.assertEqual(self.db.count_orders(), 1)

    def test_delete_affects_only_the_caller(self):
        for u in (NEWBIE, CLIENT):
            self.db.give_consent(u["id"], self.cfg.CONSENT_VERSION)
            self.fill_order(u)
            self.finish_order(u)
        self.bot.process_update(cb(NEWBIE, "del:yes"))
        left = self.db.list_orders()
        self.assertEqual([o["user_id"] for o in left], [CLIENT["id"]])
        self.assertTrue(self.bot.has_consent(CLIENT["id"]))

    def test_retention_purges_old_orders_and_stale_dialogs(self):
        for u in (NEWBIE, CLIENT):
            self.db.give_consent(u["id"], self.cfg.CONSENT_VERSION)
            self.fill_order(u)
            self.finish_order(u)
        old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
        self.db.conn.execute("UPDATE orders SET created_at=? WHERE id=1", (old,))
        stale = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        self.db.set_state(777, "colors", {"item": "x"})
        self.db.conn.execute("UPDATE state SET updated_at=? WHERE user_id=777", (stale,))
        self.db.set_state(888, "colors", {"item": "fresh"})
        self.db.conn.commit()
        self.assertEqual(self.bot.housekeeping(), (1, 1))
        self.assertIsNone(self.db.get_order(1))
        self.assertIsNotNone(self.db.get_order(2))
        self.assertIsNone(self.db.get_state(777))
        self.assertIsNotNone(self.db.get_state(888))

    def test_retention_disabled_with_zero(self):
        bot2 = botmod.Bot(self.api, self.db, make_cfg(RETENTION_DAYS=0))
        self.db.give_consent(NEWBIE["id"], self.cfg.CONSENT_VERSION)
        self.fill_order()
        self.finish_order()
        self.db.conn.execute("UPDATE orders SET created_at='2000-01-01T00:00:00+00:00'")
        self.db.conn.commit()
        self.assertEqual(bot2.housekeeping()[0], 0)
        self.assertEqual(self.db.count_orders(), 1)

    # ----- администратор и удаление -----
    def test_admin_can_delete_single_order_with_confirmation(self):
        self.db.give_consent(NEWBIE["id"], self.cfg.CONSENT_VERSION)
        self.fill_order()
        self.finish_order()
        adm = {"id": OWNER}
        self.bot.process_update(cb(adm, "ao:1:all:0"))
        card = self.api.sent(OWNER)[-1]
        data = [b.get("callback_data") for row in card["reply_markup"]["inline_keyboard"] for b in row]
        self.assertIn("ad:1:all:0", data)
        self.bot.process_update(cb(adm, "ad:1:all:0"))
        self.assertEqual(self.db.count_orders(), 1)            # подтверждения ещё не было
        self.assertIn("безвозвратно", self.api.sent(OWNER)[-1]["text"])
        self.bot.process_update(cb(adm, "ay:1:all:0"))
        self.assertEqual(self.db.count_orders(), 0)

    def test_admin_forget_by_telegram_id(self):
        self.db.give_consent(NEWBIE["id"], self.cfg.CONSENT_VERSION)
        self.fill_order()
        self.finish_order()
        self.bot.process_update(msg({"id": OWNER}, "/forget 555"))
        self.assertEqual(self.db.count_orders(), 0)
        self.assertIsNotNone(self.db.consent_row(555)["revoked_at"])
        self.bot.process_update(msg({"id": OWNER}, "/forget"))
        self.assertIn("Укажите Telegram ID", self.api.sent(OWNER)[-1]["text"])

    def test_non_admin_cannot_delete_orders_or_forget_users(self):
        self.db.give_consent(NEWBIE["id"], self.cfg.CONSENT_VERSION)
        self.fill_order()
        self.finish_order()
        self.bot.process_update(cb(CLIENT, "ay:1:all:0"))
        self.bot.process_update(cb(CLIENT, "ad:1:all:0"))
        self.bot.process_update(msg(CLIENT, "/forget 555"))
        self.assertEqual(self.db.count_orders(), 1)
        self.assertTrue(self.bot.has_consent(NEWBIE["id"]))

    # ----- инфраструктура -----
    def test_api_base_url_override(self):
        self.assertEqual(botmod.TelegramAPI("T").base, "https://api.telegram.org/botT/")
        self.assertEqual(botmod.TelegramAPI("T", "https://tg-proxy.example.ru/").base,
                         "https://tg-proxy.example.ru/botT/")

    def test_old_database_is_migrated(self):
        path = os.path.join(tempfile.mkdtemp(), "old.db")
        con = sqlite3.connect(path)
        con.executescript("CREATE TABLE state(user_id INTEGER PRIMARY KEY, step TEXT NOT NULL, data TEXT NOT NULL);"
                          "INSERT INTO state VALUES(1,'colors','{}');")
        con.commit()
        con.close()
        db = botmod.DB(path)
        self.addCleanup(db.conn.close)
        db.set_state(2, "colors", {})
        self.assertEqual(db.purge_states_older(datetime.now(timezone.utc) - timedelta(hours=1)), 1)  # старая запись без времени
        self.assertIsNotNone(db.get_state(2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
