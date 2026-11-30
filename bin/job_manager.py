"""Persistent, detached Codex worker queue with bounded dynamic concurrency."""
import contextlib
import json
import os
import threading
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

ACTIVE = ('queued', 'running', 'cancelling')
EFFORT = re.compile(r'[a-z][a-z0-9_-]{0,31}\\Z')


class TaskError(ValueError):
    pass


def git(cwd, *args):
    return subprocess.run(['git', '-C', cwd, *args], capture_output=True, text=True, timeout=30, check=True).stdout.strip()


def project_root(cwd):
    try:
        path = str(Path(cwd).expanduser().resolve(strict=True))
        if not os.path.isdir(path):
            raise OSError()
    except (OSError, RuntimeError, TypeError, ValueError):
        raise TaskError('请选择一个存在的项目目录。') from None
    try:
        root = git(path, 'rev-parse', '--show-toplevel')
        common = Path(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
        if common.name == '.git' and common.is_dir():
            return str(common.parent.resolve())
        return str(Path(root).resolve())
    except (FileNotFoundError, subprocess.SubprocessError):
        return path


class Jobs:
    def __init__(self, data, catalog, find_codex, resolve_session, observed, worker_entry=None, parent_context=None):
        self.data = Path(data)
        self.catalog, self.find_codex = catalog, find_codex
        self.resolve_session, self.observed = resolve_session, observed
        self.worker_entry = worker_entry
        self.parent_context = parent_context or (lambda: None)

    @contextlib.contextmanager
    def db(self):
        self.data.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.data / 'tasks.sqlite3', timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.executescript('''
              CREATE TABLE IF NOT EXISTS global_preferences(
                id INTEGER PRIMARY KEY CHECK(id=1), model TEXT, effort TEXT, max_parallel INTEGER DEFAULT 4);
              CREATE TABLE IF NOT EXISTS tasks(
                id TEXT PRIMARY KEY, batch_id TEXT, title TEXT, project TEXT, cwd TEXT, source TEXT, status TEXT,
                progress TEXT, created REAL, started REAL, finished REAL, heartbeat REAL, session_id TEXT,
                source_session_id TEXT, forked_from TEXT, parent_conversation TEXT, parent_title TEXT, retry_of TEXT,
                model TEXT, effort TEXT, actual_model TEXT,
                actual_effort TEXT, sandbox TEXT, mode TEXT NOT NULL DEFAULT 'exec', review_base TEXT,
                worker_pid INTEGER, batch_limit INTEGER, final TEXT, error TEXT, prompt TEXT, timeout INTEGER);
            ''')
            pref_cols = {r[1] for r in conn.execute('PRAGMA table_info(global_preferences)')}
            if 'max_parallel' not in pref_cols:
                conn.execute('ALTER TABLE global_preferences ADD COLUMN max_parallel INTEGER DEFAULT 4')
            cols = {r[1] for r in conn.execute('PRAGMA table_info(tasks)')}
            for name, decl in {'batch_id':'TEXT','mode':\"TEXT NOT NULL DEFAULT 'exec'\",'review_base':'TEXT',
                               'worker_pid':'INTEGER','batch_limit':'INTEGER','parent_conversation':'TEXT','parent_title':'TEXT','retry_of':'TEXT'}.items():
                if name not in cols:
                    conn.execute(f'ALTER TABLE tasks ADD COLUMN {name} {decl}')
            conn.executescript('''
              CREATE INDEX IF NOT EXISTS idx_tasks_session_id ON tasks(session_id);
              CREATE INDEX IF NOT EXISTS idx_tasks_batch_id_created ON tasks(batch_id,created DESC);
              CREATE INDEX IF NOT EXISTS idx_tasks_status_batch ON tasks(status,batch_id);
            ''')
            yield conn

    def settings(self):
        with self.db() as conn:
            row = conn.execute('SELECT model,effort,max_parallel FROM global_preferences WHERE id=1').fetchone()
        return dict(row) if row else {'model':None,'effort':None,'max_parallel':4}

    def model_info(self, cwd=None, model=None, effort=None):
        cfg, project, pref = self.catalog(), (project_root(cwd) if cwd else None), self.settings()
        models = {m['slug']:m for m in cfg['models']}
        stale = bool(pref['model'] and pref['model'] not in models)
        if model and model not in models:
            raise TaskError('该模型不在当前 Codex 模型目录中。请刷新模型列表。')
        chosen = model or (None if stale else pref['model']) or cfg['default']
        supported = models.get(chosen,{}).get('efforts') or []
        allowed = supported or ([cfg['effort']] if cfg.get('effort') else [])
        preferred = pref['effort'] if not stale and pref['model'] in (None,chosen) and pref['effort'] in allowed else None
        if effort and (not isinstance(effort,str) or not EFFORT.fullmatch(effort) or effort not in allowed):
            raise TaskError('此模型未声明支持该推理强度。')
        configured = cfg['effort'] if not supported or cfg['effort'] in supported else None
        effective_effort = effort or preferred or configured or models.get(chosen,{}).get('default_effort')
        return {**cfg,'project':project,'global_preference':pref,'stale_preference':stale,
                'effective':{'model':chosen,'effort':effective_effort}}

    def save_global_preferences(self, model, effort, max_parallel=4):
        if type(max_parallel) is not int or not 1 <= max_parallel <= 8:
            raise TaskError('最大并发数必须在 1–8 之间。')
        cfg=self.catalog(); choices={m['slug']:m for m in cfg['models']}
        if model and model not in choices: raise TaskError('该模型不在当前 Codex 模型目录中。')
        allowed=choices.get(model or cfg['default'],{}).get('efforts') or ([cfg['effort']] if cfg.get('effort') else [])
        if effort and (not isinstance(effort,str) or not EFFORT.fullmatch(effort) or effort not in allowed):
            raise TaskError('此模型未声明支持该推理强度。')
        with self.db() as conn:
            if model or effort or max_parallel != 4:
                conn.execute('INSERT OR REPLACE INTO global_preferences(id,model,effort,max_parallel) VALUES (1,?,?,?)',
                             (model or None,effort or None,max_parallel))
            else: conn.execute('DELETE FROM global_preferences WHERE id=1')
        return self.model_info()

    @staticmethod
    def public(row, brief=False):
        data=dict(row)
        for field in ('prompt','timeout','heartbeat','worker_pid') + (('final','error') if brief else ()):
            data.pop(field,None)
        return data

    def delegated_session_ids(self):
        with self.db() as conn:
            rows=conn.execute('SELECT source,session_id,source_session_id,parent_conversation,title FROM tasks').fetchall()
        ids={r['session_id'] for r in rows if r['source']=='delegated' and r['session_id']}
        changed=True
        while changed:
            changed=False
            for r in rows:
                if r['source']=='followup' and r['source_session_id'] in ids and r['session_id'] and r['session_id'] not in ids:
                    ids.add(r['session_id']); changed=True
        return ids

    def delegated_origin(self,sid):
        \"\"\"Resolve the original delegated task for a session or any follow-up.\"\"\"
        if not sid:
            return None
        with self.db() as conn:
            current=sid
            seen=set()
            while current and current not in seen:
                seen.add(current)
                row=conn.execute('''SELECT parent_conversation,parent_title,title,id,source,source_session_id
                  FROM tasks WHERE session_id=? ORDER BY created LIMIT 1''',(current,)).fetchone()
                if not row:
                    break
                if row['source']=='delegated':
                    return {'id':row['parent_conversation'],'title':row['parent_title'],
                            'task_title':row['title'],'task_id':row['id']}
                current=row['source_session_id']
        return None

    def task_for_session(self,sid):
        if not sid:
            return None
        with self.db() as conn:
            row=conn.execute('''SELECT id,title,status,progress,error,finished,batch_id,retry_of
              FROM tasks WHERE session_id=? ORDER BY created DESC LIMIT 1''',(sid,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def safe_error_detail(text):
        text=re.sub(r'\\x1b\\[[0-9;]*[A-Za-z]','',str(text or ''))
        text=re.sub(r'(?i)(authorization\\s*[:=]\\s*)(?:bearer\\s+)?[^\\s,;]+',r'\\1[redacted]',text)
        text=re.sub(r'(?i)(bearer\\s+)[^\\s,;]+',r'\\1[redacted]',text)
        text=re.sub(r'(?i)((?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token)\\s*[:=]\\s*)[^\\s,;]+',r'\\1[redacted]',text)
        return ' '.join(text.split())[-500:]

    @staticmethod
    def failure_category(status,error):
        text=(error or '').lower()
        if status=='interrupted' or 'worker' in text:
            return '后台 worker 异常退出'
        if status=='blocked' or 'active writer' in text or '占用' in text:
            return '会话被占用'
        if 'timeout' in text or '超时' in text:
            return '执行超时'
        if any(word in text for word in ('login','authentication','unauthorized','api key','登录','认证')):
            return '登录或认证失败'
        if any(word in text for word in ('permission','denied','sandbox','approval','权限')):
            return '权限或沙箱限制'
        return 'Codex 执行失败' if status=='failed' else None

    @staticmethod
    def pid_alive(pid):
        if not pid or pid < 1: return False
        try: os.kill(pid,0); return True
        except (OSError,ProcessLookupError): return False

    def reconcile(self, conn):
        now=time.time()
        rows=conn.execute(\"SELECT id,status,worker_pid,heartbeat,created FROM tasks WHERE status IN ('queued','running','cancelling')\").fetchall()
        for row in rows:
            if row['status']=='queued' and ((row['worker_pid'] and not self.pid_alive(row['worker_pid'])) or now-(row['heartbeat'] or row['created'])>3600):
                conn.execute(\"UPDATE tasks SET status='failed',finished=?,error=? WHERE id=? AND status='queued'\",(now,'后台 worker 未能启动或任务排队超过 1 小时。',row['id']))
            elif row['status'] in ('running','cancelling'):
                pid=row['worker_pid']
                missing_long_enough=(not pid and row['status']=='cancelling' and now-(row['heartbeat'] or row['created'])>30)
                if (pid and not self.pid_alive(pid)) or (not pid and row['status']=='running') or missing_long_enough:
                    conn.execute(\"UPDATE tasks SET status='interrupted',finished=?,error=? WHERE id=? AND status IN ('running','cancelling')\",
                                 (now,'后台 worker 已退出；任务没有自动重跑。',row['id']))

    def list(self, query=None):
        allowed=self.delegated_session_ids()
        with self.db() as conn:
            self.reconcile(conn)
            if query:
                q='%'+query[:200]+'%'; rows=conn.execute('SELECT * FROM tasks WHERE title LIKE ? OR project LIKE ? OR id LIKE ? ORDER BY created DESC LIMIT 100',(q,q,q)).fetchall()
            else: rows=conn.execute('SELECT * FROM tasks ORDER BY created DESC LIMIT 100').fetchall()
        return [{**self.public(r,True),'show_transcript':(r['session_id'] or r['source_session_id']) in allowed} for r in rows]

    def read(self, task_id, internal=False):
        with self.db() as conn:
            self.reconcile(conn); row=conn.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
        if not row: raise TaskError('找不到该任务。')
        data=dict(row) if internal else self.public(row)
        if not internal: data['show_transcript']=(row['session_id'] or row['source_session_id']) in self.delegated_session_ids()
        return data

    def update(self, task_id, only=ACTIVE, **fields):
        if not fields:return
        keys=','.join(f'{key}=?' for key in fields); marks=','.join('?' for _ in only)
        with self.db() as conn: conn.execute(f'UPDATE tasks SET {keys} WHERE id=? AND status IN ({marks})',(*fields.values(),task_id,*only))

    def _prepare(self, a, source='delegated', mode='exec', batch_id=None, batch_limit=None, parent=None):
        prompt=a.get('prompt')
        if mode=='review':
            if a.get('focus') or a.get('prompt'):
                raise TaskError('当前 Codex CLI 的 review 模式不接受自定义提示；请使用 uncommitted 或 base 范围审查。')
            prompt=''
        if not isinstance(prompt,str) or len(prompt)>40000 or (mode=='exec' and not prompt.strip()):
            raise TaskError('请输入有效的任务指令。')
        if mode not in ('exec','review') or (mode=='review' and source!='delegated'): raise TaskError('不支持的 Codex 工作模式。')
        sid=a.get('session_id') or None; fork=a.get('fork') is True; cwd=a.get('cwd')
        if sid:
            cwd=self.resolve_session(sid)
            if not cwd: raise TaskError('找不到该会话的项目目录。')
        if fork and not sid: raise TaskError('请选择要分叉的会话。')
        review_base=None
        if mode=='review':
            sandbox='read-only'
            if sid or not cwd: raise TaskError('Codex 审查需要一个项目目录，不能续接历史会话。')
            try: git(project_root(cwd),'rev-parse','--verify','HEAD^{commit}')
            except (FileNotFoundError,subprocess.SubprocessError,TaskError): raise TaskError('Codex 审查仅支持 Git 仓库。') from None
            review_base=a.get('base') or None
            if review_base and prompt.strip():
                raise TaskError('当前 Codex CLI 不允许同时指定 base 和 focus；请去掉其中一项。')
            if review_base:
                if not isinstance(review_base,str) or len(review_base)>200 or review_base.startswith('-'):
                    raise TaskError('无效的 Git 基准引用。')
                try: git(project_root(cwd),'rev-parse','--verify',review_base+'^{commit}')
                except (FileNotFoundError,subprocess.SubprocessError): raise TaskError('Git 基准引用不存在或不是有效提交。') from None
        else: sandbox=a.get('sandbox') or 'read-only'
        if sandbox not in ('read-only','workspace-write'): raise TaskError('插件只支持只读和隔离的工作区写入。')
        if sandbox=='workspace-write' and (source!='delegated' or a.get('allow_write') is not True or not cwd or sid): raise TaskError('写入需要明确授权、Git 项目目录和一个新任务；历史续聊仅支持只读。')
        info=self.model_info(cwd,a.get('model') or None,a.get('reasoning_effort') or a.get('effort') or None); project=info['project']
        if sandbox=='workspace-write':
            try: git(project,'rev-parse','--verify','HEAD^{commit}')
            except (FileNotFoundError,subprocess.SubprocessError): raise TaskError('隔离写入要求项目是有初始提交的 Git 仓库。') from None
        run_dir=str(Path(cwd).expanduser().resolve(strict=True)) if cwd else str(self.data/'empty-workspace')
        timeout=a.get('timeout_seconds',900)
        if type(timeout) is not int or not 5<=timeout<=1800: raise TaskError('超时必须是 5–1800 秒。')
        parent=a.get('parent_conversation')
        if parent is not None:
            if not isinstance(parent,dict): raise TaskError('对话来源元数据格式无效。')
            parent_id=parent.get('id') or parent.get('conversationId')
            parent_title=parent.get('title') or parent.get('name')
            if not isinstance(parent_id,str) or len(parent_id)>256 or not isinstance(parent_title,str) or not parent_title.strip() or len(parent_title)>200:
                raise TaskError('对话来源必须提供有效的 Antigravity conversation ID 与标题。')
            parent={'id':parent_id,'title':' '.join(parent_title.split())}
        parent = parent if parent is not None else (self.parent_context() if source == 'delegated' else self.delegated_origin(sid) if sid else None)
        parent_id = None; parent_title = None
        if parent is not None:
            if not isinstance(parent,dict) or not isinstance(parent.get('id'),str) or not isinstance(parent.get('title'),str):
                raise TaskError('Antigravity 来源对话信息无效。')
            parent_id=parent['id'][:256]; parent_title=' '.join(parent['title'].split())[:200]
        prompt_text=prompt.strip()
        title=a.get('title') or (prompt_text.splitlines()[0] if prompt_text else 'Codex 代码审查')
        return {'id':uuid.uuid4().hex,'batch_id':batch_id,'title':' '.join(str(title).split())[:100],
                'project':project,'cwd':run_dir,'source':source,'status':'queued','progress':'等待启动',
                'created':time.time(),'heartbeat':time.time(),'source_session_id':sid,'forked_from':sid if fork else None,
                'parent_conversation':parent_id,'parent_title':parent_title,'retry_of':None,
                'model':info['effective']['model'],'effort':info['effective']['effort'],
                'sandbox':sandbox,'mode':mode,'review_base':review_base,'batch_limit':batch_limit,
                'prompt':prompt_text,'timeout':timeout}

    def _insert_and_launch(self, rows):
        if not rows:return []
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE'); self.reconcile(conn)
            queued=conn.execute(\"SELECT count(*) FROM tasks WHERE status IN ('queued','running','cancelling')\").fetchone()[0]
            if queued+len(rows)>20: raise TaskError('Codex 队列最多容纳 20 个待执行/运行任务。')
            for row in rows:
                conn.execute('''INSERT INTO tasks (id,batch_id,title,project,cwd,source,status,progress,created,heartbeat,
                    source_session_id,forked_from,parent_conversation,parent_title,retry_of,model,effort,sandbox,mode,review_base,batch_limit,prompt,timeout)
                    VALUES (:id,:batch_id,:title,:project,:cwd,:source,:status,:progress,:created,:heartbeat,
                    :source_session_id,:forked_from,:parent_conversation,:parent_title,:retry_of,:model,:effort,:sandbox,:mode,:review_base,:batch_limit,:prompt,:timeout)''',row)
        if self.worker_entry:
            for row in rows:
                env=dict(os.environ); env['CODEX_AGENT_WORKER_ID']=row['id']
                try:
                    subprocess.Popen([sys.executable,self.worker_entry],cwd=str(self.data),env=env,stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
                except OSError:
                    self.update(row['id'],status='failed',finished=time.time(),error='无法启动独立 Codex worker。')
        else:
            for row in rows:
                thread=threading.Thread(target=self.worker,args=(row['id'],),daemon=True); thread.start()
        return [self.read(row['id']) for row in rows]

    def submit(self,a,source='delegated',mode='exec',batch_id=None,batch_limit=None,parent_conversation=None):
        return self._insert_and_launch([self._prepare(a,source,mode,batch_id,batch_limit,parent_conversation)])[0]

    def retry(self,task_id):
        row=self.read(task_id,internal=True)
        if row['status'] not in ('failed','interrupted','blocked'):
            raise TaskError('只有失败、中断或受阻任务可以显式重试。')
        if row['source']!='delegated':
            raise TaskError('仅支持重试新派发的 Codex 任务。')
        new=dict(row)
        new.update(id=uuid.uuid4().hex,batch_id=None,title=('重试：'+row['title'])[:100],
            status='queued',progress='等待启动',created=time.time(),started=None,finished=None,heartbeat=time.time(),
            session_id=None,source_session_id=None,forked_from=None,worker_pid=None,batch_limit=None,
            retry_of=row['id'],cwd=row['project'] or row['cwd'],final=None,error=None,actual_model=None,actual_effort=None)
        return self._insert_and_launch([new])[0]

    def queue_size(self):
        with self.db() as conn:
            self.reconcile(conn)
            return conn.execute(\"SELECT count(*) FROM tasks WHERE status IN ('queued','running','cancelling')\").fetchone()[0]

    def submit_batch(self,specs,max_parallel=None):
        if not isinstance(specs,list) or not 1<=len(specs)<=8: raise TaskError('一次批量委派需要 1–8 个任务。')
        queue_size=self.queue_size()
        if queue_size+len(specs)>20: raise TaskError('Codex 队列最多容纳 20 个待执行/运行任务。')
        global_limit=self.settings()['max_parallel'] or 4
        if max_parallel is not None and (type(max_parallel) is not int or not 1<=max_parallel<=global_limit):
            raise TaskError(f'本批并发数须在 1–{global_limit} 之间。')
        batch=uuid.uuid4().hex; rows=[]; parent=self.parent_context()
        for spec in specs:
            if not isinstance(spec,dict): raise TaskError('批次中的每项都必须是任务对象。')
            rows.append(self._prepare(spec,batch_id=batch,batch_limit=max_parallel,parent=parent))
        return {'batch_id':batch,'max_parallel':max_parallel or global_limit,'tasks':self._insert_and_launch(rows)}

    def cancel(self,task_id):
        self.update(task_id,only=('queued','running'),status='cancelling',progress='正在停止 Codex…')
        return self.read(task_id)

    def claim(self,task_id):
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE'); self.reconcile(conn)
            row=conn.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
            if not row or row['status']!='queued': return False
            global_pref=conn.execute('SELECT max_parallel FROM global_preferences WHERE id=1').fetchone()
            global_limit=global_pref['max_parallel'] if global_pref and global_pref['max_parallel'] else 4
            global_running=conn.execute(\"SELECT count(*) FROM tasks WHERE status IN ('running','cancelling')\").fetchone()[0]
            if global_running>=global_limit:return False
            if row['batch_id'] and row['batch_limit']:
                batch_running=conn.execute(\"SELECT count(*) FROM tasks WHERE batch_id=? AND status IN ('running','cancelling')\",(row['batch_id'],)).fetchone()[0]
                if batch_running>row['batch_limit']:return False
            now=time.time(); conn.execute(\"UPDATE tasks SET status='running',started=?,heartbeat=?,worker_pid=?,progress=? WHERE id=? AND status='queued'\",
                (now,now,os.getpid(),'正在启动 Codex…',task_id)); return True

    def worker(self,jid):
        started=time.time()
        try:
            self.update(jid,only=('queued',),worker_pid=os.getpid(),heartbeat=time.time())
            while not self.claim(jid):
                row=self.read(jid,internal=True)
                if row['status']=='queued' and not self.pid_alive(row['worker_pid']):
                    raise TaskError('后台 worker 进程不存在。')
                if row['status']=='cancelling':self.update(jid,finished=time.time(),status='cancelled',progress='排队时已取消');return
                if row['status']!='queued':return
                if time.time()-started>3600:self.update(jid,finished=time.time(),status='failed',error='任务排队超过 1 小时，已终止。');return
                self.update(jid,only=('queued',),heartbeat=time.time(),progress='等待并发名额…');time.sleep(.5)
            result=self.execute(jid);self.update(jid,finished=time.time(),**result)
        except Exception as exc:
            self.update(jid,finished=time.time(),status='failed',error=str(exc) if isinstance(exc,TaskError) else f'Codex worker 异常退出（{type(exc).__name__}）。')

    def close(self):
        # Detached workers deliberately survive the MCP control process.
        pass

    @staticmethod
    def terminate(process):
        if process.poll() is not None:return
        try:os.killpg(process.pid,signal.SIGTERM);process.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:os.killpg(process.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            process.wait()
        except ProcessLookupError:process.wait()

    def execute(self,jid):
        row=self.read(jid,internal=True);exe=self.find_codex()
        if not exe:raise TaskError('未找到 Codex CLI。')
        start=time.time();self.update(jid,worker_pid=os.getpid(),heartbeat=start)
        cwd=row['cwd']
        if row['sandbox']=='workspace-write':
            parent=self.data/'worktrees';parent.mkdir(mode=0o700,exist_ok=True);cwd=str(parent/jid)
            self.update(jid,cwd=cwd,progress='正在准备独立 Git worktree…')
            try:git(row['project'],'worktree','add','--detach',cwd,'HEAD')
            except subprocess.SubprocessError:raise TaskError('无法建立隔离的 Git worktree，未启动 Codex。') from None
        elif not row['project']:Path(cwd).mkdir(mode=0o700,parents=True,exist_ok=True)
        if row['mode']=='review':
            try:
                if row['review_base']:
                    base=git(cwd,'merge-base','HEAD',row['review_base'])
                    changed=git(cwd,'diff','--name-only','--no-ext-diff','--no-textconv',base,'--')
                    untracked=git(cwd,'ls-files','--others','--exclude-standard')
                    changed='\\n'.join(filter(None,(changed,untracked)))
                else:
                    changed=git(cwd,'status','--porcelain=v1','--untracked-files=normal')
            except (OSError,subprocess.SubprocessError):
                raise TaskError('无法确定 Git 审查范围。') from None
            if not changed:
                return {'status':'done','progress':'没有差异','final':'该审查范围内没有 Git 差异，未启动模型。'}
        with tempfile.TemporaryDirectory(prefix=f'run-{jid}-',dir=self.data) as tmp:
            final=Path(tmp)/'final.txt'
            args=[exe,'exec','review'] if row['mode']=='review' else [exe,'exec','-s',row['sandbox'],'-c','approval_policy=\\\"never\\\"']
            if row['mode']=='review':
                args+=['--base',row['review_base']] if row['review_base'] else ['--uncommitted']
            else:
                if row['source_session_id']:args+=['fork' if row['forked_from'] else 'resume',row['source_session_id']]
                args+=['--skip-git-repo-check']
            if row['model']:args+=['-m',row['model']]
            if row['effort'] and EFFORT.fullmatch(row['effort']):args+=['-c','model_reasoning_effort='+json.dumps(row['effort'])]
            args+=['--json','-o',str(final)]
            env=dict(os.environ);env['PATH']=str(Path(exe).parent)+os.pathsep+env.get('PATH','')
            inp_path=Path(tmp)/'input';inp_path.write_text(row['prompt'] or '',encoding='utf-8')
            ev_path=Path(tmp)/'events';err_path=Path(tmp)/'stderr'
            with ev_path.open('w+b') as out,ev_path.open('rb') as reader,err_path.open('w+b') as err,inp_path.open('rb') as inp:
                cmd=[*args,'-'] if row['mode']=='exec' else ([*args,'--',row['prompt']] if row['prompt'] else args)
                proc=subprocess.Popen(cmd,cwd=cwd,env=env,stdin=inp if row['mode']=='exec' else subprocess.DEVNULL,stdout=out,stderr=err,start_new_session=True)
                sid,diagnostic,progress=None,'','Codex 正在审查…' if row['mode']=='review' else '等待 Codex…'
                def consume():
                    nonlocal sid,diagnostic,progress
                    for _ in range(250):
                        pos=reader.tell();line=reader.readline()
                        if not line.endswith(b'\\n'):reader.seek(pos);break
                        try:event=json.loads(line)
                        except (ValueError,UnicodeError):continue
                        kind=event.get('type')
                        if kind=='thread.started':sid=event.get('thread_id') or sid
                        elif kind=='turn.started':progress='Codex 正在处理任务'
                        elif kind in ('item.started','item.completed','item.updated'):
                            typ=(event.get('item') or {}).get('type');progress={'command_execution':'执行命令','file_change':'处理文件','mcp_tool_call':'调用工具','agent_message':'生成回复'}.get(typ,progress)
                        elif kind in ('error','turn.failed'):diagnostic=str(event.get('message') or event.get('error') or '')[-1500:]
                try:
                    while proc.poll() is None:
                        consume();state=self.read(jid,internal=True)['status']
                        if state=='cancelling':self.terminate(proc);return {'status':'cancelled','progress':'已取消','session_id':sid}
                        if time.time()-start>row['timeout']:self.terminate(proc);return {'status':'failed','error':'Codex 执行超时，已停止。','session_id':sid}
                        self.update(jid,only=('running',),heartbeat=time.time(),session_id=sid,progress=progress);time.sleep(.5)
                    consume()
                finally:self.terminate(proc)
                if proc.returncode!=0:
                    err.seek(max(0,os.fstat(err.fileno()).st_size-5000));diagnostic+=err.read().decode('utf-8','replace')
                    if row['source_session_id'] and not row['forked_from'] and 'already has an active writer' in diagnostic:return {'status':'blocked','error':'原会话被 Codex 占用。','session_id':sid}
                    detail=self.safe_error_detail(diagnostic)
                    message=f'Codex 退出（代码 {proc.returncode}）'+(f'：{detail}' if detail else '。')
                    return {'status':'failed','session_id':sid,'error':message}
            output=final.read_text(encoding='utf-8',errors='replace')[:30000] if final.exists() else ''
            actual=self.observed(sid,start) if sid else {}
            return {'status':'done','progress':'已完成','final':output.strip(),'session_id':sid,'actual_model':actual.get('model'),'actual_effort':actual.get('effort')}
