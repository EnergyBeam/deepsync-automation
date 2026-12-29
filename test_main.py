"""Все тесты работают без сети, даже если на машине настроена отправка."""

import csv
import io
import json
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import bot
import main
from sales import ACTIONS, Day, analyze, read_sales, render

CSV = main.ROOT / "data/sales.csv"
with CSV.open(encoding="utf-8-sig", newline="") as sample:
    LAST_DATE = max(row["date"] for row in csv.DictReader(sample))
EXPECTED = {"BOX-01": "inbound", "CANDLE-02": "queries", "TOWEL-03": "price"}


class SalesTests(unittest.TestCase):
    def test_sample(self):
        day, count, alerts = read_sales(CSV)
        self.assertEqual((day.isoformat(), count), (LAST_DATE, 12))
        self.assertEqual([a.sku for a in alerts], list(EXPECTED))
        text = render(day, count, alerts, {})
        for value in ("1,5 дня", "18%", "6 600 ₽ из 30 000 ₽", "22%", "−40%"):
            self.assertIn(value, text)
        self.assertEqual(text.count("BOX-01"), 1)
        self.assertEqual(alerts[0].choices, ("inbound",))

    def test_only_recommendations_have_highlighted_blocks(self):
        day, count, alerts = read_sales(CSV)
        alerts[0].name = "Набор <2> & крышки"
        alerts[0].facts = "Запас < 7 дней."
        text = render(day, count, alerts, EXPECTED, html=True)
        doc = ET.fromstring(f"<report>{text}</report>")
        self.assertEqual([b.text for b in doc.findall("blockquote/b")],
                         [ACTIONS[EXPECTED[a.sku]] for a in alerts])
        self.assertEqual("".join(doc.itertext()), render(day, count, alerts, EXPECTED))
        self.assertNotIn("<blockquote>", render(day, count, [], {}, html=True))

    def test_aggregate_ratio_not_mean_of_percentages(self):
        vase = [Day(2, 1000, 400, 78), Day(8, 4000, 400, 70), Day(10, 5000, 500, 60)]
        self.assertIsNone(analyze("VASE-04", "", vase))  # 13%, а не 20%

    def test_boundaries_and_small_samples(self):
        self.assertIsNone(analyze("TRAY", "", [Day(10, 1000, 150, 70)] * 3))
        self.assertIsNone(analyze("MUG", "", [Day(n, 100, 0, 40) for n in (2, 2, 1)]))
        drop = analyze("DROP", "", [Day(n, 100, 0, 100) for n in (10, 10, 7)])
        self.assertIn("−30%", drop.facts)

    def test_zeros(self):
        self.assertIsNone(analyze("A", "", [Day(0, 0, 0, 50)] * 3))
        spent = analyze("B", "", [Day(0, 0, 100, 50)] * 3)
        self.assertIn("300 ₽", spent.facts)
        self.assertNotIn("%", spent.facts)
        out = analyze("C", "", [Day(10, 500, 0, 40)] * 2 + [Day(0, 0, 0, 0)])
        self.assertEqual(out.facts, "Товар закончился.")
        self.assertEqual(out.choices, ("restock",))

    def test_delivery_keeps_ad_warning(self):
        days = [Day(10, 6000, 900, 35), Day(9, 5400, 1150, 26), Day(11, 6600, 1190, 70)]
        alert = analyze("BOX-01", "", days)
        self.assertIn("18%", alert.facts)
        self.assertNotIn("Осталось", alert.facts)
        self.assertNotIn("inbound", alert.choices)
        self.assertEqual(alert.choices, ("queries",))

    def test_bids_require_a_new_daily_high(self):
        falling = [Day(10, 6000, 900, 35), Day(9, 5400, 1150, 26), Day(11, 6600, 1190, 70)]
        rising = [Day(25, 10000, 2100, 290), Day(24, 9600, 2400, 266), Day(26, 10400, 6000, 240)]
        with self.assertRaisesRegex(ValueError, "BOX-01"):
            main.validate_actions('{"BOX-01":"bids"}', [analyze("BOX-01", "", falling)])
        actions = {"CANDLE-02": "bids"}
        self.assertEqual(main.validate_actions(json.dumps(actions), [analyze("CANDLE-02", "", rising)]), actions)

    def test_damaged_csv(self):
        lines = CSV.read_text(encoding="utf-8").splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.csv"
            for rows in [lines[:-1], lines + lines[1:2], [lines[0], lines[1].replace(",10,", ",-1,")]]:
                path.write_text("\n".join(rows), encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_sales(path)

    def test_invalid_model_answers(self):
        alerts = read_sales(CSV)[2]
        valid = json.dumps(EXPECTED)
        for text in ("", "[]", "{}", valid.replace("BOX-01", "FAKE"), valid.replace("inbound", "bids"),
                     valid.replace("price", "купить 200 штук"), '{"BOX-01":"inbound",' + valid[1:]):
            with self.subTest(text=text), self.assertRaises(ValueError):
                main.validate_actions(text, alerts)


def response(data, status=200):
    return Mock(status=status, read=lambda: json.dumps(data).encode())


def model_response(actions):
    part = {"text": json.dumps(actions)}
    return response({"candidates": [{"finishReason": "STOP", "content": {"parts": [part]}}]})


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        shutil.copy(main.ROOT / "prompt.md", self.root)
        self.path = self.root / "reports" / f"{LAST_DATE}.txt"
        self.env = {"GEMINI_API_KEY": "test-key", "TELEGRAM_BOT_TOKEN": "test-token",
                    "TELEGRAM_CHAT_ID": "123"}
        self.sent = response({"ok": True, "result": {"message_id": 42}})

    def run_cli(self, mode, responses=(), csv=CSV):
        self.output = io.StringIO()
        with (patch.object(main, "ROOT", self.root), patch.object(main, "settings", return_value=self.env),
              patch("sys.argv", ["main.py", "--csv", str(csv), mode]),
              patch("http.client.HTTPSConnection") as https,
              redirect_stdout(self.output), redirect_stderr(self.output)):
            self.http = https.return_value
            self.http.getresponse.side_effect = responses
            return main.main()

    def test_dry_run_never_calls_api(self):
        self.assertEqual(self.run_cli("--dry-run"), 0)
        self.http.request.assert_not_called()
        self.assertTrue(self.path.exists())

    def test_chat_lookup_does_not_guess_recipient(self):
        self.env.pop("TELEGRAM_CHAT_ID")
        private = {"message": {"chat": {"type": "private", "id": 123}, "text": "/start"}}
        other = {"message": {"chat": {"type": "private", "id": 456}, "text": "/start"}}
        self.run_cli("--chat-id", [response({"ok": True, "result": [private]})])
        self.assertIn("TELEGRAM_CHAT_ID=123", self.output.getvalue())
        with self.assertRaises(ValueError):
            self.run_cli("--chat-id", [response({"ok": True, "result": [private, other]})])

    def test_existing_chat_does_not_compete_with_polling(self):
        chat = {"type": "private", "id": 123}
        self.run_cli("--chat-id", [response({"ok": True, "result": chat})])
        self.assertIn("TELEGRAM_CHAT_ID=123", self.output.getvalue())
        self.assertTrue(self.http.request.call_args.args[1].endswith("/getChat"))

    def test_only_top_three_go_to_chat(self):
        extra = self.root / "more.csv"
        data = CSV.read_text(encoding="utf-8").replace("VASE-04,10,5000,500,60", "VASE-04,10,5000,500,0")
        extra.write_text(data, encoding="utf-8")
        self.run_cli("--dry-run", csv=extra)
        short = self.path.read_text(encoding="utf-8")
        self.assertLess(short.index("VASE-04"), short.index("BOX-01"))
        self.assertNotIn("TOWEL-03", short)
        self.assertIn("TOWEL-03", self.path.with_name(f"{LAST_DATE}-all.txt").read_text(encoding="utf-8"))

    def test_gemini_preview_never_delivers(self):
        self.assertEqual(self.run_cli("--gemini", [model_response(EXPECTED)]), 0)
        self.http.request.assert_called_once()
        self.assertEqual(self.run_cli("--gemini", [response({}, 429)]), 1)
        self.http.request.assert_called_once()

    def test_no_keys(self):
        self.env.clear()
        self.assertEqual(self.run_cli("--gemini"), 1)
        self.http.request.assert_not_called()
        with self.assertRaisesRegex(ValueError, "TELEGRAM_BOT_TOKEN"):
            self.run_cli("--send")
        self.http.request.assert_not_called()

    def test_model_to_telegram(self):
        spike = self.root / "spike.csv"
        sample = CSV.read_text(encoding="utf-8")
        spike.write_text(sample.replace("10400,2100,240", "10400,6000,240"), encoding="utf-8")
        actions = {**EXPECTED, "CANDLE-02": "bids"}
        self.assertEqual(self.run_cli("--send", [model_response(actions), self.sent], spike), 0)
        ai, tg = self.http.request.call_args_list
        self.assertIn(":generateContent", ai.args[1])
        self.assertEqual(ai.args[3]["x-goog-api-key"], "test-key")
        self.assertNotIn("VASE-04", ai.args[2].decode())
        self.assertIn("57.69", ai.args[2].decode())
        self.assertEqual(tg.args[1], "/bottest-token/sendMessage")
        payload = json.loads(tg.args[2])
        self.assertEqual(payload["parse_mode"], "HTML")
        message = payload["text"]
        doc = ET.fromstring(f"<report>{message}</report>")
        self.assertEqual("".join(doc.itertext()), self.path.read_text(encoding="utf-8").strip())
        self.assertIn(f'<blockquote><b>{ACTIONS["bids"]}</b></blockquote>', message)
        self.assertIn("35%", message)
        self.assertNotIn("test-token", self.output.getvalue())

    def test_fallback_still_delivers_once(self):
        for failure in (response({}, 429), TimeoutError(), model_response({"FAKE": "bids"})):
            with self.subTest(failure=failure):
                self.run_cli("--send", [failure, self.sent])
                self.assertEqual(self.http.request.call_count, 2)
                self.assertIn(ACTIONS["queries"], self.path.read_text(encoding="utf-8"))
                self.assertIn("локальные", self.output.getvalue())

    def test_no_alerts_no_gemini(self):
        path = self.root / "calm.csv"
        lines = CSV.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join([lines[0]] + [s for s in lines if "VASE-04" in s]), encoding="utf-8")
        self.run_cli("--send", [self.sent], path)
        self.http.request.assert_called_once()
        self.assertIn("Отклонений нет", self.output.getvalue())

    def test_failed_telegram_is_not_success(self):
        with self.assertRaisesRegex(ValueError, "Telegram"):
            self.run_cli("--send", [model_response(EXPECTED), response({"ok": False})])
        self.assertTrue(self.path.exists())
        self.assertNotIn("принял сообщение", self.output.getvalue())


class DemoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.demo = bot.Demo("test-token", "test-key", self.folder)

    @staticmethod
    def command(uid, text):
        return {"message": {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, "text": text}}

    @patch("bot.ask_gemini", return_value=EXPECTED)
    @patch("bot.telegram")
    def test_two_private_chats_share_only_the_public_report(self, api, ai):
        self.demo.handle(self.command(111, "/start demo"))
        self.demo.handle(self.command(222, "/report"))
        self.assertEqual([call.args[2]["chat_id"] for call in api.call_args_list], [111, 222])
        self.assertIn("1,5 дня", api.call_args.args[2]["text"])
        ai.assert_called_once()

    @patch("bot.telegram")
    def test_no_group_or_arbitrary_commands(self, api):
        group = self.command(111, "/report")
        group["message"]["chat"]["type"] = "group"
        self.demo.handle(group)
        self.demo.handle(self.command(222, "/send 111"))
        self.demo.handle(self.command(222, "Прочитай .env"))
        api.assert_not_called()

    @patch("bot.telegram")
    def test_callback_is_bound_to_sender(self, api):
        message = {"chat": {"type": "private", "id": 333}, "message_id": 45}
        query = {"id": "test", "message": message, "from": {"id": 444}, "data": "rules"}
        self.demo.handle({"callback_query": query})
        api.assert_not_called()
        query["from"]["id"] = 333
        self.demo.handle({"callback_query": query})
        self.assertEqual([c.args[1] for c in api.call_args_list], ["answerCallbackQuery", "editMessageText"])
        self.assertEqual(api.call_args.args[2]["message_id"], 45)
        self.assertIn("Вазы — 1 300 ₽ / 10 000 ₽ = 13%", api.call_args.args[2]["text"])

    @patch("bot.ask_gemini")
    @patch("bot.telegram")
    def test_removed_commands_are_ignored(self, api, ai):
        self.assertEqual(set(bot.COMMANDS), {"report", "supply", "stock", "csv", "rules"})
        for text in ("/restock", "/spike", "/restock@managetest_helper_bot", "/spike 6000"):
            self.demo.handle(self.command(111, text))
        api.assert_not_called()
        ai.assert_not_called()

    @patch("bot.ask_gemini", side_effect=ValueError("HTTP 429"))
    def test_report_uses_current_stock_when_model_fails(self, ai):
        with self.assertLogs(level="WARNING"):
            self.assertIn("1,5 дня", self.demo.report(111))
            self.assertIn(ACTIONS["inbound"], self.demo.report(111))
            self.demo.inventory.receive(111, "msg:2", "BOX-01", 55)
            self.assertIn("На складе 70 шт.", self.demo.report(111))
            self.assertNotIn("1,5 дня", self.demo.report(111))
            self.assertIn("1,5 дня", self.demo.report(222))
            self.assertNotIn("Gemini", self.demo.report(111))
        self.assertEqual(ai.call_count, 2)


class SupplyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.demo = bot.Demo("test-token", "test-key", self.folder)
        self.api = Mock(side_effect=lambda token, method, data: data)
        for target, mock in (("bot.telegram", self.api), ("bot.ask_gemini", Mock(return_value={}))):
            swap = patch(target, mock)
            swap.start()
            self.addCleanup(swap.stop)

    def send(self, text, mid=1, uid=123):
        update = DemoTests.command(uid, text)
        update["message"]["message_id"] = mid
        return self.demo.handle(update)

    def click(self, data, uid=123):
        return self.demo.handle({"callback_query": {
            "id": "test", "from": {"id": uid}, "data": data,
            "message": {"chat": {"id": uid, "type": "private"}, "message_id": 42}}})

    def replace_export(self, dates, updates=None):
        source = self.folder / "sales.csv"
        with CSV.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        mapping = dict(zip(sorted({r["date"] for r in rows}), dates))
        for row in rows:
            row["date"] = mapping[row["date"]]
            if updates:
                row.update(updates.get((row["sku"], row["date"]), {}))
        with source.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(reversed(rows))
        self.demo.inventory.source = source

    def test_dates_and_numbers_follow_replaced_csv(self):
        self.replace_export(["2028-02-27", "2028-02-28", "2028-02-29"], {
            ("TOWEL-03", "2028-02-29"): {"orders": 8},
            ("CANDLE-02", "2028-02-29"): {"ad_spend": 6000},
            ("BOX-01", "2028-02-29"): {"stock": 35},
        })
        self.assertIn("29.02.2028", self.send("/start")["text"])
        self.assertIn("Остатки на 29 февраля 2028", self.send("/stock")["text"])
        rules = self.click("rules")["text"]
        for value in ("27–29 февраля 2028", "27 и 28 февраля", "29 февраля — 8 (−60%)",
                      "10 500 ₽ / 30 000 ₽ = 35%", "Запас в днях — 3,5"):
            self.assertIn(value, rules)
        self.assertIn("−60%", self.send("/report")["text"])

    def test_new_year_and_delivery_history(self):
        self.replace_export(["2027-12-31", "2028-01-01", "2028-01-02"])
        self.assertIn("31 декабря 2027 – 2 января 2028", self.send("/rules")["text"])
        self.assertIn("31 декабря и 1 января", self.send("/rules")["text"])
        self.assertIn("02.01.2028", self.send("поставка полотенца 50", 2)["text"])
        path, stock = self.demo.inventory.table(123)
        self.assertEqual(stock["TOWEL-03"], 272)
        self.assertIn("2028-01-02,TOWEL-03,12,6000,480,272", path.read_text(encoding="utf-8-sig"))
        self.replace_export(["2028-01-30", "2028-01-31", "2028-02-01"])
        self.assertIn("30 января – 1 февраля 2028", self.click("rules")["text"])
        self.assertIn("Полотенца — 222 шт.", self.click("stock")["text"])
        self.assertIn("01.02.2028", self.send("/report")["text"])
        self.replace_export(["2027-12-31", "2028-01-01", "2028-01-02"])
        self.assertIn("Полотенца — 272 шт.", self.send("/stock")["text"])

    def test_replacing_csv_expires_pending_quantity(self):
        self.replace_export(["2028-01-01", "2028-01-02", "2028-01-03"])
        button = self.click("pick:BOX-01")["reply_markup"]["inline_keyboard"][0][1]
        self.replace_export(["2028-01-02", "2028-01-03", "2028-01-04"])
        self.assertIsNone(self.click(button["callback_data"]))
        self.assertIn("Контейнеры — 15 шт.", self.send("/stock")["text"])

    def test_invalid_export_blocks_delivery_until_fixed(self):
        self.replace_export(["2028-05-01", "2028-05-02", "2028-05-04"])
        with self.assertLogs(level="WARNING"):
            self.assertIn("Проверьте данные", self.send("поставка полотенца 50", 2)["text"])
        self.assertEqual(self.demo.inventory.table(123)[1]["TOWEL-03"], 222)
        self.replace_export(["2028-05-02", "2028-05-03", "2028-05-04"])
        self.assertIn("4 мая 2028", self.send("/stock")["text"])
        self.assertIn("Полотенца — 222 шт.", self.send("/stock")["text"])

    def test_delivery_updates_only_last_stock_and_persists(self):
        original = CSV.read_bytes()
        reply = self.send("поставка полотенца 50 штук")
        self.assertIn("222 + 50 = 272 шт.", reply["text"])
        self.assertIn("−40%", reply["text"])
        self.demo = bot.Demo("test-token", "test-key", self.folder)
        path, stock = self.demo.inventory.table(123)
        self.assertEqual(stock["TOWEL-03"], 272)
        with path.open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), 36)
        self.assertEqual([r["stock"] for r in rows if r["sku"] == "TOWEL-03"], ["256", "234", "272"])
        self.assertEqual(sum(int(r["received"]) for r in rows), 50)
        self.assertEqual(CSV.read_bytes(), original)
        self.assertIn("272 шт.", self.send("/report")["text"])
        self.assertIn("272 шт.", self.send("/rules")["text"])
        self.assertIn("Полотенца — 272 шт.", self.send("/stock")["text"])
        self.assertIn("Полотенца — 222 шт.", self.send("/stock", uid=456)["text"])

    def test_replay_and_new_message(self):
        self.send("Поставка: полотенец 50 шт.")
        self.send("Поставка: полотенец 50 шт.")
        self.send("поставка 3 полотенца", 2)
        reply = self.send("/supply towel-03 7шт", 3)
        self.assertIn("275 + 7 = 282 шт.", reply["text"])
        self.assertEqual(self.demo.inventory.table(123)[1]["TOWEL-03"], 282)

    def test_report_buttons_and_calculations(self):
        menu = self.send("/start")["reply_markup"]["inline_keyboard"]
        self.assertEqual([b["callback_data"] for row in menu for b in row],
                         ["supply", "stock", "csv", "rules"])
        rules = self.click("rules")
        self.assertIn("6 600 ₽ / 30 000 ₽ = 22%", rules["text"])
        self.assertEqual(self.click("rules:report")["text"], rules["text"])
        back = rules["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(self.click(back)["reply_markup"]["inline_keyboard"], menu)

    def test_recommendations_stay_highlighted_after_delivery_and_navigation(self):
        for reply in (self.send("/start"), self.send("/report"),
                      self.send("поставка контейнеры 55", 2), self.click("report")):
            self.assertEqual(reply["parse_mode"], "HTML")
            self.assertEqual(reply["text"].count("<blockquote><b>"), 3)
            self.assertIn(f'<blockquote><b>{ACTIONS["queries"]}</b></blockquote>', reply["text"])
        self.assertNotIn("<blockquote>", self.click("rules")["text"])

    def test_old_buttons_only_offer_return_to_report(self):
        for data in ("examples", "restock", "spike", "rules:restock", "rules:spike"):
            result = self.click(data)
            self.assertEqual(self.api.call_args.args[1], "editMessageReplyMarkup")
            self.assertEqual(result["reply_markup"]["inline_keyboard"], [[bot.button("К сводке", "report")]])
        self.assertEqual(self.demo.inventory.table(123)[0], CSV)

    def test_stock_warning_and_report_refresh(self):
        self.assertIn("1,5 дня", self.send("/start")["text"])
        result = self.send("поставка контейнеры 55", 2)["text"]
        self.assertNotIn("1,5 дня", result)
        self.assertIn("18% при цели 15%", result)
        self.assertIn("На складе 70 шт.", self.send("/report")["text"])
        self.assertIn("На складе 70 шт.", self.send("/rules")["text"])
        self.assertIn("На складе 70 шт.", self.click("rules")["text"])
        self.assertIn("1,5 дня", self.send("/report", uid=456)["text"])
        self.assertEqual(self.demo.inventory.table(123)[1]["BOX-01"], 70)

    def test_invalid_supply_never_changes_stock(self):
        for text in ("поставка конфеты 40", "Поставка полотенца -2", "поставка полотенца 0",
                     "поставка кружки 3.5", "поставка полотенца 2 и часы 3", "поставка ../test 1"):
            with self.subTest(text=text):
                self.assertNotIn("поставка принята", self.send(text)["text"])
        self.assertEqual(self.demo.inventory.table(123)[0], CSV)

    def test_buttons_and_custom_amount(self):
        pick = self.click("supply")["reply_markup"]["inline_keyboard"]
        self.assertEqual(sum(len(row) for row in pick[:-1]), 12)
        menu = self.click("pick:TOWEL-03")["reply_markup"]["inline_keyboard"]
        button = menu[0][1]["callback_data"]
        self.assertIsNone(self.click(button, 456))
        self.assertIn("272 шт.", self.click(button)["text"])
        self.click(button)
        self.click("pick:TOWEL-03")
        self.send("-8", 5)
        self.assertIn("272 + 13 = 285", self.send("13", 6)["text"])
        self.click("pick:TOWEL-03")
        self.click("report")
        self.send("200", 7)
        self.assertEqual(self.demo.inventory.table(123)[1]["TOWEL-03"], 285)

    @patch("main.post", return_value={"ok": True, "result": {"message_id": 20}})
    def test_download_contains_personal_csv(self, post):
        self.send("поставка полотенца 50 штук")
        self.send("/csv")
        _, endpoint, data, headers = post.call_args.args
        self.assertTrue(endpoint.endswith("/sendDocument"))
        self.assertIn("multipart/form-data", headers["Content-Type"])
        self.assertIn(b'filename="sales.csv"', data)
        self.assertIn(b"TOWEL-03,12,6000,480,272", data)
        self.assertIn(self.demo.inventory.table(123)[0].read_bytes(), data)
        self.click("csv", 456)
        self.assertNotIn(b"TOWEL-03,12,6000,480,272", post.call_args.args[2])
