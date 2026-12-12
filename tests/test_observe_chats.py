"""Offline tests for the observe_chats setting. No network, no credentials."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if os.environ.get('HERMES_SRC'):
    sys.path.insert(0, os.environ['HERMES_SRC'])


def load_plugin():
    spec = importlib.util.spec_from_file_location('jev_router_under_test', ROOT / '__init__.py',
                                                  submodule_search_locations=[str(ROOT)])
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules['jev_router_under_test'] = mod
    spec.loader.exec_module(mod)
    return mod


mod = load_plugin()


class FakeCtx:
    def __init__(self, config):
        self.config = dict(config)
        self.hooks = {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_hook(self, name, cb):
        self.hooks[name] = cb

    def register_middleware(self, *args, **kwargs):
        pass


def run_turn(config):
    mod._OBSERVERS.clear()
    created = []

    class SpyObserver:
        def __init__(self, *args, **kwargs):
            created.append(self)

        def start(self, **event):
            pass

    with tempfile.TemporaryDirectory() as td, \
            patch.dict(os.environ, {'HERMES_HOME': td}), \
            patch.object(mod, 'Observer', SpyObserver), \
            patch.object(mod, 'start_kanban_router', lambda *a, **k: False), \
            patch.object(mod, 'runtime_task_context', lambda message: ''), \
            patch.object(mod, 'runtime_secrets', lambda: ()):
        ctx = FakeCtx(config)
        mod.register(ctx)
        ctx.hooks['pre_llm_call'](session_id='s', turn_id='t', user_message='hello', model='m')
    return created


class ObserveChatsTests(unittest.TestCase):
    def test_default_still_observes_chats(self):
        self.assertEqual(len(run_turn({})), 1)

    def test_observe_chats_false_creates_no_observer(self):
        self.assertEqual(len(run_turn({'observe_chats': False})), 0)

    def test_observe_chats_true_observes(self):
        self.assertEqual(len(run_turn({'observe_chats': True})), 1)

    def test_setting_is_declared_in_manifest(self):
        self.assertIn('observe_chats:', (ROOT / 'plugin.yaml').read_text())


if __name__ == '__main__':
    unittest.main(verbosity=2)
