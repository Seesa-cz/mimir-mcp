# Mimir — Codebase

## Repository Structure

```
mimir-mcp/                           ← git repo root (APP_DIR)
  mimir.sh                           ← server launcher (start/stop/restart/reindex/config)
  upgrade.sh                         ← install/upgrade (+ --init category scaffold): prereq check → fresh install, or stop → git pull → uv self update → uv sync → --reindex
  config.yaml.template               ← full variable reference with comments (in git)
  pyproject.toml                     ← project metadata (name: mimir, hatch-vcs versioning)
  uv.lock
  README.md                          ← user documentation: install, config, tools
  CODEBASE.md                        ← this file
  tests/                             ← pytest: devlog format, tools on a temp vault, usage log, version check, config.yaml parsing, HTTP access checks
  src/
    mimir_config.sh                  ← shared bash library: 3-layer config resolution
    mimir/                           ← Python package
      __init__.py
      config.py                      ← Config dataclass, maps MIMIR_* env vars
      store.py                       ← sqlite-vec + FTS5 BM25, hybrid RRF, category weights
      indexer.py                     ← file sync, frontmatter parsing, chunking, NotesWatcher
      tools.py                       ← all @mcp.tool() definitions
      usage.py                       ← usage log: TrackedFastMCP.call_tool record per call, refusal of unknown dev_* parameters, status classification, payload file
      devlog.py                      ← dev history format: parse/render TASK, PROGRESS, DECISIONS
      server.py                      ← FastMCP, uvicorn, /health, Bearer auth middleware
      version_check.py               ← running version vs newest GitHub tag; periodic daemon, in-memory result
  .chroma/                           ← vector index data dir (default, gitignored)
    metadata.db                      ← SQLite metadata + sqlite-vec `vec0` embeddings + FTS5 keyword index (WAL mode)
    embed_cache.db                   ← embedding cache keyed by (model|version, sha256(embed_text)); survives --reindex, delete to purge
    mimir.meta.yaml                  ← active model name; managed by mimir.sh
  server.log                         ← server log (default, gitignored)
  server.pid                         ← runtime PID (gitignored)
  usage.jsonl                        ← per-tool-call usage log, JSONL v2 (default, gitignored)
  usage.payloads.jsonl               ← full args + responses, only with usage_log_detail=full (gitignored)

~/.mimir/                            ← production deploy (git clone of same repo)
~/.config/mimir/config.yaml          ← user config (index_dir, write_dir, port, …)
```

## Entry Points

```bash
mimir.sh              # help + status (default)
mimir.sh --help       # usage
mimir.sh --status     # "running: PID=XXXX" + version / available update, or "not running"
mimir.sh --start      # start server (idempotent); fails if the port is taken; waits for /health, on full reindex also for the sync (not under systemd); reports an available update
mimir.sh --stop       # stop server (waits up to 10s for clean exit)
mimir.sh --restart    # stop + start
mimir.sh --reindex    # clear vector DB + restart through mimir.service when enabled (forces full reindex); keeps the index if the port is taken
mimir.sh --config     # show resolved config with source per variable; auth token value hidden

upgrade.sh --init     # scaffold write_dir with default categories (.mimir.yaml files), asks first
upgrade.sh            # prereq check (bash 4+, git, uv, curl; systemctl optional); fresh: git pull --ff-only → config prompt → uv sync → default categories → mimir.sh --start; existing: mimir.sh --stop → git pull --ff-only → uv self update → uv sync → mimir.sh --reindex (through mimir.service when enabled)
```

## Module Responsibilities

| Module | Responsibility |
|---|---|
| `src/mimir_config.sh` | 3-layer config resolver (user < app_dir < env) with a flat `key: value` parser (quotes, comments after a value); sourced by mimir.sh and upgrade.sh. |
| `mimir.sh` | Process lifecycle, occupied-port checks, `mimir.service` detection for `--reindex`, version and update output from `/health`, log rotation, model meta check, model pre-download. |
| `upgrade.sh` | Install/upgrade script: checks prerequisites; on a fresh clone writes `~/.config/mimir/config.yaml` interactively, creates the default categories and runs `mimir.sh --start`; `--init` only creates the categories; otherwise stops server, pulls git, updates uv, syncs deps, triggers full reindex (through `mimir.service` when enabled). |
| `src/mimir/config.py` | Maps `MIMIR_*` env vars to typed `Config` dataclass. |
| `src/mimir/store.py` | sqlite-vec+FTS5+sqlite3 vector store; dense cosine search (vec0 virtual table), BM25 keyword search (FTS5 `entries_fts`), hybrid RRF fusion with optional per-category `search_weight` applied to the fused score. `KNN_MAX` (4096) caps every knn `k`. Thread-safe via `RLock`. Embedding cache (`encode_cached`, `cache_get`/`cache_put`/`cache_prune`) in separate `embed_cache.db` with its own lock — unchanged chunk text is never re-encoded; bump `_CACHE_VERSION` when vectors for the same model change. |
| `src/mimir/indexer.py` | File scanning, frontmatter parsing, per-section chunking, full/incremental sync, `NotesWatcher` (watchdog). Title: frontmatter `problem` / `title`, else first `# ` heading, else filename. Category: path relative to `write_dir`; outside it frontmatter `category`, else the top-level directory. `scan_schema()` reads `usage` + `search_weight` from `.mimir.yaml`; weight is inherited by sub-categories. |
| `src/mimir/tools.py` | All `@mcp.tool()` definitions; search deduplicates results by file and prefixes results with one-line notices (available update, indexing in progress). Tools add call-specific usage fields with `usage.note()` (`search_notes`: `hits` with path/category/relevance/chunk, `results_n`, `top_relevance`, `notices`, `cold`). Dev history: `_dev_open` (slug, existence), `_dev_body` (read), `_dev_save` (write + missing notes, only after validation), `_dev_note` (is a path one of the four notes), all writes under one `_dev_lock` shared with `edit_note` / `patch_note`. |
| `src/mimir/devlog.py` | Pure functions (no I/O) for the dev history format in `projects/<slug>/dev/`: input normalization (slug, IDs, lists, states), note skeletons, task parse/add/state change and the `## Open` / `## Archive` layout (`split_tasks`, `layout_tasks`), progress rows under date headings, decision add/status, tolerant readers for `dev_status` (`mismatches`, `decision_ranges`, `progress_rows`). Ignores lines inside code fences; raises `DevlogError` on invalid input or duplicate IDs. |
| `src/mimir/usage.py` | `TrackedFastMCP.call_tool` writes one v2 record per tool call to the `mimir.usage` logger — also for argument validation errors and unknown tools: `req` (unique), `host`, `server` version, `session` (`mcp-session-id`), `client` (clientInfo), `args` (strings >300 chars truncated, length in `args_len`), `status` (`classify()` maps returned text: ok/empty/not_found/ambiguous/denied/conflict/busy/invalid_args/error, plus unknown_tool), `resp_chars`, `duration_ms`, `result_summary` (150 chars, omitted when `hits` present), fields from `note()`. A `dev_*` call with undeclared parameters is refused before the tool runs (FastMCP would drop them). `setup()` expands `{host}`; `{month}` selects `MonthlyFileHandler` (new file per month, nothing deleted), otherwise `RotatingFileHandler`. `usage_log_detail=full` adds `mimir.usage.payloads` → `<stem>.payloads.jsonl`. |
| `src/mimir/server.py` | FastMCP (`usage.TrackedFastMCP`) + uvicorn wiring, `/health` endpoint, `build_app()` = the served app with Host header check (loopback mode only) and optional Bearer auth middleware (`/health` exempt), startup and periodic sync, file watcher, version-check and idle-shutdown daemons. Refuses to start on a `bind_host` other than `127.0.0.1` without `auth_token`. |
| `src/mimir/version_check.py` | Reads the running version once at start (`git describe`), compares it with the newest `vX.Y.Z` tag on GitHub over HTTPS at start and every interval; keeps the result in memory for `status()` (`/health`) and `update_notice()` (`search_notes` prefix). A failed check keeps the last known result. |

## API / Interface

| Tool | Signature |
|---|---|
| `search_notes` | `(query="", k=5, tags=None, category=None, mode="hybrid")` — unknown `category` is an error, not an ignored filter |
| `read_note` | `(path: str, offset: int = 0, limit: int \| None = None)` — lines; `offset<0` counts from the end; paginated output starts with `[lines X–Y of N]` |
| `add_note` | `(path: str, tags: list[str], author: str, content: str)` |
| `edit_note` | `(path: str, content: str, tags: list[str] \| None = None, force: bool = False)` — frontmatter at the start of `content` is dropped; `force` only for `TASK` / `PROGRESS` / `DECISIONS` in `projects/<slug>/dev/` |
| `patch_note` | `(path: str, old: str, new: str, replace_all: bool = False)` |
| `delete_note` | `(path: str)` |
| `move_note` | `(path: str, new_path: str)` — existing target refused |
| `add_category` | `(category: str, usage: str)` |
| `edit_category` | `(category: str, usage: str)` — update `usage`, preserving other `.mimir.yaml` keys |
| `move_category` | `(category: str, new_category: str)` |
| `delete_category` | `(category: str, force: bool = False)` |
| `list_tags` | `()` |
| `get_schema` | `()` — category tree from `.mimir.yaml` files, scanned on every call (`search_notes` uses a copy cached for 30 s) |
| `reindex` | `()` — incremental sync: files whose mtime changed, removal of deleted ones |
| `dev_status` | `(project)` — read only; mismatches, `STATUS`, open tasks, decisions with `offset`/`limit`, last 5 `PROGRESS` rows |
| `dev_task` | `(project, id=None, description=None, ac=None, state=None, reason=None, decision=None)` — no `id` adds `T<n>` (`state` todo / in_progress); with `id` sets `state` (`' ' ~ ! x -` or alias), `ac` only when the task has none |
| `dev_log` | `(project, tasks: list \| str \| int, summary, implementation)` — row under today's `## YYYY-MM-DD`; tasks must exist |
| `dev_decision` | `(project, title=None, context=None, decision=None, rejected=None, consequences=None, tasks=None, status=None, id=None)` — no `id` adds `D<n>` (`status` accepted by default); with `id` only sets `status` (required) |

```
GET /health  →  {"status":"ok"|"indexing","pid":N,"ip_add":str,"port":N,"notes":N,"chunks":N,"idle_seconds":N,"idle_timeout":N,"version":str,"latest_version":str|null,"update_available":bool,"update_check":"disabled"|"pending"|"ok"|"failed"}
```

`status` reflects `indexer.is_indexing()` — "indexing" while startup sync, periodic sync, or file-watcher reindex is in flight (counter-based, tracked via `@_tracks_indexing` on `_sync()` and `index_file()`). `notes` is the distinct source-file count (`store.count_files()`); `chunks` is the raw indexed-row count (`store.count()`) — long notes are split into several chunks, so `chunks` >= `notes`. `version` is the tag read at server start or `"unknown"`; `latest_version` is the newest known GitHub tag; `update_available` is true only when both are known and GitHub is newer; `update_check` is the state of the last check, and `"failed"` keeps the last known `latest_version`.

## Configuration Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `MIMIR_INDEX_DIR` | yes | — | Read-only vault path. |
| `MIMIR_WRITE_DIR` | yes | — | Read-write path for AI notes. |
| `MIMIR_PORT` | yes | — | HTTP port. |
| `MIMIR_CHROMA_DIR` | no | `<app_dir>/.chroma` | Vector index location. |
| `MIMIR_MODEL` | no | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | fastembed ONNX model. |
| `MIMIR_IDLE_TIMEOUT` | no | `0` | Auto-shutdown after N minutes idle (0 = never). |
| `MIMIR_SYNC_INTERVAL` | no | `5` | Periodic re-sync interval in minutes (0 = disable). |
| `MIMIR_LOG_LEVEL` | no | `warning` | `warning` / `info` / `debug`. |
| `MIMIR_LOG_FILE` | no | `<app_dir>/server.log` | Log file path. |
| `MIMIR_MAX_LOG_MB` | no | `5` | Rotate log at N MB (0 = never). |
| `MIMIR_MAX_LOG_FILES` | no | `5` | Rotated backup count. |
| `MIMIR_USAGE_LOG_FILE` | no | `<app_dir>/usage.jsonl` | JSONL log of MCP tool calls; `{host}` = hostname, `{month}` = `YYYY-MM` (monthly files, no rotation); without `{month}` rotated via `MIMIR_MAX_LOG_MB`/`MIMIR_MAX_LOG_FILES`. |
| `MIMIR_USAGE_LOG_DETAIL` | no | `summary` | `full` = also write full args + responses to `<stem>.payloads.jsonl`. |
| `MIMIR_AUTH_TOKEN` | no | `""` | Bearer token; empty = no auth (local only). |
| `MIMIR_BIND_HOST` | no | `127.0.0.1` | Listen address; `0.0.0.0` for all interfaces, requires `MIMIR_AUTH_TOKEN`. |
| `MIMIR_UPGRADE_CHECK` | no | `true` | Compare the running version with GitHub (`false` = off). |
| `MIMIR_UPGRADE_CHECK_INTERVAL` | no | `360` | Update check interval in minutes (0 = only at server start). |
| `MIMIR_FASTEMBED_CACHE` | no | `~/.cache/fastembed` | ONNX model cache dir; exported as `FASTEMBED_CACHE_PATH` (bash-only, not in config.py). |
| `MIMIR_PID_FILE` | no | `<app_dir>/server.pid` | PID file; environment variable only, no `config.yaml` key. |

## How to Add X

### New MCP tool

1. Add a `@mcp.tool()` function inside `register_tools()` in `src/mimir/tools.py` — tools are closures over the `cfg`, `store` and `touch_fn` parameters, there is no module-level accessor.
2. Call `touch_fn()` first (resets the idle-shutdown timer).
3. For write operations on an existing note: resolve the path via `_resolve_write(path, cfg.index_dir, cfg.write_dir)`; it returns `None` for anything outside `write_dir` and for a missing file. For a new file use `_resolve_within(path, cfg.index_dir, cfg.write_dir)`, which does not check existence.
4. Usage logging is automatic (`usage.TrackedFastMCP`). Call `usage.note(field=...)` for data the return text doesn't capture; return failures as text with a prefix matched by `usage._STATUS_PATTERNS` (add a pattern + a `tests/test_usage.py` case for a new message).
5. `dev_*` tools: describe every parameter with `Annotated[..., Field(description=...)]` (enforced by a test); undeclared parameters are refused automatically by the `dev_` name prefix.

### Change the dev history format

1. Change parse/render functions and regexes in `src/mimir/devlog.py`.
2. Keep `tools.py` wrappers thin — under `_dev_lock` they open, validate through `devlog`, and call `_dev_save` last.
3. Update `tests/test_devlog.py`, run `uv run pytest`.
4. Existing notes in the vault are not migrated in bulk; `TASK.md` gets its sections on the next `dev_task` write.

### Run tests

`uv run pytest` — tool tests use a temp vault and stub `index_file`; never point tests at the production vault.

### New config variable

1. Add field to `Config` dataclass in `src/mimir/config.py` (no default) and to the `Config(...)` call in `tests/test_tools.py`.
2. Map `MIMIR_<VAR>` env var in `config.py:load()`.
3. Add bash parsing in `src/mimir_config.sh`: `_load_yaml` case + env snapshot + derived default.
4. Add it to `cmd_config` in `mimir.sh`; hide the value if it is a secret.
5. Document in `config.yaml.template`, `README.md` and `CODEBASE.md`.

### New category

Use the `add_category(category, usage)` MCP tool, or manually:

```bash
mkdir ~/obsidian/mimir-kb/<name>
cat > ~/obsidian/mimir-kb/<name>/.mimir.yaml <<EOF
usage: "What goes in this category."
EOF
```

`usage` and optional `search_weight` (float, default 1.0 — `<1` demotes, `>1` boosts, inherited by sub-categories) are the fields read; display name is derived from the directory name. Use `edit_category(category, usage)` to update it later. Or use `upgrade.sh --init` to scaffold the three default categories (`projects`, `reference`, `solutions`) at once (idempotent).

### Change embedding model

1. Set `model: <new-model>` in `~/.config/mimir/config.yaml`.
2. Run `mimir.sh --reindex` — detects model change via `mimir.meta.yaml`, clears DB, rebuilds.
