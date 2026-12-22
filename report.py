#!/usr/bin/env python3
"""Read-only jev-router report: chat observations and Kanban decisions joined with card outcomes.

No API calls, no task text. Usage: python3 report.py [--root HERMES_ROOT] [--board B] [--store PATH] [--json|--rows]
"""
import argparse
from collections import Counter
from contextlib import closing
import csv
import json
import os
from pathlib import Path
import sqlite3
import time
from shadow import aggregate_calls, default_store_path
from kanban_router import load_settings
from policy import PLUGIN_ID, SINGLE_FAMILY, root_of


def collect(root, profiles=(), since=0):
    homes = [('default', root)]
    directory = root / 'profiles'
    if directory.is_dir():
        homes += [(p.name, p) for p in sorted(directory.iterdir()) if p.is_dir() and (p / 'config.yaml').exists()]
    rows, errors = [], []
    for name, home in homes:
        if profiles and name not in profiles:
            continue
        path = home / 'plugin-data' / PLUGIN_ID / 'shadow.sqlite3'
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                for stored in db.execute('SELECT data FROM turns WHERE started >= ? ORDER BY started', (since,)):
                    row = json.loads(stored['data'])
                    row['profile'] = name
                    calls = [dict(json.loads(c['data']), request_id=c['request_id']) for c in db.execute(
                        'SELECT request_id, data FROM calls WHERE session_id=? AND turn_id=? ORDER BY rowid',
                        (row['session_id'], row['turn_id']))]
                    row.update(aggregate_calls(calls))
                    rows.append(row)
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            errors.append({'profile': name, 'error': type(exc).__name__})
    return rows, errors


def summarize(rows):
    recommended = [r for r in rows if r.get('status') in ('recommended', 'reused')]
    classified = [r for r in rows if r.get('status') == 'recommended']
    model_pairs = [r for r in recommended if r.get('actual_first_model')]
    reasoning_pairs = [r for r in recommended if r.get('actual_first_reasoning')]
    confidences = sorted(r['confidence'] for r in classified if isinstance(r.get('confidence'), (int, float)))
    per_profile = {}
    for r in recommended:
        per_profile.setdefault(r['profile'], Counter())[r.get('route')] += 1
    return {'turns': len(rows), 'recommendations': len(classified),
            'reused_followups': sum(r.get('status') == 'reused' for r in rows),
            'statuses': dict(Counter(r.get('status', 'unknown') for r in rows)),
            'routes': dict(Counter(r.get('route') for r in recommended)),
            'routes_by_profile': {p: dict(c) for p, c in per_profile.items()},
            'policy_revisions': dict(Counter(r.get('policy_revision', 'unversioned') for r in classified)),
            'confidence_median': confidences[len(confidences) // 2] if confidences else None,
            'confidence_below_0_6': sum(c < 0.6 for c in confidences),
            'floor_applied': sum(r.get('floor_applied') is True for r in classified),
            'confidence_raised': sum(r.get('confidence_raised') is True for r in classified),
            'model_comparisons': len(model_pairs),
            'model_disagreements': sum(r['recommended_model'] != r['actual_first_model'] for r in model_pairs),
            'reasoning_comparisons': len(reasoning_pairs),
            'reasoning_disagreements': sum(r['recommended_reasoning'] != r['actual_first_reasoning'] for r in reasoning_pairs),
            'final_hook_seen': sum(r.get('final_hook_seen') is True for r in rows),
            'profiles': dict(Counter(r['profile'] for r in rows)),
            'jev_inputs': dict(Counter(r.get('jev_input') or 'excerpt' for r in classified)),
            'routes_by_jev_input': {m: dict(Counter(r.get('route') for r in classified
                                                    if (r.get('jev_input') or 'excerpt') == m))
                                    for m in sorted({r.get('jev_input') or 'excerpt' for r in classified})},
            'classifier_served': served_snapshots(classified, 'started'),
            'note': 'Observation only. Recommendations do not establish alternative runtime, quality or savings.'}


def router_settings(root):
    """Settings of the profile that runs the router loop (for default store path and board)."""
    homes = ['default'] + sorted(p.name for p in (root / 'profiles').iterdir() if p.is_dir()) \
        if (root / 'profiles').is_dir() else ['default']
    for name in homes:
        s = load_settings(root, name) or {}
        if s.get('kanban_router') is True:
            return s
    return {}


def board_db_path(root, board):
    board = board or 'default'
    path = root / 'kanban' / 'boards' / board / 'kanban.db'
    if board == 'default' and not path.is_file():
        path = root / 'kanban.db'
    return path


def kanban_outcomes(root, board=None, since=0, store=None):
    """Join routing decisions with what actually happened on the card (read-only). board=None: all boards."""
    store = Path(store) if store else default_store_path(root)
    if not store.is_file():
        return []
    with closing(sqlite3.connect(store.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        decisions = db.execute('SELECT task_id, assignee, status, data, created, board FROM decisions WHERE created >= ?',
                               (since,)).fetchall()
    rows = []
    by_board = {}
    for d in decisions:
        if board is None or (d[5] or 'default') == board:
            by_board.setdefault(d[5] or 'default', []).append(d)
    for b, items in sorted(by_board.items()):
        board_db = board_db_path(root, b)
        if not board_db.is_file():
            continue
        rows += _board_outcomes(board_db, b, items)
    return rows


def served_snapshots(rows, when):
    """Decisions per classifier snapshot actually served, with first/last date (UTC): shows when a new one went live."""
    out = {}
    for r in rows:
        served, ts = r.get('classifier_served'), r.get(when)
        if not served:
            continue
        g = out.setdefault(served, {'decisions': 0, 'first': None, 'last': None})
        g['decisions'] += 1
        if isinstance(ts, (int, float)):
            day = time.strftime('%Y-%m-%d', time.gmtime(ts))
            g['first'] = min(g['first'] or day, day)
            g['last'] = max(g['last'] or day, day)
    return dict(sorted(out.items()))


def _board_outcomes(board_db, board, decisions):
    rows = []
    with closing(sqlite3.connect(board_db.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as kb:
        for task_id, assignee, status, data, created, _ in decisions:
            d = json.loads(data)
            task = kb.execute('SELECT status, started_at, completed_at FROM tasks WHERE id=?', (task_id,)).fetchone()
            run_rows = kb.execute('SELECT id, outcome, started_at, ended_at FROM task_runs WHERE task_id=? '
                                  'AND profile=? AND started_at >= ?', (task_id, assignee, int(created) - 5)).fetchall()
            runs = [(o, s, e) for _, o, s, e in run_rows]
            run_ids = [r[0] for r in run_rows]
            # Failures/blocks only from THIS profile's runs; rework requests (raised in the reviewer's
            # run) count against the implementer decisions, not against the review itself.
            events = Counter()
            if run_ids:
                marks = ','.join('?' * len(run_ids))
                events.update(k for (k,) in kb.execute(
                    f'SELECT kind FROM task_events WHERE task_id=? AND run_id IN ({marks})', (task_id, *run_ids)))
            rework = 0
            if d.get('kanban_status') != 'review':
                rework = kb.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='changes_requested' "
                                    'AND created_at >= ?', (task_id, int(created) - 5)).fetchone()[0]
            durations = [e - s for _, s, e in runs if s and e]
            rows.append({'task_id': task_id, 'board': board, 'assignee': assignee, 'decision': status, 'route': d.get('route'),
                         'family': d.get('family'), 'stage': d.get('stage'),
                         'family_confidence': d.get('family_confidence'),
                         'family_default_applied': d.get('family_default_applied'),
                         'model': d.get('recommended_model'), 'reasoning': d.get('recommended_reasoning'),
                         'confidence': d.get('confidence'), 'policy_revision': d.get('policy_revision'),
                         'confidence_raised': d.get('confidence_raised') is True,
                         'classifier_served': d.get('classifier_served'), 'created': created,
                         'card_status': task[0] if task else None, 'runs': len(runs),
                         'run_outcomes': dict(Counter(o for o, _, _ in runs)),
                         'work_seconds': sum(durations) if durations else None,
                         'changes_requested': rework,
                         'blocked': events.get('blocked', 0),
                         'failures': sum(events.get(k, 0) for k in ('crashed', 'timed_out', 'gave_up', 'worker_lost'))})
    return rows


def summarize_kanban(rows):
    groups = {}
    for r in rows:
        if r['decision'] not in ('applied', 'pinned'):
            continue
        label = (f"{r['route']}@{r['family']}" if r.get('family') not in (None, SINGLE_FAMILY)
                 else (r['route'] or 'pinned'))
        g = groups.setdefault(f"{r['assignee']} / {r.get('stage') or '-'} / {label}", [])
        g.append(r)
    out = {}
    for name, items in sorted(groups.items()):
        secs = sorted(r['work_seconds'] for r in items if r['work_seconds'] is not None)
        out[name] = {'cards': len(items), 'done': sum(r['card_status'] == 'done' for r in items),
                     'with_changes_requested': sum(r['changes_requested'] > 0 for r in items),
                     'with_block': sum(r['blocked'] > 0 for r in items),
                     'with_failure': sum(r['failures'] > 0 for r in items),
                     'median_work_minutes': round(secs[len(secs) // 2] / 60, 1) if secs else None}
    applied = [r for r in rows if r['decision'] == 'applied']
    return {'decisions': dict(Counter(r['decision'] for r in rows)),
            'families': dict(Counter(r.get('family') or 'legacy' for r in applied)),
            'stages': dict(Counter(r.get('stage') or '-' for r in applied)),
            'boards': dict(Counter(r.get('board') or 'default' for r in rows)),
            'family_default_applied': sum(r.get('family_default_applied') is True for r in applied),
            'confidence_raised': sum(r.get('confidence_raised') is True for r in applied),
            'classifier_served': served_snapshots(rows, 'created'),
            'classifier_served_by_board': {b: served_snapshots([r for r in rows if (r.get('board') or 'default') == b], 'created')
                                           for b in sorted({r.get('board') or 'default' for r in rows})},
            'by_profile_route': out}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=root_of(Path(os.environ.get('HERMES_HOME') or '~/.hermes').expanduser()),
                        help='Hermes root (default: root of $HERMES_HOME or ~/.hermes)')
    parser.add_argument('--profile', action='append', default=[])
    parser.add_argument('--hours', type=float, default=0, help='0 = all retained observations')
    parser.add_argument('--json', action='store_true', help='Machine-readable summary')
    parser.add_argument('--rows', action='store_true', help='Include metadata records in JSON output')
    parser.add_argument('--csv', type=Path, help='Export metadata only, no task text')
    parser.add_argument('--board', help='Only this Kanban board (default: all boards with decisions)')
    parser.add_argument('--store', type=Path, help='Decision store (default: kanban_routes_db of the router profile)')
    args = parser.parse_args()
    rows, errors = collect(args.root, args.profile, time.time() - args.hours * 3600 if args.hours > 0 else 0)
    report = summarize(rows)
    report['read_errors'] = errors
    since = time.time() - args.hours * 3600 if args.hours > 0 else 0
    try:
        rs = router_settings(args.root)
        kanban_rows = kanban_outcomes(args.root, args.board, since, args.store or rs.get('kanban_routes_db'))
    except sqlite3.Error as exc:
        kanban_rows = []
        errors.append({'kanban': type(exc).__name__})
    report['kanban'] = summarize_kanban(kanban_rows)
    report['confidence_raised_total'] = report['confidence_raised'] + report['kanban']['confidence_raised']
    if args.rows:
        report['kanban_records'] = kanban_rows
    if args.rows:
        report['records'] = rows
    if args.csv:
        fields = ['profile', 'session_id', 'turn_id', 'platform', 'started', 'status', 'route',
                  'actual_first_model', 'actual_first_reasoning', 'recommended_model', 'recommended_reasoning',
                  'confidence', 'candidate_verified', 'classifier_ms', 'observed_seconds', 'actual_calls',
                  'input_tokens', 'output_tokens', 'api_seconds', 'final_hook_seen']
        args.csv.parent.mkdir(parents=True, exist_ok=True)
        with args.csv.open('w', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
        args.csv.chmod(0o600)
    if args.json or args.rows:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print('jev-router')
        print(f"Chat turns: {report['turns']}; recommendations: {report['recommendations']}; "
              f"reused follow-ups: {report['reused_followups']}")
        print('Status: ' + json.dumps(report['statuses'], ensure_ascii=False))
        print('Routes per profile: ' + json.dumps(report['routes_by_profile'], ensure_ascii=False))
        print(f"Confidence median: {report['confidence_median']}; below 0.6: {report['confidence_below_0_6']}; "
              f"floor applied: {report['floor_applied']}")
        print(f"Raised for low route confidence: {report['confidence_raised_total']} "
              f"(chat {report['confidence_raised']}, Kanban {report['kanban']['confidence_raised']})")
        print('Policy revisions: ' + json.dumps(report['policy_revisions'], ensure_ascii=False))
        print(f"Model disagreements: {report['model_disagreements']}/{report['model_comparisons']}")
        print(f"Reasoning disagreements: {report['reasoning_disagreements']}/{report['reasoning_comparisons']}")
        print('Jev input (chat): ' + json.dumps(report['routes_by_jev_input'], ensure_ascii=False))
        print('Profiles: ' + json.dumps(report['profiles'], ensure_ascii=False))
        print('Classifier served (chat): ' + json.dumps(report['classifier_served'], ensure_ascii=False))
        k = report['kanban']
        print('Kanban routing: ' + json.dumps(k['decisions'], ensure_ascii=False))
        print('  boards: ' + json.dumps(k['boards'], ensure_ascii=False))
        print('  classifier served: ' + json.dumps(k['classifier_served'], ensure_ascii=False))
        for b, snaps in k['classifier_served_by_board'].items():
            print(f'    {b}: ' + json.dumps(snaps, ensure_ascii=False))
        print('  families: ' + json.dumps(k['families'], ensure_ascii=False) + f"; default family applied: {k['family_default_applied']}")
        print('  stages: ' + json.dumps(k['stages'], ensure_ascii=False))
        for name, g in k['by_profile_route'].items():
            print(f"  {name}: {g['cards']} cards, done {g['done']}, rework {g['with_changes_requested']}, "
                  f"blocked {g['with_block']}, failures {g['with_failure']}, median work {g['median_work_minutes']} min")
        print(report['note'])
        if errors:
            print('Read errors: ' + json.dumps(errors))
    return 1 if errors else 0

if __name__ == '__main__':
    raise SystemExit(main())
