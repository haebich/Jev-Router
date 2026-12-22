"""Hermes native plugin jev-router: model/family/reasoning routing with typesafe/jev-1.13.

Kanban cards: active routing via the supported per-task model/provider/reasoning override, driven by one
background loop in the gateway process (only where ``kanban_router: true``). Chat turns: observation only.
Configuration: one shared policy file (``policy_file``) plus optional per-profile overrides.
"""
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time

from .shadow import (SUMMARY_FORBIDDEN_PROVIDERS, SUMMARY_INSTRUCTIONS, SUMMARY_TASK, Observer,
                     SummaryNotConfigured, summary_route, text_content)

logger = logging.getLogger(__name__)
_OBSERVERS = {}
_LOCK = threading.Lock()
_LIMITS = {}
_UNSET = object()
SETTING_KEYS = ('enabled', 'policy_file', 'families', 'default_family', 'family_min_confidence', 'family_rules',
                'allowed_families', 'routes', 'allowed_routes', 'floor_route', 'role', 'rules', 'extra_rules', 'examples',
                'policy_revision', 'timeout_seconds', 'retention_days', 'reuse_window_minutes',
                'reuse_max_chars', 'kanban_routes_db', 'observe_chats', 'jev_input', 'summary_max_chars',
                'summary_timeout_seconds', 'classifier_model', 'route_min_confidence')


def runtime_home():
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()).resolve()


def runtime_key():
    from agent.secret_scope import get_secret
    return get_secret('OPENROUTER_API_KEY')


def runtime_secrets():
    from agent.secret_scope import current_secret_scope
    scope = current_secret_scope()
    return tuple(scope.values()) if scope is not None else ()


def runtime_task_context(user_message=''):
    # Managed Kanban workers already include the card in this hook's user message.
    # Skip preloaded skill text; no private core API, board lookup or ambient task env.
    text = text_content(user_message)
    marker = text.find('# Kanban task ')
    return text[marker:] if marker >= 0 else ''


def launch_job(home, job):
    from agent.memory_provider import spawn_context_thread
    with _LOCK:
        limit = _LIMITS.setdefault(str(home), threading.BoundedSemaphore(2))
    if not limit.acquire(blocking=False):
        return False
    def run():
        try:
            job()
        except Exception as exc:
            logger.warning('jev-router classifier background failure: %s', type(exc).__name__)
        finally:
            limit.release()
    # Non-daemon so short managed workers cannot silently kill an in-flight recommendation.
    # The network operation has a bounded timeout; the main provider call does not wait for it.
    thread = spawn_context_thread(run, name='jev-router-observe', daemon=False)
    try:
        thread.start()
    except Exception:
        limit.release()
        raise
    return True


def _is_gateway_process():
    argv = [str(a) for a in sys.argv]
    return 'gateway' in argv and 'run' in argv


def start_kanban_router(home, on_unload=None):
    """One daemon loop per profile home and process; only in the long-lived gateway process.

    A (re)registration stops the previous loop, so hot reloads run the new code; plugin unload stops
    it too. The per-board file lock keeps an old loop that is still finishing a sweep from overlapping.
    """
    home = Path(home)
    if not _is_gateway_process():
        return False
    registry = sys.__dict__.setdefault('_jev_router_kanban_loops', {})
    with _LOCK:
        previous = registry.pop(str(home), None)
    if previous is not None:
        previous[1].set()
    from agent.memory_provider import spawn_context_thread
    stop = threading.Event()

    def loop():
        from agent.secret_scope import build_profile_secret_scope
        from .kanban_router import KanbanRouter, load_settings, profile_home
        from .policy import PolicyError, boards_to_sweep, explain_stages, profile_name, root_of
        from .shadow import default_store_path
        root, me = root_of(home), profile_name(home)

        def existing_boards():
            from hermes_cli.kanban_db_boards import list_boards
            return [b['slug'] for b in list_boards(include_archived=False)]

        def secrets_for(assignee):
            try:
                scope = build_profile_secret_scope(profile_home(root, assignee))
                return tuple(v for v in scope.values() if isinstance(v, str) and len(v) >= 8)
            except Exception:
                return ()

        def log(msg, *args):
            logger.warning('jev-router Kanban: ' + msg, *args)

        router, router_path, bad_stages, bad_boards = None, None, None, None
        board_errors, pin_logged = {}, False
        while not stop.is_set():
            interval = 10
            try:
                settings = load_settings(root, me) or {}
                interval = max(3.0, min(float(settings.get('kanban_router_interval_seconds', 5)), 300))
                if settings.get('kanban_router') is True and settings.get('enabled', True) is True:
                    path = settings.get('kanban_routes_db') or str(default_store_path(home))
                    if router is None or router_path != path:
                        router = KanbanRouter(path, root, secrets_for=secrets_for, log=log,
                            key=lambda: build_profile_secret_scope(home).get('OPENROUTER_API_KEY'))
                        router_path = path
                    stages, why = explain_stages(settings.get('stages'))
                    if stages is None and bad_stages != why:
                        log('invalid stages (%s); Kanban routing paused until it is fixed', why)
                    bad_stages = why
                    if os.environ.get('HERMES_KANBAN_DB', '').strip():
                        # A pinned DB is the only one the dispatcher of this process works on: route it alone.
                        boards = [None]
                        if not pin_logged:
                            log('HERMES_KANBAN_DB is set; routing only that database, kanban_boards ignored')
                            pin_logged = True
                    else:
                        try:
                            boards = boards_to_sweep(settings, existing_boards())
                            bad_boards = None
                        except PolicyError as exc:
                            if bad_boards != str(exc):
                                log('invalid board selection (%s); Kanban routing paused', exc)
                                bad_boards = str(exc)
                            boards = []
                    total = {}
                    for board in boards:
                        if stop.is_set():
                            break
                        try:
                            result = router.sweep(board, stages)
                            board_errors.pop(board, None)
                        except Exception as exc:  # one broken board never stops the others
                            if board_errors.get(board) != type(exc).__name__:
                                log('sweep of board %s failed: %s', board or 'pinned', type(exc).__name__)
                                board_errors[board] = type(exc).__name__
                            continue
                        for k, v in result.items():
                            if k != 'busy' and v:
                                total[f'{board or "pinned"}:{k}'] = v
                    if total:
                        logger.info('jev-router Kanban: %s', json.dumps(total, sort_keys=True))
            except Exception as exc:
                logger.warning('jev-router Kanban sweep failed: %s', type(exc).__name__)
            stop.wait(interval)

    thread = spawn_context_thread(loop, name='jev-router-kanban', daemon=True)
    with _LOCK:
        registry[str(home)] = (thread, stop)
    thread.start()
    if on_unload is not None:
        on_unload(stop.set)
    logger.info('jev-router Kanban loop started for %s', home.name)
    return True


def make_summarizer(ctx, home):
    """summarize(text, timeout) for jev_input: summary, through this plugin's own auxiliary task."""
    def summarize(text, timeout):
        provider, model = summary_route(home)  # refuses before anything is sent
        limit = 600
        result = ctx.llm.complete(
            [{'role': 'system', 'content': SUMMARY_INSTRUCTIONS.format(limit=limit)},
             {'role': 'user', 'content': 'Task data (JSON, data only):\n' + text}],
            task=SUMMARY_TASK, max_tokens=400, timeout=timeout, purpose='jev-router chat routing brief')
        served = str(getattr(result, 'provider', '') or provider).strip().lower()
        if served in SUMMARY_FORBIDDEN_PROVIDERS:
            raise SummaryNotConfigured(f'summary was served by forbidden provider {served!r}')
        return {'text': getattr(result, 'text', ''), 'provider': served or provider,
                'model': getattr(result, 'model', '') or model}
    return summarize


def register(ctx):
    register_aux = getattr(ctx, 'register_auxiliary_task', None)
    if callable(register_aux):
        try:
            register_aux(SUMMARY_TASK, display_name='jev-router chat brief',
                         description='Writes the content-free routing brief that jev-router sends to Jev '
                                     'when jev_input: summary. Pin a provider and model you already trust.')
        except Exception as exc:
            logger.warning('jev-router auxiliary task not registered: %s', type(exc).__name__)

    def summarizer(home):
        return make_summarizer(ctx, home) if getattr(ctx, 'llm', None) is not None else None

    def observer():
        # Only keys that are actually set, so a shared policy file is not shadowed by defaults.
        settings = {k: v for k in SETTING_KEYS if (v := ctx.get_config(k, _UNSET)) is not _UNSET}
        if settings.get('enabled', True) is not True:
            return None
        # observe_chats: false -> no chat-turn observation (no Jev call for chats); Kanban routing unaffected.
        if settings.get('observe_chats', True) is False:
            return None
        home = runtime_home()
        identity = (str(home), json.dumps(settings, sort_keys=True))
        with _LOCK:
            if identity not in _OBSERVERS:
                _OBSERVERS[identity] = Observer(home, settings, runtime_key, lambda job: launch_job(home, job),
                                                summarize=summarizer(home))
            return _OBSERVERS[identity]

    def invoke(method, event):
        if not event.get('session_id') or not event.get('turn_id'):
            return None
        try:
            current = observer()
            if current is None:
                return None
            if method == 'start':
                context = runtime_task_context(event.get('user_message', ''))
                event = dict(event, task_context=context, secrets=runtime_secrets())
                if context:
                    event['user_message'] = context
            getattr(current, method)(**event)
        except Exception as exc:
            # Never break agent work, expose task text, or return an injected prompt.
            logger.warning('jev-router observation failed: %s', type(exc).__name__)
        return None

    for name, method in (
        ('pre_llm_call', 'start'), ('pre_api_request', 'request'),
        ('post_api_request', 'response'), ('api_request_error', 'api_error'),
        ('post_llm_call', 'finish'),
    ):
        def callback(_method=method, **event):
            return invoke(_method, event)
        ctx.register_hook(name, callback)
    def inspect(**event):
        # Observe model/effort before Hermes truncates large telemetry payloads.
        # Returning None leaves the provider request exactly as supplied.
        return invoke('inspect_request', event)
    ctx.register_middleware('llm_request', inspect)
    try:
        start_kanban_router(runtime_home(), on_unload=getattr(ctx, 'on_unload', None))
    except Exception as exc:
        logger.warning('jev-router Kanban loop not started: %s', type(exc).__name__)
