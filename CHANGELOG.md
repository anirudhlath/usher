# Changelog

All notable changes to Usher are documented here.

The format is [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/).
Versioning is `0.x` while the wire contract may still move —
[README's Versioning section](README.md#versioning) says why, and what to pin.

## [Unreleased]

### Added

- **`usher sync --kind presence` passes over each source.** It lists every id
  the server serves, marks unavailable what the server confirms gone, and reads
  what Usher does not hold. It needs a completed full walk, exits non-zero when
  a pass fails or is skipped, and takes `--allow-full-retraction`.
  `usher sync-status` now also lists the newest run of every kind.
- **Presence passes run by themselves.** With `USHER_SCHEDULER_ENABLED=true`, or
  under `usher schedule`, the `sync.presence` job passes over each source every
  `USHER_PRESENCE_PERIOD_HOURS` (default 6; 0 turns it off). In the server and
  bare `usher push` it also passes within an hour of a push connection, unless
  `USHER_PUSH_GAP_CLOSE=never`; `usher schedule` runs no push lanes, so there it
  runs by the period alone. Sync jobs run on a scheduler of their own, so a pass
  never waits behind the neighbour rebuild.
- The gauge `usher.sync.age` shows how long since each source's newest
  completed presence pass or full walk, or since the source was added when it
  has neither, and the counter `usher.sync.repairs` what the passes repaired.
  Dashboard 3 draws both, and the alert `Sync stale` pages when that age stays
  above 18 hours for 15 minutes.
- A `seed_row` job builds one title's Because You Watched row. Reading the
  similar titles of an enriched title whose row is due queues it when
  `USHER_LLM_ENABLED=true`, and the title page waits for it for up to a minute.

- **`usher set-credentials` stores a source's new username and password.** It
  reads them from the exported environment variables its `--username-env` and
  `--password-env` flags name, and refuses a credential typed on the command
  line. `--source` takes the source's name or its id. On a `set-credentials` or
  `rotate-secret` command line, the argument parser's refusals quote no
  argument. Running push lanes and the worker's cached adapters keep the old
  password until Usher restarts, so restart it afterwards.
- Listing pages adapt. Each source's pages start at `USHER_SOURCE_PAGE_SIZE`
  and double while a doubling hands items over at least 10% faster per walker,
  up to the new `USHER_SOURCE_PAGE_SIZE_MAX` (default 10,000). After the first
  doubling that does not, they settle a step back and try again 100 pages
  later; a listing page that fails as unreachable halves them. Set the two
  equal to turn adaptation off. The gauge `usher.source.listing.page_size`
  shows the size, and every change logs one INFO line. Dashboard 3 draws the
  gauge.
- The counter `usher.sync.retraction.checks` counts the items a sweep, a push
  removal or a presence pass asked the server about, by `path` (`sweep`, `push`
  or `presence`) and `outcome` (`gone` or `served`). Dashboard 3 draws it.
- Listing requests to a source are capped at `USHER_SYNC_WALKERS` (default 4)
  and back off on their own: an outage or a 429 drops the cap to one,
  and every ten pages that succeed raise it by one. The gauge
  `usher.source.listing.concurrency` shows the cap.
- A whole-library walk — a full sync, or a source's first delta — walks a plan:
  what the account is watching, then each library's movies and series, then its
  episodes in chunks of `USHER_SYNC_UNIT_MAX_ITEMS` (default 100,000).
  `USHER_SYNC_WALKERS` units are fetched at once while one writer commits them;
  each unit's position is kept in `sync_run_units`, and the run is marked as a
  whole-library walk (`sync_runs.planned`, migration `m10h`). Every item walk,
  single walks included, moves its run's `heartbeat_at` with every commit and at
  least once a minute between commits, except while a sweep re-describes what it
  keeps, to show it is alive.
- A whole-library walk that fails or is killed resumes where it stopped, even
  once the next full or delta walk has closed it as abandoned: the same run,
  each unit from the position it committed. While one is alive — its
  heartbeat under 10 minutes old — a second is refused, saying how long until
  one whose process stopped can be resumed: `usher sync` exits non-zero, and a
  worker job is deferred 10 minutes, spending none of its attempts. A walk
  stopped with Ctrl-C closes its run `failed` with
  `cancelled: the walk was stopped before it finished`, as last committed, so
  the next starts at once; one whose process was killed outright counts as live
  until its heartbeat is 10 minutes old. A watch-state walk started while
  another is alive runs beside it and leaves the other's run alone.
- The watch lane runs as soon as a whole-library walk has stored what the
  account is watching — played, in progress and next up — so a household's own
  shelves fill long before the walk ends. It still runs after the walk, and
  `usher sync` exits on that run's outcome.
- `GET /admin/sources/{id}/status` carries `last_sync`: the source's live
  whole-library walk if it has one, and otherwise its newest full or delta
  walk. It, every `sync.progress` frame and `usher sync-status` say where a
  whole-library walk's plan stands: the stage being walked, units done of
  units planned, and the items the plan expected. `usher sync-status` lists a
  live whole-library walk even when newer runs push it out of the five it
  shows. A histogram, `usher.sync.unit.duration`, and a new Dashboard 3 panel
  show how long each unit takes beside the listing limit's backoff.
- Usher reads the house's screens from Home Assistant, off by default:
  `USHER_PLAYERS_ENABLED`, with `USHER_HA_URL` and an administrator's
  `USHER_HA_TOKEN`. `GET /screens` lists every screen and player with HA's
  live reading. `POST /screens/devices/{entity_id}/confirm` labels a player
  `usher` or `usher_ignore` in HA, creating the two labels (`Usher` and
  `Usher ignore`) when HA lacks them, and places one in use that is in no area.
  `GET /titles/{id}/ways` and `GET /episodes/{id}/ways` rank every way the
  copies could play on each screen. Nothing is sent to a screen yet. A token
  HA refuses is not retried until Usher restarts, and one ERROR line names
  `USHER_HA_TOKEN`.
- A problem code, `players_unavailable` (503): players are off, or Home
  Assistant cannot be read or written now. It carries `Retry-After` unless
  players are off or the token is refused.
- `USHER_CORS_ORIGINS` lets browser pages from the listed origins call Usher.
  Empty by default. Each origin is lowercased and loses its default port, and
  an origin a browser would write differently is refused at startup.

### Changed

- **A presence pass's id listing rests after each page** for twice as long as
  the page took, and never more than a minute, so that pressing play is not
  slowed while a pass lists. The id listing takes about three times as long,
  which makes a pass over a large library about twice as long.

- **The scheduler's metric attribute `job` is now `scheduled_job`**, on
  `usher.scheduler.job.duration`, `.failures` and `.due`. Prometheus overwrote
  `job` with the scrape target's own, so two scheduled jobs could not be told
  apart. A query or alert reading `job` off those series must read
  `scheduled_job`.

- **`GET /titles/{id}/similar` answers `{cards, source, building}`**: home cards
  from the title's stored Because You Watched row, or else its neighbours.
  `neighbors`, `score`, `computed_at` and `stale` are gone from the response.

- A playback ticket URL ends with the item's name, `GET /stream/{ticket}/{name}`
  — the title, or `Series - S01E03 - Episode` — so Infuse shows the title
  rather than the ticket. `GET /stream/{ticket}` still redeems.
- That name carries the year, and a movie's TMDb or IMDb id as `{tmdb-N}` —
  `Name (Year) {tmdb-N}`, `Series (Year) - S01E03 - Episode` — because Infuse
  matches its own metadata by it, and a bare name took the newest film or show
  of that name.
- The Infuse recipe is hands-free: a send at the TV opened and played with no
  prompt and no press, so `/ways` ranks Infuse's best copy first.

- **`USHER_SOURCE_PAGE_SIZE` is capped at 50,000, up from 1,000.** It is now
  the size listing pages start at and the smallest they adapt down to; its
  default stays 1,000. Startup refuses a `USHER_SOURCE_PAGE_SIZE_MAX` below it,
  and that defaults to 10,000, so raise the two together.
- **`USHER_SOURCE_REQUESTS_PER_SECOND` now defaults to 0, no gate.** Out of the
  box, listings to a source are throttled only by the adaptive limiter
  `USHER_SYNC_WALKERS` caps, which backs off on an outage or a 429, so a sync
  and every single-item read run at the server's pace rather than one request
  every 2.5 seconds. Set a rate, such as `0.4`, to cap every request to a server
  you do not administer.

- **A push removal now retracts what the server confirms gone.** When Emby
  reports items removed, Usher asks it about each one it holds, and marks
  unavailable those it no longer serves, publishing `title.updated` for each
  title or episode. A removed series' episodes are asked about and retracted
  with it once the series is matched to a title.
  `USHER_SYNC_MAX_RETRACT_FRACTION` does not limit it: a removal the server
  confirms is applied however many items it names. Before, a removal
  changed nothing until a full walk. Items Emby still serves, which a library
  refresh also reports removed, are left alone. A removed season, folder or
  library waits for the next presence pass.
- **`USHER_SOURCE_PAGE_SIZE` defaults to 1,000, up from 200.** A page of 1,000
  costs a source little more than a page of 200, so a walk makes a fifth of the
  requests. A `.env` copied from an earlier `.env.example` still sets
  `USHER_SOURCE_PAGE_SIZE=200`; change that line or delete it.
- **A walk asks for its next page while it writes the current one**, so the
  source and the database work at once. One page is read ahead, and it is
  cancelled when the walk stops.
- **A library listing page may take 120 s**, where every other request still
  gets `USHER_SOURCE_TIMEOUT_SECONDS`; a timeout set longer than 120 s applies
  to listing pages too. Deep pages of a large library outlast 30 s, and asking
  again early only queued a second copy of the slowest query. At the defaults,
  a source that accepts connections and then stalls now holds a walk about 20
  minutes before it fails, where it was about 11.
- **A source's first watch-state walk asks only for what was watched.** It lists
  played items, then in-progress ones: a few requests, where it used to walk the
  whole library, which on a million-item library took most of a day. If most of
  the played listing reads unwatched, the server is taken to ignore the filter,
  and the walk lists once and logs a WARNING.
- **The watch lane no longer resumes an unfinished run**, withdrawing #41's
  resume: a `StartIndex` into a listing that has lost items since skips them.
  Each watch run starts afresh from the oldest of the lane's cursor and the
  cursor of every failed watch run that no completed run has covered — by
  starting no earlier and reading from no later, both with a cursor or both
  without — so a failed run costs a re-read from its cursor. A run whose process
  stopped is closed `failed` with `abandoned: its process stopped before it
  finished` by the next, and its cursor counts.
- **`USHER_PUSH_STALE_AFTER_SECONDS` defaults to 300, up from 90.** An idle
  library's push channel routinely went longer than 90 s between messages, and
  every such gap cost a reconnect. `usher push --probe` listens for one window,
  so it now takes five minutes. A `.env` copied from an earlier `.env.example`
  still sets `USHER_PUSH_STALE_AFTER_SECONDS=90`; change that line or delete it.
- **The README is a short introduction and quickstart.** Its how-to material
  moved to [`docs/guide/`](docs/guide/): configuration, the command line, and
  building a client.

### Fixed

- **The push lane comes back by itself.** After
  `USHER_PUSH_MAX_CONSECUTIVE_FAILURES` failures in a row it marks push
  unavailable and keeps trying, at most `USHER_PUSH_MAX_BACKOFF_SECONDS` apart,
  where it used to stop until Usher restarted or the source was disabled and
  enabled again. A rejected login marks push unavailable at once and waits a
  day before trying again, and its ERROR line names `usher set-credentials`. A
  lane that crashes, on a bug or a database write that failed, starts again on
  a new adapter at the first refresh at least `USHER_PUSH_MAX_BACKOFF_SECONDS`
  after the crash, or after the last try to start it again. Until then
  `/health/ready` names its source in `lanes.crashed_sources`, and the counter
  `usher.source.push.crashes` counts the crashes.
- **Every version of a title now plays as itself.** Reading one version of a
  group answered with the group's best file, so a copy could describe and stream
  another version's. A copy now takes its description and its stream from its
  own file, and a full walk's sweep re-describes the versions Emby's listing
  hides, so stored descriptions come right at the first full walk after
  upgrading. Nothing schedules that walk, so run `usher sync` once; until it has
  run, versions still described from their group's best file tie in `/play`,
  which can lead with a lesser file. `/play` offers copies in `/ways`' quality
  order: available copies first, then the best, then the most recently seen. A
  read that lists several versions, none of them the item's own, falls back to
  the best with a WARNING and the counter `usher.source.versions.fallbacks`.
  Dashboard 3 draws it.
- **A full walk no longer marks items unavailable that the server still
  serves.** Emby's full listing shows one version of a film with several, so
  every full walk retracted the alternate versions a delta or a push event had
  stored. The sweep now asks the server about the items the walk did not list,
  retracts only those it confirms gone, and records the rest as seen. If the
  server cannot answer, nothing is retracted, and the next full walk resumes
  the run and only sweeps.
- **Items deleted from the source mid-walk no longer hide others from the
  walk.** Each page re-reads the end of the page before, so a full walk no
  longer marks a file that is still there unavailable.
- **A walk no longer skips items when more than the page overlap leave the
  listing between two pages.** A page that moved past the overlap is not read:
  the walk logs a WARNING and asks again 100 items earlier, doubling while pages
  keep moving. Before, it read on, and a full walk's sweep then retracted the
  items it had skipped.
- **A resumed unit of a whole-library walk no longer skips items that left its
  library between attempts.** Each unit commits the creation time of the last
  item it read beside its position (`sync_run_units.checkpoint`, migration
  `m10h`), and its first page after a resume is judged against it. A unit saved
  before this release restarts from its beginning.
- **An episode chunk no longer skips items that move across its boundary.**
  Chunks are bounded by the creation time of the item at each boundary, read
  when the walk is planned, and each reads until it passes the next chunk's
  first item. A chunk planned before this release reads to the end of its
  library.
- **An item walk whose process died is closed by the next full or delta walk of
  its source** instead of staying `running`. Each such walk first closes its
  source's item walks that are `running` with a heartbeat 10 minutes old or
  none, `failed` with `abandoned: its process stopped before it finished`, and
  logs a WARNING that counts them.
- **A full walk no longer retracts an item that a walk begun before it read
  again meanwhile.** An item keeps the latest instant it was seen at: a walk's
  start, or the moment a push event read it.
- **A watch merge that read newer state is no longer refused because an older
  read committed first.** The `watch_states` trigger keeps a source merge's own
  `updated_at` — its read's instant, which for a walk is the instant the walk
  began — instead of stamping the commit's (migration `m10h`); a client write
  and a restore still stamp `now()`.
- **An embedding model that fails the embedder's norm check now fails every
  batch, not only the first.** The first batch used to park one `index` job and
  let every later vector through unchecked.
- **A fused search whose query can't be embedded is served as full text**, and
  says so through `requested_mode` ≠ `mode`, instead of answering 500.
- **An out-of-range number from Emby no longer ends a sync.** A runtime of 111
  years used to crash the whole walk and leave its run `running`, and so did a
  TMDb or TVDB id too large for its column. A negative width, runtime, size or
  episode number marked the run failed on every sync. Such a value is now
  recorded as unknown and logged, and such a provider id is ignored. A watch
  state whose position is too large to store is skipped.
- **A brief Emby outage no longer throws away a sync.** One 502, 429 or dropped
  connection used to fail the whole walk, and the next sync started its item walk
  again from the first item — on a large library, hours lost to a blip. A page
  that fails that way is now asked for again, for about eight minutes, before the
  walk gives up, and a 429's `Retry-After` is honoured up to four minutes a wait.
- **The push lane no longer gives up on a library that is merely quiet.** On a
  library where nothing is changing, Emby's only messages are `Sessions` frames
  minutes apart, and those never reset the lane's failure count, so a few quiet
  spells — however far apart — marked push unavailable until a restart. Any
  message now counts as delivery, so silence alone marks push unavailable only
  once it is unbroken: about 25 minutes of it at the defaults.

## [0.1.0] - 2026-09-24

The first release. Ten milestones, and there is no earlier one to diff
against — the six tags in this repository are local operational backups and
none was ever published.

### Added

- **A canonical catalog of your own.** Usher imports the IMDb and TMDb bulk
  datasets and crosswalks them through Wikidata, so titles have stable
  identity that does not belong to any media server. Every phase is resumable;
  a 1.27M-title catalog is the size this was built and measured against.
- **Emby as a source, behind a port.** Credentials are encrypted at rest. The
  adapter is the only source-specific code in the tree, and a source-agnostic
  contract suite is what a second adapter would be written against.
- **An ingest pipeline** — match, ingest, reconcile, watch-sync and enrich —
  over a Postgres priority queue, with TMDb as the metadata provider.
- **A push lane over Emby's websocket**, with supervised reconnect and a
  gap-closing delta for what was missed while disconnected, plus `GET /events`
  over SSE so a client sees changes without polling.
- **Search**: full-text over a generated document with a GIN index,
  trigram type-ahead, embeddings, a neighbour table, and RRF fusion across the
  lexical and vector lanes.
  ⚠️ **Typo tolerance was gated and the gate failed** — measured 2026-08-03
  against a real 1,271,138-title catalog. Short names are the weak band and no
  configuration came close to an as-you-type latency budget. The two-tier
  suggest that obligation produced shipped instead.
- **A composed home screen** — nine row providers, a taste centroid derived
  from watch history, and a `GET /home` that paints a screen in one request.
- **LLM-curated rows**, against any OpenAI-compatible endpoint, with a cost
  ledger and a validator that counts why it dropped what it dropped.
  ⚠️ **Query expansion ships off by default because it measured worse** —
  MRR **0.733 → 0.373** and recall@10 **0.800 → 0.533** against a local model
  over five mood queries and 150 real overviews. The rewrites drift toward
  generic critic prose. One model, one corpus; the setting is there when
  somebody re-measures.
- **The HTTP surface**: screens, resources, actions, admin and meta behind one
  RFC 9457 problem envelope, keyset cursors, an image proxy, and playback via
  a ticket. A React console is served at `/console`.
- **Operability** (this milestone): an outbound rate limiter so Usher is a
  polite guest on somebody else's server, a retraction guard so a partial walk
  cannot mark your library unavailable, `usher backup` / `usher restore` /
  `usher rotate-secret`, a scheduler, and OpenTelemetry traces, metrics and
  logs.

### Fixed

- **Real IMDb dataset rows were removed from the working tree** in `1196a9d`
  and `969dcbf`. They had been committed, and a note claimed they were
  synthetic. Three files carried them; the history still does, and
  [PRD 04](docs/prd/04-catalog-bootstrap.md) records the decision not to
  rewrite it and why. `tests/unit/test_no_third_party_data.py` is the control
  that stops it recurring.

### Security

- **There is no authentication on any route.** Not a deferral with a date — an
  unbuilt feature. Do not expose this to the internet without putting
  something in front of it.
- **Playback is a `302` to a URL carrying a grant**, not a proxied byte
  stream. The token rides in the URL because neither a `<video>` element nor a
  deep link can send Emby a header; the short-lived ticket Usher hands out
  redeems to that same URL. That URL is a secret: it is never logged and never
  rendered.

[Unreleased]: https://github.com/anirudhlath/usher/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/anirudhlath/usher/releases/tag/v0.1.0
