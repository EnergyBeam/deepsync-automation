"""Интерактивная демонстрация на учебном CSV. Запуск — python bot.py."""

import logging
import time

from main import ROOT, ask_gemini, settings, telegram
from sales import read_sales, render

# Данные для модели берём из учебного файла. Текст из чата в запрос не попадает.
SCENARIOS = {
    "report": ("Сводка", "", {}),
    "restock": ("После поставки", "Контейнеры — 70 шт. вместо 15. Запас на 7 дней.",
                {("2026-10-06", "BOX-01"): {"stock": 70}}),
    "spike": ("Рост расходов", "Реклама свечей за 6 октября — 6 000 ₽ вместо 2 100 ₽. ДРР за день — 57,7%.",
              {("2026-10-06", "CANDLE-02"): {"ad_spend": 6000}}),
}
COMMANDS = {
    "report": "Сводка за 6 октября",
    "restock": "После поставки контейнеров",
    "spike": "Рост расходов на рекламу свечей",
    "rules": "Расчёты за 4–6 октября",
}


def calculations(scenario):
    stock = "70 шт. / 10 в день = 7 дней" if scenario == "restock" else "15 шт. / 10 в день = 1,5 дня"
    spend = "10 500 ₽ / 30 000 ₽ = 35%" if scenario == "spike" else "6 600 ₽ / 30 000 ₽ = 22%"
    return (
        "<b>Расчёты за 4–6 октября</b>\n\n"
        f"<b>Запас контейнеров</b>\n{stock}. Минимум — 7 дней.\n\n"
        "<b>Доля рекламных расходов</b> (цель 15%)\n"
        f"Свечи — {spend}.\n"
        "Вазы — 1 300 ₽ / 10 000 ₽ = 13%.\n\n"
        "<b>Полотенца</b>\n"
        "4 и 5 октября — 18 и 22 заказа, в среднем 20.\n"
        "6 октября — 12 заказов (−40%). Порог — 30%."
    )


def keyboard(current):
    if current == "rules" or current.startswith("rules:"):
        back = current.partition(":")[2] or "report"
        return {"inline_keyboard": [[{"text": "К сводке", "callback_data": back}]]}
    rows = []
    if current != "report":
        rows.append([{"text": "Исходная сводка", "callback_data": "report"}])
    rows.append([{"text": SCENARIOS[k][0], "callback_data": k}
                 for k in ("restock", "spike") if k != current])
    rows.append([{"text": "Расчёты", "callback_data": f"rules:{current}"}])
    return {"inline_keyboard": rows}


class Demo:
    def __init__(self, token, key):
        self.token = token
        self.key = key
        self.cache = {}

    def page(self, name):
        if name.partition(":")[0] == "rules":
            return calculations(name.partition(":")[2] or "report")
        # Учебные данные одинаковы для всех. В кэше нет переписки и идентификаторов.
        now = time.monotonic()
        if name in self.cache and self.cache[name][0] > now:
            return self.cache[name][1]
        _, note, changes = SCENARIOS[name]
        day, count, alerts = read_sales(ROOT / "data/sales.csv", changes)
        try:
            actions = ask_gemini(alerts, self.key)
            ttl = 86400
        except (ValueError, OSError) as exc:
            logging.warning("Сводка по правилам. %s", exc)
            actions, ttl = {}, 3600
        text = render(day, count, alerts, actions, html=True)
        if note:
            text = note + "\n\n" + text
        self.cache[name] = now + ttl, text
        return text

    def handle(self, update):
        callback = update.get("callback_query")
        message = (callback or update).get("message", {})
        chat = message.get("chat", {})
        sender = (callback or message).get("from", {})
        if chat.get("type") != "private" or sender.get("is_bot") or sender.get("id") != chat.get("id"):
            return
        if callback:
            name = callback.get("data")
            try:
                telegram(self.token, "answerCallbackQuery", {"callback_query_id": callback["id"]})
            except ValueError:
                logging.warning("Кнопка устарела, обновляю сообщение.")
        else:
            command = message.get("text", "").strip().split(" ", 1)[0].split("@", 1)[0]
            if not command.startswith("/"):
                return
            name = command[1:].lower()
            if name == "start":
                name = "report"
        if name not in COMMANDS and name not in {f"rules:{k}" for k in SCENARIOS}:
            return
        body = {"chat_id": chat["id"], "text": self.page(name),
                "parse_mode": "HTML", "reply_markup": keyboard(name)}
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
                except (OSError, ValueError, KeyError) as exc:
                    logging.warning("Не удалось ответить. %s", type(exc).__name__)


if __name__ == "__main__":
    config = settings()
    token = config.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Задайте TELEGRAM_BOT_TOKEN")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.info("Демонстрация запущена.")
    Demo(token, config.get("GEMINI_API_KEY")).serve()
