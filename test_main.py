"""Все тесты работают без сети, даже если на машине настроена отправка."""

import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import main
from sales import ACTIONS, Day, analyze, read_sales, render

CSV = main.ROOT / "data/sales.csv"
EXPECTED = {"BOX-01": "inbound", "CANDLE-02": "queries", "TOWEL-03": "price"}


class SalesTests(unittest.TestCase):
    def test_sample(self):
        day, count, alerts = read_sales(CSV)
        self.assertEqual((day.isoformat(), count), ("2026-10-06", 12))
        self.assertEqual([a.sku for a in alerts], list(EXPECTED))
        text = render(day, count, alerts, {})
        for value in ("1,5 дня", "18%", "6 600 ₽ из 30 000 ₽", "22%", "−40%"):
            self.assertIn(value, text)
        self.assertEqual(text.count("BOX-01"), 1)
        self.assertEqual(alerts[0].choices, ("inbound",))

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

    def test_restock_keeps_ad_warning(self):
        days = [Day(10, 6000, 900, 35), Day(9, 5400, 1150, 26), Day(11, 6600, 1190, 70)]
        alert = analyze("BOX-01", "", days)
        self.assertIn("18%", alert.facts)
        self.assertNotIn("Осталось", alert.facts)
        self.assertNotIn("inbound", alert.choices)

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
        self.path = self.root / "reports/2026-10-06.txt"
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
        private = {"message": {"chat": {"type": "private", "id": 123}, "text": "/start"}}
        other = {"message": {"chat": {"type": "private", "id": 456}, "text": "/start"}}
        self.run_cli("--chat-id", [response({"ok": True, "result": [private]})])
        self.assertIn("TELEGRAM_CHAT_ID=123", self.output.getvalue())
        with self.assertRaises(ValueError):
            self.run_cli("--chat-id", [response({"ok": True, "result": [private, other]})])

    def test_only_top_three_go_to_chat(self):
        extra = self.root / "more.csv"
        data = CSV.read_text(encoding="utf-8").replace("VASE-04,10,5000,500,60", "VASE-04,10,5000,500,0")
        extra.write_text(data, encoding="utf-8")
        self.run_cli("--dry-run", csv=extra)
        short = self.path.read_text(encoding="utf-8")
        self.assertLess(short.index("VASE-04"), short.index("BOX-01"))
        self.assertNotIn("TOWEL-03", short)
        self.assertIn("TOWEL-03", self.path.with_name("2026-10-06-all.txt").read_text(encoding="utf-8"))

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
        message = json.loads(tg.args[2])["text"]
        self.assertEqual(message, self.path.read_text(encoding="utf-8").strip())
        self.assertIn(ACTIONS["bids"], message)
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
