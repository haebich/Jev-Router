"""Automatic Kanban card routing (active).

Jev picks a profile-allowed route (and model family) for each card, narrowed by the first matching
board stage rule (title regex -> allowed families, route floor/ceiling); the card's per-task model/provider/reasoning
override is written BEFORE the dispatcher claims it. Hermes builds the worker from those supported
per-task fields (gateway/session_kanban.py). Chat turns are not changed by this module.

Rules: human/agent pins are never overwritten; a claimed card is never touched; a Jev failure leaves
the profile default (no invented route); every override write is one conditional transaction; decisions
are recorded for later evaluation without task text.
"""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

try:
    from .shadow import jev_decide, post_json, redact
    from .policy import PLUGIN_ID, effective_policy, match_stage, resolve_settings, route_target
except ImportError:  # script/test usage outside the plugin package
    from shadow import jev_decide, post_json, redact
    from policy import PLUGIN_ID, effective_policy, match_stage, resolve_settings, route_target

# Claimable first: a todo card waiting on parents must not delay a card that is about to be claimed.
ACTIVE_STATUSES = ('ready', 'review', 'todo')
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 30
EMPTY = (None, None, None)


class RouteStore:
    """One decision per (card, assignee): a card can pass implementer -> reviewer -> implementer."""
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        old_umask = os.umask(0o077)  # -wal/-shm sidecars inherit 0600
        try:
            with closing(self.connect()) as db, db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE IF NOT EXISTS decisions (task_id TEXT NOT NULL, assignee TEXT NOT NULL, '
                           'board TEXT, status TEXT, attempts INTEGER NOT NULL DEFAULT 0, created REAL, '
                           'updated REAL, data TEXT NOT NULL, PRIMARY KEY (task_id, assignee))')
        finally:
            os.umask(old_umask)
        self.path.chmod(0o600)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _row(r):
        return dict(json.loads(r['data']), task_id=r['task_id'], board=r['board'], assignee=r['assignee'],
                    status=r['status'], attempts=r['attempts'], created=r['created'], updated=r['updated'])

    def get(self, task_id, assignee=None):
        with closing(self.connect()) as db:
            if assignee is None:
                row = db.execute('SELECT * FROM decisions WHERE task_id=? ORDER BY updated DESC LIMIT 1',
                                 (task_id,)).fetchone()
            else:
                row = db.execute('SELECT * FROM decisions WHERE task_id=? AND assignee=?',
                                 (task_id, assignee)).fetchone()
        return self._row(row) if row else None

    def for_task(self, task_id):
        with closing(self.connect()) as db:
            return [self._row(r) for r in db.execute('SELECT * FROM decisions WHERE task_id=?', (task_id,))]

    def all(self):
        with closing(self.connect()) as db:
            return [self._row(r) for r in db.execute('SELECT * FROM decisions ORDER BY created')]

    def put(self, task_id, assignee, board, status, data, attempt=False, replace=False, reset_attempts=False):
        """replace=True drops older fields (a pin must not keep the previous route in the report)."""
        now = time.time()
        with closing(self.connect()) as db, db:
            old = db.execute('SELECT attempts, data, created FROM decisions WHERE task_id=? AND assignee=?',
                             (task_id, assignee)).fetchone()
            merged = dict({} if (replace or not old) else json.loads(old['data']), **data)
            attempts = (0 if (reset_attempts or not old) else old['attempts']) + (1 if attempt else 0)
            db.execute('INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(task_id, assignee) DO UPDATE SET '
                       'status=excluded.status, attempts=excluded.attempts, updated=excluded.updated, '
                       'data=excluded.data', (task_id, assignee, board, status, attempts,
                                              old['created'] if old else now, now,
                                              json.dumps(merged, ensure_ascii=False)))


def _norm(model, provider, reasoning):
    """Compare overrides the way Hermes stores them (stripped; reasoning lower-cased)."""
    def clean(v):
        v = str(v).strip() if v is not None else ''
        return v or None
    reasoning = clean(reasoning)
    return (clean(model), clean(provider), reasoning.lower() if reasoning else None)


def _override(task):
    return _norm(task.model_override, task.provider_override, task.reasoning_effort)


def _route_override(decision):
    return _norm(decision.get('recommended_model'), decision.get('recommended_provider'),
                 decision.get('recommended_reasoning'))


def profile_home(root, assignee):
    """Home of a profile by name; 'default' is the installation root itself."""
    root = Path(root)
    return root if assignee == 'default' else root / 'profiles' / str(assignee)


def load_settings(root, assignee):
    """Read-only, resolved plugin settings of a profile (shared policy file merged in).

    None = config or policy file unreadable right now (caller must not act); {} = plugin absent/disabled
    for the profile; else the settings dict.
    """
    home = profile_home(root, assignee)
    path = home / 'config.yaml'
    if not path.is_file():
        return {}
    try:
        try:
            from utils import fast_safe_load
        except ImportError:  # tests outside the Hermes tree
            import yaml
            fast_safe_load = yaml.safe_load
        cfg = fast_safe_load(path.read_text(encoding='utf-8-sig')) or {}
    except Exception:
        return None
    if not isinstance(cfg, dict):
        return None
    plugins = cfg.get('plugins') or {}
    if not isinstance(plugins, dict):
        return {}
    enabled_list = plugins.get('enabled')
    if isinstance(enabled_list, list) and PLUGIN_ID not in enabled_list:
        return {}  # `hermes plugins disable` is an off switch for routing too
    disabled_list = plugins.get('disabled')
    if isinstance(disabled_list, list) and PLUGIN_ID in disabled_list:
        return {}
    settings = ((plugins.get('entries') or {}).get(PLUGIN_ID) or {}).get('settings')
    if not isinstance(settings, dict) or not settings:
        return {}
    return resolve_settings(settings, home)


def routing_enabled(settings):
    return bool(settings) and settings.get('enabled', True) is True and settings.get('kanban_routing') is True


def _default_connect(board):
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli import kanban_db
    if not Path(kanban_db.kanban_db_path(board=board)).is_file():
        raise FileNotFoundError('kanban board does not exist')  # never auto-create a mistyped board
    return connect_closing(board=board)


class KanbanRouter:
    def __init__(self, store_path, root, key, transport=post_json, connect=_default_connect, kb=None,
                 secrets_for=None, log=None):
        self.store = RouteStore(store_path)
        self.root = Path(root)
        self.key = key
        self.transport = transport
        self.connect = connect
        self.secrets_for = secrets_for or (lambda assignee: ())
        self.log = log
        if kb is None:
            from hermes_cli import kanban_db as kb
        self.kb = kb

    @contextmanager
    def _lock(self, board):
        # Per board, not per store file: two routers on one board would fight over overrides.
        path = self.store.path.parent / f'kanban-{board or "current"}.lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True
        finally:
            os.close(fd)

    def sweep(self, board, stages=()):
        counts = {}
        with self._lock(board) as owned:
            if not owned:
                return {'busy': True}
            key = self.key()
            with self.connect(board) as conn:
                tasks = [t for status in ACTIVE_STATUSES for t in self.kb.list_tasks(conn, status=status)]
                for task in tasks:
                    try:
                        outcome = self._route(conn, board, task, key, stages)
                    except Exception as exc:  # one bad card never stops the sweep
                        outcome = 'card_error'
                        if self.log:
                            self.log('card %s routing failed: %s', task.id, type(exc).__name__)
                    if outcome:
                        counts[outcome] = counts.get(outcome, 0) + 1
        return counts

    def _write(self, conn, task, expected, override):
        """Atomically replace *expected* by *override*: only while unclaimed, still assigned to the same
        profile and nobody changed the override meanwhile. Model, provider and reasoning land together."""
        model, provider, reasoning = override
        reasoning = self.kb.normalize_reasoning_effort(reasoning)  # raises before anything is written
        exp_model, exp_provider, exp_reasoning = expected
        marks = ','.join('?' * len(ACTIVE_STATUSES))
        with self.kb.write_txn(conn):
            rows = conn.execute(
                'UPDATE tasks SET model_override=?, provider_override=?, reasoning_effort=? '
                f'WHERE id=? AND assignee=? AND status IN ({marks}) AND claim_lock IS NULL '
                "AND COALESCE(TRIM(model_override), '') = ? AND COALESCE(TRIM(provider_override), '') = ? "
                "AND COALESCE(LOWER(TRIM(reasoning_effort)), '') = ?",
                (model, provider, reasoning, task.id, task.assignee, *ACTIVE_STATUSES,
                 exp_model or '', exp_provider or '', exp_reasoning or '')).rowcount
            if rows != 1:
                return False
            self.kb._append_event(conn, task.id, 'model_override_set',
                                  {'model': model, 'provider': provider, 'by': PLUGIN_ID})
            self.kb._append_event(conn, task.id, 'reasoning_effort_set',
                                  {'reasoning_effort': reasoning, 'by': PLUGIN_ID})
        try:
            self.kb.notify_task_updated(conn, task.id, ('model_override', 'provider_override', 'reasoning_effort'))
        except Exception:
            pass
        return True

    def _route(self, conn, board, task, key, stages=()):
        if not task.assignee:
            return None
        settings = load_settings(self.root, task.assignee)
        if settings is None:
            return None  # unreadable config (e.g. mid-write): do nothing this round
        current = _override(task)
        ours = {_route_override(d) for d in self.store.for_task(task.id) if d['status'] == 'applied'}
        enabled = routing_enabled(settings)
        rec = self.store.get(task.id, task.assignee)
        if any(current) and current not in ours:
            # Set by a human or an agent (kanban_create model=...): an explicit pin always wins.
            if enabled and (rec is None or rec['status'] != 'pinned' or rec.get('pinned') != list(current)):
                self.store.put(task.id, task.assignee, board, 'pinned',
                               {'pinned': list(current), 'decided_at': time.time()}, replace=True)
                return 'pinned'
            return None
        stage = match_stage(stages, task.title, task.assignee, board) if stages is not None else None
        # stages=None means the board's stage rules are invalid: no routing at all (never partial).
        policy = effective_policy(settings, stage) if enabled and stages is not None else None
        desired = None
        if policy and rec and rec['status'] == 'applied' and rec.get('stage') == policy['stage']:
            # Restore a stored decision only if route and family are still allowed and map to the same target.
            stored = _route_override(rec)
            offered = [r['id'] for r in policy['offered']]
            families = [rec['family']] if rec.get('family') else policy['families']  # legacy records: any family
            if rec.get('route') in offered and any(
                    f in policy['families'] and (t := route_target(policy, rec['route'], f))
                    and _norm(t['model'], t['provider'], t['reasoning']) == stored for f in families):
                desired = stored
        if any(current) and current != desired:
            # Our own override from another assignee or a stale route: never let it run here.
            if not self._write(conn, task, current, EMPTY):
                return 'too_late'
            current = EMPTY
            if not enabled:
                return 'cleared'
        if not enabled:
            return None
        if desired is not None:
            if current == desired:
                return None
            return 'reapplied' if self._write(conn, task, current, desired) else 'too_late'
        if policy is None:
            # Configuration problems are not the card's fault: no attempt is used up.
            if not rec or rec['status'] != 'invalid_config':
                self.store.put(task.id, task.assignee, board, 'invalid_config',
                               {'decided_at': time.time(), 'stage': stage and stage['id']})
            return 'errors'
        needs_jev = len(policy['offered']) > 1 or len(policy['families']) > 1
        if not key and needs_jev:
            if not rec or rec['status'] != 'missing_key':
                self.store.put(task.id, task.assignee, board, 'missing_key', {'decided_at': time.time()})
            return 'errors'
        fresh_budget = bool(rec) and rec.get('policy_hash') != policy['hash']
        if rec and rec['status'] == 'classifier_error' and not fresh_budget:
            if rec['attempts'] >= MAX_ATTEMPTS or time.time() < rec.get('retry_after', 0):
                return None
        text = redact('\n\n'.join(p for p in (task.title, task.body) if p),
                      (key, *tuple(self.secrets_for(task.assignee) or ())))
        state = {'profile': task.assignee, 'platform': 'kanban', 'task': text[:4000],
                 'task_context': '', 'recent_user_context': [], 'kanban_status': task.status}
        if policy['role']:
            state['profile_role'] = policy['role']
        base = {'policy_revision': policy['revision'], 'policy_hash': policy['hash'], 'stage': policy['stage'],
                'input_hash': hashlib.sha256(text.encode()).hexdigest(), 'input_chars': len(text),
                'kanban_status': task.status, 'task_created_at': task.created_at, 'decided_at': time.time()}
        decision = jev_decide(policy, state, key, self.transport, settings.get('timeout_seconds', 8))
        if decision['status'] != 'recommended':
            attempts = (0 if (not rec or fresh_budget or rec['status'] != 'classifier_error')
                        else rec['attempts']) + 1
            self.store.put(task.id, task.assignee, board, 'classifier_error',
                           dict(base, **decision, retry_after=time.time() + RETRY_BASE_SECONDS * 2 ** (attempts - 1)),
                           attempt=True, replace=True,
                           reset_attempts=not rec or fresh_budget or rec['status'] != 'classifier_error')
            return 'errors'
        record = dict(base, **decision)
        if not self._write(conn, task, current, _route_override(decision)):
            self.store.put(task.id, task.assignee, board, 'too_late', record, attempt=True, replace=True)
            return 'too_late'
        self.store.put(task.id, task.assignee, board, 'applied', dict(record, applied_at=time.time()),
                       attempt=True, replace=True)
        return 'applied'
