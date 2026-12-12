"""Families, stage rules and shared policy file — against a real temporary Hermes Kanban DB. No network.
Run with the Hermes venv: HERMES_SRC=<hermes checkout> <hermes venv>/bin/python tests/test_families_stages.py"""
from contextlib import contextmanager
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

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
import kanban_router as kr
import policy as pol
import shadow

FAMILIES = [{'id': 'anthropic', 'description': 'Claude: large codebases, reviews'},
            {'id': 'openai', 'description': 'GPT: precise edits, tests'}]
ROUTES = [{'id': i, 'description': 'd ' + i, 'models': {
    'anthropic': {'provider': 'anthropic', 'model': 'claude-' + i, 'reasoning': r},
    'openai': {'provider': 'openai-codex', 'model': 'gpt-' + i, 'reasoning': r}}}
    for i, r in (('routine', 'low'), ('standard', 'medium'), ('deep', 'high'), ('expert', 'high'))]
STAGES = [
    {'id': 'review-a', 'match': r'\bReview 3a\b', 'families': ['anthropic'], 'floor': 'standard'},
    {'id': 'review-b', 'match': r'\bReview 3b\b', 'families': ['openai'], 'floor': 'standard'},
    {'id': 'gate', 'match': r'Ship-Gate', 'floor': 'standard'},
    {'id': 'consolidate', 'match': r'Konsolidierung', 'floor': 'deep', 'max_route': 'deep',
     'families': ['anthropic']},
]


def jev(route, family=None, route_conf=0.9, family_conf=0.9, seen=None):
    def transport(endpoint, key, payload, timeout):
        if seen is not None:
            seen.append(payload)
        answers = {}
        if 'route' in payload['questions']:
            answers['route'] = {'type': 'choice', 'choice': route, 'confidence': route_conf}
        if 'family' in payload['questions']:
            answers['family'] = {'type': 'choice', 'choice': family, 'confidence': family_conf}
        return {'model': 'typesafe/jev-1.13', 'answers': answers}
    return transport


class FamilyStageTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.db = self.root / 'kanban.db'
        self.store = self.root / 'plugin-data' / 'jev-router' / 'kanban_routes.sqlite3'
        self.policy = self.root / 'routing-policy.yaml'
        self.policy.write_text(json.dumps({
            'policy_revision': 'pT', 'families': FAMILIES, 'default_family': 'anthropic',
            'family_min_confidence': 0.3, 'routes': ROUTES, 'stages': STAGES,
            'profiles': {'dev': {'role': 'Developer'}, 'qa': {'role': 'QA', 'floor_route': 'standard'},
                         'ops': {'role': 'Ops', 'allowed_families': ['anthropic']}}}))
        for name in ('dev', 'qa', 'ops'):
            self.profile(name, {'enabled': True, 'kanban_routing': True, 'policy_file': 'routing-policy.yaml'})

    def tearDown(self):
        self.td.cleanup()

    def profile(self, name, settings):
        home = self.root / 'profiles' / name
        home.mkdir(parents=True, exist_ok=True)
        (home / 'config.yaml').write_text(json.dumps({'plugins': {'entries': {'jev-router': {'settings': settings}}}}))

    @contextmanager
    def connect(self, board=None):
        with connect_closing(db_path=self.db) as conn:
            yield conn

    def router(self, transport):
        return kr.KanbanRouter(self.store, self.root, key=lambda: 'fake-key', transport=transport, connect=self.connect)

    def stages(self):
        return pol.validate_stages(kr.load_settings(self.root, 'qa')['stages'])

    def task(self, assignee, title):
        with self.connect() as conn:
            return kb.create_task(conn, title=title, body='body', assignee=assignee)

    def override(self, tid):
        with self.connect() as conn:
            return kr._override(kb.get_task(conn, tid))

    # -- policy file -------------------------------------------------------------------------
    def test_policy_file_supplies_routes_and_profile_section(self):
        s = kr.load_settings(self.root, 'qa')
        self.assertEqual((s['role'], s['floor_route'], s['policy_revision']), ('QA', 'standard', 'pT'))
        self.assertTrue(s['kanban_routing'])

    def test_profile_settings_override_policy_file(self):
        self.profile('dev', {'enabled': True, 'kanban_routing': True, 'policy_file': 'routing-policy.yaml',
                             'role': 'Local role'})
        self.assertEqual(kr.load_settings(self.root, 'dev')['role'], 'Local role')

    def test_missing_policy_file_means_do_nothing(self):
        self.profile('dev', {'enabled': True, 'kanban_routing': True, 'policy_file': 'missing.yaml'})
        self.assertIsNone(kr.load_settings(self.root, 'dev'))
        tid = self.task('dev', 'Umsetzung X')
        self.router(lambda *a: self.fail('classified')).sweep('b', self.stages())
        self.assertEqual(self.override(tid), kr.EMPTY)

    # -- families ----------------------------------------------------------------------------
    def test_jev_picks_route_and_family(self):
        seen = []
        tid = self.task('dev', 'Umsetzung: Glue-Feld birthDate')
        self.router(jev('standard', 'openai', seen=seen)).sweep('b', self.stages())
        self.assertEqual(self.override(tid), ('gpt-standard', 'openai-codex', 'medium'))
        self.assertEqual(set(seen[0]['questions']), {'route', 'family'})
        rec = kr.RouteStore(self.store).get(tid, 'dev')
        self.assertEqual((rec['route'], rec['family'], rec['stage']), ('standard', 'openai', None))

    def test_low_family_confidence_uses_default_family(self):
        tid = self.task('dev', 'Umsetzung: irgendwas')
        self.router(jev('deep', 'openai', family_conf=0.1)).sweep('b', self.stages())
        self.assertEqual(self.override(tid), ('claude-deep', 'anthropic', 'high'))
        rec = kr.RouteStore(self.store).get(tid, 'dev')
        self.assertTrue(rec['family_default_applied'])
        self.assertEqual(rec['family_choice'], 'openai')

    def test_profile_allowed_families_skip_family_question(self):
        seen = []
        tid = self.task('ops', 'Alerts prüfen')
        self.router(jev('deep', 'openai', seen=seen)).sweep('b', self.stages())
        self.assertEqual(set(seen[0]['questions']), {'route'})
        self.assertEqual(self.override(tid)[1], 'anthropic')

    # -- stages ------------------------------------------------------------------------------
    def test_review_stages_get_different_families_and_floor(self):
        seen = []
        a = self.task('qa', 'SFE-1: Review 3a')
        b = self.task('qa', 'SFE-1: Review 3b')
        self.router(jev('routine', 'anthropic', seen=seen)).sweep('b', self.stages())
        self.assertEqual(self.override(a), ('claude-standard', 'anthropic', 'medium'))
        self.assertEqual(self.override(b), ('gpt-standard', 'openai-codex', 'medium'))
        for payload in seen:  # family fixed by the stage: only the route is asked, from the floor up
            self.assertEqual(set(payload['questions']), {'route'})
            self.assertNotIn('routine', payload['questions']['route']['criteria'])
        self.assertEqual(kr.RouteStore(self.store).get(b, 'qa')['stage'], 'review-b')

    def test_stage_with_single_route_and_family_is_decided_without_jev(self):
        tid = self.task('qa', 'SFE-1: Konsolidierung 3c')
        self.router(lambda *a: self.fail('classified')).sweep('b', self.stages())
        self.assertEqual(self.override(tid), ('claude-deep', 'anthropic', 'high'))
        rec = kr.RouteStore(self.store).get(tid, 'qa')
        self.assertTrue(rec['decided_locally'])

    def test_gate_never_below_standard_but_family_free(self):
        tid = self.task('dev', 'SFE-1: Ship-Gate Stufe 6')
        self.router(jev('routine', 'openai')).sweep('b', self.stages())
        self.assertEqual(self.override(tid), ('gpt-standard', 'openai-codex', 'medium'))

    def test_assignee_filter_on_stage(self):
        stages = pol.validate_stages([{'id': 'x', 'match': 'Review', 'assignees': ['qa'], 'floor': 'expert'}])
        tid = self.task('dev', 'Review something')
        self.router(jev('routine', 'anthropic')).sweep('b', stages)
        self.assertEqual(self.override(tid)[0], 'claude-routine')

    def test_restored_decision_after_review_roundtrip_keeps_family(self):
        seen = []
        tid = self.task('dev', 'Umsetzung Y')
        router = self.router(jev('standard', 'openai', seen=seen))
        router.sweep('b', self.stages())
        with self.connect() as conn:
            kb.claim_task(conn, tid)
            self.assertTrue(kb.request_review(conn, tid, summary='done', reviewer='qa', force=True))
        router.sweep('b', self.stages())
        with self.connect() as conn:
            self.assertIsNotNone(kb.claim_review_task(conn, tid))
            ok, why = kb.request_changes(conn, tid, reason='fix')
            self.assertTrue(ok, why)
        router.sweep('b', self.stages())
        self.assertEqual(self.override(tid), ('gpt-standard', 'openai-codex', 'medium'))
        self.assertEqual(len(seen), 2)  # implementer once, reviewer once; no re-classification on return

    def test_legacy_record_without_family_is_restored(self):
        tid = self.task('dev', 'Umsetzung Z')
        with self.connect() as conn:
            kb.set_model_override(conn, tid, 'claude-deep', 'anthropic')
            kb.set_reasoning_effort(conn, tid, 'high')
        kr.RouteStore(self.store).put(tid, 'dev', 'b', 'applied', {
            'route': 'deep', 'recommended_model': 'claude-deep', 'recommended_provider': 'anthropic',
            'recommended_reasoning': 'high'})
        self.router(lambda *a: self.fail('classified')).sweep('b', self.stages())
        self.assertEqual(self.override(tid), ('claude-deep', 'anthropic', 'high'))

    def test_pin_still_wins_over_stage(self):
        with self.connect() as conn:
            tid = kb.create_task(conn, title='SFE-1: Review 3b', assignee='qa',
                                 model_override='claude-opus-5-5', provider_override='anthropic')
        self.router(lambda *a: self.fail('classified')).sweep('b', self.stages())
        self.assertEqual(self.override(tid)[0], 'claude-opus-5-5')

    # -- review fixes ------------------------------------------------------------------------
    def test_invalid_stages_pause_routing_and_clear_own_override(self):
        tid = self.task('dev', 'Umsetzung A')
        self.router(jev('deep', 'anthropic')).sweep('b', self.stages())
        self.assertEqual(self.override(tid)[0], 'claude-deep')
        new = self.task('qa', 'SFE-1: Review 3b')
        self.router(lambda *a: self.fail('classified')).sweep('b', None)  # validate_stages() returned None
        self.assertEqual(self.override(tid), kr.EMPTY)
        self.assertEqual(self.override(new), kr.EMPTY)
        self.assertEqual(kr.RouteStore(self.store).get(new, 'qa')['status'], 'invalid_config')

    def test_half_written_policy_file_is_rejected(self):
        data = json.loads(self.policy.read_text())
        data['required_sections'] = ['families', 'routes', 'stages', 'profiles']
        del data['profiles'], data['stages']
        self.policy.write_text(json.dumps(data))
        self.assertIsNone(kr.load_settings(self.root, 'qa'))

    def test_profile_not_listed_in_policy_file_is_rejected(self):
        self.profile('stranger', {'enabled': True, 'kanban_routing': True, 'policy_file': 'routing-policy.yaml'})
        self.assertIsNone(kr.load_settings(self.root, 'stranger'))

    def test_stage_families_intersect_with_profile_allowed_families(self):
        tid = self.task('ops', 'SFE-1: Review 3b')  # ops: anthropic only, stage: openai only
        self.router(lambda *a: self.fail('classified')).sweep('b', self.stages())
        self.assertEqual(self.override(tid), kr.EMPTY)
        self.assertEqual(kr.RouteStore(self.store).get(tid, 'ops')['status'], 'invalid_config')

    def test_stage_board_filter_applies_in_sweep(self):
        stages = pol.validate_stages([{'id': 'web-review', 'match': 'Review', 'boards': ['web'],
                                       'families': ['openai'], 'floor': 'standard'}])
        a = self.task('qa', 'Review X')
        self.router(jev('deep', 'anthropic')).sweep('web', stages)
        self.assertEqual(self.override(a)[1], 'openai-codex')
        self.assertEqual(kr.RouteStore(self.store).get(a, 'qa')['stage'], 'web-review')
        b = self.task('qa', 'Review Y')
        self.router(jev('deep', 'anthropic')).sweep('ops', stages)
        self.assertEqual(self.override(b)[1], 'anthropic')

    def test_local_decision_needs_no_key(self):
        tid = self.task('qa', 'SFE-1: Konsolidierung 3c')
        kr.KanbanRouter(self.store, self.root, key=lambda: None, transport=lambda *a: self.fail('classified'),
                        connect=self.connect).sweep('b', self.stages())
        self.assertEqual(self.override(tid), ('claude-deep', 'anthropic', 'high'))

    def test_stage_assignee_filter_is_case_insensitive_and_empty_lists_invalid(self):
        stages = pol.validate_stages([{'id': 'x', 'match': 'Review', 'assignees': ['QA'], 'floor': 'expert'}])
        self.assertEqual(pol.match_stage(stages, 'Review', 'qa')['id'], 'x')
        self.assertIsNone(pol.validate_stages([{'id': 'x', 'match': 'a', 'families': []}]))


class BoardTests(unittest.TestCase):
    def test_default_is_all_boards(self):
        self.assertEqual(pol.board_selection({}), 'all')
        self.assertEqual(pol.boards_to_sweep({}, ['default', 'ops', 'web']), ['default', 'ops', 'web'])

    def test_legacy_single_board_still_works(self):
        self.assertEqual(pol.boards_to_sweep({'kanban_board': 'ops'}, ['default', 'ops']), ['ops'])

    def test_list_and_star_and_missing_boards(self):
        self.assertEqual(pol.boards_to_sweep({'kanban_boards': ['web', 'gone']}, ['default', 'web']), ['web'])
        self.assertEqual(pol.boards_to_sweep({'kanban_boards': '*'}, ['a', 'b']), ['a', 'b'])
        self.assertEqual(pol.boards_to_sweep({'kanban_boards': 'web', 'kanban_board': 'ops'}, ['ops', 'web']), ['web'])
        with self.assertRaises(pol.PolicyError):
            pol.board_selection({'kanban_boards': []})

    def test_gui_list_all_and_bad_slugs(self):
        self.assertEqual(pol.board_selection({'kanban_boards': ['all']}), 'all')
        self.assertEqual(pol.board_selection({'kanban_boards': ['ops', '*']}), 'all')
        for bad in ('', ' ', ['x y'], ['../etc']):
            with self.subTest(bad=bad), self.assertRaises(pol.PolicyError):
                pol.board_selection({'kanban_boards': bad})

    def test_stage_board_filter(self):
        stages = pol.validate_stages([{'id': 'a', 'match': 'Review', 'boards': ['Web'], 'floor': 'deep'},
                                      {'id': 'b', 'match': 'Review'}])
        self.assertEqual(pol.match_stage(stages, 'Review', 'qa', 'web')['id'], 'a')
        self.assertEqual(pol.match_stage(stages, 'Review', 'qa', 'ops')['id'], 'b')
        self.assertEqual(pol.match_stage(stages, 'Review', 'qa', None)['id'], 'b')

    def test_errors_name_the_key(self):
        _, why = pol.explain_policy({'families': FAMILIES, 'routes': ROUTES, 'floor_route': 'ultra'})
        self.assertIn('floor_route', why)
        _, why = pol.explain_stages([{'id': 'x', 'match': '('}])
        self.assertIn('stages[x].match', why)
        _, why = pol.explain_stages([{'id': 'x', 'match': 'a', 'flor': 'deep'}])
        self.assertIn('unknown keys', why)


class ValidationTests(unittest.TestCase):
    def test_route_missing_a_family_target_is_invalid(self):
        routes = [dict(ROUTES[0], models={'anthropic': ROUTES[0]['models']['anthropic']})]
        self.assertIsNone(pol.effective_policy({'families': FAMILIES, 'routes': routes}))

    def test_legacy_routes_need_single_family_mode(self):
        legacy = [{'id': 'a', 'model': 'm', 'provider': 'p', 'reasoning': 'low', 'description': 'x'}]
        self.assertIsNotNone(pol.effective_policy({'routes': legacy}))
        self.assertIsNone(pol.effective_policy({'families': FAMILIES, 'routes': legacy}))

    def test_invalid_stage_config_is_rejected(self):
        for bad in ([{'id': 'x', 'match': '('}], [{'id': 'x'}], [{'id': 'x', 'match': 'a', 'families': 'openai'}],
                    [{'id': 'x', 'match': 'a'}, {'id': 'x', 'match': 'b'}]):
            with self.subTest(bad=bad):
                self.assertIsNone(pol.validate_stages(bad))

    def test_stage_referencing_unknown_family_or_route_invalidates_policy(self):
        settings = {'families': FAMILIES, 'routes': ROUTES}
        for stage in ({'id': 's', 'families': ['mistral']}, {'id': 's', 'floor': 'ultra'}):
            with self.subTest(stage=stage):
                self.assertIsNone(pol.effective_policy(settings, stage))

    def test_family_question_text_carries_descriptions_only_for_usable_families(self):
        p = pol.effective_policy({'families': FAMILIES, 'routes': ROUTES, 'allowed_families': ['openai']})
        self.assertEqual(p['families'], ['openai'])
        self.assertEqual(list(p['family_criteria']), ['openai'])

    def test_extra_rules_are_appended_to_shared_rules(self):
        p = pol.effective_policy({'families': FAMILIES, 'routes': ROUTES, 'rules': ['RULE-ONE'],
                                  'extra_rules': ['RULE-TWO']})
        self.assertLess(p['instructions'].index('- RULE-ONE'), p['instructions'].index('- RULE-TWO'))

    def test_decision_has_no_task_text(self):
        p = pol.effective_policy({'families': FAMILIES, 'routes': ROUTES})
        d = shadow.jev_decide(p, {'task': 'SECRET TASK TEXT'}, 'k', jev('deep', 'openai'))
        self.assertNotIn('SECRET TASK TEXT', json.dumps(d))
        self.assertEqual((d['recommended_model'], d['family']), ('gpt-deep', 'openai'))

    def test_shipped_examples_validate(self):
        import re
        import subprocess
        doc = (ROOT / 'docs' / 'POLICY.md').read_text()
        minimal = re.search(r'## Complete minimal example\s+```yaml\n(.*?)```', doc, re.S).group(1)
        with tempfile.TemporaryDirectory() as td:
            mini = Path(td) / 'minimal.yaml'
            mini.write_text(minimal)
            for f in (ROOT / 'examples' / 'policy.example.yaml', mini):
                r = subprocess.run([sys.executable, str(ROOT / 'validate.py'), '--policy', str(f)],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
