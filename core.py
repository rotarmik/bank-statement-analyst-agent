"""Parsing and deterministic analysis of a synthetic bank statement."""

from __future__ import annotations

import csv
import io
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from statistics import median


CATEGORIES = ("Продукты", "Кафе", "Транспорт", "Подписки", "Жильё", "Покупки", "Здоровье", "Переводы", "Другое")
MCC = {
    "5411": "Продукты", "5422": "Продукты", "5462": "Продукты",
    "5812": "Кафе", "5814": "Кафе", "4121": "Транспорт", "4111": "Транспорт",
    "4899": "Подписки", "5815": "Подписки", "5734": "Подписки",
    "4900": "Жильё", "6513": "Жильё", "5311": "Покупки", "5999": "Покупки",
    "5912": "Здоровье", "8099": "Здоровье", "4829": "Переводы",
}
WORDS = {
    "Продукты": ("маркет", "супермаркет", "вкусвилл", "пятерочка"),
    "Кафе": ("кафе", "кофе", "ресторан"),
    "Транспорт": ("такси", "метро", "автобус"),
    "Подписки": ("подписка", "музыка", "кино", "stream"),
    "Жильё": ("жкх", "аренда", "коммуналь"),
    "Здоровье": ("аптека", "клиника"),
    "Покупки": ("магазин", "одежда", "техника"),
    "Переводы": ("перевод",),
}


def money(value: str) -> Decimal:
    try:
        amount = Decimal(str(value).strip().replace(" ", "").replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError(f"Некорректная сумма: {value}") from exc
    if not amount.is_finite():
        raise ValueError("Сумма должна быть конечным числом")
    return amount.quantize(Decimal("0.01"))


def category(description: str, mcc: str) -> str:
    if str(mcc).strip() in MCC:
        return MCC[str(mcc).strip()]
    lower = description.casefold()
    for name, words in WORDS.items():
        if any(word in lower for word in words):
            return name
    return "Другое"


def parse_csv(content: bytes) -> list[dict]:
    text = content.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    required = {"date", "description", "amount_rub"}
    if not required.issubset(reader.fieldnames or []):
        raise ValueError("CSV: нужны столбцы date, description, amount_rub; mcc необязателен")
    return _normalize(reader)


def parse_pdf(content: bytes) -> list[dict]:
    try:
        import fitz
    except ImportError as exc:
        raise ValueError("Для PDF установите PyMuPDF из requirements.txt") from exc
    try:
        document = fitz.open(stream=content, filetype="pdf")
        lines = [line.strip() for page in document for line in page.get_text().splitlines()]
    except Exception as exc:
        raise ValueError("Не удалось прочитать PDF") from exc
    # Supported text PDF: one transaction per line, date | description | signed amount | MCC.
    rows = []
    for line in lines:
        parts = [part.strip() for part in line.split("|")]
        if len(parts) in (3, 4) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0]):
            rows.append({"date": parts[0], "description": parts[1], "amount_rub": parts[2], "mcc": parts[3] if len(parts) == 4 else ""})
    if not rows:
        raise ValueError("PDF: не найдены строки вида YYYY-MM-DD | Описание | -100.00 | 5411")
    return _normalize(rows)


def _normalize(rows) -> list[dict]:
    transactions = []
    for number, row in enumerate(rows, 2):
        try:
            day = date.fromisoformat(row["date"].strip())
            description = row["description"].strip()
            amount = money(row["amount_rub"])
            if not description or amount == 0:
                raise ValueError("пустое описание или нулевая сумма")
        except (ValueError, KeyError, AttributeError) as exc:
            raise ValueError(f"Строка {number}: {exc}") from exc
        mcc = str(row.get("mcc") or "").strip()
        transactions.append({"id": f"tx_{len(transactions)+1}", "date": day.isoformat(),
                             "description": description[:120], "amount_rub": str(amount),
                             "mcc": mcc, "category": category(description, mcc)})
    if not transactions:
        raise ValueError("Выписка пуста")
    if len(transactions) > 10000:
        raise ValueError("Лимит: 10 000 операций")
    return transactions


def filtered(transactions: list[dict], category_name: str | None = None,
             date_from: str | None = None, date_to: str | None = None) -> list[dict]:
    return [t for t in transactions if (not category_name or t["category"] == category_name)
            and (not date_from or t["date"] >= date_from) and (not date_to or t["date"] <= date_to)]


def summary(transactions: list[dict], category_name: str | None = None,
            date_from: str | None = None, date_to: str | None = None) -> dict:
    selected = filtered(transactions, category_name, date_from, date_to)
    spending = [t for t in selected if Decimal(t["amount_rub"]) < 0]
    by_category = defaultdict(Decimal)
    by_month = defaultdict(Decimal)
    for t in spending:
        value = -Decimal(t["amount_rub"])
        by_category[t["category"]] += value
        by_month[t["date"][:7]] += value
    return {"total_rub": str(sum(by_category.values(), Decimal(0))), "count": len(spending),
            "by_category": {k: str(v) for k, v in sorted(by_category.items())},
            "by_month": {k: str(v) for k, v in sorted(by_month.items())[-36:]}}


def patterns(transactions: list[dict]) -> dict:
    spending = [t for t in transactions if Decimal(t["amount_rub"]) < 0]
    groups = defaultdict(list)
    for t in spending:
        groups[t["description"].casefold().strip()].append(t)
    recurring = []
    for merchant, rows in groups.items():
        months = {t["date"][:7] for t in rows}
        amounts = [abs(Decimal(t["amount_rub"])) for t in rows]
        month_numbers = sorted({int(m[:4]) * 12 + int(m[5:]) for m in months})
        longest_run = run = 1
        for previous, current in zip(month_numbers, month_numbers[1:]):
            run = run + 1 if current == previous + 1 else 1
            longest_run = max(longest_run, run)
        days = [int(t["date"][-2:]) for t in rows]
        if (longest_run >= 3 and max(amounts) <= min(amounts) * Decimal("1.05")
                and max(days) - min(days) <= 4):
            recurring.append({"merchant": rows[0]["description"], "amount_rub": str(median(amounts)),
                              "months": len(months), "category": rows[0]["category"]})
    duplicates = []
    seen = {}
    for t in spending:
        key = (t["date"], t["description"].casefold().strip(), t["amount_rub"])
        if key in seen:
            duplicates.append({"ids": [seen[key], t["id"]], "date": t["date"],
                               "merchant": t["description"], "amount_rub": str(-Decimal(t["amount_rub"]))})
        else:
            seen[key] = t["id"]
    category_amounts = defaultdict(list)
    for t in spending:
        category_amounts[t["category"]].append(abs(Decimal(t["amount_rub"])))
    anomalies = []
    for t in spending:
        amount = abs(Decimal(t["amount_rub"]))
        peers = category_amounts[t["category"]]
        if len(peers) >= 5 and amount >= Decimal("5000") and amount > median(peers) * 3:
            anomalies.append({"id": t["id"], "date": t["date"], "merchant": t["description"],
                              "amount_rub": str(amount), "reason": "больше 3 медиан категории"})
    return {"recurring": sorted(recurring, key=lambda x: x["merchant"]),
            "subscriptions": sorted([x for x in recurring if x["category"] == "Подписки"], key=lambda x: x["merchant"]),
            "possible_duplicates": duplicates, "anomalies": anomalies}
