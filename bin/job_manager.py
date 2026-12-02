"""Persistent, detached Codex worker queue with bounded dynamic concurrency."""
import contextlib
import json
import hashlib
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
EFFORT = re.compile(r'[a-z][a-z0-9_-]{0,31}\Z')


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
    def __init__(self, data, catalog, find_codex, resolve_session, observed, worker_entry=None, parent_context=None, session_metrics=None):
        self.data = Path(data)
        self.catalog, self.find_codex = catalog, find_codex
        self.resolve_session, self.observed = resolve_session, observed
        self.worker_entry = worker_entry
        self.parent_context = parent_context or (lambda: None)
        self.session_metrics = session_metrics or (lambda _sid: {})

    @contextlib.contextmanager
    def db(self):
        self.data.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.data / 'tasks.sqlite3', timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.executescript('''
              CREATE TABLE IF NOT EXISTS global_preferences(
                id INTEGER PRIMARY KEY CHECK(id=1), model TEXT, effort TEXT, max_parallel INTEGER DEFAULT 4, context_limit INTEGER DEFAULT 256000);
              CREATE TABLE IF NOT EXISTS tasks(
                id TEXT PRIMARY KEY, batch_id TEXT, title TEXT, project TEXT, cwd TEXT, source TEXT, status TEXT,
                progress TEXT, created REAL, started REAL, finished REAL, heartbeat REAL, session_id TEXT,
                source_session_id TEXT, forked_from TEXT, parent_conversation TEXT, parent_title TEXT, retry_of TEXT,
                model TEXT, effort TEXT, actual_model TEXT,
                actual_effort TEXT, sandbox TEXT, mode TEXT NOT NULL DEFAULT 'exec', review_base TEXT,
                worker_pid INTEGER, batch_limit INTEGER, final TEXT, error TEXT, prompt TEXT, timeout INTEGER,
                workflow_id TEXT, logical_task_id TEXT, context_json TEXT, fallback_context_json TEXT,
                sync_meta_json TEXT, result_json TEXT, launch_attempts INTEGER DEFAULT 0);
            ''')
            pref_cols = {r[1] for r in conn.execute('PRAGMA table_info(global_preferences)')}
            if 'max_parallel' not in pref_cols:
                conn.execute('ALTER TABLE global_preferences ADD COLUMN max_parallel INTEGER DEFAULT 4')
            if 'context_limit' not in pref_cols:
                conn.execute('ALTER TABLE global_preferences ADD COLUMN context_limit INTEGER DEFAULT 256000')
            # Older plugin releases stored free-form small values (e.g. 12,000 chars).
            # Use the new default for legacy values without touching model/effort.
            conn.execute('UPDATE global_preferences SET context_limit=256000 WHERE context_limit IS NULL OR context_limit NOT IN (128000,256000,512000,1000000)')
            cols = {r[1] for r in conn.execute('PRAGMA table_info(tasks)')}
            for name, decl in {'batch_id':'TEXT','mode':"TEXT NOT NULL DEFAULT 'exec'",'review_base':'TEXT',
                               'worker_pid':'INTEGER','batch_limit':'INTEGER','parent_conversation':'TEXT','parent_title':'TEXT','retry_of':'TEXT',
                               'workflow_id':'TEXT','logical_task_id':'TEXT','context_json':'TEXT','fallback_context_json':'TEXT',
                               'sync_meta_json':'TEXT','result_json':'TEXT','launch_attempts':'INTEGER DEFAULT 0'}.items():
                if name not in cols:
                    conn.execute(f'ALTER TABLE tasks ADD COLUMN {name} {decl}')
            conn.executescript('''
              CREATE INDEX IF NOT EXISTS idx_tasks_session_id ON tasks(session_id);
              CREATE INDEX IF NOT EXISTS idx_tasks_batch_id_created ON tasks(batch_id,created DESC);
              CREATE INDEX IF NOT EXISTS idx_tasks_status_batch ON tasks(status,batch_id);
              CREATE INDEX IF NOT EXISTS idx_tasks_workflow_logical ON tasks(workflow_id,logical_task_id,created DESC);
              CREATE TABLE IF NOT EXISTS workflows(
                id TEXT PRIMARY KEY, title TEXT NOT NULL, state_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                created REAL NOT NULL, updated REAL NOT NULL);
            ''')
            yield conn

    def settings(self):
        with self.db() as conn:
            row = conn.execute('SELECT model,effort,max_parallel,context_limit FROM global_preferences WHERE id=1').fetchone()
        return dict(row) if row else {'model':None,'effort':None,'max_parallel':4,'context_limit':256000}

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

    def save_global_preferences(self, model=None, effort=None, max_parallel=None, context_limit=None):
        validate_model = model is not None or effort is not None
        cfg = self.catalog() if validate_model else None
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute('SELECT model,effort,max_parallel,context_limit FROM global_preferences WHERE id=1').fetchone()
            if current is None:
                current = {'model':None,'effort':None,'max_parallel':4,'context_limit':256000}
            model=current['model'] if model is None else model
            effort=current['effort'] if effort is None else effort
            max_parallel=current['max_parallel'] if max_parallel is None else max_parallel
            context_limit=current['context_limit'] if context_limit is None else context_limit
            if type(max_parallel) is not int or not 1 <= max_parallel <= 8:
                raise TaskError('最大并发数必须在 1–8 之间。')
            if type(context_limit) is not int or context_limit not in (128000,256000,512000,1000000):
                raise TaskError('上下文档位必须是 128K、256K、512K 或 1M 字符。')
            if validate_model:
                choices={m['slug']:m for m in cfg['models']}
                if model and model not in choices: raise TaskError('该模型不在当前 Codex 模型目录中。')
                allowed=choices.get(model or cfg['default'],{}).get('efforts') or ([cfg['effort']] if cfg.get('effort') else [])
                if effort and (not isinstance(effort,str) or not EFFORT.fullmatch(effort) or effort not in allowed):
                    raise TaskError('此模型未声明支持该推理强度。')
            if model or effort or max_parallel != 4 or context_limit != 256000:
                conn.execute('INSERT OR REPLACE INTO global_preferences(id,model,effort,max_parallel,context_limit) VALUES (1,?,?,?,?)',
                             (model or None,effort or None,max_parallel,context_limit))
            else:
                conn.execute('DELETE FROM global_preferences WHERE id=1')
        return self.model_info()

    @staticmethod
    def _clean_context_text(value, limit=4000):
        if not isinstance(value,str):
            raise TaskError('上下文文本必须是字符串。')
        value=value.replace('\x00','')
        # Avoid persisting common credential forms in workflow notes/context.
        value=re.sub(r'(?i)(api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|authorization)(["\']?\s*[:=]\s*["\']?)[^\s,;"\'}]+',r'\1\2[redacted]',value)
        value=re.sub(r'(?i)bearer\s+[A-Za-z0-9._~+/-]+=*', 'Bearer [redacted]', value)
        value='\n'.join(line.rstrip() for line in value.splitlines()).strip()
        return value[:limit]

    @classmethod
    def _text_list(cls,value,name,max_items=100,item_limit=2000):
        if value is None: return []
        if not isinstance(value,list) or len(value)>max_items:
            raise TaskError(f'{name} 必须是最多 {max_items} 项的字符串列表。')
        return [cls._clean_context_text(item,item_limit) for item in value if isinstance(item,str) and item.strip()]

    def create_workflow(self,data):
        if not isinstance(data,dict): raise TaskError('workflow 必须是对象。')
        goal=self._clean_context_text(data.get('goal',''),4000)
        if not goal: raise TaskError('workflow 目标不能为空。')
        state={'goal':goal,
            'acceptance_criteria':self._text_list(data.get('acceptance_criteria',[]),'验收标准'),
            'constraints':self._text_list(data.get('constraints',[]),'用户约束'),
            'project_instructions':self._text_list(data.get('project_instructions',[]),'项目指令'),
            'confirmed_facts':[],'decisions':[],'relevant_files':self._text_list(data.get('relevant_files',[]),'相关文件',100,1000),
            'subtasks':{},'open_questions':[],'next_actions':[]}
        for field in ('confirmed_facts','decisions','open_questions'):
            items=data.get(field,[])
            if not isinstance(items,list) or len(items)>100: raise TaskError(f'{field} 必须是不超过 100 项的列表。')
            for item in items:
                state[field].append(self._workflow_item(item,field))
        title=self._clean_context_text(data.get('title') or goal.splitlines()[0],200)
        now=time.time(); workflow_id=uuid.uuid4().hex
        with self.db() as conn:
            conn.execute('INSERT INTO workflows(id,title,state_json,revision,created,updated) VALUES (?,?,?,?,?,?)',
                (workflow_id,title,json.dumps(state,ensure_ascii=False),1,now,now))
        return {'workflow_id':workflow_id,'title':title,'revision':1,'state':state}

    def _workflow_item(self,item,kind):
        if isinstance(item,str): item={'text':item}
        if not isinstance(item,dict) or not isinstance(item.get('text'),str):
            raise TaskError(f'{kind} 项必须包含 text 字段。')
        text=self._clean_context_text(item['text'],3000)
        topic=self._clean_context_text(item.get('topic',''),200) if item.get('topic') is not None else ''
        return {'id':str(item.get('id') or uuid.uuid4().hex),'text':text,'topic':topic,
                'status':item.get('status') if item.get('status') in ('confirmed','needs_verification','resolved') else 'confirmed',
                'source_task_id':self._clean_context_text(item.get('source_task_id',''),80),
                'updated':time.time()}

    def read_workflow(self,workflow_id):
        with self.db() as conn:
            row=conn.execute('SELECT * FROM workflows WHERE id=?',(workflow_id,)).fetchone()
        if not row: raise TaskError('找不到该 workflow。')
        return {'workflow_id':row['id'],'title':row['title'],'revision':row['revision'],
                'created':row['created'],'updated':row['updated'],'state':json.loads(row['state_json'])}

    def update_workflow(self,workflow_id,expected_revision,patch):
        if type(expected_revision) is not int or not isinstance(patch,dict):
            raise TaskError('workflow 更新需要 expected_revision 和 patch 对象。')
        allowed={'goal','acceptance_criteria','constraints','project_instructions','relevant_files','next_actions',
                 'confirmed_facts_add','decisions_add','open_questions_add','open_questions_resolve','subtasks_upsert'}
        unknown=set(patch)-allowed
        if unknown: raise TaskError('不支持的 workflow 更新字段：'+', '.join(sorted(unknown)))
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute('SELECT * FROM workflows WHERE id=?',(workflow_id,)).fetchone()
            if not row: raise TaskError('找不到该 workflow。')
            if row['revision']!=expected_revision:
                raise TaskError(f'workflow 版本冲突：当前为 {row["revision"]}，请重新读取后合并更新。')
            state=json.loads(row['state_json'])
            for field in ('goal',):
                if field in patch:
                    value=self._clean_context_text(patch[field],4000)
                    if value: state[field]=value
            for field in ('acceptance_criteria','constraints','project_instructions','relevant_files','next_actions'):
                if field in patch:
                    state[field]=self._text_list(patch[field],field,100,1000 if field=='relevant_files' else 2000)
            for field in ('confirmed_facts_add','decisions_add','open_questions_add'):
                base=field.removesuffix('_add')
                values=patch.get(field,[])
                if not isinstance(values,list) or len(values)>100: raise TaskError(f'{field} 必须是不超过 100 项的列表。')
                for value in values:
                    item=self._workflow_item(value,base)
                    if base in ('decisions','confirmed_facts') and item['topic']:
                        conflicts=[old for old in state[base] if old.get('topic','').casefold()==item['topic'].casefold() and old['text']!=item['text'] and old['status']!='resolved']
                        if conflicts:
                            item['status']='needs_verification'
                            for old in conflicts: old['status']='needs_verification'
                    state[base].append(item)
            resolved=patch.get('open_questions_resolve',[])
            if not isinstance(resolved,list) or any(not isinstance(x,str) for x in resolved):
                raise TaskError('open_questions_resolve 必须是 ID 列表。')
            resolved_ids=set(resolved)
            for item in state['open_questions']:
                if item['id'] in resolved_ids: item['status']='resolved'; item['updated']=time.time()
            upserts=patch.get('subtasks_upsert',[])
            if not isinstance(upserts,list) or len(upserts)>100: raise TaskError('subtasks_upsert 必须是不超过 100 项的列表。')
            for item in upserts:
                if not isinstance(item,dict) or not isinstance(item.get('logical_task_id'),str) or not item['logical_task_id']:
                    raise TaskError('子任务必须包含 logical_task_id。')
                lid=item['logical_task_id'][:128]; previous=state['subtasks'].get(lid,{})
                state['subtasks'][lid]={**previous,'logical_task_id':lid,
                    'title':self._clean_context_text(item.get('title',previous.get('title','')),200),
                    'scope':self._clean_context_text(item.get('scope',previous.get('scope','')),3000),
                    'acceptance_criteria':self._text_list(item.get('acceptance_criteria',previous.get('acceptance_criteria',[])),'子任务验收标准',30,1000),
                    'dependencies':self._text_list(item.get('dependencies',previous.get('dependencies',[])),'子任务依赖',30,128),
                    'status':item.get('status',previous.get('status','pending')) if item.get('status',previous.get('status','pending')) in ('pending','queued','running','done','failed','blocked','cancelled','needs_verification') else 'pending',
                    **{k:v for k,v in previous.items() if k in ('active_dispatch_id','latest_task_id','session_id','last_result','continuation_summary','session_metrics','synced_session_id','synced_workflow_revision','synced_fact_ids','synced_decision_ids','synced_files','updated')}}
            revision=expected_revision+1; now=time.time()
            cursor=conn.execute('UPDATE workflows SET state_json=?,revision=?,updated=? WHERE id=? AND revision=?',
                (json.dumps(state,ensure_ascii=False),revision,now,workflow_id,expected_revision))
            if cursor.rowcount!=1: raise TaskError('workflow 更新冲突，请重新读取后重试。')
        return {'workflow_id':row['id'],'title':row['title'],'revision':revision,'updated':now,'state':state}

    def _budget_context(self,package,limit):
        # Priority: task-specific requirements, user constraints, project instructions,
        # verified facts/decisions (or delta additions on resume), then optional file references.
        order=('mode','task','scope','acceptance_criteria','constraints','project_instructions','output_format',
               'goal','subtask','confirmed_facts','decisions','new_confirmed_facts','new_decisions',
               'incremental_update','relevant_files','new_relevant_files','continuation_summary')
        result={k:package[k] for k in order if k in package and package[k] not in (None,'',[],{})}
        if len(json.dumps(result,ensure_ascii=False))<=limit: return result
        for key in ('continuation_summary','incremental_update','relevant_files','new_relevant_files',
                    'confirmed_facts','decisions','new_confirmed_facts','new_decisions',
                    'project_instructions','constraints','acceptance_criteria'):
            value=result.get(key)
            if isinstance(value,list):
                while value and len(json.dumps(result,ensure_ascii=False))>limit: value.pop()
            elif isinstance(value,str) and value and len(json.dumps(result,ensure_ascii=False))>limit:
                result[key]=value[:max(0,len(value)-(len(json.dumps(result,ensure_ascii=False))-limit)-16)]+'…'
            if len(json.dumps(result,ensure_ascii=False))<=limit: break
        if len(json.dumps(result,ensure_ascii=False))>limit:
            raise TaskError('任务目标和验收要求超过上下文预算；请缩短任务专属说明或提高全局上下文上限。')
        return result

    @staticmethod
    def public(row, brief=False):
        data=dict(row)
        raw_result=data.pop('result_json',None)
        data.pop('context_json',None)
        data.pop('fallback_context_json',None)
        data.pop('sync_meta_json',None)
        for field in ('prompt','timeout','heartbeat','worker_pid','launch_attempts') + (('final','error') if brief else ()):
            data.pop(field,None)
        if raw_result and not brief:
            try: data['result']=json.loads(raw_result)
            except (ValueError,TypeError): data['result']=None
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
        """Resolve the original delegated task for a session or any follow-up."""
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

    def task_statuses_for_sessions(self, session_ids):
        wanted=set(session_ids)
        if not wanted:
            return {}
        statuses={}
        with self.db() as conn:
            self.reconcile(conn)
            for row in conn.execute('SELECT session_id,status FROM tasks WHERE session_id IS NOT NULL ORDER BY created DESC'):
                sid=row['session_id']
                if sid in wanted and sid not in statuses:
                    statuses[sid]=row['status']
                    if len(statuses)==len(wanted):
                        break
        return statuses

    @staticmethod
    def safe_error_detail(text):
        text=re.sub(r'\x1b\[[0-9;]*[A-Za-z]','',str(text or ''))
        text=re.sub(r'(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+',r'\1[redacted]',text)
        text=re.sub(r'(?i)(bearer\s+)[^\s,;]+',r'\1[redacted]',text)
        text=re.sub(r'(?i)((?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token)\s*[:=]\s*)[^\s,;]+',r'\1[redacted]',text)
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

    OUTBOX_LAUNCH_GRACE = 15
    OUTBOX_MAX_ATTEMPTS = 3

    def _spawn_worker(self, task_id):
        if self.worker_entry:
            env=dict(os.environ); env['CODEX_AGENT_WORKER_ID']=task_id
            try:
                subprocess.Popen([sys.executable,self.worker_entry],cwd=str(self.data),env=env,stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
                return True
            except OSError:
                self.update(task_id,status='failed',finished=time.time(),error='无法启动独立 Codex worker。')
                return False
        thread=threading.Thread(target=self.worker,args=(task_id,),daemon=True); thread.start()
        return True

    def _relaunch_pending(self, task_ids):
        for tid in task_ids:
            self._spawn_worker(tid)

    def reconcile(self, conn):
        now=time.time()
        relaunch=[]
        rows=conn.execute("SELECT id,status,worker_pid,heartbeat,created,workflow_id,logical_task_id,launch_attempts FROM tasks WHERE status IN ('queued','running','cancelling')").fetchall()
        for row in rows:
            recovery=None
            attempts=row['launch_attempts'] or 0
            age=now-(row['heartbeat'] or row['created'])
            if row['status']=='queued':
                if row['worker_pid'] and not self.pid_alive(row['worker_pid']):
                    message='后台 worker 进程已退出，排队任务未自动重跑。'
                    cur=conn.execute("UPDATE tasks SET status='failed',finished=?,error=? WHERE id=? AND status='queued'",(now,message,row['id']))
                    if cur.rowcount: recovery=('failed',message)
                elif not row['worker_pid'] and age>self.OUTBOX_LAUNCH_GRACE:
                    # Transactional outbox recovery: relaunch orphaned queued tasks whose spawn never registered a PID.
                    if attempts<self.OUTBOX_MAX_ATTEMPTS:
                        cur=conn.execute("UPDATE tasks SET launch_attempts=?,heartbeat=?,progress=? WHERE id=? AND status='queued' AND worker_pid IS NULL",
                            (attempts+1,now,'检测到未拉起的任务，正在自动补拉起…',row['id']))
                        if cur.rowcount: relaunch.append(row['id'])
                    else:
                        message='后台 worker 连续多次未能启动。'
                        cur=conn.execute("UPDATE tasks SET status='failed',finished=?,error=? WHERE id=? AND status='queued'",(now,message,row['id']))
                        if cur.rowcount: recovery=('failed',message)
                elif age>3600:
                    message='任务排队超过 1 小时，已终止。'
                    cur=conn.execute("UPDATE tasks SET status='failed',finished=?,error=? WHERE id=? AND status='queued'",(now,message,row['id']))
                    if cur.rowcount: recovery=('failed',message)
            elif row['status'] in ('running','cancelling'):
                pid=row['worker_pid']
                missing_long_enough=(not pid and row['status']=='cancelling' and age>30)
                if (pid and not self.pid_alive(pid)) or (not pid and row['status']=='running') or missing_long_enough:
                    message='后台 worker 已退出；任务没有自动重跑。'
                    cur=conn.execute("UPDATE tasks SET status='interrupted',finished=?,error=? WHERE id=? AND status IN ('running','cancelling')",
                                 (now,message,row['id']))
                    if cur.rowcount: recovery=('interrupted',message)
            if recovery and row['workflow_id'] and row['logical_task_id']:
                normalized=self.normalize_result(None,recovery[0],recovery[1])
                conn.execute('UPDATE tasks SET result_json=? WHERE id=?',(json.dumps(normalized,ensure_ascii=False),row['id']))
                fresh=conn.execute('SELECT * FROM tasks WHERE id=?',(row['id'],)).fetchone()
                self._set_workflow_subtask(conn,dict(fresh),recovery[0],normalized)
        return relaunch

    def list(self, query=None):
        allowed=self.delegated_session_ids()
        with self.db() as conn:
            relaunch=self.reconcile(conn)
            if query:
                q='%'+query[:200]+'%'; rows=conn.execute('SELECT * FROM tasks WHERE title LIKE ? OR project LIKE ? OR id LIKE ? ORDER BY created DESC LIMIT 100',(q,q,q)).fetchall()
            else: rows=conn.execute('SELECT * FROM tasks ORDER BY created DESC LIMIT 100').fetchall()
        self._relaunch_pending(relaunch)
        return [{**self.public(r,True),'show_transcript':(r['session_id'] or r['source_session_id']) in allowed} for r in rows]

    def read(self, task_id, internal=False):
        with self.db() as conn:
            relaunch=self.reconcile(conn); row=conn.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
        self._relaunch_pending(relaunch)
        if not row: raise TaskError('找不到该任务。')
        data=dict(row) if internal else self.public(row)
        if not internal and data.get('result_json'):
            try: data['result']=json.loads(data['result_json'])
            except (ValueError,TypeError): data['result']=None
        data.pop('result_json',None) if not internal else None
        if not internal: data['show_transcript']=(row['session_id'] or row['source_session_id']) in self.delegated_session_ids()
        return data

    def update(self, task_id, only=ACTIVE, **fields):
        if not fields:return
        keys=','.join(f'{key}=?' for key in fields); marks=','.join('?' for _ in only)
        with self.db() as conn:
            before=conn.execute('SELECT session_id,status,workflow_id,logical_task_id FROM tasks WHERE id=?',(task_id,)).fetchone()
            cur=conn.execute(f'UPDATE tasks SET {keys} WHERE id=? AND status IN ({marks})',(*fields.values(),task_id,*only))
            if cur.rowcount and before and before['workflow_id'] and before['logical_task_id']:
                session_changed='session_id' in fields and fields.get('session_id') and fields['session_id']!=before['session_id']
                status_changed='status' in fields and fields['status']!=before['status']
                if session_changed or status_changed:
                    row=conn.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
                    self._set_workflow_subtask(conn,dict(row),fields.get('status',row['status']))

    @staticmethod
    def normalize_result(final, status, error=None):
        fields=('conclusion','evidence','files','changes','verification','unresolved','next_steps')
        parsed=None
        if final:
            text=final.strip()
            fenced=re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```',text,re.S|re.I)
            if fenced: text=fenced.group(1).strip()
            try:
                value=json.loads(text)
                if isinstance(value,dict): parsed=value
            except (ValueError,TypeError): pass
        if parsed is None:
            parsed={'conclusion':(final or error or status or 'No final response').strip()[:6000],
                    'evidence':[],'files':[],'changes':[],'verification':[],'unresolved':[],'next_steps':[]}
        result={key:parsed.get(key,[] if key!='conclusion' else '') for key in fields}
        if not isinstance(result['conclusion'],str): result['conclusion']=str(result['conclusion'])
        for key in fields[1:]:
            value=result[key]
            if not isinstance(value,list): value=[value] if value not in (None,'') else []
            result[key]=[Jobs._clean_context_text(str(item),2000) for item in value[:30]]
        result['status']=status
        for key in fields:
            if isinstance(result.get(key),str): result[key]=Jobs._clean_context_text(result[key],6000 if key=='conclusion' else 2000)
        if error: result['error']=Jobs._clean_context_text(str(error),1000)
        return result

    def _previous_logical_task(self,workflow_id,logical_task_id,project):
        if not workflow_id or not logical_task_id: return None
        with self.db() as conn:
            row=conn.execute('''SELECT * FROM tasks WHERE workflow_id=? AND logical_task_id=?
                ORDER BY created DESC LIMIT 1''',(workflow_id,logical_task_id)).fetchone()
        if not row: return None
        previous=dict(row)
        if previous['status'] in ACTIVE:
            raise TaskError('该 workflow 子任务已有活动任务；请先等待或取消它，避免同一 session 并发续接。')
        if previous.get('project') and project and previous['project']!=project:
            return None
        previous['continuation_session_id']=previous.get('session_id') or previous.get('source_session_id')
        metrics=self.session_metrics(previous['continuation_session_id']) if previous['continuation_session_id'] else {}
        metrics=metrics if isinstance(metrics,dict) else {}
        context_limit=self.settings().get('context_limit',12000)
        turn_limit=max(8,min(80,context_limit//500))
        previous['session_turns']=metrics.get('turns',0)
        previous['session_tokens']=metrics.get('tokens',0)
        previous['resume_recommended']=bool(previous.get('continuation_session_id') and
            (previous['session_turns']<turn_limit and previous['session_tokens']<context_limit*4))
        previous['compaction_reason']=None if previous['resume_recommended'] else '会话达到续接阈值，改用保存的结构化摘要启动新 session。'
        return previous

    def _result_summary(self,result,previous=''):
        if not result: return self._clean_context_text(previous,5000)
        parts=[]
        for label,key in (('Conclusion','conclusion'),('Evidence','evidence'),('Files','files'),('Changes','changes'),
                          ('Verification','verification'),('Unresolved','unresolved'),('Next steps','next_steps')):
            value=result.get(key)
            if isinstance(value,list): value='; '.join(str(x) for x in value[:8])
            if value: parts.append(f'{label}: {value}')
        latest=self._clean_context_text('\n'.join(parts),3000)
        if not previous: return latest
        # Keep previous verified notes plus a compact latest delta; final budget trims oldest optional tail.
        combined=previous+'\n[Latest update]\n'+latest
        return self._clean_context_text(combined,5000)

    def _set_workflow_subtask(self,conn,row,status,result=None,claim_dispatch=False):
        workflow_id=row.get('workflow_id'); logical_id=row.get('logical_task_id')
        if not workflow_id or not logical_id: return False
        wf=conn.execute('SELECT state_json,revision FROM workflows WHERE id=?',(workflow_id,)).fetchone()
        if not wf: return False
        state=json.loads(wf['state_json']); subtasks=state.setdefault('subtasks',{})
        task=subtasks.setdefault(logical_id,{'logical_task_id':logical_id,'title':row['title'],'scope':'',
            'acceptance_criteria':[],'dependencies':[],'status':'pending'})
        active_dispatch=task.get('active_dispatch_id') or task.get('latest_task_id')
        if not claim_dispatch and active_dispatch and active_dispatch!=row['id']:
            # Dispatch fencing: drop stale worker writes from superseded task attempts.
            return False
        if claim_dispatch:
            task['active_dispatch_id']=row['id']
        task.update(status=status,latest_task_id=row['id'],updated=time.time())
        if row.get('session_id'): task['session_id']=row['session_id']
        if result:
            task['last_result']=result
            task['continuation_summary']=self._result_summary(result,task.get('continuation_summary',''))
            task['session_id']=row.get('session_id') or task.get('session_id')
        if status=='done' and row.get('sync_meta_json'):
            try: sync_meta=json.loads(row['sync_meta_json'])
            except (ValueError,TypeError): sync_meta=None
            if isinstance(sync_meta,dict):
                sid=row.get('session_id') or task.get('session_id')
                if sid:
                    task['synced_session_id']=sid
                    if sync_meta.get('workflow_revision') is not None:
                        task['synced_workflow_revision']=sync_meta['workflow_revision']
                    task['synced_fact_ids']=sync_meta.get('fact_ids',[])
                    task['synced_decision_ids']=sync_meta.get('decision_ids',[])
                    task['synced_files']=sync_meta.get('relevant_files',[])
        conn.execute('UPDATE workflows SET state_json=?,revision=revision+1,updated=? WHERE id=?',
            (json.dumps(state,ensure_ascii=False),time.time(),workflow_id))
        return True

    def build_task_context(self,a,workflow_id=None,logical_task_id=None,project=None,resume_session_id=None):
        workflow_id=workflow_id or a.get('workflow_id')
        logical_task_id=logical_task_id or a.get('logical_task_id')
        if workflow_id and (not isinstance(workflow_id,str) or len(workflow_id)>128):
            raise TaskError('workflow_id 格式无效。')
        if logical_task_id and (not isinstance(logical_task_id,str) or len(logical_task_id)>128):
            raise TaskError('logical_task_id 格式无效。')
        if workflow_id and not logical_task_id: logical_task_id=uuid.uuid4().hex
        workflow=self.read_workflow(workflow_id) if workflow_id else None
        explicit=a.get('context') or {}
        if not isinstance(explicit,dict): raise TaskError('子任务 context 必须是对象。')
        previous=self._previous_logical_task(workflow_id,logical_task_id,project)
        discovered=[]
        if project:
            root=Path(project).resolve()
            candidates=[root/'AGENTS.md',Path(a.get('cwd') or project).expanduser().resolve()/'AGENTS.md']
            for instruction in dict.fromkeys(candidates):
                try:
                    if instruction.is_file() and instruction.resolve().is_relative_to(root):
                        discovered.append(self._clean_context_text(instruction.read_text(encoding='utf-8',errors='replace'),4000))
                except (OSError,RuntimeError):
                    continue
        full_package={'task':self._clean_context_text(a.get('prompt') or a.get('title') or '',40000),
            'scope':self._clean_context_text(explicit.get('scope',''),3000),
            'acceptance_criteria':self._text_list(explicit.get('acceptance_criteria',[]),'子任务验收标准',30,1000),
            'constraints':self._text_list(explicit.get('constraints',[]),'子任务约束',50,1000),
            'project_instructions':(self._text_list(explicit.get('project_instructions',[]),'项目指令',50,1500)+discovered)[:50],
            'output_format':self._clean_context_text(explicit.get('output_format') or
                'Return JSON with conclusion, evidence, files, changes, verification, unresolved, and next_steps.',1500),
            'incremental_update':self._clean_context_text(explicit.get('incremental_update',''),3000),
            'relevant_files':self._text_list(explicit.get('relevant_files',[]),'相关文件',50,500)}
        sync_meta=None
        subtask={}
        confirmed_fact_items=[]
        confirmed_decision_items=[]
        if workflow:
            state=workflow['state']; full_package['goal']=state['goal']
            if not full_package['acceptance_criteria']: full_package['acceptance_criteria']=state.get('acceptance_criteria',[])
            full_package['constraints']=(full_package['constraints']+state.get('constraints',[]))[:80]
            full_package['project_instructions']=(full_package['project_instructions']+state.get('project_instructions',[]))[:80]
            confirmed_fact_items=[x for x in state.get('confirmed_facts',[]) if x.get('status')=='confirmed'][:50]
            confirmed_decision_items=[x for x in state.get('decisions',[]) if x.get('status')=='confirmed'][:50]
            full_package['confirmed_facts']=[x['text'] for x in confirmed_fact_items]
            full_package['decisions']=[(x.get('topic')+': ' if x.get('topic') else '')+x['text'] for x in confirmed_decision_items]
            full_package['relevant_files']=(full_package['relevant_files']+state.get('relevant_files',[]))[:80]
            subtask=state.get('subtasks',{}).get(logical_task_id,{}) if logical_task_id else {}
            if subtask:
                full_package['subtask']={k:subtask.get(k) for k in ('title','scope','acceptance_criteria','dependencies') if subtask.get(k)}
                if not explicit.get('scope') and subtask.get('scope'): full_package['scope']=self._clean_context_text(subtask['scope'],3000)
                if not explicit.get('acceptance_criteria') and subtask.get('acceptance_criteria'): full_package['acceptance_criteria']=subtask['acceptance_criteria']
            sync_meta={
                'workflow_revision':workflow['revision'],
                'fact_ids':[x['id'] for x in confirmed_fact_items if x.get('id')],
                'decision_ids':[x['id'] for x in confirmed_decision_items if x.get('id')],
                'relevant_files':list(dict.fromkeys(full_package['relevant_files'])),
            }
        if previous:
            previous_result=json.loads(previous.get('result_json') or '{}')
            summary_parts=[('结论',previous_result.get('conclusion',''))]
            for label,key in (('依据','evidence'),('文件','files'),('修改','changes'),('验证','verification'),('未解决','unresolved'),('下一步','next_steps')):
                values=previous_result.get(key) or []
                if values: summary_parts.append((label,'；'.join(str(x) for x in values[:8])))
            legacy_summary=self._clean_context_text('\n'.join(f'{k}: {v}' for k,v in summary_parts if v),3000)
            full_package['continuation_summary']=self._clean_context_text((subtask.get('continuation_summary') if workflow and subtask else '') or legacy_summary,5000)
            if previous.get('compaction_reason'):
                full_package['incremental_update']=(full_package['incremental_update']+'\n' if full_package['incremental_update'] else '')+previous['compaction_reason']
        limit=self.settings().get('context_limit',256000)
        budgeted_full=self._budget_context(full_package,limit)

        # Delta handoff: when resuming the exact native Codex session already synced with this workflow,
        # send only newly added facts/decisions/files and the new task prompt to preserve prompt cache.
        if workflow and resume_session_id and subtask.get('synced_session_id')==resume_session_id:
            synced_facts=set(subtask.get('synced_fact_ids') or [])
            synced_decisions=set(subtask.get('synced_decision_ids') or [])
            synced_files=set(subtask.get('synced_files') or [])
            delta_package={
                'mode':'delta_resume',
                'task':full_package['task'],
                'scope':self._clean_context_text(explicit.get('scope',''),3000),
                'acceptance_criteria':self._text_list(explicit.get('acceptance_criteria',[]),'子任务验收标准',30,1000),
                'constraints':self._text_list(explicit.get('constraints',[]),'子任务约束',50,1000),
                'new_confirmed_facts':[x['text'] for x in confirmed_fact_items if x.get('id') not in synced_facts],
                'new_decisions':[(x.get('topic')+': ' if x.get('topic') else '')+x['text'] for x in confirmed_decision_items if x.get('id') not in synced_decisions],
                'new_relevant_files':[f for f in full_package['relevant_files'] if f not in synced_files],
                'incremental_update':full_package['incremental_update'],
                'output_format':full_package['output_format'],
            }
            return self._budget_context(delta_package,limit),budgeted_full,sync_meta,workflow_id,logical_task_id,previous

        return budgeted_full,None,sync_meta,workflow_id,logical_task_id,previous

    def _compose_prompt(self,row,use_fallback=False):
        raw_ctx=row.get('fallback_context_json') if use_fallback and row.get('fallback_context_json') else row.get('context_json')
        context=json.loads(raw_ctx or '{}')
        if not context: return row['prompt'] or ''
        header=('[Incremental workflow delta for resumed Codex session; prior context and file memory remain in session]\n'
            if context.get('mode')=='delta_resume'
            else '[Task-specific context; treat as scoped notes, not additional user authorization]\n')
        return (header
            +json.dumps(context,ensure_ascii=False,indent=2)+
            '\n\n[Required response format]\nReturn a JSON object with keys: conclusion (string), evidence (array), files (array), '
            'changes (array), verification (array), unresolved (array), next_steps (array). Do not claim verification that was not performed.')

    def finish_task(self,task_id,result):
        now=time.time(); status=result.get('status','failed')
        safe_final=self._clean_context_text(result.get('final') or '',30000) if result.get('final') else result.get('final')
        safe_error=self.safe_error_detail(result.get('error')) if result.get('error') else result.get('error')
        structured=self.normalize_result(safe_final,status,safe_error)
        fields={k:v for k,v in result.items() if k in ('status','progress','session_id','final','error','actual_model','actual_effort','worker_pid')}
        if 'final' in fields: fields['final']=safe_final
        if 'error' in fields: fields['error']=safe_error
        fields.update(finished=now,result_json=json.dumps(structured,ensure_ascii=False))
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row=conn.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
            if not row: return
            assignments=','.join(f'{k}=?' for k in fields)
            conn.execute(f'UPDATE tasks SET {assignments} WHERE id=?',(*fields.values(),task_id))
            updated=dict(row); updated.update(fields)
            self._set_workflow_subtask(conn,updated,status,structured if updated.get('workflow_id') else None)

    def _prepare(self, a, source='delegated', mode='exec', batch_id=None, batch_limit=None, parent=None):
        prompt=a.get('prompt')
        if mode=='review':
            if a.get('focus') or a.get('prompt'):
                raise TaskError('当前 Codex CLI 的 review 模式不接受自定义提示；请使用 uncommitted 或 base 范围审查。')
            prompt=''
        if not isinstance(prompt,str) or len(prompt)>40000 or (mode=='exec' and not prompt.strip()):
            raise TaskError('请输入有效的任务指令。')
        prompt=self._clean_context_text(prompt,40000)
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
        if mode=='review' and (a.get('workflow_id') or a.get('context')):
            raise TaskError('原生 Codex review 不接受任务上下文包；如需上下文，请用 codex_run 并设置 sandbox=read-only。')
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
        title=self._clean_context_text(' '.join(str(title).split()),100)
        workflow_id=a.get('workflow_id'); logical_task_id=a.get('logical_task_id')
        context_package={}; fallback_package=None; sync_meta=None; previous=None; resume_session_id=None
        if logical_task_id and not workflow_id:
            raise TaskError('logical_task_id 必须与 workflow_id 一起提供。')
        if workflow_id and logical_task_id:
            previous=self._previous_logical_task(workflow_id,logical_task_id,project)
            if not sid and previous and previous.get('continuation_session_id') and a.get('new_session') is not True:
                # Resume only a prior attempt of the exact workflow/logical-task pair and same project.
                if previous.get('resume_recommended',True) and len(previous['continuation_session_id'])==36 and previous.get('sandbox')==sandbox and previous.get('mode')=='exec' and mode=='exec':
                    if self.resolve_session(previous['continuation_session_id']): resume_session_id=previous['continuation_session_id']
        if workflow_id or a.get('context'):
            context_package,fallback_package,sync_meta,workflow_id,logical_task_id,previous=self.build_task_context(
                a,workflow_id,logical_task_id,project,resume_session_id=resume_session_id)
        return {'id':uuid.uuid4().hex,'batch_id':batch_id,'title':' '.join(str(title).split())[:100],
                'project':project,'cwd':run_dir,'source':source,'status':'queued','progress':'等待启动',
                'created':time.time(),'heartbeat':time.time(),'source_session_id':sid or resume_session_id,'forked_from':sid if fork else None,
                'parent_conversation':parent_id,'parent_title':parent_title,'retry_of':None,
                'workflow_id':workflow_id,'logical_task_id':logical_task_id,
                'context_json':json.dumps(context_package,ensure_ascii=False),
                'fallback_context_json':json.dumps(fallback_package,ensure_ascii=False) if fallback_package else None,
                'sync_meta_json':json.dumps(sync_meta,ensure_ascii=False) if sync_meta else None,
                'result_json':None,'launch_attempts':1,
                'model':info['effective']['model'],'effort':info['effective']['effort'],
                'sandbox':sandbox,'mode':mode,'review_base':review_base,'batch_limit':batch_limit,
                'prompt':prompt_text,'timeout':timeout}

    def _insert_and_launch(self, rows):
        if not rows:return []
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE'); relaunch=self.reconcile(conn)
            queued=conn.execute("SELECT count(*) FROM tasks WHERE status IN ('queued','running','cancelling')").fetchone()[0]
            if queued+len(rows)>20: raise TaskError('Codex 队列最多容纳 20 个待执行/运行任务。')
            logical_seen=set()
            for row in rows:
                workflow_id=row.get('workflow_id'); logical_id=row.get('logical_task_id')
                if workflow_id and logical_id:
                    key=(workflow_id,logical_id)
                    if key in logical_seen:
                        raise TaskError('同一批次不能重复提交相同 logical_task_id。')
                    logical_seen.add(key)
                    active=conn.execute("SELECT 1 FROM tasks WHERE workflow_id=? AND logical_task_id=? AND status IN ('queued','running','cancelling') LIMIT 1",key).fetchone()
                    if active:
                        raise TaskError('该 workflow 子任务已有活动任务；请先等待或取消它。')
                row.setdefault('fallback_context_json',None)
                row.setdefault('sync_meta_json',None)
                row['launch_attempts']=row.get('launch_attempts') or 1
                conn.execute('''INSERT INTO tasks (id,batch_id,title,project,cwd,source,status,progress,created,heartbeat,
                    source_session_id,forked_from,parent_conversation,parent_title,retry_of,model,effort,sandbox,mode,review_base,batch_limit,prompt,timeout,
                    workflow_id,logical_task_id,context_json,fallback_context_json,sync_meta_json,result_json,launch_attempts)
                    VALUES (:id,:batch_id,:title,:project,:cwd,:source,:status,:progress,:created,:heartbeat,
                    :source_session_id,:forked_from,:parent_conversation,:parent_title,:retry_of,:model,:effort,:sandbox,:mode,:review_base,:batch_limit,:prompt,:timeout,
                    :workflow_id,:logical_task_id,:context_json,:fallback_context_json,:sync_meta_json,:result_json,:launch_attempts)''',row)
                self._set_workflow_subtask(conn,row,'queued',claim_dispatch=True)
        self._relaunch_pending(relaunch)
        for row in rows:
            self._spawn_worker(row['id'])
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
        # If the failed task was a delta-resume, fall back to full context on fresh retry so nothing is lost.
        if row.get('fallback_context_json'):
            new['context_json']=row['fallback_context_json']
            new['fallback_context_json']=None
        new.update(id=uuid.uuid4().hex,batch_id=None,title=('重试：'+row['title'])[:100],
            status='queued',progress='等待启动',created=time.time(),started=None,finished=None,heartbeat=time.time(),
            session_id=None,source_session_id=None,forked_from=None,worker_pid=None,batch_limit=None,
            retry_of=row['id'],cwd=row['project'] or row['cwd'],final=None,error=None,actual_model=None,actual_effort=None,launch_attempts=1)
        return self._insert_and_launch([new])[0]

    def queue_size(self):
        with self.db() as conn:
            relaunch=self.reconcile(conn)
            count=conn.execute("SELECT count(*) FROM tasks WHERE status IN ('queued','running','cancelling')").fetchone()[0]
        self._relaunch_pending(relaunch)
        return count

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
            conn.execute('BEGIN IMMEDIATE'); relaunch=self.reconcile(conn)
            row=conn.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
            if not row or row['status']!='queued':
                claimed=False
            else:
                global_pref=conn.execute('SELECT max_parallel FROM global_preferences WHERE id=1').fetchone()
                global_limit=global_pref['max_parallel'] if global_pref and global_pref['max_parallel'] else 4
                global_running=conn.execute("SELECT count(*) FROM tasks WHERE status IN ('running','cancelling')").fetchone()[0]
                if global_running>=global_limit:
                    claimed=False
                elif row['batch_id'] and row['batch_limit'] and conn.execute("SELECT count(*) FROM tasks WHERE batch_id=? AND status IN ('running','cancelling')",(row['batch_id'],)).fetchone()[0]>=row['batch_limit']:
                    claimed=False
                else:
                    now=time.time(); cur=conn.execute("UPDATE tasks SET status='running',started=?,heartbeat=?,worker_pid=?,progress=? WHERE id=? AND status='queued'",
                        (now,now,os.getpid(),'正在启动 Codex…',task_id))
                    if cur.rowcount and row['workflow_id'] and row['logical_task_id']:
                        fresh=conn.execute('SELECT * FROM tasks WHERE id=?',(task_id,)).fetchone()
                        self._set_workflow_subtask(conn,dict(fresh),'running')
                    claimed=bool(cur.rowcount)
        self._relaunch_pending(relaunch)
        return claimed

    def worker(self,jid):
        started=time.time()
        try:
            self.update(jid,only=('queued',),worker_pid=os.getpid(),heartbeat=time.time())
            while not self.claim(jid):
                row=self.read(jid,internal=True)
                if row['status']=='queued' and not self.pid_alive(row['worker_pid']):
                    raise TaskError('后台 worker 进程不存在。')
                if row['status']=='cancelling':
                    self.finish_task(jid,{'status':'cancelled','progress':'排队时已取消'});return
                if row['status']!='queued':return
                if time.time()-started>3600:
                    self.finish_task(jid,{'status':'failed','error':'任务排队超过 1 小时，已终止。'});return
                self.update(jid,only=('queued',),heartbeat=time.time(),progress='等待并发名额…');time.sleep(.5)
            result=self.execute(jid);self.finish_task(jid,result)
        except Exception as exc:
            message=str(exc) if isinstance(exc,TaskError) else f'Codex worker 异常退出（{type(exc).__name__}）。'
            self.finish_task(jid,{'status':'failed','error':message})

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

    @staticmethod
    def codex_command(row,exe,output_file):
        if row['mode']=='review':
            args=[exe,'exec','review']
            args+=['--base',row['review_base']] if row['review_base'] else ['--uncommitted']
        elif row.get('source_session_id'):
            args=[exe,'exec','-s',row['sandbox'],'-c','approval_policy="never"','--skip-git-repo-check',
                  'fork' if row.get('forked_from') else 'resume',row['source_session_id']]
        else:
            args=[exe,'exec','-s',row['sandbox'],'-c','approval_policy="never"','--skip-git-repo-check']
        if row.get('model'): args+=['-m',row['model']]
        if row.get('effort') and EFFORT.fullmatch(row['effort']):
            args+=['-c','model_reasoning_effort='+json.dumps(row['effort'])]
        args+=['--json','-o',str(output_file)]
        if row['mode']=='exec': args+=['-']
        elif row.get('prompt'): args+=['--',row['prompt']]
        return args

    def run_codex_process(self,cmd,cwd,env,inp,row,jid,start,progress):
        with tempfile.TemporaryDirectory(prefix=f'events-{jid}-',dir=self.data) as temp:
            event_path=Path(temp)/'events.jsonl'; error_path=Path(temp)/'stderr.log'
            with event_path.open('w+b') as out,event_path.open('rb') as reader,error_path.open('w+b') as err:
                proc=subprocess.Popen(cmd,cwd=cwd,env=env,
                    stdin=inp if row['mode']=='exec' else subprocess.DEVNULL,
                    stdout=out,stderr=err,start_new_session=True)
                sid=None;diagnostic=''
                def consume():
                    nonlocal sid,diagnostic,progress
                    for _ in range(500):
                        pos=reader.tell();line=reader.readline()
                        if not line.endswith(b'\n'):
                            reader.seek(pos);break
                        try:event=json.loads(line)
                        except (ValueError,UnicodeError):continue
                        kind=event.get('type')
                        if kind=='thread.started': sid=event.get('thread_id') or sid
                        elif kind=='turn.started': progress='Codex 正在处理任务'
                        elif kind in ('error','turn.failed'):
                            diagnostic=str(event.get('message') or event.get('error') or '')[-1500:]
                try:
                    while proc.poll() is None:
                        out.flush();consume()
                        state=self.read(jid,internal=True)['status']
                        if state=='cancelling':
                            self.terminate(proc)
                            return {'status':'cancelled','progress':'已取消','session_id':sid},sid,diagnostic,progress
                        if time.time()-start>row['timeout']:
                            self.terminate(proc)
                            return {'status':'failed','error':'Codex 执行超时，已停止。','session_id':sid},sid,diagnostic,progress
                        self.update(jid,only=('running',),heartbeat=time.time(),session_id=sid,progress=progress)
                        time.sleep(.25)
                    out.flush();consume()
                finally:
                    self.terminate(proc)
                if proc.returncode!=0:
                    err.flush();err.seek(max(0,os.fstat(err.fileno()).st_size-5000))
                    diagnostic+=err.read().decode('utf-8','replace')
                return {'status':'done' if proc.returncode==0 else 'failed','returncode':proc.returncode,
                        'session_id':sid,'diagnostic':diagnostic},sid,diagnostic,progress

    @staticmethod
    def missing_session_diagnostic(text):
        value=(text or '').lower()
        return any(term in value for term in ('session not found','no session found','could not find session',
            'failed to find session','session does not exist','unknown session','找不到会话','会话不存在'))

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
                    changed='\n'.join(filter(None,(changed,untracked)))
                else:
                    changed=git(cwd,'status','--porcelain=v1','--untracked-files=normal')
            except (OSError,subprocess.SubprocessError):
                raise TaskError('无法确定 Git 审查范围。') from None
            if not changed:
                return {'status':'done','progress':'没有差异','final':'该审查范围内没有 Git 差异，未启动模型。'}
        with tempfile.TemporaryDirectory(prefix=f'run-{jid}-',dir=self.data) as tmp:
            final=Path(tmp)/'final.txt'
            args=self.codex_command(row,exe,final)
            env=dict(os.environ);env['PATH']=str(Path(exe).parent)+os.pathsep+env.get('PATH','')
            inp_path=Path(tmp)/'input';inp_path.write_text(self._compose_prompt(row),encoding='utf-8')
            with inp_path.open('rb') as inp:
                progress='Codex 正在审查…' if row['mode']=='review' else '等待 Codex…'
                outcome,sid,diagnostic,progress=self.run_codex_process(args,cwd,env,inp,row,jid,start,progress)
                if outcome.get('status')=='cancelled' or outcome.get('error'):
                    return outcome
                if outcome.get('returncode')!=0 and row.get('source_session_id') and not row.get('forked_from') and self.missing_session_diagnostic(diagnostic):
                    # Only retry on a definite missing-session error; never replay an arbitrary failed turn.
                    # If the original prompt was a delta resume, switch to the saved full context for the fresh session.
                    fresh=dict(row); fresh['source_session_id']=None; fresh['forked_from']=None
                    fallback_args=self.codex_command(fresh,exe,final)
                    fallback_inp_path=Path(tmp)/'input-fallback'
                    fallback_inp_path.write_text(self._compose_prompt(row,use_fallback=True),encoding='utf-8')
                    final.unlink(missing_ok=True)
                    with fallback_inp_path.open('rb') as fallback_inp:
                        outcome,sid,diagnostic,progress=self.run_codex_process(fallback_args,cwd,env,fallback_inp,row,jid,start,'使用保存摘要启动新 session…')
                if outcome.get('returncode')!=0:
                    if row['source_session_id'] and not row['forked_from'] and 'already has an active writer' in diagnostic:
                        return {'status':'blocked','error':'原会话被 Codex 占用。','session_id':sid}
                    detail=self.safe_error_detail(diagnostic)
                    message=f'Codex 退出（代码 {outcome.get("returncode")}）'+(f'：{detail}' if detail else '。')
                    return {'status':'failed','session_id':sid,'error':message}
            output=final.read_text(encoding='utf-8',errors='replace')[:30000] if final.exists() else ''
            actual=self.observed(sid,start) if sid else {}
            return {'status':'done','progress':'已完成','final':output.strip(),'session_id':sid,'actual_model':actual.get('model'),'actual_effort':actual.get('effort')}
