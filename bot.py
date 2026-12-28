"""Интерактивная демонстрация на учебном CSV. Запуск — python bot.py."""

import logging
import time

from main import ROOT, ask_gemini, settings, telegram
from sales import read_sales, render

# Данные для модели берём из учебного файла. Текст из чата в запрос не попадает.
SCENARIOS = {
    "report": ("Утренняя сводка", "", {}),
    "restock": ("📦 После поставки", "Запас контейнеров вырос с 15 до 70 шт. Теперь его хватит ровно на 7 дней.",
                {("2026-10-06", "BOX-01"): {"stock": 70}}),
    "spike": ("📈 Скачок расходов", "Расходы на рекламу свечей за 6 октября выросли с 2 100 до 6 000 ₽. "
              "Дневная ДРР достигла 57,7%.",
              {("2026-10-06", "CANDLE-02"): {"ad_spend": 6000}}),
}
RULES = (
    "Как проверить сводку за 6 октября\n\n"
    "🔴 Контейнеры. За три дня заказали 10 + 9 + 11 = 30 шт. "
    "При 10 шт. в день остатка 15 шт. хватит на 1,5 дня. Порог — 7 дней.\n\n"
    "🟠 Свечи. Доля рекламных расходов (ДРР) — 6 600 / 30 000 = 22%. Цель — 15%. "
    "Для оценки прибыли нужны ещё себестоимость и комиссии.\n\n"
    "🟡 Полотенца. В среднем было (18 + 22) / 2 = 20 заказов. Стало 12, спад на 40%. "
    "Отмечаем спад от 30% при базе от 10 заказов и наличии товара.\n\n"
    "Почему нет ваз? Среднее дневных процентов даёт 20%, но за весь период "
    "реклама обошлась в 1 300 ₽ из 10 000 ₽ выручки. Это 13%.\n\n"
    "Кнопки меняют по одной цифре в исходном примере. Исходный CSV сохраняется."
)
COMMANDS = {
    "report": "Сводка по 12 товарам",
    "restock": "Что изменится после поставки контейнеров",
    "spike": "Что изменится при скачке расходов на свечи",
    "rules": "Проверить расчёты на примерах",
}


def keyboard(current):
    rows = []
    if current != "report":
        rows.append([{"text": "← Исходная сводка", "callback_data": "report"}])
    rows.append([{"text": SCENARIOS[k][0], "callback_data": k}
                 for k in ("restock", "spike") if k != current])
    if current != "rules":
        rows.append([{"text": "Как это посчитано?", "callback_data": "rules"}])
    return {"inline_keyboard": rows}


class Demo:
    def __init__(self, token, key):
        self.token = token
        self.key = key
        self.cache = {}

    def page(self, name):
        if name == "rules":
            return RULES
        # Учебные данные одинаковы для всех. В кэше нет переписки и идентификаторов.
        now = time.monotonic()
        if name in self.cache and self.cache[name][0] > now:
            return self.cache[name][1]
        _, note, changes = SCENARIOS[name]
        day, count, alerts = read_sales(ROOT / "data/sales.csv", changes)
        try:
            actions = ask_gemini(alerts, self.key)
            source, ttl = "Рекомендации выбраны Gemini", 86400
        except (ValueError, OSError) as exc:
            logging.warning("Сводка по правилам. %s", exc)
            actions, source, ttl = {}, "Gemini недоступен · рекомендации по правилам", 3600
        text = render(day, count, alerts, actions)
        if note:
            text = note + "\n\n" + text
        text += "\n\nУчебный магазин · " + source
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
        if name not in COMMANDS:
            return
        body = {"chat_id": chat["id"], "text": self.page(name), "reply_markup": keyboard(name)}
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
