"""Read-only status/diagnostics and explicit cleanup of plugin-owned files."""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

from job_manager import TaskError, git

ID = re.compile(r'[0-9a-f]{32}\Z')
ACTIVE_STATES = ('queued', 'running', 'cancelling')
STATUS_KEYS = ('queued', 'running', 'cancelling', 'done', 'failed', 'cancelled', 'blocked', 'interrupted')


def batch_summary(rows):
    counts = {key: 0 for key in STATUS_KEYS}
    for row in rows:
        state = row['status']
        counts[state] = counts.get(state, 0) + 1
    terminal = not any(row['status'] in ACTIVE_STATES for row in rows)
    finished_at = max((r['finished'] or 0) for r in rows) if terminal else None
    return {'batch_id': rows[0]['batch_id'], 'total': len(rows), 'counts': counts, 'terminal': terminal,
            'finished_at': finished_at,
            'status': ('done' if counts['done'] == len(rows) else 'finished_with_issues') if terminal else
                      ('running' if counts['running'] or counts['cancelling'] else 'queued')}


def batch_status(jobs, batch_id, include_results=False):
    if not isinstance(batch_id, str) or not ID.fullmatch(batch_id):
        raise TaskError('请提供完整批次 ID。')
    with jobs.db() as conn:
        relaunch = jobs.reconcile(conn)
        rows = conn.execute('SELECT * FROM tasks WHERE batch_id=? ORDER BY created,id', (batch_id,)).fetchall()
    jobs._relaunch_pending(relaunch)
    if not rows:
        raise TaskError('找不到该批次。')
    tasks = []
    for row in rows:
        task = {k: row[k] for k in ('id', 'title', 'status', 'progress', 'session_id', 'error')}
        task.update({k:row[k] for k in ('workflow_id','logical_task_id') if k in row.keys()})
        raw_result=row['result_json'] if 'result_json' in row.keys() else None
        try: structured=json.loads(raw_result) if raw_result else None
        except (ValueError,TypeError): structured=None
        unresolved=(structured or {}).get('unresolved') or []
        if unresolved:
            task['unresolved']=unresolved
        if include_results:
            task['structured_result']=structured
            task['final'] = (row['final'] or '')[:6000] or None
            task['result_truncated'] = len(row['final'] or '') > 6000
        tasks.append(task)
    return {**batch_summary(rows), 'tasks': tasks}


def batch_notices(jobs):
    # Include ongoing batches and recent finished ones so a short batch is not missed between polls.
    with jobs.db() as conn:
        relaunch = jobs.reconcile(conn)
        rows = conn.execute('''SELECT batch_id,id,title,status,finished,progress,final,error,result_json FROM tasks WHERE batch_id IN (
            SELECT batch_id FROM tasks WHERE batch_id IS NOT NULL
              AND (status IN ('queued','running','cancelling') OR finished>=?)
            GROUP BY batch_id ORDER BY MAX(created) DESC LIMIT 30)
            ORDER BY created,id''', (time.time() - 600,)).fetchall()
    jobs._relaunch_pending(relaunch)
    groups = {}
    for row in rows:
        groups.setdefault(row['batch_id'], []).append(row)
    summaries=[]
    for batch_id, group in groups.items():
        summary=batch_summary(group)
        summary['tasks']=[]
        for r in group:
            try: structured=json.loads(r['result_json']) if r['result_json'] else None
            except (ValueError,TypeError): structured=None
            summary['tasks'].append({'id':r['id'],'title':r['title'],'status':r['status'],
                'failure_category':jobs.failure_category(r['status'],r['error']),
                'summary':((structured or {}).get('conclusion') or r['error'] or r['final'] or r['progress'] or '')[:280],
                'result':structured})
        summaries.append(summary)
    return summaries


def review_result(row):
    state = row.get('status')
    raw = row.get('final') or ''
    result = {'outcome': state, 'findings': [], 'format': 'none', 'base': row.get('review_base')}
    if state in ('failed', 'blocked', 'interrupted'):
        return {**result, 'outcome': 'review_failed', 'error': row.get('error')}
    if state != 'done':
        return result
    if row.get('progress') == '没有差异':
        return {**result, 'outcome': 'no_diff'}
    text = raw.strip()
    match = re.fullmatch(r'```(?:json)?\s*\n(.*?)\n```', text, re.S | re.I)
    if match:
        text = match[1]
    try:
        report = json.loads(text)
    except (ValueError, TypeError):
        report = None
    if isinstance(report, dict) and isinstance(report.get('findings'), list) and all(isinstance(x, dict) for x in report['findings']):
        for item in report['findings'][:100]:
            location = item.get('code_location') or item.get('location') or {}
            if not isinstance(location, dict):
                location = {}
            lines = location.get('line_range') or {}
            if not isinstance(lines, dict):
                lines = {}
            title = item.get('title')
            title = title if isinstance(title, str) else ''
            priority = item.get('priority')
            tagged = re.search(r'\[P([0-3])\]', title, re.I)
            result['findings'].append({'title': title, 'severity': item.get('severity') or (f'P{priority}' if type(priority) is int and 0 <= priority <= 3 else
                      (f'P{tagged[1]}' if tagged else None)),
                'file': location.get('absolute_file_path') or location.get('file_path') or item.get('file'),
                'start_line': lines.get('start') or item.get('start_line'), 'end_line': lines.get('end') or item.get('end_line'),
                'evidence': item.get('body') or item.get('evidence'), 'confidence': item.get('confidence_score')})
        return {**result, 'format': 'json', 'outcome': 'findings' if report['findings'] else 'no_findings',
                'summary': report.get('overall_explanation') or report.get('summary'),
                'findings_truncated': len(report['findings']) > 100}
    # Codex also emits native review bullets with a severity label and optional location.
    headings = list(re.finditer(r'^\s*[-*]\s+\[(P[0-3])\]\s+([^\n]+)', text, re.M))
    for i, heading in enumerate(headings[:100]):
        name = heading[2].strip()
        loc = re.search(r'\s+[—–-]\s+`?(.+?):(\d+)(?:[–-](\d+))?`?\s*$', name)
        end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        result['findings'].append({'title': name[:loc.start()].strip() if loc else name, 'severity': heading[1],
            'file': loc[1] if loc else None, 'start_line': int(loc[2]) if loc else None,
            'end_line': int(loc[3] or loc[2]) if loc else None, 'evidence': text[heading.end():end].strip()})
    if headings:
        return {**result, 'format': 'review_bullets', 'outcome': 'findings', 'findings_truncated': len(headings) > 100}
    if re.fullmatch(r'(?:no (?:actionable )?(?:findings|issues)(?: found)?\.?|没有发现(?:问题)?[。！]?)', text, re.I):
        return {**result, 'format': 'text', 'outcome': 'no_findings'}
    return {**result, 'format': 'text', 'outcome': 'unparsed' if text else 'review_failed'}


def diagnostic(jobs, cwd=None):
    def probe(argv):
        try:
            proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
            return proc.returncode, proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None, ''
    exe = jobs.find_codex()
    code, version = probe([exe, '--version']) if exe else (None, '')
    review_code, review_help = probe([exe, 'exec', 'review', '--help']) if exe else (None, '')
    login_code, _ = probe([exe, 'login', 'status']) if exe else (None, '')
    try:
        with jobs.db() as conn:
            relaunch = jobs.reconcile(conn)
            db_ok = conn.execute('PRAGMA quick_check(1)').fetchone()[0] == 'ok'
            counts = {r['status']: r['n'] for r in conn.execute('SELECT status, count(*) n FROM tasks GROUP BY status')}
        jobs._relaunch_pending(relaunch)
    except (OSError, sqlite3.Error):
        db_ok, counts, limit = False, {}, None
    else:
        limit = jobs.settings()['max_parallel']
    directory = Path(cwd).expanduser() if cwd else None
    return {'cli': {'available': code == 0, 'version': version.splitlines()[0][:120] if code == 0 and version else None,
                    'login_check': 'reported_logged_in' if login_code == 0 else 'unconfirmed',
                    'review_flags_detected': review_code == 0 and all(flag in review_help for flag in ('--base', '--uncommitted', '--json'))},
            'permissions': {'default': 'read-only', 'write_requires_explicit_authorization_and_worktree': True,
                            'project_readable': os.access(directory, os.R_OK | os.X_OK) if directory else None,
                            'plugin_data_writable': os.access(jobs.data, os.W_OK | os.X_OK)},
            'queue': {'database_ok': db_ok, 'counts': counts, 'max_parallel': limit, 'capacity': 20},
            'note': 'Local checks only; no model request or sandbox escalation was performed.'}


TEMP_FILES = {'input', 'events', 'stderr', 'final.txt'}


def clean_plan(jobs, conn, row):
    task_id = row['id']
    result = {'task_id': task_id, 'candidates': [], 'protected': []}
    candidates, protected = result['candidates'], result['protected']
    if row['status'] not in ('done', 'failed', 'cancelled'):
        protected.append('仅可清理已完成、失败或已取消的任务；活动或异常中断任务不会被清理。')
        return result
    root = jobs.data.resolve()
    for path in root.glob(f'run-{task_id}-*'):
        if path.is_symlink() or not path.is_dir():
            protected.append(f'{path.name}：不是可信的临时目录。')
            continue
        files = sorted(path.iterdir())
        if any(f.name not in TEMP_FILES or not f.is_file() or f.is_symlink() for f in files):
            protected.append(f'{path.name}：包含未知内容，已保留。')
            continue
        candidates.append({'kind': 'temporary', 'path': str(path), 'directory_inode': path.stat().st_ino,
                           'files': [[f.name, f.stat().st_ino, f.stat().st_mtime_ns, f.stat().st_size] for f in files]})
    expected = root / 'worktrees' / task_id
    if row['sandbox'] != 'workspace-write' or not expected.exists():
        return result
    try:
        repo = Path(row['project']).resolve(strict=True)
        if expected.parent.is_symlink() or expected.is_symlink() or not expected.is_dir() or Path(row['cwd']).resolve() != expected:
            raise TaskError('任务工作树的路径不匹配。')
        # Refuse while another task is using this directory or continuing this session.
        active = conn.execute("SELECT cwd,source_session_id FROM tasks WHERE status IN ('queued','running','cancelling')").fetchall()
        if any((r['cwd'] and Path(r['cwd']).resolve().is_relative_to(expected)) or
               (row['session_id'] and r['source_session_id'] == row['session_id']) for r in active):
            raise TaskError('另有任务在使用该工作树或续接该会话。')
        registered = git(repo, 'worktree', 'list', '--porcelain', '-z').split('\0')
        if f'worktree {expected}' not in registered:
            raise TaskError('Git 未确认这是原仓库注册的工作树。')
        if git(expected, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored'):
            raise TaskError('存在未提交、未跟踪或忽略的文件。')
        head = git(expected, 'rev-parse', 'HEAD')
        branches = git(repo, 'for-each-ref', '--contains', head, '--format=%(refname)', 'refs/heads')
        if not branches:
            raise TaskError('该提交未被原仓库的本地分支包含。')
        candidates.append({'kind': 'worktree', 'path': str(expected), 'project': str(repo), 'head': head})
    except (OSError, TypeError, RuntimeError, subprocess.SubprocessError, TaskError) as exc:
        protected.append(f'工作树已保留：{exc}' if isinstance(exc, TaskError) else '无法验证工作树状态；已保留。')
    return result


def cleanup(jobs, task_id, confirmation=None):
    if not isinstance(task_id, str) or not ID.fullmatch(task_id):
        raise TaskError('请提供完整任务 ID。')
    with jobs.db() as conn:
        if confirmation is not None:
            conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if row is None:
            raise TaskError('找不到该任务。')
        plan = clean_plan(jobs, conn, row)
        token = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        if confirmation is None:
            return {**plan, 'confirmation': token if plan['candidates'] else None}
        if token != confirmation or not plan['candidates']:
            raise TaskError('清理预览已过期或没有安全候选项，请重新预览。')
        removed, skipped = [], []
        for candidate in plan['candidates']:
            path = Path(candidate['path'])
            try:
                if candidate['kind'] == 'worktree':
                    # Git itself re-checks cleanliness; no force and no branch deletion.
                    git(candidate['project'], 'worktree', 'remove', '--', str(path))
                else:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    fd = os.open(path, flags)
                    try:
                        if os.fstat(fd).st_ino != candidate['directory_inode'] or set(os.listdir(fd)) != {x[0] for x in candidate['files']}:
                            raise ValueError('Temporary directory changed')
                        for name, inode, mtime, size in candidate['files']:
                            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                            if (st.st_ino, st.st_mtime_ns, st.st_size) != (inode, mtime, size):
                                raise ValueError('Temporary file changed')
                        for name, *_ in candidate['files']:
                            os.unlink(name, dir_fd=fd)
                    finally:
                        os.close(fd)
                    if path.lstat().st_ino == candidate['directory_inode']:
                        path.rmdir()
                    else:
                        raise ValueError('Temporary directory changed')
                removed.append(str(path))
            except (OSError, ValueError, subprocess.SubprocessError):
                skipped.append(str(path))
        return {'task_id': task_id, 'removed': removed, 'skipped': skipped, 'protected': plan['protected']}
