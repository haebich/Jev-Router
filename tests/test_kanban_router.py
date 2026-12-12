"""Kanban router contract tests against a real temporary Hermes Kanban DB. No network.
Run with the Hermes venv: HERMES_SRC=<hermes checkout> <hermes venv>/bin/python tests/test_kanban_router.py"""
import json
from pathlib import Path
import os
import sys
import tempfile
import unittest

if os.environ.get('HERMES_SRC'):
    sys.path.insert(0, os.environ['HERMES_SRC'])
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from contextlib import contextmanager
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
import kanban_router as kr
import shadow

ROUTES = [{'id': i, 'model': 'claude-' + i, 'provider': 'anthropic', 'reasoning': r, 'description': 'd ' + i,
           'fallback': {'provider': 'openai-codex', 'model': 'gpt-' + i}}
          for i, r in (('routine', 'low'), ('standard', 'medium'), ('deep', 'high'), ('expert', 'high'))]


def jev(choice, seen=None, confidence=0.9):
    def transport(endpoint, key, payload, timeout):
        if seen is not None:
            seen.append(payload)
        return {'model': 'typesafe/jev-1.13', 'answers': {'route': {
            'type': 'choice', 'choice': choice, 'confidence': confidence}}}
    return transport


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db = self.root / 'kanban.db'
        self.store = self.root / 'routing' / 'kanban_routes.sqlite3'
        self.profile('dev', {'kanban_routing': True})
        self.profile('qa', {'kanban_routing': True, 'floor_route': 'standard'})
        self.profile('ops', {})

    def tearDown(self):
        self.td.cleanup()

    def profile(self, name, extra):
        home = self.root / 'profiles' / name
        home.mkdir(parents=True)
        settings = dict({'enabled': True, 'routes': ROUTES, 'policy_revision': 'rT', 'role': 'role ' + name}, **extra)
        (home / 'config.yaml').write_text(json.dumps(
            {'plugins': {'entries': {'jev-router': {'settings': settings}}}}))

    @contextmanager
    def connect(self, board=None):
        with connect_closing(db_path=self.db) as conn:
            yield conn

    def router(self, transport):
        return kr.KanbanRouter(self.store, self.root, key=lambda: 'fake-key',
                               transport=transport, connect=self.connect)

    def task(self, assignee, title='Fix Glue mapping', **kw):
        with self.connect() as conn:
            return kb.create_task(conn, title=title, body='Body text password=do-not-send', assignee=assignee, **kw)

    def get(self, task_id):
        with self.connect() as conn:
            return kb.get_task(conn, task_id)

    def test_ready_card_gets_route_override_and_decision_is_recorded(self):
        seen = []
        tid = self.task('dev')
        result = self.router(jev('standard', seen)).sweep('b')
        task = self.get(tid)
        self.assertEqual((task.model_override, task.provider_override, task.reasoning_effort),
                         ('claude-standard', 'anthropic', 'medium'))
        rec = self.router(jev('deep')).store.get(tid, 'dev')
        self.assertEqual(rec['status'], 'applied')
        self.assertEqual(rec['route'], 'standard')
        self.assertEqual(rec['policy_revision'], 'rT')
        self.assertEqual(rec['assignee'], 'dev')
        self.assertEqual(result.get('applied'), 1)
        self.assertEqual(seen[0]['state']['profile'], 'dev')
        self.assertIn('Fix Glue mapping', seen[0]['state']['task'])
        self.assertNotIn('do-not-send', json.dumps(seen[0]))
        self.assertNotIn('Body text', json.dumps(rec))

    def test_second_sweep_does_not_reclassify(self):
        seen = []
        self.task('dev')
        router = self.router(jev('standard', seen))
        router.sweep('b')
        router.sweep('b')
        self.assertEqual(len(seen), 1)

    def test_human_pinned_override_is_respected(self):
        tid = self.task('dev', model_override='claude-opus-5-5', provider_override='anthropic')
        self.router(jev('routine')).sweep('b')
        self.assertEqual(self.get(tid).model_override, 'claude-opus-5-5')
        self.assertEqual(self.router(jev('routine')).store.get(tid, 'dev')['status'], 'pinned')

    def test_profile_without_kanban_routing_is_untouched(self):
        tid = self.task('ops')
        self.router(lambda *a: self.fail('classified')).sweep('b')
        self.assertIsNone(self.get(tid).model_override)
        self.assertIsNone(self.router(jev('deep')).store.get(tid))

    def test_classifier_error_leaves_profile_default_and_retries_are_bounded(self):
        calls = []
        def broken(*args):
            calls.append(1)
            raise TimeoutError('x')
        tid = self.task('dev')
        router = self.router(broken)
        old, kr.RETRY_BASE_SECONDS = kr.RETRY_BASE_SECONDS, 0
        self.addCleanup(setattr, kr, 'RETRY_BASE_SECONDS', old)
        for _ in range(5):
            router.sweep('b')
        self.assertIsNone(self.get(tid).model_override)
        self.assertEqual(len(calls), kr.MAX_ATTEMPTS)
        self.assertEqual(router.store.get(tid, 'dev')['status'], 'classifier_error')

    def test_floor_applies_to_kanban_cards(self):
        tid = self.task('qa', title='Review small diff')
        self.router(jev('routine')).sweep('b')
        self.assertEqual(self.get(tid).model_override, 'claude-standard')
        rec = self.router(jev('routine')).store.get(tid, 'qa')
        self.assertTrue(rec['floor_applied'])
        self.assertEqual(rec['classifier_choice'], 'routine')

    def test_card_claimed_during_classification_is_not_changed(self):
        tid = self.task('dev')
        def claim_then_answer(*args):
            with self.connect() as conn:
                kb.claim_task(conn, tid)
            return jev('deep')(*args)
        self.router(claim_then_answer).sweep('b')
        self.assertIsNone(self.get(tid).model_override)
        self.assertEqual(self.router(jev('deep')).store.get(tid, 'dev')['status'], 'too_late')

    def test_todo_card_waiting_on_parent_is_routed_early(self):
        parent = self.task('dev', title='Parent')
        child = self.task('qa', title='Review child', parents=[parent])
        self.assertEqual(self.get(child).status, 'todo')
        self.router(jev('deep')).sweep('b')
        self.assertEqual(self.get(child).model_override, 'claude-deep')

    def test_review_reassignment_reroutes_for_reviewer_and_restores_implementer_route(self):
        seen = []
        tid = self.task('dev')
        router = self.router(jev('routine', seen))
        router.sweep('b')
        self.assertEqual(self.get(tid).model_override, 'claude-routine')
        with self.connect() as conn:
            kb.claim_task(conn, tid)
            self.assertTrue(kb.request_review(conn, tid, summary='done', reviewer='qa', force=True))
        self.assertEqual((self.get(tid).status, self.get(tid).assignee), ('review', 'qa'))
        router.sweep('b')
        # QA's own policy (floor standard) applies to the review run, not the implementer's route.
        self.assertEqual(self.get(tid).model_override, 'claude-standard')
        with self.connect() as conn:
            claimed = kb.claim_review_task(conn, tid)
            self.assertIsNotNone(claimed, 'review claim')
            ok, why = kb.request_changes(conn, tid, reason='fix F1')
            self.assertTrue(ok, why)
        self.assertEqual(self.get(tid).assignee, 'dev')
        router.sweep('b')
        self.assertEqual(self.get(tid).model_override, 'claude-routine')
        self.assertEqual(len(seen), 2)

    def test_reassignment_to_profile_without_routing_clears_our_override(self):
        tid = self.task('dev')
        router = self.router(jev('deep'))
        router.sweep('b')
        with self.connect() as conn:
            kb.assign_task(conn, tid, 'ops')
        router.sweep('b')
        self.assertEqual(kr._override(self.get(tid)), (None, None, None))

    def test_report_joins_decisions_with_card_outcomes(self):
        import report
        self.db = self.root / 'kanban' / 'boards' / 'b' / 'kanban.db'
        self.db.parent.mkdir(parents=True)
        self.store = self.root / 'plugin-data' / 'jev-router' / 'kanban_routes.sqlite3'
        tid = self.task('dev')
        self.router(jev('standard')).sweep('b')
        with self.connect() as conn:
            kb.claim_task(conn, tid)
            kb.complete_task(conn, tid, summary='done')
        rows = report.kanban_outcomes(self.root, 'b')
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['route'], rows[0]['card_status'], rows[0]['runs']), ('standard', 'done', 1))
        summary = report.summarize_kanban(rows)
        self.assertEqual(summary['by_profile_route']['dev / - / standard']['done'], 1)
        self.assertNotIn('Body text', json.dumps(rows))

    def test_classifier_errors_back_off_between_sweeps(self):
        calls = []
        def broken(*args):
            calls.append(1)
            raise TimeoutError('x')
        self.task('dev')
        router = self.router(broken)
        router.sweep('b')
        router.sweep('b')
        self.assertEqual(len(calls), 1)

    def test_mixed_case_reasoning_is_not_mistaken_for_a_pin(self):
        routes = [dict(r, reasoning=r['reasoning'].upper()) for r in ROUTES]
        cfg = self.root / 'profiles' / 'dev' / 'config.yaml'
        data = json.loads(cfg.read_text())
        data['plugins']['entries']['jev-router']['settings']['routes'] = routes
        cfg.write_text(json.dumps(data))
        tid = self.task('dev')
        router = self.router(jev('deep'))
        router.sweep('b')
        router.sweep('b')
        self.assertEqual(self.get(tid).reasoning_effort, 'high')
        self.assertEqual(router.store.get(tid, 'dev')['status'], 'applied')

    def test_invalid_reasoning_makes_policy_invalid_and_writes_nothing(self):
        routes = [dict(r, reasoning='turbo') for r in ROUTES]
        cfg = self.root / 'profiles' / 'dev' / 'config.yaml'
        data = json.loads(cfg.read_text())
        data['plugins']['entries']['jev-router']['settings']['routes'] = routes
        cfg.write_text(json.dumps(data))
        tid = self.task('dev')
        router = self.router(lambda *a: self.fail('classified'))
        router.sweep('b')
        self.assertEqual(kr._override(self.get(tid)), kr.EMPTY)
        rec = router.store.get(tid, 'dev')
        self.assertEqual((rec['status'], rec['attempts']), ('invalid_config', 0))

    def test_reassignment_between_routed_profiles_clears_old_route_first(self):
        tid = self.task('dev')
        router = self.router(jev('routine'))
        router.sweep('b')
        with self.connect() as conn:
            kb.assign_task(conn, tid, 'qa')
        def check_cleared(*args):
            self.assertEqual(kr._override(self.get(tid)), kr.EMPTY)
            return jev('deep')(*args)
        self.router(check_cleared).sweep('b')
        self.assertEqual(self.get(tid).model_override, 'claude-deep')

    def test_disabled_plugin_clears_and_stops_routing(self):
        tid = self.task('dev')
        self.router(jev('deep')).sweep('b')
        cfg = self.root / 'profiles' / 'dev' / 'config.yaml'
        data = json.loads(cfg.read_text())
        data['plugins']['enabled'] = ['other-plugin']
        cfg.write_text(json.dumps(data))
        self.router(lambda *a: self.fail('classified')).sweep('b')
        self.assertEqual(kr._override(self.get(tid)), kr.EMPTY)

    def test_pin_replaces_route_in_report_record(self):
        tid = self.task('dev')
        router = self.router(jev('deep'))
        router.sweep('b')
        with self.connect() as conn:
            kb.set_model_override(conn, tid, 'claude-opus-5-5', 'anthropic')
        router.sweep('b')
        rec = router.store.get(tid, 'dev')
        self.assertEqual(rec['status'], 'pinned')
        self.assertNotIn('route', rec)

    def test_secrets_of_assignee_are_redacted(self):
        seen = []
        with self.connect() as conn:
            tid = kb.create_task(conn, title='Use token SECRETVALUE123456 here', assignee='dev')
        r = kr.KanbanRouter(self.store, self.root, key=lambda: 'fake-key', transport=jev('deep', seen),
                            connect=self.connect, secrets_for=lambda a: ('SECRETVALUE123456',))
        r.sweep('b')
        self.assertNotIn('SECRETVALUE123456', json.dumps(seen))

    def test_observer_reuses_kanban_decision_without_jev_call(self):
        tid = self.task('dev')
        self.router(jev('deep')).sweep('b')
        home = self.root / 'profiles' / 'dev'
        settings = {'routes': ROUTES, 'kanban_routes_db': str(self.store)}
        obs = shadow.Observer(home, settings, lambda: 'fake-key', lambda job: job(),
                              transport=lambda *a: self.fail('classified twice'))
        obs.start(session_id='s', turn_id='t', user_message='work', task_context=f'# Kanban task {tid}\nFix it')
        row = obs.rows()[0]
        self.assertEqual(row['status'], 'kanban_routed')
        self.assertEqual(row['route'], 'deep')
        self.assertEqual(row['kanban_task_id'], tid)
        self.assertEqual(row['recommended_model'], 'claude-deep')


if __name__ == '__main__':
    unittest.main(verbosity=2)
