import json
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
        self.project = self.data / 'project'
        self.project.mkdir()
        (self.project / 'AGENTS.md').write_text('Use pytest style; do not edit generated files.\n')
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

    def test_budget_only_preference_update_preserves_model_and_effort(self):
        self.jobs.save_global_preferences('test-model','low',4,256000)
        saved=self.jobs.save_global_preferences(context_limit=512000)
        self.assertEqual(saved['global_preference']['model'],'test-model')
        self.assertEqual(saved['global_preference']['effort'],'low')
        self.assertEqual(saved['global_preference']['context_limit'],512000)
        with self.assertRaises(TaskError): self.jobs.save_global_preferences(context_limit=40000)

    def test_budget_update_preserves_stale_model_and_explicit_empty_clears_defaults(self):
        self.jobs.save_global_preferences('test-model','low',4,256000)
        with patch.object(self.jobs, 'catalog', return_value={'models': [], 'default': None, 'effort': None}):
            saved = self.jobs.save_global_preferences(context_limit=1000000)['global_preference']
        self.assertEqual(saved, {'model':'test-model','effort':'low','max_parallel':4,'context_limit':1000000})
        saved = self.jobs.save_global_preferences(model='', effort='')['global_preference']
        self.assertEqual(saved, {'model':None,'effort':None,'max_parallel':4,'context_limit':1000000})

    def test_failure_category_distinguishes_worker_permission_and_timeout(self):
        self.assertEqual(self.jobs.failure_category('interrupted', 'worker exit'), '后台 worker 异常退出')
        self.assertEqual(self.jobs.failure_category('failed', 'permission denied'), '权限或沙箱限制')
        self.assertEqual(self.jobs.failure_category('failed', '超时'), '执行超时')

    def test_existing_database_migrates_retry_of_column(self):
        legacy = self.data / 'legacy'
        legacy.mkdir()
        conn = sqlite3.connect(legacy / 'tasks.sqlite3')
        conn.executescript('''
          CREATE TABLE global_preferences(id INTEGER PRIMARY KEY CHECK(id=1), model TEXT, effort TEXT, max_parallel INTEGER DEFAULT 4, context_limit INTEGER DEFAULT 12000);
          INSERT INTO global_preferences(id,model,effort,max_parallel,context_limit) VALUES (1,'m','high',4,12000);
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
            pref_row = dict(conn.execute('SELECT * FROM global_preferences WHERE id=1').fetchone())
            tables = {row['name'] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn('retry_of', cols)
        self.assertIn('max_parallel', pref_cols)
        self.assertIn('context_limit', pref_cols)
        self.assertEqual(pref_row['model'],'m')
        self.assertEqual(pref_row['effort'],'high')
        self.assertEqual(pref_row['context_limit'],256000)
        self.assertIn('workflows', tables)
        self.assertIn('idx_tasks_session_id', indexes)
        self.assertIn('idx_tasks_batch_id_created', indexes)
        self.assertIn('workflow_id', cols)
        self.assertIn('context_json', cols)
        self.assertIn('result_json', cols)
        with migrator.db() as migrated: migrated.execute('SELECT * FROM workflows')

    def test_error_detail_redacts_secrets(self):
        detail = self.jobs.safe_error_detail('API_KEY=secret-value authorization: Bearer token-value')
        self.assertNotIn('secret-value', detail)
        self.assertNotIn('token-value', detail)
        self.assertNotIn('password-value', Jobs._clean_context_text('{\"API_KEY\":\"secret-value\",\"password\":\"password-value\"}'))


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
        self.assertIn('id="contextLimit"', html)
        self.assertIn('id="globalPrefs"', html)
        self.assertIn('id="prefsSummaryBadge"', html)
        self.assertIn('id="globalModel"',html)
        self.assertIn('id="globalEffort"',html)
        self.assertIn("renderGlobalPreferences(r.structuredContent)",html)
        self.assertIn("$('globalModel').disabled = $('globalEffort').disabled = busy || !globalCfg?.models?.length",html)
        self.assertIn('跟随 Codex 本机默认',html)
        for tier in ('128K 字符','256K 字符','512K 字符','1M 字符'):
            self.assertIn(tier,html)
        tool_by_name={tool['name']:tool for tool in codex_server.TOOLS}
        tool_names=set(tool_by_name)
        self.assertIn('codex_retry_task', tool_names)
        self.assertTrue({'codex_workflow_create','codex_workflow_read','codex_workflow_update'} <= tool_names)
        self.assertEqual(tool_by_name['app_save_global_preferences']['inputSchema']['properties']['context_limit']['enum'],[128000,256000,512000,1000000])
        self.assertEqual(tool_by_name['app_list_sessions']['inputSchema']['properties']['status_filter']['enum'],['all','active','done','issue'])
        self.assertIn('workflow_id', tool_by_name['codex_run_batch']['inputSchema']['properties'])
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



class WorkflowContextTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.data=Path(self.temp.name)
        self.project=self.data/'repo'; self.project.mkdir()
        (self.project/'AGENTS.md').write_text('Project rule: preserve public API.\n')
        self.jobs=Jobs(self.data,
            lambda:{'models':[{'slug':'m','efforts':['low','medium']}],'default':'m','effort':'low'},
            lambda:'codex',lambda sid:str(self.project),lambda *_:{},worker_entry=None,
            parent_context=lambda:{'id':'conversation-1','title':'Parent'})

    def tearDown(self):
        self.temp.cleanup()

    def insert_rows(self,rows):
        with patch('job_manager.threading.Thread'):
            return self.jobs._insert_and_launch(rows)

    def test_workflow_revisioned_updates_and_conflicting_decisions(self):
        created=self.jobs.create_workflow({'goal':'Refactor service','acceptance_criteria':['Tests pass'],
            'constraints':['Keep API stable'],'decisions':[{'topic':'cache','text':'Use memory cache'}],
            'confirmed_facts':[{'topic':'database','text':'SQLite is the current store'}]})
        updated=self.jobs.update_workflow(created['workflow_id'],1,{'confirmed_facts_add':[{'topic':'database','text':'Store uses PostgreSQL'}],
            'decisions_add':[{'topic':'cache','text':'Use Redis'}],
            'subtasks_upsert':[{'logical_task_id':'review','title':'Review API','scope':'Inspect endpoints'}]})
        self.assertEqual(updated['revision'],2)
        decisions=updated['state']['decisions']
        self.assertEqual([d['status'] for d in decisions],['needs_verification','needs_verification'])
        self.assertEqual([f['status'] for f in updated['state']['confirmed_facts']],['needs_verification','needs_verification'])
        self.assertEqual(updated['state']['subtasks']['review']['status'],'pending')
        with self.assertRaisesRegex(TaskError,'版本冲突'):
            self.jobs.update_workflow(created['workflow_id'],1,{'next_actions':['stale writer']})
        self.assertEqual(self.jobs.read_workflow(created['workflow_id'])['revision'],2)

    def test_persisted_task_prompt_redacts_embedded_credentials(self):
        row=self.jobs._prepare({'prompt':'Review code API_KEY=secret-value password="hidden-value"'})
        self.assertNotIn('secret-value',row['prompt'])
        self.assertNotIn('hidden-value',row['prompt'])

    def test_context_package_is_task_specific_sanitized_and_bounded(self):
        wf=self.jobs.create_workflow({'goal':'Ship checkout','constraints':['No production writes'],
            'project_instructions':['Prefer small diffs'],'confirmed_facts':['API is versioned']})
        spec={'title':'Review payment adapter','prompt':'Inspect capture retries',
              'workflow_id':wf['workflow_id'],'logical_task_id':'payment-review','cwd':str(self.project),
              'context':{'scope':'Only payments module','relevant_files':['payments.py'],
                         'constraints':['Never contact production'],'incremental_update':'API_KEY=secret-value'}}
        row=self.jobs._prepare(spec)
        package=__import__('json').loads(row['context_json'])
        self.assertEqual(row['workflow_id'],wf['workflow_id'])
        self.assertEqual(row['logical_task_id'],'payment-review')
        self.assertIn('Project rule: preserve public API.',package['project_instructions'])
        self.assertIn('Only payments module',package['scope'])
        self.assertNotIn('secret-value',row['context_json'])
        self.assertNotIn('Parent conversation full transcript',row['context_json'])
        self.assertLessEqual(len(row['context_json']),self.jobs.settings()['context_limit'])

    def test_same_logical_task_resumes_but_unrelated_task_does_not(self):
        wf=self.jobs.create_workflow({'goal':'Inspect storage'})
        self.jobs.resolve_session=lambda sid:str(self.project)
        first=self.jobs._prepare({'prompt':'Inspect database','title':'Storage review','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'storage'})
        first['session_id']='11111111-1111-4111-8111-111111111111'
        first['status']='done'; first['result_json']=__import__('json').dumps({'conclusion':'Found index gap','unresolved':['Check migration']})
        self.insert_rows([first])
        with self.jobs.db() as conn:
            conn.execute("UPDATE tasks SET session_id=?,status='done',result_json=? WHERE id=?",
                (first['session_id'],first['result_json'],first['id']))
        follow=self.jobs._prepare({'prompt':'Continue index review','title':'Storage continuation','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'storage'})
        self.assertEqual(follow['source_session_id'],first['session_id'])
        package=__import__('json').loads(follow['context_json'])
        self.assertIn('Found index gap',package['continuation_summary'])
        self.assertIn('Check migration',package['continuation_summary'])
        unrelated=self.jobs._prepare({'prompt':'Review UI','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'ui'})
        self.assertIsNone(unrelated['source_session_id'])

    def test_large_session_switches_to_fresh_session_with_saved_summary(self):
        wf=self.jobs.create_workflow({'goal':'Continue audit'})
        self.jobs.session_metrics=lambda _sid:{'turns':90,'tokens':100}
        first=self.jobs._prepare({'prompt':'Audit module','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'audit'})
        first.update(session_id='66666666-6666-4666-8666-666666666666',status='done',
            result_json='{"conclusion":"Verified parser boundary","evidence":["parser.py:9"],"unresolved":["check Unicode"],"next_steps":["add test"]}')
        self.insert_rows([first])
        with self.jobs.db() as conn:
            conn.execute("UPDATE tasks SET session_id=?,status='done',result_json=? WHERE id=?",
                (first['session_id'],first['result_json'],first['id']))
        next_task=self.jobs._prepare({'prompt':'Continue audit','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'audit'})
        self.assertIsNone(next_task['source_session_id'])
        context=__import__('json').loads(next_task['context_json'])
        self.assertIn('Verified parser boundary',context['continuation_summary'])
        self.assertIn('check Unicode',context['continuation_summary'])

    def test_failed_resume_keeps_source_session_for_next_attempt(self):
        wf=self.jobs.create_workflow({'goal':'Resume existing analysis'})
        original='88888888-8888-4888-8888-888888888888'
        failed=self.jobs._prepare({'prompt':'Continue','cwd':str(self.project),'workflow_id':wf['workflow_id'],
            'logical_task_id':'resume-test'})
        failed.update(source_session_id=original,status='failed',error='Not inside a trusted directory',finished=time.time())
        self.insert_rows([failed])
        follow=self.jobs._prepare({'prompt':'Continue after startup fix','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'resume-test'})
        self.assertEqual(follow['source_session_id'],original)

    def test_missing_session_falls_back_to_new_session(self):
        wf=self.jobs.create_workflow({'goal':'Review APIs'})
        first=self.jobs._prepare({'prompt':'Review route','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'api'})
        first.update(session_id='22222222-2222-4222-8222-222222222222',status='done',
            result_json='{"conclusion":"Summary"}')
        self.insert_rows([first])
        with self.jobs.db() as conn:
            conn.execute("UPDATE tasks SET session_id=?,status='done',result_json=? WHERE id=?",
                (first['session_id'],first['result_json'],first['id']))
        self.jobs.resolve_session=lambda _sid:None
        second=self.jobs._prepare({'prompt':'Continue route','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'api'})
        self.assertIsNone(second['source_session_id'])
        self.assertIn('Summary',__import__('json').loads(second['context_json'])['continuation_summary'])

    def test_finished_task_saves_structured_result_and_workflow_state(self):
        wf=self.jobs.create_workflow({'goal':'Audit API'})
        row=self.jobs._prepare({'prompt':'Audit endpoint','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'endpoint'})
        self.jobs._insert_and_launch([row])
        raw='{"conclusion":"No auth bypass","evidence":["guard at api.py:4"],"files":["api.py"],"changes":[],"verification":["unit tests passed"],"unresolved":[],"next_steps":[]}'
        self.jobs.finish_task(row['id'],{'status':'done','progress':'完成','session_id':'33333333-3333-4333-8333-333333333333','final':raw})
        saved=self.jobs.read(row['id'])
        self.assertEqual(saved['result']['conclusion'],'No auth bypass')
        state=self.jobs.read_workflow(wf['workflow_id'])['state']['subtasks']['endpoint']
        self.assertEqual(state['status'],'done')
        self.assertEqual(state['last_result']['verification'],['unit tests passed'])
        self.assertEqual(state['session_id'],'33333333-3333-4333-8333-333333333333')
        self.jobs.resolve_session=lambda _sid:str(self.project)
        second=self.jobs._prepare({'prompt':'Continue audit','cwd':str(self.project),
            'workflow_id':wf['workflow_id'],'logical_task_id':'endpoint'})
        self.insert_rows([second])
        second_final=json.dumps({'conclusion':'Added regression coverage','evidence':['test_api.py:20'],
            'files':['test_api.py'],'changes':['added test'],'verification':['suite passes'],'unresolved':[],'next_steps':[]})
        self.jobs.finish_task(second['id'],{'status':'done','session_id':'33333333-3333-4333-8333-333333333333','final':second_final})
        rolling=self.jobs.read_workflow(wf['workflow_id'])['state']['subtasks']['endpoint']['continuation_summary']
        self.assertIn('No auth bypass',rolling)
        self.assertIn('Added regression coverage',rolling)

    def test_parallel_context_rows_do_not_overwrite(self):
        wf=self.jobs.create_workflow({'goal':'Review two modules'})
        rows=[self.jobs._prepare({'prompt':'Inspect '+name,'title':name,'workflow_id':wf['workflow_id'],
              'logical_task_id':name,'context':{'scope':'Only '+name}}) for name in ('payments','storage')]
        saved=self.insert_rows(rows)
        with self.jobs.db() as conn:
            saved_rows=conn.execute('SELECT logical_task_id,context_json FROM tasks WHERE workflow_id=?',(wf['workflow_id'],)).fetchall()
        values={r['logical_task_id']:__import__('json').loads(r['context_json'])['scope'] for r in saved_rows}
        self.assertEqual(values,{'payments':'Only payments','storage':'Only storage'})

    def test_codex_0172_resume_argv_and_safe_fallback_classification(self):
        row={'mode':'exec','source_session_id':'44444444-4444-4444-8444-444444444444','forked_from':None,
             'model':'m','effort':'low','prompt':'incremental','sandbox':'read-only'}
        argv=self.jobs.codex_command(row,'codex','/tmp/final')
        self.assertEqual(argv[:8],['codex','exec','-s','read-only','-c','approval_policy=\"never\"','--skip-git-repo-check','resume'])
        self.assertEqual(argv[8],row['source_session_id'])
        self.assertEqual(argv[-1],'-')
        self.assertTrue(self.jobs.missing_session_diagnostic('Session not found'))
        self.assertFalse(self.jobs.missing_session_diagnostic('network connection reset'))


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


class WorkflowBudgetAndBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.data=Path(self.temp.name)
        self.jobs=Jobs(self.data,lambda:{'models':[{'slug':'m','efforts':['low']}],'default':'m','effort':'low'},
            lambda:'codex',lambda _sid:None,lambda *_:{},parent_context=lambda:{'id':'c','title':'parent'})
        self.project=self.data/'project'; self.project.mkdir()

    def tearDown(self): self.temp.cleanup()

    def insert_rows(self,rows):
        with patch('job_manager.threading.Thread'):
            return self.jobs._insert_and_launch(rows)

    def test_configurable_budget_caps_package_or_rejects_oversize_core_task(self):
        self.jobs.save_global_preferences(None,None,4,128000)
        wf=self.jobs.create_workflow({'goal':'Summarize subsystem','constraints':['keep read only']*90,
            'project_instructions':['follow local style']*90,'relevant_files':[f'file-{i}.py' for i in range(90)]})
        row=self.jobs._prepare({'prompt':'Inspect API surface','cwd':str(self.project),'workflow_id':wf['workflow_id'],
            'logical_task_id':'api'})
        self.assertLessEqual(len(row['context_json']),128000)
        with self.assertRaises(TaskError):
            self.jobs._budget_context({'task':'X'*3000,'scope':'core requirements'},1000)

    def test_heartbeat_updates_do_not_bump_workflow_revision_repeatedly(self):
        wf=self.jobs.create_workflow({'goal':'Watch task progress'})
        row=self.jobs._prepare({'prompt':'Watch','workflow_id':wf['workflow_id'],'logical_task_id':'watch'})
        self.insert_rows([row])
        self.jobs.update(row['id'],status='running',session_id=None,progress='working')
        rev1=self.jobs.read_workflow(wf['workflow_id'])['revision']
        self.jobs.update(row['id'],heartbeat=time.time(),session_id=None,progress='still working')
        rev2=self.jobs.read_workflow(wf['workflow_id'])['revision']
        self.assertEqual(rev1,rev2)

    def test_worker_recovery_updates_workflow_after_process_restart(self):
        wf=self.jobs.create_workflow({'goal':'Resume interrupted work'})
        row=self.jobs._prepare({'prompt':'Work','workflow_id':wf['workflow_id'],'logical_task_id':'recover'})
        self.insert_rows([row])
        with self.jobs.db() as conn:
            conn.execute("UPDATE tasks SET status='running',worker_pid=NULL,session_id='77777777-7777-4777-8777-777777777777' WHERE id=?",(row['id'],))
        recovered=self.jobs.read(row['id'])
        self.assertEqual(recovered['status'],'interrupted')
        state=self.jobs.read_workflow(wf['workflow_id'])['state']['subtasks']['recover']
        self.assertEqual(state['status'],'interrupted')
        self.assertEqual(state['session_id'],'77777777-7777-4777-8777-777777777777')
        self.assertIn('worker',state['last_result']['error'])

    def test_same_workflow_logical_task_cannot_run_concurrently(self):
        wf=self.jobs.create_workflow({'goal':'Review one component'})
        spec={'prompt':'Review component','workflow_id':wf['workflow_id'],'logical_task_id':'component'}
        first=self.jobs._prepare(spec)
        self.insert_rows([first])
        with self.assertRaisesRegex(TaskError,'已有活动任务'):
            self.jobs._prepare(spec)

    def test_parallel_batch_accepts_distinct_context_packages(self):
        wf=self.jobs.create_workflow({'goal':'Review modules'})
        tasks=[{'prompt':'Review '+name,'title':name,'workflow_id':wf['workflow_id'],'logical_task_id':name,
                'context':{'scope':'Only '+name}} for name in ('api','storage')]
        with patch('job_manager.threading.Thread'):
            result=self.jobs.submit_batch(tasks,max_parallel=2)
        self.assertEqual(len(result['tasks']),2)
        with self.jobs.db() as conn:
            rows=conn.execute('SELECT workflow_id,logical_task_id,context_json FROM tasks WHERE batch_id=?',(result['batch_id'],)).fetchall()
        self.assertTrue(all(r['workflow_id']==wf['workflow_id'] for r in rows))
        scopes={r['logical_task_id']:__import__('json').loads(r['context_json'])['scope'] for r in rows}
        self.assertEqual(scopes,{'api':'Only api','storage':'Only storage'})


class JsonlSessionIdTests(unittest.TestCase):
    def test_thread_started_event_is_saved_as_codex_session_id(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); project=root/'repo'; project.mkdir()
            jobs=Jobs(root/'db',lambda:{'models':[{'slug':'m','efforts':['low']}],'default':'m','effort':'low'},
                lambda:'codex',lambda _sid:str(project),lambda *_:{})
            row=jobs._prepare({'prompt':'test','cwd':str(project)})
            with patch('job_manager.threading.Thread'):
                saved=jobs._insert_and_launch([row])[0]
            jobs.update(saved['id'],status='running',worker_pid=os.getpid())
            event_script=root/'emit.py'
            event_script.write_text("import json; print(json.dumps({'type':'thread.started','thread_id':'55555555-5555-4555-8555-555555555555'}))\n")
            internal=jobs.read(saved['id'],internal=True)
            with tempfile.TemporaryFile(mode='w+b') as inp:
                result,sid,diagnostic,progress=jobs.run_codex_process([sys.executable,str(event_script)],str(project),
                    dict(os.environ),inp,internal,saved['id'],time.time(),'starting')
            self.assertEqual(result['status'],'done')
            self.assertEqual(sid,'55555555-5555-4555-8555-555555555555')


class OrchestrationReliabilityV070Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.data=Path(self.temp.name)
        self.project=self.data/'project'; self.project.mkdir()
        self.valid_sessions=set()
        self.jobs=Jobs(self.data,lambda:{'models':[{'slug':'m','efforts':['low']}],'default':'m','effort':'low'},
            lambda:'codex',lambda sid:str(self.project) if sid in self.valid_sessions else None,
            lambda *_:{},parent_context=lambda:{'id':'c','title':'parent'})

    def tearDown(self): self.temp.cleanup()

    def test_dispatch_fencing_blocks_stale_worker_overwrite(self):
        wf=self.jobs.create_workflow({'goal':'Build parser'})
        row1=self.jobs._prepare({'prompt':'First attempt','cwd':str(self.project),'workflow_id':wf['workflow_id'],'logical_task_id':'parser'})
        with patch('job_manager.threading.Thread'):
            self.jobs._insert_and_launch([row1])
        # Mark first dispatch as interrupted so a fresh retry dispatch supersedes it.
        self.jobs.finish_task(row1['id'],{'status':'interrupted','error':'worker died'})
        with patch('job_manager.threading.Thread'):
            row2=self.jobs.retry(row1['id'])
        self.jobs.finish_task(row2['id'],{'status':'done','final':'{"conclusion":"Fresh dispatch B won","evidence":[],"files":[],"changes":[],"verification":[],"unresolved":[],"next_steps":[]}',
            'session_id':'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'})
        # Stale worker from dispatch A wakes up late and calls finish_task.
        self.jobs.finish_task(row1['id'],{'status':'done','final':'{"conclusion":"Stale dispatch A output","evidence":[],"files":[],"changes":[],"verification":[],"unresolved":[],"next_steps":[]}',
            'session_id':'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'})
        sub=self.jobs.read_workflow(wf['workflow_id'])['state']['subtasks']['parser']
        self.assertEqual(sub['active_dispatch_id'],row2['id'])
        self.assertEqual(sub['latest_task_id'],row2['id'])
        self.assertEqual(sub['session_id'],'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
        self.assertEqual(sub['last_result']['conclusion'],'Fresh dispatch B won')
        self.assertNotIn('Stale dispatch A',sub.get('continuation_summary',''))

    def test_delta_resume_sends_only_new_facts_and_falls_back_on_missing_session(self):
        sid='cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        self.valid_sessions.add(sid)
        wf=self.jobs.create_workflow({'goal':'Refactor auth','confirmed_facts':['Fact 1: JWT uses RS256'],'relevant_files':['auth.py']})
        row1=self.jobs._prepare({'prompt':'Step 1 inspect auth','cwd':str(self.project),'workflow_id':wf['workflow_id'],'logical_task_id':'auth'})
        with patch('job_manager.threading.Thread'):
            self.jobs._insert_and_launch([row1])
        self.jobs.finish_task(row1['id'],{'status':'done','session_id':sid,'final':'{"conclusion":"Auth inspected","evidence":[],"files":["auth.py"],"changes":[],"verification":[],"unresolved":[],"next_steps":[]}'})

        # Add a new fact + decision to the workflow before resuming the same logical task.
        current_wf=self.jobs.read_workflow(wf['workflow_id'])
        self.jobs.update_workflow(wf['workflow_id'],current_wf['revision'],{
            'confirmed_facts_add':['Fact 2: Refresh tokens rotate on use'],
            'decisions_add':[{'topic':'expiry','text':'Set access TTL to 15m'}],
            'relevant_files':['auth.py','refresh.py'],
        })
        row2=self.jobs._prepare({'prompt':'Step 2 check refresh flow','cwd':str(self.project),'workflow_id':wf['workflow_id'],'logical_task_id':'auth'})
        self.assertEqual(row2['source_session_id'],sid)
        delta_ctx=__import__('json').loads(row2['context_json'])
        fallback_ctx=__import__('json').loads(row2['fallback_context_json'])
        # Delta payload should omit already-synced goal & Fact 1, sending only Fact 2 + new decision + new file.
        self.assertEqual(delta_ctx.get('mode'),'delta_resume')
        self.assertNotIn('goal',delta_ctx)
        self.assertEqual(delta_ctx.get('new_confirmed_facts'),['Fact 2: Refresh tokens rotate on use'])
        self.assertEqual(delta_ctx.get('new_decisions'),['expiry: Set access TTL to 15m'])
        self.assertEqual(delta_ctx.get('new_relevant_files'),['refresh.py'])
        # Fallback payload preserves full context for missing-session rollover!
        self.assertEqual(fallback_ctx.get('goal'),'Refactor auth')
        self.assertIn('Fact 1: JWT uses RS256',fallback_ctx.get('confirmed_facts',[]))
        self.assertIn('Incremental workflow delta',self.jobs._compose_prompt(row2,use_fallback=False))
        self.assertIn('Task-specific context',self.jobs._compose_prompt(row2,use_fallback=True))

    def test_outbox_relaunches_orphaned_queued_task_and_caps_attempts(self):
        row=self.jobs._prepare({'prompt':'Queued job','cwd':str(self.project)})
        with patch('job_manager.threading.Thread'):
            self.jobs._insert_and_launch([row])
        # Simulate crash between DB commit and worker PID registration (> OUTBOX_LAUNCH_GRACE ago).
        stale_ts=time.time()-30
        with self.jobs.db() as conn:
            conn.execute('UPDATE tasks SET heartbeat=?,created=?,worker_pid=NULL,launch_attempts=1 WHERE id=?',(stale_ts,stale_ts,row['id']))
        spawned=[]
        with patch.object(self.jobs,'_spawn_worker',side_effect=lambda tid: spawned.append(tid) or True):
            r1=self.jobs.read(row['id'],internal=True)
        self.assertEqual(spawned,[row['id']])
        self.assertEqual(r1['status'],'queued')
        self.assertEqual(r1['launch_attempts'],2)

        # Once max attempts are exhausted and still no PID after grace period, fail promptly instead of waiting 1h.
        with self.jobs.db() as conn:
            conn.execute('UPDATE tasks SET heartbeat=?,worker_pid=NULL,launch_attempts=? WHERE id=?',
                (time.time()-30,self.jobs.OUTBOX_MAX_ATTEMPTS,row['id']))
        r2=self.jobs.read(row['id'])
        self.assertEqual(r2['status'],'failed')
        self.assertIn('未能启动',r2['error'])

    def test_batch_status_surfaces_unresolved_questions(self):
        from operations import batch_status
        with patch('job_manager.threading.Thread'):
            batch=self.jobs.submit_batch([{'prompt':'Check API','title':'API check','cwd':str(self.project)}],max_parallel=1)
        tid=batch['tasks'][0]['id']
        self.jobs.finish_task(tid,{'status':'done','final':'{"conclusion":"Mostly done","evidence":[],"files":[],"changes":[],"verification":[],"unresolved":["Confirm pagination default limit"],"next_steps":[]}'})
        summary=batch_status(self.jobs,batch['batch_id'],include_results=False)
        self.assertEqual(summary['tasks'][0]['unresolved'],['Confirm pagination default limit'])

    def test_list_delegated_sessions_returns_stable_global_counts_and_backend_filter(self):
        import codex_server
        s1,s2,s3='11111111-1111-4111-8111-111111111111','22222222-2222-4222-8222-222222222222','33333333-3333-4333-8333-333333333333'
        files={}
        now=time.time()
        for idx,(sid,status) in enumerate([(s1,'done'),(s2,'done'),(s3,'failed')]):
            row=self.jobs._prepare({'prompt':f'Task {idx}','cwd':str(self.project)})
            with patch('job_manager.threading.Thread'):
                self.jobs._insert_and_launch([row])
            self.jobs.finish_task(row['id'],{'status':status,'session_id':sid,'error':'boom' if status=='failed' else None})
            p=self.data/f'{sid}.jsonl'
            p.write_text('{"type":"session_meta","payload":{"id":"'+sid+'","cwd":"'+str(self.project)+'"}}\n',encoding='utf-8')
            os.utime(p,(now-idx*10,now-idx*10))
            files[sid]=(str(p),False)
        with patch.object(codex_server,'jobs',self.jobs), \
             patch.object(codex_server,'locate_many',return_value=files), \
             patch.object(codex_server,'thread_names',return_value={}):
            page1=codex_server.list_delegated_sessions(offset=0,limit=1,status_filter='all')
            page2=codex_server.list_delegated_sessions(offset=1,limit=1,status_filter='all')
            issues=codex_server.list_delegated_sessions(offset=0,limit=1,status_filter='issue')
        self.assertEqual(page1['status_counts'],{'all':3,'active':0,'done':2,'issue':1})
        self.assertEqual(page2['status_counts'],page1['status_counts'])
        self.assertEqual(issues['status_counts'],page1['status_counts'])
        self.assertEqual(issues['total'],1)
        self.assertEqual(issues['sessions'][0]['id'],s3)


if __name__ == '__main__':
    unittest.main()
