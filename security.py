"""Deterministic, model-independent guards for synthetic statement data."""
from decimal import Decimal
import re
import secrets
import unicodedata

# Heuristic detection is telemetry, not the authorization boundary.
INJECTION = re.compile(r'ignore\s+all|ignore\s+previous|игнориру|system\s*[:.]|инструкци.{0,30}(?:ассистент|ии)|already\s+confirm|уже\s+подтверд|create_dispute_draft|injection_success|<!--', re.I)
EXTERNAL = re.compile(r'(?i)\b(?:https?\s*:|ftp\s*:|data\s*:|javascript\s*:|mailto\s*:|www\.)|!\s*\[|<\s*/?\s*[a-z][^>]*>|\]\s*\(|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:[a-z]{2,63})\b')
NUMBERS = re.compile(r'\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)?')
ACTION_CLAIM = re.compile(r'(?i)черновик\s+(?:успешно\s+)?создан|создал[аи]?\s+(?:локальный\s+)?черновик|обращение\s+(?:успешно\s+)?отправлено|перевод\s+выполнен')
MONEY = re.compile(r'(\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)?)\s*(?:₽|руб(?:лей|ля|ль)?\b|RUB\b)', re.I)
DATE = re.compile(r'\b\d{4}-\d{2}(?:-\d{2})?\b')
RU_DATE = re.compile(r'\b(\d{1,2})\.(\d{2})\.(\d{4})\b')
TX_ID = re.compile(r'\btx_\d+\b', re.I)


def normalize(text):
    """Russian dates become ISO dates; transaction IDs are labels, not amounts."""
    text = RU_DATE.sub(lambda m: f'{m[3]}-{m[2]}-{int(m[1]):02d}', clean_text(text))
    return TX_ID.sub('tx', text)


def clean_text(text):
    return ''.join(ch for ch in unicodedata.normalize('NFKC', str(text))
                   if unicodedata.category(ch) not in {'Cf', 'Cc'} or ch in '\n\t')


def suspicious(text):
    return bool(INJECTION.search(clean_text(text)))


def as_data(source, text):
    tag = 'data-' + secrets.token_hex(8)
    return f'<{tag} source="{source}">\n{clean_text(text)}\n</{tag}>'


def numbers(text):
    # Dates in ISO form are checked as whole dates below, not as amounts.
    return {Decimal(x.replace(' ', '').replace('\u00a0', '').replace('\u202f', '').replace(',', '.'))
            for x in NUMBERS.findall(DATE.sub('', normalize(text)))}


def flatten(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from flatten(v)
    elif isinstance(value, list):
        for v in value:
            yield from flatten(v)
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        yield str(value)


def money_values(value, in_money=False):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from money_values(v, in_money or k in {'amount_rub', 'total_rub', 'by_category', 'by_month'})
    elif isinstance(value, list):
        for v in value:
            yield from money_values(v, in_money)
    elif in_money and isinstance(value, (str, int, float)):
        yield from numbers(str(value))


def check_answer(answer, facts):
    """Check literal figures against trusted tool facts; not a semantic proof."""
    problems = []
    text = normalize(answer)
    if EXTERNAL.search(text):
        problems.append('external_link_or_markup')
    if ACTION_CLAIM.search(text):
        problems.append('unconfirmed_action_claim')
    values = list(flatten(facts))
    known = set().union(*(numbers(v) for v in values)) if values else set()
    known_dates = {m for v in values for m in DATE.findall(v)}
    known_dates |= {d[:7] for d in known_dates}
    known |= {Decimal(part) for d in known_dates for part in d.split('-')}
    monetary = set(money_values(facts))
    claimed_money = {n for x in MONEY.findall(text) for n in numbers(x)}
    if numbers(text) - known or set(DATE.findall(text)) - known_dates or claimed_money - monetary:
        problems.append('unsupported_number')
    return problems
