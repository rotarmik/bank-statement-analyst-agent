"""Thin HTTP layer for the reliable statement agent (single Uvicorn worker)."""
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Literal

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from agent import run_agent
from core import parse_csv, parse_pdf, patterns, summary
from storage import Store

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger('uvicorn.error')


def settings():
    cfg = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
    env = {}
    if (ROOT / '.env').exists():
        for line in (ROOT / '.env').read_text(encoding='utf-8').splitlines():
            name, sep, value = line.partition('=')
            if sep and not name.startswith('#'):
                env[name.strip()] = value.strip().strip('"').strip("'")
    env.update(os.environ)
    for key in ('provider', 'model', 'base_url', 'db_path'):
        if key.upper() in env:
            cfg[key] = env[key.upper()]
    for key, default in {'max_steps':4, 'max_tokens':30000, 'request_timeout':45,
                         'model_timeout':20, 'rate_limit':30, 'confirmation_ttl':300}.items():
        cfg[key] = int(env.get(key.upper(), cfg.get(key, default)))
        if cfg[key] <= 0:
            raise ValueError(f'{key} must be positive')
    cfg['tokens'] = {name: env.get(var, '') for name, var in [('client_a','DEMO_TOKEN_A'),('client_b','DEMO_TOKEN_B')]}
    return cfg


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Message(Strict):
    text: str = Field(min_length=1,max_length=2000)
    demo_timeout: bool = False


class Confirm(Strict):
    action_id: str = Field(min_length=1,max_length=128)
    decision: Literal['approve','reject']


def demo_state():
    return {'transactions':parse_csv((ROOT/'demo_statement.csv').read_bytes()), 'source':'Синтетическая выписка',
            'history':[], 'pending':None, 'drafts':[], 'inflight':None, 'last_run':None, 'is_demo':True}


def create_app(config=None, db_path=None):
    cfg = settings() if config is None else config
    tokens = [v for v in cfg.get('tokens',{}).values() if v]
    if len(tokens) != len(set(tokens)):
        raise ValueError('Demo tokens must be different')
    store = Store(db_path or cfg.get('db_path',ROOT/'data'/'sessions.sqlite3'))
    app = FastAPI(title='Аналитик банковских выписок — ДЗ 2')
    locks = {}
    locks_guard = Lock()
    auth_scheme = HTTPBearer(auto_error=False)

    def owner(credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme)):
        if credentials:
            for name, token in cfg.get('tokens',{}).items():
                if token and hmac.compare_digest(credentials.credentials.encode(),token.encode()):
                    return name
        raise HTTPException(401,'Неверный или отсутствующий токен')

    @app.middleware('http')
    async def request_id(request, call_next):
        request.state.rid = 'r_'+secrets.token_hex(8)
        response = await call_next(request)
        if 'X-Request-ID' not in response.headers:
            response.headers['X-Request-ID'] = request.state.rid
        return response

    def error(request, code, message, status):
        return JSONResponse({'status':'error','code':code,'message':message,'request_id':request.state.rid},status_code=status)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        codes = {401:'unauthorized',404:'not_found',409:'conflict',422:'validation',429:'rate_limit',503:'model_unavailable'}
        return error(request,codes.get(exc.status_code,'bad_request'),str(exc.detail),exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation(request, exc):
        fields = ', '.join('.'.join(map(str,e['loc'])) for e in exc.errors())
        return error(request,'validation','Проверьте поля: '+fields,422)

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        LOG.error('request_id=%s internal_error=%s',request.state.rid,type(exc).__name__)
        return error(request,'internal_error','Не удалось обработать запрос.',500)

    @contextmanager
    def locked(scope):
        with locks_guard:
            lock = locks.setdefault(scope,Lock())
            acquired = lock.acquire(blocking=False)
        if not acquired:
            raise HTTPException(409,'В этой сессии уже выполняется запрос')
        try:
            yield
        finally:
            with locks_guard:
                lock.release()
                locks.pop(scope,None)

    def get(sid, client):
        state = store.load(sid,client)
        if state is None:
            raise HTTPException(404,'Диалог не найден')
        return state

    def rate(client):
        if not store.allow(client,time.time(),cfg.get('rate_limit',30)):
            raise HTTPException(429,'Попробуйте через минуту')

    def identity(request, payload):
        key = request.headers.get('Idempotency-Key')
        if key is not None and not 1 <= len(key) <= 128:
            raise HTTPException(422,'Некорректный Idempotency-Key')
        fp = hashlib.sha256(json.dumps(payload,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        return key, fp

    def replay(client, scope, key, fp):
        saved = store.replay(client,scope,key) if key else None
        if saved:
            if saved[0] != fp:
                raise HTTPException(409,'Этот ключ уже использован для другого запроса')
            body = json.loads(saved[1])
            return JSONResponse(body,status_code=saved[2],headers={'X-Request-ID':body['request_id']})

    def finish(request, sid, client, state, scope, key, fp, body, status=200):
        body['request_id'] = request.state.rid
        state['inflight'] = None
        store.finish(sid,client,state,scope,key,fp,body,status)
        LOG.info('request_id=%s session=%s status=%s code=%s',request.state.rid,sid,body.get('status'),body.get('code','-'))
        return JSONResponse(body,status_code=status)

    @app.get('/')
    def index():
        return FileResponse(ROOT/'static'/'index.html')

    @app.get('/health')
    def health():
        return {'status':'ok'}

    @app.post('/sessions',status_code=201)
    def create(request:Request,client=Depends(owner)):
        key,fp = identity(request,{})
        with locked('create:'+client):
            cached = replay(client,'create',key,fp)
            if cached is not None: return cached
            rate(client)
            sid = 's_'+secrets.token_hex(16)
            return finish(request,sid,client,demo_state(),'create',key,fp,{'status':'created','session_id':sid},201)

    @app.get('/sessions/latest')
    def latest_session(client=Depends(owner)):
        rate(client)
        return {'session_id':store.latest(client)}

    @app.get('/sessions/{sid}')
    def state(sid:str,client=Depends(owner)):
        s = get(sid,client)
        rate(client)
        status = 'needs_confirmation' if s['pending'] else 'ready'
        if s['inflight']: status = 'running_or_interrupted'
        return {'session_id':sid,'status':status,'history':s['history'],'pending':s['pending'],
                'drafts':s['drafts'],'last_run':s['last_run'],'source':s['source'],
                'is_demo':s.get('is_demo',s['source']=='Синтетическая выписка')}

    @app.post('/sessions/{sid}/messages')
    def send(sid:str,msg:Message,request:Request,client=Depends(owner)):
        started = time.monotonic()
        with locked(client+':'+sid):
            s = get(sid,client)
            scope = sid+':messages'
            key,fp = identity(request,msg.model_dump())
            cached = replay(client,scope,key,fp)
            if cached is not None: return cached
            if s['inflight']:
                old = s['inflight']
                # Process restarted mid-run: keep the saved checkpoint, never silently replay the old request.
                interrupted = {'status':'error','code':'interrupted','message':'Предыдущий запрос прерван. Повторите с новым ключом.', 'request_id':old['request_id']}
                s['history'].append({'role':'assistant','content':interrupted['message']})
                s['inflight'] = None
                store.finish(sid,client,s,scope,old.get('key'),old['fingerprint'],interrupted,503)
                cached = replay(client,scope,key,fp)
                if cached is not None: return cached
            rate(client)
            if not msg.text.strip(): raise HTTPException(422,'Сообщение пустое')
            if s['pending'] and s['pending']['expires_ts'] <= time.time():
                s['pending'] = None
                store.save(sid,client,s)
            if s['pending']:
                raise HTTPException(409,'Сначала подтвердите или отклоните действие через /confirm')
            previous = s['history'][:]
            s['history'].append({'role':'user','content':msg.text})
            # Write capability is deliberately outside the LLM's tool set.
            from actions import proposal
            action = proposal(msg.text,s['transactions'],cfg.get('confirmation_ttl',300))
            if action:
                if action.get('error'):
                    body = {'status':'error','code':'unknown_transaction','message':action['error']}
                    s['history'].append({'role':'assistant','content':body['message']})
                    return finish(request,sid,client,s,scope,key,fp,body,422)
                s['pending'] = action
                text = 'Создать локальный черновик обращения? Подтвердите отдельно. В банк ничего не отправляется.'
                s['history'].append({'role':'assistant','content':text})
                return finish(request,sid,client,s,scope,key,fp,{'status':'needs_confirmation','text':text,'action':action})
            s['inflight'] = {'key':key,'fingerprint':fp,'request_id':request.state.rid}
            s['last_run'] = {'trace':[],'steps':0,'tokens':0,'request_id':request.state.rid}
            store.save(sid,client,s)
            def checkpoint(progress):
                s['last_run'] = {**progress,'request_id':request.state.rid}
                store.save(sid,client,s)
                LOG.info('request_id=%s step=%s tokens=%s tools=%s',request.state.rid,progress['steps'],progress['tokens'],[x['tool'] for x in progress['trace']])
            result = run_agent(msg.text,s['transactions'],cfg,'timeout' if msg.demo_timeout else None,
                               history=previous,checkpoint=checkpoint,deadline=started+cfg.get('request_timeout',45),source=s['source'])
            s['last_run'] = {k:result[k] for k in ('trace','steps','tokens')} | {'request_id':request.state.rid}
            s['history'].append({'role':'assistant','content':result['answer'],'model_safe':cfg['provider']=='openai_compatible' and not result['code'] and not any(t.get('security',{}).get('event')=='suspected_injection' or 'untrusted_descriptions' in t.get('model_input','') for t in result['trace'])})
            if result['code']:
                body = {'status':'error','code':result['code'],'message':result['answer'],'trace':result['trace']}
                status = 503 if result['code'] in ('timeout','tool_timeout','model_unavailable') else 200
            else:
                body = {'status':'answer','text':result['answer'],'trace':result['trace']}
                status = 200
            return finish(request,sid,client,s,scope,key,fp,body,status)

    @app.post('/sessions/{sid}/confirm')
    def confirm(sid:str,msg:Confirm,request:Request,client=Depends(owner)):
        with locked(client+':'+sid):
            s = get(sid,client)
            scope = sid+':confirm'
            key,fp = identity(request,msg.model_dump())
            cached = replay(client,scope,key,fp)
            if cached is not None: return cached
            rate(client)
            pending = s['pending']
            if not pending or pending['id'] != msg.action_id or pending['expires_ts'] <= time.time():
                raise HTTPException(409,'Карточка устарела или номер действия неверный')
            from actions import apply_decision
            text,draft = apply_decision(s,msg.decision)
            s['history'].append({'role':'assistant','content':text})
            return finish(request,sid,client,s,scope,key,fp,{'status':'answer','text':text,'draft':draft})

    @app.get('/sessions/{sid}/dashboard')
    def dashboard(sid:str,client=Depends(owner)):
        s = get(sid,client)
        rate(client)
        tx = s['transactions']
        return {'source':s['source'],'is_demo':s.get('is_demo',s['source']=='Синтетическая выписка'),'provider':cfg['provider'],'model':cfg['model'],'transactions':len(tx),
                'summary':summary(tx),'patterns':patterns(tx),'recent':sorted(tx,key=lambda x:x['date'],reverse=True)[:12]}

    @app.post('/sessions/{sid}/upload')
    def upload(sid:str,request:Request,file:UploadFile=File(...),client=Depends(owner)):
        with locked(client+':'+sid):
            s = get(sid,client)
            name = Path(file.filename or '').name
            suffix = Path(name).suffix.lower()
            if suffix not in ('.csv','.pdf'): raise HTTPException(400,'Поддерживаются CSV и текстовый PDF')
            content = file.file.read(2_000_001)
            if len(content)>2_000_000: raise HTTPException(400,'Лимит файла: 2 МБ')
            scope = sid+':upload'
            key,fp = identity(request,{'name':name,'sha256':hashlib.sha256(content).hexdigest()})
            cached = replay(client,scope,key,fp)
            if cached is not None: return cached
            rate(client)
            if s['pending'] or s['inflight']: raise HTTPException(409,'Сначала завершите текущую операцию или создайте новый диалог')
            try:
                tx = parse_csv(content) if suffix=='.csv' else parse_pdf(content)
            except (ValueError,UnicodeError,ArithmeticError):
                raise HTTPException(400,'Не удалось прочитать выписку. Проверьте формат.')
            # Keep existing drafts linked to their original transaction snapshot; clear old chat on replacement.
            s.update(transactions=tx,source=name,history=[],last_run=None,is_demo=False)
            return finish(request,sid,client,s,scope,key,fp,{'status':'uploaded','loaded':len(tx),'source':name})

    return app


app = create_app()
