# Configuration

Usher reads its settings from `.env`. [`.env.example`](../../.env.example)
lists every setting with its default and what it does, so copy it and edit it:

```sh
cp .env.example .env
```

Every `USHER_*` key is validated when Usher starts. An unknown key, such as a
typo, is refused rather than ignored. A rejected setting is reported by name
but not by value, because it may be a credential.

## The two settings you must fill in

### `USHER_SECRET_KEY`

Encrypts stored source credentials and playback tickets. It has no default,
and compose refuses to start without it. Generate one with
`openssl rand -hex 32`.

Don't edit it in place once sources are registered, because their stored
credentials become unreadable. Follow the
[rotation runbook](../runbooks/rotation.md) instead.

### `USHER_TMDB_API_KEY`

Enrichment: overviews, artwork, cast and crew. Without it, Usher logs
`no TMDb API key configured; enrich and derive jobs will not be claimed` once at
startup and enriches nothing.

## Editing `.env`

**Change a line where it is; don't add a second copy.** Every key in
`.env.example` already has a line. When a key appears twice, the later line
wins, so a copy pasted near the top loses to the original further down, and
nothing tells you.

**Compose reads `.env` when it creates the container.** After a change, run
`docker compose up -d` so the container is recreated with the new values.

**Every key in `.env` reaches the container**, because compose hands it the
whole file (`env_file:`). The five exceptions are marked `[compose-owned]` in
`.env.example`, and `compose.yml` sets them itself, so editing them in `.env`
changes nothing: `USHER_DATABASE_URL`, `USHER_HOST`, `USHER_PORT`,
`USHER_IMAGE_CACHE_DIR` and `USHER_BULK_DATA_DIR`.

| Compose-owned key | Set to |
|---|---|
| `USHER_DATABASE_URL` | The `postgres` service, by its hostname on the compose network. |
| `USHER_HOST`, `USHER_PORT` | `0.0.0.0` and `8000`, which the published port and the healthcheck assume. |
| `USHER_IMAGE_CACHE_DIR`, `USHER_BULK_DATA_DIR` | `/data/images` and `/data/bulk`, the container side of two bind mounts. |

`USHER_SECRET_KEY` also appears in `compose.yml`, but it carries your own value.
It is repeated there so that a missing key fails `docker compose up` instead of
failing in the container's log.

Keys that start with `USHER_COMPOSE_`, and compose's own `COMPOSE_*` variables,
are read by compose rather than by Usher:

| Setting | Default | What it does |
|---|---|---|
| `USHER_COMPOSE_HOST_PORT` | `8100` | The host port the API and console are published on. Use `IP:port`, such as `127.0.0.1:8100`, to publish on one address only. |
| `USHER_COMPOSE_NETWORK` | `usher_default` | The name of the stack's network. |
| `COMPOSE_PROJECT_NAME` | the directory's name | The compose project, and the prefix of every container name. |
| `COMPOSE_FILE` | unset | Which compose files to apply. Used to opt into [telemetry](#telemetry). |

## Data directories

Compose bind-mounts three host directories:

| Directory | Holds | Notes |
|---|---|---|
| `data/postgres` | The database | Survives `docker compose down -v`. |
| `data/bulk` | Downloaded datasets, and any backup you write there | The datasets are safe to delete, because the next bootstrap downloads them again. Move backups out first. |
| `data/images` | Artwork the image proxy has fetched | Up to four sizes per image. Nothing evicts entries, so it grows with what you browse. Reclaim space with `rm -rf data/images`, which only costs a re-fetch. |

The container runs as uid 1000, so `data/bulk` and `data/images` must belong to
it before the first `up`:

```sh
mkdir -p data/images data/bulk && sudo chown 1000:1000 data/images data/bulk
```

## A second stack on one host

A second checkout started with the defaults takes over the first one's
containers or network. Before the second stack's first `up`, set these three
keys in its `.env`, with names of your own:

```dotenv
COMPOSE_PROJECT_NAME=usher-scratch
USHER_COMPOSE_NETWORK=usher-scratch_default
USHER_COMPOSE_HOST_PORT=8101
```

`.env` already has the last two lines, so change them where they are, and add
the first.

- **The project name** decides which containers an `up` touches. A clone left
  in a directory called `usher` is project `usher`, so its `up` recreates the
  first stack's containers with the second stack's config.
- **The network name** defaults to `usher_default` rather than following the
  project name, so a second stack that keeps it joins the first one's network.
  Both `postgres` containers then answer to the same hostname, and either stack
  can silently read and write the other's database.
- **The port** is the one the second API is published on.

## Walking a large library

A sync reads the media server's library a page at a time. `USHER_SYNC_WALKERS`
(default 4) caps how many of those requests are in flight at once. When the
server fails one, the cap drops to one by itself and climbs back a step for
every ten pages that succeed.

A full sync, or the first sync of a source, reads the library as a plan: what
you are watching first, then each library's films and shows, then their
episodes, a library larger than `USHER_SYNC_UNIT_MAX_ITEMS` (default 100,000)
in several pieces. Up to `USHER_SYNC_WALKERS` pieces are read at once.

A sync asks for pages of `USHER_SOURCE_PAGE_SIZE` items (default 1,000) at
first. It doubles them while each doubling hands the writer at least 10% more
items a second per walker, up to `USHER_SOURCE_PAGE_SIZE_MAX` (default 10,000),
settles a step back when one does not, and tries again after 100 pages. Both
are at most 50,000. Usher refuses to start with a `USHER_SOURCE_PAGE_SIZE_MAX`
below `USHER_SOURCE_PAGE_SIZE`, so raise the two together; set them equal to
keep every page one size.

A page that fails as unreachable, such as a timeout or a 5xx, halves them for
later requests, never below `USHER_SOURCE_PAGE_SIZE`, and is itself asked for
again at the size it asked for. So if pages grow larger than the server can
send within a listing page's read budget, 120 s or
`USHER_SOURCE_TIMEOUT_SECONDS` if that is longer, the walk fails once that
page's retries run out instead of shrinking; keep `USHER_SOURCE_PAGE_SIZE_MAX`
below that size.

`USHER_SOURCE_PAGE_SIZE` also bounds how large a piece can be. A sync reads at
most 10,000 pages of one piece, and each page after the first moves on by the
page size less a reach-back of 50 items, or of half the page below 100. A piece
those pages do not finish fails. No page asks for fewer than
`USHER_SOURCE_PAGE_SIZE` items, so the table is computed from it, for pages
that stay at that size; pages that have grown reach further:

| Page size | A piece fails once it holds |
|---|---|
| 1,000 | 9,500,050 items |
| 100 | 500,050 items |
| 21 | 110,010 items |
| 20 | 100,010 items |

Each piece of episodes reads until it passes the next piece's first item, or to
the end, and each after the first starts 50 items before its own first item. At
a page size of 20 or less every full piece of `USHER_SYNC_UNIT_MAX_ITEMS`
(100,000) fails but the first, which at 19 or 20 needs every one of its 10,000
pages, and at 18 or less fails as well. A server that serves fewer items a page
than it is asked for moves on by what it serves. A page the listing moved past,
because items were deleted while the piece was read, costs that page and sends
the walk back 100 items or more to read again, so a piece that loses many items
while it is read fails sooner. A resumed piece reaches back into the page it
resumes after just as the next page would have. After a page of fewer than 4
items, which below a page size of 4 is every page, that is at most the last item
it read: too little to tell a listing that moved from one that held still, so
the piece reads again from 100 items earlier, or from its start, and logs that
its listing moved. A server that ignores the creation order a sync asks for is
noticed, with a WARNING, at the first page that shows two items out of that
order; until then a piece of episodes on it can stop at its first page whose
last item was created after the next piece's first item, leaving the rest of it
unread. At a page size of 1 no page holds two items, so no WARNING ever comes.

Nothing else slows a sync down by default. Every request is work for the media
server, though. If you don't administer it, or a sync slows down somebody's
playback, set `USHER_SYNC_WALKERS=1` for one request at a time, or
`USHER_SOURCE_REQUESTS_PER_SECOND` to space every request Usher makes to it,
such as `0.4` for one every 2.5 seconds.

## Semantic search

Full-text search and type-ahead cover the whole catalog without a model.
Embeddings add semantic search, "more like this", and a similarity signal for
the home screen. Only titles enriched from TMDb are embedded.

The container image carries no optional dependencies, so in Docker the model
runs behind an OpenAI-compatible embeddings endpoint, such as vLLM or Ollama:

```dotenv
USHER_EMBEDDING_ENABLED=true
USHER_EMBEDDING_MODEL=openai:BAAI/bge-m3
USHER_EMBEDDING_BASE_URL=http://embeddings.lan:8001/v1
USHER_EMBEDDING_API_KEY=
```

- **The model must return 1024-dimensional, unit-length vectors.** Any other
  model parks every index job, and a fused search falls back to full text. After
  the first backfill, look for parked jobs in `usher sync-status`.
- **The base URL is resolved inside the container**, so `localhost` means the
  container itself.
- **Changing the model marks every stored vector stale.**

Then embed the catalog, and build the neighbour table from the vectors:

```sh
docker compose exec usher usher index --backfill
docker compose exec usher usher similar --rebuild
```

The first command queues the work, and the server's worker lane drains it.
`usher index` with no flag reports how much is still stale. Run `similar
--rebuild` once the index has drained.

A source install can run the model in-process instead. `uv sync --extra
embedding` installs fastembed (167 MiB, no torch), and the default
`USHER_EMBEDDING_MODEL` is already a 1024-dimensional fastembed model. Set
`USHER_EMBEDDING_OFFLINE=false` for the first run so the model downloads
(about 1.2 GB), then set it back to `true`.

## LLM-curated rows

Curated rows are home-screen rows that a language model picks from a pool of
candidates Usher builds. Usher asks an OpenAI-compatible chat endpoint for
structured output (`response_format` of type `json_schema`, with
`strict: true`), so the server must support that. Only vLLM has been tested.

```dotenv
USHER_LLM_ENABLED=true
USHER_LLM_BASE_URL=http://llm.lan:8000/v1
USHER_LLM_MODEL=Qwen/Qwen2.5-7B-Instruct
USHER_LLM_API_KEY=
USHER_LLM_PRICE_IN_PER_MTOK=0
USHER_LLM_PRICE_OUT_PER_MTOK=0
```

- **Always set the base URL.** It is resolved inside the container, and the
  default, `http://localhost:8000/v1`, is Usher's own port there.
- **Set the two prices** in dollars per million tokens. No endpoint reports
  cost, so Usher computes it from these and records it on every row of
  `llm_calls`. Left at `0`, your spend reads as zero. Token counts are recorded
  exactly, so spend can be recomputed later.
- **The candidate pool and the output ceiling share one context window.** Raising
  `USHER_CURATION_POOL_SIZE` (default 200) or `USHER_LLM_MAX_OUTPUT_TOKENS`
  (default 2048) past what your model's context holds fails the call with an
  HTTP 400, and the job is parked.
- **Nothing schedules a generation.** Run `usher curate` from cron. It exits 1
  when a night produces no rows. See the
  [command-line guide](command-line.md#llm-curation).
- **A title page builds its own similar-titles row.** Opening an enriched title
  whose Because You Watched row is due queues a `seed_row` job, with no
  scheduler, and the worker that claims it makes one LLM call and one TMDb call.
  A row is due when it has never been built, was built by another model or
  prompt, or is over 30 days old; a failed attempt holds it back for 7 days.

`USHER_QUERY_EXPANSION_ENABLED=true` makes semantic search rewrite a query with
the LLM before embedding it. It needs `USHER_LLM_ENABLED=true`, and Usher
refuses to start with one on and not the other. It is off by default, because
rewriting made retrieval worse on the one model it was measured against.

## The scheduler

`USHER_SCHEDULER_ENABLED=true` runs up to four periodic jobs inside the server:

- pruning `search_queries` past `USHER_SEARCH_QUERY_RETENTION_DAYS` (90);
- `usher similar --rebuild`, every `USHER_SIMILAR_REBUILD_PERIOD_HOURS` (24);
- building the Because You Watched rows of the household's recent titles, every
  15 minutes. It needs `USHER_LLM_ENABLED=true` and the worker lane on, and makes
  one LLM call and one TMDb call per row it builds. A title page builds its own
  row without it; see [LLM-curated rows](#llm-curated-rows).
- a presence pass over each source, every `USHER_PRESENCE_PERIOD_HOURS` (6), and
  within an hour of a push connection unless `USHER_PUSH_GAP_CLOSE=never`;
  `usher schedule` has no push connections, so there it runs by the period
  alone. It retracts what the server confirms gone and reads what Usher is
  missing. It runs on a scheduler of its own, so it never waits behind the
  rebuild. `0` turns it off.

It is off by default. Turn it on in exactly one process, or run
`usher schedule --once` from cron instead.

## Telemetry

Usher exports traces and metrics over OTLP/gRPC when
`OTEL_EXPORTER_OTLP_ENDPOINT` is set, and builds no exporter when it is empty,
which is the default.

To reach a collector running in another compose stack, join that stack's
`observability` network. Set two keys in `.env`:

```dotenv
COMPOSE_FILE=compose.yml:compose.observability.yml
OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4317
```

- **`COMPOSE_FILE` is a new line.** `OTEL_EXPORTER_OTLP_ENDPOINT` already exists
  and is blank, so fill in that line.
- **The network must already exist.** Run `docker network create observability`,
  or start the telemetry stack first.
- **Put `COMPOSE_FILE` in `.env` rather than passing `-f` flags.** An `up` that
  forgets the flags silently recreates the container without the network.
- **List your `compose.override.yml` too, if you have one.** Once
  `COMPOSE_FILE` is set, compose stops loading it by itself:
  `COMPOSE_FILE=compose.yml:compose.override.yml:compose.observability.yml`.

The dashboards and alert rules are in [`dashboards/`](../../dashboards/README.md).
[PRD 10](../prd/10-telemetry-and-dashboards.md) describes what is instrumented.

## The console

The web console is served by the same process at `/console`, and `/` redirects
to it.

| Setting | Default | What it does |
|---|---|---|
| `USHER_CONSOLE_ENABLED` | `true` | Set `false` for a worker-only container, or if you run your own client. |
| `USHER_GRAFANA_URL` | empty | Shows "Open in Grafana" on the Insights screen. |
| `USHER_TEMPO_URL` | empty | Shows "Open trace" on a failed request. |

The browser follows the two links directly; Usher does not proxy them.
