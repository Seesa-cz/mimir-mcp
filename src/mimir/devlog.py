"""Project dev history format — pure parse/render functions for TASK, PROGRESS and DECISIONS notes.

Notes live in write_dir/projects/<slug>/dev/. All functions take and return the note body
(without frontmatter) and raise DevlogError on invalid input. Lines inside code fences are ignored.
"""

from __future__ import annotations
import difflib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
TASK_ID_RE = re.compile(r"^T\d+$")
DECISION_ID_RE = re.compile(r"^D\d+$")
TASK_RE = re.compile(r"^- \[([ ~!x-])\] T(\d+)(?: (.*))?$")
DATE_HEADING_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*$")
DECISION_RE = re.compile(r"^## D(\d+) — (\d{4}-\d{2}-\d{2}) — (.*?)  \[(.+)\]\s*$")
STATUS_RE = re.compile(r"^(accepted|rejected|superseded by D\d+)$")

TASK_STATES = (" ", "~", "!", "x", "-")
OPEN_STATES = ("~", "!", " ")           # in the order they are reported
STATE_ALIASES = {
    "todo": " ", "in_progress": "~", "in-progress": "~", "wip": "~", "blocked": "!",
    "done": "x", "completed": "x", "cancelled": "-", "canceled": "-",
}
OPEN_HEADING, ARCHIVE_HEADING = "## Open", "## Archive"
AC_RE = re.compile(r"^\s+(?:[-*+•]\s*)?AC:")
_FENCE_OPEN_RE = re.compile(r"^\s*(?:(`{3,})[^`]*|(~{3,}).*)$")
# Trailing annotations of a task line, rebuilt on every state change.
_SUFFIX_RE = re.compile(r"(?: — (?:blocked|cancelled): .*?)?(?: → (D\d+(?:, D\d+)*))?$")

KINDS = ("STATUS", "TASK", "PROGRESS", "DECISIONS")
PROGRESS_HEADER = "| Task | Summary | Implementation |\n|------|---------|----------------|"


class DevlogError(ValueError):
    pass


def normalize_slug(project: str) -> str:
    """Trim, lowercase and check a project slug."""
    slug = project.strip().lower()
    check_slug(slug)
    return slug


def similar_slugs(slug: str, known: list[str]) -> list[str]:
    """Known slugs close to a (probably mistyped) one, best match first."""
    out = difflib.get_close_matches(slug, known, n=5, cutoff=0.6)
    return out + [k for k in sorted(known) if k not in out and (k in slug or slug in k)]


def normalize_id(value: str | int, prefix: str) -> str:
    """12, '12' and 't12' -> 'T12' (prefix 'T' or 'D')."""
    m = re.fullmatch(rf"{prefix}?([0-9]+)", str(value).strip(), re.IGNORECASE)
    if isinstance(value, bool) or not m:
        raise DevlogError(f"Invalid {'task' if prefix == 'T' else 'decision'} ID '{value}' — expected {prefix}<number>")
    return f"{prefix}{int(m.group(1))}"


def split_ids(value: list[str | int] | str | int | None, prefix: str) -> list[str]:
    """List or text separated by lines, commas, semicolons or spaces -> unique normalized IDs."""
    items = value if isinstance(value, list) else [] if value is None else [value]
    ids = [normalize_id(part, prefix) for item in items
           for part in (re.split(r"[\s,;]+", item) if isinstance(item, str) else [item]) if part != ""]
    return list(dict.fromkeys(ids))


_BULLET_RE = re.compile(r"^\s*(?:[-*](?:\s+|$)|•\s*)")


def split_lines(value: list[str] | str | None) -> list[str]:
    """List or text with one item per line (leading bullet removed) -> non-empty items."""
    if isinstance(value, str):
        value = [_BULLET_RE.sub("", line) for line in value.splitlines()]
    return [item.strip() for item in value or [] if item.strip()]


def check_unused(mode: str, **params) -> None:
    """Reject parameters that have no meaning in the given call mode."""
    given = [name for name, value in params.items() if value is not None]
    if given:
        raise DevlogError(f"{', '.join(given)} cannot be used {mode}")


def check_known(ids: list[str], known, note: str) -> None:
    """All IDs must exist in the note."""
    missing = [i for i in ids if i not in known]
    if missing:
        what, tool = ("task", "dev_task") if note == "TASK" else ("decision", "dev_decision")
        raise DevlogError(f"unknown {what}(s) {', '.join(missing)} in {note} — add them with {tool} first")


def check_slug(slug: str) -> None:
    if not SLUG_RE.match(slug):
        raise DevlogError(f"Invalid project slug '{slug}' — use lowercase project directory name ({SLUG_RE.pattern})")


def skeleton(kind: str, slug: str, today: str) -> str:
    """Initial body of a new dev note."""
    if kind == "STATUS":
        return (f"# Status — {slug}\n\n_Updated: {today}_\n\n## Works\n\n## In progress\n\n"
                "## Blocked / open questions\n\n## Next step\n")
    titles = {"TASK": "Tasks", "PROGRESS": "Progress", "DECISIONS": "Decisions"}
    text = f"# {titles[kind]} — {slug}\n"
    return text + f"\n{OPEN_HEADING}\n\n{ARCHIVE_HEADING}\n" if kind == "TASK" else text


def _fences(lines: list[str]) -> tuple[list[int], bool]:
    """(number of the code fence each line belongs to, 0 = none; whether the last fence is unclosed)."""
    marks, n, fence = [], 0, ""
    for line in lines:
        if fence:
            marks.append(n)
            closing = line.strip()
            if len(closing) >= len(fence) and set(closing) == {fence[0]}:
                fence = ""
            continue
        m = _FENCE_OPEN_RE.match(line)
        if m:
            fence = m.group(1) or m.group(2)
            n += 1
        marks.append(n if m else 0)
    return marks, bool(fence)


def _unfenced(lines: list[str]):
    """Yield (index, line) for lines outside code fences."""
    marks, _ = _fences(lines)
    return ((i, line) for i, line in enumerate(lines) if not marks[i])


def _append_block(text: str, block: str) -> str:
    return text.rstrip("\n") + "\n\n" + block.rstrip("\n") + "\n"


def _one_line(value: str) -> str:
    return " ".join(value.split())


# ── TASK ────────────────────────────────────────────────────────────────────

@dataclass
class Task:
    num: int
    state: str
    lines: list[str]        # the task line and everything indented below it
    archived: bool = False  # found under ## Archive

    @property
    def id(self) -> str:
        return f"T{self.num}"

    @property
    def ac(self) -> list[str]:
        """Lines with acceptance criteria."""
        return [line for _, line in _unfenced(self.lines) if AC_RE.match(line)]


def split_tasks(text: str) -> tuple[str, list[Task]]:
    """(everything that is not a task or a section heading, tasks in file order). Accepts duplicate IDs."""
    lines = text.split("\n")
    marks, _ = _fences(lines)
    other: list[list[str]] = [[]]
    tasks: list[Task] = []
    target = other[0]           # the task or text the current line belongs to
    blanks: list[str] = []      # blank lines whose owner is not known yet
    archived = False
    for i, line in enumerate(lines):
        if marks[i] and i and marks[i] == marks[i - 1]:
            target.append(line)
            continue
        if not line.strip():
            blanks.append(line)
            continue
        m = None if marks[i] else TASK_RE.match(line)
        if m:
            tasks.append(Task(int(m.group(2)), m.group(1), [line], archived))
            target = tasks[-1].lines
        elif not marks[i] and line.rstrip() in (OPEN_HEADING, ARCHIVE_HEADING):
            archived = line.rstrip() == ARCHIVE_HEADING
            target = []
            other.append(target)
        else:
            if not marks[i] and line.startswith("#"):
                archived = False
            if line[0].isspace() or target is other[-1]:
                target += blanks + [line] if target else [line]
            else:
                target = [line]
                other.append(target)
        blanks = []
    return "\n\n".join("\n".join(part) for part in other if part), tasks


def layout_tasks(text: str, closed: str | None = None) -> str:
    """Rebuild the note: other content, ## Open by ID, ## Archive by closing (task `closed` goes last)."""
    if _fences(text.split("\n"))[1]:
        raise DevlogError("TASK contains an unclosed code fence — fix it with patch_note first")
    head, tasks = split_tasks(text)
    opened = sorted((t for t in tasks if t.state in OPEN_STATES), key=lambda t: t.num)
    archive = sorted((t for t in tasks if t.state not in OPEN_STATES),
                     key=lambda t: (t.id == closed, not t.archived))
    parts = [head, OPEN_HEADING, "\n".join(line for t in opened for line in t.lines),
             ARCHIVE_HEADING, "\n".join(line for t in archive for line in t.lines)]
    return "\n\n".join(p for p in parts if p) + "\n"


def parse_tasks(text: str) -> dict[str, Task]:
    """{task_id: Task}; raises on duplicate IDs."""
    out: dict[str, Task] = {}
    for task in split_tasks(text)[1]:
        if task.id in out:
            raise DevlogError(f"Duplicate task ID {task.id} — fix the note manually")
        out[task.id] = task
    return out


def next_task_id(text: str) -> str:
    return f"T{max((t.num for t in parse_tasks(text).values()), default=0) + 1}"


def normalize_state(state: str) -> str:
    """State character from a character or an alias; whitespace alone is 'todo'."""
    key = state.strip().lower() or (" " if state else "")
    key = STATE_ALIASES.get(key, key)
    if key not in TASK_STATES:
        raise DevlogError(f"Invalid state '{state}' — use one of {', '.join(repr(s) for s in TASK_STATES)} "
                          f"or {', '.join(STATE_ALIASES)}")
    return key


def _ac_lines(ac: list[str] | None) -> list[str]:
    return [f"  - AC: {_one_line(a)}" for a in ac or [] if a.strip()]


def add_task(text: str, description: str, ac: list[str] | None = None, state: str = " ") -> tuple[str, str]:
    """Add a new task to ## Open; returns (new_text, task_id)."""
    description = _one_line(description)
    if not description:
        raise DevlogError("description is required for a new task")
    if state not in (" ", "~"):
        raise DevlogError("a new task can only start as todo or in_progress — add it, then set the state with id")
    tid = next_task_id(text)
    if _fences(text.split("\n"))[1]:
        raise DevlogError("TASK contains an unclosed code fence — fix it with patch_note first")
    lines = [f"- [{state}] {tid} {description}"] + _ac_lines(ac)
    return layout_tasks(text.rstrip("\n") + "\n" + "\n".join(lines)), tid


def set_task_state(text: str, task_id: str, state: str, reason: str | None = None,
                   decision: str | None = None, ac: list[str] | None = None) -> str:
    """Change a task's state, rebuild its trailing reason / decision annotations and file it in its section.

    ac adds acceptance criteria to a task that has none.
    """
    if state not in TASK_STATES:
        raise DevlogError(f"Invalid state '{state}' — use one of {', '.join(repr(s) for s in TASK_STATES)}")
    if decision is not None and not DECISION_ID_RE.match(decision):
        raise DevlogError(f"Invalid decision ID '{decision}' — expected D<number>")
    reason = _one_line(reason or "")
    if reason and state not in ("!", "-"):
        raise DevlogError("reason is only allowed for states '!' (blocked) and '-' (cancelled)")
    if state == "!" and not reason:
        raise DevlogError("state '!' (blocked) requires reason")
    if state == "-" and not (reason or decision):
        raise DevlogError("state '-' (cancelled) requires reason or decision")
    tasks = parse_tasks(text)
    if task_id not in tasks:
        raise DevlogError(f"Task {task_id} not found")
    task = tasks[task_id]
    if ac and task.ac:
        raise DevlogError(f"{task_id} already has acceptance criteria — change them with patch_note")
    rest = TASK_RE.match(task.lines[0]).group(3) or ""
    m = _SUFFIX_RE.search(rest)
    description = rest[:m.start()]
    decisions = m.group(1).split(", ") if m.group(1) else []
    if decision and decision not in decisions:
        decisions.append(decision)
    line = f"- [{state}] {task_id} {description}".rstrip()
    if reason:
        line += f" — {'blocked' if state == '!' else 'cancelled'}: {reason}"
    if decisions:
        line += f" → {', '.join(decisions)}"
    lines = text.split("\n")
    idx = next(i for i, old in _unfenced(lines) if old == task.lines[0])
    lines[idx:idx + 1] = [line] + _ac_lines(ac)
    return layout_tasks("\n".join(lines), closed=task_id if task.state in OPEN_STATES else None)


# ── PROGRESS ────────────────────────────────────────────────────────────────

def _cell(value: str) -> str:
    return _one_line(value).replace("|", "\\|")


def append_log(text: str, today: str, tasks: list[str], summary: str, implementation: str) -> str:
    """Append a log row under today's date heading, creating the heading when needed."""
    if not tasks:
        raise DevlogError("tasks must list at least one task ID")
    for t in tasks:
        if not TASK_ID_RE.match(t):
            raise DevlogError(f"Invalid task ID '{t}' — expected T<number>")
    if not summary.strip() or not implementation.strip():
        raise DevlogError("summary and implementation are required")
    row = f"| {', '.join(tasks)} | {_cell(summary)} | {_cell(implementation)} |"
    last_date = None
    for _, line in _unfenced(text.splitlines()):
        m = DATE_HEADING_RE.match(line)
        if m:
            last_date = m.group(1)
    if last_date == today:
        body = text.rstrip("\n")
        if not body.splitlines()[-1].startswith("|"):
            body += "\n\n" + PROGRESS_HEADER
        return body + "\n" + row + "\n"
    return _append_block(text, f"## {today}\n{PROGRESS_HEADER}\n{row}")


# ── DECISIONS ───────────────────────────────────────────────────────────────

def parse_decisions(text: str) -> dict[str, tuple[int, str]]:
    """{decision_id: (line_index, status)}; raises on duplicate IDs."""
    out: dict[str, tuple[int, str]] = {}
    for i, line in _unfenced(text.splitlines()):
        m = DECISION_RE.match(line)
        if m:
            did = f"D{m.group(1)}"
            if did in out:
                raise DevlogError(f"Duplicate decision ID {did} — fix the note manually")
            out[did] = (i, m.group(4))
    return out


def next_decision_id(text: str) -> str:
    ids = [int(d[1:]) for d in parse_decisions(text)]
    return f"D{max(ids, default=0) + 1}"


def normalize_status(status: str) -> str:
    """Trim, lowercase and check a decision status; 'superseded by 9' -> 'superseded by D9'."""
    status = " ".join(status.split()).lower()
    m = re.fullmatch(r"superseded by d?([0-9]+)", status)
    if m:
        status = f"superseded by D{int(m.group(1))}"
    _check_status(status)
    return status


def _check_status(status: str) -> None:
    if not STATUS_RE.match(status):
        raise DevlogError(f"Invalid status '{status}' — use accepted, rejected or 'superseded by D<n>'")


def add_decision(text: str, today: str, title: str, context: str, decision: str,
                 rejected: list[str] | None = None, consequences: str | None = None,
                 tasks: list[str] | None = None, status: str = "accepted") -> tuple[str, str]:
    """Append a new decision entry; returns (new_text, decision_id)."""
    _check_status(status)
    if status.startswith("superseded"):
        raise DevlogError("a new decision cannot start as superseded")
    if not (title.strip() and context.strip() and decision.strip()):
        raise DevlogError("title, context and decision are required for a new decision")
    for t in tasks or []:
        if not TASK_ID_RE.match(t):
            raise DevlogError(f"Invalid task ID '{t}' — expected T<number>")
    did = next_decision_id(text)
    lines = [f"## {did} — {today} — {_one_line(title)}  [{status}]",
             f"Context:   {_one_line(context)}",
             f"Decision:  {_one_line(decision)}"]
    if rejected:
        lines.append("Rejected:")
        lines += [f"  - {_one_line(r)}" for r in rejected if r.strip()]
    if consequences:
        lines.append(f"Consequences: {_one_line(consequences)}")
    if tasks:
        lines.append(f"Tasks: {', '.join(tasks)}")
    return _append_block(text, "\n".join(lines)), did


def set_decision_status(text: str, decision_id: str, status: str) -> str:
    _check_status(status)
    decisions = parse_decisions(text)
    if decision_id not in decisions:
        raise DevlogError(f"Decision {decision_id} not found")
    if status == f"superseded by {decision_id}":
        raise DevlogError("a decision cannot supersede itself")
    if status.startswith("superseded"):
        check_known([status.split()[-1]], decisions, "DECISIONS")
    lines = text.splitlines()
    idx, _ = decisions[decision_id]
    m = DECISION_RE.match(lines[idx])
    lines[idx] = f"## {decision_id} — {m.group(2)} — {m.group(3)}  [{status}]"
    return "\n".join(lines) + "\n"


# ── Overview (dev_status) — tolerant readers, never raise on a damaged note ──

_LEADING_IDS_RE = re.compile(r"^[-*+] (?:\[.\] )?[*_`]*(T\d+(?:[*_`]*(?:\s*[,;/&+–-]\s*|\s+(?:and|a)\s+)[*_`]*T\d+)*)")
_UPDATED_RE = re.compile(r"^_?Updated:\s*(\d{4}-\d{2}-\d{2})(?!\d)")


def _valid_date(value: str) -> str | None:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def updated_date(status: str) -> str | None:
    """Date of the `_Updated:` line of STATUS; None when missing or unreadable."""
    for _, line in _unfenced(status.splitlines()):
        m = _UPDATED_RE.match(line)
        if m:
            return _valid_date(m.group(1))
    return None


def progress_rows(progress: str) -> list[tuple[str | None, str]]:
    """(date, table row) of every PROGRESS entry in file order; date None when missing or unreadable."""
    rows: list[tuple[str | None, str]] = []
    day = None
    for _, line in _unfenced(progress.splitlines()):
        if line.startswith("## "):
            m = DATE_HEADING_RE.match(line)
            day = _valid_date(m.group(1)) if m else None
        elif line.startswith("|") and line not in PROGRESS_HEADER.split("\n") and not re.fullmatch(r"[|\s:-]+", line):
            rows.append((day, line))
    return rows


def last_progress_date(progress: str) -> str | None:
    days = [_valid_date(m.group(1)) for _, line in _unfenced(progress.splitlines())
            if (m := DATE_HEADING_RE.match(line))]
    return max((d for d in days if d), default=None)


def decision_ranges(raw: str) -> list[tuple[str, int, int]]:
    """(heading without '## ', offset, limit) per decision; 0-based lines of the whole file as read_note counts them."""
    lines = raw.splitlines()
    heads = [i for i, line in _unfenced(lines) if re.match(r"##? ", line)] + [len(lines)]
    out = []
    for start, end in zip(heads, heads[1:]):
        if DECISION_RE.match(lines[start]):
            while not lines[end - 1].strip():
                end -= 1
            out.append((lines[start][3:].rstrip(), start, end - start))
    return out


def duplicate_ids(ids: list[str]) -> list[str]:
    return [i for i, n in Counter(ids).items() if n > 1]


def note_ids(kind: str, text: str) -> list[str]:
    """All task / decision IDs of a TASK or DECISIONS body in file order, duplicates included."""
    if kind == "TASK":
        return [t.id for t in split_tasks(text)[1]]
    return [f"D{m.group(1)}" for _, line in _unfenced(text.splitlines()) if (m := DECISION_RE.match(line))]


def mismatches(status: str | None, tasks: list[Task], progress: str | None) -> list[str]:
    """Contradictions between STATUS and the other notes (None = missing note, nothing to compare)."""
    out = []
    if status is None:
        return out
    updated, last = updated_date(status), last_progress_date(progress or "")
    if updated and last and updated < last:
        out.append(f"STATUS was updated {updated} but the last PROGRESS entry is from {last}")
    listed: list[str] = []      # tasks an item of the section is about
    mentioned: set[str] = set()
    inside = False
    for _, line in _unfenced(status.splitlines()):
        if re.match(r"##? ", line):
            inside = line.strip().lower() == "## in progress"
        elif inside:
            mentioned.update(re.findall(r"\bT\d+\b", line))
            m = _LEADING_IDS_RE.match(line)
            listed += re.findall(r"T\d+", m.group(1)) if m else []
    states = {t.id: t.state for t in tasks}
    out += [f"{t.id} is [~] but is not listed under In progress in STATUS"
            for t in tasks if t.state == "~" and t.id not in mentioned]
    out += [f"{i} is listed as in progress but " + (f"is [{states[i]}]" if i in states else "is not in TASK")
            for i in dict.fromkeys(listed) if states.get(i) != "~"]
    return out
