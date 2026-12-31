"""Durable local task graph. All task transitions use short SQLite transactions."""
import contextlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import tomllib
import uuid
from . import bundles, ledger, settings, recovery

ROOT = Path('/var/lib/codex-relay')
CONF = Path('/etc/codex-relay')
ACTIVE = ('running','waiting')
TERMINAL_WITHOUT_RESULT = ('cancelled','failed','blocked','stopped','handoff_ready')
DONE = ('done',*TERMINAL_WITHOUT_RESULT)

def config():
    c = tomllib.loads((CONF/'relay.toml').read_text())
    for name in settings.DEPRECATED_FIELDS:
        c.pop(name,None)
    c.update(settings.validate(settings.extract(c)))
    return c

def valid_path(p):
    return (isinstance(p,str) and 0 < len(p) <= 250 and not p.startswith(('/', '-')) and
            all(x not in ('','.','..','.git','.codex','.env','HANDOFF.md') and
                not x.startswith('.env.') for x in p.split('/')) and
            not any(ch in p for ch in '\\\n\r\x00,:*?['))

def under(path, roots):
    return any(path == r or path.startswith(r+'/') for r in roots)

def source_allowed(value, cfg, root):
    if not isinstance(value, str):
        return False
    repo = Path(value)
    if not repo.is_absolute() or str(repo.resolve()) != value or len(repo.parts) < 3:
        return False
    if bundles.is_bundle(root, repo):
        return bundles.intact(root, repo)
    return (value in cfg.get('public_repositories', []) and
            (repo/'.git').is_dir() and not (repo/'.git').is_symlink())


def validate(spec, cfg, scan, *, root=ROOT):
    if not cfg['enabled']:
        raise ValueError('dispatch_disabled')
    if spec.get('public') is not True or not source_allowed(spec['repo'], cfg, root):
        raise ValueError('repository_not_approved')
    tasks, paths = spec['tasks'], spec['paths']
    if not isinstance(paths,list) or not 1 <= len(paths) <= 100 or not all(map(valid_path,paths)):
        raise ValueError('bad_scope')
    if not isinstance(tasks,list) or not 1 <= len(tasks) <= 32:
        raise ValueError('bad_tasks')
    seen = {}
    for task in tasks:
        name = task['name']
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,31}',name) or name.lower() in {'base','merged',*(x.lower() for x in seen)}:
            raise ValueError('bad_name')
        if task.get('handoff_mode','auto') not in ('auto','manual'):
            raise ValueError('bad_handoff_mode')
        if task.get('priority', 'normal') not in ('important','normal','simple'):
            raise ValueError('bad_priority')
        if set(task)-{'name','goal','write','verify','deps','handoff_mode','priority'}:
            raise ValueError('unexpected_key')
        deps = task.get('deps',[])
        if not isinstance(deps,list) or not set(deps) <= seen.keys():
            raise ValueError('dependencies_must_precede_task')
        write = task['write']
        if not isinstance(write,list) or not write or not all(valid_path(w) and under(w,paths) for w in write):
            raise ValueError('write_outside_scope')
        # Serialize overlapping writers. Their work will include predecessor patches.
        for prev, prior in seen.items():
            if any(under(a,prior) for a in write) or any(under(a,write) for a in prior):
                if prev not in deps:
                    deps.append(prev)
        task['deps'] = list(dict.fromkeys(deps))
        for value in [task['goal'], task['verify'], *paths, *write]:
            if not isinstance(value,str) or not value.strip() or len(value)>6000:
                raise ValueError('invalid_text')
            scan(value)
        seen[name]=write

class Store:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.path = self.root/'jobs.db'
        self.ledger = ledger.Ledger(self)
        with self.tx() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,repo TEXT,paths TEXT,created INT);
            CREATE TABLE IF NOT EXISTS jobs(run TEXT,name TEXT,spec TEXT,state TEXT,session INT DEFAULT 0,
              calls INT DEFAULT 0,tokens INT DEFAULT 0,tools INT DEFAULT 0,humans INT DEFAULT 0,
              reason TEXT DEFAULT '',question TEXT,answer TEXT,version INT DEFAULT 0,
              PRIMARY KEY(run,name));
            CREATE TABLE IF NOT EXISTS sessions(run TEXT,name TEXT,n INT,calls INT,tokens INT,tools INT,
              humans INT,state TEXT,reason TEXT,PRIMARY KEY(run,name,n));
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
            """)
            db.executescript(recovery.DDL)
            ledger.migrate(db)
        from . import notices
        notices.ensure(self)
    @contextlib.contextmanager
    def tx(self):
        db = sqlite3.connect(self.path,timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def submit(self,spec,cfg,scan,export,rid=None,*,bind=None):
        validate(spec,cfg,scan,root=self.root)
        rid = rid or uuid.uuid4().hex
        folder = self.root/rid
        folder.mkdir(mode=0o700)
        export(Path(spec['repo']),folder/'base',spec['paths'],scan)
        for p in (folder/'base').rglob('*'):
            scan(str(p.relative_to(folder/'base')))
        with self.tx() as db:
            if bind is not None:
                bind(db,folder/'base')
            db.execute('INSERT INTO runs VALUES(?,?,?,?)',(rid,spec['repo'],json.dumps(spec['paths']),time.time_ns()))
            for t in spec['tasks']:
                db.execute("INSERT INTO jobs(run,name,spec,state) VALUES(?,?,?,'queued')",
                           (rid,t['name'],json.dumps(t)))
        return rid

    def show(self,run):
        with self.tx() as db:
            rows=db.execute("SELECT run,name,state,session,calls,tokens,tools,humans,reason,question,version FROM jobs WHERE run=? ORDER BY rowid",(run,)).fetchall()
            if not rows:
                raise ValueError('unknown_run')
            history=db.execute('SELECT * FROM sessions WHERE run=? ORDER BY rowid',(run,)).fetchall()
            interruptions = [recovery.describe(r) for r in db.execute(
                recovery.QUERY + " AND j.run=? ORDER BY j.rowid", (run,))]
            result = dict(run=run,jobs=list(map(dict,rows)),history=list(map(dict,history)))
            if interruptions:
                result['interruptions'] = interruptions
            return result

    def get(self,key):
        with self.tx() as db:
            r = db.execute('SELECT * FROM jobs WHERE run=? AND name=?',key).fetchone()
            if r is None:
                raise ValueError('unknown_task')
            return dict(r)

    def recover(self):
        with self.tx() as db:
            rows=db.execute("SELECT run,name,session,state,version FROM jobs WHERE state IN ('running','waiting')").fetchall()
            db.execute("""UPDATE jobs SET state='blocked',reason='restart_inspect_checkpoint',
              version=version+1 WHERE state IN ('running','waiting')""")
            for row in rows:
                recovery.on_finish(db, (row['run'], row['name']), 'blocked')
            ledger.on_recover(db, rows)
            return [(x['run'],x['name']) for x in rows]

    def claim(self, *, admission=None):
        with self.tx() as db:
            if admission is not None:
                # The operator's one-run limit cannot authorize any other job.
                if (time.time() >= admission['expires_at'] or
                        db.execute("SELECT count(*) FROM jobs WHERE state IN ('running','waiting')").fetchone()[0]
                        >= admission['limit']):
                    return None
            for row in db.execute("""SELECT * FROM jobs j WHERE state='queued' AND NOT EXISTS
                    (SELECT 1 FROM task_interruptions i WHERE i.run=j.run AND i.name=j.name
                     AND i.next_at>?) ORDER BY j.rowid""", (time.time(),)).fetchall():
                if admission is not None and (row['run']!=admission['run'] or
                        admission['tasks'].get(row['name'])!=row['version']):
                    continue
                spec=json.loads(row['spec'])
                key=(row['run'],row['name'])
                states=dict(db.execute('SELECT name,state FROM jobs WHERE run=?',(key[0],)))
                deps=[states[x] for x in spec['deps']]
                if any(x in TERMINAL_WITHOUT_RESULT for x in deps):
                    db.execute("UPDATE jobs SET state='blocked',reason='dependency',version=version+1 WHERE run=? AND name=?",key)
                elif all(x=='done' for x in deps):
                    if not recovery.can_claim(db, key, time.time()):
                        continue
                    pickup = None
                    if row['reason']=='handoff' and row['session']:
                        import hashlib
                        prior=f'{key[0]}/{key[1]}/s{row["session"]}/'
                        digests=[db.execute('SELECT value FROM meta WHERE key=?',
                                  ('sealed:'+prior+name,)).fetchone() for name in ('candidate.patch','HANDOFF.md')]
                        if all(digests):
                            pickup=hashlib.sha256(json.dumps([*key,row['session'],row['spec'],
                                                               *[r[0] for r in digests]]).encode()).hexdigest()
                            if not db.execute('INSERT OR IGNORE INTO meta VALUES(?,?)',
                                              ('pickup:'+pickup,json.dumps(row['version']))).rowcount:
                                continue
                    db.execute("""UPDATE jobs SET state='running',session=session+1,calls=0,tokens=0,tools=0,
                    humans=0,reason='',answer=NULL,question=NULL,version=version+1 WHERE run=? AND name=?""",key)
                    sid=ledger.on_claim(db,key[0],key[1],int(row['session'] or 0)+1)
                    if pickup:
                        db.execute('INSERT INTO meta VALUES(?,?)',('automatic-pickup:'+sid,json.dumps(pickup)))
                    if admission is not None:
                        db.execute('INSERT INTO meta(key,value) VALUES(?,?)',
                            ('operator-admission:'+sid,json.dumps(dict(source='operator',run=key[0],
                             task=key[1],limit=admission['limit'],confirmed_at=admission['confirmed_at'],
                             expires_at=admission['expires_at']))))
                    return key
        return None

    def change(self,key,states=ACTIVE,**values):
        if not set(values)<=set('state reason question answer tokens tools humans'.split()):
            raise ValueError('invalid_change')
        with self.tx() as db:
            q=','.join(k+'=?' for k in values)
            n=db.execute(f"UPDATE jobs SET {q},version=version+1 WHERE run=? AND name=? AND state IN ({','.join('?' for _ in states)})",
                    (*values.values(),*key,*states)).rowcount
            if n==1:
                ledger.on_change(db,key[0],key[1],values)
            return n==1

    def reserve(self,key,session,limit):
        with self.tx() as db:
            result=db.execute("""UPDATE jobs SET calls=calls+1,version=version+1 WHERE run=? AND name=?
            AND state='running' AND session=? AND calls<? RETURNING calls""",(*key,session,min(limit,80))).fetchone()
            if result is None:
                raise ValueError('call_budget_closed')
            return result[0]

    def finish(self,key,state,reason,*,interruption=None,session=None):
        with self.tx() as db:
            row=db.execute('SELECT state,session FROM jobs WHERE run=? AND name=?',key).fetchone()
            if (not row or row['state'] not in ACTIVE
                    or (session is not None and row['session']!=session)):
                return
            if interruption is not None:
                state=recovery.schedule(db,key,reason,**interruption)
            else:
                db.execute('DELETE FROM task_interruptions WHERE run=? AND name=?',key)
            n=db.execute("""UPDATE jobs SET state=?,reason=?,question=NULL,answer=NULL,version=version+1
                WHERE run=? AND name=? AND state IN ('running','waiting')""",(state,reason,*key)).rowcount
            db.execute("""INSERT OR REPLACE INTO sessions SELECT run,name,session,calls,tokens,tools,humans,state,reason
                  FROM jobs WHERE run=? AND name=?""",key)
            if n==1:
                recovery.on_finish(db, key, state)
                row=db.execute('SELECT session FROM jobs WHERE run=? AND name=?',key).fetchone()
                ledger.on_finish(db,key[0],key[1],int(row['session'] or 0),state,reason)
                if interruption is not None and state in ('paused', 'queued'):
                    from . import notices
                    item=db.execute('SELECT retries,retry_limit,next_at FROM task_interruptions '
                                    'WHERE run=? AND name=?',key).fetchone()
                    if item is not None:
                        notices.emit(db, kind='paused' if state=='paused' else 'retrying',
                                      run=key[0], task=key[1], stage='retry',
                                      code=reason, retries=int(item['retries']),
                                      retry_limit=int(item['retry_limit']),
                                      next_at=item['next_at'], message=reason)

    def answer(self,key,qid,text,scan,human=False):
        if not isinstance(text,str) or not 0<len(text.strip())<=4000:
            raise ValueError('invalid_answer')
        scan(text)
        with self.tx() as db:
            n=db.execute("""UPDATE jobs SET state='running',question=NULL,answer=?,humans=humans+?,
                 version=version+1 WHERE run=? AND name=? AND state='waiting' AND version=?""",
                 (text,int(human),*key,qid)).rowcount
            if n!=1:
                raise ValueError('stale_question')
            ledger.on_answer(db,key[0],key[1],human)
    def cancel(self,run):
        with self.tx() as db:
            # Cancelling queued feedback must not rewrite its completed predecessor.
            rows=db.execute("""SELECT run,name,session,state,version FROM jobs WHERE run=?
                AND state IN ('running','waiting','queued')
                AND NOT (state='queued' AND (reason IN ('followup','retry_requested') OR EXISTS
                 (SELECT 1 FROM task_interruptions i WHERE i.run=jobs.run AND i.name=jobs.name)))""",(run,)).fetchall()
            n=db.execute("""UPDATE jobs SET state='cancelled',question=NULL,answer=NULL,version=version+1
                 WHERE run=? AND state IN ('running','waiting','queued','paused')""",(run,)).rowcount
            db.execute('DELETE FROM task_interruptions WHERE run=?',(run,))
            if n:
                db.execute('DELETE FROM run_cooldowns WHERE run=?', (run,))
                ledger.on_cancel(db,run,rows)
            return n
    def meta(self,k,v=None):
        with self.tx() as db:
            if v is not None:
                db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',(k,json.dumps(v)))
            row=db.execute('SELECT value FROM meta WHERE key=?',(k,)).fetchone()
            return json.loads(row[0]) if row else None
