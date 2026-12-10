# Data model

IDs are UUIDs. `enc` marks field-level encrypted columns (ADR 0005). Timestamps are UTC `timestamptz`. Django app in brackets.

```mermaid
erDiagram
  USER ||--o{ CONSENT_LEDGER : grants
  USER ||--o| SUBSCRIPTION : has
  USER ||--o{ INTERVIEW : takes
  USER ||--o{ PROTOCOL : owns
  INTERVIEW ||--o{ INTERVIEW_TURN : contains
  INTERVIEW ||--o| PROTOCOL : produces
  PROTOCOL ||--o{ PROTOCOL_SECTION : has
  PROTOCOL ||--o{ PROTOCOL_REVIEW : reviewed_by
  USER ||--o{ GOAL : owns
  PROTOCOL ||--o| GOAL : drives
  GOAL ||--o{ GOAL_VERSION : revised_as
  GOAL_VERSION ||--o| CALIBRATION : estimated_by
  GOAL ||--o{ CARD : has
  CARD ||--o{ CARD_TURN : contains
  GOAL ||--o{ PLAN_VERSION : planned_as
  PROTOCOL ||--o{ SPRINT : plans
  SPRINT ||--o{ TASK : contains
  PROTOCOL ||--o{ TRAIT : defines
  TRAIT ||--o{ PRACTICE : has
  PRACTICE ||--o{ PRACTICE_LOG : logged
  TRAIT ||--o{ TRAIT_RATING : measured
  USER ||--o{ DAILY_REFLECTION : writes
  USER ||--o{ DEEP_WORK_SESSION : runs
  USER ||--o{ WEEKLY_RITUAL : completes
  PROTOCOL ||--o{ READING_ITEM : sequences
  READING_ITEM ||--o{ KNOWLEDGE_NOTE : annotated
  USER ||--o{ COLLISION_NOTE : captures
  PROTOCOL ||--o{ LEGACY_MILESTONE : targets
  USER ||--o{ MENTOR_THREAD : has
  MENTOR_THREAD ||--o{ MENTOR_MESSAGE : contains
  MENTOR_THREAD ||--o{ THREAD_SUMMARY : summarised_by
  USER ||--o{ MEMORY_FACT : remembered
  USER ||--o{ LLM_USAGE : costs
  USER ||--o{ SAFETY_EVENT : triggers
  USER ||--o{ CALENDAR_LINK : connects
  USER ||--o{ ANALYTICS_EVENT_OUTBOX : emits
```

## Entities by Django app

| App | Table | Key fields |
|---|---|---|
| accounts | `user` | email, password (Argon2), display_name, timezone, locale, `ai_training_opt_out` (default true), `deleted_at` |
| accounts | `consent_ledger` | user, purpose (`ai_processing`, `analytics`, `marketing`, `terms`), version, granted bool, at, ip_hash. Append-only |
| billing | `subscription` | user, tier (`core`,`full`), status, source (`grant`,`web`,`apple`,`google_play`), current_period_end |
| protocol | `interview` | user, status, prompt_version, started_at, completed_at |
| protocol | `interview_turn` | interview, idx, question, answer `enc`, layer_input |
| protocol | `protocol` | user, interview, version, schema_version, status (`building`,`generating`,`ready`,`failed`; `building` = created by the Seed, sections arrive as cards complete; it becomes `ready` once the plan is built), prompt_version, model, accuracy_rating, `json` (validated, full) |
| protocol | `protocol_section` | protocol, key (`identity`,`character`,`knowledge`,`mission`,`daily_os`,`presence`,`legacy`,`checklist`,`sprint`), content jsonb, revision, generated_at |
| protocol | `protocol_review` | protocol, reviewer, accuracy 1-5, flags[], notes. Internal queue for first 500 |
| goals | `goal` | user, protocol (one-to-one, cascades, so a protocol reset or account deletion removes the goal and all below it). Holds no content |
| goals | `goal_version` | goal, version, schema_version, data `enc` (a `GoalModelV1`), reason (token). Append-only; highest version is current. Unique(goal, version) |
| goals | `card` | goal, key (`goal`,`reality`,`tradeoffs`,`plan`,`daily_os`,`knowledge`,`character`,`identity`,`legacy`,`presence`; validated in code), state (`locked`,`needs_input`,`calibrating`,`active`,`needs_review`), reason (token), slots `enc` (engine slot state). Unique(goal, key). State is stored because a card never returns to `locked` once opened |
| goals | `card_turn` | card, idx, slot, is_followup, question `enc`, options `enc`, answer `enc` (`{text, choices, skip}`), answered_at, prompt_version, model. Unique(card, idx); at most one unanswered turn per card; answer and answered_at are set together |
| goals | `calibration` | goal_version (one-to-one), effort_low_h, effort_likely_h, effort_high_h (0 < low <= likely <= high), status (`feasible`,`stretch`,`tradeoff`), feasibility jsonb (numbers only), prompt_version, model. Feasibility is recomputed in code as adherence moves; this is the snapshot taken with the estimate |
| goals | `plan_version` | goal, version, schema_version, goal_version, window_start_day (1 for the first plan), plan `enc` (a `PlanV1`), attempts (1, or 2 after a structured retry), prompt_version, model. Append-only, valid plans only: a build that fails twice is recorded on the plan card as `needs_review` / `plan_failed`, so no row holds a rejected plan |
| daily_os | `sprint` | protocol, starts_on, ends_on, goals jsonb |
| daily_os | `task` | sprint, `layer`, title, detail, block, minutes, due_date, recurrence, source (`checklist30`,`sprint90`,`mentor`,`user`,`seed`; `seed` is the first task the Seed creates, due today, never reconciled by `sync_protocol`), done_at. Plan fields (schema 2.0.0, all optional): milestone_id (id inside the protocol document, like `source_id`), fallback `enc`, fallback_minutes (1 to 15), if_then `enc` (`{if_cue, then_action}`). Milestones stay in the `sprint_90` section; the task's `milestone_id` points at one |
| daily_os | `daily_reflection` | user, date, answers `enc` (3 questions), rating |
| daily_os | `deep_work_session` | user, task?, started_at, ended_at, planned_min |
| daily_os | `weekly_ritual` | user, week_start, output_summary `enc`, completed_at |
| character | `trait` | protocol, name, statement, rationale, level |
| character | `practice` | trait, cadence (`daily`,`weekly`), description |
| character | `practice_log` | practice, date, done. Unique(practice, date) |
| character | `trait_rating` | trait, day_offset (0, 14, 30), score 1-5, note `enc`. North-star data |
| knowledge | `reading_item` | protocol, title, author, sequence, rationale, status, source_id (curated set) |
| knowledge | `knowledge_note` | item, destruction_test `enc`, notes `enc` |
| knowledge | `collision_note` | user, text `enc`, domains[] |
| knowledge | `curated_source` | title, url, summary, embedding. Retrieval corpus |
| presence | `presence_practice`, `wardrobe_audit` | Beta |
| legacy | `legacy_milestone` | protocol, horizon (`2y`,`5y`,`life`), statement, criteria jsonb, status |
| legacy | `quarterly_review`, `monthly_board` | Beta; board has four quadrants jsonb |
| mentor | `mentor_thread` | user, kind (`chat`,`weekly`,`board`,`sprint`), status (`open`,`paused_safety`) |
| mentor | `mentor_message` | thread, role, body `enc`, prompt_version, model, tokens |
| mentor | `thread_summary` | thread, text `enc`, covers_to_message |
| mentor | `memory_fact` | user, kind, text `enc`, embedding vector, supersedes, confidence, deleted_at |
| mentor | `proactive_job` | user, kind, scheduled_for, status, idempotency_key |
| mentor | `llm_usage` | user, task, model, input/output/cached tokens, cost, at |
| mentor | `safety_event` | user, thread, category, at. No content |
| analytics | `event_outbox` | name, user, props jsonb (no free text), sent_at |
| accounts | `calendar_link` | user, provider (`google`), token `enc`, scope, status |

## Notes
- `task.layer` enables "4 missed are all Knowledge" (PRD §7.2) as a plain GROUP BY.
- `protocol.json` stores the whole validated document; `protocol_section` rows enable revising one section without regeneration. Sections are the source of truth after first revision; `protocol.json` is regenerated from sections on read.
- Streaks are derived from `practice_log`, not stored.
- Hard delete cascades from `user`; `llm_usage` and `safety_event` are anonymised (user nulled) rather than retained with identity.

## Phase 2 as built
- `protocol_section.content` and `instruction` are **field-encrypted** (not plain jsonb as first drawn): section content embeds the user's own words, fears and constraints. Reviewers decrypt through the admin; every view is logged by protocol id only.
- `interview_turn` also stores `acknowledgement`, `progress`, `suggestions`, `multi_select`, `placeholder` so an interview can resume exactly.
- `protocol_event` is an append-only progress log (type + small data) that the SSE endpoint replays.
- `protocol.review_required` is true for the first 500 protocols; `protocol_review` rows are written from Django admin.
- `llm_usage` records task, model, prompt version and token counts only (no content).
- Revisions are append-only rows; the highest `revision` per `(protocol, key)` is current.
- `checklist_30` is stored as a section wrapper `{tasks: [...]}`; the assembled document exposes the bare list.

## Phase 3 as built
- `daily_os.sprint` (one per protocol), `daily_os.task` (materialised from `checklist_30` and `sprint_90`; `due_date = sprint start + due_day`, so Day 1 is due tomorrow; titles and details encrypted), `daily_os.dailyreflection` (answers encrypted, one per local day), `daily_os.deepworksession` (partial unique index: one running session per user), `daily_os.weeklyritual` (answers encrypted, one per week).
- `character.trait`, `character.practice` (materialised from the character section; archived rather than deleted when they carry history), `character.practicelog` (unique per practice and day), `character.traitrating` (day 0/14/30, the north-star measurement), `character.traitreflection` (monthly).
- `safety.safetyevent` (user, surface, category, time; no content).
- Streaks are derived from `practicelog`, never stored.
- Materialisation runs when a protocol becomes ready and after revisions of `character`, `checklist_30` or `sprint_90`; it is idempotent and never touches completion state.
