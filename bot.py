"""Интерактивная сводка и приём поставок. Запуск — python bot.py."""

import csv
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
from sales import AD_LIMIT, DROP_LIMIT, STOCK_DAYS, SalesTable, number, render

COMMANDS = {
    "report": "Сводка с учётом поставок",
    "supply": "Принять поставку",
    "stock": "Остатки по товарам",
    "csv": "Скачать таблицу",
    "rules": "Расчёты по текущей выгрузке",
}
QUICK = (10, 50, 100)
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря")


def date_label(day, *, year=True):
    label = f"{day.day} {MONTHS[day.month - 1]}"
    return f"{label} {day.year}" if year else label


def period_label(first, last):
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.day}–{date_label(last)}"
    return f"{date_label(first, year=first.year != last.year)} – {date_label(last)}"


def calculations(sales: SalesTable, stock):
    first, second, last = sales.dates
    title = f"<b>Расчёты за {period_label(first, last)}</b>"
    products = sales.products

    def label(sku):
        return escape(sales.names[sku] or sku)

    # В другой выгрузке может не быть артикулов учебного магазина.
    item = "BOX-01" if "BOX-01" in products else next(iter(products))
    sold = sum(d.orders for d in products[item])
    cover = number(stock[item] * len(sales.dates) / sold) if sold else "нет заказов"
    balance = (f"<b>{label(item)}</b>\nНа складе {number(stock[item])} шт. "
               f"Заказов в день — {number(sold / len(sales.dates))}.\n"
               f"Запас в днях — {cover}. Минимум — {STOCK_DAYS}.")

    ads = [f"<b>Доля рекламных расходов</b> (цель {AD_LIMIT}%)"]
    examples = [sku for sku in ("CANDLE-02", "VASE-04") if sku in products]
    for sku in examples or list(products)[:2]:
        spend = sum(d.ad_spend for d in products[sku])
        revenue = sum(d.revenue for d in products[sku])
        ratio = f" / {number(revenue)} ₽ = {number(100 * spend / revenue)}%" if revenue else ", выручки нет"
        ads.append(f"{label(sku)} — {number(spend)} ₽{ratio}.")

    item = "TOWEL-03" if "TOWEL-03" in products else next(iter(products))
    a, b, current = (d.orders for d in products[item])
    base = (a + b) / 2
    change = ""
    if base:
        delta = (current - base) * 100 / base
        sign = "−" if delta < 0 else "+" if delta > 0 else ""
        change = f" ({sign}{number(abs(delta))}%)"
    start = first.day if first.month == second.month else date_label(first, year=False)
    orders = (f"<b>{label(item)}</b> · на складе {number(stock[item])} шт.\n"
              f"Заказы за {start} и {date_label(second, year=False)} "
              f"— {number(a)} и {number(b)}, в среднем {number(base)}.\n"
              f"{date_label(last, year=False)} — {number(current)}{change}. Порог снижения — {DROP_LIMIT}%.")
    return "\n\n".join([title, balance, "\n".join(ads), orders])


def button(text, data):
    return {"text": text, "callback_data": data}


def report_buttons():
    return [[button("Принять поставку", "supply"), button("Остатки", "stock")],
            [button("Скачать CSV", "csv"), button("Расчёты", "rules")]]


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

    def report(self, chat):
        _, stock = self.inventory.table(chat)
        day, count, alerts = self.inventory.sales.summary(stock)
        actions = self.recommendations(alerts)
        for a in alerts:
            shown = stock[a.sku]
            if a.rank[0] != 0 and shown != self.inventory.initial[a.sku]:
                a.facts = f"На складе {number(shown)} шт. " + a.facts
        return render(day, count, alerts, actions, html=True)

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
        return note + "\n\n" + self.report(chat), report_buttons()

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
            latest = date_label(self.inventory.sales.dates[-1])
            return f"<b>Остатки на {latest}</b>\n\n" + "\n".join(lines), [
                [button("Принять поставку", "supply"), button("Скачать CSV", "csv")],
                [button("К сводке", "report")]]
        if name == "rules":
            stock = self.inventory.table(chat)[1]
            return calculations(self.inventory.sales, stock), [[button("К сводке", "report")]]
        if name == "report":
            return self.report(chat), report_buttons()
        return None

    def handle(self, update):
        callback = update.get("callback_query")
        message = (callback or update).get("message", {})
        chat = message.get("chat", {})
        sender = (callback or message).get("from", {})
        uid = chat.get("id")
        if chat.get("type") != "private" or not uid or sender.get("is_bot") or sender.get("id") != uid:
            return
        try:
            if self.inventory.refresh():
                # Выбор количества и рекомендации относятся к предыдущей выгрузке.
                self.pending.clear()
                self.cache.clear()
        except (OSError, ValueError, csv.Error):
            logging.warning("Не удалось прочитать выгрузку продаж.")
            error = "Не удалось прочитать CSV. Проверьте данные за три дня подряд."
            if callback:
                return telegram(self.token, "answerCallbackQuery", {"callback_query_id": callback["id"], "text": error})
            return telegram(self.token, "sendMessage", {"chat_id": uid, "text": error})
        if callback:
            name = callback.get("data") or ""
            if name == "rules:report":  # Кнопка «Расчёты» в старых сводках.
                name = "rules"
            ack = {"callback_query_id": callback["id"]}
            if name.startswith("qty:"):
                pending = self.selection(uid)
                if not pending or name.split(":")[1] != pending[1]:
                    ack["text"] = "Этот выбор уже недействителен. Выберите товар заново."
            try:
                telegram(self.token, "answerCallbackQuery", ack)
            except ValueError:
                logging.warning("Не удалось подтвердить нажатие кнопки.")
            if name not in COMMANDS and not name.startswith(("pick:", "qty:")):
                # Устаревшие кнопки заменяем ссылкой на текущую сводку.
                return telegram(self.token, "editMessageReplyMarkup", {
                    "chat_id": uid, "message_id": message["message_id"],
                    "reply_markup": {"inline_keyboard": [[button("К сводке", "report")]]},
                })
        else:
            text = normalize(message.get("text", ""))
            command = re.split(r"[\s,:]+", text, 1)[0].split("@", 1)[0]
            if command in ("поставка", "/supply", "/delivery"):
                name = "supply"
            elif command in ("/start", "/report", "сводка"):
                name = "report"
            elif command == "остатки":
                name = "stock"
            elif command.startswith("/"):
                if command[1:] not in COMMANDS:
                    return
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
