"""MCP tool definitions for Mimir knowledge base."""

from __future__ import annotations
import contextlib
import logging
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated
import frontmatter
import yaml
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .config import Config
from .store import VectorStore, KNN_MAX
from .indexer import index_file, scan_schema, flatten_schema, file_id, is_indexing
from . import devlog, usage, version_check

logger = logging.getLogger(__name__)

# Shared dev_* parameter types — module level, FastMCP resolves the annotations from here.
_Project = Annotated[str, Field(description="Project slug = lowercase project directory name, e.g. 'mimir-mcp'")]
_TaskIds = list[str | int] | str | int

_N_FETCH_FLOOR = 200    # min candidates per search — demotion needs alternatives to promote


def _collect_weights(schema: dict) -> dict[str, float]:
    """Flatten a category tree into {category: search_weight}, skipping neutral 1.0."""
    out: dict[str, float] = {}
    for key, info in schema.items():
        w = info.get("search_weight", 1.0)
        if w != 1.0:
            out[key] = w
        out.update(_collect_weights(info.get("subcategories", {})))
    return out


_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def _strip_frontmatter(content: str) -> tuple[str, bool]:
    """Remove a leading frontmatter block (a `---` block holding a YAML mapping); returns (body, removed)."""
    m = _FRONTMATTER_RE.match(content)
    if m:
        try:
            if isinstance(yaml.safe_load(m.group(1)), dict):
                return content[m.end():].lstrip("\r\n"), True
        except yaml.YAMLError:
            pass
    return content, False


def _resolve_within(path_str: str, index_dir: Path, boundary: Path) -> Path | None:
    """Resolve path relative to index_dir; reject if outside boundary. Does not check existence."""
    p = (index_dir / path_str).resolve()
    return p if p.is_relative_to(boundary) else None


def _resolve_read(path_str: str, index_dir: Path) -> Path | None:
    """Resolve path relative to index_dir. Rejects path traversal and non-.md files."""
    if not path_str.endswith(".md"):
        return None
    p = _resolve_within(path_str, index_dir, index_dir)
    return p if p and p.exists() else None


def _resolve_write(path_str: str, index_dir: Path, write_dir: Path) -> Path | None:
    """Resolve path relative to index_dir (same as search_notes returns); reject paths outside write_dir."""
    p = _resolve_within(path_str, index_dir, write_dir)
    return p if p and p.exists() else None


def register_tools(mcp: FastMCP, cfg: Config, store: VectorStore, touch_fn) -> None:
    """Register all MCP tools onto the FastMCP instance."""

    # Schema cache — avoids rescanning filesystem on every search_notes/add_note call.
    # TTL of 30 s is sufficient since categories change only on manual .mimir.yaml edits.
    _schema: dict = {"data": [], "weights": {}, "ts": 0.0}
    _SCHEMA_TTL = 30.0

    def _refresh_schema() -> None:
        if time.monotonic() - _schema["ts"] > _SCHEMA_TTL:
            tree = scan_schema(cfg.write_dir)
            _schema["data"] = flatten_schema(tree)
            _schema["weights"] = _collect_weights(tree)
            _schema["ts"] = time.monotonic()

    def _flat_schema() -> list[str]:
        _refresh_schema()
        return _schema["data"]

    def _category_weights() -> dict[str, float]:
        """{category: search_weight} for categories that deviate from neutral 1.0."""
        _refresh_schema()
        return _schema["weights"]

    def _build_where(category: str) -> dict | None:
        flat = _flat_schema()
        matching = [c for c in flat if c == category or c.startswith(f"{category}/")]
        if not matching:
            return None
        if len(matching) == 1:
            return {"category": {"$eq": matching[0]}}
        return {"$or": [{"category": {"$eq": c}} for c in matching]}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def search_notes(
        query: str = "",
        k: int = 5,
        tags: list[str] | None = None,
        category: str | None = None,
        mode: str = "hybrid",
    ) -> str:
        """Search notes by semantic query and/or filters.

        Args:
            query: Natural language description. Optional — omit to browse by tags/category.
            k: Number of results (default 5).
            tags: Filter by tags (OR logic).
            category: Hierarchical category filter, e.g. "patterns" or "patterns/gis".
                      An unknown category is an error, not a silently ignored filter.
            mode: Search mode — "hybrid" (default, dense+BM25 RRF), "dense" (semantic only),
                  "keyword" (BM25 only, good for exact names/error strings).

        Categories may set `search_weight` in .mimir.yaml to demote (<1) or boost (>1)
        their notes in the ranking. Demoted notes are still searched and still surface
        when nothing better matches — only "hybrid" mode applies these weights.
        """
        touch_fn()
        update = version_check.update_notice()
        indexing = is_indexing()
        notice = update + ("[indexing in progress — results may be incomplete]\n\n" if indexing else "")
        usage.note(notices=[n for n, on in (("update", update), ("indexing", indexing)) if on],
                   hits=[], results_n=0, top_relevance=None)
        total = store.count()
        if total == 0:
            return notice + "Knowledge base is empty. Use add_note() to add the first note."

        where = None
        if category:
            where = _build_where(category)
            if where is None:
                # Never fall through to an unfiltered search — that silently returns
                # the whole corpus while the caller believes the filter applied.
                known = ", ".join(_flat_schema()) or "(none)"
                return (
                    f"Unknown category '{category}' — nothing was searched. "
                    f"Known categories: {known}"
                )

        if query.strip():
            # Fetch well beyond k so category weights have alternatives to promote.
            # Tags are post-filtered in Python, so go as deep as allowed or rare tags
            # get dropped before they are ever seen. Both are capped at the knn limit.
            if tags:
                n_fetch = min(total, KNN_MAX)
            else:
                n_fetch = max(min(k * 20, total), min(_N_FETCH_FLOOR, total))
            if mode != "keyword":
                usage.note(cold=not store.model_loaded)   # first encode loads the model
            if mode == "keyword":
                candidates = store.bm25_query(query, n_fetch, where)
            elif mode == "dense":
                embedding = store.encode(query)
                candidates = store.query(embedding, n_fetch, where)
            else:  # "hybrid" (default)
                embedding = store.encode(query)
                candidates = store.hybrid_query(
                    embedding, query, n_fetch, where, _category_weights()
                )
        else:
            raw = store.get_filtered(where, total)
            candidates = [(doc, meta, None) for doc, meta in raw]

        if tags:
            tags_lower = [t.lower() for t in tags]
            candidates = [
                (doc, meta, dist) for doc, meta, dist in candidates
                if any(
                    tag in [t.strip().lower() for t in meta["tags"].split(",")]
                    for tag in tags_lower
                )
            ]

        # Deduplicate by file path — keep best (lowest distance) chunk per file
        seen: dict[str, tuple] = {}
        for doc, meta, dist in candidates:
            path_key = meta["path"]
            if path_key not in seen or (
                dist is not None and (seen[path_key][2] is None or dist < seen[path_key][2])
            ):
                seen[path_key] = (doc, meta, dist)
        candidates = list(seen.values())[:k]

        if not candidates:
            label = f"query='{query}'" if query.strip() else "browse"
            extra = ""
            if tags:
                extra += f", tags={tags}"
            if category:
                extra += f", category='{category}'"
            return notice + f"No notes found matching: {label}{extra}"

        top_relevance = None
        if candidates[0][2] is not None:
            top_relevance = round((1.0 - candidates[0][2]) * 100, 1)
        usage.note(
            results_n=len(candidates), top_relevance=top_relevance,
            hits=[{"path": meta["path"], "cat": meta["category"],
                   "rel": None if dist is None else round((1.0 - dist) * 100, 1),
                   "chunk": meta.get("chunk_heading", "")}
                  for _, meta, dist in candidates],
        )

        parts = []
        for doc, meta, dist in candidates:
            header = f"### {meta['title']} [{meta['category']}]"
            if dist is not None:
                # dist ∈ [0, 1] for all modes — 0 = perfect match
                relevance = round((1.0 - dist) * 100, 1)
                header += f" — {relevance}% relevance"
            path_display = f"`{meta['path']}`"
            chunk_heading = meta.get("chunk_heading", "")
            if chunk_heading and chunk_heading != meta["title"]:
                path_display += f" › *{chunk_heading}*"
            snippet = doc[:600] + ("…" if len(doc) > 600 else "")
            parts.append(
                f"{header}\n"
                f"**Tags:** {meta['tags']}  |  {path_display}\n\n{snippet}"
            )
        return notice + "\n\n---\n\n".join(parts)

    _dev_lock = threading.Lock()    # serializes every write to projects/<slug>/dev/

    def _dev_note(p: Path | None) -> tuple[str, str] | None:
        """(slug, kind) when the path is one of the four notes in projects/<slug>/dev/, else None.

        Case-insensitive: on Windows drives task.md opens TASK.md.
        """
        if p is None or not p.is_relative_to(cfg.write_dir):
            return None
        parts = p.relative_to(cfg.write_dir).parts
        if len(parts) != 4 or parts[0].lower() != "projects" or parts[2].lower() != "dev":
            return None
        kind = Path(parts[3]).stem.upper()
        return (parts[1].lower(), kind) if parts[3].lower().endswith(".md") and kind in devlog.KINDS else None

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    def add_note(path: str, tags: list[str], author: str, content: str) -> str:
        """Save a new note to the knowledge base (writes to write_dir only).

        Args:
            path: Destination path relative to index_dir, e.g. 'mimir-kb/reference/pid-api.md'.
                  Must be within write_dir. Must end with .md. Content should start with # Title.
            tags: Relevant tags, e.g. ["python", "async", "retry"]. Reuse tags visible in
                  search_notes results where possible.
            author: Model ID of the creating agent, e.g. 'claude-sonnet-4-6'.
            content: Full markdown body starting with # Title heading.
        """
        touch_fn()
        p = _resolve_within(path, cfg.index_dir, cfg.write_dir)
        if p is None:
            return f"Path '{path}' is outside write_dir — cannot write."
        if not path.endswith(".md"):
            return "Path must end with .md"
        if _dev_note(p):
            return (f"Error: '{path}' belongs to the project dev history — add_note cannot create it. "
                    "Call dev_task(project, description), it creates all the notes")
        if p.exists():
            return f"Note already exists: {path}"
        p.parent.mkdir(parents=True, exist_ok=True)
        post = frontmatter.Post(
            content,
            tags=tags,
            author=author,
            created=datetime.now().isoformat()[:10],
        )
        p.write_text(frontmatter.dumps(post))
        index_file(p, cfg.index_dir, store, cfg.write_dir)
        return f"Saved: {p.relative_to(cfg.index_dir)}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def read_note(path: str, offset: int = 0, limit: int | None = None) -> str:
        """Return the content of a note, including frontmatter (whole note by default).

        Args:
            path: Relative path as returned by search_notes, e.g. 'mimir-kb/solutions/foo.md'.
            offset: First line, 0-based; negative counts from the end (-30 = last 30 lines).
            limit: Max number of lines to return (default: to the end).
        """
        touch_fn()
        p = _resolve_read(path, cfg.index_dir)
        if p is None:
            reply = f"Note not found: {path}"
            target = _resolve_within(path, cfg.index_dir, cfg.write_dir)
            dev = _dev_note(target)
            if dev and _dev_exists(target.parent):
                reply += f"\nProject '{dev[0]}' exists; its next dev_task / dev_log / dev_decision adds the missing note"
            elif dev:
                reply += f"\nThe {_dev_missing(dev[0])}"
            return reply
        text = p.read_text()
        if offset == 0 and limit is None:
            return text
        if limit is not None and limit <= 0:
            return "limit must be a positive number of lines"
        lines = text.splitlines()
        total = len(lines)
        start = offset if offset >= 0 else max(total + offset, 0)
        if start >= total:
            return f"[offset {offset} is beyond the end — note has {total} lines]"
        end = total if limit is None else min(start + limit, total)
        return f"[lines {start + 1}–{end} of {total}]\n" + "\n".join(lines[start:end])

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
    def edit_note(
        path: str,
        content: str,
        tags: list[str] | None = None,
        force: Annotated[bool, Field(
            description="Overwrite TASK, PROGRESS or DECISIONS of a project dev history. Only for a bulk repair "
                        "that neither dev_* nor patch_note can do, after reading the whole file and with the "
                        "user's consent")] = False,
    ) -> str:
        """Replace the body of an existing note (write_dir only).

        Project dev history: STATUS.md is rewritten with this tool; TASK, PROGRESS and DECISIONS are refused
        without force — use dev_task / dev_log / dev_decision, or patch_note for a small correction.

        Args:
            path: Relative path as returned by search_notes.
            content: New markdown body. The existing frontmatter is preserved; one at the start of content is dropped.
            tags: If provided, replaces the existing tags list.
        """
        touch_fn()
        p = _resolve_write(path, cfg.index_dir, cfg.write_dir)
        if p is None:
            if _resolve_read(path, cfg.index_dir):
                return f"Note '{path}' is outside write_dir — cannot edit."
            return f"Note not found: {path}"
        dev = _dev_note(p)
        kind = dev[1] if dev else None
        if kind in ("TASK", "PROGRESS", "DECISIONS") and not force:
            tool = {"TASK": "dev_task", "PROGRESS": "dev_log", "DECISIONS": "dev_decision"}[kind]
            return (f"Error: '{path}' is project dev history — nothing was written. Use {tool}, or patch_note for a "
                    "small correction; force=True only for a bulk repair approved by the user")
        content, stripped = _strip_frontmatter(content)
        with _dev_lock if dev else contextlib.nullcontext():
            post = frontmatter.load(str(p))
            old = post.content
            post.content = content
            if tags is not None:
                post["tags"] = tags
            p.write_text(frontmatter.dumps(post))
            index_file(p, cfg.index_dir, store, cfg.write_dir)
        reply = f"Updated: {path}"
        if stripped:
            reply += "\nWarning: content started with frontmatter — it was dropped and the existing one kept" \
                     " (change tags with the tags parameter)."
        if kind in ("TASK", "DECISIONS"):
            ids = devlog.note_ids(kind, content)
            gone = [i for i in dict.fromkeys(devlog.note_ids(kind, old)) if i not in ids]
            duplicate = devlog.duplicate_ids(ids)
            if gone:
                reply += f"\nWarning: IDs no longer in the note: {', '.join(gone)}"
            if duplicate:
                reply += f"\nWarning: duplicate IDs: {', '.join(duplicate)}"
        if kind == "STATUS":
            n = len(content.strip().splitlines())
            if n > 35:
                reply += f"\nWarning: STATUS has {n} lines — keep it a snapshot of at most 35 lines."
            today = datetime.now().date().isoformat()
            updated = devlog.updated_date(content)
            if updated != today:
                reply += f"\nWarning: _Updated: is {updated or 'missing or unreadable'} — expected _Updated: {today}_"
        return reply

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
    def patch_note(path: str, old: str, new: str, replace_all: bool = False) -> str:
        """Partially edit a note by replacing a substring (write_dir only).

        Args:
            path: Relative path as returned by search_notes.
            old: Exact substring to find.
            new: Replacement text (empty string to delete).
            replace_all: Replace all occurrences (default: False).
        """
        touch_fn()
        p = _resolve_write(path, cfg.index_dir, cfg.write_dir)
        if p is None:
            if _resolve_read(path, cfg.index_dir):
                return f"Note '{path}' is outside write_dir — cannot edit."
            return f"Note not found: {path}"
        with _dev_lock if _dev_note(p) else contextlib.nullcontext():
            text = p.read_text()
            count = text.count(old)
            if count == 0:
                return f"String not found in {path}"
            if not replace_all and count > 1:
                return f"Ambiguous: {count} occurrences — use replace_all=True or more context"
            p.write_text(text.replace(old, new) if replace_all else text.replace(old, new, 1))
            index_file(p, cfg.index_dir, store, cfg.write_dir)
        return f"Patched {count if replace_all else 1} occurrence(s) in {path}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
    def delete_note(path: str) -> str:
        """Delete a note from disk and remove it from the index (write_dir only).

        Args:
            path: Relative path as returned by search_notes.
        """
        touch_fn()
        p = _resolve_write(path, cfg.index_dir, cfg.write_dir)
        if p is None:
            if _resolve_read(path, cfg.index_dir):
                return f"Note '{path}' is outside write_dir — cannot delete."
            return f"Note not found: {path}"
        store.delete(file_id(p, cfg.index_dir))
        p.unlink()
        return f"Deleted: {path}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
    def move_note(path: str, new_path: str) -> str:
        """Move or rename a note within write_dir. An existing target is refused, never overwritten.

        Args:
            path: Current relative path as returned by search_notes.
            new_path: Target relative path (same format, e.g. 'mimir-kb/solutions/new-name.md').
        """
        touch_fn()
        src = _resolve_write(path, cfg.index_dir, cfg.write_dir)
        if src is None:
            if _resolve_read(path, cfg.index_dir):
                return f"Note '{path}' is outside write_dir — cannot move."
            return f"Note not found: {path}"

        dst = (cfg.index_dir / new_path).resolve()
        if not dst.is_relative_to(cfg.write_dir):
            return f"Target '{new_path}' is outside write_dir."
        if dst == src:
            return "Source and target are the same path."
        if dst.exists():
            return f"Note already exists: {new_path} — nothing was moved."

        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(src.read_text())
        store.delete(file_id(src, cfg.index_dir))
        index_file(dst, cfg.index_dir, store, cfg.write_dir)
        src.unlink()

        return f"Moved: {path} → {new_path}"

    # ── Project dev history (projects/<slug>/dev/) ────────────────────────────

    def _dev_dir(slug: str) -> Path:
        dev_dir = (cfg.write_dir / "projects" / slug / "dev").resolve()
        if not dev_dir.is_relative_to(cfg.write_dir):
            raise devlog.DevlogError(f"Project path '{slug}' is outside write_dir")
        return dev_dir

    def _dev_exists(dev_dir: Path) -> bool:
        """A project exists when dev/ holds at least one of the four notes."""
        return any((dev_dir / f"{kind}.md").exists() for kind in devlog.KINDS)

    def _dev_missing(slug: str) -> str:
        """Advice for a project without dev history."""
        known = [d.parent.name for d in (cfg.write_dir / "projects").glob("*/dev") if _dev_exists(d)]
        similar = devlog.similar_slugs(slug, known)
        return (f"project '{slug}' has no dev history. "
                + (f"Similar projects: {', '.join(similar)}. " if similar else "No similar project found. ")
                + "To start a new project call dev_task(project, description)")

    def _dev_open(project: str, create: bool = False) -> tuple[str, Path]:
        """Normalized slug and dev directory; a missing project is an error unless create. Writes nothing."""
        slug = devlog.normalize_slug(project)
        dev_dir = _dev_dir(slug)
        if not create and not _dev_exists(dev_dir):
            raise devlog.DevlogError(_dev_missing(slug))
        return slug, dev_dir

    def _status_reminder(dev_dir: Path) -> str:
        return (f"Reminder: rewrite STATUS ({(dev_dir / 'STATUS.md').relative_to(cfg.index_dir)}) with edit_note "
                "to match the new state.")

    def _dev_body(slug: str, dev_dir: Path, kind: str) -> str:
        """Body of a dev note; the skeleton when the file does not exist yet."""
        p = dev_dir / f"{kind}.md"
        if p.exists():
            return frontmatter.load(str(p)).content
        return devlog.skeleton(kind, slug, datetime.now().date().isoformat())

    def _dev_save(slug: str, dev_dir: Path, kind: str, body: str) -> tuple[str, str]:
        """Write one dev note and add whatever the project lacks (categories, other notes).

        Call only under _dev_lock and after all validation. Returns (display path, note about a created project).
        """
        created = not _dev_exists(dev_dir)
        today = datetime.now().date().isoformat()
        for d, meta in (
            (dev_dir.parent, {"usage": f"Project {slug}: knowledge notes"}),
            (dev_dir, {"usage": f"Project {slug}: dev history (STATUS, TASK, PROGRESS, DECISIONS) "
                                "— write via dev_task / dev_log / dev_decision, STATUS via edit_note",
                       "search_weight": 0.5}),
        ):
            if not (d / ".mimir.yaml").exists():
                d.mkdir(parents=True, exist_ok=True)
                (d / ".mimir.yaml").write_text(yaml.dump(meta, allow_unicode=True, sort_keys=False))
                _schema["ts"] = 0.0
        for k in devlog.KINDS:
            p = dev_dir / f"{k}.md"
            if p.exists():
                if k != kind:
                    continue
                post = frontmatter.load(str(p))
            else:
                post = frontmatter.Post(devlog.skeleton(k, slug, today),
                                        tags=["dev-history", slug], author="mimir", created=today)
            if k == kind:
                post.content = body
            p.write_text(frontmatter.dumps(post) + "\n")
            index_file(p, cfg.index_dir, store, cfg.write_dir)
        rel = str((dev_dir / f"{kind}.md").relative_to(cfg.index_dir))
        return rel, f"\nCreated new project '{slug}' in {dev_dir.relative_to(cfg.index_dir)}/" if created else ""

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    def dev_task(
        project: _Project,
        id: Annotated[str | int | None, Field(
            description="Existing task to change, e.g. 'T12'; omit to add a new task")] = None,
        description: Annotated[str | None, Field(
            description="Text of a new task, one line; required without id, not allowed with id")] = None,
        ac: Annotated[list[str] | str | None, Field(
            description="Acceptance criteria, one per item (or per line of text); with id only for a task "
                        "that has none")] = None,
        state: Annotated[str | None, Field(
            description="'todo', 'in_progress', 'blocked' (needs reason), 'done' or 'cancelled' (needs reason or "
                        "decision), or the characters ' ', '~', '!', 'x', '-'. Required with id; "
                        "a new task may only be 'todo' (default) or 'in_progress'")] = None,
        reason: Annotated[str | None, Field(
            description="Why the task is blocked or cancelled; only with id and state '!' or '-'")] = None,
        decision: Annotated[str | int | None, Field(
            description="Existing decision to link, e.g. 'D5'; only with id")] = None,
    ) -> str:
        """Add a task to the project's TASK.md, or change the state of an existing one.

        Without id: adds a new task from description (+ ac) and returns its ID; starts the project when it is new.
        With id: sets state (+ reason, decision, missing ac); the text of the task does not change.
        Open tasks are kept under ## Open, done and cancelled ones under ## Archive.
        """
        touch_fn()
        try:
            with _dev_lock:
                slug, dev_dir = _dev_open(project, create=id is None)
                text = _dev_body(slug, dev_dir, "TASK")
                if id is None:
                    devlog.check_unused("for a new task (without id)", reason=reason, decision=decision)
                    text, tid = devlog.add_task(text, description or "", devlog.split_lines(ac),
                                                 " " if state is None else devlog.normalize_state(state))
                    rel, created = _dev_save(slug, dev_dir, "TASK", text)
                    return f"Added {tid} to {rel}{created}"
                devlog.check_unused("with id — change the task text with patch_note", description=description)
                tid = devlog.normalize_id(id, "T")
                if state is None:
                    raise devlog.DevlogError("state is required when id is given")
                state = devlog.normalize_state(state)
                if decision is not None:
                    decision = devlog.normalize_id(decision, "D")
                    devlog.check_known([decision], devlog.parse_decisions(_dev_body(slug, dev_dir, "DECISIONS")),
                                       "DECISIONS")
                before = devlog.parse_tasks(text).get(tid)
                text = devlog.set_task_state(text, tid, state, reason, decision, devlog.split_lines(ac))
                rel, _ = _dev_save(slug, dev_dir, "TASK", text)
                reply = f"{tid} set to [{state}] in {rel}"
                if state == "x" and before.state != "x":
                    if before.state == " ":
                        reply += f"\nWarning: {tid} was never in progress."
                    criteria = devlog.parse_tasks(text)[tid].ac
                    if criteria:
                        reply += "\nReminder: verify the acceptance criteria:\n" + "\n".join(criteria)
                if state == "!" and before.state != "!":
                    reply += f"\n{_status_reminder(dev_dir)}"
                return reply
        except devlog.DevlogError as e:
            return f"Error: {e}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    def dev_log(
        project: _Project,
        tasks: Annotated[_TaskIds, Field(description="Tasks worked on, e.g. ['T12', 'T13']; must exist in TASK.md")],
        summary: Annotated[str, Field(description="What was done, one sentence")],
        implementation: Annotated[str, Field(
            description="Files + change, commit hash, D<n> link — one line. Commit before logging: "
                        "the hash must be real, it is not checked")],
    ) -> str:
        """Append a row to the project's PROGRESS.md under today's date. The project must exist."""
        touch_fn()
        try:
            with _dev_lock:
                slug, dev_dir = _dev_open(project)
                ids = devlog.split_ids(tasks, "T")
                known = devlog.parse_tasks(_dev_body(slug, dev_dir, "TASK"))
                devlog.check_known(ids, known, "TASK")
                text = devlog.append_log(_dev_body(slug, dev_dir, "PROGRESS"), datetime.now().date().isoformat(),
                                         ids, summary, implementation)
                rel, _ = _dev_save(slug, dev_dir, "PROGRESS", text)
                todo = [i for i in ids if known[i].state == " "]
                warning = f"\nWarning: still [ ] in TASK: {', '.join(todo)} — set the state with dev_task." if todo else ""
                return f"Logged {', '.join(ids)} in {rel}{warning}\n{_status_reminder(dev_dir)}"
        except devlog.DevlogError as e:
            return f"Error: {e}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    def dev_decision(
        project: _Project,
        title: Annotated[str | None, Field(description="Short title; required without id")] = None,
        context: Annotated[str | None, Field(
            description="Problem or constraint that forced the decision; required without id")] = None,
        decision: Annotated[str | None, Field(
            description="What was chosen (or tried, for status 'rejected'); required without id")] = None,
        rejected: Annotated[list[str] | str | None, Field(
            description="Alternatives not chosen, one per item (or per line of text), e.g. 'Option — why not'")] = None,
        consequences: Annotated[str | None, Field(
            description="What follows from it; for status 'rejected' why it failed")] = None,
        tasks: Annotated[_TaskIds | None, Field(
            description="Related tasks, e.g. ['T12']; must exist in TASK.md")] = None,
        status: Annotated[str | None, Field(
            description="'accepted' (default of a new decision), 'rejected' (tried and abandoned) or, "
                        "only with id, 'superseded by D9'. Required with id")] = None,
        id: Annotated[str | int | None, Field(
            description="Existing decision whose status to change, e.g. 'D5'; omit to record a new one")] = None,
    ) -> str:
        """Record a design decision in the project's DECISIONS.md, or change the status of an existing one.

        Without id: adds a decision (title, context, decision required) and returns its ID;
        starts the project when it is new.
        With id: only sets status; no other parameter is allowed.
        """
        touch_fn()
        try:
            with _dev_lock:
                slug, dev_dir = _dev_open(project, create=id is None)
                text = _dev_body(slug, dev_dir, "DECISIONS")
                if id is not None:
                    devlog.check_unused("with id — only status can change", title=title, context=context,
                                        decision=decision, rejected=rejected, consequences=consequences, tasks=tasks)
                    did = devlog.normalize_id(id, "D")
                    if status is None:
                        raise devlog.DevlogError("status is required when id is given")
                    status = devlog.normalize_status(status)
                    text = devlog.set_decision_status(text, did, status)
                    rel, _ = _dev_save(slug, dev_dir, "DECISIONS", text)
                    return f"{did} status set to [{status}] in {rel}"
                ids = devlog.split_ids(tasks, "T")
                devlog.check_known(ids, devlog.parse_tasks(_dev_body(slug, dev_dir, "TASK")), "TASK")
                text, did = devlog.add_decision(
                    text, datetime.now().date().isoformat(), title or "", context or "", decision or "",
                    devlog.split_lines(rejected), consequences, ids,
                    "accepted" if status is None else devlog.normalize_status(status))
                rel, created = _dev_save(slug, dev_dir, "DECISIONS", text)
                return f"Added {did} to {rel}{created}"
        except devlog.DevlogError as e:
            return f"Error: {e}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def dev_status(project: _Project) -> str:
        """Overview of a project's dev history — call it first when starting work on a project.

        Returns mismatches between the notes (if any), STATUS, open tasks, the list of decisions (with offset
        and limit for read_note) and the last 5 PROGRESS rows. Read only; the project must exist.
        """
        touch_fn()
        try:
            with _dev_lock:
                _, dev_dir = _dev_open(project)
                raw = {k: p.read_text() if (p := dev_dir / f"{k}.md").exists() else None for k in devlog.KINDS}
        except devlog.DevlogError as e:
            return f"Error: {e}"
        body = {k: None if v is None else frontmatter.loads(v).content for k, v in raw.items()}
        rel = {k: (dev_dir / f"{k}.md").relative_to(cfg.index_dir) for k in devlog.KINDS}
        tasks = devlog.split_tasks(body["TASK"] or "")[1]
        decisions = devlog.decision_ranges(raw["DECISIONS"] or "")

        problems = devlog.mismatches(body["STATUS"], tasks, body["PROGRESS"])
        problems += [f"Duplicate task ID {i} in TASK" for i in devlog.duplicate_ids([x.id for x in tasks])]
        problems += [f"Duplicate decision ID {i} in DECISIONS"
                     for i in devlog.duplicate_ids([head.split()[0] for head, _, _ in decisions])]
        parts = ["=== MISMATCH ===\n" + "\n".join(f"- {p}" for p in problems)] if problems else []

        def section(kind: str, title: str, content: str) -> None:
            parts.append(f"=== {title} ===\n" + ("(missing)" if raw[kind] is None else content or "(none)"))

        status = (body["STATUS"] or "").strip()
        if not devlog.updated_date(status):
            status = f"(_Updated: date is missing or unreadable)\n{status}"
        section("STATUS", f"STATUS — rewrite with edit_note: {rel['STATUS']}", status)
        section("TASK", f"OPEN TASKS — {rel['TASK']}", "\n".join(
            line for state in devlog.OPEN_STATES
            for x in sorted(tasks, key=lambda x: x.num) if x.state == state for line in x.lines))
        section("DECISIONS", f"DECISIONS — read_note path: {rel['DECISIONS']}", "\n".join(
            f"- {head} (offset={offset}, limit={limit})" for head, offset, limit in decisions))
        section("PROGRESS", f"LAST PROGRESS — {rel['PROGRESS']}", "\n".join(
            f"{day or '(date missing)'} {row}" for day, row in devlog.progress_rows(body["PROGRESS"] or "")[-5:]))
        return "\n\n".join(parts)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    def add_category(category: str, usage: str) -> str:
        """Create a new category directory with .mimir.yaml in write_dir.

        Args:
            category: Category path, e.g. "solutions" or "patterns/gis".
            usage: One-line guidance on what to store here.
        """
        touch_fn()
        cat_dir = (cfg.write_dir / category).resolve()
        if not cat_dir.is_relative_to(cfg.write_dir):
            return f"Category path '{category}' is outside write_dir."
        yaml_file = cat_dir / ".mimir.yaml"
        if yaml_file.exists():
            return f"Category '{category}' already exists."
        cat_dir.mkdir(parents=True, exist_ok=True)
        yaml_file.write_text(yaml.dump(
            {"usage": usage},
            allow_unicode=True,
            sort_keys=False,
        ))
        _schema["ts"] = 0.0
        return f"Created category: {category}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    def edit_category(category: str, usage: str) -> str:
        """Update the usage guidance of an existing category's .mimir.yaml.

        Args:
            category: Existing category path, e.g. "solutions".
            usage: New one-line guidance on what to store here (replaces the old value).
        """
        touch_fn()
        cat_dir = (cfg.write_dir / category).resolve()
        if not cat_dir.is_relative_to(cfg.write_dir):
            return f"Category path '{category}' is outside write_dir."
        yaml_file = cat_dir / ".mimir.yaml"
        if not yaml_file.exists():
            return f"Category '{category}' not found."
        try:
            existing = yaml.safe_load(yaml_file.read_text()) or {}
        except Exception:
            existing = {}
        if not isinstance(existing, dict):
            existing = {}
        # Preserve every other key (e.g. search_weight) — this tool only edits `usage`.
        existing["usage"] = usage
        yaml_file.write_text(yaml.dump(
            existing,
            allow_unicode=True,
            sort_keys=False,
        ))
        _schema["ts"] = 0.0
        return f"Updated category: {category}"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
    def move_category(category: str, new_category: str) -> str:
        """Rename or move a category and update category: frontmatter in all notes inside.

        Args:
            category: Existing category path, e.g. "projects".
            new_category: Target path, e.g. "work" or "archive/projects".
        """
        touch_fn()
        src_dir = (cfg.write_dir / category).resolve()
        if not src_dir.is_relative_to(cfg.write_dir):
            return f"Category '{category}' is outside write_dir."
        if not (src_dir / ".mimir.yaml").exists():
            return f"Category '{category}' not found."
        dst_dir = (cfg.write_dir / new_category).resolve()
        if not dst_dir.is_relative_to(cfg.write_dir):
            return f"Target '{new_category}' is outside write_dir."
        if dst_dir.exists():
            return f"Target category '{new_category}' already exists."

        md_files = list(src_dir.rglob("*.md"))
        dst_dir.parent.mkdir(parents=True, exist_ok=True)
        src_dir.rename(dst_dir)

        updated = 0
        for old_path in md_files:
            rel = old_path.relative_to(src_dir)
            new_path = dst_dir / rel
            try:
                post = frontmatter.load(str(new_path))
                if "category" in post:
                    old_cat = str(post["category"])
                    if old_cat == category or old_cat.startswith(f"{category}/"):
                        post["category"] = new_category + old_cat[len(category):]
                        new_path.write_text(frontmatter.dumps(post))
                store.delete(file_id(old_path, cfg.index_dir))
                index_file(new_path, cfg.index_dir, store, cfg.write_dir)
                updated += 1
            except Exception:
                pass

        _schema["ts"] = 0.0
        return f"Moved category {category} → {new_category} ({updated} notes updated)"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
    def delete_category(category: str, force: bool = False) -> str:
        """Delete a category from write_dir.

        Args:
            category: Category path to delete, e.g. "snippets".
            force: If True, deletes the whole directory (rmtree) — including any
                non-.md files inside it (attachments, subfolders), not just indexed
                notes. Default False refuses if the directory contains any .md files.
        """
        touch_fn()
        cat_dir = (cfg.write_dir / category).resolve()
        if not cat_dir.is_relative_to(cfg.write_dir):
            return f"Category '{category}' is outside write_dir."
        if not (cat_dir / ".mimir.yaml").exists():
            return f"Category '{category}' not found."

        md_files = list(cat_dir.rglob("*.md"))
        if md_files and not force:
            return f"Category '{category}' has {len(md_files)} note(s). Use force=True to delete with all notes."

        for p in md_files:
            store.delete(file_id(p, cfg.index_dir))
            p.unlink()
        shutil.rmtree(cat_dir)
        _schema["ts"] = 0.0
        return f"Deleted category {category} ({len(md_files)} notes removed)"

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def list_tags() -> str:
        """List all tags in the knowledge base with note counts, sorted by frequency."""
        touch_fn()
        metas = store.get_all_metadata()
        seen_files: set[str] = set()
        counts: dict[str, int] = {}
        for m in metas:
            file_id_ = m.get("file_id", "")
            if file_id_ in seen_files:
                continue
            seen_files.add(file_id_)
            for tag in m.get("tags", "").split(","):
                tag = tag.strip()
                if tag:
                    counts[tag] = counts.get(tag, 0) + 1
        if not counts:
            return "No tags yet."
        return "\n".join(f"  {tag}: {n}" for tag, n in sorted(counts.items(), key=lambda x: -x[1]))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
    def reindex() -> str:
        """Re-index notes modified since last index.

        The file watcher handles this automatically while the server is running.
        Use this only after editing note files while the server was stopped.
        """
        touch_fn()
        from .indexer import sync
        n = sync(cfg.index_dir, store, cfg.write_dir)
        if n is None:
            return "Sync already in progress — try again when it finishes."
        return f"Updated {n} note(s). Total indexed: {store.count_files()} note(s), {store.count()} chunk(s)."

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_schema() -> str:
        """Return knowledge base schema with categories and descriptions.

        Schema is auto-discovered from filesystem hierarchy.
        Each category directory must contain .mimir.yaml file.

        Hierarchy format: "patterns", "patterns/gis", "patterns/gis/praha"
        """
        touch_fn()
        schema = scan_schema(cfg.write_dir)
        if not schema:
            return "No categories found. Create .mimir.yaml files in write_dir directories."

        def fmt(items: dict, indent: int = 0) -> str:
            out = ""
            for path, info in sorted(items.items()):
                pad = "  " * indent
                weight = info.get("search_weight", 1.0)
                marker = "" if weight == 1.0 else f", search_weight {weight:g}"
                out += f"{pad}**{path}** ({info['note_count']} notes{marker})\n"
                out += f"{pad}  *{info['name']}* — {info['usage']}\n"
                if info["subcategories"]:
                    out += fmt(info["subcategories"], indent + 1)
                out += "\n"
            return out

        return "# Knowledge Base Schema\n\n" + fmt(schema)
