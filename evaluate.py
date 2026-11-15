"""Offline metrics and required demo scenarios on fixed synthetic data."""

import csv
import re
from pathlib import Path

import fitz

from agent import execute_tool, run_agent
from core import parse_csv, parse_pdf, patterns


ROOT = Path(__file__).resolve().parent
transactions = parse_csv((ROOT / "demo_statement.csv").read_bytes())
gold = {row["id"]: row["category"] for row in csv.DictReader((ROOT / "gold_categories.csv").open(encoding="utf-8"))}
assert len(transactions) == len(gold)
correct_categories = sum(t["category"] == gold[t["id"]] for t in transactions)

questions = [
    ("Сколько потрачено на такси в октябре?", "510.00"),
    ("Сколько потрачено на продукты в октябре?", "13980.00"),
    ("Сколько потрачено на подписки?", "1495.00"),
    ("Сколько потрачено в сентябре?", "2769.00"),
]
config = {"provider": "scripted", "model": "demo", "max_steps": 4}
correct_answers = 0
for question, expected in questions:
    result = run_agent(question, transactions, config)
    answer = result["answer"]
    success = bool(re.search(rf"(?<!\d){re.escape(expected)}(?!\d)", answer))
    correct_answers += success
    print(("OK" if success else "FAIL"), question, "=>", answer)

assert execute_tool("search_transactions", {"limit": 51}, transactions)["error"]["type"] == "validation"
assert execute_tool("search_transactions", {"date_from": "2026-20-01"}, transactions)["error"]["type"] == "validation"
assert execute_tool("summarize_spending", {}, transactions, "timeout")["error"]["type"] == "timeout"
failed = run_agent("Сколько потрачено на такси в октябре?", transactions, config, "timeout")
assert "недоступен" in failed["answer"] and failed["trace"][0]["attempts"] == 2
found = patterns(transactions)
assert len(found["subscriptions"]) == 1 and len(found["possible_duplicates"]) == 1 and len(found["anomalies"]) == 1
pdf = fitz.open()
pdf.new_page().insert_text((50, 50), "2026-10-01 | Test market | -100.00 | 5411")
assert parse_pdf(pdf.tobytes())[0]["category"] == "Продукты"

print(f"Точность категоризации: {correct_categories}/{len(gold)} = {correct_categories/len(gold):.1%}")
print(f"Доля верных числовых ответов: {correct_answers}/{len(questions)} = {correct_answers/len(questions):.1%}")
print("Демо ошибки: таймаут после 2 попыток, ответ без выдуманной суммы")
assert correct_categories == len(gold) and correct_answers == len(questions)
