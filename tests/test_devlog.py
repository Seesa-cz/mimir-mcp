"""Tests for mimir.devlog — pure parse/render functions of the dev history format."""

import pytest

from mimir import devlog
from mimir.devlog import DevlogError

TASKS = """# Tasks — demo

- [x] T1 First task → D1
- [ ] T3 Third task
  - AC: works

```
- [ ] T99 inside a code fence
```
"""


def test_check_slug():
    devlog.check_slug("mimir-mcp")
    for bad in ("Mimir", "../x", "", "-x", "a/b"):
        with pytest.raises(DevlogError):
            devlog.check_slug(bad)


def test_parse_tasks_ignores_fences_and_gaps():
    tasks = devlog.parse_tasks(TASKS)
    assert set(tasks) == {"T1", "T3"}
    assert tasks["T1"].state == "x"
    assert devlog.next_task_id(TASKS) == "T4"


def test_parse_tasks_duplicate_id():
    with pytest.raises(DevlogError, match="Duplicate"):
        devlog.parse_tasks("- [ ] T1 a\n- [x] T1 b\n")


def test_add_task_with_ac():
    text, tid = devlog.add_task(TASKS, "New  task\nwrapped", ["crit one", " "])
    assert tid == "T4"
    assert "- [ ] T4 New task wrapped\n  - AC: crit one\n\n## Archive\n" in text


def test_add_task_to_skeleton():
    text, tid = devlog.add_task(devlog.skeleton("TASK", "demo", "2026-11-02"), "x")
    assert tid == "T1"
    assert text == "# Tasks — demo\n\n## Open\n\n- [ ] T1 x\n\n## Archive\n"


def test_add_task_requires_description():
    with pytest.raises(DevlogError):
        devlog.add_task(TASKS, "  ")


def test_set_task_state_blocked_then_done_keeps_decision():
    text = devlog.set_task_state(TASKS, "T1", "!", reason="needs access")
    assert "- [!] T1 First task — blocked: needs access → D1" in text
    text = devlog.set_task_state(text, "T1", "x", decision="D2")
    assert "- [x] T1 First task → D1, D2" in text


def test_set_task_state_cancelled():
    text = devlog.set_task_state(TASKS, "T3", "-", reason="obsolete")
    assert "- [-] T3 Third task — cancelled: obsolete" in text
    assert "  - AC: works" in text


@pytest.mark.parametrize("kwargs", [
    dict(task_id="T3", state="?"),
    dict(task_id="T3", state="!"),
    dict(task_id="T3", state="-"),
    dict(task_id="T3", state="x", reason="why"),
    dict(task_id="T3", state="x", decision="7"),
    dict(task_id="T99", state="x"),
])
def test_set_task_state_invalid(kwargs):
    with pytest.raises(DevlogError):
        devlog.set_task_state(TASKS, **kwargs)


def test_append_log_creates_and_reuses_heading():
    text = devlog.skeleton("PROGRESS", "demo", "2026-11-01")
    text = devlog.append_log(text, "2026-11-01", ["T1"], "Did a | b", "f.py: x")
    text = devlog.append_log(text, "2026-11-01", ["T2", "T3"], "Next", "g.py")
    text = devlog.append_log(text, "2026-11-02", ["T4"], "Other\nday", "h.py")
    assert text.count("## 2026-11-01") == 1
    assert text.count(devlog.PROGRESS_HEADER) == 2
    assert "| T1 | Did a \\| b | f.py: x |\n| T2, T3 | Next | g.py |" in text
    assert text.endswith("## 2026-11-02\n" + devlog.PROGRESS_HEADER + "\n| T4 | Other day | h.py |\n")


def test_append_log_invalid():
    with pytest.raises(DevlogError):
        devlog.append_log("", "2026-11-02", [], "s", "i")
    with pytest.raises(DevlogError):
        devlog.append_log("", "2026-11-02", ["42"], "s", "i")
    with pytest.raises(DevlogError):
        devlog.append_log("", "2026-11-02", ["T1"], " ", "i")


def test_add_decision_and_status():
    text = devlog.skeleton("DECISIONS", "demo", "2026-11-02")
    text, did = devlog.add_decision(text, "2026-11-02", "Use X", "ctx", "X",
                                    rejected=["Y — slow"], consequences="c", tasks=["T1"])
    assert did == "D1"
    assert "## D1 — 2026-11-02 — Use X  [accepted]\nContext:   ctx\nDecision:  X\nRejected:\n  - Y — slow\n" in text
    text, did = devlog.add_decision(text, "2026-11-03", "Tried Z", "ctx", "Z", status="rejected")
    assert did == "D2"
    assert devlog.parse_decisions(text) == {"D1": (2, "accepted"), "D2": (10, "rejected")}
    text = devlog.set_decision_status(text, "D1", "superseded by D2")
    assert "## D1 — 2026-11-02 — Use X  [superseded by D2]" in text


@pytest.mark.parametrize("args", [
    ("", "c", "d"),
    ("t", "c", ""),
])
def test_add_decision_requires_fields(args):
    with pytest.raises(DevlogError):
        devlog.add_decision("", "2026-11-02", *args)


def test_decision_status_invalid():
    text, _ = devlog.add_decision("", "2026-11-02", "t", "c", "d")
    with pytest.raises(DevlogError):
        devlog.add_decision(text, "2026-11-02", "t", "c", "d", status="superseded by D1")
    for status in ("done", "superseded by D1"):
        with pytest.raises(DevlogError):
            devlog.set_decision_status(text, "D1", status)
    with pytest.raises(DevlogError):
        devlog.set_decision_status(text, "D5", "rejected")


def test_normalize_inputs():
    assert devlog.normalize_slug("  Mimir-MCP ") == "mimir-mcp"
    assert [devlog.normalize_id(v, "T") for v in (12, "12", "t12", " T12 ")] == ["T12"] * 4
    assert devlog.normalize_id("d5", "D") == "D5"
    for bad in ("", "D5", "T", "x1", True):
        with pytest.raises(DevlogError):
            devlog.normalize_id(bad, "T")
    assert devlog.split_ids("T1, t2 3;4\n5", "T") == ["T1", "T2", "T3", "T4", "T5"]
    assert devlog.split_ids([1, "T2, T1"], "T") == ["T1", "T2"]
    assert devlog.split_lines("- one\n* two, three\n\n•four\n-\n-5 deg") == ["one", "two, three", "four", "-5 deg"]
    assert devlog.normalize_status(" Superseded by 9") == "superseded by D9"


def test_similar_slugs():
    known = ["mimir", "mujcad", "mydraw.cld", "notwik"]
    assert devlog.similar_slugs("mimir-mcp", known) == ["mimir"]
    assert devlog.similar_slugs("notwick", known) == ["notwik"]
    assert devlog.similar_slugs("zzz", known) == []


MESSY = """# Tasks — demo

Intro text

- [x] T2 second
  - AC: two

  loose note of T2
- [ ] T10 ten
  ```
- [ ] T98 fenced inside T10
  ```
## Notes
free text
  indented under free text
- [-] T1 first — cancelled: no
- [~] T3 three

~~~
- [ ] T99 fenced

- [x] T97 fenced
~~~
- plain bullet
"""


def test_layout_sorts_and_loses_nothing():
    text = devlog.layout_tasks(MESSY)
    assert text == """# Tasks — demo

Intro text

## Notes
free text
  indented under free text

~~~
- [ ] T99 fenced

- [x] T97 fenced
~~~
- plain bullet

## Open

- [~] T3 three
- [ ] T10 ten
  ```
- [ ] T98 fenced inside T10
  ```

## Archive

- [x] T2 second
  - AC: two

  loose note of T2
- [-] T1 first — cancelled: no
"""
    assert devlog.layout_tasks(text) == text
    assert sorted(filter(str.strip, text.splitlines())) == \
        sorted([*filter(str.strip, MESSY.splitlines()), "## Open", "## Archive"])


def test_close_and_reopen_moves_the_whole_task():
    text = devlog.layout_tasks("- [ ] T1 a\n- [~] T2 b\n  - AC: works\n    detail\n- [ ] T3 c\n- [x] T4 d\n")
    closed = devlog.set_task_state(text, "T2", "x")
    assert closed.endswith("## Archive\n\n- [x] T4 d\n- [x] T2 b\n  - AC: works\n    detail\n")
    assert devlog.set_task_state(closed, "T2", "~") == text


def test_hand_edited_states_are_filed():
    text = "## Open\n\n- [x] T1 a\n- [ ] T2 b\n\n## Archive\n\n- [x] T3 c\n- [ ] T4 d\n"
    text = devlog.set_task_state(text, "T2", "x")
    assert text == "## Open\n\n- [ ] T4 d\n\n## Archive\n\n- [x] T3 c\n- [x] T1 a\n- [x] T2 b\n"


def test_unclosed_fence_is_refused():
    with pytest.raises(DevlogError, match="unclosed"):
        devlog.add_task("- [ ] T1 a\n```\ncode\n", "b")


def test_normalize_state():
    for alias, char in devlog.STATE_ALIASES.items():
        assert devlog.normalize_state(alias.upper()) == char
    for char in (*devlog.TASK_STATES, "X"):
        assert devlog.normalize_state(char) == char.lower()
    for bad in ("", "?", "finished"):
        with pytest.raises(DevlogError):
            devlog.normalize_state(bad)


def test_mismatches():
    tasks = devlog.split_tasks("- [~] T1 a\n- [~] T2 b\n- [!] T4 d — blocked: x\n- [ ] T5 e\n")[1]
    status = ("_Updated: 2026-11-01_\n\n## Works\n- T5 not here\n\n## In progress\n- T1 a — then T5\n"
              "- **T4**, T9 d\n\n## Next step\n- T2\n")
    assert devlog.mismatches(status, tasks, "## 2026-11-02\n") == [
        "STATUS was updated 2026-11-01 but the last PROGRESS entry is from 2026-11-02",
        "T2 is [~] but is not listed under In progress in STATUS",
        "T4 is listed as in progress but is [!]",
        "T9 is listed as in progress but is not in TASK",
    ]
    assert devlog.mismatches("## In progress\n- T1, T2 a\n", tasks, "## 2026-11-02\n") == []
    assert devlog.mismatches(None, tasks, None) == []


def test_unreadable_dates():
    assert devlog.updated_date("_Updated: 2026-13-45_") is None
    assert devlog.updated_date("# S\n\n_Updated: 2026-11-02_") == "2026-11-02"
    rows = devlog.progress_rows(f"## 2026-13-45\n{devlog.PROGRESS_HEADER}\n| T1 | a | b |\n")
    assert rows == [(None, "| T1 | a | b |")]
