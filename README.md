# jev-router — Hermes plugin

Routes **Kanban cards** to a model family, model and reasoning level chosen by
[`typesafe/jev-1.13`](https://openrouter.ai) (via OpenRouter), before the dispatcher starts the
worker. Chat turns are only observed (recommendation recorded, request unchanged).

- **Route** (e.g. routine / standard / deep / expert) = how strong the model must be.
- **Family** (e.g. anthropic / openai) = which vendor's model fits the task. Jev answers both in one
  call (~0.3 s). A low-confidence family answer falls back to `default_family`.
- **Stages** = board-level rules on the card title (regex): restrict families, set a route floor or
  ceiling. Example: "Review 3a" → anthropic only, "Review 3b" → openai only, "Ship-Gate" → at least
  standard.
- **Pins win.** A card created with `model`/`provider` (human or agent) is never changed. Claimed
  cards are never touched. A Jev failure leaves the profile default (no invented route), bounded
  retries with backoff.
- **Privacy.** Jev gets a bounded, redacted excerpt (title + body, secrets of the assignee profile
  removed). Stored: metadata only (route, family, model, confidence, timings), never task text.

Requires Hermes ≥ 0.22.5. Uses the documented per-task overrides (`model_override`,
`provider_override`, `reasoning_effort`). Note: `hermes plugins validate` warns about private core
imports (`hermes_cli.kanban_db`, `utils.fast_safe_load`); re-run the tests after Hermes upgrades.

## Install

Visual overview of the setup on a fresh installation: [`docs/configuration.html`](docs/configuration.html)
(download and open in a browser).

1. Copy this directory to `<HERMES_HOME>/plugins/jev-router/` of every profile that should be routed
   (or the root home for the default profile) and enable it:
   `hermes -p <profile> plugins enable jev-router`
2. Put `OPENROUTER_API_KEY` into the `.env` of the router profile (and of profiles whose chats should
   be observed).
3. Write one policy file (start from `examples/policy.example.yaml`), e.g. `<HERMES_ROOT>/routing/policy.yaml`.
4. Per profile:
   ```
   hermes -p <profile> config set plugins.entries.jev-router.settings.policy_file routing/policy.yaml
   ```
   In exactly **one** profile per board additionally:
   ```
   hermes -p <profile> config set plugins.entries.jev-router.settings.kanban_router true
   ```
   The loop runs inside the gateway process of that profile and sweeps the board every 5 s.

Nothing else is needed: the router re-reads the policy file on change (mtime), no restart.

## Policy file

```yaml
policy_revision: 2026-01-01.r1     # bump on every content change (reports group by it)
kanban_routing: true               # route cards of all profiles using this file
kanban_board: default              # board the router profile sweeps
families:  [{id, description}]     # description = strengths, read by Jev
default_family: anthropic
family_min_confidence: 0.3
family_rules: [...]                # optional guidance for the family choice
routes:                            # ascending strength; one target per family
  - id: standard
    description: "when this route is enough"
    models:
      anthropic: {provider: anthropic, model: ..., reasoning: medium}
      openai:    {provider: openai-codex, model: ..., reasoning: medium}
rules: [...]                       # shared route rules
stages:                            # first match on the card title wins
  - {id: review-a, match: '\bReview 3a\b', families: [anthropic], floor: standard}
profiles:                          # per-profile additions/overrides
  my-qa: {role: "...", floor_route: standard, allowed_routes: [...], allowed_families: [...],
          extra_rules: [...], examples: [{task, route, family?, why?}]}
```

Precedence: file top level < `profiles.<name>` < the profile's own `plugins.entries.jev-router.settings`.
Without `families`, routes may use the simple single-family form `{id, description, provider, model, reasoning}`.

Validation is all-or-nothing: an invalid policy for a profile means **no routing** for its cards
(recorded as `invalid_config`), never a partial policy. Invalid `stages` pause Kanban routing (log
warning, own pending overrides are cleared) until fixed.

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
- One profile: `profiles.<name>.kanban_routing: false` in the policy file (or the profile's own setting).
- Disabling the plugin in a profile clears this plugin's pending overrides on that profile's cards.

## Report

`python3 report.py [--root HERMES_ROOT] [--json|--rows]` — decisions joined with card outcomes
(runs, rework, blocks, failures, working time) per profile / stage / route@family. No task text.

## Tests

```
HERMES_SRC=/path/to/hermes-agent /path/to/hermes/venv/bin/python tests/test_shadow.py
HERMES_SRC=... .../python tests/test_kanban_router.py
HERMES_SRC=... .../python tests/test_families_stages.py
```
Real temporary Kanban DB, no network, no credentials.
