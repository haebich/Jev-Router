#!/usr/bin/env python3
"""Validate a jev-router policy before (and after) deploying it. No network, no writes.

  # a policy file on its own (e.g. while writing it)
  python3 validate.py --policy ~/.hermes/routing/policy.yaml

  # the live installation: every profile's plugin settings, router profile, boards, key presence
  python3 validate.py --root ~/.hermes

  # dry run: which stage / routes / families would a card get (no Jev call)
  python3 validate.py --policy policy.yaml --profile qa --title "T-12: Review B" [--board ops]

Exit code 0 = no errors (warnings allowed), 1 = errors. Messages name the offending key.
"""
import argparse
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
if os.environ.get('HERMES_SRC'):
    sys.path.insert(0, os.environ['HERMES_SRC'])

import policy as pol  # noqa: E402

OK, WARN, ERR = 'ok   ', 'WARN ', 'ERROR'


class Out:
    def __init__(self):
        self.errors = 0

    def __call__(self, level, msg):
        if level == ERR:
            self.errors += 1
        print(f'{level} {msg}')


def check_chat_settings(out, name, settings, home=None):
    mode = settings.get('jev_input', 'excerpt')
    if mode not in ('excerpt', 'summary'):
        out(ERR, f'profile {name}: jev_input {mode!r} must be excerpt or summary (chat observation stops)')
    elif mode == 'summary' and settings.get('observe_chats', True) is not False and home is not None:
        try:
            from shadow import summary_route
            provider, model = summary_route(home)
            out(OK, f'profile {name}: chat routing brief via {provider} / {model}')
        except Exception as exc:
            out(WARN, f'profile {name}: jev_input summary, but {exc} -> chat turns are not sent to Jev')


def check_profile(out, name, settings, stages, label=''):
    policy, why = pol.explain_policy(settings)
    if policy is None:
        out(ERR, f'{label}profile {name}: {why}')
        return
    out(OK, f'{label}profile {name}: families {policy["families"]}, routes {[r["id"] for r in policy["offered"]]}, '
            f'default family {policy["default_family"]}')
    out(OK, f'{label}profile {name}: classifier {policy["classifier"]}')
    if policy['route_min_confidence'] > 0:
        out(OK, f'{label}profile {name}: route_min_confidence {policy["route_min_confidence"]} '
                f'(less certain route answers go one level up)')
    for st in stages or ():
        if st['assignees'] is not None and name.lower() not in st['assignees']:
            continue
        p, why = pol.explain_policy(settings, st)
        if p is None:
            out(WARN, f'{label}profile {name} × stage {st["id"]}: cards of this profile in this stage are NOT routed ({why})')


def targets_of(settings):
    p = pol.effective_policy(settings)
    if not p:
        return set()
    return {(t['provider'], t['model'], t['reasoning']) for r in p['routes'] for t in r['models'].values()}


def validate_file(out, path, only=()):
    path = Path(path).expanduser().resolve()
    try:
        data = pol.load_policy_file(path)
    except Exception as exc:
        out(ERR, f'{path}: {exc}')
        return
    root = Path('/nonexistent-hermes-root')
    profiles = data.get('profiles') or {}
    if not isinstance(profiles, dict):
        out(ERR, 'profiles: must be a mapping of profile name -> settings')
        profiles = {}
    if 'kanban_router' in data or any(isinstance(v, dict) and 'kanban_router' in v for v in profiles.values()):
        out(WARN, 'kanban_router belongs into ONE profile\'s config.yaml, not into the policy file '
                  '(otherwise every profile gateway runs its own router loop)')
    names = list(profiles.keys()) or ['default']
    names = [n for n in names if not only or n in only]
    stages, why = pol.explain_stages(data.get('stages'))
    if stages is None:
        out(ERR, f'stages: {why}  (Kanban routing would pause completely)')
    else:
        out(OK, f'stages: {len(stages)} valid')
    try:
        sel = pol.board_selection(data)
        out(OK, f'kanban_boards: {sel}')
    except pol.PolicyError as exc:
        out(ERR, str(exc))
    targets = set()
    for name in names:
        home = root if name == 'default' else root / 'profiles' / name
        settings, why = pol.explain_settings({'policy_file': str(path)}, home)
        if settings is None:
            out(ERR, f'profile {name}: {why}')
            continue
        check_profile(out, name, settings, stages)
        check_chat_settings(out, name, settings)
        targets |= targets_of(settings)
    for t in sorted(targets):
        out(OK, f'target {t[0]} / {t[1]} / {t[2]}  -> make sure this model id works with your subscription')


def validate_root(out, root):
    root = Path(root).expanduser().resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from kanban_router import load_settings
    homes = [('default', root)]
    if (root / 'profiles').is_dir():
        homes += [(p.name, p) for p in sorted((root / 'profiles').iterdir()) if (p / 'config.yaml').is_file()]
    routers, targets, checked = [], set(), []
    for name, home in homes:
        settings = load_settings(root, name)
        if settings is None:
            raw = _raw_settings(home)
            _, why = pol.explain_settings(raw, home)
            out(ERR, f'profile {name}: {why or "config.yaml unreadable"}')
            continue
        if not settings:
            continue  # plugin not enabled/configured for this profile
        if settings.get('enabled', True) is not True:
            out(OK, f'profile {name}: plugin disabled')
            continue
        if settings.get('kanban_router') is True:
            routers.append((name, home, settings))
        check_chat_settings(out, name, settings, home)
        checked.append((name, settings))
    # Stages and boards act from the router profile's settings: check every profile against them.
    router_stages = []
    if routers:
        router_stages, why = pol.explain_stages(routers[0][2].get('stages'))
        if router_stages is None:
            out(ERR, f'router {routers[0][0]}: stages: {why}  (Kanban routing pauses completely)')
            router_stages = []
    for name, settings in checked:
        if settings.get('kanban_routing') is not True:
            out(WARN, f'profile {name}: kanban_routing is not true -> its cards keep the profile model')
        check_profile(out, name, settings, router_stages)
        targets |= targets_of(settings)
    if not routers:
        out(ERR, 'no profile has kanban_router: true -> nothing routes cards')
    for name, home, settings in routers:
        try:
            sel = pol.board_selection(settings)
        except pol.PolicyError as exc:
            out(ERR, f'router {name}: {exc}')
            continue
        boards = _existing_boards(root)
        sweep = pol.boards_to_sweep(settings, boards) if boards is not None else None
        out(OK, f'router {name}: kanban_boards {sel} -> sweeps {sweep if sweep is not None else "(set HERMES_SRC to list boards)"}')
        if boards is not None:
            if isinstance(sel, list):
                for b in sorted(set(sel) - set(boards)):
                    out(WARN, f'router {name}: board {b!r} does not exist (or is archived)')
            for st in router_stages:
                for b in sorted((st.get('boards') or set()) - set(boards)):
                    out(WARN, f'stages[{st["id"]}].boards: board {b!r} does not exist (or is archived)')
        has_key = any(line.startswith('OPENROUTER_API_KEY=') and line.split('=', 1)[1].strip()
                      for line in _read(home / '.env').splitlines())
        out(OK if has_key else ERR, f'router {name}: OPENROUTER_API_KEY {"present" if has_key else "missing in .env"}')
    if len(routers) > 1:
        boards = [set(pol.boards_to_sweep(s, _existing_boards(root) or [])) for _, _, s in routers]
        overlap = set.intersection(*boards) if boards else set()
        if overlap:
            out(WARN, f'{len(routers)} router profiles share boards {sorted(overlap)}; only one sweeps a board at a time (lock)')
    for t in sorted(targets):
        out(OK, f'target {t[0]} / {t[1]} / {t[2]}')


def dry_run(out, path, profile, title, board):
    root = Path('/nonexistent-hermes-root')
    home = root if profile == 'default' else root / 'profiles' / profile
    settings, why = pol.explain_settings({'policy_file': str(Path(path).expanduser().resolve())}, home)
    if settings is None:
        out(ERR, why)
        return
    stages, why = pol.explain_stages(settings.get('stages'))
    if stages is None:
        out(ERR, f'stages: {why}')
        return
    stage = pol.match_stage(stages, title, profile, board)
    p, why = pol.explain_policy(settings, stage)
    print(f'card     : {title!r}  profile={profile}  board={board or "default"}')
    print(f'stage    : {stage["id"] if stage else "-"}')
    if p is None:
        out(ERR, f'not routed: {why}')
        return
    offered = [r['id'] for r in p['offered']]
    print(f'routes   : {offered}' + ('  (fixed)' if len(offered) == 1 else '  (Jev chooses)'))
    print(f'families : {p["families"]}' + ('  (fixed)' if len(p['families']) == 1 else
          f'  (Jev chooses; below {p["family_min_confidence"]} confidence -> {p["default_family"]})'))
    if len(offered) == 1 and len(p['families']) == 1:
        print('           -> decided locally, no Jev call')
    for r in p['offered']:
        print('   ' + r['id'] + ': ' + ', '.join(f'{f}={r["models"][f]["model"]}/{r["models"][f]["reasoning"]}'
                                               for f in p['families']))


def _existing_boards(root):
    try:
        from hermes_cli.kanban_db_boards import list_boards  # needs the Hermes source on sys.path
    except ImportError:
        return None
    os.environ['HERMES_HOME'] = str(root)  # list the boards of THIS installation
    return [b['slug'] for b in list_boards(include_archived=False)]


def _read(path):
    try:
        return Path(path).read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return ''


def _raw_settings(home):
    try:
        data = pol._load_structured(home / 'config.yaml') or {}
        return (((data.get('plugins') or {}).get('entries') or {}).get(pol.PLUGIN_ID) or {}).get('settings') or {}
    except Exception:
        return {}


def _yaml_loader_available():
    try:
        from utils import fast_safe_load  # noqa: F401  (Hermes)
        return True
    except ImportError:
        pass
    try:
        import yaml  # noqa: F401
        return True
    except ImportError:
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--policy', help='policy file to validate on its own')
    ap.add_argument('--root', help='Hermes root to validate (all profiles)')
    ap.add_argument('--profile', action='append', default=[], help='limit to these profiles / profile for --title')
    ap.add_argument('--title', help='dry run: card title')
    ap.add_argument('--board', help='dry run: board slug')
    args = ap.parse_args()
    out = Out()
    if not _yaml_loader_available():
        print('ERROR no YAML loader: run with the Hermes venv python and HERMES_SRC=<hermes checkout>, '
              'or install PyYAML')
        return 2
    if args.title:
        if not (args.policy and len(args.profile) == 1):
            ap.error('--title needs --policy and exactly one --profile')
        dry_run(out, args.policy, args.profile[0], args.title, args.board)
    elif args.policy:
        validate_file(out, args.policy, args.profile)
    elif args.root:
        validate_root(out, args.root)
    else:
        ap.error('give --policy or --root')
    print(f'\n{"FAILED" if out.errors else "PASSED"}: {out.errors} error(s)')
    return 1 if out.errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
