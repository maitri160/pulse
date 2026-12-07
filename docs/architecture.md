# Pulse architecture

## System overview

Everything inside the box runs in Docker Compose. The API and the workers never call each
other directly: they share state through Postgres (source of truth) and Redis (task queue
and cache).

```mermaid
flowchart LR
    subgraph ext[External]
        RSS[(RSS feeds<br/>30-100)]
        LLM[LLM API<br/>free tier]
    end

    subgraph compose[Docker Compose]
        Beat[Celery Beat<br/>scheduler]
        Redis[(Redis<br/>task queue + cache)]
        Worker[Celery workers]
        PG[(Postgres 16<br/>+ pgvector)]
        API[FastAPI<br/>JSON API + HTMX UI]
    end

    User([Browser])

    Beat -- "every 60 s:<br/>dispatch_due_feeds<br/>(each feed every 5 min)" --> Redis
    Redis -- "tasks" --> Worker
    Worker -- "HTTP GET<br/>(ETag / Last-Modified)" --> RSS
    Worker -- "articles, events,<br/>embeddings" --> PG
    Worker -- "summarize event" --> LLM
    User -- "GET /feed" --> API
    API -- "cached ranked feed" --> Redis
    API -- "query events" --> PG
```

## Article pipeline

What happens to each article a worker fetches. Colours show which week builds each step.

```mermaid
flowchart TD
    A[Fetch feed<br/>feedparser, conditional GET] --> B[Extract full text<br/>trafilatura]
    B --> C[Normalize<br/>canonical URL + content hash]
    C --> D{URL already<br/>stored?}
    D -- yes --> SKIP[Skip]
    D -- no --> E{Same content<br/>hash?}
    E -- yes --> DUP[Save as duplicate<br/>duplicate_of_id = original]
    E -- no --> F{MinHash LSH<br/>similarity >= 0.8?}
    F -- yes --> DUP
    F -- no --> ORIG[Save as original]

    ORIG --> G[Embed text<br/>MiniLM, 384 dims]
    G --> H{Nearest event<br/>close enough?}
    H -- yes --> J[Attach to event]
    H -- no --> K[Create new event]
    DUP -. "counts as another source<br/>for the original's event" .-> J

    J --> L{Meaningfully<br/>new articles?}
    K --> L
    L -- yes --> M[Regenerate LLM summary]
    L -- no --> N[Keep existing summary]

    classDef w1 fill:#dbeafe,stroke:#3b82f6,color:#111
    classDef w2 fill:#dcfce7,stroke:#22c55e,color:#111
    classDef w3 fill:#fef3c7,stroke:#f59e0b,color:#111
    class A,B,C,D,E,F,DUP,ORIG,SKIP w1
    class G,H,J,K w2
    class L,M,N w3
```

Legend: blue = Week 1 (ingest + dedupe), green = Week 2 (embeddings + clustering),
yellow = Week 3 (LLM summaries). Week 3 also adds ranking and caching on the read side
(API → Redis → Postgres in the overview).

## Design decisions

| Decision | Alternative rejected | Why |
|---|---|---|
| Store duplicates, linked to the original via `duplicate_of_id` | Delete them | "How many outlets ran this?" is a ranking signal; duplicates skip embedding/LLM so they cost little |
| `UNIQUE(canonical_url)` + `INSERT ... ON CONFLICT DO NOTHING` | Check "already stored?" in Python first | Two workers can both check, both see nothing, and both insert; the DB constraint can't be raced |
| Partial unique index: one original per `content_hash` (`WHERE duplicate_of_id IS NULL`), conflict-free insert with no target, one retry as a duplicate | Rely on the "find original by hash" lookup alone | Two workers saving the same wire story at once would both store an original and double-count coverage; the index makes that impossible and the retry turns the loser into a duplicate |
| Commit per article; save the feed's `etag` only after the loop | One commit per feed | An uncommitted original blocks other workers' inserts of the same text until commit; short transactions keep that wait tiny and avoid lock-order deadlocks. Saving `etag` last means a crash refetches the feed instead of skipping unsaved articles |
| Hash the article body, not the headline | Hash the headline | Outlets rewrite headlines on identical wire copy |
| Feed backoff state in Postgres (`consecutive_failures`, `next_fetch_at`) | Celery's built-in retry only | Survives restarts, visible to every worker and to a simple SQL query |
| Beat runs one dispatcher every 60 s; it claims due feeds with one `UPDATE ... RETURNING` that pushes `next_fetch_at` 15 min ahead (a lease) | One Beat entry per feed; or SELECT due feeds, then mark them | Feeds live in the DB, not in code. The lease stops the next tick queueing a feed that's still queued or running; if a worker dies, the lease expires and the feed is retried |
| `task_acks_late` + hard `task_time_limit` (10 min) shorter than the lease | Ack on receipt (Celery default) | A crashed fetch is recovered by its lease expiring (about 15 min later): a killed child process gets its task acked anyway (`task_reject_on_worker_lost` is off), and Redis only redelivers if the whole worker dies, after a 1 h visibility timeout. acks_late covers that whole-worker case; the time limit guarantees a fetch ends before its lease runs out. Rerunning is safe because ingest is idempotent |
| Tests build the schema with the real Alembic migrations | `Base.metadata.create_all()` | A broken migration fails in tests, not on deploy day |
| Near-dups: exact hash first, then MinHash + LSH over the last 3 days of originals, rebuilt in memory per fetch | Compare each new article with every stored one; or keep the LSH index in Redis | LSH checks only likely matches; a few thousand signatures load in well under a second, and Postgres stays the one copy of the truth |
| LSH tuned to 0.5 for candidates, every candidate verified at 0.8 | Tune LSH to 0.8 directly | At its tuning point LSH finds a match only about half the time; a looser LSH plus an exact check misses almost nothing |
| Near-dups reuse `duplicate_of_id` and always point at an original | A separate near-dup table or column | One rule for "this is a copy"; only originals are indexed, so no chains of copies of copies |
| Embeddings in a separate Celery task on its own queue, served by a 1-process `embedder` container | Embed inside the fetch task | The model loads once (~400 MB) instead of in each of 4 fetch processes; fetching stays fast, and a model problem can't stop fetching |
| Embed rows locked with `FOR NO KEY UPDATE SKIP LOCKED` | No lock, or plain `FOR UPDATE` | SKIP LOCKED: an overlapping run takes other rows instead of redoing these. NO KEY UPDATE: ingest can still insert a duplicate whose foreign key points at a locked row (checked: FOR UPDATE blocked it) |
| Beat's embed tick expires after 300 s | No expiry; or expiry = the 60 s interval | Ticks carry no data (pending rows are in Postgres), so dropping stale ones loses nothing and stops a pile-up after downtime. 300 not 60: expiry compares two machines' clocks, so it leaves room for drift |
| Embed and commit one article per transaction | Batches of 64 per commit | Measured on CPU: batching was only ~10% faster (0.52 s vs 0.58 s per 64), but one bad article rolled back the whole batch and needed a fallback path. Revisit with a GPU, where batching pays |
| No vector index on articles yet | HNSW index on `articles.embedding` now | No query searches articles by vector; an index without a query is only write cost |
| Incremental clustering: join the nearest recent event's centroid at cosine >= 0.75, else start an event | Re-cluster everything on a schedule (e.g. HDBSCAN) | Cost per article doesn't grow with the archive, and event ids stay stable. Trade-off: early mistakes aren't undone, and a long story can stay one event as its centroid drifts (100-article Nvidia story merged a resignation and a reinstatement) |
| Threshold 0.75, from reading real merges at 0.70/0.75/0.80 | 0.70 | Precision first: a wrong merge gives a misleading summary; a wrong split only shows a story twice. Formal precision/recall comes in phase 4 |
| Exact centroid search with a btree on `last_article_at` | HNSW index on centroids | Only recent events are scanned (548 rows, 1.2 ms total); an approximate index plus a WHERE filter can miss the best match |
| Clustering serialised by `pg_advisory_xact_lock`, one article per transaction | Row locks | Two runs could both create an event for one story, and a row that doesn't exist yet can't be locked. Released automatically at commit/rollback |
| Two-sided 3-day window; article time capped at `fetched_at` | Lower bound only, trusting feed dates | Real data: 9 Nov articles had joined an 18 Nov event; a future typo would keep an event open for years |
| Keyset (cursor) pagination on `(last_article_at, id)` | `LIMIT/OFFSET` | New events shift OFFSET pages, so items repeat; the cursor also stays fast on deep pages. Trade-off: no "jump to page 7", and an event that moves up mid-paging can be missed |
| Explicit Pydantic response models; queries select only those columns | Return ORM rows | Internal columns (384-number centroid, full text) can't leak, and aren't loaded |
| One shared feed, no user accounts | Per-user personalised feeds | Accounts cost about a week and would block caching one ranked feed for everyone |
| LLM providers behind a `Protocol` (`complete(system, user, timeout)`) | An abstract base class; or calling a vendor SDK directly | Summariser and tests depend on one shape; the fake provider needs no inheritance. Trade-off: runtime `isinstance` checks method names only, signatures are checked statically |
| Retry only 429s, 5xx and timeouts, exponential backoff capped at `max_delay`, `retry_after` as a minimum, then fall back to the next provider | Retry every error; or no retries | A bad request or API key fails the same way every time, so retrying it (or falling back) only wastes calls. Waiting at least the vendor's `retry_after` avoids another 429 |
| Call Gemini and Groq over plain `httpx` (already a dependency), Gemini first, Groq as fallback; model names in settings | Vendor SDKs; one vendor only | No new dependencies, and a different vendor as fallback survives one vendor's outage (Gemini 3.8-flash returned 503 all day on 2026-12-01). Vendors retire models (2.5-flash), so a model swap is a `.env` change. Trade-off: we maintain two small JSON mappings ourselves |
| Prompts as `.txt` files; version = file name + hash of the text (`summarise_v1@3fa2c1d0`); version and model stored on each summary, model name on each vector | Prompts as Python strings; a hand-typed version number | Prompt changes show up in diffs and reviews. The hash means an in-place edit can't keep the old version, so cached summaries are never reused with new wording. Stored model names let us find rows to regenerate or re-embed |
| LLM answer parsed by a Pydantic model; cited ids checked against the articles sent (via validation context); on failure ONE retry that includes the validation errors, then `summary_status = 'failed'` | Trust the JSON; regex-extract fields; retry blindly until valid | Only validated output reaches the DB, and a wrong citation fails the whole answer (a model inventing sources may invent facts). Showing the error fixes most answers in one go; the cap of one keeps cost bounded. Failure never raises and keeps the old summary, so one bad event can't crash the worker or blank the feed. Trade-off: a rare failed event shows its old summary or the headline until the next try |
| Article text treated as untrusted: only in the user message, inside `<article>` tags we write, HTML-escaped (`<` -> `&lt;`) so it can't close a tag or fake an article/system message; system prompt says text in tags is data; output still schema- and citation-checked | Trust article text; strip suspicious phrases with a blocklist; a second LLM to detect injections | Escaping is complete for the tag trick and costs nothing; blocklists miss rephrasings; a detector LLM doubles cost and can be fooled too. The schema + citation check limits damage even if the model obeys an attack. Trade-off: no defence is total; a hijacked model could still write a plausible but wrong summary in valid JSON. The faithfulness eval (phase 4) is the backstop |
| Summarise only when it matters: 2+ outlets, active in the last 2 days, at most one try per 30 min, and only if never summarised, failed, a new outlet joined, or articles grew 50% | Summarise every event on every change; or on a fixed timer | Of 4,123 dev events only 149 qualified; most events are one outlet's story and need no summary. Bounded calls fit the free tier. Trade-off: a story can lag by up to 30 min, or by a few articles below the 50% line |
| Cache key = sha256(prompt version, provider model chain, sorted article ids sent); equal to the last good summary's key -> skip the call | Cache by event id only; or no cache | A new wire copy (duplicate) or a re-check changes nothing we'd send, so the old answer is still right. Any prompt edit or model swap changes the key, so stale wording is never reused. Trade-off: ids stand in for text, which holds because articles never change after ingest |
| Log every LLM attempt (including retries/fallbacks and failures) to `llm_calls` via a `MeteredProvider` wrapper: tokens, latency, model, estimated cost from a price table | Log only successful summaries; or read the vendor's billing dashboard | Failed attempts also use quota and show outages. A wrapper (decorator pattern) leaves the retry loop and providers untouched. Unknown models get cost NULL instead of a guess. Trade-off: prices are hand-maintained |
| Summariser runs as a Beat task guarded by `pg_try_advisory_lock` (session-level, on its own connection); commit per event | Row locks (`FOR UPDATE SKIP LOCKED`); or no guard | Overlapping runs would pay twice for the same event. Row locks would be held during ~10 s LLM calls and stall clustering, which updates the same rows. Try-lock skips instead of waiting: a skipped tick is harmless |
| Feed score = (ln(1+sources) + 0.5 x ln(1+feeds active in last 6 h)) x 0.5^(age h / 12), computed in Python over events active in the last 48 h; `/feed` returns top N, no cursor | Sort by recency only; raw counts; velocity as articles per hour; a stored score column | Sources = independent coverage, so the main signal; log gives diminishing returns so a giant story can't sit on top forever; half-life lets fresh stories overtake. Velocity counts distinct feeds, because counting articles let one feed's 20 live updates beat 6 newsrooms (a test caught it). Python keeps the formula in one testable place; ~460 candidates take ~5 ms. Trade-off: weights are hand-picked, and at much larger scale the score would be precomputed by a Beat task and indexed |
| Web UI: server-rendered Jinja2 + HTMX (pinned CDN script); `/` full page, `/ui/feed` and `/ui/events/{id}/articles` return HTML fragments; list auto-refreshes every 60 s unless a Sources panel is open | React/Vue SPA calling the JSON API | No build step, no JS app, one language; the server already has the data and templates. HTMX swaps fragments on click/timer. Trade-off: richer client interactions (offline, optimistic UI) would need more JS |
| Untrusted text in HTML: Jinja autoescape for every field; `safe_url` allows only http(s) in hrefs; `rel=noopener noreferrer` on external links | Trust feed data; sanitise at ingest | Feed titles and links come from strangers. Escaping at render is where the context (HTML vs URL) is known. A `javascript:` link would survive HTML escaping, hence the scheme check |
| Cache-aside in Redis: feed JSON under `feed:v1:limit=..:min_sources=..`, 60 s TTL, shared by `/` and `/feed`; Redis errors fall back to computing | No cache (feed is ~5 ms); invalidate on every write | Load on Postgres stays ~1 ranking query/min per key regardless of traffic; page served in ~2 ms from cache. TTL instead of invalidation: writers (clustering, summariser) don't need to know about the cache. Trade-off: up to 60 s stale; a stampede on expiry is possible but harmless at this cost |
| Event category = most common category of its articles' feeds (Postgres `mode()`), computed in the ranking query; filter with `?category=` | Store a category column updated by clustering; classify with the LLM | No migration and no extra writes; 436 of 467 recent events were a single category anyway. Trade-off: a mixed event shows under one tab only, and the label comes from feeds (BBC World vs BBC Business), not from reading the story |
| Feed paging = `offset` into one cached 60 s ranking snapshot (top 150 per category); UI "Load more" button, no page numbers | Keyset cursor; recompute per page | The ranking moves every minute, so a cursor on score has no stable position; slicing one frozen snapshot can't repeat or skip within it. Trade-off: after the snapshot expires the order may change; the page then starts from the top |
