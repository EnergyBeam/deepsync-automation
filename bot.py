"""Интерактивная сводка и приём поставок. Запуск — python bot.py."""

import logging
import os
import re
import secrets
import sqlite3
import time
from html import escape
from pathlib import Path

from inventory import Inventory, normalize, quantity
from main import ROOT, ask_gemini, send_csv, settings, telegram
from sales import number, read_sales, render

COMMANDS = {
    "report": "Сводка с учётом поставок",
    "supply": "Принять поставку",
    "stock": "Остатки по товарам",
    "csv": "Скачать таблицу",
    "rules": "Расчёты за 4–6 октября",
    "restock": "Пример с поставкой 55 контейнеров",
    "spike": "Пример с ростом расходов на рекламу",
}
SCENARIOS = ("report", "restock", "spike")
QUICK = (10, 50, 100)


def scenario_changes(name, stock):
    if name == "restock":
        return {("2026-10-06", "BOX-01"): {"stock": stock["BOX-01"] + 55}}
    if name == "spike":
        return {("2026-10-06", "CANDLE-02"): {"ad_spend": 6000}}
    return {}


def calculations(scenario, stock):
    boxes = stock["BOX-01"] + (55 if scenario == "restock" else 0)
    spend = "10 500 ₽ / 30 000 ₽ = 35%" if scenario == "spike" else "6 600 ₽ / 30 000 ₽ = 22%"
    return (
        "<b>Расчёты за 4–6 октября</b>\n\n"
        f"<b>Контейнеры</b>\nНа складе {number(boxes)} шт., в среднем 10 заказов в день.\n"
        f"Запас в днях — {number(boxes / 10)}. Минимум — 7.\n\n"
        "<b>Доля рекламных расходов</b> (цель 15%)\n"
        f"Свечи — {spend}.\n"
        "Вазы — 1 300 ₽ / 10 000 ₽ = 13%.\n\n"
        f"<b>Полотенца</b> · на складе {number(stock['TOWEL-03'])} шт.\n"
        "4 и 5 октября — 18 и 22 заказа, в среднем 20.\n"
        "6 октября — 12 заказов (−40%). Порог — 30%."
    )


def button(text, data):
    return {"text": text, "callback_data": data}


def keyboard(current):
    if current.partition(":")[0] == "rules":
        back = current.partition(":")[2] or "report"
        return {"inline_keyboard": [[button("К сводке", back)]]}
    if current == "report":
        rows = [[button("Принять поставку", "supply"), button("Остатки", "stock")],
                [button("Примеры", "examples"), button("Расчёты", "rules:report")]]
    else:
        rows = [[button("К сводке", "report"), button("Расчёты", f"rules:{current}")]]
    return {"inline_keyboard": rows}


class Demo:
    def __init__(self, token, key, state=None):
        self.token = token
        self.key = key
        self.cache = {}
        self.pending = {}
        folder = state or Path(os.environ.get("STATE_DIRECTORY") or ROOT / "reports/shops")
        self.inventory = Inventory(ROOT / "data/sales.csv", folder)

    def recommendations(self, alerts):
        # Кэшируем только коды действий. Остатки и текст всегда берём из текущей таблицы.
        if not alerts:
            return {}
        key = tuple((a.sku, a.facts, a.choices, tuple(a.orders), tuple(a.daily_ads)) for a in alerts)
        now = time.monotonic()
        if key in self.cache and self.cache[key][0] > now:
            return self.cache[key][1]
        try:
            actions, ttl = ask_gemini(alerts, self.key), 86400
        except (ValueError, OSError) as exc:
            logging.warning("Сводка по правилам. %s", exc)
            actions, ttl = {}, 3600
        if len(self.cache) >= 64:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = (now + ttl, actions)
        return actions

    def page(self, name, chat=0):
        path, stock = self.inventory.table(chat)
        if name.partition(":")[0] == "rules":
            return calculations(name.partition(":")[2] or "report", stock)
        changes = scenario_changes(name, stock)
        day, count, alerts = read_sales(path, changes)
        actions = self.recommendations(alerts)
        for a in alerts:
            shown = changes.get((day.isoformat(), a.sku), {}).get("stock", stock[a.sku])
            if a.rank[0] != 0 and shown != self.inventory.initial[a.sku]:
                a.facts = f"На складе {number(shown)} шт. " + a.facts
        text = render(day, count, alerts, actions, html=True)
        if name == "restock":
            return f"Пример · Ещё 55 контейнеров\n\n{text}"
        if name == "spike":
            return f"Пример · Расходы на свечи выросли с 2 100 до 6 000 ₽. ДРР за день — 57,7%.\n\n{text}"
        return text

    def products(self, chat, title="Какой товар поступил?"):
        stock = self.inventory.table(chat)[1]
        choices = [button(f"{name} · {number(stock[sku])}", f"pick:{sku}")
                   for sku, name in self.inventory.catalog.items()]
        rows = [choices[i:i+2] for i in range(0, len(choices), 2)]
        rows.append([button("Отмена", "report")])
        return title + "\n\nНапример, «поставка полотенца 50 штук».", rows

    def choose_quantity(self, chat, sku):
        token = secrets.token_hex(6)
        self.pending[chat] = (sku, token, time.monotonic() + 600)
        stock = self.inventory.table(chat)[1][sku]
        label = escape(self.inventory.catalog[sku])
        text = f"<b>{label}</b> · на складе {number(stock)} шт.\n\nСколько поступило? Выберите или напишите число."
        return text, [[button(f"+{q}", f"qty:{token}:{q}") for q in QUICK],
                      [button("Другой товар", "supply"), button("Отмена", "report")]]

    def receive(self, chat, event, sku, qty):
        added = self.inventory.receive(chat, event, sku, qty)
        self.pending.pop(chat, None)
        current = self.inventory.table(chat)[1][sku]
        if added:
            title = escape(self.inventory.catalog[sku])
            note = f"<b>{title}</b> · поставка принята\n{number(current - qty)} + {number(qty)} = {number(current)} шт."
        else:
            note = "Эта поставка уже учтена."
        return note + "\n\n" + self.page("report", chat), keyboard("report")["inline_keyboard"]

    def selection(self, chat):
        pending = self.pending.get(chat)
        if pending and time.monotonic() >= pending[2]:
            self.pending.pop(chat)
            return None
        return pending

    def route(self, chat, name, message):
        pending = self.selection(chat)
        if name.startswith("qty:"):
            _, _, amount = name.rpartition(":")
            if pending and name in {f"qty:{pending[1]}:{q}" for q in QUICK}:
                return self.receive(chat, "pick:" + pending[1], pending[0], int(amount))
            return None
        if name == "amount":
            if not pending:
                return self.products(chat, "Сначала выберите товар.")
            try:
                qty = quantity(message["text"])
            except ValueError as exc:
                return str(exc), [[button("Отмена", "report")]]
            return self.receive(chat, f"msg:{message['message_id']}", pending[0], qty)
        self.pending.pop(chat, None)
        if name.startswith("pick:"):
            sku = name.partition(":")[2]
            if sku in self.inventory.catalog:
                return self.choose_quantity(chat, sku)
            return None
        if name == "supply":
            parts = re.split(r"[\s,:]+", message.get("text", "").strip(), maxsplit=1)
            if len(parts) < 2 or not parts[1]:
                return self.products(chat)
            sku = self.inventory.lookup.get(normalize(parts[1]))
            if sku:
                return self.choose_quantity(chat, sku)
            try:
                sku, qty = self.inventory.parse(parts[1])
            except ValueError as exc:
                return self.products(chat, str(exc))
            return self.receive(chat, f"msg:{message['message_id']}", sku, qty)
        if name == "stock":
            stock = self.inventory.table(chat)[1]
            lines = [f"{escape(title)} — {number(stock[sku])} шт." for sku, title in self.inventory.catalog.items()]
            return "<b>Остатки на 6 октября</b>\n\n" + "\n".join(lines), [
                [button("Принять поставку", "supply"), button("Скачать CSV", "csv")],
                [button("К сводке", "report")]]
        if name == "examples":
            return "Как изменится сводка?", [
                [button("Ещё 55 контейнеров", "restock")],
                [button("Рост расходов на рекламу", "spike")],
                [button("К сводке", "report")]]
        if name in COMMANDS or name in {f"rules:{k}" for k in SCENARIOS}:
            return self.page(name, chat), keyboard(name)["inline_keyboard"]
        return None

    def handle(self, update):
        callback = update.get("callback_query")
        message = (callback or update).get("message", {})
        chat = message.get("chat", {})
        sender = (callback or message).get("from", {})
        uid = chat.get("id")
        if chat.get("type") != "private" or not uid or sender.get("is_bot") or sender.get("id") != uid:
            return
        if callback:
            name = callback.get("data") or ""
            ack = {"callback_query_id": callback["id"]}
            if name.startswith("qty:"):
                pending = self.selection(uid)
                if not pending or name.split(":")[1] != pending[1]:
                    ack["text"] = "Этот выбор уже недействителен. Выберите товар заново."
            try:
                telegram(self.token, "answerCallbackQuery", ack)
            except ValueError:
                logging.warning("Не удалось подтвердить нажатие кнопки.")
        else:
            text = normalize(message.get("text", ""))
            command = re.split(r"[\s,:]+", text, 1)[0].split("@", 1)[0]
            if command in ("поставка", "/supply", "/delivery"):
                name = "supply"
            elif command in ("/start", "/report", "сводка"):
                name = "report"
            elif command == "остатки":
                name = "stock"
            elif command.startswith("/") and command[1:] in COMMANDS:
                name = command[1:]
            elif text and (self.selection(uid) or re.fullmatch(r"[+-]?[0-9]+", text)):
                name = "amount"
            else:
                return
        if name == "csv":
            return send_csv(self.token, uid, self.inventory.table(uid)[0])
        view = self.route(uid, name, {} if callback else message)
        if view is None:
            return
        text, rows = view
        body = {"chat_id": uid, "text": text, "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": rows}}
        if callback:
            body["message_id"] = message["message_id"]
            return telegram(self.token, "editMessageText", body)
        return telegram(self.token, "sendMessage", body)

    def serve(self):
        offset = 0
        delay = 2
        while True:
            try:
                updates = telegram(self.token, "getUpdates", {
                    "offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"],
                })
                delay = 2
            except ValueError as exc:
                logging.warning("Получение обновлений. %s", exc)
                time.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    self.handle(update)
                except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                    logging.warning("Не удалось ответить. %s", type(exc).__name__)


if __name__ == "__main__":
    config = settings()
    token = config.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Задайте TELEGRAM_BOT_TOKEN")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.info("Демонстрация запущена.")
    Demo(token, config.get("GEMINI_API_KEY")).serve()
