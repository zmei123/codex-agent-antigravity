#!/usr/bin/env python3
"""Codex Agent MCP server (stdio, stdlib only)."""
from datetime import datetime
import glob
import json
import os
import shutil
import signal
import sys
import threading
import uuid
import urllib.request
import urllib.error

from job_manager import Jobs, TaskError
from operations import batch_status, batch_notices, cleanup, diagnostic, review_result

CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
APP_URI = "ui://codex-agent/history.html"
HTML_PATH = os.environ.get("CODEX_APP_HTML") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "app", "history.html")
MAX_BLOCK = 4000
MAX_BLOCKS = 1200

_out_lock = threading.Lock()


def send(obj):
    with _out_lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def find_codex():
    p = shutil.which("codex")
    if p:
        return p
    for c in ("~/.local/bin/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex"):
        c = os.path.expanduser(c)
        if os.path.exists(c):
            return c
    return None


def clip(s, n=MAX_BLOCK):
    if s is None:
        return ""
    if not isinstance(s, str):
        s = json.dumps(s, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + f"\n… [已截断 {len(s) - n} 字符]"


# ---------------------------------------------------------------- sessions
def session_files():
    files = glob.glob(os.path.join(CODEX_HOME, "sessions", "**", "*.jsonl"), recursive=True)
    arch = glob.glob(os.path.join(CODEX_HOME, "archived_sessions", "**", "*.jsonl"), recursive=True)
    return [(f, False) for f in files] + [(f, True) for f in arch]


def thread_names():
    names = {}
    try:
        with open(os.path.join(CODEX_HOME, "session_index.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                    names[d["id"]] = d.get("thread_name")
                except Exception:
                    pass
    except OSError:
        pass
    return names


def iter_events(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                yield json.loads(line)
            except Exception:
                continue


def user_text(item):
    out = []
    for c in item.get("content", []):
        if isinstance(c, dict) and c.get("text"):
            out.append(c["text"])
    return "\n".join(out)


def agent_text(item):
    out = []
    for c in item.get("content", []):
        if isinstance(c, dict) and c.get("text"):
            out.append(c["text"])
    return "\n".join(out)


def parse_session(path, full=True):
    """Return (meta, blocks). When full=False blocks only hold what's needed for the title."""
    meta = {"id": None, "cwd": None, "origin": None, "model": None, "turns": 0, "tokens": 0,
            "aborted": 0, "completed": 0, "duration_ms": 0, "title": None, "first_user": None}
    blocks = []
    turns = {}
    cur_turn = 0
    fallback = []
    saw_items = False
    for d in iter_events(path):
        t = d.get("type")
        p = d.get("payload") or {}
        ts = d.get("timestamp")
        if t == "session_meta":
            meta["id"] = p.get("id") or p.get("session_id")
            meta["cwd"] = p.get("cwd")
            meta["origin"] = p.get("originator")
            meta["source"] = p.get("source")
            meta["started"] = p.get("timestamp")
        elif t == "turn_context":
            if p.get("model"):
                meta["model"] = p["model"]
            c = (p.get("collaboration_mode") or {}).get("settings") or {}
            if c.get("reasoning_effort"):
                meta["effort"] = c["reasoning_effort"]
            pp = (p.get("active_permission_profile") or {}).get("id")
            if pp:
                meta["permission"] = pp.lstrip(":")
        elif t == "event_msg":
            et = p.get("type")
            if et == "task_started":
                meta["turns"] += 1
                cur_turn = meta["turns"]
                turns[cur_turn] = {"n": cur_turn, "status": "running", "duration_ms": None,
                                   "started": p.get("started_at")}
                if full:
                    blocks.append({"k": "turn", "n": cur_turn, "ts": ts})
            elif et == "task_complete":
                meta["completed"] += 1
                if cur_turn in turns:
                    turns[cur_turn]["status"] = "done"
                    if p.get("duration_ms") is not None:
                        turns[cur_turn]["duration_ms"] = p["duration_ms"]
                    elif p.get("completed_at") and turns[cur_turn].get("started"):
                        turns[cur_turn]["duration_ms"] = (p["completed_at"] - turns[cur_turn]["started"]) * 1000
            elif et == "turn_aborted":
                meta["aborted"] += 1
                if cur_turn in turns:
                    turns[cur_turn]["status"] = "aborted"
                    turns[cur_turn]["duration_ms"] = p.get("duration_ms")
            elif et == "token_count":
                info = p.get("info") or {}
                tot = (info.get("total_token_usage") or {}).get("total_tokens")
                if tot:
                    meta["tokens"] = tot
                    if cur_turn in turns:
                        turns[cur_turn]["tokens"] = tot
            elif et == "item_completed":
                it = p.get("item") or {}
                ty = it.get("type")
                saw_items = True
                if ty == "UserMessage":
                    txt = user_text(it)
                    if meta["first_user"] is None and txt.strip():
                        meta["first_user"] = txt.strip()
                    if full:
                        blocks.append({"k": "user", "text": clip(txt, 20000), "ts": ts})
                elif not full:
                    continue
                elif ty == "AgentMessage":
                    blocks.append({"k": "assistant", "text": clip(agent_text(it), 20000), "ts": ts})
                elif ty == "Reasoning":
                    s = "\n".join(it.get("summary_text") or [])
                    if s.strip():
                        blocks.append({"k": "reasoning", "text": clip(s), "ts": ts})
                elif ty == "CommandExecution":
                    cmd = it.get("command")
                    if isinstance(cmd, list):
                        cmd = cmd[-1] if len(cmd) > 1 and cmd[0].endswith(("sh", "zsh", "bash")) else " ".join(cmd)
                    out = it.get("aggregated_output") or it.get("output") or ""
                    blocks.append({"k": "command", "text": clip(cmd, 1500), "out": clip(out, 2500),
                                   "exit": it.get("exit_code"), "cwd": it.get("cwd"), "ts": ts})
                elif ty == "FileChange":
                    ch = it.get("changes") or {}
                    files = [{"path": k, "type": (v or {}).get("type")} for k, v in ch.items()]
                    blocks.append({"k": "files", "files": files, "ts": ts})
                elif ty == "McpToolCall":
                    blocks.append({"k": "tool", "text": f'{it.get("server")}.{it.get("tool")}',
                                   "out": clip(json.dumps(it.get("arguments"), ensure_ascii=False), 800),
                                   "status": it.get("status"), "ts": ts})
                elif ty == "ImageView":
                    blocks.append({"k": "note", "text": "查看图片: " + str(it.get("path")), "ts": ts})
                elif ty == "ContextCompaction":
                    blocks.append({"k": "note", "text": "上下文已压缩", "ts": ts})
        elif t == "response_item" and p.get("type") == "message":
            role = p.get("role")
            if role in ("user", "assistant"):
                txt = agent_text(p)
                if role == "user" and (txt.startswith("# AGENTS.md") or txt.startswith("<")):
                    continue
                fallback.append({"k": role, "text": clip(txt, 20000), "ts": ts})
                if role == "user" and meta["first_user"] is None and txt.strip():
                    meta["first_user"] = txt.strip()
    if full and not saw_items:
        blocks = fallback
    meta["turns_info"] = [turns[k] for k in sorted(turns)]
    meta["duration_ms"] = sum((x.get("duration_ms") or 0) for x in turns.values())
    return meta, blocks


_cache = {}


def summarize(path, archived, names):
    st = os.stat(path)
    key = (path, st.st_mtime, st.st_size)
    hit = _cache.get(path)
    if hit and hit[0] == key:
        meta = hit[1]
    else:
        meta, _ = parse_session(path, full=False)
        _cache[path] = (key, meta)
    sid = meta.get("id") or os.path.basename(path)
    title = names.get(sid) or (meta.get("first_user") or "(无标题)").replace("\n", " ")[:60]
    status = "running" if meta["turns"] and meta["completed"] + meta["aborted"] < meta["turns"] else (
        "aborted" if meta["aborted"] and meta["aborted"] >= meta["completed"] else "done")
    return {
        "id": sid, "path": path, "title": title, "cwd": meta.get("cwd"),
        "origin": meta.get("origin") or meta.get("source"), "model": meta.get("model"),
        "effort": meta.get("effort"), "permission": meta.get("permission"),
        "turns": meta["turns"], "tokens": meta["tokens"], "duration_ms": meta["duration_ms"],
        "status": status, "updated": st.st_mtime, "archived": archived,
        "rounds": meta["turns_info"],
    }


def list_sessions(query=None, limit=200):
    names = thread_names()
    rows = []
    for f, arch in session_files():
        try:
            rows.append(summarize(f, arch, names))
        except Exception:
            continue
    rows.sort(key=lambda r: (not r["archived"], r["updated"]), reverse=True)
    seen, uniq = set(), []
    for r in rows:
        if r["id"] not in seen:
            seen.add(r["id"])
            uniq.append(r)
    rows = sorted(uniq, key=lambda r: r["updated"], reverse=True)
    if query:
        q = query.lower()
        rows = [r for r in rows if q in (r["title"] or "").lower() or q in (r["cwd"] or "").lower()
                or q in r["id"]]
    return rows[:limit]


def locate_many(session_ids):
    """Resolve many session files with one directory scan and at most one metadata parse per file."""
    pending=set(session_ids); found={}
    if not pending: return found
    files=session_files()
    for f,arch in files:
        name=os.path.basename(f)
        for sid in tuple(pending):
            if sid in name:
                found[sid]=(f,arch); pending.remove(sid)
        if not pending: break
    if pending:
        for f,arch in files:
            try: meta,_=parse_session(f,full=False)
            except (OSError,ValueError): continue
            sid=meta.get('id')
            if sid in pending:
                found[sid]=(f,arch); pending.remove(sid)
                if not pending: break
    return found


def locate(session_id):
    return locate_many([session_id]).get(session_id,(None,False))


def session_status_bucket(status):
    if status in ('running', 'queued', 'cancelling'):
        return 'active'
    if status in ('failed', 'blocked', 'interrupted', 'aborted'):
        return 'issue'
    return 'done'


def list_delegated_sessions(query=None,offset=0,limit=20,status_filter='all'):
    empty_counts={'all':0,'active':0,'done':0,'issue':0}
    if status_filter not in ('all','active','done','issue'):
        status_filter='all'
    ids=jobs.delegated_session_ids()
    if not ids: return {'sessions':[],'total':0,'next_offset':None,'status_counts':empty_counts}
    locations=locate_many(ids)
    candidates=[]
    for sid,(f,archived) in locations.items():
        try: updated=os.stat(f).st_mtime
        except OSError: continue
        candidates.append((updated,sid,f,archived))
    candidates.sort(key=lambda item:item[0],reverse=True)
    offset=max(0,offset) if type(offset) is int else 0
    limit=min(100,max(1,limit)) if type(limit) is int else 20
    names=thread_names()
    def make_session(sid,f,archived):
        session=summarize(f,archived,names)
        origin=jobs.delegated_origin(sid) or {}
        task=jobs.task_for_session(sid) or {}
        status=task.get('status')
        session.update(parentConversationId=origin.get('id'),parentConversationTitle=origin.get('title'),
            delegatedTaskTitle=origin.get('task_title'),delegatedTaskId=task.get('id') or origin.get('task_id'),
            delegatedBatchId=task.get('batch_id'),taskStatus=status,taskProgress=task.get('progress'),
            taskError=task.get('error'),taskFailureCategory=jobs.failure_category(status,task.get('error')),
            taskFinished=task.get('finished'),retryOf=task.get('retry_of'))
        return session
    status_counts=dict(empty_counts)
    if not query:
        statuses=jobs.task_statuses_for_sessions(sid for _,sid,_,_ in candidates)
        filtered=[]
        for item in candidates:
            bucket=session_status_bucket(statuses.get(item[1]))
            status_counts['all']+=1
            status_counts[bucket]+=1
            if status_filter=='all' or bucket==status_filter:
                filtered.append(item)
        total=len(filtered)
        selected=filtered[offset:offset+limit]
        sessions=[]
        for _,sid,f,archived in selected:
            try: sessions.append(make_session(sid,f,archived))
            except OSError: continue
    else:
        q=query.lower(); matches=[]
        for _,sid,f,archived in candidates:
            try: session=make_session(sid,f,archived)
            except OSError: continue
            haystack=' '.join(str(session.get(k) or '') for k in ('title','cwd','id','parentConversationTitle',
                'delegatedTaskTitle','taskStatus','taskProgress','taskError','delegatedBatchId'))
            if q in haystack.lower():
                bucket=session_status_bucket(session.get('taskStatus') or session.get('status'))
                status_counts['all']+=1
                status_counts[bucket]+=1
                if status_filter=='all' or bucket==status_filter:
                    matches.append(session)
        total=len(matches)
        sessions=matches[offset:offset+limit]
    return {'sessions':sessions,'total':total,'next_offset':offset+limit if offset+limit<total else None,'status_counts':status_counts}


def session_activity(sid):
    path = exact_session_path(sid)
    if not path:
        return {'running': False, 'updated': None, 'bytes': 0}
    try:
        st = os.stat(path)
        tail = ''
        with open(path, encoding='utf-8', errors='replace') as fh:
            fh.seek(max(0, st.st_size - 128 * 1024))
            tail = fh.read()
        running = False
        for line in reversed(tail.splitlines()):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get('type') == 'event_msg':
                kind = (event.get('payload') or {}).get('type')
                if kind == 'task_started':
                    running = True
                    break
                if kind in ('task_complete', 'turn_aborted'):
                    running = False
                    break
        return {'running': running, 'updated': st.st_mtime, 'bytes': st.st_size}
    except OSError:
        return {'running': False, 'updated': None, 'bytes': 0}


def get_session(session_id):
    f, arch = locate(session_id)
    if not f:
        return None
    meta, blocks = parse_session(f, full=True)
    summ = summarize(f, arch, thread_names())
    truncated = len(blocks) > MAX_BLOCKS
    return {"session": summ, "blocks": blocks[-MAX_BLOCKS:], "truncated": truncated}


def transcript_text(data, max_chars=30000):
    lines = []
    for b in data["blocks"]:
        k = b["k"]
        if k == "turn":
            lines.append(f"\n--- 第 {b['n']} 轮 ---")
        elif k == "user":
            lines.append("[用户] " + b["text"])
        elif k == "assistant":
            lines.append("[Codex] " + b["text"])
        elif k == "command":
            lines.append("[命令] " + b["text"][:300])
        elif k == "files":
            lines.append("[改文件] " + ", ".join(f["path"] for f in b["files"]))
        elif k == "tool":
            lines.append("[工具] " + b["text"])
    s = "\n".join(lines)
    if len(s) > max_chars:
        s = "…(仅显示末尾)\n" + s[-max_chars:]
    return s


# ---------------------------------------------------------------- models
def codex_models():
    import re
    cfg = ""
    try:
        with open(os.path.join(CODEX_HOME, "config.toml"), encoding="utf-8") as fh:
            cfg = fh.read()
    except OSError:
        pass

    def top(key):
        m = re.search(r'^\s*' + key + r'\s*=\s*"([^"]*)"', cfg.split("\n[")[0], re.M)
        return m.group(1) if m else None

    default, effort = top("model"), top("model_reasoning_effort")
    catalog_path = top("model_catalog_json")
    models, seen = [], set()

    def add(slug, name=None, efforts=None, deff=None):
        if slug and slug not in seen:
            seen.add(slug)
            models.append({"slug": slug, "name": name or slug, "efforts": efforts or [], "default_effort": deff})

    # Only the catalog Codex is actually configured with (model_catalog_json); fall back to
    # Codex's own cache only when no custom catalog is configured. Never invent models.
    sources = [catalog_path] if catalog_path else [os.path.join(CODEX_HOME, "models_cache.json")]
    for p in sources:
        try:
            with open(p, encoding="utf-8") as fh:
                for m in json.load(fh).get("models", []):
                    if m.get("visibility") not in (None, "list"):
                        continue
                    ef = [x.get("effort") if isinstance(x, dict) else x for x in m.get("supported_reasoning_levels", [])]
                    add(m.get("slug"), m.get("display_name"), [e for e in ef if e], m.get("default_reasoning_level"))
        except Exception:
            continue
    add(default)
    return {"default": default, "effort": effort, "models": models,
            "provider": top("model_provider")}


# ---------------------------------------------------------------- tasks

def exact_session_path(sid):
    if not isinstance(sid, str):
        return None
    try:
        if str(uuid.UUID(sid)) != sid:
            return None
    except ValueError:
        return None
    path, _ = locate(sid)
    return path


def session_cwd(sid):
    path = exact_session_path(sid)
    if path:
        info = summarize(path, False, {})
        if info['id'] == sid:
            return info['cwd']
    return None


def observed_model(sid, since):
    path = exact_session_path(sid)
    actual = {}
    if not path:
        return actual
    for d in iter_events(path):
        p = d.get('payload') or {}
        if d.get('type') == 'turn_context':
            settings = (p.get('collaboration_mode') or {}).get('settings') or {}
            model, effort = p.get('model'), settings.get('reasoning_effort') or p.get('effort')
        elif d.get('type') == 'event_msg' and p.get('type') == 'thread_settings_applied':
            settings = p.get('thread_settings') or {}
            model, effort = settings.get('model'), settings.get('reasoning_effort')
        else:
            continue
        try:
            if datetime.fromisoformat(d['timestamp'].replace('Z', '+00:00')).timestamp() < since:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if model:
            actual.update(model=model, effort=effort if effort or model != actual.get('model') else actual.get('effort'))
    return actual


def codex_session_metrics(session_id):
    path=exact_session_path(session_id)
    if not path:
        return {}
    try:
        meta,_=parse_session(path,full=False)
        return {'turns':meta.get('turns',0),'tokens':meta.get('tokens',0)}
    except (OSError,ValueError):
        return {}


def current_parent_context():
    conversation_id=os.environ.get('ANTIGRAVITY_CONVERSATION_ID')
    if not conversation_id or len(conversation_id)>256:
        return None
    title=os.environ.get('ANTIGRAVITY_CONVERSATION_TITLE')
    address=os.environ.get('ANTIGRAVITY_LS_ADDRESS')
    csrf=os.environ.get('ANTIGRAVITY_CSRF_TOKEN')
    if not title and address and csrf:
        try:
            req=urllib.request.Request(
                f'http://{address}/product.v1.ConversationService/GetConversation',
                data=json.dumps({'conversationId':conversation_id}).encode(),
                headers={'Content-Type':'application/json','Connect-Protocol-Version':'1',
                         'x-antigravity-csrf-token':csrf},method='POST')
            with urllib.request.urlopen(req,timeout=2.5) as response:
                obj=json.loads(response.read(256*1024))
            conv=obj.get('conversation') or obj
            title=((conv.get('annotations') or {}).get('title') or
                   (conv.get('state') or {}).get('summary') or title)
        except (OSError,ValueError,urllib.error.URLError):
            pass
    return {'id':conversation_id,'title':title.strip() if isinstance(title,str) and title.strip() else
            f'Antigravity 对话 {conversation_id[:8]}'}


job_data = os.environ.get('CODEX_AGENT_DATA')
if not job_data or not os.path.isabs(job_data):
    job_data = os.path.expanduser('~/Library/Application Support/Codex Agent')
jobs = Jobs(job_data, codex_models, find_codex, session_cwd, observed_model,
            worker_entry=os.path.abspath(__file__), parent_context=current_parent_context, session_metrics=codex_session_metrics)


# ---------------------------------------------------------------- MCP
def ui_meta(entry=True):
    m = {"ui": {"resourceUri": APP_URI}}
    if entry:
        m["com.google.antigravity/ui"] = {"entrypoints": [
            {"type": "global", "title": "Codex"},
            {"type": "aux_pane", "title": "Codex"}]}
    return m


def schema(properties=None, required=()):
    return {'type': 'object', 'properties': properties or {}, 'required': list(required), 'additionalProperties': False}


def app_tool(name, properties=None, required=()):
    return {'name': name, 'description': 'Codex sidebar only', '_meta': {'ui': {'visibility': ['app']}},
            'inputSchema': schema(properties, required)}


STR = {'type': 'string'}
BOOL = {'type': 'boolean'}
TASK_ID = {'task_id': STR}
SESSION_ID = {'session_id': STR}
QUERY = {'query': STR}
CONTEXT = {'type':'object','additionalProperties':False,'properties':{
    'scope':STR,'acceptance_criteria':{'type':'array','items':STR,'maxItems':30},
    'constraints':{'type':'array','items':STR,'maxItems':50},'project_instructions':{'type':'array','items':STR,'maxItems':50},
    'relevant_files':{'type':'array','items':STR,'maxItems':50},'incremental_update':STR,'output_format':STR}}
TASK_ARGS = {'prompt': STR, 'title': STR, 'cwd': STR, 'model': STR, 'reasoning_effort': STR,
             'workflow_id':STR,'logical_task_id':STR,'context':CONTEXT,'new_session':BOOL,
             **SESSION_ID, 'fork': BOOL, 'allow_write': BOOL, 'sandbox': {'type': 'string', 'enum': ['read-only', 'workspace-write']},
             'timeout_seconds': {'type': 'integer', 'minimum': 5, 'maximum': 1800}}
TOOLS = [
    {'name': 'codex_run', 'title': 'Delegate to Codex',
     'description': 'Submit one explicitly requested task to the local Codex CLI. Optional workflow_id/logical_task_id/context provide bounded task-specific context and same-workflow continuation. Returns a task ID immediately. Read-only by default; authorized writes require allow_write=true and run in a detached Git worktree.',
     'inputSchema': schema(TASK_ARGS, ['prompt'])},
    {'name': 'codex_run_batch', 'title': 'Delegate independent tasks to Codex',
     'description': 'Submit 1–8 independent read-only tasks through the existing queue. Optional workflow_id binds the tasks to persistent parent context; each item may supply logical_task_id and its own context package. Returns a batch ID and task IDs.',
     'inputSchema': schema({'tasks': {'type':'array','minItems':1,'maxItems':8,'items': {'type':'object','additionalProperties':False,
       'properties': {'prompt':STR,'title':STR,'cwd':STR,'model':STR,'reasoning_effort':STR,'logical_task_id':STR,'context':CONTEXT,'new_session':BOOL,'timeout_seconds':{'type':'integer','minimum':5,'maximum':1800}},
       'required':['prompt']}},'max_parallel':{'type':'integer','minimum':1,'maximum':8},'workflow_id':STR},['tasks'])},
    {'name': 'codex_review', 'title': 'Review project changes with Codex',
     'description': 'Queue Codex native read-only review of uncommitted Git changes or changes against base. The installed CLI does not accept a custom focus prompt in review mode. Get findings with codex_task_status.',
     'inputSchema': schema({'cwd':STR,'base':STR,'model':STR,'reasoning_effort':STR,'timeout_seconds':{'type':'integer','minimum':5,'maximum':1800}}, ['cwd'])},
     {'name':'codex_workflow_create','title':'Create Codex workflow context','description':'Create a persistent, revisioned parent-task state for scoped Codex subagents. Do not copy the full parent conversation; add only relevant constraints, project instructions and verified facts.','inputSchema':schema({'title':STR,'goal':STR,'acceptance_criteria':{'type':'array','items':STR,'maxItems':100},'constraints':{'type':'array','items':STR,'maxItems':100},'project_instructions':{'type':'array','items':STR,'maxItems':100},'relevant_files':{'type':'array','items':STR,'maxItems':100},'confirmed_facts':{'type':'array','items':{'oneOf':[STR,{'type':'object'}]},'maxItems':100},'decisions':{'type':'array','items':{'oneOf':[STR,{'type':'object'}]},'maxItems':100},'open_questions':{'type':'array','items':{'oneOf':[STR,{'type':'object'}]},'maxItems':100}},['goal'])},
     {'name':'codex_workflow_read','title':'Read Codex workflow context','description':'Read persistent parent-task state, subtask progress and revision before planning or updating dependent work.','inputSchema':schema({'workflow_id':STR},['workflow_id'])},
     {'name':'codex_workflow_update','title':'Update Codex workflow context','description':'Update workflow state with optimistic revision checking. Add verified facts/decisions, mark conflicting decisions for verification, update subtask plans and resolve questions.','inputSchema':schema({'workflow_id':STR,'expected_revision':{'type':'integer','minimum':1},'patch':{'type':'object'}},['workflow_id','expected_revision','patch'])},
    {'name': 'codex_task_status', 'title':'Read Codex task status','description':'Read task status, session ID and normalized result (conclusion/evidence/files/changes/verification/unresolved/next steps) by task ID.','inputSchema':schema(TASK_ID,['task_id'])},
    {'name':'codex_retry_task','title':'Retry failed Codex task','description':'Explicitly create a new attempt for a failed, interrupted, or blocked delegated task. It does not retry automatically.','inputSchema':schema(TASK_ID,['task_id'])},
    {'name':'codex_cancel_task','title':'Cancel Codex task','description':'Request task cancellation; this does not roll back file changes.','inputSchema':schema(TASK_ID,['task_id'])},
    {'name':'codex_history','title':'Codex history','description':'Open the single delegated session-history panel.','inputSchema':schema({**SESSION_ID,**QUERY}),'_meta':ui_meta(True)},
    {'name':'codex_read_session','title':'Read Codex session','description':'Read an authorized local session by full ID.','inputSchema':schema(SESSION_ID,['session_id'])},
    {'name':'codex_list_models','title':'List Codex models','description':'List local Codex model IDs and global defaults.','inputSchema':schema({})},
    {'name':'codex_batch_status','title':'Read Codex batch status','description':'Read all tasks and status counts in one call; optionally include bounded final answers.','inputSchema':schema({'batch_id':STR,'include_results':BOOL},['batch_id'])},
    {'name':'codex_diagnose','title':'Diagnose local Codex','description':'Check local CLI, login status, permissions and the queue without sending a model request.','inputSchema':schema({'cwd':STR})},
    {'name':'codex_cleanup_preview','title':'Preview Codex cleanup','description':'Preview plugin-owned cleanup for one completed task. Does not delete anything. Apply manually from the Codex sidebar.','inputSchema':schema(TASK_ID,['task_id'])},
    app_tool('app_cleanup', {**TASK_ID,'confirmation':STR}, ['task_id']),
    app_tool('app_diagnose', {'cwd':STR}),
    app_tool('app_models',{}),
    app_tool('app_save_global_preferences',{'model':STR,'effort':STR,'max_parallel':{'type':'integer','minimum':1,'maximum':8},'context_limit':{'type':'integer','enum':[128000,256000,512000,1000000]}}),
    app_tool('app_list_sessions',{**QUERY,'offset':{'type':'integer','minimum':0},'limit':{'type':'integer','minimum':1,'maximum':100},'status_filter':{'type':'string','enum':['all','active','done','issue']}}),
    app_tool('app_get_session',SESSION_ID,['session_id']),
    app_tool('app_session_activity',SESSION_ID,['session_id']),
]


def text_result(text, structured=None, error=False):
    r = {"content": [{"type": "text", "text": text}], "isError": error}
    if structured is not None:
        r["structuredContent"] = structured
    return r


def task_result(row, brief=False, app=False):
    if app:
        return text_result(row['status'], row)
    line = f"Codex 任务 {row['id']} · {row['status']}"
    if not brief:
        if row['actual_model']:
            line += f" · 实际模型 {row['actual_model']}"
        if row['session_id']:
            line += f" · 会话 {row['session_id']}"
        if row['sandbox'] == 'workspace-write':
            line += f"\n独立工作区：{row['cwd']}"
        line += '\n\n' + (row['final'] or row['error'] or row['progress'] or '')
    return text_result(line, {k: v for k, v in row.items() if not brief or k not in ('error', 'final')})


def call_tool(name, a):
    if name == 'codex_run':
        row=jobs.submit(a)
        return task_result(row, brief=True)
    if name == 'codex_workflow_create':
        data=jobs.create_workflow(a)
        return text_result(f"已创建 workflow {data['workflow_id']} · revision {data['revision']}",data)
    if name == 'codex_workflow_read':
        data=jobs.read_workflow(a['workflow_id'])
        return text_result(json.dumps(data,ensure_ascii=False,indent=2),data)
    if name == 'codex_workflow_update':
        data=jobs.update_workflow(a['workflow_id'],a['expected_revision'],a['patch'])
        return text_result('已更新 workflow 上下文',data)
    if name == 'codex_run_batch':
        tasks=[dict(t,workflow_id=t.get('workflow_id') or a.get('workflow_id')) for t in a['tasks']]
        batch=jobs.submit_batch(tasks,a.get('max_parallel'))
        detail='\n'.join(f"- {t['id']} · {t['title']} · {t['status']}" for t in batch['tasks'])
        return text_result(f"批次 {batch['batch_id']} · {len(batch['tasks'])} 项 · 最大并发 {batch['max_parallel']}\n{detail}",batch)
    if name == 'codex_review':
        return task_result(jobs.submit(a, mode='review'), brief=True)
    if name == 'codex_task_status':
        row = jobs.read(a['task_id'])
        if row.get('mode') == 'review':
            row['review_result'] = review_result(row)
            result = task_result(row)
            label = {'no_diff':'没有差异','no_findings':'没有发现','findings':'有审查发现','review_failed':'审查失败','unparsed':'未解析，保留原文'}
            state = row['review_result']['outcome']
            result['content'][0]['text'] = f"审查结果：{label.get(state, state)}\n" + result['content'][0]['text']
            return result
        return task_result(row)
    if name == 'codex_batch_status':
        summary = batch_status(jobs, a['batch_id'], a.get('include_results') is True)
        labels = {'queued':'排队','running':'运行','cancelling':'正在取消','done':'完成','failed':'失败','cancelled':'已取消','blocked':'受阻','interrupted':'中断'}
        counts = ' · '.join(f'{labels.get(k, k)} {v}' for k, v in summary['counts'].items())
        detail = '\n'.join(f"- {t['id']} · {t['title']} · {labels.get(t['status'],t['status'])}" for t in summary['tasks'])
        return text_result(f"批次 {summary['batch_id']} · {counts}\n{detail}", summary)
    if name in ('app_diagnose','codex_diagnose'):
        data = diagnostic(jobs, a.get('cwd'))
        return text_result(json.dumps(data, ensure_ascii=False, indent=2), data)
    if name in ('app_cleanup','codex_cleanup_preview'):
        data = cleanup(jobs, a['task_id'], a.get('confirmation') if name == 'app_cleanup' else None)
        # Only the panel receives the confirmation token.
        if name == 'codex_cleanup_preview':
            data.pop('confirmation', None)
        return text_result(json.dumps(data, ensure_ascii=False, indent=2), data)
    if name == 'codex_retry_task':
        return task_result(jobs.retry(a['task_id']), brief=True)
    if name in ('codex_cancel_task',):
        return task_result(jobs.cancel(a['task_id']))
    if name == 'codex_history':
        return text_result('打开 Codex 会话历史。', {'select': a.get('session_id'), 'query': a.get('query')})
    if name == 'app_session_activity':
        sid = a['session_id']
        if sid not in jobs.delegated_session_ids():
            return text_result('该 Codex 会话不属于 Antigravity 委派任务。', error=True)
        return text_result('activity', session_activity(sid))
    if name in ('codex_read_session', 'app_get_session'):
        sid = a['session_id']
        if name == 'app_get_session' and sid not in jobs.delegated_session_ids():
            return text_result('该 Codex 会话不属于 Antigravity 委派任务。', error=True)
        data = get_session(sid) if exact_session_path(sid) else None
        if not data:
            return text_result('找不到该会话。', error=True)
        return text_result(transcript_text(data)) if name == 'codex_read_session' else text_result('ok', data)
    if name == 'app_save_global_preferences':
        return text_result('已保存全局偏好', jobs.save_global_preferences(a.get('model'), a.get('effort'), a.get('max_parallel'), a.get('context_limit')))
    if name in ('codex_list_models', 'app_models'):
        m = jobs.model_info(a.get('cwd'))
        txt = f"Codex 子代理默认设置: {m['effective']['model']} · {m['effective']['effort']} · 同时最多 {m['global_preference'].get('max_parallel',4)} 项\n" + '\n'.join(
            f"- {x['slug']} · {x['name']} · {','.join(x['efforts'])}" for x in m['models'])
        return text_result(txt, m)
    if name == 'app_list_sessions':
        return text_result('Codex delegated sessions', {**list_delegated_sessions(a.get('query'),a.get('offset',0),a.get('limit',20),a.get('status_filter','all')), 'batches': batch_notices(jobs)})
    raise ValueError('unknown tool ' + name)


def read_html():
    with open(HTML_PATH, encoding="utf-8") as fh:
        return fh.read()


def handle(msg):
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}, "resources": {}},
                      "serverInfo": {"name": "codex-agent", "version": "0.7.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = call_tool(params["name"], params.get("arguments") or {})
        elif method == "resources/list":
            result = {"resources": [{"uri": APP_URI, "name": "Codex history", "mimeType": "text/html;profile=mcp-app"}]}
        elif method == "resources/read":
            result = {"contents": [{"uri": APP_URI, "mimeType": "text/html;profile=mcp-app",
                                    "text": read_html(), "_meta": {"ui": {"prefersBorder": False}}}]}
        elif mid is None:
            return
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})
            return
        if mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "result": result})
    except Exception as e:  # noqa
        if mid is not None:
            if method == "tools/call":
                send({"jsonrpc": "2.0", "id": mid, "result": text_result(f"error: {e}", error=True)})
            else:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": str(e)}})


def main():
    worker_id = os.environ.pop('CODEX_AGENT_WORKER_ID', None)
    if worker_id:
        jobs.worker(worker_id)
        return
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("method") == "tools/call":
            threading.Thread(target=handle, args=(msg,), daemon=True).start()
        else:
            handle(msg)


def stop_on_signal(signum, frame):
    raise SystemExit(0)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, stop_on_signal)
    try:
        main()
    finally:
        jobs.close()
