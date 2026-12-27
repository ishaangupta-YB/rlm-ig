from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import rlm_ig as rlm
from rlm_ig.models.scripted import Scripted
from rlm_ig.session import STATE_VERSION

from helpers import block, run_async


def task_of(turn) -> str:
    return re.search(r"## Task\n\n(.*?)(?:\n\n|$)", turn.first, re.S).group(1).strip()


def by_task(programs: dict[str, str]) -> Scripted:
    """A model that runs the program registered for the task it was given, then stops."""

    def script(turn):
        return block(programs[task_of(turn)])

    return Scripted(script)


@pytest.fixture
def make(cfg):
    """Build sessions over a task-keyed scripted model, closing them at the end."""
    opened = []

    def _make(programs, **kwargs):
        model = by_task(programs)
        session = rlm.Session(model=model, config=cfg, **kwargs)
        opened.append(session)
        return session, model

    yield _make
    for session in opened:
        session.close()


def worker_count() -> int:
    """Workers of this process. Other runs on the machine have theirs."""
    if os.name != "posix":
        pytest.skip("needs ps")
    out = subprocess.run(["ps", "-ewwo", "ppid,args"], capture_output=True, text=True).stdout
    return sum("rlm-worker" in line and line.split()[0] == str(os.getpid()) for line in out.splitlines()[1:])


# ---------------------------------------------------------------- persistence


def test_variables_persist_across_runs(make):
    session, _ = make({"set": "counter = 41\nsubmit('set')", "read": "submit(counter + 1)"})
    session.run("set")
    assert session.run("read").answer == 42


def test_functions_persist_across_runs(make):
    session, _ = make(
        {
            "define": "def double(x):\n    return x * 2\n\nsubmit('ok')",
            "use": "submit(double(21))",
        }
    )
    session.run("define")
    assert session.run("use").answer == 42


def test_each_run_starts_a_fresh_conversation(make):
    session, model = make({"a": "submit(1)", "b": "submit(2)"})
    session.run("a")
    session.run("b")
    assert [t.index for t in model.turns] == [0, 0]


def test_first_run_has_no_session_notes(make):
    session, model = make({"a": "submit(1)"})
    session.run("a")
    assert "Earlier in this session" not in model.turns[0].first


def test_second_run_gets_earlier_task_answer_and_variable_inventory(make):
    session, model = make({"load data": "rows = [1, 2, 3]\nsubmit('loaded 3 rows')", "use data": "submit(sum(rows))"})
    session.run("load data")
    session.run("use data")
    first = model.turns[1].first
    assert "## Earlier in this session" in first
    assert "Earlier tasks and their answers:" in first
    assert "1. load data" in first and "-> loaded 3 rows" in first
    assert "Variables and functions defined so far:" in first
    assert re.search(r"rows \(list\): \[1, 2, 3\]", first)
    assert "## Task\n\nuse data" in first


def test_notes_number_every_earlier_task(make):
    session, model = make({"one": "n = 1\nsubmit('a1')", "two": "submit('a2')", "three": "submit('a3')"})
    for task in ("one", "two", "three"):
        session.run(task)
    first = model.turns[2].first
    assert "1. one" in first and "-> a1" in first and "2. two" in first and "-> a2" in first


def test_history_records_task_status_and_answer(make):
    session, _ = make({"a": "submit({'k': 1})"})
    session.run("a")
    assert session.history == [{"task": "a", "status": "ok", "answer": '{"k": 1}'}]


def test_a_failed_run_is_recorded_without_an_answer(make, cfg):
    session = rlm.Session(model=Scripted([block("x = 1")] * 3), config=cfg.replace(max_steps=2))
    try:
        result = session.run("never submits")
    finally:
        session.close()
    assert result.status == "failed"
    assert session.history == [{"task": "never submits", "status": "failed", "answer": None}]


def test_notes_show_a_marker_for_an_earlier_failed_task(cfg):
    def script(turn):
        if task_of(turn) == "fails":
            return block("x = 1")
        return block("submit('fine')")

    model = Scripted(script)
    with rlm.Session(model=model, config=cfg.replace(max_steps=1)) as session:
        session.run("fails")
        session.run("fine")
    assert "-> (failed)" in model.turns[-1].first


def test_older_history_is_trimmed_in_the_notes(make, monkeypatch):
    from rlm_ig import session as session_module

    monkeypatch.setattr(session_module, "HISTORY_SHOWN", 2)
    session, model = make({f"task {i}": f"submit({i})" for i in range(4)})
    for i in range(4):
        session.run(f"task {i}")
    first = model.turns[3].first
    assert "(1 older task(s) not shown)" in first
    assert "1. task 0" not in first and "2. task 1" in first and "3. task 2" in first


def test_variables_lists_name_type_and_preview(make):
    session, _ = make({"set": "name = 'hello'\nitems = [1, 2]\nsubmit(0)"})
    session.run("set")
    rows = {row["name"]: row for row in session.variables()}
    assert rows["name"]["type"] == "str" and "hello" in rows["name"]["preview"]
    assert rows["items"]["type"] == "list"


def test_variables_is_empty_for_a_fresh_session(make):
    session, _ = make({})
    assert session.variables() == []


# -------------------------------------------------------------------- context


def test_context_given_on_the_first_run_is_visible(make):
    session, _ = make({"len": "submit(len(context))"})
    assert session.run("len", context="abcde").answer == 5


def test_omitting_context_keeps_the_previous_one(make):
    session, _ = make({"first": "submit(context)", "second": "submit(context)"})
    session.run("first", context=[1, 2, 3])
    assert session.run("second").answer == [1, 2, 3]


def test_passing_a_new_context_replaces_the_old_one(make):
    session, _ = make({"first": "submit(context)", "second": "submit(context)", "third": "submit(context)"})
    session.run("first", context="old")
    assert session.run("second", context="new").answer == "new"
    assert session.run("third").answer == "new"


def test_new_context_is_described_in_the_first_message(make):
    session, model = make({"first": "submit(1)", "second": "submit(2)"})
    session.run("first", context="x" * 10)
    session.run("second", context={"a": 1, "b": 2})
    assert "context: str" in model.turns[0].first
    assert "context: dict, 2 keys" in model.turns[1].first


# -------------------------------------------------------------------- on disk


def test_path_saves_after_each_run(make, tmp_path):
    path = tmp_path / "state" / "s.json"
    session, _ = make({"a": "x = 1\nsubmit('a')", "b": "y = 2\nsubmit('b')"}, path=path)
    session.run("a")
    saved = json.loads(path.read_text())
    assert saved["version"] == STATE_VERSION and [h["task"] for h in saved["history"]] == ["a"]
    session.run("b")
    assert [h["task"] for h in json.loads(path.read_text())["history"]] == ["a", "b"]
    assert not (tmp_path / "state" / "s.json.tmp").exists()


def test_no_file_is_written_without_a_path(make, tmp_path, monkeypatch):
    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)
    session, _ = make({"a": "submit(1)"})
    session.run("a")
    assert list(here.iterdir()) == []


def test_a_new_session_on_the_same_path_restores_variables_functions_and_history(make, tmp_path):
    path = tmp_path / "s.json"
    first, _ = make(
        {
            "build": "table = {'x': 10}\ndef scale(v):\n    return v * table['x']\n\nsubmit('built')",
        },
        path=path,
    )
    first.run("build")
    first.close()

    second, model = make({"reuse": "submit([scale(4), table])"}, path=path)
    assert second.run("reuse").answer == [40, {"x": 10}]
    assert [h["task"] for h in second.history] == ["build", "reuse"]
    notes = model.turns[0].first
    assert "1. build" in notes and "-> built" in notes
    assert "table (dict)" in notes and "scale" in notes


def test_the_restored_context_is_still_there(make, tmp_path):
    path = tmp_path / "s.json"
    first, _ = make({"a": "submit(1)"}, path=path)
    first.run("a", context={"k": "v"})
    first.close()
    second, _ = make({"b": "submit(context)"}, path=path)
    assert second.run("b").answer == {"k": "v"}


def test_save_can_be_called_explicitly(make, tmp_path):
    path = tmp_path / "s.json"
    session, _ = make({"a": "submit(1)"}, path=path)
    session.run("a")
    path.unlink()
    session.save()
    assert path.is_file()


def test_save_without_a_path_is_a_no_op(make):
    session, _ = make({"a": "submit(1)"})
    session.run("a")
    session.save()  # must not raise


UNPICKLABLE = "import threading\nlock = threading.Lock()\nkeep = 5\nsubmit('ok')"


def test_unpicklable_values_are_reported_as_skipped_when_saving(make, tmp_path):
    path = tmp_path / "s.json"
    session, _ = make({"a": UNPICKLABLE}, path=path)
    session.run("a")
    assert "lock" in session.skipped and "keep" not in session.skipped
    assert "lock" in json.loads(path.read_text())["state"]["skipped"]


def test_skipped_values_are_dropped_on_restore_and_mentioned_in_the_notes(make, tmp_path):
    path = tmp_path / "s.json"
    first, _ = make({"a": UNPICKLABLE}, path=path)
    first.run("a")
    first.close()
    second, model = make({"b": "submit(keep)"}, path=path)
    assert [row["name"] for row in second.variables()] == ["keep"]  # opens the session and restores it
    assert "lock" in second.skipped
    assert second.run("b").answer == 5
    assert "Not carried over from the saved session: lock" in model.turns[0].first


def test_a_snapshot_over_the_size_limit_skips_the_big_value(make, tmp_path):
    path = tmp_path / "s.json"
    session, _ = make({"a": "big = 'x' * 100000\nsmall = 1\nsubmit('ok')"}, path=path, max_snapshot_bytes=1000)
    session.run("a")
    assert "big" in session.skipped and "small" not in session.skipped


def test_corrupt_session_file_raises_rlm_error(make, tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{not json at all")
    session, _ = make({"a": "submit(1)"}, path=path)
    with pytest.raises(rlm.RlmError, match="could not read the session file"):
        session.run("a")


def test_wrong_version_session_file_raises_rlm_error(make, tmp_path):
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"version": STATE_VERSION + 1, "history": [], "state": {}}))
    session, _ = make({"a": "submit(1)"}, path=path)
    with pytest.raises(rlm.RlmError, match="incompatible version"):
        session.run("a")


def test_session_file_without_a_version_raises_rlm_error(make, tmp_path):
    path = tmp_path / "s.json"
    path.write_text("{}")
    session, _ = make({"a": "submit(1)"}, path=path)
    with pytest.raises(rlm.RlmError, match="incompatible version"):
        session.run("a")


def test_a_corrupt_file_is_left_untouched(make, tmp_path):
    path = tmp_path / "s.json"
    path.write_text("garbage")
    session, _ = make({"a": "submit(1)"}, path=path)
    with pytest.raises(rlm.RlmError):
        session.run("a")
    assert path.read_text() == "garbage"


# ---------------------------------------------------------------------- async


def test_async_with_and_arun(cfg):
    async def go():
        model = by_task({"set": "v = 3\nsubmit('set')", "read": "submit(v * 2)"})
        async with rlm.Session(model=model, config=cfg) as session:
            await session.arun("set")
            result = await session.arun("read")
            rows = await session.avariables()
        return result.answer, [row["name"] for row in rows]

    answer, names = run_async(go())
    assert answer == 6 and names == ["v"]


def test_async_runs_on_one_session_are_serialised(cfg):
    async def go():
        import asyncio

        model = by_task({"a": "n = 1\nsubmit('a')", "b": "n += 1\nsubmit(n)"})
        async with rlm.Session(model=model, config=cfg) as session:
            first, second = await asyncio.gather(session.arun("a"), session.arun("b"))
        return first.answer, second.answer

    assert run_async(go()) == ("a", 2)


def test_async_save_and_restore(cfg, tmp_path):
    path = tmp_path / "s.json"

    async def go():
        async with rlm.Session(model=by_task({"a": "z = 7\nsubmit(1)"}), config=cfg, path=path) as session:
            await session.arun("a")
        async with rlm.Session(model=by_task({"b": "submit(z)"}), config=cfg, path=path) as session:
            return (await session.arun("b")).answer

    assert run_async(go()) == 7


def test_sync_run_inside_a_running_loop_raises_rlm_error(cfg):
    async def go():
        session = rlm.Session(model=by_task({"a": "submit(1)"}), config=cfg)
        with pytest.raises(rlm.RlmError, match="a-prefixed"):
            session.run("a")
        with pytest.raises(rlm.RlmError, match="blocks"):
            session.variables()
        await session.aclose()

    run_async(go())


def test_rejected_sync_call_leaves_no_unawaited_coroutine_warning(cfg, recwarn):
    async def go():
        session = rlm.Session(model=by_task({"a": "submit(1)"}), config=cfg)
        with pytest.raises(rlm.RlmError):
            session.run("a")

    run_async(go())
    assert not [w for w in recwarn if "never awaited" in str(w.message)]


# -------------------------------------------------------------------- cleanup


def test_no_worker_processes_are_left_after_close(cfg):
    before = worker_count()
    session = rlm.Session(model=by_task({"a": "submit(1)"}), config=cfg)
    session.run("a")
    assert worker_count() == before + 1  # the session's REPL stays alive between runs
    session.close()
    assert worker_count() == before


def test_context_manager_closes_the_worker(cfg):
    before = worker_count()
    with rlm.Session(model=by_task({"a": "submit(1)"}), config=cfg) as session:
        session.run("a")
    assert worker_count() == before


def test_async_context_manager_closes_the_worker(cfg):
    before = worker_count()

    async def go():
        async with rlm.Session(model=by_task({"a": "submit(1)"}), config=cfg) as session:
            await session.arun("a")

    run_async(go())
    assert worker_count() == before


def test_close_before_any_run_is_harmless(cfg):
    session = rlm.Session(model=by_task({}), config=cfg)
    session.close()
    session.close()


def test_closing_twice_after_a_run_is_harmless(cfg):
    session = rlm.Session(model=by_task({"a": "submit(1)"}), config=cfg)
    session.run("a")
    session.close()
    session.close()


def test_a_closed_session_can_be_used_again(cfg, tmp_path):
    path = tmp_path / "s.json"
    session = rlm.Session(model=by_task({"a": "w = 1\nsubmit(1)", "b": "submit(w)"}), config=cfg, path=path)
    session.run("a")
    session.close()
    assert session.run("b").answer == 1  # a fresh REPL, restored from the file
    session.close()


# ------------------------------------------------- crashes, conflicts, cancels

posix_only = pytest.mark.skipif(os.name != "posix", reason="uses signals")


def saved(path) -> dict:
    return json.loads(path.read_text())["state"]


def test_a_dataclass_its_instances_and_defaults_come_back(make, tmp_path):
    path = tmp_path / "s.json"
    build = (
        "from dataclasses import dataclass\nLIMIT = 3\n@dataclass\nclass Row:\n    name: str\n"
        "rows = [Row('a')]\ndef top(n=LIMIT):\n    return n\nhits = grep('an')\nsubmit('ok')"
    )
    first, _ = make({"a": build}, path=path)
    first.run("a", context="banana")
    first.close()
    second, _ = make({"b": "submit([repr(rows), top(), hits[0].line, repr(Row('new'))])"}, path=path)
    assert second.run("b").answer == ["[Row(name='a')]", 3, 1, "Row(name='new')"]
    assert second.skipped == {}


def test_what_cannot_be_restored_is_reported_and_stays_in_the_file(make, tmp_path):
    path = tmp_path / "s.json"
    module = tmp_path / "lib" / "shapes_for_test.py"
    module.parent.mkdir()
    module.write_text("class Box:\n    size = 5\n")
    use = f"import sys\nsys.path.insert(0, {str(module.parent)!r})\nfrom shapes_for_test import Box\nbox = Box()\nsubmit(1)"
    first, _ = make({"a": use}, path=path)
    first.run("a")
    first.close()

    second, model = make({"b": "other = 2\nsubmit('box' in globals())"}, path=path)
    assert second.run("b").answer is False
    assert "ModuleNotFoundError" in second.skipped["box"]
    assert "Not carried over from the saved session: Box, box" in model.turns[0].first
    assert {"box", "other"} <= set(saved(path)["vars"])
    second.close()

    third, _ = make({"c": "submit(box.size + other)"}, path=path)
    third.config.sandbox.env["PYTHONPATH"] = str(module.parent)
    try:
        assert third.run("c").answer == 7
        assert third.skipped == {}
    finally:
        del third.config.sandbox.env["PYTHONPATH"]


def test_a_crash_after_a_restore_gets_the_saved_namespace_back(make, tmp_path):
    path = tmp_path / "s.json"
    first, _ = make({"a": "index = {'k': 1}\nsubmit(1)"}, path=path)
    first.run("a", context="precious")
    first.close()

    def script(turn):
        return block(
            ["newer = 1\nimport os\nos._exit(3)", "submit([context, index, 'newer' in globals()])"][turn.index]
        )

    model = Scripted(script)
    with rlm.Session(model=model, config=first.config.replace(model=None), path=path) as second:
        assert second.run("b").answer == ["precious", {"k": 1}, False]
    assert "variables saved with the session are back" in model.turns[1].last
    assert {"context", "index"} <= set(saved(path)["vars"])


def test_a_crash_right_after_a_new_context_does_not_bring_the_old_one_back(cfg, tmp_path):
    def script(turn):
        if "first" in task_of(turn):
            return block("submit(context)")
        return block(["import os\nos._exit(3)", "submit(context)"][turn.index])

    with rlm.Session(model=Scripted(script), config=cfg, path=tmp_path / "s.json") as session:
        session.run("first", context="old")
        assert session.run("second", context="new").answer == "new"
        assert session.run("first").answer == "new"


@posix_only
@pytest.mark.parametrize("with_path", [True, False], ids=["saved", "unsaved"])
def test_a_worker_killed_between_tasks_is_replaced_and_the_model_is_told(make, tmp_path, with_path):
    path = tmp_path / "s.json" if with_path else None
    session, model = make({"a": "big = [1, 2]\nsubmit(1)", "b": "submit('big' in globals())"}, path=path)
    session.run("a", context="ctx")
    os.kill(session._sandbox._proc.pid, signal.SIGKILL)
    time.sleep(0.2)
    result = session.run("b")
    assert result.ok and result.answer is with_path
    assert "The REPL process stopped (killed by SIGKILL)" in model.turns[-1].first
    if path:
        assert "big" in saved(path)["vars"]


def test_a_failed_save_keeps_the_answer(make, tmp_path):
    path = tmp_path / "s.json"
    path.mkdir()  # nothing can be written over a folder
    session, _ = make({"a": "submit('expensive')"}, path=path)
    result = session.run("a")
    assert result.ok and result.answer == "expensive"
    assert "not saved" in result.note and result.note == session.save_error
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []
    with pytest.raises((rlm.RlmError, OSError)):
        session.save()


def test_two_sessions_on_one_path_do_not_overwrite_each_other(make, tmp_path):
    path = tmp_path / "s.json"
    one, _ = make({"a": "mine = 1\nsubmit(1)"}, path=path)
    two, _ = make({"b": "yours = 1\nsubmit(1)"}, path=path)
    one.variables(), two.variables()
    assert one.run("a").note is None
    assert "changed by another session" in two.run("b").note
    assert "mine" in saved(path)["vars"] and "yours" not in saved(path)["vars"]
    two.path = tmp_path / "other.json"
    two.save()
    assert "yours" in saved(two.path)["vars"]


WRITER = """
import sys
import rlm_ig as rlm
who, path = sys.argv[1:]
model = rlm.Scripted([f"```python\\n{who} = 'x' * 300000\\nsubmit(1)\\n```"])
config = rlm.Config(verbosity=0, trace=False)
with rlm.Session(model=model, config=config, path=path) as session:
    results = [session.run(who) for _ in range(15)]
assert all(r.ok for r in results)
print(sum(r.note is None for r in results))
"""


def test_two_processes_on_one_path_never_break_the_file(tmp_path):
    path = tmp_path / "s.json"
    env = {**os.environ, "PYTHONPATH": str(Path(rlm.__file__).parents[1])}
    writers = [
        subprocess.Popen([sys.executable, "-c", WRITER, who, str(path)], stdout=subprocess.PIPE, text=True, env=env)
        for who in ("aa", "bb")
    ]
    saves = [int(w.communicate(timeout=50)[0]) for w in writers]
    assert [w.returncode for w in writers] == [0, 0]
    file = json.loads(path.read_text())
    assert len(file["history"]) == sum(saves)  # no save that was reported as done was overwritten
    assert [p.name for p in tmp_path.iterdir()] == ["s.json"]


def test_a_refused_file_is_still_there_after_a_second_try(make, tmp_path):
    path = tmp_path / "s.json"
    path.write_text('{"version": 99, "future": "precious"}')
    session, _ = make({"a": "submit(1)"}, path=path)
    for _ in range(2):
        with pytest.raises(rlm.RlmError, match="incompatible version"):
            session.run("a")
    assert "precious" in path.read_text()
    assert worker_count() == 0


def _hanging(turn):
    if turn.oneshot:
        return asyncio.sleep(1000)
    return block("kept = 5\nask('x')" if "first" in task_of(turn) else "submit(kept)")


def test_a_cancelled_task_leaves_the_session_usable(cfg, tmp_path):
    async def go():
        async with rlm.Session(model=Scripted(_hanging), config=cfg, path=tmp_path / "s.json") as session:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(session.arun("first"), 1)
            return await asyncio.wait_for(session.arun("second"), 15)

    assert run_async(go()).answer == 5


@posix_only
def test_a_cancelled_task_keeps_its_variables_behind_a_launcher(cfg):
    # Like Docker: signals sent to the launcher do not reach the worker.
    async def go():
        config = cfg.replace(sandbox={"launcher": ["/usr/bin/env"]})
        async with rlm.Session(model=Scripted(_hanging), config=config) as session:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(session.arun("first"), 1)
            return await asyncio.wait_for(session.arun("second"), 15)

    assert run_async(go()).answer == 5


def test_a_task_that_hits_the_hard_time_limit_still_saves(cfg, tmp_path, monkeypatch):
    async def go():
        config = cfg.replace(timeout=100)
        async with rlm.Session(model=Scripted(_hanging), config=config, path=tmp_path / "s.json") as session:
            await session.avariables()
            real = asyncio.wait_for

            async def hurried(awaitable, timeout):
                return await real(awaitable, 1 if timeout == 180 else timeout)  # the hard limit for timeout=100

            monkeypatch.setattr("rlm_ig.api.asyncio.wait_for", hurried)
            return await real(session.arun("first"), 20)

    result = run_async(go())
    assert result.status == "failed" and "time limit" in result.error
    assert "kept" in saved(tmp_path / "s.json")["vars"]


@posix_only
def test_ctrl_c_stops_the_task_and_not_only_the_loop(cfg):
    model = Scripted(_hanging)
    with rlm.Session(model=model, config=cfg) as session:
        session.variables()
        threading.Timer(1, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
        with pytest.raises(KeyboardInterrupt):
            session.run("first")
        assert session.run("second").answer == 5
        assert [h["task"] for h in session.history] == ["second"]


def test_first_uses_at_the_same_time_share_one_worker(cfg):
    async def go():
        async with rlm.Session(model=by_task({"a": "submit(1)"}), config=cfg) as session:
            await asyncio.gather(session.arun("a"), session.avariables(), session.avariables())
            return worker_count()

    assert run_async(go()) == 1
    assert worker_count() == 0


def test_a_variable_that_cannot_be_saved_is_not_called_missing_while_it_is_there(make, tmp_path):
    session, model = make({"a": UNPICKLABLE, "b": "submit(1)"}, path=tmp_path / "s.json")
    session.run("a")
    session.run("b")
    assert "lock (lock)" in model.turns[-1].first and "Not carried over" not in model.turns[-1].first


def test_a_folder_that_cannot_be_made_is_an_error_before_any_model_call(make, tmp_path):
    (tmp_path / "file").write_text("in the way")
    session, model = make({"a": "submit(1)"}, path=tmp_path / "file" / "s.json")
    with pytest.raises(OSError):
        session.run("a")
    assert model.turns == []
