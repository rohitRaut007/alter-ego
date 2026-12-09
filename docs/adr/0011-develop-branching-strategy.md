# ADR 0011: `develop` integration branch

Status: Accepted · Date: 2026-12-09

## Context
The repo was trunk-based: short-lived branches merged straight into `main`. More than one person now contributes, and work arrives in large pieces (the goals foundation, the Phase 4 mentor UI). An unrelated legacy branch (`ashwini/alter-ego-final`, a Lovable/TanStack/Supabase app with no shared history) showed the cost of having no shared integration point: work built against a different layout, stack and lockfile can only be found out at merge time, and `main` is the only place to find out.

## Decision
- `main` is stable and release-ready. Nothing lands on it except release PRs and hotfixes.
- `develop` is the integration base. It must stay green: CI runs on every PR and on every push to `main` and `develop`.
- Feature work: branch from `develop` as `type/scope-desc`, open the PR into `develop`. Conventional Commits and the scope list in `CLAUDE.md` are unchanged.
- Release: a PR from `develop` into `main`.
- Hotfix: branch from `main`, PR into `main`, then merge `main` back into `develop` so the fix is not lost.
- Contributors branch from `develop` in the monorepo layout. A branch with unrelated history, `supabase/` or browser-side LLM keys is rejected in review. The CI "One lockfile" job enforces the lockfile rule automatically.

## Consequences
- One more long-lived branch to keep in step with `main`; hotfixes must be merged back.
- `main` moves less often, so a release PR is a reviewable unit.
- GitHub settings are outside the repo and must be done by an admin: protect `develop` (require the CI checks and a PR), and consider making it the default branch so new PRs target it.
- `CLAUDE.md` (Conventions) and `.github/workflows/ci.yml` are updated with this ADR.
