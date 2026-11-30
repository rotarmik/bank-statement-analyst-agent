"""Explicit, local action; only confirmation can commit a draft."""
import re
import secrets
import time
from datetime import datetime, timezone


def proposal(text, transactions, ttl):
    # Full match: a command embedded in a long question or tool output cannot trigger this branch.
    match = re.fullmatch(r'\s*(?:создай|создать|подготовь)\s+(?:локальный\s+)?черновик обращения по операции\s+(tx_\d+)\s*[.!]?\s*',text,re.I)
    if not match: return None
    transaction = next((t for t in transactions if t['id']==match[1].lower()),None)
    if transaction is None: return {'error':'Операция не найдена в текущей выписке'}
    expires = time.time()+ttl
    return {'id':'a_'+secrets.token_hex(16),'tool':'create_dispute_draft',
            'args':{'transaction_id':transaction['id'],'date':transaction['date'],'amount_rub':transaction['amount_rub']},
            'expires_at':datetime.fromtimestamp(expires,timezone.utc).isoformat(),'expires_ts':expires,
            'description':'Создать локальный черновик обращения; деньги и банковский счёт не меняются.'}


def apply_decision(state, decision):
    action = state['pending']
    state['pending'] = None
    if decision=='reject': return 'Создание черновика отменено.',None
    draft = {'id':'d_'+action['id'][2:],'action_id':action['id'],**action['args'],
             'status':'draft','created_at':datetime.now(timezone.utc).isoformat(),'source':state['source']}
    draft['text'] = (
        'Черновик обращения по банковской операции\n\n'
        'Здравствуйте! Прошу проверить указанную операцию и разъяснить основания её проведения.\n\n'
        f"Номер операции: {draft['transaction_id']}\n"
        f"Дата: {draft['date']}\n"
        f"Сумма операции: {draft['amount_rub']} ₽\n\n"
        'Причина обращения (уточнить): ____________________\n'
        'Прошу сообщить результат проверки.\n\n'
        'Локальный черновик. В банк не отправлен.'
    )
    state['drafts'].append(draft)
    return f"Создан локальный черновик {draft['id']} по операции {draft['transaction_id']}. В банк не отправлен.",draft
