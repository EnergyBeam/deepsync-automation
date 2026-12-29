"""Приходы по чатам. Журнал в SQLite, текущие остатки в CSV."""

import csv
import io
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

from sales import parse_sales


ALIASES = {
    "BOX-01": ("контейнер", "контейнеров"),
    "CANDLE-02": ("свеча", "свечей", "свечку", "свечки"),
    "TOWEL-03": ("полотенце", "полотенец"),
    "VASE-04": ("ваза", "ваз", "вазу"),
    "TRAY-05": ("поднос", "подносов"),
    "MUG-06": ("кружка", "кружек", "кружку"),
    "LAMP-07": ("светильник", "светильников", "лампа", "лампы", "ламп"),
    "HOOK-08": ("крючок", "крючков"),
    "RUG-09": ("коврик", "ковриков"),
    "BOWL-10": ("миска", "мисок", "миску"),
    "SHEET-11": ("простынь", "простыней", "простыню"),
    "CLOCK-12": ("часов",),
}
AMOUNT = r"\+?(?P<qty>[0-9]{1,9})(?:\s*(?:шт\.?|штук(?:а|и)?))?"


def normalize(text):
    return " ".join(text.casefold().replace("ё", "е").split()).replace("‑", "-").replace("–", "-")


def quantity(text):
    match = re.fullmatch(AMOUNT, normalize(text))
    if not match or int(match["qty"]) == 0:
        raise ValueError("Укажите количество целым числом больше нуля.")
    return int(match["qty"])


class Inventory:
    def __init__(self, source: Path, folder: Path):
        self.source = source
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = folder / "deliveries.sqlite3"
        self._data = None
        self.refresh()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS deliveries (
                    chat INTEGER NOT NULL, event TEXT NOT NULL, day TEXT NOT NULL,
                    sku TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty > 0),
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (chat, event)
                )""")

    def refresh(self):
        # Небольшой CSV читаем целиком. Меняем данные только после успешной проверки.
        data = self.source.read_bytes()
        if data == self._data:
            return False
        sales = parse_sales(data)
        self.sales = sales
        self.day = sales.dates[-1].isoformat()
        self.catalog = {sku: name or sku for sku, name in sales.names.items()}
        self.initial = {sku: days[-1].stock for sku, days in sales.products.items()}
        self.lookup = {}
        for sku, name in self.catalog.items():
            for word in (sku, name, *ALIASES.get(sku, ())):
                key = normalize(word)
                if self.lookup.setdefault(key, sku) != sku:
                    self.lookup[key] = None  # при совпадении названий нужен артикул
        self._data = data
        return True

    def parse(self, text):
        text = normalize(text).rstrip(".!")
        match = (re.fullmatch(rf"(?P<product>.+?)[,:]?\s+{AMOUNT}", text)
                 or re.fullmatch(rf"{AMOUNT}\s+(?P<product>.+)", text))
        if not match:
            raise ValueError("Укажите товар и количество.")
        sku = self.lookup.get(match["product"])
        if not sku:
            raise ValueError("Не удалось определить товар. Выберите его из списка или укажите артикул.")
        return sku, quantity(match["qty"])

    def receive(self, chat, event, sku, qty):
        if sku not in self.catalog or type(qty) is not int or qty <= 0:
            raise ValueError("Проверьте товар и количество.")
        # Повтор того же сообщения или той же кнопки не создаёт вторую поставку.
        with closing(sqlite3.connect(self.db)) as db, db:
            result = db.execute("""
                INSERT INTO deliveries(chat, event, day, sku, qty) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat, event) DO NOTHING""", (chat, event, self.day, sku, qty))
            return result.rowcount == 1

    def table(self, chat):
        with closing(sqlite3.connect(self.db)) as db:
            totals = dict(db.execute("""
                SELECT sku, SUM(qty) FROM deliveries WHERE chat = ? AND day = ? GROUP BY sku
                """, (chat, self.day)))
        current = {}
        rows = []
        for original in self.sales.rows:
            row = dict(original, received=0)
            if row["date"] == self.day:
                sku = row["sku"]
                row["received"] = totals.get(sku, 0)
                row["stock"] = int(row["stock"]) + row["received"]
                current[sku] = row["stock"]
            rows.append(row)
        if not totals:
            return self.source, current
        # CSV можно восстановить по журналу даже после прерывания записи.
        path = self.folder / f"{int(chat)}" / "sales.csv"
        buf = io.StringIO(newline="")
        writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        data = buf.getvalue().encode("utf-8-sig")
        if not path.exists() or path.read_bytes() != data:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                tmp.write(data)
            Path(tmp.name).replace(path)
        return path, current
