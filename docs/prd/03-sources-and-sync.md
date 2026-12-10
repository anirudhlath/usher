# 03 — Sources and synchronisation

How media servers get into the catalog, stay current, and stop being visible
anywhere above the adapter boundary.

## The Emby adapter

### Durable client authentication

Usher authenticates to Emby as a **named, stable device**:

```
Authorization: MediaBrowser Client="Usher", Device="<source name>",
               DeviceId="<persisted UUID>", Version="<app version>"
POST /Users/AuthenticateByName  {"Username": ..., "Pw": ...}
→ AccessToken, User.Id
```

Authenticated requests carry the same identity header plus the session token in
`X-Emby-Token`.

- `DeviceId` is generated once and persisted on the `Source` row, so Usher
  appears as one device in Emby's dashboard.
- The token is cached in memory for the lifetime of the adapter, never written
  to the database, and **any 401 triggers silent re-authentication** with the
  stored credentials and the same `DeviceId`. No human ever pastes a token.
  There is no TTL and no proactive rotation. Exactly one retry is attempted per
  request, and a credential that is genuinely wrong is remembered for a
  cooldown.
- Credentials live behind `credentials_ref` indirection: an opaque, random
  token addressing a row in `source_credentials`, encrypted at rest under a key
  derived from `USHER_SECRET_KEY` ([08](08-operations.md)). Neither the
  username, the password nor the ref is ever returned by any endpoint,
  including admin. **The session token minted from them is the one documented
  exception**: it reaches a client inside a `direct` playback target's URL.
- **Outbound calls to one source may be capped.** By default nothing paces a
  call except the adaptive listing limiter below, which backs off on an outage
  or a 429. Setting `USHER_SOURCE_REQUESTS_PER_SECOND` (default **0**, no gate)
  adds a minimum-interval gate that spaces every outbound call at least
  `1/rate` seconds apart. It is one gate per source per process, shared by the
  push lane, the worker lane and every request; a second process is a second
  gate, spending `2 × rate`. The
  seconds spent waiting are the `usher.source.throttle.wait` histogram
  ([10](10-telemetry-and-dashboards.md)).

### Push events

Emby exposes a WebSocket at `/embywebsocket?api_key=<token>&deviceId=<id>`.

| Message | Scope | Use | Becomes |
|---|---|---|---|
| `LibraryChanged` | Per-user, payload-filtered | Items added / updated / removed | One `SourceEvent` per non-empty array: `ITEM_ADDED`, `ITEM_UPDATED`, `ITEM_REMOVED`. A removal retracts only what the source confirms gone |
| `UserDataChanged` | Own data only | Watch position, played flags | One `WATCH_STATE_CHANGED` carrying the ids *and* the states the message itself contained |
| `Sessions` (subscribe) | Per-user row-filtered | Liveness only | Nothing. Counted before it is parsed |

Any received frame counts as liveness; on an idle library `Sessions` is the
only thing keeping `push_available` true, and those come minutes apart.
`push_stale_after_seconds` defaults to 300 s: a channel silent that long is
reconnected, and a run of reconnects that each stay silent marks push
unavailable while the lane goes on reconnecting ([08](08-operations.md)) — at
the defaults, about 25 minutes of unbroken silence.
`usher.source.push.reconnects` shows a household where the window is too tight.

**No admin privileges are required** — a normal user token works. Not required
is not prevented: `POST /admin/sources` ([07](07-client-api.md)) takes whatever
account an operator supplies, and admin credentials put an admin token into
every direct-play URL and into the push socket. Configure a normal user.
`GET /admin/sources/{id}/status` reports `is_administrator` — three-valued,
`null` meaning the check did not run. An administrator account logs a warning
and is served anyway.

A `direct` `StreamTarget`'s URL carries the same `api_key` this channel is
opened with, so anything holding one of those URLs can open it.

Operational requirements:

- **Heartbeat every 20–25 s.**
- **Reconnect with exponential backoff and jitter**, then run a delta reconcile
  on reconnect to recover anything missed while disconnected.
- **Fall back cleanly.** A reverse proxy that does not forward `Upgrade`
  returns 404 instead of 101. If the socket cannot be established the adapter
  reports `supports_push = false` and the lane keeps retrying; a connection that
  returns closes the gap with its delta.

**Push health is judged on received messages**, never on a successful upgrade.

A `WATCH_STATE_CHANGED` applies the states the upstream message carried; an
item whose state it could not read is fetched with one request. Pushed states
carry no `play_count`/`last_played_at` on Emby; the `watch_history` backfill
recovers them.

### Walking the library

Beside `list_items`, `list_ids` lists the ids alone, over what a whole walk
lists and on the walk's sort. Its pages have a size of their own, which starts
at 10,000 and adapts up to 50,000 by the walk's rule below, never dropping below
10,000; no setting changes either bound.

`list_items` and `watch_state` page over the source's own listing, asking for
the next page while the current one is written — one page read ahead, cancelled
when the walk stops:

- **A walk's pages start at `USHER_SOURCE_PAGE_SIZE` items and adapt up to
  `USHER_SOURCE_PAGE_SIZE_MAX`** (defaults **1,000** and **10,000**, both at
  most 50,000). The size doubles while a doubling hands the writer at least 10%
  more items a second per walker, and settles a step back after the first
  doubling that does not. A listing page that fails as unreachable halves it,
  never below `USHER_SOURCE_PAGE_SIZE`, and settles it there, and a 429 leaves
  it alone. The halving reaches only later requests: the failed page's own
  retries ask for the size it was asked at. Each size is judged over a trial,
  which starts again whenever the size changes, a page asked for in the trial
  fails as unreachable, or a page is timed at a listing concurrency other than
  the trial's when it and the page before it in its listing were both asked for
  in the trial. A trial started by such a page takes that page's concurrency,
  and any other trial keeps the concurrency of the trial before it. An adapter's
  trials have no concurrency until it first times a page that, like the page
  before it in its listing, was asked for in the trial, and the trial that page
  is timed in takes the page's. Only a failure of a page asked for in the
  current trial halves the size, so a burst of such failures halves it at most
  once, whether several walkers' pages fail or one page fails its retries. A
  size settled below `USHER_SOURCE_PAGE_SIZE_MAX` tries the next doubling again
  after 100 more pages. Setting the two equal turns adaptation off.
- **Items are walked in ascending creation order**, so items added during a
  walk land at the end. Each page after the first re-reads the last 50 items of
  the page before (half the page, if it held fewer than 100). A page that holds
  none of the page before's items, and does not start before the creation time
  of the last item read, has moved — at least as many items as that overlap
  left the listing between the two pages — and is not read: the walk logs a
  WARNING naming both requests and asks again 100 items earlier, doubling while
  pages keep moving, never before the start. A page at the start of the listing
  is never judged, and neither is one after a page of a single item, which
  re-reads nothing. A listing that is not in creation order is judged by its
  items alone from the first page that shows two items out of that order, after
  one WARNING. Before that page, a chunk of episodes ends at the first page
  whose last item was created after the next chunk's first item, which on such a
  listing can leave the rest of the chunk unread; at a page size of 1 no page
  holds two items, so the WARNING never comes. An item whose creation time moves
  behind the walk is read by the next presence pass or full walk. A resumed unit
  of a whole-library walk judges its first page the same way, against the creation
  time of the last item it committed, so items that left its library between
  attempts are not skipped either. One that stopped after a page of fewer than
  four items reads again from 100 items earlier, or from its start, and logs
  that WARNING whether or not its listing moved; a unit committed before that
  time was recorded is read again from its start. Duplicates are permitted;
  silent truncation is not.
- **A walk fails on a listing that 10,000 pages do not finish**, and each unit
  of a whole-library walk is a listing of its own: at the default
  `USHER_SOURCE_PAGE_SIZE`, while its listing holds still, that is one of
  9,500,050 items or more, and fewer at a smaller one (the
  [configuration guide](../guide/configuration.md#walking-a-large-library) has
  the table).
- **The delta cursor is widened by one second.**
- **An unrecognised filter degrades to a full walk, never to an empty result.**
- **A page that fails as unreachable is asked for again** — a 5xx, a 408, a
  refused or dropped connection, a timeout — after 15, 30, 60, 120 and 240 s,
  about eight minutes of waiting. A listing page has 120 s to answer once
  connected, or `USHER_SOURCE_TIMEOUT_SECONDS` (default 30) if that is longer,
  so at the defaults a page whose every attempt connects and then stalls holds
  the walk about 20 minutes. Connecting, and every other request, has
  `USHER_SOURCE_TIMEOUT_SECONDS`. A 429 is asked for again on the same schedule,
  waiting out its `Retry-After` when that is longer, up to 240 s a time. The
  sixth failure ends the walk, and its error says how many attempts it made over
  how long; each page gets its own six. Any other 4xx, an answer that is not a
  listing, a rejected credential and a closed adapter fail at once.
- **At most `USHER_SYNC_WALKERS` listing requests are in flight** (default
  **4**), the read-ahead included. A page that fails as unreachable or with a
  429 drops that to one, and each run of ten pages that succeed raises it by
  one, back up to the setting. A page waiting for its turn, or waiting to ask
  again, holds no request.
- **A whole-library walk is split into units.** Emby plans three stages: what
  the account is watching, then each library's movies and series, then each
  library's episodes in chunks of `USHER_SYNC_UNIT_MAX_ITEMS` (default
  **100,000**), the largest library first. Each chunk after the first is
  bounded by the creation time of the item at its start, read once when the walk
  is planned: a chunk starts 50 items before that item, further back if items
  have left the library since, and reads until it passes the next chunk's first
  item, so an item moving across a boundary is read by one chunk or both. A
  chunk planned before chunks carried creation times starts where it was
  planned to, however many items have left the library since, and reads to the
  end of its library. A library is any view but a collection or a playlist. The
  first stage is planned only when the played and the in-progress filters each
  narrow the library. When the libraries hold fewer items than the source,
  everything after the first stage is one walk of the whole source, and a
  WARNING names both numbers.

The item lane filters on the library edit time, the watch lane on the user-data
change time.

### Health and status

`GET /admin/sources/{id}/status` ([07](07-client-api.md)) reports bad
credentials, unreachable, and reachable-but-push-blocked as separate states,
and the server's version as `server_version`.

The status also carries `last_sync`: the source's live whole-library walk —
`running`, its heartbeat under 10 minutes old — if it has one, and otherwise its
newest full or delta walk. For a whole-library walk it says where the plan
stands: the stage being walked, units done of units planned, and the items the
plan expected. `usher sync-status` prints the same under each of a source's
five most recent runs, and lists a live whole-library walk those leave out
after them; every `sync.progress` frame carries it ([07](07-client-api.md)).

`push_available` is three-valued: `null` ("not probed") when the status check
could not authenticate (`authenticated: false`), when the source has no push
lane, or from the first refresh of the push lanes after its lane ended because
the source has no push channel (before that refresh, a check that authenticates
answers `false`); otherwise the live answer — a connection *and* at least one
received message *and* a recent one — which for a crashed lane is `false` until
it restarts. The status check opens no socket.

The on-demand answer is `usher push --probe`, which opens a channel on purpose,
listens for one `push_stale_after_seconds` window, and reports **what arrived**
rather than that the handshake succeeded.

An adapter that has a channel reports `supports_push = false` from the moment
it opens until the first message arrives.

## Reconciliation is not optional

Push is the fast path, never the only path.

| Lane | Trigger | Work |
|---|---|---|
| **Push** | WebSocket event | Apply it inline when it is small; defer to a delta when it is large. A removal is always applied inline, asking the source a hundred items a request. A `WATCH_STATE_CHANGED` carrying its own payload merges with no request at all; one naming more than `push_max_items_per_event` items with no payload becomes a delta walk |
| **Reconnect delta** | Socket re-established, or a push event deferred to a delta | Items changed since the last cursor. Bounded by `USHER_PUSH_GAP_MAX_ITEMS`, and **refused outright when there is no cursor** under `USHER_PUSH_GAP_CLOSE`'s `cursored` default |
| **Full reconcile** | An operator's `POST /admin/sources/{id}/sync` or `usher sync`. Nothing in Usher schedules it; between walks, where the scheduler runs passes, the presence pass finds removals and new rows | Walk the source; upsert everything; ask the source about the rows the walk did not list, and mark those it confirms gone `available = false` |
| **Presence pass** | `sync.presence` every `USHER_PRESENCE_PERIOD_HOURS` (6 h), wherever the scheduler runs: `USHER_SCHEDULER_ENABLED=true`, which is off by default, in the server or bare `usher push`, or `usher schedule`. In the server and bare `usher push`, a push connection also asks for a pass within an hour, except under `USHER_PUSH_GAP_CLOSE=never`, where a connection asks for nothing. `usher schedule` runs no push lanes, so there a pass runs by its period alone. Otherwise a pass runs only by hand, with `usher sync --kind presence` | Close the gap as a reconnect does; list every id the source serves; retract what it confirms gone; read what it lists that Usher does not hold available |

**A triggered sync is a queued job, never a walk run inside the request.** The
route enqueues `JobKind.SYNC` — the item lane then the watch lane — and its 202
promises the row is queued and nothing about how soon it runs
([08](08-operations.md)).

**A delta with no cursor is a walk of the whole library**, so the gap-closer
refuses it. `USHER_PUSH_GAP_CLOSE` is where the operator says which behaviour
they want: `cursored` (default) refuses, `always` walks, `never` turns
gap-closing walks off entirely. The refusal logs a WARNING naming the source
and `usher sync`, keeps the socket up, and covers the deferral trigger too, so
an oversized event on a cursorless source is discarded until the sync runs.
`usher sync --kind delta` on such a source still walks. A bulk-bootstrapped
deployment has a populated catalog and no `sync_runs` row, so it is refused
until an operator syncs.

**A whole-library walk — a full walk, or a delta with no cursor — walks the
adapter's plan.** Up to `USHER_SYNC_WALKERS` units are fetched at once, the
largest of a stage first, and one writer commits each unit's pages once they
add up to `USHER_SYNC_BATCH_SIZE` items, and when the unit ends. No unit of a
stage is fetched until every unit of the stages before it has committed, so an
episode always finds its series. A walk's units are kept in `sync_run_units`
with the position each has committed to, and the run's `heartbeat_at` moves on
every commit and at least once a minute between commits, also while the watch
lane runs after the seed, except while a sweep re-describes what it keeps. A
unit that fails stops the walk: it is marked `failed` at its committed
position, and pages fetched but not yet committed are dropped. A delta with a
cursor, a bounded walk and the gap-closer keep the single walk.

**An unfinished whole-library walk is resumed in place.** The next
whole-library walk of the same kind continues the same `sync_runs` row, with
the same `started_at`: completed units are skipped, and every other unit
continues from the position it committed. Completed units are not read again
however long ago they ran, so an item removed from one of their libraries since
then stays available until the next presence pass or full walk retracts it,
unless a push removal confirms it gone first. A run still
`running` whose heartbeat is under 10 minutes old is a live walk, and a second
is refused, saying as durations how long ago that heartbeat moved and how long
until a walk whose process stopped can be resumed. `usher sync` exits non-zero,
and a worker job is deferred: it spends none of its attempts, so it never parks,
and tries again no sooner than 10 minutes later, when a walk whose process died
has gone stale and is resumed.
A walk whose task is cancelled — `usher sync` stopped with Ctrl-C, say — first
closes its run `failed` with `cancelled: the walk was stopped before it finished`,
as last committed, so the next walk starts at once and a whole-library walk
resumes. A process killed outright cannot, and its run counts as live until its
heartbeat is 10 minutes old; a close that cannot finish within 10 seconds is
given up with a WARNING, and a second Ctrl-C abandons it.
Every item walk moves its heartbeat with every commit and at least once a minute
between commits, except while a sweep re-describes what it keeps, and before it
starts closes its source's item walks still `running` whose heartbeat is 10
minutes old or missing, `failed` with
`abandoned: its process stopped before it finished`, logging a WARNING that
counts them; a whole-library walk closed this way is resumed all the same. A
process paused that long rather than stopped — its machine suspended, say — is
closed the same way; when it wakes, its next commit sets its run `running`
again unless a walk has completed it meanwhile, and if a new walk has resumed
that run, both walk it: each unit keeps the furthest position either committed,
but the run's counts can be wrong.
A run whose sweep was refused is not resumed, and neither is one that stopped
before its units were stored: a fresh walk starts. A walk's claim reads only
whole-library walks, so a single walk's run — the gap-closer's, say — never
stands in its way.

**The watch lane runs as soon as the seed has committed.** When a
whole-library walk's plan starts with what the account is watching, `usher
sync` and a worker job run the watch lane the moment that stage has committed —
on a resumed walk too — and again after the walk, as before. The second run
reads back to the instant the walk began, so a state saved meanwhile for an
item the walk had not yet stored is not skipped. `usher sync` takes the watch
run after a walk as the source's last word: a failure of the run the seed
started does not fail the command once the run after the walk completes.

**A bounded walk records `FAILED`, never `COMPLETED`.**
`USHER_PUSH_GAP_MAX_ITEMS` (default **20,000**; 0 is unlimited) stops a
gap-closing delta that does have a cursor, with `error_code =
'gap_delta_ceiling'`. Nothing the bounded walk saw is lost, and the WARNING
names `usher sync --kind full`. **The ceiling bounds the item lane only**: the
watch lane owns its own cursor and still walks whole.

**A push `ITEM_REMOVED` retracts only what the source confirms gone.** Emby
sends `ItemsRemoved` during an ordinary library refresh for items that are
still there. So the lane asks the source about each removed item it holds
available, and retracts those the source no longer serves. When one of those
is a series matched to a title, the lane also asks about the series' available
episodes, and retracts in the same removal those the source no longer serves;
an unmatched series' episodes wait for the next presence pass or full walk.
It then publishes one `title.updated` for each title or episode it retracted. A
confirmed removal is applied at once, whatever its size: there is no
retraction ceiling and no `push_max_items_per_event` deferral. Items Usher
does not hold are not asked about, so a removed season, folder or library
changes nothing here: the next presence pass retracts what it held. If
the source cannot answer, the event fails like any failed read in the lane.
The gap-closing delta after the reconnect does not retract the items; the
next presence pass does.

**Retraction is a separate step, and it can decline.** It runs only after a
walk returns normally — after a whole-library walk, once every unit has
completed. The rows the walk did not list are its candidates. If they are more
than `sync_max_retract_fraction` (default `0.25`) of a source's rows, it
refuses, raising and changing nothing, before asking the source anything.
`1.0` disables the ceiling. The ceiling is a fraction of what *Usher* holds
for that source, not of the source itself. Otherwise it asks the source about
each candidate. It marks unavailable those the source confirms gone, and
re-describes the rest from the entries the source returned, as a walk writes a
listed item, recording them as seen at the walk's start in the commit that
completes the run, since the source still serves them. If writing those entries
fails partway, the batches already written are kept, committed with the failed
run, and nothing is retracted; the next full walk resumes it and asks only about
what is left. If the source cannot answer, the sweep changes nothing and the run
fails; the next full walk resumes it and only sweeps. For a sweep and a push
removal alike, an Emby listing that names only items Usher did not ask about
counts as no answer.

An item that reappears in a walk is available again at that moment, and one a
presence pass lists while Usher holds it unavailable is available again once the
pass reads it. An item keeps the latest instant it was seen at — a walk's start,
or the moment a push event read it — so a walk that began earlier and reads it
again never exposes it to a later full walk's sweep. The sweep only ever sets
`false`, and a row a push retracted after the source answered stays retracted.
The one gap is a walk's too: a retraction landing while those rows are being
written is undone until the next presence pass or full walk's sweep. The sweep
asks only about available rows, so a row already retracted stays retracted until
a walk or a presence pass lists it or a push event reads it, even while the
source still serves it.

**A source is either a library this deployment owns or a *view* of somebody
else's, and Usher does not model the difference.** Pointing Usher at a server
somebody else runs is supported, with two consequences: the retraction ceiling
treats a walk that left many of a source's rows unlisted as the operator's to
authorise, and the watch write-back writes play state to an account on a server
the operator does not administer.

**A full walk and the presence pass both retract; only a full walk re-describes.**

**A presence pass compares the source's list of ids with the rows Usher holds.**
A source with no completed full walk is skipped: the pass asks and writes
nothing, and the scheduled job answers that it did no work when it passed over
no other source either. An available row the listing does not name is a
candidate; the pass asks the source about each one, retracts those it confirms
gone, and writes nothing to a candidate the source still serves. A row Usher
holds retracted that no listing names is never asked about. After each page
of its id listing the pass rests for twice as long as that page took, and never
more than a minute, before asking for the next. Each pass records a
`presence` run, whose heartbeat moves when it starts, just before and just after
its gap close, and at least once a minute while it lists, asks or reads, but not
during the gap close: a gap close that outlasts 10 minutes leaves the run
looking abandoned to a second pass started by hand in that window. A pass that
breaks on an error that is neither the source's nor one of its own bounds closes
its run `failed` with the error, as last committed.

**A delta walk resumes from the newest completed run of *either* item lane**
(full or delta). A full walk ignores every cursor. `watch_state` is a third lane
with its own cursor. A `presence` run is the fourth kind. It is never a delta's
cursor and is never resumed.

**A watch-lane run is never resumed.** Each run starts afresh from the oldest of
the lane's cursor and the cursor of each `failed` watch run of the source —
cancelled and abandoned ones included — that no completed run covers yet, and
never past the instant the item walk it follows began. A failed run with no
cursor counts as older than any. A completed run covers a failed one when it
started no earlier and either both read from a cursor, the completed run's no
later, or neither had one. So a failure that outlasts a page's retries costs a
re-read from that run's cursor, even after a run walking beside it from a later
cursor, or from none, completes; a resumed `StartIndex` into a listing that has
lost items since would skip some. **Until a source has completed one
`watch_state` run, its watch lane has no cursor**, and a run with no cursor asks
the source only for what the account has played or holds a resume position in —
two filtered listings, a few requests on most libraries — and merges nothing
else. Nothing schedules it except the gap close each presence pass begins with,
which under `USHER_PUSH_GAP_CLOSE=never` runs no watch lane.
A watch run moves its heartbeat when it starts, with every batch it commits,
and at least once a minute between commits, also while it waits on a page.
Before it starts, a run closes its source's watch runs still `running` whose
heartbeat is 10 minutes old or missing, `failed` with `abandoned: its process
stopped before it finished`, and logs a WARNING counting them. A process paused
that long rather than stopped is closed the same way; when it wakes, its next
commit sets its run `running` again, and it walks on in that run. One whose
heartbeat is younger is alive and is left alone: the new run walks beside it,
in a run of its own.

**Each batch is committed with the run's counters**, and a `sync_runs` row an
operator can watch exists before the walk starts rather than after it finishes.

## Read-through with a priority queue

The catalog is usable immediately and improves under you.

**1. Stub-on-sight.** Ingest creates a `Title` in `stub` state from the
source's own metadata the moment an item is seen. It is queryable, browsable
and playable before any enrichment happens.

**2. A real priority queue.** Enrichment is a Postgres-backed `jobs` table,
ordered by priority then age.

| Priority | Source of demand |
|---|---|
| 100 | Title opened by a client right now |
| 80 | Title visible in a row the client just requested |
| 50 | Newly added to a source |
| 20 | Background backfill |

**3. Demand promotes work.** Requesting an unenriched title promotes its job to
the front of the queue rather than blocking the response. The API returns the
stub immediately with `enrichment_state: "stub"`.

**4. The client is told when it changes.** Completion publishes a
`title.updated` event on a Server-Sent Events channel; clients patch in place.

```
client opens title ──▶ API returns stub instantly
                       └─▶ promote job to priority 100
                                   └─▶ enrich (TMDb)
                                            └─▶ index + embed
                                                     └─▶ SSE title.updated
                                                              └─▶ client patches
```

Target: under 5 seconds from open to enriched for a single title.

## The ingest pipeline

Five idempotent, resumable stages. Any stage can be re-run without duplicating
work, and the fifth makes **no network request at all**.

### 1. Ingest

Normalise the source item; upsert `MediaItem` on `(source_id, external_id)`;
create or attach a `Title` stub. Movies, series **and episodes** are ingested.

**Source payloads are not stored.** `raw_payloads` caches *provider* responses
only.

**A number that cannot be stored is recorded as unknown, and logged.** This
applies to a runtime, width, height, audio channel count, file size, or season
or episode number that is negative or too large for its column, to a play count
too large for its column, and to a year outside 0–9999. Such a value is ingested
as absent instead of failing the walk. A negative play count or watch position
is recorded as zero. A watch state whose position is too large to store is
skipped, and logged.

**An episode is attached to its series' `Title`, even when the series arrived
on an earlier page.** An episode whose series is not yet known is stored
unmatched and enqueued for a re-match; it is never dropped and never attached
to a guess. An episode with no season or episode number is left unmatched.

**Enrichment is enqueued only for the titles that need it.**

### 2. Match — resolve to a canonical Title

Ordered by confidence, stopping at the first hit.

1. `ProviderIds.Tmdb` → `(tmdb_id, kind)` lookup. The kind is not optional.
2. `ProviderIds.Imdb` → local lookup against the bootstrapped IMDb skeleton
   ([04](04-catalog-bootstrap.md)), no network call. One global namespace.
3. `ProviderIds.Tvdb` → `tvdb_id` lookup.
4. Name + year against the local skeleton, accepted above a confidence bar
   (normalised title match, year within ±1) **and only when unambiguous**. An
   item with no year never matches on name.
5. A trusted provider id (TMDb, IMDb or TVDb) the catalog does not hold →
   **create a stub**. A bare name never creates one. A malformed provider id, or
   a TMDb or TVDB id that is negative or too large to store, is ignored rather
   than failing the walk.
6. No confident match → `title_id` stays NULL; the item enters the review
   queue, and a `match` job is enqueued at `BACKFILL` priority.

**The TMDb search tier is queued, not inline.** A year-filtered TMDb search
that finds nothing is re-asked without the year.

**Episodes never walk this ladder.** An episode is resolved by attaching it to
its series' `Title` during ingest.

With a bootstrapped catalog, matching is mostly local and offline.

### 3. Enrich

One TMDb request per title — for a series that one request carries the whole
season hierarchy — and sets `field_provenance`.

| Kind | Request |
|---|---|
| movie | `GET /movie/{id}?append_to_response=credits,keywords,images,videos,external_ids,release_dates` |
| series | `GET /tv/{id}?append_to_response=credits,keywords,images,videos,external_ids,content_ratings,season/0,…,season/13` — one request, seasons and episodes included; listed seasons outside that window cost `ceil(n/20)` follow-ups, so a series costs `1 + ceil(n/20)` requests |

Enrichment populates `Title`, `Season` and `Episode` and caches the response
verbatim. `Person`, `Credit`, `Collection` and `Image` are derived from that
cached payload by stage 5, with no second network call. Nothing above the TMDb
adapter reads a TMDb field name.

Re-enrichment is driven by TMDb's `/movie/changes` feed, with a hard re-fetch
ceiling under 6 months, TMDb's caching term. The feed reaches back at most
**14 days**, so a change older than that is picked up only by the 6-month
re-fetch.

Enrichment only ever raises a title's tier. A failed enrichment records
`Title.enrichment_error` and leaves the tier where it was.

**Enrichment replaces each field the provider supplies, except `genres`**: a
genre label naming a concept the provider has no word for survives; a label the
provider *could* have said and did not is overwritten.

⚠️ **Titles enriched before that rule keep their deleted genre labels, and
`usher genres --backfill` does not restore them** — it only normalises
spellings. Restoring one is a bootstrap-shaped operation.

**A successful enrichment enqueues exactly one `index` job** for the title it
just wrote.

### 4. Index

Update the search document and compute the embedding
([05](05-search-and-similarity.md)). Both derive from the Title and can be
rebuilt from scratch at any time.

**The two halves are not maintained the same way.** PostgreSQL recomputes the
search document whenever `name` or `overview` is written — no job is involved,
and a skeleton title is fully searchable with no queued work at all. The
embedding is a `JobKind.INDEX` job that can fail, park or never be enqueued;
`title_embeddings` records `model_name` and a fingerprint of the exact text
embedded, so a stale embedding is detectable in SQL.

The `index` job is enqueued **after** the enrichment commit, **on the success
path only**, at `BACKFILL` priority — or at the rung its `enrich` job was
claimed at, when that is `VISIBLE` or above ([01](01-architecture.md)).

**The embedded population is the enriched tier, not the catalog**
(`enrichment_state <> 'skeleton'`). `usher index --backfill` drains anything
the queue missed, keyset-paged and re-runnable at zero write cost.

**No second client event is published on index completion.**

- **A failed embedding never leaves the search document stale**; the index
  stage does not touch it.
- **A title with no overview, no genres and no keywords is not embedded.** The
  refusal is recorded as a row with a `NULL` embedding and the fingerprint of
  the text, and is re-tried when that text changes.

### 5. Derive — people, credits, collections and artwork, with no second network call

`DeriveService`, `JobKind.DERIVE` and `usher derive` produce `Person`,
`Credit`, `Collection` and `Image` from `raw_payloads`, offline. Derived image
rows carry a provider *path*; the image proxy fetches the bytes on first
request.

⚠️ **Expect a small `images written` against a large cache.** Only payloads
fetched with the `images` namespace derive a full set; every cached payload
derives at least its poster and backdrop references. A per-kind cap limits the
rows kept per title.

**Two forms, and the bare one is read-only.** `usher derive` reports cached
payloads, titles carrying credits, people and collections; `usher derive
--backfill` re-derives inline rather than enqueueing. It also maintains
`titles.credit_names` in the same transaction that writes `credits`, so the two
cannot disagree.

**`credit_names` has a second source, and the two partition the catalog.**
For a `skeleton` title, IMDb's `title.principals` joined to `name.basics` fills
the column with no API call. Once TMDb has enriched a title, its credit names
are TMDb's.

**No `people` and no `credits` row is bulk-loaded from IMDb.**

**`alternative_titles` is not derived.** Aliases come from IMDb's `title.akas`
instead, with no API call, filling [05](05-search-and-similarity.md)'s
`title_search_names` with `region` and `language`.

## Watch state

**Canonical in Usher; sources are event streams and write targets.**

- **Inbound:** `UserDataChanged` (push) and the full reconcile write
  `WatchState` with `origin = source`. Progress made in Infuse or Emby's own
  apps flows in.

  **`play_count` and `last_played_at` are unknown after a walk, not zero.** A
  walk never writes zero over real history; `0` from a single-item read stays a
  positive claim, so a reset still propagates. The pair is
  recovered by a queued backfill over `played = true AND play_count = 0`, one
  single-item read per watched item — bounded by the household's watched items
  rather than by the library.

  **An episode's watch state attaches to its `Episode`, never to its series'
  `Title`.**
- **Outbound:** client actions write `WatchState` with `origin = api`, then
  push to the source best-effort. Failure enqueues a retry and never blocks the
  API response. On Emby that push is one call, plus a second only when the item
  is being marked played:
  - The position goes to `POST /Users/{userId}/Items/{itemId}/UserData` as a
    JSON body, always naming `Played` so that a position update never unplays
    a played item.
  - Marking played is the second call,
    `POST /Users/{userId}/PlayedItems/{itemId}`, and it goes **last**: it
    advances `PlayCount`, stamps `LastPlayedDate` and clears the resume
    position.
  - Reporting an item unplayed is the first call alone, with `Played` false.

  Both writes are idempotent, so the retry after a partial failure is safe.
- **Conflicts:** latest wins: a walk's read carries the instant the walk began,
  a push's or a backfill's the instant it finished reading, a client's write the
  instant it was made, and whichever commits first, an older read never
  overwrites a newer write or read.

Watch state attaches to the canonical Title, so adding a second source later
unifies it instead of fragmenting it.

## Playback

Usher does not stream. `stream_targets()` returns ranked `StreamTarget`s
describing how to play an item — direct URL, container and codec facts, and any
client-specific deep-link forms the source can produce. Choosing between them
is the client's business.

A `direct` target's URL carries the session token above — the one documented
place a credential reaches a client ([07](07-client-api.md) has the
client-facing contract).

It carries **three** query parameters: `static=true`, `MediaSourceId` and
`api_key`. It does not carry Usher's own `DeviceId`.

**Each copy plays its own file.** An Emby item's own media source is the entry
whose `ItemId` is the item's id, else the one whose `Id` is the item's id or
`mediasource_` followed by it. A payload with one entry uses it.
`MediaSourceId` names that entry, and the copy's description is read from it. A
payload with several entries naming none plays its best version, the most
pixels among those with a container and then the most bytes, and is logged as a
WARNING and counted (`usher.source.versions.fallbacks`). When none of them has a
container it is logged and counted the same, and it has no target.

`StreamTarget` also carries `scheme` (for deep links) and `audio` (a single
composite token such as `truehd_atmos_7_1`, which is a different thing from the
raw codec).
