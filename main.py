"""Ручная утренняя сводка. По умолчанию сеть не используется."""

import argparse
import csv
import http.client
import json
import os
import secrets
import sys
import time
from pathlib import Path

from sales import ACTIONS, TOP, read_sales, render

ROOT = Path(__file__).resolve().parent
MODEL = "gemini-3.5-flash-lite"


def settings():
    values = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip() in ("GEMINI_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
                values[key.strip()] = value.strip().strip("\"'")
    return {**values, **os.environ}


def post(host, path, body, headers=None):
    connection = http.client.HTTPSConnection(host, timeout=40 if path.endswith("/getUpdates") else 20)
    try:
        payload = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        connection.request("POST", path, payload,
                           {"Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        if response.status == 429:
            raise ValueError(f"{host} вернул HTTP 429. Проверьте квоту, повторов не будет.")
        if response.status != 200:
            raise ValueError(f"{host} вернул HTTP {response.status}")
        data = json.loads(response.read())
        if not isinstance(data, dict):
            raise ValueError("Вместо объекта получен другой формат ответа")
        return data
    except (OSError, http.client.HTTPException, UnicodeError) as error:
        # В пути Telegram находится токен. Не выводим URL и сырые сетевые ошибки.
        raise ValueError(f"Ошибка связи с {host} ({type(error).__name__})") from None
    finally:
        connection.close()


def gemini_payload(alerts):
    prompt = (ROOT / "prompt.md").read_text(encoding="utf-8")
    items, properties = {}, {}
    for a in alerts:
        items[a.sku] = {
            "факты": a.facts, "заказы": a.orders, "дневная ДРР": a.daily_ads,
            "действия": {code: ACTIONS[code] for code in a.choices},
        }
        properties[a.sku] = {"type": "string", "enum": list(a.choices)}
    return {
        "systemInstruction": {"parts": [{"text": prompt}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(items, ensure_ascii=False)}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": {
                "type": "object", "properties": properties,
                "required": list(properties), "additionalProperties": False,
            },
        },
    }


def validate_actions(text, alerts):
    pairs = json.loads(text, object_pairs_hook=list)
    if not isinstance(pairs, list) or not text.lstrip().startswith("{"):
        raise ValueError("Ожидался JSON-объект с кодами действий")
    actions = dict(pairs)
    if len(pairs) != len(actions) or set(actions) != {a.sku for a in alerts}:
        raise ValueError("В ответе Gemini пропуск, повтор или чужой SKU")
    for a in alerts:
        if actions[a.sku] not in a.choices:
            raise ValueError(f"Недопустимое действие для {a.sku}")
    return actions


def ask_gemini(alerts, key):
    if not key:
        raise ValueError("Не задан GEMINI_API_KEY")
    result = post("generativelanguage.googleapis.com", f"/v1beta/models/{MODEL}:generateContent",
                  gemini_payload(alerts), {"x-goog-api-key": key})
    try:
        answer = result["candidates"][0]
        if answer["finishReason"] != "STOP":
            raise ValueError("Gemini не завершил ответ")
        parts = answer["content"]["parts"]
        text = "".join(p["text"] for p in parts if not p.get("thought"))
        actions = validate_actions(text, alerts)
    except (KeyError, IndexError, TypeError, AttributeError):
        raise ValueError("Gemini не вернул ожидаемый формат") from None
    usage = result.get("usageMetadata", {})
    tokens = usage.get("totalTokenCount") if isinstance(usage, dict) else None
    print(f"{MODEL} · токенов — {tokens if isinstance(tokens, int) else 'нет данных'}")
    print("Коды действий:", json.dumps(actions, ensure_ascii=False))
    return actions


def telegram(token, method, data, headers=None):
    if not token:
        raise ValueError("Задайте TELEGRAM_BOT_TOKEN в .env")
    reply = post("api.telegram.org", f"/bot{token}/{method}", data, headers)
    if reply.get("ok") is not True or "result" not in reply:
        raise ValueError("Telegram не подтвердил запрос")
    return reply["result"]


def send_csv(token, chat, path):
    boundary = secrets.token_hex(16)
    prefix = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{int(chat)}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="sales.csv"\r\n'
        'Content-Type: text/csv; charset=utf-8\r\n\r\n'
    )
    body = prefix.encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    return telegram(token, "sendDocument", body,
                    {"Content-Type": f"multipart/form-data; boundary={boundary}"})


def chat_id(token, configured=None):
    if configured:
        chat = telegram(token, "getChat", {"chat_id": configured})
        if chat.get("type") == "private" and str(chat.get("id")) == str(configured):
            return chat["id"]
        raise ValueError("Проверьте TELEGRAM_CHAT_ID в .env — нужен личный чат")
    updates = telegram(token, "getUpdates", {})
    if not isinstance(updates, list):
        raise ValueError("Не удалось получить список чатов Telegram")
    chats = set()
    for update in updates:
        message = update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") == "private" and message.get("text") == "/start":
            chats.add(chat["id"])
    if len(chats) != 1:
        raise ValueError("Нужен один личный чат с /start. Используйте отдельного тестового бота.")
    return chats.pop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=ROOT / "data/sales.csv", help="путь к выгрузке")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="локальная сводка без сети (по умолчанию)")
    mode.add_argument("--gemini", action="store_true", help="проверить Gemini без отправки")
    mode.add_argument("--send", action="store_true", help="подготовить и отправить в Telegram")
    mode.add_argument("--chat-id", action="store_true", help="найти личный чат тестового бота")
    args = parser.parse_args()
    start = time.perf_counter()
    config = settings() if args.chat_id or args.gemini or args.send else {}
    token = config.get("TELEGRAM_BOT_TOKEN")
    chat = config.get("TELEGRAM_CHAT_ID")
    if args.chat_id:
        print(f"TELEGRAM_CHAT_ID={chat_id(token, chat)}")
        return 0
    if args.send and not (token and chat):
        raise ValueError("Для отправки заполните TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env")

    day, count, alerts = read_sales(args.csv)
    actions = {}
    if alerts and (args.gemini or args.send):
        try:
            actions = ask_gemini(alerts, config.get("GEMINI_API_KEY"))
        except (ValueError, OSError) as exc:
            print(f"Использую локальные рекомендации. {exc}", file=sys.stderr)
    elif not alerts:
        print("Нет сигналов, вызов Gemini не нужен.")
    else:
        print("Локальная проверка без сети.")

    message = render(day, count, alerts, actions)
    directory = ROOT / "reports"
    directory.mkdir(exist_ok=True)
    path = directory / f"{day}.txt"
    path.write_text(message + "\n", encoding="utf-8")
    if len(alerts) > TOP:
        full = render(day, count, alerts, actions, len(alerts))
        (directory / f"{day}-all.txt").write_text(full + "\n", encoding="utf-8")
    print(f"\n{message}\n\nКопия — {path}")
    if args.send:
        result = telegram(token, "sendMessage", {
            "chat_id": chat, "text": render(day, count, alerts, actions, html=True), "parse_mode": "HTML",
        })
        if not isinstance(result, dict) or not result.get("message_id"):
            raise ValueError("Отправка не подтверждена. Проверьте чат перед повтором.")
        print(f"Telegram принял сообщение № {result['message_id']}.")
    print(f"Время запуска — {time.perf_counter() - start:.3f} с")
    return 1 if args.gemini and alerts and not actions else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except (ValueError, OSError, csv.Error) as exc:
        sys.exit(f"Ошибка. {exc}")
