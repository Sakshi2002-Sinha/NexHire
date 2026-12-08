# NexHire Backend System Design

Status: **proposal**. This is the target design for the next round of work: reverse proxy, rate limiting, background queue, real-time voice interviews, Docker, CI/CD and horizontal scaling. It builds on what exists today (see [ARCHITECTURE.md](ARCHITECTURE.md)); nothing here is implemented yet unless marked **exists**.

---

## 1. Goals and non-goals

**Goals**

1. **Turn-by-turn voice interview.** The interviewer speaks a question, the candidate answers out loud, the interviewer replies with a follow-up or the next question. Target: first interviewer audio within ~1.5 s of the candidate finishing (p50).
2. **Never block a request on the LLM.** Slow AI work runs on background workers. API requests return in under 200 ms, and results arrive over a real-time channel.
3. **Run as many API and worker instances as needed.** No in-process state that breaks with more than one replica.
4. **Protect cost and quota.** Layered rate limits, a shared Gemini budget, and load shedding when the queue backs up.
5. **One command to run the whole stack** (`docker compose up`), and every merge to `main` tested, built and deployed automatically.

**Non-goals (for now)**

- Kubernetes, multi-region, or microservices. One API service plus one worker service is the right size.
- Storing candidate audio. Only transcripts are kept (privacy, and storage cost).
- Replacing Gemini. The provider interface makes it swappable, but that is not part of this plan.

### What the current design can't do

| Today (**exists**) | Problem at scale |
|---|---|
| `POST /interview/answer` waits 3–8 s for Gemini inside the request | Ties up a worker thread per in-flight answer; a slow or failing provider makes the API slow |
| `SlidingWindowLimiter` is in memory (`rate_limit.py`) | Each replica counts separately, so limits multiply by replica count |
| `gemini_budget` and the quota cooldown are per process | Replicas together can exceed the provider's RPM and keep retrying after quota is gone |
| Backend Dockerfile pins 1 uvicorn worker | Required by the in-memory limiter; can't use more CPU |
| Voice = browser speech-to-text into a text box | No spoken interviewer, no turn-taking |
| CI builds images but deploys nothing | Deploys are manual (Render/Vercel dashboards) |

---

## 2. Target architecture

```mermaid
flowchart LR
    C[Browser<br/>React SPA] -- "HTTPS /api" --> P
    C -- "WSS /ws" --> P
    subgraph Host["Docker host (docker compose)"]
        P["nginx edge<br/>TLS · rate limits · static SPA<br/>WebSocket upgrade"]
        P --> A1[api replica 1]
        P --> A2[api replica N]
        A1 & A2 -- "enqueue" --> R[(Redis<br/>broker · pub/sub · limits · cache)]
        W1[worker 1] & W2[worker M] -- "consume" --> R
        W1 & W2 -- "publish events" --> R
        R -- "subscribe" --> A1 & A2
        A1 & A2 & W1 & W2 --> DB[(PostgreSQL)]
        M[migrate<br/>one-shot] --> DB
    end
    W1 & W2 -- "LLM / TTS" --> G[Gemini API]
```

| Component | Role | Scales by |
|---|---|---|
| **nginx edge** | TLS, HTTP/2, gzip, per-IP rate limits, serves the SPA, proxies `/api` and `/ws` to API replicas | One instance is plenty (event-driven, handles thousands of connections) |
| **api** | FastAPI under gunicorn + uvicorn workers. Validates, writes to the DB, enqueues jobs, holds WebSocket connections. Stateless | `docker compose up --scale api=N` |
| **worker** | Celery workers running every LLM and TTS call, resume parsing and summaries | `--scale worker=M`, capped by the Gemini budget |
| **Redis** | Celery broker, pub/sub for pushing events to whichever replica holds the socket, shared rate-limit counters, cache, short-lived turn state | One instance; persistence optional (everything in it can be rebuilt) |
| **PostgreSQL** | Source of truth: users, sessions, questions, answers (**exists**) | Vertical first, then PgBouncer and a read replica |
| **migrate** | Runs `alembic upgrade head` once before new code starts (**exists** in compose) | n/a |

**Key principle:** the DB is the source of truth and Redis only holds things that can be lost. If Redis restarts mid-interview, the interview resumes from Postgres (`GET /interview/active` **exists**). Only in-flight jobs and counters are lost, and both have recovery paths (section 9).

---

## 3. Reverse proxy (nginx edge)

Today nginx lives in the frontend image and proxies `/api/` to a single `backend` (**exists**: `frontend/nexhire-frontend/nginx.conf`). The edge keeps that image but grows into the system's front door.

| Concern | Config |
|---|---|
| **Load balancing** | `upstream api { least_conn; server api:8000 max_fails=3 fail_timeout=10s; keepalive 32; }`. Docker DNS returns every replica's IP for `api`; nginx resolves at startup, so reload nginx after changing the scale (`docker compose exec proxy nginx -s reload`, automated in the deploy script) |
| **WebSockets** | `location /ws/` with `proxy_http_version 1.1`, `Upgrade`/`Connection` headers, `proxy_read_timeout 3600s`. The app sends pings every 20 s, so idle proxies never cut the socket |
| **Rate limits (layer 1)** | See section 4. Per-IP `limit_req` zones, `limit_conn` for sockets |
| **Body limits** | `client_max_body_size 6m` (resume upload, **exists**), `1m` for everything else |
| **TLS** | Let's Encrypt via a certbot sidecar, or Cloudflare in front with an origin certificate. HTTP → HTTPS redirect, HSTS |
| **Security headers** | CSP, `X-Frame-Options`, `nosniff` (**exist**). The CSP `connect-src` gains `wss:` for the socket |
| **Internal endpoints** | `/metrics` and Flower are `deny all` at the edge and reachable only on the internal Docker network |
| **Client IP** | nginx overwrites `X-Forwarded-For` with `$remote_addr` (**exists**); the API trusts it only from the proxy network (`FORWARDED_ALLOW_IPS`) |
| **Logging** | JSON access logs with `$request_id` passed upstream as `X-Request-ID`, so one ID traces edge → API → worker. Query strings are not logged (the WebSocket ticket lives there) |

---

## 4. Rate limiting (four layers)

Each layer stops a different failure: abuse at the edge, fair use per user, cost at the provider, and overload in the queue.

| Layer | Where | Key | Limit (default) | Protects against |
|---|---|---|---|---|
| 1. Edge | nginx `limit_req` | client IP | API 10 r/s burst 20; `/api/auth/*` 10 r/min burst 5; 5 open sockets per IP | Floods, credential stuffing, socket exhaustion. Cheap: rejected before Python runs |
| 2. Application | Redis sliding window | user ID, or IP + email for login | AI actions 10/min/user (**exists**, moves to Redis); login 10/min (**exists**); 3 interviews/day (**exists**, DB-backed) | One user hogging shared AI capacity |
| 3. Provider budget | Redis token bucket, shared by all workers | global | `GEMINI_RPM` (default 15); daily-quota circuit breaker | Exceeding Gemini quota; retry storms after the daily quota is gone |
| 4. Load shedding | API checks queue depth before enqueueing | per queue | Reject new interviews when `realtime` queue > 50 jobs | Unbounded waits: better a fast 503 than a 2-minute spinner |

**Distributed limiter.** Same interface as today's `SlidingWindowLimiter.allow(key)`, so call sites don't change. Backed by a Redis sorted set and one Lua script, so check and record are atomic:

```lua
-- KEYS[1]=bucket  ARGV: now_ms, window_ms, limit, member
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1] - ARGV[2])
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[3]) then return 0 end
redis.call('ZADD', KEYS[1], ARGV[1], ARGV[4])
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
```

**When Redis is down:**

- **User limits fail open** to the in-process limiter. A Redis blip shouldn't lock everyone out.
- **The provider budget fails closed.** Without the shared count, workers stop calling Gemini and jobs wait in the queue. Protecting quota and cost wins.

Every 429 carries `Retry-After` (**exists**), and the frontend counts down rather than letting users hammer retry.

---

## 5. Background queue (Celery + Redis)

### Why Celery

The codebase is synchronous: SQLAlchemy sessions and the sync `google-genai` client. Celery runs sync tasks natively. It has retries with backoff, `acks_late`, time limits, routing to separate queues, and Flower for monitoring. arq or Dramatiq are lighter, but arq would need the LLM layer rewritten as async first. RQ lacks priorities and solid retry semantics.

### Queues

| Queue | Tasks | Why separate |
|---|---|---|
| `realtime` | `interviewer_turn`, `evaluate_answer`, `synthesize_speech` | Someone is waiting. Short time limits (30 s), high priority |
| `bulk` | `build_resume_profile`, `summarize_session`, `prefetch_question` | Nobody is blocked. Must never delay a realtime job |

Workers run `-Q realtime,bulk` with concurrency tuned to the Gemini budget. LLM calls are I/O-bound, so threads or gevent beat processes here.

### Async answer flow (text mode)

The heavy LLM call moves out of the request. The answer is saved **before** any AI work, so it can never be lost.

```mermaid
sequenceDiagram
    participant FE as Browser
    participant API as api replica
    participant DB as Postgres
    participant Q as Redis (broker + pub/sub)
    participant W as worker
    participant G as Gemini

    FE->>API: POST /interview/answer {question_id, answer}
    API->>DB: INSERT answer (status=pending)  [unique(question_id) = idempotency]
    API->>Q: enqueue evaluate_answer(answer_id) → realtime
    API-->>FE: 202 {answer_id, status: "pending"}   (~50 ms)
    W->>Q: take job
    W->>G: score + draft next questions (one call, exists today)
    W->>DB: UPDATE answer (scores, status=evaluated); INSERT next question
    W->>Q: PUBLISH session:{id} {answer.evaluated, question.ready}
    Q-->>API: subscriber holding this session's socket
    API-->>FE: WS events → feedback panel + Next button
    Note over FE,API: No socket? FE polls GET /interview/answers/{id}
```

- **Idempotency:** the job is keyed by `answer_id`. A retried or duplicated job sees `status=evaluated` and exits. The existing `unique(question_id)` on answers stops double submits.
- **Retries:** 429/5xx from Gemini → exponential backoff (2 s, 4 s, 8 s, max 3). Invalid JSON → one repair retry (**exists**). After that `status=failed`, and the UI offers "Retry evaluation", which re-enqueues the same answer without re-typing.
- **Crash safety:** `acks_late=True` plus a visibility timeout, so a worker dying mid-job puts the job back on the queue.
- **Daily quota hit:** answers stay `pending`, the UI says so, and a periodic task resumes them when quota resets, instead of failing them.

### Where latency actually goes

The LLM call takes the same 3–8 s wherever it runs, so moving it to a worker doesn't make it faster. Perceived latency drops through four techniques:

1. **Instant acknowledgement.** The answer is accepted in ~50 ms and the UI moves on; feedback fills in when ready.
2. **Prefetch.** When question N is shown, a `bulk` job drafts the likely new-topic question N+1 while the candidate is still answering (1–3 minutes of free time). It lives in Redis for 30 min, not the DB, because it may be thrown away.
3. **Split critical path from heavy path** (voice mode, section 6). Deciding the next question is a small, fast call; full rubric scoring runs off the critical path.
4. **Stream.** Tokens and TTS audio are forwarded as they arrive, so the first sentence plays while the rest is generated.

**Trade-off to discuss:** prefetch spends one extra Gemini call whenever the candidate ends up getting a follow-up instead. Text mode keeps today's single combined call ("score + draft both next questions") to save quota. Voice mode pays for the second call because there latency matters more than quota. Both are config flags.

---

## 6. Turn-by-turn voice interview

### Turn state machine

The server owns the turn state (in Redis, keyed by session, with a sequence number). A reconnecting client is told exactly where the conversation is.

```mermaid
stateDiagram-v2
    [*] --> InterviewerSpeaking: session start / question ready
    InterviewerSpeaking --> Listening: playback ended
    InterviewerSpeaking --> Listening: candidate barges in
    Listening --> Processing: end of turn (silence or "Done")
    Processing --> InterviewerSpeaking: next question ready
    Processing --> Ended: last question answered
    Listening --> Listening: reconnect (resume same turn)
    Ended --> [*]
```

### One voice turn

```mermaid
sequenceDiagram
    participant FE as Browser (mic + speaker)
    participant API as api (WebSocket)
    participant W as worker
    participant G as Gemini

    API-->>FE: question {id, text}  + audio chunks (or "speak" for browser TTS)
    FE->>FE: play audio → state Listening
    FE->>FE: speech-to-text live; detect end of turn
    FE->>API: answer.final {question_id, transcript, speech_metrics, turn_id}
    API->>API: save answer (pending), enqueue jobs
    par critical path (realtime)
        W->>G: interviewer_turn: follow-up or next question? (small prompt, prefetched candidate passed in)
        W-->>API: question text, streamed sentence by sentence
        W->>G: TTS per sentence
        W-->>API: audio chunks
        API-->>FE: question + audio as it arrives
    and heavy path (realtime, lower priority)
        W->>G: evaluate_answer: full rubric scores
        W-->>API: answer.evaluated (shown live in a side panel and in the final report)
    end
```

### Components and provider choices

Speech-to-text and text-to-speech sit behind small provider interfaces, chosen by config, so the free default costs nothing and an upgrade is a flag.

| Piece | Default (free) | Upgrade | Notes |
|---|---|---|---|
| Speech-to-text | Browser Web Speech API (**exists** in `AnswerInput.jsx`) | Server-side: browser streams Opus chunks over the socket, a worker transcribes (Gemini audio input or a dedicated STT API) | Browser STT works best in Chrome/Edge. Server STT works everywhere, but costs quota and adds ~300–800 ms |
| End of turn | Silence > 1.2 s after the last final result, or a "Done" button | Server-side voice-activity detection on the audio stream | Too short cuts people off mid-thought; tunable per user |
| Text-to-speech | Browser `speechSynthesis` (zero latency, robotic) | Gemini TTS, streamed per sentence (confirm the current model name and quota when building) | Server audio is cached in Redis by text hash, so repeated fallback questions cost nothing |
| Barge-in | Candidate starts speaking → client stops playback and sends `interrupt` | — | Feels like a real conversation |
| Speech coaching | Pace, filler words, pauses computed locally (**exists**: `speech_metrics.py`) | — | Sent with each turn; no AI call |

### Latency budget (targets, to be measured in phase 7)

| Stage | Prefetched path | Follow-up path |
|---|---|---|
| End-of-turn detection | 0 ms with "Done", ~1.2 s on silence | same |
| Final transcript + WS send | < 300 ms | < 300 ms |
| Queue wait (`realtime`) | < 100 ms | < 100 ms |
| Interviewer-turn LLM, first sentence | ~300–600 ms (mostly echoes the prefetched question) | ~600–1500 ms |
| TTS first chunk | ~100 ms browser / ~300–800 ms server | same |
| **First audio after "Done"** | **≈ 0.8–1.5 s** | **≈ 1.2–2.5 s** |

Every stage is timed and recorded per turn (`turn_metrics`), so the README can quote measured p50/p95 instead of targets.

### Real-time channel

**Auth.** Browsers can't set an `Authorization` header on a WebSocket, and a JWT in the URL ends up in logs. Instead:

1. The client calls `POST /realtime/ticket` with its normal JWT and gets back a random ticket, valid for 30 s and usable once (stored in Redis).
2. It connects to `wss://…/ws/interview/{session_id}?ticket=…`.
3. The server consumes the ticket and checks that the session belongs to the user.

**Fan-out across replicas.** Workers don't know which API replica holds a session's socket. They `PUBLISH session:{id}`, and every replica with a socket for that session is subscribed. No sticky sessions are needed, and any replica can die: the client reconnects to another one.

**Protocol.** JSON text frames, plus binary frames for audio. Every server event has a monotonically increasing `seq`. On reconnect the client sends `hello {last_seq}`, and the server replays missed events from a capped Redis stream (`XADD` with `MAXLEN ~200`).

| Direction | Message | Purpose |
|---|---|---|
| client → server | `hello {last_seq}` | Join or resume |
| | `answer.final {question_id, transcript, speech, turn_id}` | End of the candidate's turn (`turn_id` makes retries idempotent) |
| | `interrupt` | Barge-in: stop sending audio for the current question |
| | `ping` | Keep-alive every 20 s |
| server → client | `state {turn_state, question}` | Snapshot after `hello` |
| | `question {id, text, order, is_followup}` | Next question (text arrives before audio) |
| | binary audio chunk / `speak {text}` | Server TTS, or the browser speaks the text itself |
| | `answer.evaluated {answer_id, feedback}` | Scores from the heavy path |
| | `error {code, message, retry_after}` | Rate limit, quota, provider failure |
| | `session.ended {summary}` | Final report is ready |

**Limits on the socket:** 64 KB per text frame, 3 min of audio per turn, 30 messages per 10 s per connection, and the socket closes after 10 min of silence.

---

## 7. Data model changes

All additive, so old code keeps running during a rolling deploy (expand first, contract later).

| Table | Change | Why |
|---|---|---|
| `answers` | `status` (`pending` · `evaluating` · `evaluated` · `failed`), `attempts`, `error_code`, `evaluated_at` | Async evaluation, retries, and a UI that can say what's happening |
| `interview_sessions` | `mode` (`text` · `voice`) | Different critical paths and analytics per mode |
| `turn_metrics` (new) | `answer_id`, `eot_ms`, `queue_ms`, `llm_first_token_ms`, `tts_first_chunk_ms`, `total_ms` | Measured latency per turn, for dashboards and README numbers |
| `llm_calls` (new, optional) | `kind`, `model`, `latency_ms`, `input_tokens`, `output_tokens`, `status`, `session_id` | Cost and reliability analytics: which call is slow, failing, or expensive |

Redis keys (all with a TTL, all rebuildable):

| Key | Type | TTL | Contents |
|---|---|---|---|
| `rl:{scope}:{id}` | sorted set | window | Rate-limit hits |
| `budget:gemini` | sorted set | 60 s | Shared provider budget |
| `breaker:gemini:quota` | string | until reset | Daily-quota circuit breaker |
| `ticket:{random}` | string | 30 s | WebSocket ticket → user, session |
| `turn:{session}` | hash | 2 h | Turn state + seq |
| `events:{session}` | stream | 2 h | Replay buffer for reconnects |
| `prefetch:{session}:{order}` | string | 30 min | Drafted next question |
| `tts:{sha256(text)}` | bytes | 7 days | Cached synthesized audio |
| `dash:{user}` | string | 5 min | Dashboard stats (deleted on interview end) |

---

## 8. API changes

| Endpoint | Change |
|---|---|
| `POST /interview/answer` | Returns `202 {answer_id, status}` when `ASYNC_EVALUATION=true`; keeps today's synchronous `200` when false |
| `GET /interview/answers/{id}` | New. Status + feedback; the polling fallback |
| `POST /interview/answers/{id}/retry` | New. Re-enqueue a `failed` evaluation |
| `POST /interview/start` | Accepts `mode: "text" \| "voice"` |
| `POST /realtime/ticket` | New. One-time WebSocket ticket |
| `WS /ws/interview/{session_id}` | New. Real-time events and voice turns |
| `GET /ready` | Also checks Redis when it is configured (**exists** for the DB) |
| `GET /metrics` | New. Prometheus metrics; internal network only |
| `POST /mcp` | **Exists.** MCP server for AI assistants: stateless Streamable HTTP, so it scales with the API replicas. Its per-user limit moves to the Redis limiter in phase 2. See [MCP.md](MCP.md) |

**Redis stays optional.** With `REDIS_URL` unset, the app runs exactly as today: synchronous evaluation, in-memory limits, no voice mode. The current free Render/Vercel deployment keeps working while the full stack runs on Docker.

---

## 9. Failure modes

| Failure | What the user sees | Recovery |
|---|---|---|
| Gemini 429 / 5xx | Feedback arrives a few seconds later | Backoff retries; after 3 → `failed`, "Retry evaluation" button |
| Gemini daily quota gone | "AI limit reached, your answer is saved" (**exists**) | Breaker in Redis stops all workers calling; a periodic task resumes pending answers after reset |
| Worker crashes mid-job | Slight delay | `acks_late` redelivers; idempotent task |
| All workers down | "Evaluating…" lasts longer | Answers are durable in Postgres; jobs wait in Redis; alert on queue age |
| Redis restarts | Socket drops, client reconnects | Turn state rebuilt from Postgres; lost jobs re-enqueued by a sweeper (`pending` and older than 2 min) |
| API replica dies | Socket drops for ~1 s | Client reconnects through nginx to another replica, replays from `last_seq` |
| Duplicate submit / double click | Nothing | `unique(question_id)` and `turn_id` |
| Queue backlog | "We're busy, try again in a minute" on new interviews | Load shedding (layer 4); in-progress interviews are never shed |

---

## 10. Docker

One backend image serves three roles, so the API and workers always run identical code:

| Service | Image | Command |
|---|---|---|
| `proxy` | frontend image (nginx + built SPA, **exists**) | nginx |
| `api` | backend image | `gunicorn app.main:app -k uvicorn.workers.UvicornWorker -w 2` |
| `worker` | backend image | `celery -A app.worker worker -Q realtime,bulk --pool threads -c 8` |
| `beat` | backend image | `celery -A app.worker beat` (sweeper, quota-reset resume) |
| `migrate` | backend image | `alembic upgrade head` (**exists**) |
| `redis` | `redis:7-alpine` | `--maxmemory 256mb --maxmemory-policy noeviction` (a broker must not evict jobs) |
| `db` | `postgres:16-alpine` (**exists**) | |
| `flower`, `prometheus`, `grafana` | official images | Only with `docker compose --profile ops up` |

Image improvements: multi-stage build (wheels built in a builder stage, a slim runtime with no compilers), non-root user (**exists**), healthchecks on every service, `depends_on: condition: service_healthy` (**exists** for db and migrate), and a `compose.override.yml` for local hot reload.

Scaling locally is then one command:

```bash
docker compose up -d --scale api=3 --scale worker=2
```

---

## 11. CI/CD

CI **exists**: ruff, migration up/check/down, pytest against Postgres, frontend lint and build, image builds. It grows into this pipeline:

```mermaid
flowchart LR
    PR[Pull request] --> L[Lint + unit tests<br/>Postgres + Redis services]
    L --> S[Compose smoke test<br/>fake LLM, full stack, e2e script]
    S --> Sec[Security: gitleaks, pip-audit,<br/>npm audit, Trivy image scan]
    Sec --> OK{merge to main}
    OK --> B[Build images<br/>tag = commit SHA<br/>push to GHCR]
    B --> D[Deploy over SSH:<br/>pull → migrate → up -d → /ready]
    D -->|healthy| Done[Done]
    D -->|unhealthy| RB[Roll back to previous SHA]
```

- **Fake LLM provider.** `LLM_PROVIDER=fake` returns valid canned responses after a configurable delay. CI, the smoke test and load tests never spend real quota, and they exercise the real queue and socket paths. Gemini behaviour stays covered by the existing evaluation set (`backend/evals`, **exists**), run manually or nightly.
- **Migrations** run as their own step before new containers start, and must be backward-compatible with the previous release (expand → deploy → contract).
- **Rollback:** the deploy script records the previous image SHA. If `/ready` fails for 60 s, it re-deploys that SHA. Migrations aren't rolled back automatically, which is why they must be additive.
- **Zero downtime:** Compose restarts replicas one at a time with a health gate (`docker compose up -d --no-deps --wait api`), and nginx retries failed upstreams. Expect at most a sub-second blip, acceptable here; true blue/green comes with a bigger platform.
- **Repo hygiene:** branch protection (CI must pass), Dependabot, and a CI check that `requirements.txt` is UTF-8. It has regressed to UTF-16 twice.

---

## 12. Scaling and capacity

**The real bottleneck is the Gemini quota, not CPU.** At the default 15 requests/min, the system handles about 7 voice turns or 15 text answers per minute across all users, no matter how many workers run. More workers past that just make the queue drain at the same rate. That is why the queue, the shared budget and load shedding matter more than replica count.

| Stage | Users (rough) | Change |
|---|---|---|
| Now | ~100 | One API, sync AI calls (**exists**) |
| This plan | ~1,000 | Redis, queue, 2–3 API replicas, 2+ workers, paid Gemini tier |
| Next | ~10,000 | PgBouncer (transaction pooling), read replica for dashboards, Redis Sentinel, multiple hosts behind a managed load balancer |
| Later | 100,000+ | Partition `answers` by month, multi-provider LLM routing, managed queue |

**Connection budget:** Postgres connections = (api replicas × gunicorn workers + worker processes) × pool size. With 3 × 2 + 2 processes at pool size 5 + overflow 5 that is 80, near a free Supabase limit, so PgBouncer comes before replica count goes up.

**Proving it (phase 7):**

- Load test with k6 against the fake LLM: ramp to N concurrent interviews; record API p95, queue wait p95, socket delivery time and error rate.
- Run it at 1, 2 and 3 API replicas to show horizontal scaling.
- Results go in the README with the exact setup used, e.g. "300 concurrent simulated interviews on a 2-vCPU VM, API p95 = X ms".

**Observability:**

- Prometheus metrics: request latency histograms, queue depth and job age, task duration, LLM latency/errors/tokens, socket count.
- Grafana dashboard checked into the repo, Flower for live queue inspection.
- One request ID traced from nginx through the API into worker logs.

---

## 13. Implementation phases

Each phase is one PR, leaves the app working, and adds tests. The order follows the dependencies: Redis before the queue (it's the broker), the queue before the socket (events come from workers), the socket before voice (voice runs over it).

| # | Phase | Delivers | Done when |
|---|---|---|---|
| 0 ✅ | **Groundwork** (done) | `requirements.txt` back to UTF-8 + CI guard (`scripts/check_text_files.py`); provider interface in `services/llm_providers.py` with Gemini and fake implementations; `LLM_PROVIDER`, `REDIS_URL`, `ASYNC_EVALUATION` in `config.py`; gunicorn (`gunicorn.conf.py`) | Tests pass with `LLM_PROVIDER=fake`; nothing user-visible changes |
| 1 | **Docker + reverse proxy** | Edge nginx with upstream pool, rate-limit zones, socket upgrade, internal-only `/metrics`; Redis service; compose profiles; multi-stage backend image | `docker compose up --scale api=3` serves the app; edge returns 429 under a burst |
| 2 | **Distributed rate limiting** | Redis limiter (Lua) behind the existing interface; shared Gemini budget and quota breaker; dashboard cache; fail-open/closed policy | Limits hold across 3 replicas (test); Redis-down behaviour tested |
| 3 | **Background queue** | Celery app, `realtime`/`bulk` queues, async `evaluate_answer`, answer `status`, polling endpoint, retry endpoint, sweeper, prefetch; frontend "Evaluating…" state | Answer request returns in < 200 ms; killing a worker mid-job loses nothing |
| 4 | **Real-time channel** | Ticket auth, WebSocket endpoint, Redis pub/sub fan-out, `seq` + replay; frontend uses the socket with polling fallback | Feedback appears without polling; reconnect after killing a replica resumes correctly |
| 5 | **Voice interview** | Voice mode, turn state machine, interviewer-turn task, TTS provider (browser default, Gemini optional) with sentence streaming, barge-in, `turn_metrics`; voice UI | A full 5-question spoken interview works end to end; per-stage latency recorded |
| 6 | **CI/CD** | Compose smoke test in CI, security scans, GHCR images, SSH deploy with migrate step and health-gated rollback, Dependabot, branch protection | A merge to `main` deploys itself; a deliberately broken deploy rolls back |
| 7 | **Scale and prove** | Prometheus + Grafana + Flower, k6 load tests at 1/2/3 replicas, README numbers and diagram | Measured p50/p95 published |

Phases 0–2 are mostly backend plumbing with no visible change; 3–5 change how the product feels; 6–7 make it deployable and measurable.

---

## 14. Decisions needed

| Decision | Options | Recommendation |
|---|---|---|
| **Where the full stack runs** | (a) One VM running Docker Compose: Oracle Cloud Always Free ARM, AWS/GCP free credits, or a ~$5–6/month VPS. (b) Keep Render + Vercel + Supabase | **(a) for the full stack.** Render's free tier can't run your own nginx, Redis or background workers. Keep (b) running in sync mode as the always-on demo (Redis is optional, section 8) |
| **Voice providers** | Browser speech-to-text + browser TTS (free) vs Gemini TTS / server STT (natural voice, uses quota) | **Browser for both by default**, Gemini TTS behind a flag to switch on for demos |
| **Queue library** | Celery vs arq vs RQ | **Celery** (section 5) |
