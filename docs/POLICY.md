# jev-router policy reference

This is the complete reference for the policy file. It is written so that a person **or an agent**
on another Hermes installation can create a correct policy without reading the code. Every rule below
is enforced by the plugin; `validate.py` reports violations with the offending key.

- [How it fits together](#how-it-fits-together)
- [Authoring checklist (for agents)](#authoring-checklist-for-agents)
- [Top-level keys](#top-level-keys)
- [families](#families) · [routes](#routes) · [stages](#stages) · [profiles](#profiles) · [examples](#examples)
- [Profile config.yaml keys](#profile-configyaml-keys)
- [Validation and failure behaviour](#validation-and-failure-behaviour)
- [Complete minimal example](#complete-minimal-example)

## How it fits together

```
<HERMES_ROOT>/routing/policy.yaml          one file, shared by all profiles
<HERMES_ROOT>/profiles/<p>/config.yaml     plugins.entries.jev-router.settings.policy_file: routing/policy.yaml
                                           (+ kanban_router: true in exactly one profile)
<router profile>/.env                      OPENROUTER_API_KEY=...
```

Effective settings of a profile = policy file top level, overlaid by `profiles.<name>` from the file,
overlaid by the profile's own `plugins.entries.jev-router.settings` (later wins, key by key; lists are
replaced, not merged — use `extra_rules` to add rules).

For every Kanban card that is not yet started, on every routed board:

1. Card has `model`/`provider`/`reasoning` set by a human or agent → **pin**, never touched.
2. Find the **stage**: first entry in `stages` whose `match` regex matches the card title (and whose
   optional `assignees` / `boards` filters match).
3. Take the assignee profile's settings; narrow routes (profile `allowed_routes`, `floor_route`,
   stage `floor` / `max_route`) and families (profile `allowed_families` ∩ stage `families`).
4. Ask Jev only what is still open: the route (if more than one is left) and the family (if more than
   one is left). A single option is decided locally, without a call.
5. Write `routes[route].models[family]` = `{provider, model, reasoning}` onto the card.

## Authoring checklist (for agents)

1. List the profiles that receive Kanban cards: `hermes profile list`.
   Every one of them needs an entry under `profiles:` (an empty `{}` is fine). Profiles not listed are
   **not routed** once the file has a `profiles:` section.
2. List the providers/models the installation can actually use (`hermes model`, the profiles'
   `model:` / `fallback_*` settings). Only use model ids that answer; test each with
   `hermes -p <profile> chat -Q -q "ok" -m <model> --provider <provider>` and check the logs that the
   answer came from that model (a fallback may answer instead).
3. Decide the families (usually one per vendor subscription) and write a `description` of their
   strengths — Jev reads it.
4. Write 3–5 `routes` from weakest to strongest. Each route needs a `description` that says *when*
   it is enough, and one target per family.
5. Look at real card titles (`hermes kanban boards list`, `hermes kanban --board <slug> list`) and
   write `stages` regexes that match how cards are actually titled. Test with `validate.py --title`.
6. Give each profile a short `role` and, where useful, `floor_route`, `extra_rules` and `examples`.
7. Set `policy_revision` and `required_sections`.
8. Run `HERMES_SRC=<hermes checkout> <hermes venv>/bin/python validate.py --policy <file>` until it prints `PASSED`, then
   `HERMES_SRC=<hermes checkout> <hermes venv>/bin/python validate.py --root <HERMES_ROOT>` after configuring the profiles.
9. Write the file atomically (temp file + rename). No restart is needed.

## Top-level keys

| Key | Type | Default | Meaning |
|---|---|---|---|
| `policy_revision` | string ≤ 64 | **required** | Bump on every change; reports group decisions by it. |
| `required_sections` | list of key names | `[]` | Keys that must be present and non-empty. Protects against half-written files (routing pauses instead). Recommended: `[families, routes, stages, profiles]`. |
| `kanban_routing` | bool | `false` | Route cards of profiles using this file. Can be overridden per profile. |
| `kanban_boards` | `all` \| list of slugs \| slug | `all` | Boards the router profile sweeps. `all` = every non-archived board, including ones created later. Unknown slugs are ignored. Legacy `kanban_board: <slug>` = one board. |
| `kanban_routes_db` | path | `<root>/plugin-data/jev-router/kanban_routes.sqlite3` | Decision store (metadata only). |
| `kanban_router_interval_seconds` | number 3–300 | `5` | Sweep interval. Keep well below the dispatcher tick (~60 s). |
| `timeout_seconds` | number | `8` | Jev call timeout. |
| `classifier_model` | OpenRouter id ≤ 100, no date suffix | `typesafe/jev-1.13` | Model Jev routes with. See [Classifier snapshots](#classifier-snapshots). Can be overridden per profile. |
| `families` | list | single family | See [families](#families). |
| `default_family` | family id | first usable family | Used when Jev is unsure about the family (falls back to the first usable family if narrowed away). |
| `family_min_confidence` | 0–1 | `0.3` | Below this family confidence the `default_family` is used. |
| `route_min_confidence` | number 0–1 | `0` (off) | Route answers below this confidence go one level up. See [Uncertain routes](#uncertain-routes). Can be overridden per profile. |
| `family_rules` | list ≤ 12 strings | `[]` | Guidance for the family choice. |
| `routes` | list ≤ 12 | **required** | See [routes](#routes). |
| `rules` | list strings | `[]` | Shared route-choice rules (≤ 16 together with `extra_rules`, ≤ 400 chars each). |
| `stages` | list ≤ 32 | `[]` | See [stages](#stages). |
| `profiles` | mapping | `{}` | See [profiles](#profiles). |
| `retention_days`, `reuse_window_minutes`, `reuse_max_chars` | numbers | 45, 60, 300 | Chat observation only. |

Any of the profile keys below may also appear at top level as a default for all profiles.

## families

```yaml
families:
  - id: anthropic            # lowercase a-z 0-9 _ . - (max 32), unique, max 6 families
    description: >-          # max 600 chars; strengths, read by Jev
      Large existing codebases, reviews, writing.
  - id: openai
    description: Precise edits, algorithms, tests, terminal work.
default_family: anthropic
family_min_confidence: 0.3
```

Omit `families` for a single vendor; then routes may use the simple form (see below).

## routes

Ordered **weakest → strongest**. Floors and ceilings refer to this order.

```yaml
routes:
  - id: standard                       # unique
    description: >-                    # required, max 1200 chars: WHEN this route is enough
      One component, clear cause and acceptance criteria, no critical area.
    models:                            # one entry per declared family, all required
      anthropic: {provider: anthropic,    model: claude-sonnet-5-5, reasoning: medium}
      openai:    {provider: openai-codex, model: gpt-6.2-sol,       reasoning: medium}
```

- `provider` = a Hermes provider id (as in `hermes model`), `model` = the model id for that provider.
- `reasoning` ∈ `none, minimal, low, medium, high, xhigh` (plus any further level your Hermes version accepts, e.g. `max`; `validate.py` checks against the installed Hermes).
- Single-family form (no `families`): `{id, description, provider, model, reasoning}`.

## stages

Board-level rules matched against the **card title** (case-insensitive regex, first match wins).

```yaml
stages:
  - id: review-b                 # unique
    match: '\bReview B\b'        # Python regex, searched in the title
    families: [openai]           # optional: allowed families (intersected with the profile's)
    floor: standard              # optional: minimum route
    max_route: deep              # optional: maximum route
    assignees: [qa]              # optional: only cards of these profiles
    boards: [web]                # optional: only on these boards (slug; 'default' = default board)
    description: free text       # optional, ignored
```

- Order matters: put specific rules before generic ones (e.g. `'^[^:]*:\s*Fix\b'` before `'Re-?Test'`).
- A stage with exactly one route and one family is decided **without** a Jev call.
- Stage + profile constraints that leave no family or no route → that card is **not routed**
  (`invalid_config`); `validate.py` warns about such combinations.
- Unknown keys are an error (catches typos such as `flor:`).

## profiles

```yaml
profiles:
  qa:
    role: Independent reviewer and tester.   # ≤ 800 chars, sent to Jev
    floor_route: standard                    # never below this route
    allowed_routes: [standard, deep]         # subset of route ids
    allowed_families: [anthropic]            # subset of families (e.g. no access to a vendor)
    extra_rules: ["Security reviews -> deep"]
    examples: [...]
    kanban_routing: false                    # opt this profile out
```

Every profile that should be routed must be listed (possibly as `name: {}`).

## examples

```yaml
examples:                          # ≤ 24 per profile; borderline cases help most
  - task: "Fix a field mapping and add a regression test"
    route: standard
    family: openai                 # optional
    why: "one component, clear"    # optional, ≤ 200 chars
```

## Profile config.yaml keys

Set with `hermes -p <profile> config set plugins.entries.jev-router.settings.<key> <value>`:

| Key | Where | Meaning |
|---|---|---|
| `policy_file` | every routed profile | Path to the policy file, relative to the Hermes root or absolute. |
| `kanban_router` | exactly one profile | `true` runs the sweep loop in that profile's gateway. Its `.env` needs `OPENROUTER_API_KEY`. |
| `enabled` | any | `false` disables the plugin for the profile. |
| `observe_chats` | any | `false` = no chat-turn observation (no Jev call for chats); Kanban routing unaffected. Default `true`. |
| `jev_input` | any | Chat turns only: `excerpt` (default) or `summary` = only a content-free brief written by the model pinned in `auxiliary.jev_router_summary` (provider not `auto`/`openrouter`) goes to Jev; nothing is sent if that is not configured. |
| `classifier_model` | any | Classifier alias (lowercase `provider/model`, no `-YYYYMMDD`). Default `typesafe/jev-1.13`. Also settable in the policy file (top level or `profiles.<name>`). |
| `route_min_confidence` | any | `0`–`1`; route answers below it go one level up. Default `0` = off. Also settable in the policy file (top level or `profiles.<name>`). |
| `summary_max_chars` / `summary_timeout_seconds` | any | Brief length (100–1500, default 600) and timeout (2–120 s, default 20). |
| any policy key | any | Overrides the file for this profile only. |

## Uncertain routes

With `route_min_confidence` above 0, a route answer whose confidence is **below** the value (not equal
to it) is routed one level stronger. Order:

1. **Choice:** Jev picks a route and reports a confidence.
2. **Raise:** if unsure, exactly one level above Jev's own choice, in the order of `routes`.
3. **Bounds:** the result is kept between the floor and the ceiling (`floor_route`, stage `floor` /
   `max_route`, `allowed_routes`).

The raise starts from Jev's choice, not from the floor, so the two never add up: choice `routine`,
floor `standard`, unsure -> `standard`. The strongest offered route stays as it is, a card with only
one offered route is decided locally, and pins always win. Decisions store Jev's original answer
(`classifier_choice`, `confidence`) plus `confidence_raised` (true only if the uncertainty changed the
result); `floor_applied` counts bounds only. `report.py` shows how many decisions were raised.
Values above 0 are part of the policy hash; 0 leaves existing hashes unchanged. Cards that already
have a decision keep it.

## Classifier snapshots

The plugin requests the alias in `classifier_model` (default `typesafe/jev-1.13`). OpenRouter answers
with the snapshot it actually served, e.g. `typesafe/jev-1.13-20260917`. Accepted is exactly the
alias or the alias plus `-` and 8 digits, so a **new dated snapshot of the same version works
automatically**. Anything else (`typesafe/jev-1.14`, `typesafe/jev-1.13.1`, another provider) is
rejected as `classifier_error` and the card keeps its profile model. A version change is never
automatic: set `classifier_model` explicitly. Changing it changes the policy hash, so cards that
failed with `classifier_error` get a fresh attempt budget. `report.py` lists decisions per served
snapshot with first and last date.

## Validation and failure behaviour

| Situation | Effect |
|---|---|
| Policy file missing / unparsable / `required_sections` missing | Affected profiles are left alone this sweep: no new decisions, existing overrides untouched. Fix the file; routing resumes automatically. |
| Profile not listed under `profiles` | Not routed (left alone, as above). |
| Invalid `stages` | **All** Kanban routing pauses (logged): no new decisions, and overrides this plugin set on not-yet-started cards are reset to the profile default. Pins stay. |
| Invalid `kanban_boards` | Routing pauses (logged); nothing is changed. |
| Profile policy invalid (e.g. unknown route in `floor_route`) or stage × profile leaves no route/family | That card is not routed (`invalid_config`); an override this plugin set earlier is reset to the profile default. Pins stay. |
| Jev error / timeout | Card keeps the profile model; at most 3 attempts with backoff (30 s, 60 s, …), a policy change grants new attempts. |
| No `OPENROUTER_API_KEY` | Cards that need a Jev question keep the profile model (`missing_key`) until the key is present; cards with only one route and one family are still routed. |
| `HERMES_KANBAN_DB` set in the router's gateway | Only that pinned database is routed; `kanban_boards` is ignored (logged once). |
| Card pinned by a human/agent | Never changed. |
| Card already started | Never changed. |

Run `validate.py --policy <file>` (file only) or `--root <HERMES_ROOT>` (live installation) to see
exactly which rule fails. Always run it with the **Hermes venv python** and `HERMES_SRC` pointing at
the Hermes checkout (it needs Hermes' YAML loader and board listing):

```
HERMES_SRC=/path/to/hermes-agent /path/to/hermes/.venv/bin/python validate.py --policy routing/policy.yaml
```

## Cross-checks that are easy to miss

- `floor_route`, stage `floor` / `max_route` and every `examples[].route` must be among the routes the
  profile may use (`allowed_routes`). Example: a stage `floor: routine` applied to a profile with
  `allowed_routes: [standard, deep]` makes that profile's cards in that stage unroutable —
  `validate.py` warns about each such profile × stage combination.
- `default_family` falls back to the first family that is still usable after `allowed_families` /
  stage `families` narrowing.
- `stages` and `kanban_boards` take effect from the **router profile's** settings (normally the top
  level of the policy file). Putting them under `profiles.<other>` has no effect.
- Never put `kanban_router: true` into the policy file: every profile gateway would start its own loop.
  Set it in exactly one profile's `config.yaml`.
- Lists in profile overrides replace the file's list (use `extra_rules` to extend `rules`).
- The plugin's settings form (Desktop / `hermes plugins config`) stores `kanban_boards` as a list;
  `["all"]` means all boards.

## Complete minimal example

```yaml
policy_revision: 2026-01-01.r1
required_sections: [routes, profiles]
kanban_routing: true
kanban_boards: all
routes:
  - id: standard
    description: Bounded, well-specified work in one component.
    provider: anthropic
    model: claude-sonnet-5-5
    reasoning: medium
  - id: deep
    description: Several systems, critical areas or unknown root cause.
    provider: anthropic
    model: claude-opus-5-5
    reasoning: high
profiles:
  dev: {role: Implements features with tests.}
  qa: {role: Reviews and tests., floor_route: standard}
```

A two-family example with stages: [`examples/policy.example.yaml`](../examples/policy.example.yaml).
