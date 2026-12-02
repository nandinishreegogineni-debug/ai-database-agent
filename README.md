# AI DB Tuning Agent

An AI database agent for **PostgreSQL** that:

- turns plain-English questions into SQL with an LLM: **local Ollama** by default, with **Google Gemini** as automatic fallback (Claude, OpenAI and Hugging Face transformers also supported),
- runs the SQL through a **read-only** connection,
- analyses performance (`EXPLAIN (ANALYZE, BUFFERS)`, anti-pattern detection),
- tunes the query: it tests indexes with **HypoPG** what-ifs and keeps only rewrites it has **proven** equivalent and faster.

It has a web UI, a REST API and a CLI. A sample e-commerce database is included: 1M orders, 2.6M order lines, with problems planted on purpose.

> **Nothing is ever changed in your database.** The agent only *recommends* DDL, such as `CREATE INDEX CONCURRENTLY ...`, for a human DBA to review and apply.

---

## What it does

| Area | Capability |
|---|---|
| **English → SQL** | Schema linking: picks the relevant tables, adds FK neighbours, and shows sample values of categorical columns. The prompt forces sargable, index-friendly SQL. Self-correction: when the guard or PostgreSQL rejects the SQL, the error goes back to the LLM (up to 3 attempts). Follow-up questions use earlier ones as context. It asks for clarification when a question is ambiguous. |
| **Performance analysis** | `EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS)` is turned into metrics: time, buffers, cache-hit %, temp spill, JIT. Each plan node gets its own exclusive time and share of runtime. Findings include full scans that discard most rows, row misestimates (reported at the node that *introduces* them), sort/hash/hash-agg spills, nested-loop explosions, correlated SubPlans, heap fetches, lossy bitmaps, JIT overhead, slow planning and I/O-bound plans. The result is a grade from A to F. |
| **SQL anti-patterns** | Functions or casts on filtered columns (non-sargable), `NOT IN (subquery)`, `SELECT *`, correlated subqueries in SELECT, leading-wildcard `LIKE`, large `OFFSET`, `ORDER BY random()`, implicit joins, `DISTINCT` hiding join fan-out, `UNION` vs `UNION ALL`, OR across columns, HAVING without aggregates, huge IN lists. |
| **Index advisor** | Generates candidates from the parsed query: equality, range, IN, join, ORDER BY, GROUP BY, covering `INCLUDE` and expression indexes. Each candidate is created as a **hypothetical index** (HypoPG: no disk, no locks, invisible to others) and the query is re-planned. It keeps only indexes the planner actually uses that cut the cost by at least 20%, then greedily builds the best set using marginal gain. It reports estimated size, alternatives and rejected candidates with reasons. |
| **Query rewrites** | Rule-based: `EXTRACT(YEAR ...)`, `::date`, `date_trunc(...) = X` → half-open ranges, and `NOT IN` → `NOT EXISTS`. LLM-based: up to two rewrites with a diagnosis. **Every rewrite is proven:** the full result multiset must match the original (server-side fingerprint), and the rewrite must be faster on the median of N runs. Wrong rewrites are rejected and shown with the reason. |
| **Settings experiments** | When the plan spills or JIT dominates, it measures `work_mem` / `jit=off` with `SET LOCAL` inside a read-only transaction. |
| **Workload analysis** | `pg_stat_statements` top statements by total time, mean, calls, I/O or temp. Each one is analysed with `EXPLAIN (GENERIC_PLAN)` (PG16+), and index advice is **rolled up across the workload**, weighted by the time it would save. |
| **Health check** | Cache hit ratio, duplicate, prefix-redundant and unused indexes, unindexed foreign keys, dead tuples, table bloat estimate, stale statistics, seq-scan-heavy tables, long or idle-in-transaction sessions, lock blocking, connections, XID wraparound, temp files and configuration review. Ends with a score out of 100. |
| **DBA chat agent** | A tool-using LLM agent with read-only tools: `list_tables`, `describe_tables`, `run_sql`, `explain_sql` (with hypothetical indexes), `analyze_and_tune_sql`, plus `top_queries`, `analyze_workload` and `health_check` for DBAs. It grounds every answer in real plans and measurements. |
| **Security** | Three read-only layers (below), app login with roles, PII masking through **column lineage** (aliases and CTEs don't bypass it), a cost firewall, rate limits and a full audit log. |

## Read-only by design: three independent layers

1. **Database role** (`db/03_readonly_role.sql`): `ai_agent_ro` has only `SELECT`. There is no CREATE on schemas, no TEMP (temp tables are writable even in read-only transactions), no sequence access and no large-object functions. It also sets `default_transaction_read_only = on` plus statement and lock timeouts. At startup the agent **checks** its own privileges and refuses to run if it can write anything (`ENFORCE_READONLY_ROLE`).
2. **Transactions:** every statement runs in `BEGIN ... READ ONLY` with `SET LOCAL statement_timeout` and **always ends in ROLLBACK**.
3. **SQL firewall** (`agent/guard.py`): AST-based (sqlglot). It allows exactly one read query. It rejects DML/DDL/DCL anywhere in the tree (including data-modifying CTEs), `SELECT INTO` and `FOR UPDATE`. It blocks dangerous functions: `pg_sleep`, file access, `dblink`, advisory locks, `set_config`, `nextval`, `txid_current`, and `query_to_xml`, which would run arbitrary SQL. It also blocks catalog snooping and any table outside the allowed schemas.

On top of these: a **cost firewall** (queries above `MAX_PLAN_COST` estimated cost are analysed but not run), a row cap and PII masking.

The test suite attacks each layer separately. Raw connections with explicit `READ WRITE` transactions cannot write, and neither can calls to the DB layer that skip the firewall.

## Access control

Only registered users can use the agent. Users live in `config/users.json` (scrypt-hashed passwords).

| Role | Can |
|---|---|
| `analyst` | Ask in English, tune SQL, schema, own history, chat (data tools only) |
| `dba` | Everything, plus workload, health, DBA chat tools, all users' history, bypass the cost firewall |

`--pii` grants a user unmasked PII. Tokens are HMAC-signed and expire. Logins and requests are rate-limited, and every request is written to the audit log (`data/audit.sqlite`).

```bash
python cli.py adduser lead --role dba          # prompts for password (min 10 chars)
python cli.py adduser asha --role analyst
python cli.py disable asha
```

---

## Quick start A: Windows

**Follow [WINDOWS_SETUP.md](WINDOWS_SETUP.md).** You choose where PostgreSQL runs:
**WSL Ubuntu** (recommended: verified HypoPG index advice) or a **native Windows PostgreSQL** (heuristic index advice).
In short:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup_wsl.ps1            # or scripts\setup_windows_postgres.ps1
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1      # Python venv + packages
notepad .env                                                              # GEMINI_API_KEY, BOOTSTRAP_ADMIN_PASSWORD, APP_SECRET_KEY
.venv\Scripts\python cli.py check ; .venv\Scripts\python cli.py llm-check
start_agent.bat                                                           # opens http://localhost:8000
```

## Quick start B: Linux / macOS, local PostgreSQL 16+

```bash
# server prerequisites: shared_preload_libraries='pg_stat_statements' (restart) and HypoPG installed
#   Ubuntu: sudo apt install postgresql-16-hypopg    macOS: brew install hypopg
ADMIN_URL=postgresql://postgres:secret@localhost:5432 ./scripts/setup_local.sh

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # set DATABASE_URL (the ai_agent_ro DSN) and your LLM key
python cli.py check             # verifies the role is read-only and the extensions are present
python cli.py adduser lead --role dba
python cli.py serve --port 8000
```

## Choosing the LLM

The default setup is **Ollama (local) first, Gemini second**:

```ini
LLM_PROVIDER=ollama             # primary
LLM_FALLBACK_PROVIDER=gemini    # used automatically when Ollama is off, crashes or times out
OLLAMA_MODEL=auto               # best installed tool-capable model, or e.g. qwen3:8b
GEMINI_API_KEY=...              # https://aistudio.google.com/apikey
GEMINI_MODEL=gemini-3.8-flash
```

- **Per question:** the web UI has a model picker: *Auto* (Ollama, then Gemini), *Ollama* only, or *Gemini* only. The API takes `"llm": "auto" | "ollama" | "gemini"`.
- **Failover:** if Ollama fails, Gemini answers and Ollama is retried after 2 minutes. If Ollama wasn't running when the server started, it is picked up as soon as you start it.
- **Check:** `python cli.py llm-check` sends a tiny request to every configured model.

| `LLM_PROVIDER` | Settings | Notes |
|---|---|---|
| `ollama` (default) | `OLLAMA_BASE_URL` (default `http://localhost:11434`), `OLLAMA_MODEL`, `OLLAMA_NUM_CTX` (16384), `OLLAMA_THINK` | Uses Ollama's **native** `/api/chat`, so the context window is set per request. Ollama's default window is small and would otherwise silently cut off schema and plan text. Uses tool calling and JSON mode, strips `<think>` blocks, and tells you exactly which `ollama pull` to run. Tested against the Ollama 0.40.x API. Nothing leaves your machine. |
| `gemini` | `GEMINI_API_KEY`, `GEMINI_MODEL` (default `gemini-3.8-flash`), optional `LLM_REASONING_EFFORT` | Uses Gemini's OpenAI-compatible endpoint. Gemini 3+ attaches a `thought_signature` to tool calls that must be sent back, or the next call fails with 400. The agent preserves and replays these signatures. |
| `anthropic` | `ANTHROPIC_API_KEY`, `LLM_MODEL=claude-sonnet-5-5` | Strong SQL quality and tool use. |
| `openai` | `OPENAI_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL` for any OpenAI-compatible server (vLLM, LM Studio, Groq...) | Tool use supported. |
| `transformers` | `LLM_MODEL=Qwen/Qwen2.5-Coder-7B-Instruct` | Loads a Hugging Face model in-process. Needs `pip install transformers torch accelerate`. No tool use, so chat falls back to the English→SQL pipeline. |

Without any LLM the agent still works for **SQL tuning, workload and health**. With Ollama, the schema, plans and query results never leave your PC. Gemini receives the schema and plan text, and in chat a few PII-masked sample rows.

## Using it

**Web UI** tabs: Ask in English · Tune SQL · DBA Chat · Workload · Health · Schema · History.

**CLI**
```bash
python cli.py ask "Top 10 customers by total spend in 2025 with their country"
python cli.py tune --file slow_query.sql
python cli.py tune "SELECT ... " --json      # machine-readable
python cli.py workload --order-by mean --limit 10
python cli.py health
python cli.py chat                           # interactive DBA agent
```

**REST API** (send `Authorization: Bearer <token>` from `POST /api/login`):

| Method | Path | Body / query |
|---|---|---|
| POST | `/api/ask` | `{question, history?, execute?, tune?, force?}` |
| POST | `/api/tune` | `{sql, execute?, force?}` |
| POST | `/api/chat` | `{messages: [{role, content}]}` |
| GET | `/api/workload` | `?limit=10&order_by=total` |
| GET | `/api/health`, `/api/schema`, `/api/history?all=true`, `/api/me` | |

## What the sample database demonstrates

`db/01_schema.sql` builds `shop.*` with these planted problems:
- missing indexes on `orders.customer_id`, `orders.order_date`, `payments.order_id`, `reviews.product_id`, `customers.email` and `order_items.product_id`
- a duplicate index (`idx_orders_status_dup`) and a prefix-redundant one (`idx_products_brand`)
- about 60% bloat on `orders`, left by the seeding updates

Results measured during development, all on this database:

| Query | Agent result |
|---|---|
| order history by `customer_id` | HypoPG index `orders(customer_id)`: estimated cost 38,304 → 1,124 |
| login lookup by e-mail + orders | two indexes, cost 40,783 → 84 (−99.8%) |
| `NOT IN (SELECT ...)` anti-join | rewrite to `NOT EXISTS`: 9.4 ms → 0.25 ms (**38x**), identical results |
| `EXTRACT(YEAR ...) = 2025` revenue report | sargable rewrite 1.4–1.5x faster, which then unlocks a `(status, order_date)` index (−66% cost) |
| LLM rewrite that silently dropped a filter | **rejected**: "NOT equivalent: returns different rows" |
| workload (simulated app traffic) | `orders(customer_id)` ranked #1, worth about 20 s of recorded execution time |

## Connecting your own database

1. Run `db/03_readonly_role.sql` against it as the owner:
   `psql -d yourdb -v agent_password=... -v schema=yourschema -f db/03_readonly_role.sql`
   (repeat the GRANT part for each schema).
2. For the best results enable `pg_stat_statements` and install `hypopg` (`CREATE EXTENSION hypopg;`).
3. Set `DATABASE_URL` to the `ai_agent_ro` DSN and `DB_SCHEMAS=schema1,schema2`. If you can, point it at a **read replica**: EXPLAIN ANALYZE and the benchmarks really execute queries.
4. Tune `MAX_PLAN_COST`, `STATEMENT_TIMEOUT_MS`, `MAX_ROWS` and `PII_COLUMNS` for your environment.

## Tests

```bash
export DATABASE_URL=postgresql://ai_agent_ro:agent_ro_pw_change_me@localhost:5432/shopdb
python -m pytest -q          # 87 tests: firewall, DB-level write attacks, tuning engine, pipeline, chat agent,
                             # API auth, Ollama + Gemini providers (mock servers), fallback
```
The pipeline and chat tests use a scripted LLM, so they are deterministic and need no API key. On purpose, it returns a hallucinated column, a `DELETE`, a `DROP TABLE` tool call and a rewrite that changes the results. The agent must catch every one.

## Project layout

```
agent/
  config.py         settings (env / .env)
  db.py             read-only DB layer: READ ONLY tx, timeouts, EXPLAIN, HypoPG, benchmark, fingerprints
  guard.py          SQL firewall
  schema.py         introspection, schema linking, prompt rendering
  llm.py            Ollama (native) / Gemini / Anthropic / OpenAI-compatible / transformers + fallback router
  nl2sql.py         English -> SQL with self-correction
  plan_analyzer.py  EXPLAIN analysis + findings
  sql_linter.py     anti-pattern detection
  index_advisor.py  candidate generation + HypoPG verification
  rewriter.py       rule + LLM rewrites, equivalence + speed verification, settings experiments
  workload.py       pg_stat_statements analysis
  health.py         health checks
  masking.py        PII masking via lineage
  auth.py, audit.py users, roles, tokens, rate limits, audit log
  core.py           orchestrator + tool-using chat agent
app/server.py, app/static/index.html   REST API + web UI
cli.py                                  command line
db/                                     schema, seed, read-only role
scripts/                                setup (WSL / Windows / Linux), Windows install + start, workload simulator
WINDOWS_SETUP.md                        step-by-step Windows guide (native or WSL PostgreSQL)
start_agent.bat                         double-click launcher (Windows)
tests/                                  pytest suite
```

## Notes and limits

- PostgreSQL only (≥ 13; generic plans for workload analysis need ≥ 16). Tested on 16.
- EXPLAIN ANALYZE and the benchmarks execute the query, read-only and with timeouts. Use a replica for busy production systems.
- HypoPG costs are planner estimates. Measure after creating an index, and remember that every index adds write overhead.
- Result fingerprints compare data values. A rewrite that returns the same rows in a different column order counts as "not equivalent" (a conservative choice).
