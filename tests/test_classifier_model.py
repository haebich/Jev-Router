"""Configurable classifier model and dated-snapshot acceptance (2.4.0). Offline: fake transport, no credentials.
Run with the Hermes venv: HERMES_SRC=<hermes checkout> <hermes venv>/bin/python tests/test_classifier_model.py"""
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

import policy as pol
import shadow

ROUTES = [{'id': i, 'description': 'd ' + i, 'provider': 'anthropic', 'model': 'claude-' + i, 'reasoning': r}
          for i, r in (('routine', 'low'), ('standard', 'medium'), ('deep', 'high'))]
BASE = {'routes': ROUTES, 'policy_revision': 't1'}


def policy(**extra):
    p, why = pol.explain_policy({**BASE, **extra})
    assert p is not None, why
    return p


class FakeTransport:
    def __init__(self, served):
        self.served = served
        self.payloads = []

    def __call__(self, endpoint, key, payload, timeout):
        self.payloads.append(payload)
        return {'model': self.served,
                'answers': {'route': {'type': 'choice', 'choice': 'standard', 'confidence': 0.8}},
                'usage': {'input_tokens': 10, 'output_tokens': 2}}


def decide(p, served):
    t = FakeTransport(served)
    return shadow.jev_decide(p, {'task': 'x'}, 'fake-key', t), t


class ServedMatches(unittest.TestCase):
    def test_accepted(self):
        for served in ('typesafe/jev-1.13', 'typesafe/jev-1.13-20260917', 'typesafe/jev-1.13-20270115'):
            self.assertTrue(shadow.served_matches('typesafe/jev-1.13', served), served)

    def test_rejected(self):
        for served in ('typesafe/jev-1.14', 'typesafe/jev-1.13.1', 'typesafe/jev-1.130-20260917',
                       'other/jev-1.13', 'other/jev-1.13-20260917', 'typesafe/jev-1.13-20260917-x',
                       'typesafe/jev-1.13x-20260917', 'typesafe/jev-1.13-2026091', '', None, 113, ['typesafe/jev-1.13']):
            self.assertFalse(shadow.served_matches('typesafe/jev-1.13', served), served)

    def test_fixed_list_is_gone(self):
        self.assertFalse(hasattr(shadow, 'CLASSIFIER_SERVED_IDS'))


class Decide(unittest.TestCase):
    def test_new_dated_snapshot_is_accepted(self):
        result, _ = decide(policy(), 'typesafe/jev-1.13-20270115')
        self.assertEqual(result['status'], 'recommended')
        self.assertEqual(result['classifier_served'], 'typesafe/jev-1.13-20270115')

    def test_other_version_is_rejected(self):
        result, _ = decide(policy(), 'typesafe/jev-1.14')
        self.assertEqual(result['status'], 'classifier_error')
        self.assertNotIn('recommended_model', result)

    def test_payload_uses_effective_model(self):
        _, t = decide(policy(), 'typesafe/jev-1.13')
        self.assertEqual(t.payloads[0]['model'], 'typesafe/jev-1.13')
        p = policy(classifier_model='typesafe/jev-1.14')
        result, t = decide(p, 'typesafe/jev-1.14-20280101')
        self.assertEqual(t.payloads[0]['model'], 'typesafe/jev-1.14')
        self.assertEqual(result['status'], 'recommended')
        result, _ = decide(p, 'typesafe/jev-1.13-20260917')
        self.assertEqual(result['status'], 'classifier_error')


class PolicyKey(unittest.TestCase):
    def test_default(self):
        self.assertEqual(policy()['classifier'], 'typesafe/jev-1.13')
        self.assertEqual(pol.CLASSIFIER_MODEL, 'typesafe/jev-1.13')

    def test_hash_changes_with_model(self):
        self.assertNotEqual(policy()['hash'], policy(classifier_model='typesafe/jev-1.14')['hash'])
        self.assertEqual(policy()['hash'], policy(classifier_model='typesafe/jev-1.13')['hash'])

    def test_profile_override_in_policy_file_and_settings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / 'profiles' / 'ops'
            home.mkdir(parents=True)
            (root / 'policy.yaml').write_text(json.dumps({
                **BASE, 'classifier_model': 'typesafe/jev-1.13',
                'profiles': {'ops': {'classifier_model': 'typesafe/jev-1.14'}, 'qa': {}}}))
            resolved = pol.resolve_settings({'policy_file': 'policy.yaml'}, home)
            self.assertEqual(pol.effective_policy(resolved)['classifier'], 'typesafe/jev-1.14')
            qa = root / 'profiles' / 'qa'
            qa.mkdir()
            self.assertEqual(pol.effective_policy(pol.resolve_settings({'policy_file': 'policy.yaml'}, qa))['classifier'],
                             'typesafe/jev-1.13')
            own = pol.resolve_settings({'policy_file': 'policy.yaml', 'classifier_model': 'typesafe/jev-2.0'}, home)
            self.assertEqual(pol.effective_policy(own)['classifier'], 'typesafe/jev-2.0')

    def test_invalid_values(self):
        for bad in ('typesafe/jev-1.13-20260917', 'jev', '', 123, 'typesafe/' + 'j' * 92, 'Typesafe/Jev-1.13',
                    'typesafe/jev 1.13'):
            with self.assertRaises(pol.PolicyError, msg=repr(bad)) as cm:
                pol.classifier_model_of({'classifier_model': bad})
            self.assertIn('classifier_model', str(cm.exception))
            p, why = pol.explain_policy({**BASE, 'classifier_model': bad})
            self.assertIsNone(p, repr(bad))
            self.assertIn('classifier_model', why)
        self.assertEqual(len('typesafe/' + 'j' * 92), 101)
        self.assertEqual(pol.classifier_model_of({'classifier_model': 'a/' + 'b' * 98}), 'a/' + 'b' * 98)

    def test_setting_keys_and_manifest(self):
        init = (ROOT / '__init__.py').read_text()
        self.assertIn("'classifier_model'", init[init.index('SETTING_KEYS'):init.index(')', init.index('SETTING_KEYS'))])
        self.assertIn('classifier_model:', (ROOT / 'plugin.yaml').read_text())


if __name__ == '__main__':
    unittest.main(verbosity=2)
