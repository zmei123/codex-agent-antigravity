import os
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
from job_manager import Jobs, TaskError
from operations import batch_notices

_SERVER_TEMP = tempfile.TemporaryDirectory()
os.environ['CODEX_AGENT_DATA'] = _SERVER_TEMP.name
import codex_server


class PluginFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        worker = self.data / 'noop-worker.py'
        worker.write_text('# isolated no-op worker\n')
        self.launch_patch = patch('job_manager.subprocess.Popen')
        self.launch_patch.start()
        self.jobs = Jobs(
            self.data,
            lambda: {'models': [{'slug': 'test-model', 'efforts': ['low', 'medium']}],
                     'default': 'test-model', 'effort': 'low'},
            lambda: 'codex', lambda _sid: None, lambda *_: {},
            worker_entry=str(worker),
            parent_context=lambda: {'id': 'origin-A', 'title': 'Source conversation'})

    def tearDown(self):
        self.launch_patch.stop()
        self.temp.cleanup()

    def create_task(self, title='Example task', batch_id=None):
        row = self.jobs._prepare({'prompt': 'Read-only task', 'title': title}, batch_id=batch_id)
        if batch_id:
            row['batch_limit'] = 2
        return self.jobs._insert_and_launch([row])[0]

    def test_retry_is_explicit_and_only_for_retryable_terminal_tasks(self):
        original = self.create_task()
        self.jobs.update(original['id'], status='failed', finished=time.time(), error='Codex timeout')
        retried = self.jobs.retry(original['id'])
        self.assertNotEqual(retried['id'], original['id'])
        self.assertEqual(retried['retry_of'], original['id'])
        self.assertEqual(retried['status'], 'queued')
        self.assertEqual(retried['parent_conversation'], 'origin-A')
        with self.assertRaises(TaskError):
            self.jobs.retry(retried['id'])

    def test_task_for_session_returns_failure_context_and_category(self):
        task = self.create_task()
        with self.jobs.db() as conn:
            conn.execute("UPDATE tasks SET session_id=?,status='failed',error=?,finished=? WHERE id=?",
                         ('session-1', 'Codex execution timeout', time.time(), task['id']))
        info = self.jobs.task_for_session('session-1')
        self.assertEqual(info['id'], task['id'])
        self.assertEqual(self.jobs.failure_category(info['status'], info['error']), '执行超时')

    def test_batch_notice_contains_titles_status_and_bounded_summary(self):
        batch_id = 'b' * 32
        rows = [self.jobs._prepare({'prompt': 'first', 'title': 'First'}, batch_id=batch_id),
                self.jobs._prepare({'prompt': 'second', 'title': 'Second'}, batch_id=batch_id)]
        self.jobs._insert_and_launch(rows)
        with self.jobs.db() as conn:
            conn.execute("UPDATE tasks SET status='done',progress='完成',final=?,finished=? WHERE id=?",
                         ('All checks pass', time.time(), rows[0]['id']))
            conn.execute("UPDATE tasks SET status='failed',progress='失败',error=?,finished=? WHERE id=?",
                         ('API key rejected', time.time(), rows[1]['id']))
        notices = batch_notices(self.jobs)
        notice = next(item for item in notices if item['batch_id'] == batch_id)
        self.assertTrue(notice['terminal'])
        self.assertEqual([t['title'] for t in notice['tasks']], ['First', 'Second'])
        self.assertEqual(notice['tasks'][0]['summary'], 'All checks pass')
        self.assertEqual(notice['tasks'][1]['failure_category'], '登录或认证失败')

    def test_failure_category_distinguishes_worker_permission_and_timeout(self):
        self.assertEqual(self.jobs.failure_category('interrupted', 'worker exit'), '后台 worker 异常退出')
        self.assertEqual(self.jobs.failure_category('failed', 'permission denied'), '权限或沙箱限制')
        self.assertEqual(self.jobs.failure_category('failed', '超时'), '执行超时')

    def test_existing_database_migrates_retry_of_column(self):
        legacy = self.data / 'legacy'
        legacy.mkdir()
        conn = sqlite3.connect(legacy / 'tasks.sqlite3')
        conn.executescript('''
          CREATE TABLE global_preferences(id INTEGER PRIMARY KEY CHECK(id=1), model TEXT, effort TEXT);
          CREATE TABLE tasks(id TEXT PRIMARY KEY,batch_id TEXT,title TEXT,project TEXT,cwd TEXT,source TEXT,status TEXT,
            progress TEXT,created REAL,started REAL,finished REAL,heartbeat REAL,session_id TEXT,source_session_id TEXT,
            forked_from TEXT,parent_conversation TEXT,parent_title TEXT,model TEXT,effort TEXT,actual_model TEXT,
            actual_effort TEXT,sandbox TEXT,mode TEXT NOT NULL DEFAULT 'exec',review_base TEXT,worker_pid INTEGER,
            batch_limit INTEGER,final TEXT,error TEXT,prompt TEXT,timeout INTEGER);
        ''')
        conn.close()
        migrator = Jobs(legacy, lambda: {}, lambda: None, lambda _sid: None, lambda *_: {})
        with migrator.db() as conn:
            cols = {row['name'] for row in conn.execute('PRAGMA table_info(tasks)')}
            pref_cols = {row['name'] for row in conn.execute('PRAGMA table_info(global_preferences)')}
            indexes = {row['name'] for row in conn.execute('PRAGMA index_list(tasks)')}
        self.assertIn('retry_of', cols)
        self.assertIn('max_parallel', pref_cols)
        self.assertIn('idx_tasks_session_id', indexes)
        self.assertIn('idx_tasks_batch_id_created', indexes)

    def test_error_detail_redacts_secrets(self):
        detail = self.jobs.safe_error_detail('API_KEY=secret-value authorization: Bearer token-value')
        self.assertNotIn('secret-value', detail)
        self.assertNotIn('token-value', detail)


class SidebarStaticTests(unittest.TestCase):
    def test_sidebar_has_pagination_collapse_status_and_no_composer(self):
        html = (ROOT / 'app' / 'history.html').read_text()
        self.assertNotIn('<textarea', html)
        self.assertNotIn('sendMsg', html)
        self.assertNotIn('app_send', html)
        self.assertNotIn('id="loadMore"', html)
        self.assertIn('id="pullHint"', html)
        self.assertIn('松开加载下一批', html)
        self.assertIn('PULL_TO_LOAD_THRESHOLD=72', html)
        self.assertIn('SESSION_PAGE_SIZE = 20, MAX_VISIBLE_SESSIONS = 100', html)
        self.assertIn('#pullHint', html)
        self.assertIn("addEventListener('touchmove'", html)
        self.assertIn("addEventListener('wheel'", html)
        self.assertIn('<details class="history-group-wrap"', html)
        self.assertIn('taskFailureCategory', html)
        self.assertIn('codex_retry_task', html)
        self.assertIn('batch-items', html)
        tool_names={tool['name'] for tool in codex_server.TOOLS}
        self.assertIn('codex_retry_task', tool_names)
        self.assertNotIn('app_send', tool_names)


class SessionIndexTests(unittest.TestCase):
    def test_locate_many_scans_session_inventory_once(self):
        ids={'session-a','session-b'}
        files=[('/fake/session-a.jsonl',False),('/fake/session-b.jsonl',True),('/fake/unrelated.jsonl',False)]
        with patch.object(codex_server,'session_files',return_value=files) as scan, \
             patch.object(codex_server,'parse_session') as parse:
            found=codex_server.locate_many(ids)
        scan.assert_called_once_with()
        parse.assert_not_called()
        self.assertEqual(found['session-a'],files[0])
        self.assertEqual(found['session-b'],files[1])


class SessionPaginationTests(unittest.TestCase):
    def test_search_and_pagination_include_origin_task_status(self):
        ids={f'session-{i}' for i in range(3)}
        fake_jobs=Mock()
        fake_jobs.delegated_session_ids.return_value=ids
        fake_jobs.delegated_origin.side_effect=lambda sid:{'id':'conv-1','title':'Conversation A',
            'task_title':'Review '+sid,'task_id':'task-'+sid}
        fake_jobs.task_for_session.side_effect=lambda sid:{'id':'task-'+sid,'title':'Review '+sid,
            'status':'failed' if sid=='session-1' else 'done','progress':'complete','error':'timeout' if sid=='session-1' else None,
            'finished':10,'batch_id':'batch-1','retry_of':None}
        fake_jobs.failure_category.side_effect=Jobs.failure_category
        loc={sid:(f'/fake/{sid}.jsonl',False) for sid in ids}
        def summarize(path,arch,names):
            sid=Path(path).stem
            return {'id':sid,'title':'Codex '+sid,'cwd':'/project','origin':'codex','model':'m','turns':1,'updated':int(sid[-1]),'status':'done'}
        with patch.object(codex_server,'jobs',fake_jobs), patch.object(codex_server,'locate_many',return_value=loc), \
             patch.object(codex_server,'thread_names',return_value={}), patch.object(codex_server,'summarize',side_effect=summarize), \
             patch.object(codex_server.os,'stat',side_effect=lambda path:SimpleNamespace(st_mtime=int(Path(path).stem[-1]))):
            page=codex_server.list_delegated_sessions('Conversation A',offset=1,limit=1)
        self.assertEqual(page['total'],3)
        self.assertEqual(len(page['sessions']),1)
        self.assertEqual(page['sessions'][0]['parentConversationTitle'],'Conversation A')
        self.assertIn(page['sessions'][0]['taskStatus'],('done','failed'))
        self.assertEqual(page['next_offset'],2)


class SessionPageEfficiencyTests(unittest.TestCase):
    def test_unfiltered_page_only_parses_requested_transcripts(self):
        ids={f'session-{i}' for i in range(5)}
        fake_jobs=Mock()
        fake_jobs.delegated_session_ids.return_value=ids
        fake_jobs.delegated_origin.side_effect=lambda sid:{'id':'conv','title':'Origin','task_title':'Task','task_id':'t'}
        fake_jobs.task_for_session.side_effect=lambda sid:{'id':'t-'+sid,'status':'done','progress':'done','error':None,
            'finished':1,'batch_id':None,'retry_of':None}
        fake_jobs.failure_category.side_effect=Jobs.failure_category
        locations={sid:(f'/fake/{sid}.jsonl',False) for sid in ids}
        def summarize(path,arch,names):
            sid=Path(path).stem
            return {'id':sid,'title':sid,'cwd':'/p','origin':'codex','model':'m','turns':1,'updated':int(sid[-1]),'status':'done'}
        with patch.object(codex_server,'jobs',fake_jobs), patch.object(codex_server,'locate_many',return_value=locations), \
             patch.object(codex_server,'thread_names',return_value={}), patch.object(codex_server,'summarize',side_effect=summarize) as parse, \
             patch.object(codex_server.os,'stat',side_effect=lambda path:SimpleNamespace(st_mtime=int(Path(path).stem[-1]))):
            page=codex_server.list_delegated_sessions(offset=2,limit=1)
        self.assertEqual(page['total'],5)
        self.assertEqual(len(page['sessions']),1)
        self.assertEqual(parse.call_count,1)
        self.assertEqual(page['next_offset'],3)


class AllHistorySearchTests(unittest.TestCase):
    def test_search_matches_records_beyond_first_scroll_page(self):
        ids={f'session-{i:02d}' for i in range(25)}
        fake_jobs=Mock()
        fake_jobs.delegated_session_ids.return_value=ids
        fake_jobs.delegated_origin.side_effect=lambda sid:{'id':'origin','title':'Conversation','task_title':'Task','task_id':'task'}
        fake_jobs.task_for_session.side_effect=lambda sid:{'id':'task-'+sid,'status':'done','progress':'done','error':None,
            'finished':1,'batch_id':None,'retry_of':None}
        fake_jobs.failure_category.side_effect=Jobs.failure_category
        locations={sid:(f'/fake/{sid}.jsonl',False) for sid in ids}
        def summarize(path,arch,names):
            sid=Path(path).stem
            return {'id':sid,'title':'older needle' if sid=='session-24' else sid,'cwd':'/p','origin':'codex',
                    'model':'m','turns':1,'updated':int(sid[-2:]),'status':'done'}
        with patch.object(codex_server,'jobs',fake_jobs), patch.object(codex_server,'locate_many',return_value=locations), \
             patch.object(codex_server,'thread_names',return_value={}), patch.object(codex_server,'summarize',side_effect=summarize), \
             patch.object(codex_server.os,'stat',side_effect=lambda path:SimpleNamespace(st_mtime=int(Path(path).stem[-2:]))):
            result=codex_server.list_delegated_sessions('needle',offset=0,limit=20)
        self.assertEqual(result['total'],1)
        self.assertEqual(result['sessions'][0]['id'],'session-24')
