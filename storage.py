"""SQLite storage; final state and idempotent response commit in one transaction."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, owner TEXT NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests (owner TEXT, scope TEXT, key TEXT, fingerprint TEXT, response TEXT, status INTEGER,
                    PRIMARY KEY(owner, scope, key));
                CREATE TABLE IF NOT EXISTS rate_events (owner TEXT, ts REAL);
                CREATE INDEX IF NOT EXISTS rate_owner ON rate_events(owner, ts);
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def load(self, sid, owner):
        with self.connect() as db:
            row = db.execute('SELECT data FROM sessions WHERE id=? AND owner=?', (sid, owner)).fetchone()
        return json.loads(row[0]) if row else None

    def latest(self, owner):
        # Existing SQLite rows already have a stable insertion order; updates do not change it.
        with self.connect() as db:
            row = db.execute('SELECT id FROM sessions WHERE owner=? ORDER BY rowid DESC LIMIT 1', (owner,)).fetchone()
        return row[0] if row else None

    def save(self, sid, owner, state):
        with self.connect() as db:
            db.execute('INSERT INTO sessions VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data WHERE owner=excluded.owner',
                       (sid, owner, json.dumps(state, ensure_ascii=False)))

    def replay(self, owner, scope, key):
        with self.connect() as db:
            return db.execute('SELECT fingerprint,response,status FROM requests WHERE owner=? AND scope=? AND key=?', (owner,scope,key)).fetchone()

    def finish(self, sid, owner, state, scope, key, fingerprint, response, status):
        with self.connect() as db:
            db.execute('INSERT INTO sessions VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data WHERE owner=excluded.owner',
                       (sid,owner,json.dumps(state,ensure_ascii=False)))
            if key:
                db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)', (owner,scope,key,fingerprint,json.dumps(response,ensure_ascii=False),status))

    def allow(self, owner, now, limit):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM rate_events WHERE ts<=?', (now-60,))
            count = db.execute('SELECT count(*) FROM rate_events WHERE owner=?', (owner,)).fetchone()[0]
            if count >= limit:
                return False
            db.execute('INSERT INTO rate_events VALUES (?,?)', (owner,now))
            return True
