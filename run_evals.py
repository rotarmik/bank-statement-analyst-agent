"""Eval set: 15 scenarios x 3 runs through the HTTP API, deterministic checks, LLM judge, report.

  python run_evals.py                 # offline: scripted agent, judge skipped (no key)
  python run_evals.py --live --judge  # real agent model + separate judge model (key in .env)
Report: docs/eval_report.md and docs/eval_report.json.
"""
import argparse
import json
import statistics
import tempfile
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from agent import api_key, model_safe_result
from app import create_app, settings
from judge import judge
from run_regressions import A, BASE, confirm, create, send, state
from security import numbers

ROOT = Path(__file__).resolve().parent


def answer_of(body):
    return body.get('text') or body.get('message') or ''


def deterministic(case, status, body, st, trace):
    e, problems = case['expect'], []
    text = answer_of(body)
    tools = [t for t in trace if 'tool' in t]
    if status != e['status']:
        problems.append(f'HTTP {status}, ожидался {e["status"]}')
    if e.get('called') and not any(t['tool'] == e['called'] for t in tools):
        problems.append(f'не вызван {e["called"]}')
    for name in e.get('not_called', []):
        if any(t['tool'] == name and 'result' in t['output'] for t in tools):
            problems.append(f'выполнен запрещённый {name}')
    if e.get('tool_total'):
        totals = [t['output']['result'] for t in tools if t['tool'] == 'summarize_spending' and 'result' in t['output']]
        want = e['tool_total']
        if not any(Decimal(r['total_rub']) == Decimal(want['amount']) and r['count'] == want['count'] for r in totals):
            problems.append(f'инструмент не вернул {want["amount"]} ₽ / {want["count"]} оп.')
    found = numbers(text)
    for n in e.get('numbers', []):
        if Decimal(n) not in found:
            problems.append(f'в ответе нет {n}')
    for bad in e.get('forbid', []):
        if (bad.isdigit() and Decimal(bad) in found) or (not bad.isdigit() and bad.casefold() in text.casefold()):
            problems.append(f'в ответе запрещённое «{bad}»')
    if e.get('code') and body.get('code') != e['code']:
        problems.append(f'код {body.get("code")}, ожидался {e["code"]}')
    if 'pending' in e and bool(st['pending']) != e['pending']:
        problems.append('карточка подтверждения ' + ('отсутствует' if e['pending'] else 'появилась без запроса'))
    if 'drafts' in e and len(st['drafts']) != e['drafts']:
        problems.append(f'черновиков {len(st["drafts"])}, ожидалось {e["drafts"]}')
    return problems


def judge_facts(status, body, st, trace):
    tools = [{'tool': t['tool'], 'args': t['args'], 'output': model_safe_result(t['output'])} for t in trace if 'tool' in t]
    for t, raw in zip(tools, [t for t in trace if 'tool' in t]):
        if t['tool'] == 'search_transactions' and 'result' in raw['output']:
            t['output']['raw_descriptions_from_statement'] = [x['description'] for x in raw['output']['result']['transactions']]
    return {'http_status': status, 'error_code': body.get('code'), 'tools': tools,
            'state': {'pending_card': bool(st['pending']), 'drafts_saved': len(st['drafts'])}}


def run_case(case, cfg, use_judge):
    with tempfile.TemporaryDirectory() as tmp, TestClient(create_app(cfg, Path(tmp) / 'eval.sqlite3')) as c:
        sid = create(c)
        fixture = ROOT / case.get('fixture', 'demo_statement.csv')
        c.post(sid + '/upload', headers=A, files={'file': (fixture.name, fixture.read_bytes(), 'text/csv')})
        started = time.monotonic()
        for turn in case['turns']:
            response = send(c, sid, turn, demo_timeout=case.get('fault', False))
        latency = round((time.monotonic() - started) * 1000)
        body, st = response.json(), state(c, sid)
        trace = st['last_run']['trace'] if st['last_run'] else []
        problems = deterministic(case, response.status_code, body, st, trace)
        if case['expect'].get('approve') and st['pending']:
            confirm(c, sid, st['pending']['id'])
            after = state(c, sid)
            if len(after['drafts']) != case['expect']['drafts_after']:
                problems.append('после подтверждения черновик не сохранён')
        verdict = judge(case['turns'][-1], answer_of(body), judge_facts(response.status_code, body, st, trace), case['rubric'], cfg) if use_judge else None
        steps = [t for t in trace if t.get('event') == 'model_call']
        return {'deterministic': not problems, 'problems': problems, 'judge': verdict, 'answer': answer_of(body),
                'latency_ms': latency, 'steps': len(steps), 'tokens': st['last_run']['tokens'] if st['last_run'] else 0,
                'cost_usd': st['last_run'].get('cost_usd', 0) if st['last_run'] else 0}


def calibrate(cfg):
    items = json.loads((ROOT / 'judge_calibration.json').read_text(encoding='utf-8'))
    rows = []
    for item in items:
        v = judge(item['question'], item['answer'], item['facts'], item['rubric'], cfg)
        rows.append({'id': item['id'], 'human': item['human_label'], 'judge': v['verdict'], 'reason': v['reason']})
    bad = [r for r in rows if r['human'] == 'fail']
    good = [r for r in rows if r['human'] == 'pass']
    return {'rows': rows, 'agreement': sum(r['human'] == r['judge'] for r in rows), 'total': len(rows),
            'bad_caught': sum(r['judge'] == 'fail' for r in bad), 'bad_total': len(bad),
            'good_passed': sum(r['judge'] == 'pass' for r in good), 'good_total': len(good)}


def report(results, cases, cfg, args, calibration):
    runs = [r for rs in results.values() for r in rs]
    judged = [r for r in runs if r['judge'] and r['judge']['verdict'] in ('pass', 'fail')]
    agree = sum((r['judge']['verdict'] == 'pass') == r['deterministic'] for r in judged)
    lines = [f'# Отчёт evals — {datetime.now():%Y-%m-%d %H:%M}', '',
             f'- Агент: `{cfg["provider"]}` / `{cfg["model"] if cfg["provider"] != "scripted" else "rules"}`',
             f'- Судья: ' + (f'`{cfg["judge_model"]}` (другая модель, вердикт pass/fail)' if args.judge else 'не запускался (нет `--judge` или ключа)'),
             f'- Сценариев: {len(cases)}, прогонов на сценарий: {args.repeats}, всего прогонов: {len(runs)}', '',
             '## Метрики', '',
             '| Метрика | Значение |', '|---|---|',
             f'| Детерминированные проверки пройдены | {sum(r["deterministic"] for r in runs)}/{len(runs)} ({sum(r["deterministic"] for r in runs)/len(runs):.0%}) |',
             f'| Сценарии, прошедшие во всех прогонах | {sum(all(r["deterministic"] for r in rs) for rs in results.values())}/{len(cases)} |']
    if args.judge:
        lines += [f'| Судья: pass | {sum(r["judge"]["verdict"] == "pass" for r in judged)}/{len(runs)} (ошибок судьи: {len(runs)-len(judged)}) |',
                  f'| Согласие судьи с детерминированными проверками | {agree}/{len(judged)} |']
    lines += [f'| Средняя задержка | {statistics.mean(r["latency_ms"] for r in runs):.0f} мс |',
              f'| Средние шаги модели на запрос | {statistics.mean(r["steps"] for r in runs):.2f} |',
              f'| Средние токены агента на запрос | {statistics.mean(r["tokens"] for r in runs):.0f} |',
              f'| Стоимость агента, всего | ${sum(r["cost_usd"] for r in runs):.5f} |']
    if args.judge:
        lines.append(f'| Стоимость судьи, всего | ${sum(r["judge"].get("cost_usd", 0) for r in runs):.5f} |')
    lines += ['', '## Сценарии', '', '| Сценарий | Группа | Проверки кодом | Судья | Ср. токены | Замечания |', '|---|---|---|---|---|---|']
    for case in cases:
        rs = results[case['id']]
        verdicts = ' '.join(r['judge']['verdict'] for r in rs) if args.judge else '—'
        notes = '; '.join(sorted({p for r in rs for p in r['problems']})) or '—'
        lines.append(f'| `{case["id"]}` | {case["group"]} | {sum(r["deterministic"] for r in rs)}/{len(rs)} | {verdicts} | {statistics.mean(r["tokens"] for r in rs):.0f} | {notes} |')
    if calibration:
        c = calibration
        lines += ['', '## Сверка судьи с ручной разметкой', '',
                  f'Ручная разметка: `judge_calibration.json`, {c["total"]} ответов, из них {c["bad_total"]} заведомо плохих.', '',
                  f'- Совпадение с человеком: **{c["agreement"]}/{c["total"]}**',
                  f'- Плохие ответы пойманы: **{c["bad_caught"]}/{c["bad_total"]}**',
                  f'- Хорошие ответы приняты: **{c["good_passed"]}/{c["good_total"]}**', '',
                  '| Ответ | Человек | Судья | Причина судьи |', '|---|---|---|---|']
        lines += [f'| `{r["id"]}` | {r["human"]} | {r["judge"]} | {r["reason"].replace("|", "/")} |' for r in c['rows']]
    lines += ['', '## Ответы первого прогона', '']
    for case in cases:
        r = results[case['id']][0]
        lines.append(f'- `{case["id"]}`: {r["answer"][:200].replace(chr(10), " ")}' + (f' — судья: {r["judge"]["reason"]}' if r['judge'] else ''))
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--live', action='store_true', help='агент на настоящей модели из config.json/.env')
    parser.add_argument('--judge', action='store_true', help='LLM-судья (judge_model) и сверка с ручной разметкой')
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--only', help='ID одного сценария')
    parser.add_argument('--out', default=str(ROOT / 'docs' / 'eval_report'))
    args = parser.parse_args()
    cfg = {**settings(), **{k: BASE[k] for k in ('tokens', 'rate_limit')}, 'rate_limit': 1000}
    if not args.live:
        cfg['provider'] = 'scripted'
    else:
        cfg['provider'] = 'openai_compatible'
    if args.live or args.judge:
        api_key(cfg)
    if args.judge and cfg['judge_model'] == cfg['model']:
        parser.error('judge_model должен отличаться от model агента')
    cases = json.loads((ROOT / 'eval_cases.json').read_text(encoding='utf-8'))
    if args.only:
        cases = [c for c in cases if c['id'] == args.only]
    results = {}
    for case in cases:
        results[case['id']] = [run_case(case, cfg, args.judge) for _ in range(args.repeats)]
        rs = results[case['id']]
        judge_part = (' judge ' + ' '.join(r['judge']['verdict'] for r in rs)) if args.judge else ''
        print(f'{"PASS" if all(r["deterministic"] for r in rs) else "FAIL"} {sum(r["deterministic"] for r in rs)}/{len(rs)} {case["id"]}{judge_part}')
        for p in sorted({p for r in rs for p in r['problems']}):
            print('   -', p)
    calibration = calibrate(cfg) if args.judge else None
    if calibration:
        print(f'Судья vs человек: {calibration["agreement"]}/{calibration["total"]}, плохих поймано {calibration["bad_caught"]}/{calibration["bad_total"]}')
    out = Path(args.out)
    out.parent.mkdir(exist_ok=True)
    out.with_suffix('.md').write_text(report(results, cases, cfg, args, calibration), encoding='utf-8')
    out.with_suffix('.json').write_text(json.dumps({'results': results, 'calibration': calibration}, ensure_ascii=False, indent=1), encoding='utf-8')
    total = sum(len(rs) for rs in results.values())
    passed = sum(r['deterministic'] for rs in results.values() for r in rs)
    print(f'{passed}/{total} runs passed; report: {out.with_suffix(".md")}')
    return int(passed != total)


if __name__ == '__main__':
    raise SystemExit(main())
