"""Metrics and required demo scenarios on fixed synthetic data."""

import argparse
import csv
import json
import re
from decimal import Decimal
from pathlib import Path

import fitz
from fastapi import Request, Response

from agent import execute_tool, run_agent
from app import current_session
from core import parse_csv, parse_pdf, patterns


ROOT = Path(__file__).resolve().parent
options = argparse.ArgumentParser()
options.add_argument("--live", action="store_true", help="Оценить ответы модели из config.json")
options.add_argument("--repeats", type=int, default=1, help="Повторы каждого вопроса для --live")
args = options.parse_args()
if not 1 <= args.repeats <= 5:
    options.error("--repeats должен быть от 1 до 5")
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
question_config = json.loads((ROOT / "config.json").read_text(encoding="utf-8")) if args.live else config
correct_answers = 0
for question, expected in questions:
    for _ in range(args.repeats if args.live else 1):
        result = run_agent(question, transactions, question_config)
        answer = result["answer"]
        numbers = re.findall(r"\d+(?:[ \u00a0]\d{3})*(?:[.,]\d{1,2})?", answer)
        success = any(Decimal(value.replace(" ", "").replace("\u00a0", "").replace(",", ".")) == Decimal(expected) for value in numbers)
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
first_response = Response()
first_session = current_session(Request({"type": "http", "headers": []}), first_response)
cookie = first_response.headers["set-cookie"].split(";", 1)[0].encode()
same_session = current_session(Request({"type": "http", "headers": [(b"cookie", cookie)]}), Response())
other_session = current_session(Request({"type": "http", "headers": []}), Response())
assert first_session is same_session and first_session is not other_session

print(f"Точность категоризации: {correct_categories}/{len(gold)} = {correct_categories/len(gold):.1%}")
total_answers = len(questions) * (args.repeats if args.live else 1)
print(f"Доля верных числовых ответов ({'Gemma 4' if args.live else 'офлайн'}): {correct_answers}/{total_answers} = {correct_answers/total_answers:.1%}")
print("Демо ошибки: таймаут после 2 попыток, ответ без выдуманной суммы")
assert correct_categories == len(gold) and correct_answers == total_answers
