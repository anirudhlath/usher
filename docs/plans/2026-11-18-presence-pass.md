# Self-Healing Sync, Slice 2: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A presence pass runs every 6 hours, and within an hour of a push connection. It lists every id a source serves, retracts what the source confirms gone, and reads what the source lists that Usher does not hold. What it repaired is counted, and an alert fires when passes stop completing.

**Architecture:**
- **A new port method, `list_ids()`,** pages over the whole source with no description. In `EmbyAdapter` it runs on its own `PageSizer`, which climbs from 10,000 to 50,000.
- **`PresencePass` (`services/presence.py`) is one pass over one source.** It closes the gap as a reconnect does, lists every id, and compares the ids against the source's rows, read in keyset chunks. It then retracts what the source confirms gone, through the push lane's retraction code. Finally it reads what is listed and not held available, 100 ids a request, and ingests it.
- **`PresenceJob` (`services/presence_job.py`) is the scheduled job `sync.presence`.** It runs on a second `Scheduler` that holds only sync jobs, in the server and in `usher schedule`. A push lane's connection asks it for a pass. The job reads its history from `sync_runs`, so a restart forgets only what it was asked.
- **Telemetry:** a counter `usher.sync.repairs`, a gauge `usher.sync.age`, an alert `Sync stale`, two panels, and the scheduler's `job` attribute renamed `scheduled_job`.

**Tech Stack:** Python 3.13, httpx, SQLAlchemy async over asyncpg, PostgreSQL 17 (testcontainers), loguru, OpenTelemetry metrics, pytest with strict mypy over `tests/`. The console's generated types are regenerated once (TypeScript, `openapi-typescript`).

**Spec:** `docs/specs/2026-11-05-self-healing-sync-design.md`, **slice 2 only**. That means "Slice 2: a presence pass, every 6 hours and after a reconnect", "What heals what", and the slice 2 parts of "Testing", "Acceptance", "Rollout", "Out of scope" and "Honest caveats". Read it before any task. It is a point-in-time record, so never edit it. Slices 3 to 5 get their own plans.

## Decisions this plan makes

The spec leaves these to the builder. Each is settled here so no task re-opens it.

1. **Three new modules, each with one job:**
   - `services/presence.py` holds the pass.
   - `services/presence_job.py` holds the scheduled job.
   - `services/heartbeat.py` holds the heartbeat loop the pass and `ReconcileService` share.
2. **`list_ids` reads like `list_items`.**
   - The abstract declaration is `def list_ids(self) -> AsyncGenerator[list[str]]`. It yields every external id the source lists, a page at a time. It covers the same population `list_items(None)` walks, and it raises a `UsherPortError` rather than end early.
   - In `EmbyAdapter`, the query is `_listing_query(None, None)` with `Fields=DateCreated`, `EnableUserData=false` and `EnableImages=false` laid over it. So `SortBy`, `SortOrder`, `Recursive` and `IncludeItemTypes` are the walk's, and `OffsetWindow`'s keyed judgement still has `DateCreated` to read.
   - New constants: `ID_FIELDS: Final = "DateCreated"`, `ID_PAGE_SIZE: Final = 10_000` and `ID_PAGE_SIZE_MAX: Final = 50_000`.
   - New constructor keywords: `id_page_size: int = ID_PAGE_SIZE` and `id_page_size_max: int = ID_PAGE_SIZE_MAX`. They build `self._id_sizer`.
   - `_pages` and `_page` take the sizer as a keyword, `sizer: PageSizer`, and every existing caller passes `sizer=self._sizer`.
3. **`PageSizer` gains `listing: str = "items"`,** and its gauge's labels become `{"source": ..., "listing": ...}`. The id listing's sizer passes `listing="ids"`.
4. **The compare is one pass over the source's rows.**
   - `listed` is the set of ids `list_ids` yielded, so an id listed twice counts once.
   - The rows come from `MediaItemRepository.availability_page`, `rows_per_read` at a time, with a commit after each read so no transaction stays open between them. A read shorter than `rows_per_read` is the last.
   - Each row sorts into one of these:
     - **candidates:** available and not listed.
     - **pending:** listed and not held available. Each available listed row is struck out of a copy of `listed`, and what is left at the end is pending.
     - **retracted_listed:** held unavailable and listed.
   - `total` is the number of rows read.
5. **The ceiling comes before anything is asked.**
   - If `candidates and len(candidates) > total * max_retract_fraction`, the run is `FAILED`.
   - Its `error` is `str(AvailabilitySweepRefused(would_retract=len(candidates), total=total, ceiling=max_retract_fraction))`, and its `error_code` is `RETRACTION_ERROR_CODE`.
   - The ceiling uses `>`, as the sweep's does.
6. **The removals.**
   - `asked_at = now()` is taken before the question.
   - The question is `confirmed_gone(adapter, candidates, source=source.name, path="presence")`.
   - Then `retract_confirmed(..., unseen_since=asked_at)` runs over the gone ids, `ids_per_read` at a time.
   - Served candidates get no write at all.
7. **The reads go through `adapter.confirm_gone(chunk)` directly,** `ids_per_read` ids a call, and the adapter asks for 100 per request. *Why:* that keeps `usher.sync.retraction.checks` counting removal questions only.
   - Each chunk's `observed_at` is `now()` taken just before its read. *Why:* that is the earliest stamp, so a push removal that lands during the read still retracts it.
   - What is served goes to `ingest_batch`, with one commit per chunk. `ingest_batch` queues the follow-up jobs itself, so an unmatched row queues its jobs as any new item does.
   - Then `title.updated` is published for every outcome with a `title_id`, `data={"fields": ["availability"]}`, as `_apply_items` does.
8. **The read bound:** if `max_items and len(pending) > max_items`, the run is `FAILED` after the removals. Its `error_code` is `READ_CEILING_ERROR_CODE = "presence_read_ceiling"`, and its `error` names both numbers and `USHER_PUSH_GAP_MAX_ITEMS`. Nothing is read.
9. **A rejected login.**
   - A `PortAuthFailed` anywhere in a pass records `error_code = REJECTED_LOGIN_ERROR_CODE = "rejected_login"`.
   - The day's hold lives in the job. It reads `runs.latest_run(source.id, SyncRunKind.PRESENCE)`: a `FAILED` run with that code, less than `REJECTED_LOGIN_HOLD = timedelta(days=1)` old by its `started_at`, holds the source.
   - The hold ends early when `runs.latest_completed_cursor(source.id, kind)`, for any `SyncRunKind` member, is later than that `started_at`.
   - `usher sync --kind presence` never reads the hold.
10. **Every timestamp is `started_at`:**
    - `last_done()` reads `latest_completed_cursor`, which answers `started_at`;
    - the hold is measured from `started_at`;
    - an ask is cleared by a pass that began after it.
11. **The heartbeat.**
    - A pass first runs `runs.close_abandoned(source.id, (SyncRunKind.PRESENCE,), now=now(), error=ABANDONED_ERROR)`, then adds its run with `heartbeat_at` set, and commits.
    - `beating(work, beat, *, every=heartbeat_seconds)` wraps the listing, the removal question and each read, none of which touches the session.
    - The gap close is not wrapped, because in `usher sync` it shares the session. The pass beats just before it and just after it instead.
    - A cancel runs `close_cancelled(runs, run.id, rollback=..., commit=..., source=source.name)` and re-raises.
12. **The gap close is one function.** `composition.close_gap(work, settings, source, adapter, *, user_id)` is today's `LaneSupervisor._close_gap` body moved verbatim, log lines included, and `_close_gap` delegates to it.
    - The job's pass passes the lanes' `work`.
    - `usher sync` passes `lambda: contextlib.nullcontext(pipeline)`, which `async with` accepts.
    - Under `USHER_PUSH_GAP_CLOSE=never` the pass's step 1 logs and does nothing, as the lane does.
13. **`PresenceUnit` is what one scope reaches.** It is a frozen dataclass with four fields:
    - `sources: Callable[[], Awaitable[Sequence[Source]]]` returns all sources, and the job keeps the `enabled` ones;
    - `runs: SyncRunRepository`;
    - `open_adapter: Callable[[Source], Awaitable[SourceAdapter | None]]`;
    - `pass_over: Callable[[Source, SourceAdapter], Awaitable[SyncRun | None]]`.

    `PresenceScope = Callable[[], AbstractAsyncContextManager[PresenceUnit]]`.

    `run()` opens one scope to choose which sources are due, one per source to pass over it, and one at the end to refresh the gauge's snapshot.
14. **Due, per source:** `last is None or now - last >= self.period`, where the period is the job's own. Sources run oldest first, with `None` before any time. An ask makes every source that has gone an hour without a pass due. The spec states this as a caveat rather than solving it, because production has one source.
15. **Asks.**
    - `ask(source_id)` stores `now()` as that source's latest ask.
    - `period` is `min(self._period, ASKED_PERIOD)` while any ask is stored, where `ASKED_PERIOD = timedelta(hours=1)`.
    - After a `COMPLETED` pass, the source's ask is deleted if it is at or before `began`, the job's `now()` just before that pass. A failed pass clears nothing.
16. **Failures don't stop the other sources.** Any of these puts the source's name in `PresencePassFailed`:
    - a `FAILED` run;
    - a source with no stored credentials;
    - an `Exception` escaping a pass, which is also logged with `logger.exception`.

    That exception is raised once every due source has had its turn, and `CancelledError` propagates at once. If nothing failed, `run()` answers `DONE` when a pass ran and `DECLINED` when none did.
17. **The age snapshot.**
    - It maps each enabled source's name to the newer of its pass and its walk, or to `source.created_at` when it has neither.
    - `last_done()` and the end of `run()` replace it.
    - `ages()` returns `{(name, "presence"): seconds}`, computed with the job's clock when it is read, with no database call.
18. **The run's counts:**
    - `items_seen` is `len(listed)`;
    - `items_retracted` is the rows retracted;
    - `items_matched` and `items_unmatched` are the sums of the reads' `IngestResult`s.

    A `FAILED` run saves the counts it reached.

    **The repairs counter.** After every pass that has a run, `COMPLETED` or `FAILED`, `usher.sync.repairs` gets all three kinds added, zeros included, so every series exists from the first pass and `increase()` reads its first repair.
19. **Two schedulers.**
    - `Scheduler` gains `lane: str = "scheduler"`, and its task is named `f"usher.lane.{lane}"`.
    - `build_sync_scheduler(...)` returns `(Scheduler(..., lane="scheduler.sync"), job_or_None)`. It registers the job only when `presence_period_hours > 0`.
    - `register_scheduler_gauges` is handed `lambda: {**general.read(), **sync.read()}`.
20. **A connection asks.**
    - `PushSupervisor` gains `connected: Callable[[Source], None] | None = None`. It is called once per opened connection, right after `adapter.events()` is entered and before `_gap`, and never on a deferral.
    - `LaneSupervisor._launch` passes `None` under `USHER_PUSH_GAP_CLOSE=never` and `self._ask_for_pass` otherwise.
    - `_ask_for_pass` is a no-op while no job is registered.
21. **What stays as it is:**
    - no migration;
    - `_ITEM_LANES`, `_TRIGGERABLE_SYNC_LANES` and `_ITEM_WALKS` unchanged, so a pass is never a delta's cursor, never triggered by `POST /admin/sources/{id}/sync`, and never a source status's "last sync";
    - `test_two_due_jobs_run_one_at_a_time` untouched.
22. **The log lines.** None of them carries a host, a user id or a credential.
    - Counts, INFO, once per pass with a run: `"{source}'s presence pass: {listed} listed, {asked} asked, {gone} gone, {served} served, {read} read, {created} created, {restored} restored"`.
    - Failure, WARNING: `"{source}'s presence pass failed: {error}"`.
    - Skip, INFO: ``"not passing over {source}: no full walk of it has completed; run `usher sync` first"``.
    - Hold, INFO: ``"not passing over {source}: its login was rejected at {at}, so it waits until {until} or until a run on it completes. Store the new password with `usher set-credentials` and restart Usher"``.
23. **Status rows go straight to `✅ landed, acceptance pending` in the slice's own PR**, as slice 1's did. Task 9's flip to accepted is a docs PR the owner merges.

## Global Constraints

**Scope and safety**

- **Slice 2 only.** None of the following:
  - Alertmanager or publishing the rule file;
  - a weekly walk or a versions pass;
  - a change to a delta's cursor;
  - several listing requests in flight;
  - a pass asked for by a push removal of an id Usher holds no row for.
- **Branch `feat/presence-pass`,** from main at `86f26b36`. The PR is based on main.
- **Never undo with `git checkout`, `restore`, `stash` or `reset`;** `reset --soft` is fine. Every plant comes after the task's commit, with a `cp` backup in `/var/tmp/presence-pass/plants/`, a `grep` showing it landed, and each restore checked with `diff`.
- **No implementer talks to a real server.** Tasks 8 and 9 are the controller's. Shared Emby gets GETs only, and Task 9's two plants, which write to production's database, wait on the owner's go. **No credential, token, user id or host enters the repo.**
- **Merging deploys to production and starts passes,** because production's scheduler is already on. The merge is the owner's, and only when no walk is running (`docker ps --filter name=usher-prod-sync`).
- **`gen:types` runs only against a dumped file:** `USHER_ORIGIN` names a directory holding `openapi.json`. Never `localhost:8100`, which is production.
- **Layering:** `services/` depends only on `domain/` and `ports/`, and `lint-imports` enforces it.
- **Secrets are `SecretStr`,** unwrapped at the point of use, and never logged, printed or put in an exception message.

**Writing rules**

- The `guard-prose` hook caps Python prose: a module docstring at 3 lines, a def docstring at 20, and a comment block at 5. Python comments carry no dates, no hex, no "measured", no `ADR-` and no 🔴.
- **TDD.** Every behaviour change starts with a failing test, run and seen failing for the stated reason.
- **The PRD is updated in the same commit as the behaviour it describes,** stating behaviour, not reasoning. A replaced statement goes; it never stands beside the new one.
- **Never edit an earlier spec or plan.**
- Commit messages read `area: sentence`, with **no trailers and no model identifiers**.
- **A clock in a test starts at `1_000.0`, or at a fixed aware datetime, never at 0.** A threshold gets a fixture standing on the boundary, read off the collaborator.

**Commands**

- **Iterate:** `PYTHONDONTWRITEBYTECODE=1 uv run pytest <file> -p no:randomly`
- **Gate,** once per task, before its commit: `uv sync --extra eval && uv run ruff check . && uv run ruff format --check . && uv run mypy src tests && uv run lint-imports && PYTHONDONTWRITEBYTECODE=1 uv run pytest -p no:randomly`
- **Docs:** `PYTHONDONTWRITEBYTECODE=1 uv run pytest -p no:randomly tests/unit/test_docs_currency.py tests/unit/test_docs_pointers.py tests/unit/test_dashboards.py tests/unit/test_prd_10_panel_backing.py tests/unit/test_alerts.py`
- **Console,** for a task that touches `web/`: `npm run verify` from `web/`.
- **A plant's failure:** `PYTHONDONTWRITEBYTECODE=1 uv run pytest <case> -p no:randomly 2>&1 | grep -E '^E .*<the assertion or its message>'`

## Review Focus

These are the five inputs the spec implies and no other case reaches, most likely first. Each one's test is a step in the task named.

1. **A listing that names an id twice,** as Emby's overlapping pages can. It is counted once and asked about once. Task 3, `test_a_duplicate_id_across_pages_is_counted_once`.
2. **More rows than one read,** including a read boundary on the last row. Every row is compared exactly once. Task 3, `test_more_rows_than_one_read_are_each_compared_once`, parametrised over 4 and 5 rows at `rows_per_read=2`.
3. **Two sources, the first failing.** The second still gets its pass, and the raise names only the first. Task 5, `test_a_failure_does_not_stop_the_other_sources_and_the_job_raises_naming_it`.
4. **A deploy in the middle of a pass.** The run is closed as cancelled, and the committed chunks stay. Task 3, `test_cancelling_a_pass_closes_its_run_as_cancelled`.
5. **The scheduler on with passes off** (`USHER_PRESENCE_PERIOD_HOURS=0`). A connection asks nothing and raises nothing, and the sync scheduler holds no job. Task 6, `test_with_no_presence_job_a_connection_asks_nothing_and_raises_nothing`.

## File map

| File | Task | What changes |
|---|---|---|
| `src/usher/ports/source.py:393` | 1 | `list_ids` |
| `src/usher/adapters/emby/adapter.py` | 1 | The constants, `_id_sizer`, `list_ids`, `_pages`/`_page` taking a sizer |
| `src/usher/adapters/emby/sizer.py` | 1 | The `listing` label |
| `tests/fakes/source_adapter.py:321`, `tests/fakes/emby_harness.py` | 1 | The fake's `list_ids`, and the harness's small id pages |
| `tests/contract/source_adapter_contract.py`, `tests/unit/test_adapters_emby_adapter.py`, `tests/unit/test_adapters_emby_sizer.py` | 1 | The new cases |
| `dashboards/03-pipeline.json:820-868`, `dashboards/README.md:1279-1300`, `tests/unit/test_dashboards.py:1105-1127` | 1 | Panel 13 groups by `listing` too |
| `docs/prd/03-sources-and-sync.md:94`, `docs/prd/10-telemetry-and-dashboards.md:144, :175-185` | 1 | `list_ids`, and the label |
| `src/usher/domain/sync.py:14-26` | 2 | `PRESENCE`, and the docstring |
| `web/src/api/schema.d.ts` | 2 | Regenerated |
| `src/usher/ports/repository/media_item.py`, `src/usher/db/repositories/media_item.py`, `tests/fakes/media_item_repository.py`, `tests/contract/media_item_repository_contract.py` | 2 | `availability_page` |
| `src/usher/services/retraction.py`, `src/usher/services/push.py:238-288` | 2 | `retract_confirmed` and the `"presence"` path; `_apply_removal` calls it |
| `src/usher/services/heartbeat.py` (create), `src/usher/services/reconcile.py:760-775` | 2 | `beating`; `_beating` calls it |
| `src/usher/composition.py:192-275, :372`, `tests/unit/test_api_lanes.py:451`, `tests/unit/test_composition.py:191` | 2 | `Pipeline.rollback` |
| `src/usher/services/presence.py`, `tests/unit/test_services_presence.py`, `tests/integration/test_services_presence.py` (all create) | 3 | The pass |
| `src/usher/composition.py`, `src/usher/api/lanes.py:478-533` | 3 | `close_gap` moves; `build_presence_pass` |
| `docs/prd/10-telemetry-and-dashboards.md`, `tests/unit/test_telemetry_metric_names.py:185` | 3, 5 | The two new rows; 48, then 49, then 50 |
| `src/usher/cli.py` | 4, 6 | `--kind presence`, `sync-status`; then `usher schedule` |
| `tests/unit/test_cli.py`, `tests/unit/test_cli_schedule.py` | 4, 6 | The new cases |
| `docs/guide/command-line.md`, `.claude/rules/config-cli-and-deployment.md`, `CLAUDE.md`, `CHANGELOG.md` | 4, 6, 7 | The command, `--kind`, the label rename |
| `src/usher/services/presence_job.py`, `tests/unit/test_services_presence_job.py` (create) | 5 | The job |
| `src/usher/config.py:354-366`, `.env.example:146-165` | 5 | `USHER_PRESENCE_PERIOD_HOURS` |
| `src/usher/telemetry.py` | 5, 7 | `register_sync_age_gauges`; then `scheduled_job` |
| `src/usher/services/scheduler.py` | 5, 7 | `lane`; then `scheduled_job` |
| `src/usher/services/push.py:342-393`, `src/usher/api/lanes.py` | 6 | `connected`, the second scheduler, `_ask_for_pass` |
| `tests/unit/test_services_push.py`, `tests/unit/test_api_lanes.py` | 6 | The new cases |
| `docs/prd/03-sources-and-sync.md`, `docs/prd/08-operations.md`, `docs/guide/configuration.md:251-262` | 4, 6 | Passes, their refusals, the scheduler |
| `src/usher/ports/scheduler.py:27-37`, `tests/unit/test_services_scheduler.py`, `tests/unit/test_telemetry_scheduler.py:12` | 7 | `scheduled_job` |
| `dashboards/alerts/usher.yml`, `dashboards/03-pipeline.json`, `dashboards/README.md`, `tests/unit/test_alerts.py:362, :1181` | 7 | `Sync stale`, `Push down`'s words, two panels |
| `docs/plans/progress.md`, `docs/prd/README.md` | 8, 9 | The status rows |

These stay as they are:
- `test_two_due_jobs_run_one_at_a_time`;
- `_ITEM_LANES`, `_TRIGGERABLE_SYNC_LANES` and `_ITEM_WALKS`;
- the walk's sweep;
- `SourceStatus` and `GET /admin/sources/{id}/status`;
- every earlier spec and plan.

---

### Task 1: `list_ids`, every id a source lists

**Files:**
- Modify: `src/usher/ports/source.py:393`, `src/usher/adapters/emby/adapter.py:98-142, :238-262, :407-512, :555-612`, `src/usher/adapters/emby/sizer.py:41-50, :122-124`, `tests/fakes/source_adapter.py:321`, `tests/fakes/emby_harness.py:100`, `dashboards/03-pipeline.json:820-868`, `dashboards/README.md:1279-1300`, `docs/prd/03-sources-and-sync.md:94`, `docs/prd/10-telemetry-and-dashboards.md:144, :175-185`
- Test: `tests/contract/source_adapter_contract.py`, `tests/unit/test_adapters_emby_adapter.py`, `tests/unit/test_adapters_emby_sizer.py`, `tests/unit/test_dashboards.py:1105-1127`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `SourceAdapter.list_ids(self) -> AsyncGenerator[list[str]]` (abstract);
  - `FakeSourceAdapter.list_ids`, in pages of `self.page_size` over what `_walk_items(None)` yields, so `unlist`, `go_offline` and `fail_after` act on it as they act on a walk;
  - `EmbyAdapter(..., id_page_size=ID_PAGE_SIZE, id_page_size_max=ID_PAGE_SIZE_MAX)`;
  - `PageSizer(floor, ceiling, *, source, listing="items")`.

- [ ] **Step 1: Write the contract cases**

These go in `SourceAdapterContract`, so both the fake and Emby run them. `EmbyHarness` builds its adapter with `id_page_size=PAGE_SIZE` and `id_page_size_max=PAGE_SIZE`, so an id listing spans pages as the walk does.

| Case | Asserts |
|---|---|
| `test_list_ids_names_every_listed_item_across_pages` | Premise: `len(pages) >= 2`. Each page is a `list` of `str`, and their union is exactly the ids given |
| `test_list_ids_lists_what_list_items_lists` | The union equals `{item.external_id async for item in adapter.list_items()}` over the same library |
| `test_list_ids_leaves_out_a_removed_item` | Given 3, `remove_item` one: the union is the other two |
| `test_list_ids_raises_when_the_listing_fails_midway` | `fail_after_items(n)` below the count given. Premise: a page arrived. Iterating then raises a `UsherPortError` |

- [ ] **Step 2: Write the Emby and sizer cases**

In `test_adapters_emby_adapter.py`, using its wire helpers (`_recorded`, `_listings`) and `ticking()`:

| Case | Asserts |
|---|---|
| `test_list_ids_asks_for_no_description` | Every `/Items` request carries `Fields=DateCreated`, `EnableUserData=false` and `EnableImages=false`, and `SortBy`, `SortOrder`, `Recursive` and `IncludeItemTypes` equal the walk's. `EnableTotalRecordCount` is `true` on the first request and `false` on every later one |
| `test_list_ids_climbs_its_own_page_size_and_stops_at_its_ceiling` | `id_page_size=2` and `id_page_size_max=8`, with enough items to climb. The `Limit`s sent start at 2, reach 8, and none passes 8. The gauge's readings labelled `listing="ids"` reach `8.0` |
| `test_list_ids_leaves_the_walks_page_size_alone` | Premise: the `listing="ids"` readings took at least two values. No reading labelled `listing="items"` was written, and a walk afterwards sends the adapter's `page_size` as its first `Limit` |
| `test_the_id_listing_defaults_are_ten_thousand_climbing_to_fifty_thousand` | `ID_PAGE_SIZE == 10_000` and `ID_PAGE_SIZE_MAX == 50_000`. A default adapter's first id request sends `Limit=10000` |
| `test_an_id_listing_entry_with_no_id_is_malformed` | An entry rendered without `Id` raises `PortDataMalformed` |

In `test_adapters_emby_sizer.py`, `test_a_sizer_labels_its_listing` checks two things:
- `PageSizer(2, 8, source="A", listing="ids").report()` reads `{"source": "A", "listing": "ids"}`;
- with no `listing`, the reading is `{"source": "A", "listing": "items"}`.

- [ ] **Step 3: Run them and see them fail**

Run: `PYTHONDONTWRITEBYTECODE=1 uv run pytest tests/unit/test_source_adapter_contract.py tests/unit/test_adapters_emby_contract.py tests/unit/test_adapters_emby_adapter.py tests/unit/test_adapters_emby_sizer.py -p no:randomly`
Expected: the new cases fail with `AttributeError` on `list_ids`, and the sizer case with `TypeError` on `listing`. Everything else passes.

- [ ] **Step 4: Implement**

Decisions 2 and 3. An entry whose `Id` is missing or not a `str` raises `PortDataMalformed`, as the walk's parser does.

- [ ] **Step 5: Run them and see them pass**

Run: the Step 3 command. Expected: all pass.

- [ ] **Step 6: The panel and the words**

- **Panel 13 in `dashboards/03-pipeline.json`.** Its expression becomes `max by (source, listing) (usher_source_listing_page_size_ratio)`, and its legend `{{source}} {{listing}}`. In `test_dashboards.py:1123`, the grouped labels become `[{"source", "listing"}]`.
- **`dashboards/README.md` §13.** The block shows the new expression. Add one sentence: the `listing` label is `items` for the walks and `ids` for the presence pass's id listing, which climbs from 10,000 to 50,000 on its own.
- **PRD 03:94.** Name `list_ids` beside `list_items`: the ids alone, on the walk's sort, with a page size of its own climbing from 10,000 to 50,000.
- **PRD 10:144.** The labels become `source, listing`. Add the same sentence as the README's to the note at 175-185.

- [ ] **Step 7: Run the docs tests and the gate, then commit**

```bash
git add src/usher/ports/source.py src/usher/adapters/emby/adapter.py src/usher/adapters/emby/sizer.py tests/fakes/source_adapter.py tests/fakes/emby_harness.py tests/contract/source_adapter_contract.py tests/unit/test_adapters_emby_adapter.py tests/unit/test_adapters_emby_sizer.py tests/unit/test_dashboards.py dashboards/03-pipeline.json dashboards/README.md docs/prd/03-sources-and-sync.md docs/prd/10-telemetry-and-dashboards.md
git commit -m "emby: list every id a source serves, on a page size of its own"
```

- [ ] **Step 8: Plant the two defects the new cases name**

- `list_ids` passing `sizer=self._sizer`: `test_list_ids_leaves_the_walks_page_size_alone` fails.
- Dropping `EnableImages` from the query: `test_list_ids_asks_for_no_description` fails.

---

### Task 2: What the pass stands on

**Files:**
- Create: `src/usher/services/heartbeat.py`, `tests/unit/test_services_heartbeat.py`
- Modify: `src/usher/domain/sync.py:14-26`, `src/usher/ports/repository/media_item.py`, `src/usher/db/repositories/media_item.py`, `tests/fakes/media_item_repository.py`, `src/usher/services/retraction.py`, `src/usher/services/push.py:238-288`, `src/usher/services/reconcile.py:760-775`, `src/usher/composition.py` (`Pipeline`, `build_pipeline`), `tests/unit/test_api_lanes.py:451`, `tests/unit/test_composition.py:191`, `web/src/api/schema.d.ts` (regenerated)
- Test: `tests/contract/media_item_repository_contract.py`, `tests/contract/sync_run_repository_contract.py`, `tests/unit/test_telemetry_retraction.py`, `tests/unit/test_services_push.py`, `tests/unit/test_services_reconcile.py`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `SyncRunKind.PRESENCE = "presence"`.
  - `MediaItemRepository.availability_page(self, source_id: uuid.UUID, *, after: str | None, limit: int) -> list[tuple[str, bool]]`. It returns `(external_id, available)` for this source's rows whose `external_id` is above `after`, ordered by `external_id`, at most `limit` of them, through `uq_media_items_source_external`.
  - `retract_confirmed(media_items: MediaItemRepository, events: EventPublisher, commit: Callable[[], Awaitable[None]], source_id: uuid.UUID, gone: Collection[str], *, unseen_since: AwareDatetime) -> int`. In order: retract, then commit only when something was retracted, then publish `title.updated` with `{"fields": ["availability"]}` for each target, sorted as `_apply_removal` sorts them. It returns the count retracted.
  - `confirmed_gone(..., path: Literal["sweep", "push", "presence"])`.
  - `beating[T](work: Coroutine[Any, Any, T], beat: Callable[[], Awaitable[None]], *, every: float) -> T`, which is `ReconcileService._beating`'s loop moved verbatim. `_beating` calls it.
  - `Pipeline.rollback: Callable[[], Awaitable[None]]`, after `commit`, which `build_pipeline` fills with `session.rollback`.

- [ ] **Step 1: Write the cases**

| Case | Where | Asserts |
|---|---|---|
| `test_availability_page_reads_every_row_once_in_order` | media item contract | Five rows `id-1`…`id-5`, three available and two retracted (premise: both values stored). Pages of 2, each `after` the last id of the one before, hold 2, 2 and 1 rows, and a fourth page is empty. Their concatenation is all five pairs in `external_id` order |
| `test_availability_page_reads_only_its_source` | media item contract | Another source's row never appears |
| `test_a_presence_run_is_stored_and_read_back` | sync run contract | A `PRESENCE` run saved and read back has `kind is SyncRunKind.PRESENCE` |
| `test_a_presence_run_is_never_a_delta_cursor` | `test_services_reconcile.py` | A completed `PRESENCE` run newer than the newest completed `FULL`. Premise: it is newer. `cursor_for(source, SyncRunKind.DELTA)` answers the `FULL` run's `started_at` |
| `test_retract_confirmed_retracts_commits_once_and_publishes_each_target_in_order` | `test_services_push.py` | Two gone rows matched to titles `t1` and `t2` (premise: `str(t1) < str(t2)`), plus one unmatched. It returns 3, commits exactly once, and publishes `[t1, t2]`, each with `data == {"fields": ["availability"]}` |
| `test_retract_confirmed_writes_and_commits_nothing_when_the_guard_spares_every_row` | `test_services_push.py` | A row stamped after `unseen_since`: it returns 0, with no commit and nothing published |
| `test_confirmed_gone_counts_the_presence_path` | `test_telemetry_retraction.py` | `usher.sync.retraction.checks` reads `{"source": ..., "path": "presence", "outcome": "gone"}` and `"served"`, with the counts asked |
| `test_beating_beats_while_the_work_runs_and_returns_its_result` | `test_services_heartbeat.py` | `every=0.01`. The work waits on an `Event` set by the second beat. The result comes back, and `beats >= 2` |
| `test_beating_leaves_no_work_running_when_it_raises` | `test_services_heartbeat.py` | The work raises: the same exception arrives, and the work task is `done()` |

- [ ] **Step 2: Run them and see them fail**

Run: `PYTHONDONTWRITEBYTECODE=1 uv run pytest tests/unit/test_media_item_repository_contract.py tests/unit/test_sync_run_repository_contract.py tests/integration/test_media_item_repository.py tests/integration/test_sync_run_repository.py tests/unit/test_services_reconcile.py tests/unit/test_services_push.py tests/unit/test_telemetry_retraction.py tests/unit/test_services_heartbeat.py -p no:randomly`. The integration files need Docker.
Expected: `AttributeError` on `PRESENCE` and `availability_page`, and `ImportError` on `retract_confirmed` and `services.heartbeat`.

- [ ] **Step 3: Implement**

- **`SyncRunKind`'s docstring** no longer calls `FULL` "the nightly walk". `FULL` is a walk with no `since`. `PRESENCE` lists every id and repairs what differs. It is never a delta's cursor and is never resumed.
- **`availability_page`** in Postgres is one keyset `SELECT` on the default collation, so the unique index serves the `ORDER BY`.
- **`_apply_removal`** calls `retract_confirmed` and keeps its INFO line, now after the publish. Its docstring changes in Task 6, once passes run.
- **`build_pipeline`** fills `rollback=session.rollback`.

- [ ] **Step 4: Run them and see them pass, then run the whole suite**

Expected: all pass. `_apply_removal`'s existing cases pass unchanged, and so do `ReconcileService`'s heartbeat cases.

- [ ] **Step 5: Regenerate the console's types**

Dump the OpenAPI document with `create_app` and the settings `tests/unit/test_api_openapi.py:112` builds. Write it to `/var/tmp/presence-pass/openapi/openapi.json`, then run `USHER_ORIGIN=/var/tmp/presence-pass/openapi npm run gen:types` from `web/`.

`git diff web/src/api/schema.d.ts` must show only `SyncRunKind`'s new member and its docstring. If it shows anything else, stop and report it; never hand-edit the file. Then run `npm run verify`.

- [ ] **Step 6: The words**

Run `grep -n 'watch_state' docs/prd/02-data-model.md docs/prd/03-sources-and-sync.md docs/prd/07-client-api.md`. Wherever a list names the kinds a sync run can be, add `presence`.

- [ ] **Step 7: Run the docs tests and the gate, then commit**

```bash
git add src/usher/domain/sync.py src/usher/ports/repository/media_item.py src/usher/db/repositories/media_item.py tests/fakes/media_item_repository.py tests/contract/media_item_repository_contract.py tests/contract/sync_run_repository_contract.py src/usher/services/retraction.py src/usher/services/push.py src/usher/services/heartbeat.py src/usher/services/reconcile.py src/usher/composition.py tests/unit/test_api_lanes.py tests/unit/test_composition.py tests/unit/test_services_heartbeat.py tests/unit/test_telemetry_retraction.py tests/unit/test_services_push.py tests/unit/test_services_reconcile.py web/src/api/schema.d.ts docs/prd
git commit -m "sync: a presence run kind, a keyset read of a source's rows, and the push lane's retraction shared"
```

- [ ] **Step 8: Plant**

- `availability_page` with `>=` for `>`: the first contract case fails on a repeated row.
- `retract_confirmed` committing when nothing was retracted: its second case fails.

---

### Task 3: The pass

**Files:**
- Create: `src/usher/services/presence.py`, `tests/unit/test_services_presence.py`, `tests/integration/test_services_presence.py`
- Modify: `src/usher/composition.py`, `src/usher/api/lanes.py:478-533`, `docs/prd/10-telemetry-and-dashboards.md:117-166`, `tests/unit/test_telemetry_metric_names.py:185`

**Interfaces:**
- Consumes: Task 1's `list_ids`; Task 2's `availability_page`, `retract_confirmed`, `confirmed_gone(path="presence")`, `beating`, `Pipeline.rollback` and `SyncRunKind.PRESENCE`.
- Produces:
  - In `services/presence.py`:
    - `PresencePass(*, runs, media_items, ingest: IngestService, events, commit, rollback, close_gap: GapCloser, max_retract_fraction: float, max_items: int, heartbeat_seconds: float = 60.0, rows_per_read: int = ROWS_PER_READ, ids_per_read: int = IDS_PER_READ, now: Callable[[], AwareDatetime] = <UTC now>)`.
    - `async run(self, source: Source, adapter: SourceAdapter) -> SyncRun | None`. It returns `None`, having asked and written nothing, when no `FULL` run of the source has completed. It never raises a `UsherPortError`.
    - Constants: `ROWS_PER_READ: Final = 10_000`, `IDS_PER_READ: Final = 1_000`, `READ_CEILING_ERROR_CODE`, `REJECTED_LOGIN_ERROR_CODE`.
    - The counter `usher.sync.repairs` (unit `"1"`, attributes `source` and `kind`) on `metrics.get_meter("usher.sync")`.
  - In `composition.py`:
    - `close_gap(work: UnitOfWork, settings: Settings, source: Source, adapter: SourceAdapter, *, user_id: Callable[[], Awaitable[uuid.UUID]]) -> None`;
    - `build_presence_pass(pipeline: Pipeline, settings: Settings, events: EventPublisher, *, close_gap: GapCloser, max_retract_fraction: float | None = None) -> PresencePass`. `None` reads `settings.sync_max_retract_fraction`, and `max_items` is `settings.push_gap_max_items`.

- [ ] **Step 1: Write the unit cases**

Use a `FakeSourceAdapter`, the fake repositories and a real `IngestService`, as `test_services_reconcile.py`'s `_Fixture` builds them. Add a `close_gap` that journals its call and can save a `FAILED` `DELTA` run, and a clock that moves a second per read. "Unchanged" means the fake repository's rows are equal before and after.

| Case | Asserts |
|---|---|
| `test_a_source_with_no_completed_walk_gets_no_request_and_no_run` | `run` returns `None`. The adapter's journal holds no `list_ids` and the closer was not called. No run is stored |
| `test_the_gap_closes_before_the_listing_and_a_failed_delta_does_not_stop_it` | The journal reads `["close_gap", "list_ids", …]`. The `DELTA` run is `FAILED` and the `PRESENCE` run `COMPLETED`, with different ids |
| `test_a_listing_that_fails_midway_asks_nothing_and_writes_nothing` | `fail_after(1)`: `FAILED` with `error_code is None`, `confirm_calls == []`, rows unchanged, and nothing published |
| `test_a_rejected_login_records_its_code` | `reject_credentials()`: `FAILED` with `error_code == "rejected_login"` |
| `test_over_the_ceiling_nothing_is_asked` | 8 rows, fraction 0.25, 3 candidates: `FAILED`, `error_code == "availability_ceiling"`, `error == str(AvailabilitySweepRefused(would_retract=3, total=8, ceiling=0.25))`, and `confirm_calls == []` |
| `test_on_the_ceiling_the_pass_goes_on` | The same with 2 candidates, both gone: both retracted, and `COMPLETED` |
| `test_a_full_retraction_allowed_retracts_every_gone_row` | `max_retract_fraction=1.0`, all 8 unlisted and gone: 8 retracted |
| `test_over_the_read_bound_nothing_is_read_and_removals_still_happen` | `max_items=3`, 4 pending and 1 gone candidate: `FAILED`, `error_code == "presence_read_ceiling"`, `items_retracted == 1`, and no row created |
| `test_on_the_read_bound_every_pending_id_is_read` | `max_items=3`, 3 pending: three rows created, `COMPLETED` |
| `test_served_candidates_get_no_write` | An unlisted but served row: its stored row is equal before and after, and it is asked about once |
| `test_retracted_rows_no_listing_names_are_never_asked_about` | No `confirm_calls` set contains that id |
| `test_a_duplicate_id_across_pages_is_counted_once` | A listing yielding one id on two pages: `items_seen` counts it once, and no confirm call contains it twice |
| `test_more_rows_than_one_read_are_each_compared_once` | Parametrised over 4 and 5 rows at `rows_per_read=2`. Premise: `availability_page` was called `ceil(n / 2) + (n % 2 == 0)` times. The one gone row on the last page is retracted, and the listed rows are unchanged |
| `test_cancelling_a_pass_closes_its_run_as_cancelled` | The adapter's `confirm_gone` waits on an `Event`. Cancelling raises `CancelledError`, the stored run is `FAILED` with `CANCELLED_ERROR`, and rows are unchanged |
| `test_a_pass_publishes_each_repaired_title_with_its_availability` | A retracted, a created and a restored row: three `title.updated` events, each with `data == {"fields": ["availability"]}` |
| `test_the_counter_counts_each_kind` | One retracted, one created and one restored: `usher.sync.repairs` reads `1` for each `kind`, labelled `source`. A second pass with nothing to repair leaves each at `1`, and all three series exist |
| `test_one_info_line_gives_the_counts` | Two listed held rows, one unlisted gone, one unlisted served, one listed new and one listed held retracted. Exactly one line: `Living Room Emby's presence pass: 4 listed, 2 asked, 1 gone, 1 served, 2 read, 1 created, 1 restored`. Derive the numbers from the fixture, not from the line |
| `test_a_beat_moves_the_heartbeat_while_the_listing_runs` | `heartbeat_seconds=0.01` and a slow listing: the stored `heartbeat_at` took at least two values |
| `test_an_abandoned_pass_is_closed_before_a_new_one_starts` | A `RUNNING` `PRESENCE` run with a stale heartbeat is `FAILED` with `ABANDONED_ERROR` afterwards |

- [ ] **Step 2: Write the cases on real Postgres**

In `tests/integration/test_services_presence.py`, build the pass with the Postgres repositories as `tests/integration/test_services_reconcile.py`'s `_service` does, over a `FakeSourceAdapter`. Seed a completed `FULL` run, and one row of each kind, each stamped `last_seen_at` in the past. Before each assertion, assert its own premise. "No write" means the row's `xmin` is the same before and after.

| Row | Premise | After the pass |
|---|---|---|
| listed, held available | available and listed | No write, and `last_seen_at` unchanged |
| not listed, served (`unlist`) | available and unlisted | No write |
| not listed, gone (`forget`) | available and unlisted | Retracted, and its title published |
| listed, not held | no row | Created, `last_seen_at` equal to the clock's value before its read, and published |
| listed, held retracted | unavailable and listed | Available again, counted `restored`, and published |
| not listed, held retracted | unavailable and unlisted | Untouched, and in no `confirm_calls` set |

Then add `test_a_row_a_push_stamps_after_asked_at_is_spared`. The adapter's `confirm_gone` stamps the candidate with `mark_seen(..., seen_at=now())` and commits before answering it gone. The row stays available, and `items_retracted == 0`.

- [ ] **Step 3: Run them and see them fail**

Run: `PYTHONDONTWRITEBYTECODE=1 uv run pytest tests/unit/test_services_presence.py tests/integration/test_services_presence.py -p no:randomly`
Expected: `ImportError` on `usher.services.presence`.

- [ ] **Step 4: Implement**

Decisions 4 to 9, 11, 12, 18 and 22.

- **The FAILED arms** save the counts made so far, add the repairs made so far, and log the WARNING.
- **`LaneSupervisor._close_gap`** becomes `await close_gap(self._work, self._settings, source, adapter, user_id=self._user_id)`.

- [ ] **Step 5: Run them and see them pass, then run the whole suite**

Expected: all pass, the lanes' gap cases unchanged.

- [ ] **Step 6: The catalogue**

PRD 10 gains the row `` | `usher.sync.repairs` | counter | source, kind | ✅ presence pass | ``. Add a note: `kind` is `retracted`, `created` or `restored`, the drift push and deltas missed. `test_telemetry_metric_names.py`'s count goes from 48 to 49.

- [ ] **Step 7: Run the docs tests and the gate, then commit**

```bash
git add src/usher/services/presence.py src/usher/composition.py src/usher/api/lanes.py tests/unit/test_services_presence.py tests/integration/test_services_presence.py docs/prd/10-telemetry-and-dashboards.md tests/unit/test_telemetry_metric_names.py
git commit -m "sync: a presence pass retracts what is gone and reads what is missing"
```

- [ ] **Step 8: Plant the four defects the new cases name**

- `asked_at` taken after the question: `test_a_row_a_push_stamps_after_asked_at_is_spared` fails.
- `>=` for `>` in the ceiling: `test_on_the_ceiling_the_pass_goes_on` fails.
- A `mark_seen` over the served candidates: the integration case's served row fails on `xmin`.
- `observed_at` taken after the read: the created row's `last_seen_at` fails.

---

### Task 4: `usher sync --kind presence`, and `sync-status` names every kind

**Files:**
- Modify: `src/usher/cli.py:114, :307-395, :437-470, :1960`, `docs/guide/command-line.md:108-130`, `docs/prd/08-operations.md:239-265`, `.claude/rules/config-cli-and-deployment.md`, `CLAUDE.md` (the `usher sync` line), `CHANGELOG.md`
- Test: `tests/unit/test_cli.py`

**Interfaces:**
- Consumes: Task 3's `build_presence_pass`, `close_gap` and `PresencePass.run`.
- Produces:
  - `SYNC_KINDS == ("full", "delta", "presence")`;
  - `_sync_failed(runs, refused=(), skipped=())`.

- [ ] **Step 1: Write the cases**

| Case | Asserts |
|---|---|
| `test_sync_takes_presence_as_a_kind` | `parse_args(["sync", "--kind", "presence"]).kind == "presence"`. `watch_state` is still refused |
| `test_a_presence_sync_runs_the_pass_once_per_source_with_no_watch_walk_after` | The pass is called once per enabled source, with `max_retract_fraction` 0.25, and the pipeline's `watch.sync` is not called by `_sync` |
| `test_allow_full_retraction_hands_the_pass_a_fraction_of_one` | With `--allow-full-retraction` the fraction is `1.0` |
| `test_a_failed_presence_pass_exits_non_zero_and_names_the_flag_on_a_ceiling` | A `FAILED` run with `availability_ceiling`: `SystemExit`, with the message naming `usher sync --allow-full-retraction` |
| `test_a_skipped_presence_pass_exits_non_zero_and_says_why` | `run` returns `None`. The source's name and ``a presence pass needs a completed full walk; run `usher sync` first`` are on stdout or in the exit message, and the exit is non-zero |
| `test_a_presence_sync_by_hand_ignores_the_days_hold` | A `FAILED` `rejected_login` run an hour old: the pass is still called |
| `test_sync_status_lists_the_newest_run_of_each_kind_beyond_the_five` | Six `PRESENCE` runs, all newer than one `FULL`. Premise: the `FULL` is not among the five newest. The output holds five presence lines, and the `FULL` line after them |

- [ ] **Step 2: Run them and see them fail**

Run: `PYTHONDONTWRITEBYTECODE=1 uv run pytest tests/unit/test_cli.py -p no:randomly`
Expected: the parser refuses `presence`, and the `sync-status` case finds no `FULL` line.

- [ ] **Step 3: Implement**

- **`_sync` gains a `presence` arm,** per source:
  - `build_presence_pass(pipeline, settings, pipeline.events, close_gap=..., max_retract_fraction=1.0 if allow_full_retraction else None)`;
  - the closer runs on the command's own session: `close_gap(lambda: contextlib.nullcontext(pipeline), settings, source, adapter, user_id=...)`, where `user_id` is an `async` function answering the command's `user_id`;
  - it prints the run line the walk prints;
  - a `None` goes into `skipped`, and a `FAILED` run into `failed`;
  - no watch walk follows it.
- **`_sync_failed`** adds a line for `skipped`: ``f"skipped {', '.join(skipped)}: a presence pass needs a completed full walk; run `usher sync` first"``.
- **`_sync_status`** appends, after the five and the live walk, the newest run of each `SyncRunKind` member not already listed, in the enum's order.

- [ ] **Step 4: Run them and see them pass**

Run: the Step 2 command. Expected: all pass.

- [ ] **Step 5: The words**

- **PRD 08's degradation table gains two rows,** after "A refused availability sweep":
  - **A presence pass over the retraction ceiling:** nothing is asked, and the run is `FAILED` with `availability_ceiling`. The operator step is `usher sync --kind presence --allow-full-retraction`.
  - **A presence pass over the read bound:** the removals happen, nothing is read, and the run is `FAILED` with `presence_read_ceiling`. A full walk reads them.
- **`docs/guide/command-line.md`** gets an example of `usher sync --kind presence`, says what it does in one line, and says it needs a completed full walk.
- **`.claude/rules/config-cli-and-deployment.md`'s** "`--kind` is `full` or `delta` only" becomes `full`, `delta` or `presence`.
- **`CLAUDE.md`'s `usher sync` line** shows `[--kind delta|presence]`.
- **`CHANGELOG.md`'s Unreleased** gets an "Added" line.

- [ ] **Step 6: Run the docs tests and the gate, then commit**

```bash
git add src/usher/cli.py tests/unit/test_cli.py docs/guide/command-line.md docs/prd/08-operations.md .claude/rules/config-cli-and-deployment.md CLAUDE.md CHANGELOG.md
git commit -m "cli: usher sync --kind presence, and sync-status names every kind"
```

---

### Task 5: The scheduled job `sync.presence`

**Files:**
- Create: `src/usher/services/presence_job.py`, `tests/unit/test_services_presence_job.py`
- Modify: `src/usher/config.py:354-366`, `.env.example:146-165`, `src/usher/telemetry.py:190-212, :359-378`, `src/usher/composition.py`, `src/usher/services/scheduler.py:63-67, :151`, `docs/prd/10-telemetry-and-dashboards.md`, `tests/unit/test_telemetry_metric_names.py:185`
- Test: `tests/unit/test_services_scheduler.py`, `tests/unit/test_composition_scopes.py`, `tests/unit/test_config.py`, a telemetry case beside `tests/unit/test_telemetry_scheduler.py`

**Interfaces:**
- Consumes: Task 3's `PresencePass`, `build_presence_pass`, `close_gap` and `REJECTED_LOGIN_ERROR_CODE`.
- Produces:
  - In `services/presence_job.py`:
    - `PRESENCE_JOB_NAME: Final = "sync.presence"`, `ASKED_PERIOD`, `REJECTED_LOGIN_HOLD`;
    - `PresenceUnit` and `PresenceScope` (Decision 13);
    - `PresencePassFailed(Exception)`, built from the names and reading `"the presence pass failed for: {names}"`;
    - `PresenceJob(scope: PresenceScope, *, period: timedelta, now: Callable[[], AwareDatetime])`, with `ask(source_id: uuid.UUID) -> None`, `period`, `last_done()`, `run()` and `ages() -> Mapping[tuple[str, str], float]`.
  - `Settings.presence_period_hours: float = Field(default=6.0, ge=0.0)`.
  - `register_sync_age_gauges(read: Callable[[], Mapping[tuple[str, str], float]]) -> None`. It registers the observable gauge `usher.sync.age` (unit `"s"`, attributes `source` and `kind`) over a `_ReaderSlot`.
  - In `composition.py`:
    - `presence_scope(work: UnitOfWork, settings: Settings, events: EventPublisher, *, user_id) -> PresenceScope`;
    - `build_sync_scheduler(settings: Settings, *, work: UnitOfWork, events: EventPublisher, user_id) -> tuple[Scheduler, PresenceJob | None]`.
  - `Scheduler(*, tick_seconds, now=..., lane: str = "scheduler")`.

- [ ] **Step 1: Write the cases**

Use a fake scope over a `FakeSyncRunRepository`, `Source`s, and a recording `pass_over` that saves the run it is told to, with a datetime clock moved by hand.

| Case | Asserts |
|---|---|
| `test_a_completed_walk_counts_as_a_pass` | A `COMPLETED` `FULL` at T: `last_done() == T` |
| `test_the_newer_of_pass_and_walk_counts` | `FULL` at T and `PRESENCE` at T+1h: T+1h |
| `test_a_failed_or_running_run_does_not_count` | `COMPLETED` `FULL` at T, `FAILED` and `RUNNING` `PRESENCE` later: T |
| `test_a_disabled_source_is_ignored` | A disabled source with no runs beside an enabled one at T: T |
| `test_a_source_with_neither_makes_it_due` | `None` |
| `test_no_enabled_source_means_not_due` | `last_done() == now()` |
| `test_a_connection_makes_the_job_due_an_hour_after_the_last_pass_and_not_before` | A real `Scheduler` with the job, and a pass at T. `ask` at T+10min. At T+1h−1s `tick()` runs 0; at T+1h it runs 1 |
| `test_ten_connections_cost_one_pass` | Ten asks, then a tick: one `pass_over` call, and `period` is 6 h again |
| `test_a_connection_during_a_pass_is_still_asked_for_after_it` | `pass_over` moves the clock and asks: after the run, `period == ASKED_PERIOD` |
| `test_a_failed_pass_clears_no_ask` | `period` stays `ASKED_PERIOD` |
| `test_due_sources_pass_oldest_first` | Lasts `None`, T and T−1d: the call order is the `None` one, then T−1d, then T |
| `test_a_failure_does_not_stop_the_other_sources_and_the_job_raises_naming_it` | A's pass `FAILED` and B's `COMPLETED`: both called, and `PresencePassFailed` names A and not B |
| `test_an_exception_escaping_one_pass_is_logged_and_the_next_still_runs` | The second source is still passed, and the raise names the first |
| `test_a_source_with_no_credentials_is_a_failure` | `open_adapter` returns `None`: named in the raise, and `pass_over` not called for it |
| `test_the_adapter_is_closed_after_each_pass_even_when_it_raises` | `aclose` was called once per adapter |
| `test_nothing_ran_answers_declined` | `pass_over` returns `None`: `JobOutcome.DECLINED` |
| `test_a_rejected_login_is_not_tried_again_inside_the_day_even_by_a_new_job` | A `FAILED` `rejected_login` run at T. A new job over the same repository at T+1d−1s: `pass_over` not called, `DECLINED`. At T+1d: called |
| `test_a_run_of_any_kind_completing_after_the_rejection_ends_the_hold` | A `COMPLETED` `DELTA` started at T+5min: called at T+10min |
| `test_a_run_completing_before_the_rejection_does_not_end_it` | A `COMPLETED` `DELTA` started at T−5min: not called at T+10min |
| `test_the_age_rises_between_ticks_with_no_database_call` | After `last_done()`, the clock moves an hour. `ages()[("A", "presence")]` rises by `3600.0`, and the scope's open count is unchanged |
| `test_the_age_falls_at_the_end_of_run` | Premise: 7 h before. After a completed pass started at the clock's `now()`, it equals the clock's advance since then |
| `test_a_source_with_no_pass_or_walk_ages_from_when_it_was_added` | `now() - created_at` |
| `test_the_sync_age_gauge_reports_each_source_and_kind` | The registered reader's readings carry `{"source", "kind"}` and its values |
| `test_a_scheduler_names_its_task_after_its_lane` | `lane="scheduler.sync"` gives the task `usher.lane.scheduler.sync`, and the default is still `usher.lane.scheduler` |
| `test_the_sync_scheduler_holds_the_presence_job_on_its_own_lane` | `[job.name for job in scheduler.jobs] == ["sync.presence"]`, with a period of 6 h |
| `test_a_presence_period_of_zero_registers_nothing` | `scheduler.jobs == ()`, and the job is `None` |
| `test_the_presence_period_defaults_to_six_hours_and_refuses_a_negative` | In `test_config.py` |

- [ ] **Step 2: Run them and see them fail**

Run: `PYTHONDONTWRITEBYTECODE=1 uv run pytest tests/unit/test_services_presence_job.py tests/unit/test_services_scheduler.py tests/unit/test_composition_scopes.py tests/unit/test_config.py tests/unit/test_telemetry_scheduler.py -p no:randomly`
Expected: `ImportError` on `usher.services.presence_job`, and `TypeError` on `lane`.

- [ ] **Step 3: Implement**

Decisions 9, 10 and 13 to 19. `presence_scope` yields:

```python
PresenceUnit(
    sources=pipeline.sources.list_all,
    runs=pipeline.runs,
    open_adapter=lambda source: open_adapter(pipeline, source),
    pass_over=build_presence_pass(
        pipeline,
        settings,
        events,
        close_gap=lambda s, a: close_gap(work, settings, s, a, user_id=user_id),
    ).run,
)
```

`.env.example` documents `USHER_PRESENCE_PERIOD_HOURS=6` beside the scheduler's settings. It says that 0 turns passes off and that the setting sits behind `USHER_SCHEDULER_ENABLED`.

- [ ] **Step 4: Run them and see them pass**

Run: the Step 2 command. Expected: all pass.

- [ ] **Step 5: The catalogue**

PRD 10 gains the row `` | `usher.sync.age` | gauge | source, kind | ✅ presence pass | ``. Its note says three things:
- the value is the seconds since the source's newest completed pass or full walk, or since the source was added;
- it is computed when read, so it keeps rising if the ticks stop;
- `kind` is `presence`.

`test_telemetry_metric_names.py` goes from 49 to 50.

- [ ] **Step 6: Run the docs tests and the gate, then commit**

```bash
git add src/usher/services/presence_job.py tests/unit/test_services_presence_job.py src/usher/config.py .env.example src/usher/telemetry.py src/usher/composition.py src/usher/services/scheduler.py tests/unit/test_services_scheduler.py tests/unit/test_composition_scopes.py tests/unit/test_config.py tests/unit/test_telemetry_scheduler.py docs/prd/10-telemetry-and-dashboards.md tests/unit/test_telemetry_metric_names.py
git commit -m "scheduler: the presence job, due by the newer of pass and walk"
```

- [ ] **Step 7: Plant the three defects the new cases name**

- Clearing every ask after a pass: `test_a_connection_during_a_pass_is_still_asked_for_after_it` fails.
- `>` for `>=` in the day's hold: the T+1d arm fails.
- `ages()` reading the database: `test_the_age_rises_between_ticks_with_no_database_call` fails on the open count.

---

### Task 6: Passes run by themselves

**Files:**
- Modify: `src/usher/services/push.py:342-393` (and `_apply_removal`'s docstring), `src/usher/api/lanes.py` (`__init__`, `start`, `stop`, `_launch`), `src/usher/cli.py:633-667`, `docs/prd/03-sources-and-sync.md`, `docs/prd/08-operations.md:239-265, :386-426`, `docs/guide/configuration.md:251-262`, `docs/guide/command-line.md:120-130, :188-190, :245`, `CHANGELOG.md`, and `.claude/rules/api-telemetry-and-lanes.md` if it lists the scheduler's task
- Test: `tests/unit/test_services_push.py`, `tests/unit/test_api_lanes.py`, `tests/unit/test_cli_schedule.py`

**Interfaces:**
- Consumes: Task 5's `build_sync_scheduler`, `PresenceJob.ask`, `PresenceJob.ages` and `register_sync_age_gauges`.
- Produces:
  - `PushSupervisor(..., connected: Callable[[Source], None] | None = None)`;
  - `LaneSupervisor._ask_for_pass(self, source: Source) -> None`.

- [ ] **Step 1: Write the cases**

| Case | Where | Asserts |
|---|---|---|
| `test_each_connection_asks_for_a_pass_and_a_deferral_does_not` | push | Two connections, the first delivering an event the fake applier answers `PushOutcome(deferred_to_delta=True)`, with the gate's interval 0. `asked == [source, source]` and `gaps == 3` |
| `test_a_connection_asks_the_presence_job_for_a_pass` | lanes | `build_sync_scheduler` patched to return a recording job. After A's lane delivers, `job.asked == [A's id]` |
| `test_under_never_a_connection_asks_for_nothing` | lanes | `push_gap_close="never"`: `job.asked == []` |
| `test_with_no_presence_job_a_connection_asks_nothing_and_raises_nothing` | lanes | Scheduler on, `presence_period_hours=0`: the lane delivers, `crashed_sources() == []`, and the sync scheduler's `jobs == ()` |
| `test_a_due_pass_runs_while_a_blocked_job_holds_the_other_scheduler` | lanes | Both builders patched: a job blocking on an `Event` in the general scheduler, and a recording job in the sync one. Premise: two windows recorded on the loop's clock. They overlap by more than 0 |
| `test_stop_stops_both_schedulers` | lanes | Both `task()`s are `done()` after `stop()` |
| `test_the_due_gauge_reads_both_schedulers` | lanes | `usher.scheduler.job.due` holds readings for a general job and for `sync.presence` |
| `test_a_pass_publishes_to_the_lanes_bus` | lanes | The real `build_sync_scheduler` over the fakes' unit of work. A source with a completed `FULL` 7 h old, and an adapter listing one new matched item. After the first tick, `fakes.events.published` holds a `title.updated` for that title with `data == {"fields": ["availability"]}` |
| `test_schedule_once_ticks_both_and_counts_both` | cli | Stand-ins for both builders: `"2 of 3 scheduled jobs ran"`, and each `tick()` was awaited once |
| `test_a_job_raising_on_one_scheduler_does_not_stop_the_other` | cli | Real `Scheduler`s, one job raising: the other scheduler's job still ran |
| `test_schedule_runs_both_loops` | cli | Both `run()`s were started |

`test_cli_schedule.py`'s stand-ins grow a `build_sync_scheduler` taking exactly `(settings, *, work, events, user_id)`.

- [ ] **Step 2: Run them and see them fail**

Run: `PYTHONDONTWRITEBYTECODE=1 uv run pytest tests/unit/test_services_push.py tests/unit/test_api_lanes.py tests/unit/test_cli_schedule.py -p no:randomly`
Expected: `TypeError` on `connected`, and `AttributeError` on `build_sync_scheduler` in `usher.api.lanes` and `usher.cli`.

- [ ] **Step 3: Implement**

Decisions 19 and 20.
- **`LaneSupervisor.start`** builds both schedulers under `USHER_SCHEDULER_ENABLED`. It registers the due gauge over both, and `register_sync_age_gauges(job.ages)` when a job exists, then starts both. `stop` stops both.
- **`_schedule`** builds `unit_of_work(sessions, settings, events=NullEventPublisher())` for the sync scheduler.
  - `--once` adds both ticks and both registries' sizes into its one line.
  - The loop is `asyncio.gather(general.run(), sync.run())`.

- [ ] **Step 4: Run them and see them pass, then run the whole suite**

Run: the Step 2 command, then the Gate's pytest. Expected: all pass, and `test_two_due_jobs_run_one_at_a_time` is unchanged.

- [ ] **Step 5: The words**

- **PRD 03.**
  - The lane table gains a **Presence pass** row. Trigger: `sync.presence` every `USHER_PRESENCE_PERIOD_HOURS` (6 h), and within an hour of a push connection, or `usher sync --kind presence`. Work: close the gap as a reconnect does, list every id the source serves, retract what it confirms gone, and read what it lists that Usher does not hold available.
  - The Full reconcile row's "Nothing in Usher schedules it; run it nightly from cron" becomes "Nothing in Usher schedules it; between walks the presence pass finds removals and new rows".
  - The statements at :253-257, :312-316, :339-345 and :353 name the presence pass where it now does the work. "**Only a full walk sweeps.**" becomes "**A full walk and the presence pass both retract; only a full walk re-describes.**"
  - :308 (an unmatched series' episodes) stays as it is, because a pass matches nothing.
- **PRD 08.**
  - The heading becomes "four named jobs on two schedulers". The table gains `sync.presence`:
    - `last_done()` reads the newest completed pass or full walk, per enabled source, and the oldest of those;
    - its period is `USHER_PRESENCE_PERIOD_HOURS`, 6 h, or 1 h after a push connection.
  - A sentence says that sync jobs run on a scheduler of their own, so a pass never waits behind the rebuild, and that a rejected login holds a source's passes for a day unless a run on it completes.
  - "All three jobs converge" becomes four. The degradation row "the removal waits for the next full walk's sweep" names the next presence pass.
- **The guides.** `configuration.md`'s scheduler section names the fourth job and its setting. `command-line.md`'s cron sentences say that `usher schedule` runs both schedulers.
- **`_apply_removal`'s docstring.** "the next full walk's sweep retracts what they held" becomes "the next presence pass retracts what they held".
- **`CHANGELOG.md`.** One "Added" line.

- [ ] **Step 6: Run the docs tests and the gate, then commit**

```bash
git add src/usher/services/push.py src/usher/api/lanes.py src/usher/cli.py tests/unit/test_services_push.py tests/unit/test_api_lanes.py tests/unit/test_cli_schedule.py docs/prd/03-sources-and-sync.md docs/prd/08-operations.md docs/guide/configuration.md docs/guide/command-line.md CHANGELOG.md .claude/rules
git commit -m "lanes: passes run by themselves, and a push connection asks for one"
```

- [ ] **Step 7: Plant the two defects the new cases name**

- Dropping the `connected` call: `test_each_connection_asks_for_a_pass_and_a_deferral_does_not` fails.
- Passing the callback under `never`: `test_under_never_a_connection_asks_for_nothing` fails.

---

### Task 7: `scheduled_job`, `Sync stale`, and the sync panels

**Files:**
- Modify: `src/usher/services/scheduler.py:240, :288, :302`, `src/usher/telemetry.py:375-378`, `src/usher/ports/scheduler.py:27-37`, `dashboards/alerts/usher.yml:20-30, :199-242`, `dashboards/03-pipeline.json`, `dashboards/README.md`, `docs/prd/10-telemetry-and-dashboards.md:164-166, :192-208, :363-381, :515-525`, `CHANGELOG.md`
- Test: `tests/unit/test_services_scheduler.py`, `tests/unit/test_telemetry_scheduler.py:12`, `tests/unit/test_alerts.py:362, :1181`, `tests/unit/test_dashboards.py`

**Interfaces:**
- Consumes: Task 3's `usher.sync.repairs` and Task 5's `usher.sync.age`.
- Produces: nothing a later task reads.

- [ ] **Step 1: Write the cases**

| Case | Asserts |
|---|---|
| `test_the_three_scheduler_instruments_carry_scheduled_job_and_not_job` | A run, a raising run and the due gauge: each reading's attribute keys are exactly `{"scheduled_job"}`, with the job's name |
| `test_the_sync_stale_rule_fires_above_eighteen_hours_for_fifteen_minutes` | `expr == "usher_sync_age_seconds > 64800"`, `for == "15m"` and `severity == "page"` |
| `test_the_sync_age_panel_draws_the_age_by_source_and_kind` | The panel `Sync age, by source and kind` queries `usher_sync_age_seconds` through `max by (source, kind)` |
| `test_the_sync_repairs_panel_draws_a_days_repairs_by_source_and_kind` | The panel `Sync repairs, by source and kind` is `sum by (source, kind) (increase(usher_sync_repairs_total[1d]))` |

`test_alerts.py` gets two count changes:
- `len(named) == 7` becomes 8;
- dashboard 3's panel count goes from 14 to 16.

`test_telemetry_scheduler.py:12` reads `"scheduled_job"`.

- [ ] **Step 2: Run them and see them fail**

Run: `PYTHONDONTWRITEBYTECODE=1 uv run pytest tests/unit/test_services_scheduler.py tests/unit/test_telemetry_scheduler.py tests/unit/test_alerts.py tests/unit/test_dashboards.py -p no:randomly`
Expected: the attribute case reads `job`, the rule case finds no `Sync stale`, and the panel cases find no panel.

- [ ] **Step 3: Implement**

- **The three attribute sites, and `_observe_job_due`,** use `scheduled_job`. `ScheduledJob.name`'s docstring says so.
- **The new rule `Sync stale`** has `expr: usher_sync_age_seconds > 64800`, `for: 15m` and `severity: page`.
  - Summary: `'{{ $labels.source }} has gone 18 hours without a completed {{ $labels.kind }} pass'`.
  - Its description names the series, the stored spelling and the panel, as the file's other rules do.
- **`Push down`'s** "The nightly reconciler covers the gap" becomes "The presence pass covers the gap". The header's "Seven rules here, and an eighth is one directory down" becomes eight and a ninth.
- **The two panels** go after panel 14 on dashboard 3, built like their neighbours: `Sync age, by source and kind` (unit `s`) and `Sync repairs, by source and kind`. `dashboards/README.md` gets sections 15 and 16 in the style of §13.

- [ ] **Step 4: Run them and see them pass**

Run: the Step 2 command. Expected: all pass.

- [ ] **Step 5: The words**

- **PRD 10, the instruments.** The three scheduler rows' labels become `scheduled_job`. The note at :192-208 says why: Prometheus overwrites a `job` attribute with the scrape target's own `job`, so two jobs could not be told apart.
- **PRD 10, the alerts.** The alert table gains `` | Sync stale | `sync.age` above 18 h for 15 min | ``.
- **PRD 10, dashboard 3.** Its panel list gains **sync age and repairs, by source and kind**. Its backing statement marks the two sync panels ⏳ until slice 2's acceptance, in the form `test_prd_10_panel_backing.py` grades.
- **`CHANGELOG.md`.** A "Changed" line: the scheduler's metric attribute `job` is now `scheduled_job`.

- [ ] **Step 6: Run the docs tests and the gate, then commit**

```bash
git add src/usher/services/scheduler.py src/usher/telemetry.py src/usher/ports/scheduler.py dashboards tests/unit/test_services_scheduler.py tests/unit/test_telemetry_scheduler.py tests/unit/test_alerts.py tests/unit/test_dashboards.py docs/prd/10-telemetry-and-dashboards.md CHANGELOG.md
git commit -m "telemetry: scheduled_job, the Sync stale alert and the sync panels"
```

- [ ] **Step 7: Plant**

Put one instrument back on `job`: the first case fails.

---

### Task 8: Status rows and the PR

**Files:**
- Modify: `docs/plans/progress.md`, `docs/prd/README.md`

**Interfaces:**
- Consumes: Tasks 1 to 7.
- Produces: the slice's PR. The merge is the owner's.

- [ ] **Step 1: Run the full gate and the console gate on the whole branch**

Expected: green, with the pytest summary line naming a nonzero count.

- [ ] **Step 2: Flip the rows, in both tables**

In `docs/plans/progress.md`, Tasks 1 to 8 and the `docs/prd/README.md` row read `✅ landed, acceptance pending`. Task 9 stays `📋 planned`. Run the docs tests.

```bash
git add docs/plans/progress.md docs/prd/README.md
git commit -m "docs: mark self-healing slice 2 landed, acceptance pending"
```

- [ ] **Step 3: Push and open the PR**

Push with `git push -u origin feat/presence-pass`, retrying only on network errors. The body follows `.github/pull_request_template.md`'s headings and ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`. It says that **merging is the go for passes**, because production's scheduler is on and the deploy's first tick may start one. It closes #107. **Do not merge.**

---

### Task 9: Live acceptance over the first passes

This task is the controller's, after the owner has merged. Against Shared Emby it makes GETs only, plus the login each adapter makes. A one-off's output is counts only, and no id file is ever posted.

**Files:**
- Modify: `docs/plans/progress.md`, `docs/prd/README.md` and PRD 10's dashboard 3 backing statement, through a docs PR.

**Interfaces:**
- Consumes: the deployed slice.
- Produces: raw output on the PR, then the rows flipped.

- [ ] **Step 1: Before the merge**

Start probes of `/health/ready` and of one `/play` every 30 s, written under `/var/tmp/presence-pass/`, and record the idle memory with `docker stats --no-stream`.

- [ ] **Step 2: Over the first pass**

Read each of these:
- the completed `presence` run nobody started, through `usher sync-status` (`docker compose run --rm --no-deps -T usher` in `~/code/usher-deploy`);
- its INFO line, from Loki;
- `/health/ready`'s p99 over the pass's window, which must stay **under 1,000 ms**;
- `/play`, which must stay **within 1 s** of its median outside the pass;
- the memory through and after the pass;
- the pass's requests on Shared Emby, from `usher.source.request.duration`'s count over the window, against about 150, and its wall time against about 7 minutes;
- `usher.sync.repairs` and `usher.sync.age`, and the age falling at the pass's end;
- `usher_scheduler_job_due_seconds{scheduled_job="sync.presence"}`.

If a latency bar fails, stop and report it to the owner. The spec's way out, a pass in a child process, costs its `title.updated` events.

- [ ] **Step 3: The next natural reconnect**

A pass should start within about 10 minutes of it, read from Loki and `sync_runs`.

- [ ] **Step 4: Two plants, on the owner's go**

Each is read back and recorded first, with a counts-only one-off.
- One row confirmed gone, set available, comes back retracted and counted `retracted`.
- One listed row, set retracted, comes back available and counted `restored`.

- [ ] **Step 5: Post, wait a week, post again, flip**

Post the raw output on the PR. A week later, post a week of `usher.sync.repairs`. Then open a docs PR that moves Task 9, the README row and the two sync panels' backing to `✅ accepted`. It deploys, so the owner merges it. Remove the throwaways.
