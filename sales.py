"""Проверка трёх закрытых дней, расчёт сигналов и текст для менеджера."""

import csv
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path

STOCK_DAYS = 7
AD_LIMIT = 15
DROP_LIMIT = 30
MIN_ORDERS = 10
TOP = 3

ACTIONS = {
    "restock": "Уточнить дату пополнения и проверить, приостановлены ли объявления.",
    "inbound": "Уточнить, придёт ли следующая партия до того, как закончится товар.",
    "transfer": "Проверить, можно ли перевезти товар с другого склада.",
    "queries": "Проверить поисковые запросы с расходами без заказов.",
    "bids": "Сверить последние изменения ставок и бюджета кампании.",
    "tracking": "Сверить выгрузку заказов с рекламным кабинетом.",
    "price": "Проверить цену и дату окончания акции.",
    "listing": "Проверить доступность карточки и сроки доставки для покупателя.",
}


@dataclass(frozen=True)
class Day:
    orders: int
    revenue: int
    ad_spend: int
    stock: int


@dataclass
class Alert:
    sku: str
    name: str
    rank: tuple[int, float]
    facts: str
    choices: tuple[str, ...]
    orders: list[int]
    daily_ads: list[float | None]


def read_sales(path: Path, changes=None) -> tuple[date, int, list[Alert]]:
    """Изменения для демо применяются к одной строке в памяти. CSV остаётся прежним."""
    records = defaultdict(dict)
    names = {}
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        fields = ["date", "sku", "orders", "revenue", "ad_spend", "stock"]
        if not reader.fieldnames or not set(fields).issubset(reader.fieldnames):
            raise ValueError("Нужны столбцы " + ", ".join(fields))
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("Повторяются названия столбцов")
        for row in reader:
            location = f"Строка {reader.line_num}"
            sku = (row["sku"] or "").strip()
            if not re.fullmatch(r"[\w.-]{1,48}", sku):
                raise ValueError(f"{location} — некорректный SKU")
            if changes:
                row.update(changes.get((row["date"], sku), {}))
            try:
                day = date.fromisoformat(row["date"] or "")
                values = [int(row[key]) for key in fields[2:]]
            except (TypeError, ValueError):
                raise ValueError(f"{location} — нужна дата ГГГГ-ММ-ДД и целые числа") from None
            if None in row or min(values) < 0:
                raise ValueError(f"{location} — лишнее поле или отрицательное значение")
            if day in records[sku]:
                raise ValueError(f"{location} — повтор {sku} за {day}")
            records[sku][day] = Day(*values)
            if day == max(records[sku]):
                names[sku] = " ".join((row.get("name") or "").split())[:60]

    days = sorted({d for rows in records.values() for d in rows})
    if len(days) != 3 or (days[-1] - days[0]).days != 2:
        raise ValueError("Нужны три полных дня подряд")
    alerts = []
    for sku, rows in records.items():
        for d in days:
            if d not in rows:
                raise ValueError(f"Нет строки для {sku} за {d}")
        alert = analyze(sku, names[sku], [rows[d] for d in days])
        if alert:
            alerts.append(alert)
    alerts.sort(key=lambda a: (a.rank, a.sku))
    return days[-1], len(records), alerts


def number(value):
    return f"{value:,.1f}".removesuffix(".0").replace(",", " ").replace(".", ",")


def stock_span(cover):
    shown = round(cover, 1)
    if cover < 0.1:
        return "менее 0,1 дня"
    if shown >= STOCK_DAYS:
        return f"менее {STOCK_DAYS} дней"
    unit = {1: "день", 5: "дней", 6: "дней"}.get(shown, "дня")
    return f"{number(shown)} {unit}"


def analyze(sku: str, name: str, days: list[Day]) -> Alert | None:
    orders = [d.orders for d in days]
    sold = sum(orders)
    stock = days[-1].stock
    revenue = sum(d.revenue for d in days)
    spend = sum(d.ad_spend for d in days)
    daily = [round(100 * d.ad_spend / d.revenue, 2) if d.revenue else None for d in days]
    base = sum(orders[:2]) / 2
    facts = []
    # Сравниваем до округления. Один заказ в учебном магазине равен одной штуке.
    cover = stock * 3 / sold if sold else float("inf")
    low = stock == 0 or cover < STOCK_DAYS
    expensive = spend * 100 > AD_LIMIT * revenue
    drop = (base >= MIN_ORDERS and all(d.stock for d in days)
            and orders[-1] * 100 <= base * (100 - DROP_LIMIT))

    if low:
        if stock == 0:
            facts.append("Товар закончился.")
        else:
            facts.append(f"Осталось {stock} шт. При текущем спросе хватит на {stock_span(cover)}.")
    if expensive:
        if not revenue:
            facts.append(f"За 3 дня потрачено {number(spend)} ₽ на рекламу при нулевой выручке.")
        else:
            share = number(100 * spend / revenue)
            if share == str(AD_LIMIT):
                share = f"чуть выше {AD_LIMIT}"
            prefix = "" if low else f"Реклама за 3 дня — {number(spend)} ₽ из {number(revenue)} ₽. "
            facts.append(f"{prefix}ДРР {share}% при цели {AD_LIMIT}%.")
    if drop:
        loss = 100 * (base - orders[-1]) / base
        facts.append(f"Заказы за день — {orders[-1]} против {number(base)} "
                     f"в среднем за два предыдущих (−{number(loss)}%).")

    # Один шаг на товар. Даже при дорогой рекламе сначала разбираемся с дефицитом.
    if stock == 0:
        rank, choices = (0, 0), ("restock",)
    elif low:
        rank = (0, cover)
        choices = ("inbound", "transfer") if cover >= 2 else ("inbound",)
    elif expensive and not revenue:
        rank, choices = (1, -spend), ("tracking",)
    elif expensive:
        # Выше товар с большим превышением бюджета в рублях при той же выручке.
        rank = (2, AD_LIMIT * revenue - 100 * spend)
        # На тесте Gemini предложил проверять скачок ставок при снижении ДРР с 21,3 до 18%.
        new_high = None not in daily and daily[-1] > max(daily[:2])
        choices = ("queries", "bids") if new_high else ("queries",)
    elif drop:
        rank = (3, orders[-1] - base)
        choices = ("price", "listing") if orders[-1] else ("listing",)
    else:
        return None
    return Alert(sku, name, rank, " ".join(facts), choices, orders, daily)


def render(day, count, alerts, actions, limit=TOP):
    header = f"Сводка за {day:%d.%m.%Y} · проверить {len(alerts)} из {count} позиций"
    if not alerts:
        return f"Сводка за {day:%d.%m.%Y} · проверено товаров — {count}. Отклонений нет."
    blocks = [header]
    for alert in alerts[:limit]:
        mark = ("🔴", "🟠", "🟠", "🟡")[alert.rank[0]]
        title = " · ".join(filter(None, [alert.sku, alert.name]))
        action = actions.get(alert.sku, alert.choices[0])
        blocks.append(f"{mark} {title}\n{alert.facts}\n→ {ACTIONS[action]}")
    if len(alerts) > limit:
        blocks.append(f"Ещё позиций в полном отчёте — {len(alerts) - limit}.")
    return "\n\n".join(blocks)
