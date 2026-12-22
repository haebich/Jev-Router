"""Uncertain route decisions go one level up (route_min_confidence, 2.5.0). Offline: fake transport, no credentials.
Run with the Hermes venv: HERMES_SRC=<hermes checkout> <hermes venv>/bin/python tests/test_route_confidence.py"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

if os.environ.get('HERMES_SRC'):
    sys.path.insert(0, os.environ['HERMES_SRC'])
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
import kanban_router as kr
import policy as pol
import report
import shadow

LEVELS = (('routine', 'low'), ('standard', 'medium'), ('deep', 'high'))
ROUTES = [{'id': i, 'description': 'd ' + i, 'provider': 'anthropic', 'model': 'claude-' + i, 'reasoning': r}
          for i, r in LEVELS]
BASE = {'routes': ROUTES, 'policy_revision': 't1'}


def policy(stage=None, **extra):
    p, why = pol.explain_policy({**BASE, **extra}, stage)
    assert p is not None, why
    return p


class FakeTransport:
    def __init__(self, choice, confidence):
        self.choice, self.confidence, self.calls = choice, confidence, 0

    def __call__(self, endpoint, key, payload, timeout):
        self.calls += 1
        return {'model': 'typesafe/jev-1.13', 'answers': {'route': {
            'type': 'choice', 'choice': self.choice, 'confidence': self.confidence}}}


def decide(choice, confidence, stage=None, **extra):
    t = FakeTransport(choice, confidence)
    return shadow.jev_decide(policy(stage, **extra), {'task': 'x'}, 'fake-key', t), t


class Decide(unittest.TestCase):
    def check(self, result, route, raised, floor=False):
        self.assertEqual(result['status'], 'recommended')
        self.assertEqual(result['route'], route)
        self.assertIs(result['confidence_raised'], raised)
        self.assertIs(result['floor_applied'], floor)
        self.assertEqual(result['recommended_model'], 'claude-' + route)
        self.assertEqual(result['recommended_reasoning'], dict(LEVELS)[route])

    def test_default_off_changes_nothing(self):
        for choice, _ in LEVELS:
            result, _ = decide(choice, 0.01)
            self.check(result, choice, False)

    def test_uncertain_choice_goes_exactly_one_level_up(self):
        for choice, expected in (('routine', 'standard'), ('standard', 'deep')):
            result, _ = decide(choice, 0.3, route_min_confidence=0.5)
            self.check(result, expected, True)

    def test_strongest_route_stays(self):
        result, _ = decide('deep', 0.3, route_min_confidence=0.5)
        self.check(result, 'deep', False)

    def test_threshold_itself_and_above_are_not_raised(self):
        for confidence in (0.5, 0.9):
            result, _ = decide('standard', confidence, route_min_confidence=0.5)
            self.check(result, 'standard', False)

    def test_ceiling_wins(self):
        for bound in ({'stage': {'id': 's', 'max_route': 'standard'}}, {'allowed_routes': ['routine', 'standard']}):
            result, _ = decide('standard', 0.3, route_min_confidence=0.5, **bound)
            self.check(result, 'standard', False)

    def test_choice_above_ceiling_still_counts_as_bounded(self):
        result, _ = decide('deep', 0.3, stage={'id': 's', 'max_route': 'standard'}, route_min_confidence=0.5)
        self.check(result, 'standard', False, floor=True)

    def test_floor_is_not_stacked_with_the_raise(self):
        result, _ = decide('routine', 0.3, floor_route='standard', route_min_confidence=0.5)
        self.check(result, 'standard', False, floor=True)

    def test_choice_on_the_floor_is_raised(self):
        result, _ = decide('standard', 0.3, floor_route='standard', route_min_confidence=0.5)
        self.check(result, 'deep', True)

    def test_single_offered_route_is_decided_locally(self):
        result, t = decide('routine', 0.1, floor_route='deep', route_min_confidence=0.5)
        self.assertEqual(t.calls, 0)
        self.assertTrue(result['decided_locally'])
        self.check(result, 'deep', False)

    def test_original_answer_is_kept(self):
        result, _ = decide('routine', 0.3, route_min_confidence=0.5)
        self.assertEqual((result['classifier_choice'], result['confidence']), ('routine', 0.3))


class PolicyKey(unittest.TestCase):
    def test_hash_only_changes_when_active(self):
        base = policy()['hash']
        self.assertEqual(policy(route_min_confidence=0)['hash'], base)
        self.assertEqual(policy(route_min_confidence=0.0)['hash'], base)
        self.assertNotEqual(policy(route_min_confidence=0.5)['hash'], base)
        self.assertNotEqual(policy(route_min_confidence=0.5)['hash'], policy(route_min_confidence=0.6)['hash'])

    def test_value_in_policy(self):
        self.assertEqual(policy()['route_min_confidence'], 0)
        for ok in (0, 0.5, 1):
            self.assertEqual(policy(route_min_confidence=ok)['route_min_confidence'], ok)

    def test_precedence_global_profile_settings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'policy.yaml').write_text(json.dumps({
                **BASE, 'route_min_confidence': 0.4, 'profiles': {'ops': {'route_min_confidence': 0.6}, 'qa': {}}}))

            def value(name, **own):
                home = root / 'profiles' / name
                home.mkdir(parents=True, exist_ok=True)
                resolved = pol.resolve_settings({'policy_file': 'policy.yaml', **own}, home)
                return pol.effective_policy(resolved)['route_min_confidence']
            self.assertEqual(value('qa'), 0.4)
            self.assertEqual(value('ops'), 0.6)
            self.assertEqual(value('ops', route_min_confidence=0.2), 0.2)

    def test_invalid_values(self):
        for bad in (-0.1, 1.1, 'abc', '0.5', True, False, None, float('nan'), float('inf')):
            with self.assertRaises(pol.PolicyError, msg=repr(bad)) as cm:
                pol._build({**BASE, 'route_min_confidence': bad})
            self.assertIn('route_min_confidence', str(cm.exception))

    def test_setting_key_and_manifest(self):
        init = (ROOT / '__init__.py').read_text()
        start = init.index('SETTING_KEYS')
        self.assertIn("'route_min_confidence'", init[start:init.index(')', start)])
        manifest = (ROOT / 'plugin.yaml').read_text()
        self.assertIn('version: 2.5.0', manifest)
        self.assertIn('route_min_confidence:', manifest)


class Report(unittest.TestCase):
    def test_counts_and_old_records(self):
        chat = [{'status': 'recommended', 'profile': 'p', 'route': 'deep', **extra}
                for extra in ({'confidence_raised': True}, {'confidence_raised': False}, {})]
        self.assertEqual(report.summarize(chat)['confidence_raised'], 1)
        row = {'decision': 'applied', 'assignee': 'p', 'route': 'deep', 'card_status': 'done', 'work_seconds': None,
               'changes_requested': 0, 'blocked': 0, 'failures': 0}
        cards = [dict(row, confidence_raised=True), dict(row, confidence_raised=None), row]
        self.assertEqual(report.summarize_kanban(cards)['confidence_raised'], 1)


class Kanban(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        home = self.root / 'profiles' / 'dev'
        home.mkdir(parents=True)
        settings = {**BASE, 'enabled': True, 'kanban_routing': True, 'route_min_confidence': 0.5}
        (home / 'config.yaml').write_text(json.dumps(
            {'plugins': {'entries': {'jev-router': {'settings': settings}}}}))

    @contextmanager
    def connect(self, board=None):
        with connect_closing(db_path=self.root / 'kanban.db') as conn:
            yield conn

    def router(self, transport):
        return kr.KanbanRouter(self.root / 'routes.sqlite3', self.root, key=lambda: 'fake-key',
                               transport=transport, connect=self.connect)

    def task(self, **kw):
        with self.connect() as conn:
            return kb.create_task(conn, title='Card', body='b', assignee='dev', **kw)

    def override(self, tid):
        with self.connect() as conn:
            t = kb.get_task(conn, tid)
        return t.model_override, t.provider_override, t.reasoning_effort

    def test_raised_decision_is_applied_and_stable(self):
        tid, t = self.task(), FakeTransport('routine', 0.3)
        router = self.router(t)
        router.sweep('b')
        self.assertEqual(self.override(tid), ('claude-standard', 'anthropic', 'medium'))
        rec = router.store.get(tid, 'dev')
        self.assertEqual((rec['status'], rec['route'], rec['classifier_choice']), ('applied', 'standard', 'routine'))
        self.assertIs(rec['confidence_raised'], True)
        router.sweep('b')
        self.router(t).sweep('b')  # fresh router, same store
        self.assertEqual(t.calls, 1)
        self.assertEqual(self.override(tid), ('claude-standard', 'anthropic', 'medium'))

    def test_cleared_override_is_restored_without_new_call(self):
        tid, t = self.task(), FakeTransport('routine', 0.3)
        router = self.router(t)
        router.sweep('b')
        with self.connect() as conn, conn:
            conn.execute('UPDATE tasks SET model_override=NULL, provider_override=NULL, reasoning_effort=NULL WHERE id=?', (tid,))
        router.sweep('b')
        self.assertEqual(t.calls, 1)
        self.assertEqual(self.override(tid), ('claude-standard', 'anthropic', 'medium'))

    def test_pin_still_wins(self):
        tid, t = self.task(model_override='claude-routine', provider_override='anthropic'), FakeTransport('routine', 0.1)
        self.router(t).sweep('b')
        self.assertEqual(t.calls, 0)
        self.assertEqual(self.override(tid)[0], 'claude-routine')


if __name__ == '__main__':
    unittest.main(verbosity=2)
