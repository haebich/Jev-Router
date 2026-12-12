"""Offline contract tests. No real model requests or profile credentials."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import sys
import sqlite3
import time
import subprocess
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

def implementation():
    path = ROOT / 'shadow.py'
    assert path.exists(), 'shadow observer has not been implemented'
    spec = importlib.util.spec_from_file_location('routing_shadow_under_test', path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

class ShadowTests(unittest.TestCase):
    def test_documented_canonical_jev_version_keeps_requested_model_unchanged(self):
        mod = implementation()
        seen = []
        def transport(endpoint, key, payload, timeout):
            seen.append(payload['model'])
            return {'model': 'typesafe/jev-1.13-20260917', 'answers': {'route': {
                'type': 'choice', 'choice': 'standard', 'confidence': 0.9}}}
        routes = [{'id': 'standard', 'model': 'm', 'provider': 'p',
                   'reasoning': 'medium', 'description': 'Normal tasks'},
                  {'id': 'deep', 'model': 'm2', 'provider': 'p', 'reasoning': 'high', 'description': 'Hard'}]
        with tempfile.TemporaryDirectory() as td:
            observer = mod.Observer(Path(td), {'routes': routes}, lambda: 'fake-key',
                                    lambda job: job(), transport=transport)
            observer.start(session_id='s', turn_id='t')
            self.assertEqual(observer.rows()[0]['status'], 'recommended')
            self.assertEqual(observer.rows()[0]['classifier_requested'], 'typesafe/jev-1.13')
            self.assertEqual(observer.rows()[0]['classifier_served'], 'typesafe/jev-1.13-20260917')
            self.assertEqual(seen, ['typesafe/jev-1.13'])

    def test_total_http_deadline_kills_a_slow_streaming_request(self):
        mod = implementation()
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args): pass
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200)
                self.end_headers()
                try:
                    for byte in b'{"fixture":true}':
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.05)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                mod.post_json('http://127.0.0.1:' + str(server.server_port), 'fake-key', {}, 0.15)
            self.assertLess(time.monotonic() - started, 0.6)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_json_and_prefixed_credentials_are_redacted_before_classification(self):
        mod = implementation()
        text = '''{"password":"json-password-fixture", "api_key":"json-api-fixture", "AZURE_CLIENT_SECRET": "azure-fixture", "accessToken":"access-fixture"}'''
        safe = mod.redact(text)
        for value in ('json-password-fixture', 'json-api-fixture', 'azure-fixture', 'access-fixture'):
            self.assertNotIn(value, safe)

    def test_retries_are_not_duplicate_usage_and_unknown_usage_is_not_zero(self):
        mod = implementation()
        with tempfile.TemporaryDirectory() as td:
            observer = mod.Observer(Path(td), {}, lambda: None, lambda job: job())
            observer.start(session_id='s', turn_id='t')
            observer.request(session_id='s', turn_id='t', api_request_id='r', retry_count=0)
            self.assertIsNone(observer.rows()[0]['input_tokens'])
            observer.api_error(session_id='s', turn_id='t', api_request_id='r')
            observer.request(session_id='s', turn_id='t', api_request_id='r', retry_count=1)
            observer.response(session_id='s', turn_id='t', api_request_id='r', usage={'input_tokens': 7, 'output_tokens': 2})
            observer.response(session_id='s', turn_id='t', api_request_id='r', usage={'input_tokens': 7, 'output_tokens': 2})
            row = observer.rows()[0]
            self.assertEqual(row['actual_calls'], 1)
            self.assertEqual(row['actual_attempts'], 2)
            self.assertEqual(row['input_tokens'], 7)

    def test_observation_reads_reasoning_before_core_truncates_the_hook_payload(self):
        mod = implementation()
        with tempfile.TemporaryDirectory() as td:
            observer = mod.Observer(Path(td), {}, lambda: None, lambda job: job())
            observer.start(session_id='s', turn_id='t')
            native = {'model': 'wire-model', 'reasoning': {'effort': 'high'}, 'input': 'large' * 20000}
            before = json.dumps(native)
            self.assertIsNone(observer.inspect_request(session_id='s', turn_id='t', api_request_id='r', request=native))
            observer.request(session_id='s', turn_id='t', api_request_id='r', model='main',
                             request={'_truncated': True, 'preview': '...not enough...'})
            self.assertEqual(observer.rows()[0]['actual_first_reasoning'], 'high')
            self.assertEqual(before, json.dumps(native))

    def test_report_is_read_only_and_counts_actual_observations(self):
        mod = implementation()
        script = ROOT / 'report.py'
        self.assertTrue(script.exists(), 'comparison report is missing')
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / 'profiles' / 'test-profile'
            home.mkdir(parents=True)
            (home / 'config.yaml').write_text('{}')
            observer = mod.Observer(home, {}, lambda: None, lambda job: job())
            observer.start(session_id='s', turn_id='t', model='baseline')
            result = subprocess.run([sys.executable, str(script), '--root', td, '--json'],
                                    capture_output=True, text=True, check=True)
            report = json.loads(result.stdout)
            self.assertEqual(report['turns'], 1)
            self.assertEqual(report['statuses'], {'missing_key': 1})
            self.assertEqual(report['recommendations'], 0)
            self.assertFalse((Path(td) / 'plugin-data').exists())

    def test_loopback_http_adapter_sends_exact_model_and_refuses_redirects(self):
        mod = implementation()
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        received = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args): pass
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                if self.path == '/redirect':
                    self.send_response(302)
                    self.send_header('Location', '/must-not-follow')
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"fixture":true}')
        server = HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = 'http://127.0.0.1:' + str(server.server_port)
            result = mod.post_json(endpoint + '/ok', 'fake-key', {'model': 'typesafe/jev-1.13'}, 1)
            self.assertTrue(result['fixture'])
            self.assertEqual(received[0]['model'], 'typesafe/jev-1.13')
            with self.assertRaises(mod.HTTPError) as error:
                mod.post_json(endpoint + '/redirect', 'fake-key', {}, 1)
            error.exception.close()
            self.assertEqual(len(received), 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_retention_removes_expired_turns_and_calls(self):
        mod = implementation()
        with tempfile.TemporaryDirectory() as td:
            observer = mod.Observer(Path(td), {'retention_days': 1}, lambda: None, lambda job: job())
            observer.start(session_id='old', turn_id='old')
            observer.request(session_id='old', turn_id='old', api_request_id='old')
            with closing(sqlite3.connect(observer.path)) as db, db:
                db.execute('UPDATE turns SET started=?', (time.time() - 2 * 86400,))
            observer.start(session_id='new', turn_id='new')
            self.assertEqual([r['session_id'] for r in observer.rows()], ['new'])
            with closing(sqlite3.connect(observer.path)) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM calls').fetchone()[0], 0)

    def test_plugin_registers_only_observers_and_keeps_hook_inputs_unchanged(self):
        path = ROOT / '__init__.py'
        self.assertTrue(path.exists(), 'native plugin registration is missing')
        spec = importlib.util.spec_from_file_location('routing_shadow_plugin_test', path,
                                                    submodule_search_locations=[str(ROOT)])
        assert spec is not None and spec.loader is not None
        plugin = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = plugin
        spec.loader.exec_module(plugin)
        class Context:
            def __init__(self): self.hooks = {}; self.middleware = {}
            def get_config(self, key, default=None): return default
            def register_hook(self, name, callback): self.hooks[name] = callback
            def register_middleware(self, name, callback): self.middleware[name] = callback
        ctx = Context()
        plugin.register(ctx)
        self.assertEqual(set(ctx.hooks), {'pre_llm_call', 'pre_api_request', 'post_api_request',
                                         'post_llm_call', 'api_request_error'})
        self.assertEqual(set(ctx.middleware), {'llm_request'})
        with tempfile.TemporaryDirectory() as td, patch.object(plugin, 'runtime_home', return_value=Path(td)), \
             patch.object(plugin, 'runtime_key', return_value=None), \
             patch.object(plugin, 'runtime_secrets', return_value=()), \
             patch.object(plugin, 'runtime_task_context', return_value=''):
            event = {'session_id': 's', 'turn_id': 't', 'user_message': 'Status', 'model': 'main'}
            before = json.dumps(event)
            self.assertIsNone(ctx.hooks['pre_llm_call'](**event))
            self.assertEqual(before, json.dumps(event))
            self.assertTrue((Path(td) / 'plugin-data' / 'jev-router' / 'shadow.sqlite3').exists())

    def test_invalid_choice_and_remote_error_cannot_fabricate_a_recommendation(self):
        mod = implementation()
        routes = [{'id': 'standard', 'model': 'm', 'provider': 'p', 'reasoning': 'medium', 'description': 'Normal'},
                  {'id': 'deep', 'model': 'm2', 'provider': 'p', 'reasoning': 'high', 'description': 'Hard'}]
        for result in [
            {'model': 'typesafe/jev-1.13', 'answers': {'route': {'type': 'choice', 'choice': 'not-allowed', 'confidence': 1}}},
            {'model': 'wrong-model', 'answers': {}},
            {'model': 'typesafe/jev-1.13-unapproved-other-version', 'answers': {'route': {'type': 'choice', 'choice': 'standard', 'confidence': 1}}},
            {'model': 'typesafe/jev-1.13', 'answers': {'route': {'type': 'choice', 'choice': 'standard', 'confidence': float('nan')}}},
            {'model': 'typesafe/jev-1.13', 'answers': {'route': 'invalid'}},
        ]:
            with self.subTest(result=result), tempfile.TemporaryDirectory() as td:
                observer = mod.Observer(Path(td), {'routes': routes}, lambda: 'fake-key', lambda job: job(),
                                        transport=lambda *args: result)
                observer.start(session_id='s', turn_id='t')
                row = observer.rows()[0]
                self.assertEqual(row['status'], 'classifier_error')
                self.assertIsNone(row['recommended_model'])

    def test_disabled_observer_does_not_record_or_classify(self):
        mod = implementation()
        with tempfile.TemporaryDirectory() as td:
            observer = mod.Observer(Path(td), {'enabled': False}, lambda: self.fail('key read'), lambda _: self.fail('launched'))
            observer.start(session_id='s', turn_id='t')
            self.assertEqual(observer.rows(), [])

    def test_same_turn_in_two_profiles_stays_separate(self):
        mod = implementation()
        with tempfile.TemporaryDirectory() as td:
            for profile in ('one', 'two'):
                observer = mod.Observer(Path(td) / profile, {}, lambda: None, lambda job: job())
                observer.start(session_id='s', turn_id='t', model=profile)
                self.assertEqual(observer.rows()[0]['actual_initial_model'], profile)

    def test_request_reasoning_accepts_native_provider_shapes(self):
        mod = implementation()
        for body in ({'reasoning': {'effort': 'low'}}, {'output_config': {'effort': 'low'}},
                     {'reasoning_effort': 'low'}, {'extra_body': {'reasoning': {'effort': 'low'}}}):
            self.assertEqual(mod.request_reasoning(body), 'low')

    def test_actual_calls_reasoning_usage_and_turn_completion_are_correlated(self):
        mod = implementation()
        with tempfile.TemporaryDirectory() as td:
            observer = mod.Observer(Path(td), settings={}, key=lambda: None, launch=lambda job: job())
            observer.start(session_id='s', turn_id='t', model='main')
            request = {'body': {'model': 'main-wire', 'reasoning': {'effort': 'high'},
                                'input': 'sensitive user body must not be logged'}}
            before = json.dumps(request)
            observer.request(session_id='s', turn_id='t', api_request_id='r', retry_count=0,
                             model='main', provider='openai-codex', request=request)
            observer.response(session_id='s', turn_id='t', api_request_id='r',
                              model='main', provider='openai-codex', api_duration=1.2,
                              usage={'input_tokens': 42, 'output_tokens': 6}, response_model='served')
            observer.finish(session_id='s', turn_id='t', model='main', assistant_response='Done')
            row = observer.rows()[0]
            self.assertEqual(row['actual_last_model'], 'main-wire')
            self.assertEqual(row['actual_first_model'], 'main-wire')
            self.assertEqual(row['actual_first_reasoning'], 'high')
            self.assertEqual(row['actual_calls'], 1)
            self.assertEqual(row['input_tokens'], 42)
            self.assertEqual(row['output_tokens'], 6)
            self.assertEqual(row['response_chars'], 4)
            self.assertTrue(row['final_hook_seen'])
            self.assertEqual(row['status'], 'missing_key')
            self.assertNotIn('sensitive user body', json.dumps(observer.rows()))
            self.assertEqual(before, json.dumps(request))

    def test_valid_jev_choice_records_recommendation_without_routing(self):
        mod = implementation()
        seen = []
        def transport(endpoint, key, payload, timeout):
            seen.append((endpoint, key, payload))
            return {'model': 'typesafe/jev-1.13', 'answers': {'route': {
                'type': 'choice', 'choice': 'routine', 'confidence': 0.9,
                'probabilities': {'routine': 0.9, 'standard': 0.1}}},
                'usage': {'input_tokens': 12, 'output_tokens': 1, 'cost': 0.0}}
        with tempfile.TemporaryDirectory() as td:
            routes = [{'id': 'routine', 'model': 'candidate-small', 'provider': 'openai-codex',
                       'reasoning': 'low', 'description': 'Simple tasks', 'verified': False},
                      {'id': 'standard', 'model': 'actual-model', 'provider': 'openai-codex',
                       'reasoning': 'medium', 'description': 'Normal tasks', 'verified': True}]
            observer = mod.Observer(Path(td), settings={'routes': routes}, key=lambda: 'test-key-not-real',
                                    launch=lambda job: job(), transport=transport)
            observer.start(session_id='s', turn_id='t', user_message='Status password=do-not-send',
                           model='actual-model', platform='telegram')
            row = observer.rows()[0]
            self.assertEqual(row['status'], 'recommended')
            self.assertEqual(row['recommended_model'], 'candidate-small')
            self.assertEqual(row['recommended_reasoning'], 'low')
            self.assertEqual(row['actual_initial_model'], 'actual-model')
            self.assertEqual(seen[0][2]['model'], 'typesafe/jev-1.13')
            self.assertNotIn('do-not-send', json.dumps(seen[0][2]))
            self.assertNotIn('test-key-not-real', json.dumps(observer.rows()))

    def test_missing_key_records_one_turn_and_never_mutates_input(self):
        mod = implementation()
        self.assertIsNotNone(mod, 'shadow observer has not been implemented')
        with tempfile.TemporaryDirectory() as td:
            observer = mod.Observer(Path(td), settings={}, key=lambda: None, launch=lambda job: job())
            event = {'session_id': 's', 'turn_id': 't', 'user_message': 'Check status',
                     'model': 'actual-model', 'platform': 'telegram'}
            before = json.dumps(event, sort_keys=True)
            self.assertIsNone(observer.start(**event))
            observer.start(**event)
            self.assertEqual(before, json.dumps(event, sort_keys=True))
            rows = observer.rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['status'], 'missing_key')
            self.assertIsNone(rows[0]['recommended_model'])
            self.assertNotIn('Check status', json.dumps(rows))

ROUTES4 = [{'id': i, 'model': 'm-' + i, 'provider': 'anthropic', 'reasoning': r, 'description': 'd ' + i,
            'fallback': {'provider': 'openai-codex', 'model': 'f-' + i}}
           for i, r in (('routine', 'low'), ('standard', 'medium'), ('deep', 'high'), ('expert', 'high'))]

def jev(choice, confidence=0.9, seen=None):
    def transport(endpoint, key, payload, timeout):
        if seen is not None:
            seen.append(payload)
        return {'model': 'typesafe/jev-1.13', 'answers': {'route': {
            'type': 'choice', 'choice': choice, 'confidence': confidence}}}
    return transport

class PolicyTests(unittest.TestCase):
    def observer(self, td, settings, transport):
        mod = implementation()
        return mod.Observer(Path(td), dict({'routes': ROUTES4}, **settings), lambda: 'fake-key',
                            lambda job: job(), transport=transport)

    def test_role_rules_examples_and_allowed_routes_shape_the_jev_request(self):
        seen = []
        settings = {'role': 'Backend engineer; prices and payment are critical.',
                    'rules': ['More than one system involved -> deep.'],
                    'examples': [{'task': 'Isolated Glue field mapping with test', 'route': 'standard'},
                                 {'task': 'Price change across ERP, backend and storefront', 'route': 'deep'}],
                    'allowed_routes': ['standard', 'deep', 'expert'], 'policy_revision': 'r2'}
        with tempfile.TemporaryDirectory() as td:
            obs = self.observer(td, settings, jev('deep', seen=seen))
            obs.start(session_id='s', turn_id='t', user_message='Fix price import')
            payload = seen[0]
            question = payload['questions']['route']
            self.assertEqual(sorted(question['criteria']), ['deep', 'expert', 'standard'])
            self.assertEqual(payload['state']['profile_role'], settings['role'])
            self.assertIn('More than one system involved -> deep.', question['instructions'])
            self.assertIn('Isolated Glue field mapping with test', question['instructions'])
            self.assertNotIn('fallback', json.dumps(question['criteria']))
            row = obs.rows()[0]
            self.assertEqual(row['policy_revision'], 'r2')
            self.assertEqual(row['route'], 'deep')

    def test_policy_hash_covers_rules_and_examples_not_only_routes(self):
        hashes = []
        for rules in (['a'], ['b']):
            with tempfile.TemporaryDirectory() as td:
                obs = self.observer(td, {'rules': rules}, jev('deep'))
                obs.start(session_id='s', turn_id='t', user_message='x')
                hashes.append(obs.rows()[0]['policy_hash'])
        self.assertNotEqual(hashes[0], hashes[1])

    def test_floor_is_enforced_locally_and_original_choice_kept(self):
        with tempfile.TemporaryDirectory() as td:
            obs = self.observer(td, {'floor_route': 'standard'}, jev('routine'))
            obs.start(session_id='s', turn_id='t', user_message='Review checkout fix')
            row = obs.rows()[0]
            self.assertEqual(row['status'], 'recommended')
            self.assertEqual(row['route'], 'standard')
            self.assertEqual(row['recommended_model'], 'm-standard')
            self.assertEqual(row['classifier_choice'], 'routine')
            self.assertTrue(row['floor_applied'])

    def test_choice_outside_allowed_routes_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            obs = self.observer(td, {'allowed_routes': ['standard', 'deep']}, jev('routine'))
            obs.start(session_id='s', turn_id='t', user_message='x')
            self.assertEqual(obs.rows()[0]['status'], 'classifier_error')

    def test_invalid_policy_settings_do_not_classify(self):
        for settings in ({'allowed_routes': ['nope']}, {'floor_route': 'routine', 'allowed_routes': ['deep']},
                         {'examples': [{'task': 'x', 'route': 'nope'}]}, {'rules': 'not-a-list'}):
            with self.subTest(settings=settings), tempfile.TemporaryDirectory() as td:
                obs = self.observer(td, settings, lambda *a: self.fail('classified'))
                obs.start(session_id='s', turn_id='t', user_message='x')
                self.assertEqual(obs.rows()[0]['status'], 'invalid_config')

    def test_short_chat_followup_reuses_the_task_decision_without_new_jev_call(self):
        seen = []
        with tempfile.TemporaryDirectory() as td:
            obs = self.observer(td, {}, jev('deep', seen=seen))
            obs.start(session_id='s', turn_id='t1', user_message='Analyse the failing price import across systems')
            history = [{'role': 'user', 'content': 'Analyse the failing price import across systems'},
                       {'role': 'assistant', 'content': 'Done'}]
            obs.start(session_id='s', turn_id='t2', user_message='ok, mach weiter', conversation_history=history)
            self.assertEqual(len(seen), 1)
            rows = {r['turn_id']: r for r in obs.rows()}
            self.assertEqual(rows['t2']['status'], 'reused')
            self.assertEqual(rows['t2']['route'], 'deep')
            self.assertEqual(rows['t2']['reused_from'], 't1')
            self.assertEqual(rows['t2']['recommended_model'], 'm-deep')

    def test_long_message_kanban_context_or_expired_window_are_classified_again(self):
        history = [{'role': 'user', 'content': 'first'}]
        cases = [dict(user_message='x' * 400, conversation_history=history),
                 dict(user_message='ok', conversation_history=history, task_context='# Kanban task t_1'),
                 dict(user_message='ok', conversation_history=history, settings={'reuse_window_minutes': 0})]
        for case in cases:
            seen = []
            settings = case.pop('settings', {})
            with self.subTest(case=list(case)), tempfile.TemporaryDirectory() as td:
                obs = self.observer(td, settings, jev('standard', seen=seen))
                obs.start(session_id='s', turn_id='t1', user_message='first task')
                obs.start(session_id='s', turn_id='t2', **case)
                self.assertEqual(len(seen), 2)

    def test_followup_in_other_session_is_classified(self):
        seen = []
        with tempfile.TemporaryDirectory() as td:
            obs = self.observer(td, {}, jev('standard', seen=seen))
            obs.start(session_id='a', turn_id='t1', user_message='first task')
            obs.start(session_id='b', turn_id='t1', user_message='ok', conversation_history=[{'role': 'user', 'content': 'x'}])
            self.assertEqual(len(seen), 2)

if __name__ == '__main__':
    unittest.main(verbosity=2)
