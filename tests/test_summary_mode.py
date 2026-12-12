"""Offline tests for the chat summary mode (jev_input: summary). No network, no credentials."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if os.environ.get('HERMES_SRC'):
    sys.path.insert(0, os.environ['HERMES_SRC'])

ROUTES = [{'id': 'standard', 'model': 'm', 'provider': 'p', 'reasoning': 'medium', 'description': 'Normal tasks'},
          {'id': 'deep', 'model': 'm2', 'provider': 'p', 'reasoning': 'high', 'description': 'Hard tasks'}]
RAW = 'Please answer the mail from Erika Mustermann about invoice 4711, token sk-test-SECRETSECRET'


def implementation():
    spec = importlib.util.spec_from_file_location('summary_shadow_under_test', ROOT / 'shadow.py')
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = implementation()


def jev(seen):
    def transport(endpoint, key, payload, timeout):
        seen.append(payload)
        return {'model': 'typesafe/jev-1.13', 'answers': {'route': {
            'type': 'choice', 'choice': 'deep', 'confidence': 0.8}}}
    return transport


def observe(settings, summarize=None, message=RAW, secrets=('sk-test-SECRETSECRET',)):
    seen = []
    with tempfile.TemporaryDirectory() as td:
        kwargs = {'transport': jev(seen)}
        if summarize is not None:
            kwargs['summarize'] = summarize
        observer = mod.Observer(Path(td), {'routes': ROUTES, **settings}, lambda: 'fake-key',
                                lambda job: job(), **kwargs)
        observer.start(session_id='s', turn_id='t', user_message=message, secrets=secrets)
        return observer.rows()[0], seen


class SummaryModeTests(unittest.TestCase):
    def test_default_excerpt_mode_is_unchanged(self):
        row, seen = observe({})
        self.assertEqual(row['status'], 'recommended')
        self.assertEqual(len(seen), 1)
        self.assertIn('Erika Mustermann', seen[0]['state']['task'])
        self.assertNotIn('summary', row.get('jev_input', 'excerpt'))

    def test_summary_mode_sends_only_the_summary(self):
        calls = []

        def summarize(text, timeout):
            calls.append(text)
            return {'text': 'Reply drafting for one customer e-mail; low complexity, no code.',
                    'provider': 'anthropic', 'model': 'small'}
        row, seen = observe({'jev_input': 'summary'}, summarize)
        self.assertEqual(len(calls), 1)
        self.assertIn('Erika Mustermann', calls[0])
        self.assertNotIn('sk-test-SECRETSECRET', calls[0])  # redacted before the summarizer too
        self.assertEqual(len(seen), 1)
        payload = json.dumps(seen[0])
        self.assertNotIn('Erika', payload)
        self.assertNotIn('4711', payload)
        self.assertEqual(seen[0]['state']['task'], 'Reply drafting for one customer e-mail; low complexity, no code.')
        self.assertNotIn('task_context', seen[0]['state'])
        self.assertNotIn('recent_user_context', seen[0]['state'])
        self.assertEqual(row['status'], 'recommended')
        self.assertEqual(row['jev_input'], 'summary')
        self.assertEqual((row['summary_provider'], row['summary_model']), ('anthropic', 'small'))
        self.assertNotIn('Reply drafting', json.dumps(row))  # summary text is not stored

    def test_summary_failure_never_falls_back_to_the_excerpt(self):
        def summarize(text, timeout):
            raise RuntimeError('provider down')
        row, seen = observe({'jev_input': 'summary'}, summarize)
        self.assertEqual(seen, [])
        self.assertEqual(row['status'], 'summary_error')
        self.assertEqual(row['error_code'], 'RuntimeError')

    def test_summary_not_configured_is_not_an_error_but_sends_nothing(self):
        def summarize(text, timeout):
            raise mod.SummaryNotConfigured('auxiliary.jev_router_summary.provider is not set')
        row, seen = observe({'jev_input': 'summary'}, summarize)
        self.assertEqual(seen, [])
        self.assertEqual(row['status'], 'summary_not_configured')

    def test_missing_summarizer_sends_nothing(self):
        row, seen = observe({'jev_input': 'summary'})
        self.assertEqual(seen, [])
        self.assertEqual(row['status'], 'summary_unavailable')

    def test_empty_summary_sends_nothing(self):
        row, seen = observe({'jev_input': 'summary'}, lambda text, timeout: {'text': '  '})
        self.assertEqual(seen, [])
        self.assertEqual(row['status'], 'summary_error')

    def test_summary_output_is_redacted_and_bounded(self):
        long_text = 'Leaks sk-test-SECRETSECRET ' + 'x' * 5000
        row, seen = observe({'jev_input': 'summary', 'summary_max_chars': 200},
                            lambda text, timeout: {'text': long_text})
        task = seen[0]['state']['task']
        self.assertNotIn('sk-test-SECRETSECRET', task)
        self.assertLessEqual(len(task), 200)

    def test_invalid_jev_input_does_not_classify(self):
        row, seen = observe({'jev_input': 'raw'}, lambda text, timeout: {'text': 'x'})
        self.assertEqual(seen, [])
        self.assertEqual(row['status'], 'invalid_config')

    def test_summary_route_requires_a_pinned_non_openrouter_provider(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for config, ok in ((None, False), ({}, False), ({'provider': 'auto'}, False),
                               ({'provider': ''}, False), ({'provider': 'openrouter', 'model': 'x'}, False),
                               ({'provider': 'anthropic', 'model': 'claude-small'}, True)):
                aux = {} if config is None else {'auxiliary': {'jev_router_summary': config}}
                (home / 'config.yaml').write_text(json.dumps(aux))
                with self.subTest(config=config):
                    if ok:
                        self.assertEqual(mod.summary_route(home), ('anthropic', 'claude-small'))
                    else:
                        with self.assertRaises(mod.SummaryNotConfigured):
                            mod.summary_route(home)

    def test_manifest_declares_the_settings(self):
        text = (ROOT / 'plugin.yaml').read_text()
        for key in ('jev_input:', 'summary_max_chars:', 'summary_timeout_seconds:'):
            self.assertIn(key, text)


def load_plugin():
    spec = importlib.util.spec_from_file_location('jev_router_summary_under_test', ROOT / '__init__.py',
                                                  submodule_search_locations=[str(ROOT)])
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    sys.modules['jev_router_summary_under_test'] = plugin
    spec.loader.exec_module(plugin)
    return plugin


class FakeLlm:
    def __init__(self):
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))

        class Result:
            text, provider, model = 'Short brief.', 'anthropic', 'claude-small'
        return Result()


class FakeCtx:
    def __init__(self, config):
        self.config, self.hooks, self.aux_tasks, self.llm = dict(config), {}, [], FakeLlm()

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_hook(self, name, cb):
        self.hooks[name] = cb

    def register_middleware(self, *args, **kwargs):
        pass

    def register_auxiliary_task(self, key, **kwargs):
        self.aux_tasks.append(key)


class PluginWiringTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        self.plugin = load_plugin()
        self.td = tempfile.TemporaryDirectory()
        self.home = Path(self.td.name)
        self.patches = [patch.dict(os.environ, {'HERMES_HOME': str(self.home)}),
                        patch.object(self.plugin, 'start_kanban_router', lambda *a, **k: False)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.td.cleanup()

    def summarizer(self, config_yaml):
        (self.home / 'config.yaml').write_text(json.dumps(config_yaml))
        ctx = FakeCtx({})
        self.plugin.register(ctx)
        return ctx, self.plugin.make_summarizer(ctx, self.home)

    def test_registers_its_own_auxiliary_task(self):
        ctx = FakeCtx({})
        self.plugin.register(ctx)
        self.assertEqual(ctx.aux_tasks, ['jev_router_summary'])

    def test_summarizer_uses_the_registered_task_and_returns_route(self):
        ctx, summarize = self.summarizer({'auxiliary': {'jev_router_summary': {
            'provider': 'anthropic', 'model': 'claude-small'}}})
        result = summarize('{"message": "x"}', 15)
        self.assertEqual(result, {'text': 'Short brief.', 'provider': 'anthropic', 'model': 'claude-small'})
        messages, kwargs = ctx.llm.calls[0]
        self.assertEqual(kwargs['task'], 'jev_router_summary')
        self.assertEqual(kwargs['timeout'], 15)
        self.assertEqual(messages[0]['role'], 'system')
        self.assertIn('"message": "x"', messages[1]['content'])

    def test_summarizer_refuses_without_a_pinned_route(self):
        ctx, summarize = self.summarizer({})
        with self.assertRaises(Exception) as caught:
            summarize('x', 15)
        self.assertEqual(type(caught.exception).__name__, 'SummaryNotConfigured')
        self.assertEqual(ctx.llm.calls, [])

    def test_summarizer_refuses_a_forbidden_provider_reported_after_the_call(self):
        # The route check happens before the call; a provider that changed underneath is still refused.
        ctx, summarize = self.summarizer({'auxiliary': {'jev_router_summary': {
            'provider': 'anthropic', 'model': 'claude-small'}}})
        ctx.llm.complete = lambda messages, **kw: type('R', (), {'text': 't', 'provider': 'openrouter', 'model': 'm'})()
        with self.assertRaises(Exception):
            summarize('x', 15)


if __name__ == '__main__':
    unittest.main(verbosity=2)
