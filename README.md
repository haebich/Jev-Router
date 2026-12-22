# jev-router — Hermes plugin

Routes **Kanban cards** to a model family, model and reasoning level chosen by
[`typesafe/jev-1.13`](https://openrouter.ai) (via OpenRouter), before the dispatcher starts the
worker. Chat turns are only observed (recommendation recorded, request unchanged).

- **Route** (e.g. routine / standard / deep / expert) = how strong the model must be.
- **Family** (e.g. anthropic / openai) = which vendor's model fits the task. Jev answers both in one
  call (~0.3 s). A low-confidence family answer falls back to `default_family`.
- **Stages** = rules on the card title (regex), optionally per board or profile: restrict families,
  set a route floor or ceiling. Example: "Review A" → anthropic only, "Review B" → openai only,
  "Release gate" → at least standard.
- **Boards** = all boards of the installation by default (`kanban_boards: all`), or a list.
- **Pins win.** A card created with `model`/`provider` (human or agent) is never changed. Claimed
  cards are never touched. A Jev failure leaves the profile default (no invented route), bounded
  retries with backoff.
- **Privacy.** Jev gets a bounded, redacted excerpt (title + body, secrets of the assignee profile
  removed). Stored: metadata only (route, family, model, confidence, timings), never task text.
- **Chat observation is optional.** `observe_chats: false` stops sending chat turns to Jev for a
  profile (e.g. one that triages mail) while its Kanban cards and the router loop keep working.
- **Chat summary mode (optional).** `jev_input: summary` lets a model the profile already uses write
  a short, content-free routing brief (kind of work, scope, risk — no names, quotes or identifiers);
  only that brief goes to Jev. See [Chat summary mode](#chat-summary-mode).

Requires Hermes ≥ 0.22.5. Uses the documented per-task overrides (`model_override`,
`provider_override`, `reasoning_effort`). Note: `hermes plugins validate` warns about private core
imports (`hermes_cli.kanban_db`, `hermes_cli.kanban_db_boards`, `utils.fast_safe_load`); re-run the
tests after Hermes upgrades.

## Documentation

| | |
|---|---|
| [`docs/POLICY.md`](docs/POLICY.md) | **Complete policy reference** + authoring checklist for agents |
| [`docs/configuration.html`](docs/configuration.html) | Visual overview (download, open in a browser) |
| [`examples/policy.example.yaml`](examples/policy.example.yaml) | Two-family example with stages |
| `validate.py` | Checks a policy file or a live installation, dry-runs card titles |

## Install

1. Copy this directory to `<HERMES_HOME>/plugins/jev-router/` of every profile that should be routed
   (or the root home for the default profile) and enable it:
   `hermes -p <profile> plugins enable jev-router`
2. Put `OPENROUTER_API_KEY` into the `.env` of the router profile (and of profiles whose chats should
   be observed).
3. Write one policy file (start from `examples/policy.example.yaml`, reference `docs/POLICY.md`),
   e.g. `<HERMES_ROOT>/routing/policy.yaml`, and check it:
   ```
   HERMES_SRC=<hermes checkout> <hermes venv>/bin/python validate.py --policy <HERMES_ROOT>/routing/policy.yaml
   ```
4. Per profile:
   ```
   hermes -p <profile> config set plugins.entries.jev-router.settings.policy_file routing/policy.yaml
   ```
   In exactly **one** profile additionally (it sweeps all selected boards):
   ```
   hermes -p <profile> config set plugins.entries.jev-router.settings.kanban_router true
   ```
5. Check the installation: `HERMES_SRC=<hermes checkout> <hermes venv>/bin/python validate.py --root <HERMES_ROOT>`

Nothing else is needed: the router re-reads the policy file on change (mtime), no restart. The loop
runs inside the router profile's gateway process and sweeps every selected board every 5 s.

## Policy file (overview — full reference in docs/POLICY.md)

```yaml
policy_revision: 2026-01-01.r1     # bump on every content change (reports group by it)
required_sections: [families, routes, stages, profiles]
kanban_routing: true               # route cards of all profiles using this file
kanban_boards: all                 # default; or [board-a, board-b]
families:  [{id, description}]     # description = strengths, read by Jev
default_family: anthropic
routes:                            # ascending strength; one target per family
  - id: standard
    description: "when this route is enough"
    models:
      anthropic: {provider: anthropic, model: ..., reasoning: medium}
      openai:    {provider: openai-codex, model: ..., reasoning: medium}
rules: [...]                       # shared route rules
stages:                            # first match on the card title wins
  - {id: review-a, match: '\bReview A\b', families: [anthropic], floor: standard}
  - {id: web-ui,   match: 'UI test', boards: [web], floor: deep}
profiles:                          # every routed profile must be listed
  my-qa: {role: "...", floor_route: standard, extra_rules: [...], examples: [...]}
```

Classifier: `classifier_model: typesafe/jev-1.13` (default; alias without date). New dated snapshots
of it are accepted automatically, a version change must be set explicitly (docs/POLICY.md).

Validation is all-or-nothing: an invalid policy for a profile means **no routing** for its cards,
never a partial policy. `validate.py` names the failing key.

## Chat summary mode

Default (`jev_input: excerpt`): Jev gets a bounded, redacted excerpt of the chat turn. With
`jev_input: summary` the raw text goes only to a model you pin for this plugin's auxiliary task, and
Jev gets the brief it writes:

```
hermes -p <profile> config set auxiliary.jev_router_summary.provider anthropic
hermes -p <profile> config set auxiliary.jev_router_summary.model <small model id>
hermes -p <profile> config set plugins.entries.jev-router.settings.jev_input summary
```

- **Fails closed.** No pinned provider (or `auto`), provider `openrouter`, a failed or empty summary →
  nothing is sent to Jev for that turn (status `summary_not_configured` / `summary_error`). It never
  falls back to the excerpt.
- **Costs** one small extra model call per classified chat turn (short follow-ups reuse the previous
  decision without any call). Runs in the background; the chat turn never waits for it.
- **Stored:** provider, model, length and duration of the brief; never the brief or the task text.
- Kanban card routing is unaffected (cards are written for agents and keep the excerpt).
- Compare modes before switching: `report.py` shows routes per `jev_input`.

## Known limitations

- **Reassignment race.** After `request_review` / `request_changes` the card still carries the previous
  assignee's override until the next sweep (default 5 s). A dispatcher claim inside that window runs
  with the old route. Keep the sweep interval well below the dispatcher tick.
- **Clearing a route by hand.** Emptying a routed override is re-applied on the next sweep; to opt a card
  out, pin a model instead.
- **Pin detection is value-based.** A manual pin that equals a target this plugin applied earlier on the
  same card is treated as the plugin's own override.
- **Policy file edits** must be atomic (write a temp file, then rename). `required_sections` makes a
  truncated file invalid (routing pauses) instead of half-applied.

## Turn off

- Everything: `hermes -p <router-profile> config set plugins.entries.jev-router.settings.kanban_router false`
- One board: list only the other boards in `kanban_boards`.
- One profile: `profiles.<name>.kanban_routing: false` in the policy file (or the profile's own setting).
- Raw chat text to Jev only: set `jev_input: summary` (see above) instead of turning observation off.
- Chat observation only: `hermes -p <profile> config set plugins.entries.jev-router.settings.observe_chats false`
  (any profile that has `OPENROUTER_API_KEY` otherwise observes its chat turns, including the router profile).
- Disabling the plugin in a profile clears this plugin's pending overrides on that profile's cards.

## Report

`python3 report.py [--root HERMES_ROOT] [--board SLUG] [--json|--rows]` — decisions joined with card
outcomes (runs, rework, blocks, failures, working time) per board / profile / stage / route@family.
No task text.

## Changelog

**2.5.0**
- `route_min_confidence` setting (0–1, default `0` = off, unchanged behaviour and policy hash): a route
  answer below it is routed one level stronger, within floor and ceiling. Global, per profile in the
  policy file or in the profile settings.
- Decisions record `confidence_raised`; `floor_applied` counts floor/ceiling bounds only. `report.py`
  shows the number of raised decisions, `validate.py` the active threshold per profile.
- Tests: `tests/test_route_confidence.py`.

**2.4.0**
- `classifier_model` setting (default `typesafe/jev-1.13`, unchanged): global, per profile in the policy
  file or in the profile settings; alias only, no date suffix. A change gives a new policy hash.
- Responses are accepted for the requested alias or a dated snapshot of it (`-YYYYMMDD`), so a new
  snapshot no longer stops routing with `classifier_error`. Another version is never accepted
  automatically.
- `report.py` shows decisions per served snapshot (first/last date, per board); `validate.py` prints the
  effective classifier per profile.
- Tests: `tests/test_classifier_model.py`.

**2.3.0**
- Chat summary mode: `jev_input: summary` (default `excerpt`, unchanged), `summary_max_chars`,
  `summary_timeout_seconds`, auxiliary task `jev_router_summary`. Fails closed; never sends the excerpt
  in summary mode. Report: routes per Jev input. `validate.py` checks the summary route.
- Tests: `tests/test_summary_mode.py`.

**2.2.0**
- New setting `observe_chats` (default `true`, unchanged behaviour). `false` disables chat-turn
  observation for the profile; Kanban routing and the router loop are unaffected. Useful when the
  router profile handles sensitive chats (mail triage) but must hold the OpenRouter key.
- Tests: `tests/test_observe_chats.py`.

**2.1.0**
- Multiple boards: `kanban_boards` (default `all`; list of slugs; `["all"]` from the settings form also
  means all). Legacy `kanban_board` still works. Stage filter `boards`. Report per board.
- Explainable validation: every rejection names the key; `validate.py` for files, installations and
  dry runs; full reference in `docs/POLICY.md`.
- Stricter (previously accepted, now rejected): `routes.models` keys for undeclared families, non-list
  values for `rules` / `extra_rules` / `family_rules`, unknown stage keys (e.g. typo `flor:`), empty or
  string `boards` / `families` / `assignees` in stages, invalid board slugs.
- Behaviour change: without `kanban_board(s)` the router now sweeps **all** boards (2.0: current board only).
- If `HERMES_KANBAN_DB` is set in the router's gateway, only that database is routed.

**2.0.0** — model families, stage rules, shared policy file.

## Tests

```
HERMES_SRC=/path/to/hermes-agent /path/to/hermes/venv/bin/python tests/test_shadow.py
HERMES_SRC=... .../python tests/test_kanban_router.py
HERMES_SRC=... .../python tests/test_families_stages.py
HERMES_SRC=... .../python tests/test_observe_chats.py
HERMES_SRC=... .../python tests/test_summary_mode.py
HERMES_SRC=... .../python tests/test_classifier_model.py
HERMES_SRC=... .../python tests/test_route_confidence.py
```
Real temporary Kanban DB, no network, no credentials.
