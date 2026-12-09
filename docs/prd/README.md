# Usher — Product Requirements

Usher is a self-hosted media catalog backend: a canonical database of film and
television, assembled from bulk open datasets and enriched on demand, with
pluggable *sources* (Emby first) telling it where each title can actually be
watched.

This directory is the **living PRD**. It states what Usher does as user-facing
behaviour, one concern per document, and not the reasoning behind it.

## What lives where

| Document | Purpose | Status |
|---|---|---|
| [00-overview.md](00-overview.md) | Vision, goals, non-goals, success criteria | ✅ agreed |
| [01-architecture.md](01-architecture.md) | System shape, layering, ports & adapters | ✅ agreed |
| [02-data-model.md](02-data-model.md) | Canonical entities, identity, enrichment tiers | ✅ agreed |
| [03-sources-and-sync.md](03-sources-and-sync.md) | Source adapters, push events, priority queue | ✅ agreed |
| [04-catalog-bootstrap.md](04-catalog-bootstrap.md) | Bulk dataset import, licensing rules | ✅ agreed |
| [05-search-and-similarity.md](05-search-and-similarity.md) | Search, embeddings, similarity | ✅ agreed |
| [06-rows-and-recommendations.md](06-rows-and-recommendations.md) | Row hierarchy, LLM curation | ✅ agreed |
| [07-client-api.md](07-client-api.md) | HTTP surface, streaming updates, playback | ✅ agreed |
| [08-operations.md](08-operations.md) | Config, errors, testing, deployment | ✅ agreed |
| [09-roadmap.md](09-roadmap.md) | Phasing and milestones | 🔶 provisional |
| [10-telemetry-and-dashboards.md](10-telemetry-and-dashboards.md) | Instrumentation, metrics, Grafana dashboards | ✅ agreed |

**The design spec is a separate artifact.** The PRD says what Usher does; a
spec is the point-in-time, reviewed design handed to an implementation plan.
When the two disagree, the PRD is authoritative and the spec is stale.

Current spec: [`docs/specs/2026-07-28-usher-v1-design.md`](../specs/2026-07-28-usher-v1-design.md)

## Implementation plans

Point-in-time task breakdowns handed to implementation. Like specs, these are
historical once executed; the PRD above stays authoritative when they disagree.

The second column is headed *Scope* rather than *Milestone* because not every
plan is a milestone — a quality-eval phase and two one-off fixes are not.

| Plan | Scope | Status |
|---|---|---|
| [2026-07-28-m1-foundation.md](../plans/2026-07-28-m1-foundation.md) | M1 — Foundation | ✅ complete |
| [2026-07-30-m2-bootstrap.md](../plans/2026-07-30-m2-bootstrap.md) | M2 — Catalog bootstrap (PRD [04](04-catalog-bootstrap.md) Phases 0–2) | ✅ complete |
| [2026-07-30-m3-emby-adapter.md](../plans/2026-07-30-m3-emby-adapter.md) | M3 — Emby adapter (PRD [03](03-sources-and-sync.md)) | ✅ complete |
| [2026-07-31-m4-ingest.md](../plans/2026-07-31-m4-ingest.md) | M4 — Ingest pipeline (PRD [03](03-sources-and-sync.md) stages 1–3) | ✅ complete |
| [2026-08-01-m5-push.md](../plans/2026-08-01-m5-push.md) | M5 — Push and read-through (PRD [03](03-sources-and-sync.md) push lane, [07](07-client-api.md) `GET /titles/{id}` and `GET /events`) | ✅ complete |
| [2026-08-02-m6-search.md](../plans/2026-08-02-m6-search.md) | M6 — Search (PRD [03](03-sources-and-sync.md) stage 4 and all of [05](05-search-and-similarity.md)) | ✅ complete — its Meilisearch gate ran and failed; the two-tier suggest it obliged shipped in M9 |
| [2026-08-03-m7-rows.md](../plans/2026-08-03-m7-rows.md) | M7 — Rows (all of [06](06-rows-and-recommendations.md) but LLM curation, plus [07](07-client-api.md)'s `GET /home`) | ✅ complete |
| [2026-08-06-m8-curation.md](../plans/2026-08-06-m8-curation.md) | M8 — Curation ([06](06-rows-and-recommendations.md)'s *LLM curation* section, [10](10-telemetry-and-dashboards.md)'s `llm_calls`, M6's query expansion, the genome's tag vocabulary) | ✅ complete — two of its own claims were refuted by its live run: query expansion measured *worse*, and most generated headings were the genre labels the prompt forbids |
| [2026-08-10-m9-api-surface.md](../plans/2026-08-10-m9-api-surface.md) | M9 — API surface (all four of [07](07-client-api.md)'s endpoint tables, [10](10-telemetry-and-dashboards.md)'s `search_queries`, the IMDb bulk expansion in [04](04-catalog-bootstrap.md)) | ✅ complete — two of its own measurements came back as refusals and both shipped as such: the IMDb entity design failed its size bar and was withdrawn, and the tag-genome similarity term was removed on a measured coverage floor |
| [2026-08-13-m10-hardening.md](../plans/2026-08-13-m10-hardening.md) | M10 — Hardening ([08](08-operations.md)'s failure, backup and secrets sections, all of [10](10-telemetry-and-dashboards.md)'s dashboards and alerts, and the public release) | ✅ complete — Phases 0–2 gated; Phase 3 closes with R13, the tag `v0.1.0` on PR #44's merge commit |
| [2026-08-18-e1-eval-skeleton-and-suggest.md](../plans/2026-08-18-e1-eval-skeleton-and-suggest.md) | E1 — quality evals, phase 1 of 4 (**not a milestone**): the `usher.eval` skeleton and the suggest surface | ✅ merged — ⏳ three `fuzzy recall_at_5` bars stay open, because filling them from an unrepaired system would pin a bar its fix fails |
| [2026-08-19-rating-provenance-split.md](../plans/2026-08-19-rating-provenance-split.md) | Rating provenance (**neither a milestone nor an eval phase**): the three `titles` columns written by two sources each | ✅ complete — each rating column now names its source, and the rollback table `titles_rating_backup_20260819` must not be dropped without an operator's say-so |
| [2026-08-21-issue-41-resumable-watch-lane.md](../plans/2026-08-21-issue-41-resumable-watch-lane.md) | Resumable watch lane (**neither a milestone nor an eval phase**): the watch-state walk checkpointed on its `StartIndex` so a transient failure costs one page rather than the whole walk | ✅ complete — the live deployment's watch walk has run to completion, and its lane runs cursored deltas; ⏳ nothing schedules a source's first watch walk, and closing #41 is the owner's call; its resume is withdrawn by sync correctness (PR #97) |
| [2026-09-12-stage-1a-shared-infrastructure.md](../plans/2026-09-12-stage-1a-shared-infrastructure.md) | M10's polish pass, stage 1A: the reader slot, the narrow scope, the non-finite refusal | ✅ complete — lands with M10 in PR #44 |
| [2026-10-01-fast-first-sync.md](../plans/2026-10-01-fast-first-sync.md) | Fast first sync (**neither a milestone nor an eval phase**): a million-item first sync usable within two minutes, complete within about an hour, and resumable — [03](03-sources-and-sync.md)'s walk, [07](07-client-api.md)'s progress fields, [08](08-operations.md)'s settings, [10](10-telemetry-and-dashboards.md)'s instruments | ✅ landed (PR #94, PR #95), and its acceptance walk passed: the watch state in 87 s, every movie and series in 472 s, the whole library in 3,262 s |
| [2026-10-05-sync-correctness.md](../plans/2026-10-05-sync-correctness.md) | Sync correctness (**neither a milestone nor an eval phase**): the owner's rulings on fast first sync's review concerns — [03](03-sources-and-sync.md)'s walk, resume and watch lane, [02](02-data-model.md)'s `sync_runs` and `sync_run_units` | ✅ landed (PR #97) |
| [2026-10-06-send-to-screen-slice-1.md](../plans/2026-10-06-send-to-screen-slice-1.md) | Send to a screen, slice 1 (**neither a milestone nor an eval phase**): Usher reads the house's screens from Home Assistant, confirms a player once, and ranks every way to play a title on them, sending nothing yet — [01](01-architecture.md)'s `Players` port, [07](07-client-api.md)'s Players routes, [08](08-operations.md)'s settings | ✅ Tasks 1–16 landed (PR #99); Task 17, the live acceptance, passed: confirm wrote only the two labels and `usher` on the Apple TV, and `/ways` ranked a real title's copies |
| [2026-10-07-confirmed-retraction.md](../plans/2026-10-07-confirmed-retraction.md) | Confirmed retraction (**neither a milestone nor an eval phase**): slice 1 of the A+ sync program — a full walk's sweep and a push removal retract only what the source confirms gone — [03](03-sources-and-sync.md)'s retraction and push lane, [10](10-telemetry-and-dashboards.md)'s counter and panel | ✅ landed (PR #100), and its live acceptance passed: every retraction asked of Emby was gone, the first full walk's 10,746 and the 1,661 since |
| [2026-10-19-adaptive-page-size.md](../plans/2026-10-19-adaptive-page-size.md) | Adaptive page size (**neither a milestone nor an eval phase**): slice 2a of the A+ sync program — each Emby adapter's listing pages start at `USHER_SOURCE_PAGE_SIZE` and climb to the fastest size up to `USHER_SOURCE_PAGE_SIZE_MAX` — [03](03-sources-and-sync.md)'s walk, [10](10-telemetry-and-dashboards.md)'s gauge and panel | ✅ landed (PR #108), and its live acceptance passed: a full walk in 569 s against 1,772 s, its pages settled at 8,000 |
| [2026-11-02-every-version-own-file.md](../plans/2026-11-02-every-version-own-file.md) | Every version playable, slice 1 (**neither a milestone nor an eval phase**): each copy describes and plays its own file — [02](02-data-model.md)'s MediaItem, [03](03-sources-and-sync.md)'s playback and sweep, [07](07-client-api.md)'s `/play` order, [10](10-telemetry-and-dashboards.md)'s counter | ✅ landed (PR #113), and its live acceptance passed: 462 of 462 sampled copies describe and play their own file, 40 of 40 ranged reads report the copy's own size, and no fallback |
| [2026-11-07-self-healing-lane.md](../plans/2026-11-07-self-healing-lane.md) | Self-healing sync, slice 1 (**neither a milestone nor an eval phase**): a push lane stops only when retrying cannot help — it keeps trying through an outage, waits a day on a rejected login and comes back after a crash, and `usher set-credentials` stores a new password — [08](08-operations.md)'s degradation table and secrets, [03](03-sources-and-sync.md)'s push health, [10](10-telemetry-and-dashboards.md)'s counter | ✅ landed (PR #116), and its live acceptance passed: on 2026-11-19 an outage reached the failure ceiling and the lane came back by itself 66 minutes later, on attempt 22, with no restart between |
| [2026-11-18-presence-pass.md](../plans/2026-11-18-presence-pass.md) | Self-healing sync, slice 2 (**neither a milestone nor an eval phase**): a presence pass every 6 hours, and within an hour of a push connection, lists every id a source serves, retracts what the source confirms gone and reads what Usher does not hold; `usher.sync.repairs` counts it and `Sync stale` watches it — [03](03-sources-and-sync.md)'s lanes, [08](08-operations.md)'s scheduled work and degradation table, [10](10-telemetry-and-dashboards.md)'s instruments, panels and alerts | ✅ landed, acceptance pending |
| [2026-11-09-because-you-watched-rows.md](../plans/2026-11-09-because-you-watched-rows.md) | Because You Watched rows (**neither a milestone nor an eval phase**): rows built from named, recommended and close titles, stored per seed by a scheduled job, watched cards marked — [06](06-rows-and-recommendations.md)'s provider and caching, [10](10-telemetry-and-dashboards.md)'s LLM purpose | 🔨 in review; Task 10 (live acceptance) 📋 planned |
| [2026-11-18-details-similar-rows.md](../plans/2026-11-18-details-similar-rows.md) | Details page similar titles (**neither a milestone nor an eval phase**): a title's "Similar titles" section shows its stored Because You Watched row with posters, and opening the page of a title with no row builds one in the background — [05](05-search-and-similarity.md)'s similarity, [06](06-rows-and-recommendations.md)'s stored rows, [07](07-client-api.md)'s route, [01](01-architecture.md)'s job kinds | 🔨 in review; Task 7 (live acceptance) 📋 planned |

## Conventions for maintaining this

- **One concern per file.** If a file starts covering two subsystems, split it.
- **State the behaviour, not the reasoning.** A PRD section says what Usher
  does; the argument for it belongs with the code or the plan that made it.
- **Mark uncertainty explicitly.** Use ⏳ for not-yet-designed and 🔶 for
  provisional. Never leave silent placeholders — an unmarked section reads as
  settled when it isn't.
- **A stated fact that stops being true is corrected, not left standing.**
