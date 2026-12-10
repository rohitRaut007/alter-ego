# Roadmap

Rewritten 10 Dec 2026 for progressive onboarding (ADR 0010). Team: one full-time developer from Mon 14 Dec 2026. Success metrics from PRD §10. Milestones are named M1–M8 so they do not clash with the PRD's phase numbers.

**Dates are proposed, pending product-owner acceptance**: Alpha with 20 users in mid-February 2027 (the previous 31 Dec 2026 gate cannot be met with the new onboarding) and public launch in Q3 2027 (the previous Q2 2027 is at risk; mobile is the long pole).

## Milestones

| Milestone | Dates | Scope | Output the user can see | Done when |
|---|---|---|---|---|
| M1 Goal engine API | 14 Dec 2026 – 3 Jan 2027 | ADR 0010 items E part 2 (7 prompts), C (services), D (endpoints, client), F (missing sections), G (unlock days), H (zod mirrors, tests) | Every new onboarding step callable through the API and typed client, still on the fake AI | Endpoints in OpenAPI, client regenerated, tests for every rule, CI green |
| M2 New onboarding on web | 4 – 17 Jan 2027 | Seed screen, dashboard cards, card questions, tradeoff choice, plan with milestones, fallback and if-then on Today, locked states instead of 404s; item J (delete the v1 interview and `checklist_30`) | First 10-minute task on screen about 3 minutes after sign-up | Loading, empty, success and error states on every new screen; old interview deleted |
| M3 Real AI and quality | 18 – 31 Jan 2027 | Provider chosen, one live call per provider, golden-persona test set, prompt tuning, item I (safety screening of card text) | Real AI text, quality scored against the persona set, cost per user known | Persona scores meet the bar; card text is safety-screened |
| M4 Alpha readiness | 1 – 14 Feb 2027 | Hosting, managed Postgres and Redis, Celery worker (move goal-engine model calls off the request), HTTPS, Sentry with scrubbing, backups, key rotation runbook, Playwright smoke tests, pages moved into features | Staging and production URLs | All five gates before real users closed (below) |
| Alpha | 15 Feb – 7 Mar 2027 | 20 invited users | Measured results | Onboarding completion above 70%, protocol rated accurate above 80%, D7 retention measured |
| M5 Scale and billing | Mar – Apr 2027 | 200 users, full Knowledge curriculum, prices and payments (ADR 0007) | Paid tiers live | Payments and entitlements tested end to end |
| M6 Mobile | Apr – Jun 2027 | One Expo app for iOS and Android: protocol, Daily OS, reminders, push, mentor, offline | App in the stores | A task completed offline syncs once on reconnect |
| M7 Google Calendar | May – Jun 2027, alongside M6 | Server-side Google OAuth replaces demo mode | Real calendar sync | Events created and updated idempotently |
| M8 Public launch | Q3 2027 | Launch, then Presence module and cohorts | Full product | PRD launch metrics tracked |

North star (trait or habit change within 30 days) is instrumented from Phase 3 (`trait_rating_submitted` at day 0, 14, 30).

## Gates before real users
1. Rotate the credential exposed in the legacy repo.
2. Provider DPA signed and unverified items in ADR 0006 confirmed.
3. Crisis resource list reviewed by a human.
4. Key backup and rotation runbook for field encryption.
5. Privacy notice and consent text reviewed.

## Risks to these dates
- The holidays (24 Dec to 1 Jan) slow M1.
- Prompt quality needs tuning time with a real provider, and that is not engineering time; M3 can slip if the first provider underperforms.
- Alpha needs human input outside engineering: the crisis resource review, the privacy text, and the provider agreement.

## Status
- **Phases 1–4 (old numbering): built.** Auth, consent ledger, entitlements, generated client, CI; interview, async protocol generation with validation and retry, SSE section reveal, revision, PDF, review queue; Daily OS and Character with the safety boundary; streaming mentor with memory, nudges and challenges; Knowledge, Legacy timeline, personality, calendar (demo), dashboard and settings. All on the fake provider.
- **Protocol schema 2.0.0 and the multi-provider LLM layer (ADR 0012): built.**
- **M1 Goal engine API: built on `feat/api-llm-task-prompts`.** The 7 prompts with deterministic fakes, services for Seed, cards, calibration, tradeoffs, plans (one structured retry, then `needs_review`) and drafts on unlock days (Character day 3, Identity day 14, Legacy day 30 on the Full tier), 7 endpoints with OpenAPI and the typed client, readers that handle missing sections, zod mirrors. Model calls run in the request until M4 moves them to Celery.
- **Next: M2**, the new onboarding on the web, then item J.
