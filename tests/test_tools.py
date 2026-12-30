"""Tool-level tests on a temporary vault — never point these at the production vault."""

import asyncio
import re
from datetime import date
from pathlib import Path

import frontmatter
import pytest
import yaml

from mimir import tools, usage
from mimir.config import Config


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self, **_):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def make_cfg(tmp_path):
    index_dir = tmp_path / "vault"
    write_dir = index_dir / "kb"
    write_dir.mkdir(parents=True, exist_ok=True)
    return Config(index_dir=index_dir, write_dir=write_dir, port=0, chroma_dir=tmp_path / "c", model="",
                  idle_timeout=0, sync_interval=0, log_level="INFO", log_file=tmp_path / "l",
                  max_log_mb=1, max_log_files=1, usage_log_file=tmp_path / "u", usage_log_detail="summary",
                  auth_token=None, bind_host="127.0.0.1", upgrade_check=False, upgrade_check_interval=0)


@pytest.fixture
def t(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "index_file", lambda *a, **k: None)
    cfg = make_cfg(tmp_path)
    mcp = FakeMCP()
    tools.register_tools(mcp, cfg, store=None, touch_fn=lambda: None)
    mcp.tools["write_dir"] = cfg.write_dir
    return mcp.tools


@pytest.fixture
def server(t, tmp_path):
    """The real TrackedFastMCP over the same vault as `t`."""
    mcp = usage.TrackedFastMCP("t")
    tools.register_tools(mcp, make_cfg(tmp_path), store=None, touch_fn=lambda: None)
    return mcp


def call(server, name, **args):
    return usage._result_text(asyncio.run(server.call_tool(name, args)))


def tree(t):
    """{path: content} of everything in write_dir, directories included."""
    root = t["write_dir"]
    return {str(p.relative_to(root)): p.read_text() if p.is_file() else None for p in root.rglob("*")}


def test_read_note_pagination(t):
    note = t["write_dir"] / "n.md"
    note.write_text("\n".join(f"line{i}" for i in range(1, 11)) + "\n")
    assert t["read_note"]("kb/n.md") == note.read_text()
    assert t["read_note"]("kb/n.md", limit=2) == "[lines 1–2 of 10]\nline1\nline2"
    assert t["read_note"]("kb/n.md", offset=8) == "[lines 9–10 of 10]\nline9\nline10"
    assert t["read_note"]("kb/n.md", offset=-3, limit=2) == "[lines 8–9 of 10]\nline8\nline9"
    assert t["read_note"]("kb/n.md", offset=-50, limit=1) == "[lines 1–1 of 10]\nline1"
    assert "beyond the end" in t["read_note"]("kb/n.md", offset=10)
    assert "positive" in t["read_note"]("kb/n.md", limit=0)


def test_dev_scaffold_and_flow(t):
    assert t["dev_task"]("demo", description="First", ac=["works"]) == \
        "Added T1 to kb/projects/demo/dev/TASK.md\nCreated new project 'demo' in kb/projects/demo/dev/"
    assert "Created" not in t["dev_task"]("demo", description="Second")
    dev = t["write_dir"] / "projects" / "demo" / "dev"
    assert sorted(p.name for p in dev.glob("*.md")) == ["DECISIONS.md", "PROGRESS.md", "STATUS.md", "TASK.md"]
    meta = yaml.safe_load((dev / ".mimir.yaml").read_text())
    assert meta["search_weight"] == 0.5
    assert (dev.parent / ".mimir.yaml").exists()
    post = frontmatter.load(str(dev / "TASK.md"))
    assert post["tags"] == ["dev-history", "demo"]

    assert t["dev_decision"]("demo", title="Use X", context="c", decision="X",
                             rejected=["Y — slow"], tasks=["T1"]).startswith("Added D1")
    assert t["dev_task"]("demo", id="T1", state="x", decision="D1").startswith("T1 set to [x]")
    assert t["dev_log"]("demo", ["T1"], "Done", "f.py").startswith("Logged T1")
    assert "- [x] T1 First → D1" in (dev / "TASK.md").read_text()
    assert "| T1 | Done | f.py |" in (dev / "PROGRESS.md").read_text()
    assert t["dev_decision"]("demo", id="D1", status="rejected").startswith("D1 status set")


def test_dev_errors(t):
    t["dev_task"]("demo", description="x")
    assert t["dev_task"]("Bad/Slug", description="x").startswith("Error")
    assert t["dev_task"]("..", description="x").startswith("Error")
    assert t["dev_task"]("demo", description="x", state="x").startswith("Error")
    assert t["dev_task"]("demo", id="T9", state="x").startswith("Error")
    assert t["dev_task"]("demo", id="T1").startswith("Error")
    assert t["dev_task"]("demo", id="T1", state="").startswith("Error")
    assert "unknown task" in t["dev_log"]("demo", ["T7"], "s", "i")
    assert t["dev_decision"]("demo", title="t").startswith("Error")
    assert not any(Path(t["write_dir"]).glob("projects/Bad*"))


def test_missing_project_is_never_created_by_accident(t):
    t["dev_task"]("demo", description="x")
    before = tree(t)
    for reply in (
        t["dev_log"]("demos", ["T1"], "s", "i"),
        t["dev_task"]("demos", id="T1", state="~"),
        t["dev_decision"]("demos", id="D1", status="rejected"),
    ):
        assert reply.startswith("Error:") and "Similar projects: demo." in reply and "dev_task(" in reply
    for reply in (
        t["dev_task"]("other", description="  "),
        t["dev_task"]("other"),
        t["dev_task"]("other", description="x", reason="r"),
        t["dev_decision"]("other", title="t"),
        t["dev_decision"]("other", title="t", context="c", decision="d", tasks=["T1"]),
    ):
        assert reply.startswith("Error:")
    assert tree(t) == before


def test_new_decision_starts_a_project(t):
    assert "Created new project 'demo'" in t["dev_decision"]("demo", title="t", context="c", decision="d")


def test_missing_notes_are_added_by_the_next_write(t):
    t["dev_task"]("demo", description="x")
    dev = t["write_dir"] / "projects/demo/dev"
    (dev / "PROGRESS.md").unlink()
    (dev / "STATUS.md").unlink()
    assert t["dev_log"]("demo", ["T7"], "s", "i").startswith("Error:")
    assert not (dev / "STATUS.md").exists()
    assert "Created" not in t["dev_log"]("demo", ["T1"], "s", "i")
    assert (dev / "STATUS.md").exists() and "| T1 | s | i |" in (dev / "PROGRESS.md").read_text()


def test_parameters_unusable_in_the_mode_change_nothing(t):
    t["dev_task"]("demo", description="x")
    t["dev_decision"]("demo", title="t", context="c", decision="d")
    before = tree(t)
    for reply in (
        t["dev_task"]("demo", description="y", reason="r"),
        t["dev_task"]("demo", description="y", decision="D1"),
        t["dev_task"]("demo", id="T1", state="~", description="y"),
        t["dev_task"]("demo", id="T1", state="~", reason="r"),
        t["dev_task"]("demo", id="T1", state="x", decision="D9"),
        t["dev_decision"]("demo", id="D1", status="rejected", title="y"),
        t["dev_decision"]("demo", id="D1", status="superseded by D9"),
        t["dev_decision"]("demo", title="t", context="c", decision="d", tasks="T9"),
    ):
        assert reply.startswith("Error:"), reply
    assert tree(t) == before


def test_unknown_parameter_is_refused(t, server):
    call(server, "dev_task", project="demo", description="x")
    before = tree(t)
    reply = call(server, "dev_task", project="demo", description="y", priority="high")
    assert reply.startswith("Error: unknown parameter(s) priority")
    assert "Allowed: project, id, description, ac, state, reason, decision" in reply
    assert usage.classify(reply) == "invalid_args"
    assert tree(t) == before


def test_text_and_numbers_through_the_server(t, server):
    task = t["write_dir"] / "projects/demo/dev/TASK.md"
    call(server, "dev_task", project=" Demo ", description="x", ac="- one\n- two, three")
    assert [line for line in task.read_text().splitlines() if "AC:" in line] == ["  - AC: one", "  - AC: two, three"]
    for _ in range(11):
        call(server, "dev_task", project="demo", description="y")
    assert call(server, "dev_log", project="demo", tasks="T1, t2 3", summary="s",
                implementation="i").startswith("Logged T1, T2, T3")
    assert call(server, "dev_log", project="demo", tasks=[4, "5"], summary="s",
                implementation="i").startswith("Logged T4, T5")
    assert call(server, "dev_task", project="demo", id=12, state="~").startswith("T12 set to [~]")
    call(server, "dev_decision", project="demo", title="t", context="c", decision="d", rejected="* a\n* b", tasks=1)
    assert "Rejected:\n  - a\n  - b\nTasks: T1" in task.with_name("DECISIONS.md").read_text()
    assert call(server, "dev_task", project="demo", id="12", state="x", decision=1).startswith("T12 set to [x]")


def test_every_dev_parameter_is_described(server):
    listed = [tool for tool in asyncio.run(server.list_tools()) if tool.name.startswith("dev_")]
    assert len(listed) >= 3
    for tool in listed:
        for name, schema in tool.inputSchema["properties"].items():
            assert schema.get("description"), f"{tool.name}.{name}"


def test_dev_task_transitions(t):
    def set_(**kw):
        return t["dev_task"]("demo", **kw)
    set_(description="a", ac=["works", "fast"])
    set_(description="b", state="in_progress")
    task = t["write_dir"] / "projects/demo/dev/TASK.md"
    assert "- [~] T2 b" in task.read_text()

    reply = set_(id="T1", state="done")
    assert reply.splitlines()[0] == "T1 set to [x] in kb/projects/demo/dev/TASK.md"
    assert "Warning: T1 was never in progress." in reply and "  - AC: works\n  - AC: fast" in reply
    assert "AC:" not in set_(id="T1", state="x")               # no transition
    assert "[ ]" in set_(id="T1", state=" ")
    assert "Reminder" not in set_(id="T1", state="wip")
    assert "Warning" not in set_(id="T1", state="x")

    assert "Reminder: rewrite STATUS" in set_(id="T2", state="blocked", reason="access")
    before = tree(t)
    assert set_(id="T1", state="~", ac="more").startswith("Error: T1 already has acceptance criteria")
    assert set_(id="T2", state="blocked").startswith("Error")
    assert set_(id="T2", state="cancelled").startswith("Error")
    assert tree(t) == before
    assert "  - AC: later" in set_(id="T2", state="x", ac="later")
    assert "- [x] T2 b\n  - AC: later" in task.read_text()


def test_dev_log_warns_about_todo_tasks(t):
    t["dev_task"]("demo", description="a")
    t["dev_task"]("demo", description="b", state="wip")
    reply = t["dev_log"]("demo", ["T1", "T2"], "s", "i")
    assert "Warning: still [ ] in TASK: T1 —" in reply
    assert "| T1, T2 | s | i |" in (t["write_dir"] / "projects/demo/dev/PROGRESS.md").read_text()
    reply = t["dev_log"]("demo", ["T2"], "s", "i")
    assert "Warning" not in reply
    assert reply.splitlines()[-1].startswith("Reminder: rewrite STATUS (kb/projects/demo/dev/STATUS.md)")


def test_dev_decision_status(t):
    for title in ("a", "b"):
        t["dev_decision"]("demo", title=title, context="c", decision="d")
    note = t["write_dir"] / "projects/demo/dev/DECISIONS.md"
    assert note.read_text().count("[accepted]") == 2
    before = tree(t)
    for status in (None, "", "done", "superseded by D1", "superseded by D9"):
        assert t["dev_decision"]("demo", id="D1", status=status).startswith("Error:")
    assert t["dev_decision"]("demo", title="t", context="c", decision="d", status="superseded by D1").startswith("Error:")
    assert tree(t) == before
    assert t["dev_decision"]("demo", id=1, status="superseded by D2").startswith("D1 status set to [superseded by D2]")


def test_dev_status(t):
    for i, state in enumerate(["todo", "wip", "todo", "wip"], 1):
        t["dev_task"]("demo", description=f"task{i}", ac=[f"ac{i}"], state=state)
    t["dev_task"]("demo", id=3, state="!", reason="r")
    for title in ("first", "second", "third"):
        t["dev_decision"]("demo", title=title, context="c", decision="d", rejected=["a", "b"])
    for i in range(7):
        t["dev_log"]("demo", "T2", f"row{i}", "i")
    dev = t["write_dir"] / "projects/demo/dev"
    before = tree(t)
    reply = t["dev_status"]("Demo")
    assert reply.startswith("=== MISMATCH ===\n- T2 is [~] but is not listed")
    assert "author: mimir" not in reply and "kb/projects/demo/dev/STATUS.md" in reply
    tasks = reply[reply.index("=== OPEN TASKS"):reply.index("=== DECISIONS")]
    assert re.findall(r"task\d|ac\d", tasks) == ["task2", "ac2", "task4", "ac4", "task3", "ac3", "task1", "ac1"]
    assert re.findall(r"row\d", reply) == ["row2", "row3", "row4", "row5", "row6"]
    ranges = re.findall(r"^- D(\d) .*\(offset=(\d+), limit=(\d+)\)$", reply, re.MULTILINE)
    assert len(ranges) == 3
    for (num, offset, limit), title in zip(ranges, ("first", "second", "third")):
        lines = t["read_note"]("kb/projects/demo/dev/DECISIONS.md", int(offset), int(limit)).splitlines()[1:]
        assert lines[0].startswith(f"## D{num} — ") and title in lines[0] and lines[-1] == "  - b"
        assert sum(line.startswith("## ") for line in lines) == 1
    assert tree(t) == before

    status = dev / "STATUS.md"
    status.write_text(status.read_text().replace("## In progress\n", "## In progress\n- T2 x\n- T4 y\n"))
    assert t["dev_status"]("demo").startswith("=== STATUS")
    # an old file without sections gives the same tasks
    task = dev / "TASK.md"
    task.write_text(task.read_text().replace("## Open\n\n", "").replace("## Archive\n", ""))
    assert tasks in t["dev_status"]("demo")


def test_dev_status_missing_parts(t):
    t["dev_task"]("demo", description="x")
    dev = t["write_dir"] / "projects/demo/dev"
    for kind in ("STATUS", "PROGRESS", "DECISIONS"):
        (dev / f"{kind}.md").unlink()
    before = tree(t)
    reply = t["dev_status"]("demo")
    assert reply.count("(missing)") == 3 and "- [ ] T1 x" in reply
    assert "Similar projects: demo" in t["dev_status"]("demmo")
    assert tree(t) == before


DEV = "kb/projects/demo/dev/"


@pytest.fixture
def demo(t):
    """A project with T1, T2, D1 and one PROGRESS row."""
    t["dev_task"]("demo", description="a")
    t["dev_task"]("demo", description="b")
    t["dev_decision"]("demo", title="t", context="c", decision="d")
    t["dev_log"]("demo", "T1", "s", "i")
    return t


@pytest.fixture
def lock_probe(demo, monkeypatch):
    """Records whether _dev_lock was held at each index_file call (made right after the write)."""
    fn = demo["dev_log"]
    lock = fn.__closure__[fn.__code__.co_freevars.index("_dev_lock")].cell_contents
    held = []
    monkeypatch.setattr(tools, "index_file", lambda *a, **k: held.append(lock.locked()))
    return held


def test_edit_note_protects_dev_history(demo, lock_probe):
    before = tree(demo)
    for kind, tool in (("TASK", "dev_task"), ("PROGRESS", "dev_log"), ("DECISIONS", "dev_decision")):
        reply = demo["edit_note"](f"{DEV}{kind}.md", "x")
        assert reply.startswith("Error:") and tool in reply and "patch_note" in reply and "force=True" in reply
    assert tree(demo) == before
    reply = demo["edit_note"](DEV + "TASK.md", "- [ ] T2 b\n- [ ] T3 c\n- [ ] T3 d\n", force=True)
    assert "no longer in the note: T1\n" in reply and reply.endswith("duplicate IDs: T3")
    assert "no longer in the note: D1" in demo["edit_note"](DEV + "DECISIONS.md", "x", force=True)
    assert demo["edit_note"](DEV + "PROGRESS.md", "x", force=True) == f"Updated: {DEV}PROGRESS.md"
    assert lock_probe == [True] * 3


def test_edit_status_warnings(demo, lock_probe):
    today = f"_Updated: {date.today().isoformat()}_\n"
    path = DEV + "STATUS.md"
    assert demo["edit_note"](path, today) == f"Updated: {path}"
    assert demo["edit_note"](path, today + "x\n" * 34) == f"Updated: {path}"
    assert "36 lines" in demo["edit_note"](path, today + "x\n" * 35)
    assert "_Updated: is missing" in demo["edit_note"](path, "# Status")
    assert "_Updated: is 2020-01-01" in demo["edit_note"](path, "_Updated: 2020-01-01_")
    assert lock_probe == [True] * 5


def test_edit_note_drops_repeated_frontmatter(t):
    t["add_note"]("kb/n.md", ["a"], "me", "# Title\n\ntext")
    note = t["write_dir"] / "n.md"
    before = note.read_text()
    reply = t["edit_note"]("kb/n.md", t["read_note"]("kb/n.md").replace("- a", "- changed"))
    assert "frontmatter" in reply and note.read_text() == before
    for body in ("---\n\ntext\n\n---\nmore", "---\njust text\n---\nmore", "---\n: [bad\n---\nmore"):
        assert t["edit_note"]("kb/n.md", body) == "Updated: kb/n.md"
        assert frontmatter.load(str(note)).content == body


def test_patch_note_on_dev_history_uses_the_lock(demo, lock_probe):
    assert demo["patch_note"](DEV + "TASK.md", "T1 a", "T1 better").startswith("Patched 1")
    assert lock_probe == [True]


def test_dev_notes_are_created_only_by_dev_tools(demo):
    before = tree(demo)
    for kind in ("STATUS", "TASK", "PROGRESS", "DECISIONS"):
        reply = demo["add_note"](f"kb/projects/new/dev/{kind}.md", [], "me", "x")
        assert reply.startswith("Error:") and "dev_task(" in reply
        reply = demo["read_note"](f"kb/projects/demoo/dev/{kind}.md")
        assert reply.startswith("Note not found") and "Similar projects: demo" in reply and "dev_task(" in reply
    assert tree(demo) == before
    (demo["write_dir"] / "projects/demo/dev/STATUS.md").unlink()
    assert "Project 'demo' exists" in demo["read_note"](DEV + "STATUS.md")
    assert demo["read_note"]("kb/other.md") == "Note not found: kb/other.md"
    assert demo["add_note"]("kb/projects/new/STATUS.md", [], "me", "x").startswith("Saved")


def test_move_note_refuses_an_existing_target(t):
    for name in "ab":
        t["add_note"](f"kb/{name}.md", [], "me", name)
    before = tree(t)
    reply = t["move_note"]("kb/a.md", "kb/b.md")
    assert usage.classify(reply) == "conflict" and tree(t) == before
