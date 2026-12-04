"""Проверка сценариев бота без сети: Telegram API заменён имитацией.
Запуск: python3 test_bot.py
"""
import types
import unittest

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
        self.assertIn("Мишка", self.api.sent(CLIENT["id"])[-1]["text"])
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

    def test_group_chats_ignored(self):
        m = msg(CLIENT, "/start")
        m["message"]["chat"]["type"] = "group"
        self.bot.process_update(m)
        self.assertEqual(self.api.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
