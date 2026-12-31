# Mimir — Personal Knowledge Base MCP Server

Mimir is a local [MCP](https://modelcontextprotocol.io/) server that gives AI assistants semantic access to your personal notes. It indexes Markdown files, stores embeddings locally with sqlite-vec + SQLite FTS5 (no external vector DB), and exposes a clean set of tools for searching, reading, and writing notes.

Designed to work alongside [Obsidian](https://obsidian.md/) vaults, but works with any directory of Markdown files.

## How it works

```
AI assistant (Claude Code, etc.)
        │  MCP (Streamable HTTP)
        ▼
  Mimir server (FastMCP + uvicorn)
        │
        ├── sqlite-vec+FTS5  — local vector index (fastembed ONNX, no CUDA)
        ├── watchdog         — live reindex on file changes
        └── Markdown files   — YAML frontmatter, tags, categories
```

**Two-directory model:**

| Directory | Role |
|-----------|------|
| `INDEX_DIR` | Read-only. Full vault — all notes are searchable. |
| `WRITE_DIR` | Read-write. AI can only create/edit/delete notes here. |

This lets you point Mimir at your entire Obsidian vault while restricting AI writes to a dedicated subdirectory.

## Requirements

- [uv](https://docs.astral.sh/uv/) — Python package manager (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- `git` — used for installation, `upgrade.sh` and the update check
- `curl` — used by `mimir.sh` for health checks

Python and all Python dependencies are managed automatically by `uv` — nothing else to install. `upgrade.sh` checks these prerequisites first and stops with install hints when one is missing (`systemctl --user` is optional — only needed for autostart).

## Installation

```bash
# Clone the repo and run the installer
git clone https://github.com/seesa-cz/mimir-mcp ~/.mimir
bash ~/.mimir/upgrade.sh
```

On a fresh clone (no config yet), `upgrade.sh` checks prerequisites, asks for `index_dir`, `write_dir` (default `<index_dir>/mimir-kb`) and `port` (default `65501`), writes `~/.config/mimir/config.yaml`, installs dependencies, creates the default categories in `write_dir` and starts the server. Run it again later to upgrade.

Manual alternative:

```bash
mkdir -p ~/.config/mimir
cat > ~/.config/mimir/config.yaml <<EOF
# read-only: your full vault
index_dir: ~/obsidian
# read-write: AI writes only here
write_dir: ~/obsidian/mimir-kb
port: 65501
EOF
bash ~/.mimir/mimir.sh --start
```

`write_dir` must exist before the start. A `#` after a space starts a comment; quote a value that contains one.

On first start, `mimir.sh --start` downloads and caches the `paraphrase-multilingual-MiniLM-L12-v2` ONNX embedding model (~120 MB) — this may take a few minutes. Run it manually at least once before relying on autostart. Subsequent starts take ~20 seconds (model already cached).

Check the server is running:

```bash
curl http://127.0.0.1:65501/health
# {"status":"ok","pid":12345,"ip_add":"127.0.0.1","port":65501,"notes":42,"chunks":58,"idle_seconds":5,"idle_timeout":0,"version":"v1.3.0","latest_version":"v1.3.0","update_available":false,"update_check":"ok"}
```

## Update check

The server compares its running version with the newest `vX.Y.Z` tag on GitHub at start and then every `upgrade_check_interval_minutes`. While a newer version exists, `search_notes` results start with one line telling the agent to inform the user, and `mimir.sh --status`, `--start`, `--restart` and `--reindex` report it. Nothing is upgraded automatically; run `upgrade.sh` yourself. Set `upgrade_check: false` on machines without internet access.

The running version comes from the git tag of the installation, so an installation without git or tags reports `unknown` and never claims an update.

## Client Configuration (MCP Clients)

### Claude Code

```bash
claude mcp add --transport http --scope user mimir-kb http://127.0.0.1:65501/mcp
```

This writes the server entry to `~/.claude.json`. Use the same server name (`mimir-kb`) across all clients — the name becomes the tool prefix (`mcp__mimir-kb__search_notes`), and mixing names makes past sessions hard to search. After this, Mimir's tools are available in every Claude Code session.

### Remote access

By default the server listens only on `127.0.0.1`. To reach it from other machines, generate a token with `openssl rand -hex 32`, add both options to `~/.config/mimir/config.yaml` and restart the server:

```yaml
bind_host: 0.0.0.0
auth_token: <token>
```

Keep the file private (`chmod 600 ~/.config/mimir/config.yaml`). The server refuses to start on a non-loopback address without a token, and every request except `/health` needs it — also from the same machine:

```bash
claude mcp add --transport http --scope user mimir-kb http://<server>:65501/mcp --header "Authorization: Bearer <token>"
```

The server speaks plain HTTP, so the token and the notes travel unencrypted. Outside a trusted network, put a TLS reverse proxy or a VPN in front of it.

## Autostart with systemd (Linux / WSL2)

Create `~/.config/systemd/user/mimir.service`:

```ini
[Unit]
Description=Mimir MCP Server
After=network.target

[Service]
Type=forking
TimeoutStartSec=infinity
Environment=PATH=/home/YOUR_USER/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/home/YOUR_USER/.mimir/mimir.sh --start
ExecStop=/home/YOUR_USER/.mimir/mimir.sh --stop
PIDFile=/home/YOUR_USER/.mimir/server.pid

[Install]
WantedBy=default.target
```

Enable and start:

```bash
systemctl --user daemon-reload
systemctl --user enable --now mimir.service
```

> `TimeoutStartSec=infinity`: on first start `mimir.sh --start` downloads the embedding model, which has no fixed duration, so a systemd timeout could kill the download. It then waits up to 30 s for the HTTP server. Under systemd it does not wait for indexing, which continues in the background.

Control a server started by this unit with `systemctl --user stop|restart mimir.service`: `mimir.sh --stop` and `--restart` do not go through systemd, and a server started by `mimir.sh --restart` runs outside the unit.

## mimir.sh reference

```bash
mimir.sh              # show help + status (default)
mimir.sh --help       # show usage
mimir.sh --status     # "running: PID=XXXX" + version / available update, or "not running"
mimir.sh --start      # start server (idempotent); fails if the port is taken; reports an available update
mimir.sh --stop       # stop server
mimir.sh --restart    # stop + start
mimir.sh --reindex    # clear index DB and restart through mimir.service when enabled (full reindex, embedding cache kept); keeps the index if the port is taken
mimir.sh --config     # show resolved config with source per variable; the auth token value is hidden

upgrade.sh --init     # scaffold write_dir with default categories
upgrade.sh            # install/upgrade: prerequisite check → fresh: git pull → config prompt → uv sync → default categories → --start; existing: stop → git pull → uv self update → uv sync → --reindex (through mimir.service when enabled)
```

> **Embedding cache:** embeddings are cached in `chroma_dir/embed_cache.db`, keyed by model and a hash of the chunk text. A full reindex re-encodes only chunks whose text is not in the cache, so `--reindex` / `upgrade.sh` take seconds instead of minutes once the cache is warm (the first run after installing, or after a model change, still encodes everything). Edited notes re-encode only their changed sections. Entries unused for 30 days are pruned after each sync. Delete `embed_cache.db` to force re-encoding everything.

## Configuration

Configuration is resolved in layers (later overrides earlier):

1. `~/.config/mimir/config.yaml` — user config (base)
2. `<app_dir>/config.yaml` — app defaults
3. `MIMIR_*` environment variables — highest priority

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `index_dir` | **yes** | — | Read-only vault path |
| `write_dir` | **yes** | — | Read-write path for AI notes |
| `port` | **yes** | — | HTTP port |
| `chroma_dir` | no | `<app_dir>/.chroma` | Vector index location (sqlite-vec + FTS5 in `metadata.db`, embedding cache in `embed_cache.db`) |
| `model` | no | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | fastembed ONNX embedding model |
| `idle_timeout_minutes` | no | `0` | Auto-shutdown after N minutes idle (0 = never) |
| `sync_interval_minutes` | no | `5` | Periodic re-sync interval (0 = disable) |
| `log_level` | no | `warning` | `warning` / `info` / `debug` |
| `log_file` | no | `<app_dir>/server.log` | Log file path |
| `max_log_mb` | no | `5` | Rotate log at N MB (0 = never) |
| `max_log_files` | no | `5` | Number of rotated backups |
| `fastembed_cache_path` | no | `~/.cache/fastembed` | ONNX model cache dir (persistent across reinstalls) |
| `usage_log_file` | no | `<app_dir>/usage.jsonl` | JSONL log of MCP tool calls, for usage analysis. `{host}` = hostname, `{month}` = `YYYY-MM` (monthly files, no rotation or deletion); e.g. `~/Sync/mimir-usage/usage-{host}-{month}.jsonl` for several machines |
| `usage_log_detail` | no | `summary` | `full` also writes full arguments and responses to `<usage_log_file stem>.payloads.jsonl`, linked by `req` |
| `upgrade_check` | no | `true` | Compare the running version with GitHub (`false` = off) |
| `upgrade_check_interval_minutes` | no | `360` | Update check interval (0 = only at server start) |
| `auth_token` | no | `""` | Bearer token; empty = no auth (local only) |
| `bind_host` | no | `127.0.0.1` | Listen address; `0.0.0.0` for all interfaces (see [Remote access](#remote-access)) — requires `auth_token` to be set; `/health`, including the version, stays readable without the token |

> **Model note:** `model` must be a [fastembed](https://qdrant.github.io/fastembed/)-compatible ONNX embedding model — not a generative LLM. See `config.yaml.template` for alternatives (e.g. `BAAI/bge-small-en-v1.5` for English-only, faster). After changing the model, restart the server or run `mimir.sh --reindex`: `mimir.sh` detects the change, clears `chroma_dir` and rebuilds the index, because embeddings from different models are incompatible.

## MCP Tools

| Tool | Description |
|------|-------------|
| `search_notes(query?, k?, tags?, category?, mode?)` | Semantic + keyword search across INDEX_DIR; without `query` lists notes by `tags` / `category` |
| `read_note(path, offset?, limit?)` | Note content including frontmatter; `offset`/`limit` page by lines (`offset<0` = from the end) |
| `add_note(path, tags, author, content)` | Create a new note in WRITE_DIR |
| `edit_note(path, content, tags?, force?)` | Replace note body; frontmatter at the start of `content` is dropped. `TASK`, `PROGRESS` and `DECISIONS` of a project need `force=True` |
| `patch_note(path, old, new, replace_all?)` | Partial edit via substring replace |
| `delete_note(path)` | Remove note from disk and index |
| `move_note(path, new_path)` | Move or rename a note within WRITE_DIR; an existing target is refused |
| `add_category(category, usage)` | Create a new category directory |
| `edit_category(category, usage)` | Update the usage guidance; other `.mimir.yaml` keys are preserved |
| `move_category(category, new_category)` | Rename or move a category |
| `delete_category(category, force?)` | Delete a category; `force` deletes the whole directory with its notes and any other files |
| `list_tags()` | All tags sorted by frequency |
| `get_schema()` | Category tree from `.mimir.yaml` files |
| `reindex()` | Re-index notes changed since the last sync (for a full rebuild use `mimir.sh --reindex`) |
| `dev_status(project)` | Overview at the start of a session: mismatches, `STATUS`, open tasks, decisions with `offset`/`limit` for `read_note`, last 5 progress rows (read only) |
| `dev_task(project, id?, description?, ac?, state?, reason?, decision?)` | Without `id` add a task (returns `T<n>`), with `id` change its state |
| `dev_log(project, tasks, summary, implementation)` | Append a progress row under today's date |
| `dev_decision(project, title?, context?, decision?, rejected?, consequences?, tasks?, status?, id?)` | Without `id` record a design decision (returns `D<n>`), with `id` change its status |

### Project dev history

`dev_*` tools keep per-project development history outside the code repository, in
`WRITE_DIR/projects/<slug>/dev/` (`<slug>` = lowercase project directory name):

| Note | Content | Written by |
|------|---------|------------|
| `STATUS.md` | Current state snapshot | `edit_note` (overwrite) |
| `TASK.md` | `- [STATE] T<n> Description` in two sections: `## Open` by ID, `## Archive` by closing, newest last | `dev_task` |
| `PROGRESS.md` | `## YYYY-MM-DD` + table `Task / Summary / Implementation` | `dev_log` |
| `DECISIONS.md` | `## D<n> — date — title  [accepted\|rejected\|superseded by D<n>]` + Context / Decision / Rejected / Consequences / Tasks | `dev_decision` |

Task states — `dev_task` accepts the character or an alias, the file always holds the character:

| State | Aliases | Needs |
|-------|---------|-------|
| `[ ]` | `todo` | – |
| `[~]` | `in_progress`, `in-progress`, `wip` | – |
| `[!]` | `blocked` | `reason` |
| `[x]` | `done`, `completed` | – |
| `[-]` | `cancelled`, `canceled` | `reason` or `decision` |

- **New project:** only a new task or a new decision starts one (directory, `.mimir.yaml` with
  `search_weight: 0.5`, all four notes) and the reply says so. Any other call on an unknown project is an
  error listing similar slugs. Notes missing in an existing project are added by the next successful write.
- **All or nothing:** a refused call (`Error: …`) changes no file. Unknown parameters, parameters without
  meaning in the given mode and links to a missing `T<n>` / `D<n>` are errors.
- **Lenient input:** `12`, `"12"` and `"t12"` mean `T12`; `ac` and `rejected` may be text with one item per
  line, `tasks` text separated by lines, commas, semicolons or spaces.
- **`TASK.md` sections:** a file without sections is split on the next `dev_task` write; tasks ticked by hand
  are filed too. Content that is not a task moves above `## Open`.
- **Protection:** `edit_note` refuses `TASK`, `PROGRESS` and `DECISIONS` without `force=True` and then reports
  lost and duplicate IDs; small corrections go through `patch_note`. `add_note` cannot create the four notes.
  `STATUS.md` is rewritten with plain `edit_note`, which warns when it is long or its `_Updated:` is not today.

IDs are allocated as max + 1; two machines adding a task to the same project at the same moment (vault synced
by a file-sync service) can produce a duplicate ID — `dev_task`, `dev_log` and `dev_decision` then refuse the
affected note until it is fixed by hand (`dev_status` still works and reports it).

## Category system

Categories are filesystem-driven. A directory is a valid category if it contains a `.mimir.yaml` file with a `usage` field:

```yaml
usage: "A specific problem encountered and its concrete resolution. Bug fixes, troubleshooting guides, non-obvious procedures. Framing: 'I had problem X, here is how I solved it'."
```

`upgrade.sh --init` scaffolds `write_dir` with three default categories (`projects`, `reference`, `solutions`). It skips directories that already have a `.mimir.yaml`. Add more with `add_category(category, usage)` as your needs grow.

Hierarchy is unlimited: `solutions`, `solutions/gis`, `solutions/gis/prague`. `search_notes(category="solutions")` matches `solutions` and all sub-categories. An unknown category name is an error, not a silently ignored filter.

### Search weight

A category may optionally set `search_weight` to demote or boost its notes in ranking:

```yaml
usage: "Raw session transcripts — high noise, low signal."
search_weight: 0.5    # 1.0 = neutral (default), <1 demote, >1 boost
```

Demoted notes stay fully indexed and searchable — they simply lose to better matches, and still surface when nothing better exists. Use this for bulky low-signal corpora that would otherwise crowd out curated notes. Sub-categories inherit the value unless they set their own.

The weight multiplies the fused RRF score, so it bites harder than the number suggests: RRF scores decay slowly with rank, and `0.5` was enough to cut session-log hits in a sample of 12 queries from 57 % of top-5 results to 12 %. Start near `0.5` and tune from there; only `mode="hybrid"` (the default) applies weights.

## Obsidian vault layout

```
~/obsidian/                    ← INDEX_DIR
  personal-notes/              ← indexed, AI can read
  mimir-kb/                    ← WRITE_DIR (AI writes here)
    knowledge/.mimir.yaml
    projects/.mimir.yaml
    session-logs/.mimir.yaml
```

Hidden directories (`.obsidian`, `.trash`, `.git`) are skipped. Notes without frontmatter are indexed gracefully — the title comes from the first `# ` heading or else the filename, tags default to empty.

## What gets downloaded automatically

On the first `upgrade.sh` or `mimir.sh --start`, `uv` installs all Python dependencies into an isolated virtualenv (FastMCP, fastembed, sqlite-vec, uvicorn, watchdog, …). Then fastembed downloads the ONNX embedding model (~120 MB) from HuggingFace and caches it in `fastembed_cache_path` (default `~/.cache/fastembed`, persists across reinstalls). This happens once — subsequent starts skip both steps.
