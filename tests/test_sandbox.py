from __future__ import annotations

import asyncio
import os
import signal
import sys

import pytest

from rlm_ig.errors import SandboxError
from rlm_ig.sandbox import Sandbox, SandboxOptions, host
from rlm_ig.sandbox.host import _startup_hint, _stderr_summary

from helpers import run_async


def session(fn, context=None, options=None, **start):
    """Start a sandbox, hand it to ``fn``, always close it."""

    async def go():
        sandbox = Sandbox(options or SandboxOptions(cell_timeout=20))
        try:
            await sandbox.start(context, **start)
            return await fn(sandbox)
        finally:
            await sandbox.close()

    return run_async(go())


def test_state_persists_and_last_expression_is_shown():
    async def body(sb):
        await sb.run("x = 20 + 1")
        return await sb.run("x * 2")

    result = session(body)
    assert result.stdout.strip() == "42"
    assert result.error is None and not result.submitted


def test_context_summary_and_size():
    async def body(sb):
        return sb.summary, sb.context_size, (await sb.run("print(type(context).__name__, len(context))")).stdout

    summary, size, out = session(body, context="hello world\n" * 1000)
    assert "str, 12,000 chars" in summary
    assert size == 12000
    assert out.strip() == "str 12000"


def test_structured_and_pickled_contexts_arrive_intact():
    async def body(sb):
        return (await sb.run("print(context['rows'][1]['n'], type(context['when']).__name__, context['pair'])")).stdout

    import datetime

    context = {"rows": [{"n": 1}, {"n": 2}], "when": datetime.date(2024, 1, 2), "pair": (1, 2)}
    assert session(body, context=context).strip() == "2 date (1, 2)"


def test_traceback_points_at_model_code_only():
    async def body(sb):
        return await sb.run("def f(a):\n    return 1 / a\n\nf(0)")

    result = session(body)
    assert "ZeroDivisionError" in result.error
    assert "<cell 1>, line 2, in f" in result.error
    assert "worker" not in result.error


def test_syntax_error_is_reported_not_raised():
    result = session(lambda sb: sb.run("x = = 1"))
    assert "SyntaxError" in result.error


def test_submit_stops_the_cell_and_returns_json_safe_value():
    result = session(lambda sb: sb.run("submit({'a': (1, 2), 'b': {3}})\nprint('unreachable')"))
    assert result.submitted and result.value == {"a": [1, 2], "b": [3]}
    assert "unreachable" not in result.stdout


def test_submit_rejects_functions():
    result = session(lambda sb: sb.run("submit(print)"))
    assert not result.submitted and "needs data" in result.error


def test_output_is_bounded_and_keeps_both_ends():
    options = SandboxOptions(capture_limit=2000, cell_timeout=20)
    result = session(lambda sb: sb.run("for i in range(50000): print('line', i)"), options=options)
    assert len(result.stdout) < 5000
    assert result.stdout.startswith("line 0\n")
    assert "line 49999" in result.stdout and "characters omitted" in result.stdout


def test_child_process_and_raw_fd_output_is_captured():
    code = "import os, subprocess, sys\nsubprocess.run([sys.executable, '-c', 'print(\"from child\")'])\nos.write(1, b'raw write\\n')"
    result = session(lambda sb: sb.run(code))
    assert "from child" in result.stdout and "raw write" in result.stdout


def test_stdin_is_not_the_protocol_stream():
    result = session(lambda sb: sb.run("input()"))
    assert "EOFError" in result.error


def test_top_level_await_works():
    result = session(lambda sb: sb.run("import asyncio\nawait asyncio.sleep(0)\n'awaited'"))
    assert result.stdout.strip() == "'awaited'"


@pytest.mark.skipif(os.name != "posix", reason="cells are interrupted with SIGINT")
def test_runaway_cell_is_interrupted_and_state_survives():
    async def body(sb):
        await sb.run("kept = 123")
        slow = await sb.run("import time\nwhile True:\n    time.sleep(0.05)")
        after = await sb.run("kept")
        return slow, after

    slow, after = session(body, options=SandboxOptions(cell_timeout=1))
    assert slow.interrupted and "time limit" in slow.error
    assert after.stdout.strip() == "123"


def test_crash_restarts_with_context_but_without_variables():
    async def body(sb):
        await sb.run("mine = 1")
        crashed = await sb.run("import os\nos._exit(7)")
        after = await sb.run("print('mine' in globals(), context)")
        return crashed, after

    crashed, after = session(body, context="ctx")
    assert crashed.restarted and "exit code 7" in crashed.error
    assert after.stdout.strip() == "False ctx"


def test_calls_reach_the_host_and_errors_map_to_exceptions():
    seen = []

    async def on_call(kind, msg):
        seen.append(kind)
        if kind == "ask":
            return {"ok": True, "value": {"j": f"{msg['prompt']}|{msg['data']}"}}
        if kind == "ask_map":
            return {"ok": True, "value": {"j": [1, None, 3]}, "failed": {"1": "broke"}}
        if kind == "tool":
            return {"ok": True, "value": {"j": [msg["name"], msg["args"], msg["kwargs"]]}}
        return {"ok": False, "etype": "BudgetExceeded", "error": "spent"}

    code = """
print(ask('q', {'k': 1}))
out = ask_map('p', ['a', 'b', 'c'])
print(out[0], bool(out[1]), out[1].error, out[2])
print(lookup('x', n=2))
try:
    delegate('t', 'd')
except BudgetExceeded as exc:
    print('budget:', exc)
"""
    tools = [{"name": "lookup", "signature": "(key, n=1)", "doc": "Look something up."}]
    result = session(lambda sb: sb.run(code, on_call), tools=tools)
    lines = result.stdout.strip().splitlines()
    assert lines[0] == 'q|{"k": 1}'
    assert "1 of 3 items failed" in lines[1]
    assert lines[2] == "1 False broke 3"
    assert lines[3] == "['lookup', ['x'], {'n': 2}]"
    assert lines[4] == "budget: spent"
    assert seen == ["ask", "ask_map", "tool", "delegate"]


def test_calls_from_threads_run_concurrently():
    import asyncio

    active = peak = 0

    async def on_call(kind, msg):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return {"ok": True, "value": {"j": msg["prompt"].upper()}}

    code = (
        "from concurrent.futures import ThreadPoolExecutor\n"
        "with ThreadPoolExecutor(8) as pool:\n"
        "    print(list(pool.map(ask, ['a', 'b', 'c', 'd', 'e', 'f'])))"
    )
    result = session(lambda sb: sb.run(code, on_call))
    assert result.stdout.strip() == "['A', 'B', 'C', 'D', 'E', 'F']"
    assert peak >= 4


def test_helpers_chunk_grep_peek():
    code = """
parts = chunk('para one.\\n\\npara two.\\n\\npara three.', size=14)
print(parts)
print([len(g) for g in chunk(['aa', 'bb', 'cc', 'dd'], size=4)])
hits = grep(r'needle-\\d+', 'hay needle-42 hay', window=4)
print(hits[0].match, hits[0].start, repr(hits[0].snippet))
peek({'a': [1, 2, 3], 'b': 'text'})
"""
    out = session(lambda sb: sb.run(code)).stdout
    assert "['para one.\\n\\n', 'para two.\\n\\n', 'para three.']" in out
    assert "[2, 2]" in out
    assert "needle-42 4 'hay needle-42 hay'" in out
    assert "value: dict, 2 keys" in out


def test_snapshot_and_restore_round_trip():
    async def go():
        first = Sandbox(SandboxOptions())
        second = Sandbox(SandboxOptions())
        try:
            await first.start("ctx")
            await first.run(
                "import threading\n"
                "class Point:\n    def __init__(self, x):\n        self.x = x\n"
                "def twice(n):\n    return n * 2\n"
                "p = Point(4)\nindex = {'a': [1, 2]}\nlock = threading.Lock()"
            )
            state = await first.snapshot()
            rows = await first.inventory()
            await second.start(None)
            failed = await second.restore(state)
            out = await second.run("print(twice(p.x), index, context)")
            return state, rows, failed, out
        finally:
            await first.close()
            await second.close()

    state, rows, failed, out = run_async(go())
    assert set(state["defs"]) == {"Point", "twice"}
    assert "lock" in state["skipped"]
    assert {r["name"] for r in rows} >= {"p", "index", "twice"}
    assert failed == {}
    assert out.stdout.strip() == "8 {'a': [1, 2]} ctx"


def test_environment_is_scrubbed_by_default(monkeypatch):
    monkeypatch.setenv("SUPER_SECRET_KEY", "hunter2")
    code = "import os\nprint(os.environ.get('SUPER_SECRET_KEY'), os.environ.get('EXTRA'))"
    assert session(lambda sb: sb.run(code)).stdout.split() == ["None", "None"]
    options = SandboxOptions(pass_env=["SUPER_SECRET_KEY"], env={"EXTRA": "1"})
    assert session(lambda sb: sb.run(code), options=options).stdout.split() == ["hunter2", "1"]


def test_cells_run_in_a_private_working_directory():
    out = session(lambda sb: sb.run("import os\nopen('note.txt', 'w').write('x')\nprint(os.getcwd())")).stdout.strip()
    assert out != os.getcwd() and not os.path.exists(out)


@pytest.mark.skipif(os.name != "posix", reason="uses /usr/bin/env as a stand-in launcher")
def test_launcher_prefix_wraps_the_worker():
    options = SandboxOptions(launcher=["env", "RLM_WRAPPED=yes"], python=sys.executable, pass_env=[])
    out = session(lambda sb: sb.run("import os\nos.environ['RLM_WRAPPED']"), options=options).stdout
    assert out.strip() == "'yes'"


def test_missing_interpreter_is_a_clear_error():
    with pytest.raises(SandboxError, match="could not start"):
        session(lambda sb: sb.run("1"), options=SandboxOptions(python="/no/such/python"))


# ------------------------------------------------------------ start-up failures

# Real stderr from Docker 29.7.2 for the failures a launcher hits most often.
MISSING_IMAGE = (
    "Unable to find image 'ghcr.io/ishaangupta-yb/rlm-ig-sandbox:0.2.0' locally\n"
    "docker: Error response from daemon: failed to resolve reference "
    '"ghcr.io/ishaangupta-yb/rlm-ig-sandbox:0.2.0": ghcr.io/ishaangupta-yb/rlm-ig-sandbox:0.2.0: not found\n'
    "\n"
    "Run 'docker run --help' for more information\n"
)
NO_SUCH_REPO = (
    "Unable to find image 'rlm-no-such-image-xyz:1' locally\n"
    "docker: Error response from daemon: pull access denied for rlm-no-such-image-xyz, "
    "repository does not exist or may require 'docker login'\n"
    "\n"
    "Run 'docker run --help' for more information\n"
)
BAD_FLAG = (
    "unknown flag: --bogus\n"
    "\n"
    "Usage:  docker run [OPTIONS] IMAGE [COMMAND] [ARG...]\n"
    "\n"
    "Run 'docker run --help' for more information\n"
)
NO_PYTHON = (
    "docker: Error response from daemon: failed to create task for container: failed to create shim task: "
    "OCI runtime create failed: runc create failed: unable to start container process: error during container "
    'init: exec: "python3": executable file not found in $PATH\n'
    "\n"
    "Run 'docker run --help' for more information\n"
)
DAEMON_DOWN = (
    "failed to connect to the docker API at unix:///Users/ishaan/.docker/run/docker.sock; check if the path "
    "is correct and if the daemon is running: dial unix /Users/ishaan/.docker/run/docker.sock: connect: "
    "no such file or directory\n"
)
OLD_DAEMON_DOWN = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n"

DOCKER_DOWN_HINT = (
    "Docker is not running; start Docker Desktop or the docker service, then check that `docker info` works"
)


def _missing(image):
    return (
        f"{image} is not available locally or in its registry; pull it with `docker pull {image}`, "
        "or choose another image with --sandbox docker:IMAGE"
    )


@pytest.mark.parametrize(
    "stderr, summary, hint",
    [
        (
            MISSING_IMAGE,
            "Unable to find image 'ghcr.io/ishaangupta-yb/rlm-ig-sandbox:0.2.0' locally | docker: Error response "
            'from daemon: failed to resolve reference "ghcr.io/ishaangupta-yb/rlm-ig-sandbox:0.2.0": '
            "ghcr.io/ishaangupta-yb/rlm-ig-sandbox:0.2.0: not found",
            _missing("ghcr.io/ishaangupta-yb/rlm-ig-sandbox:0.2.0"),
        ),
        (
            NO_SUCH_REPO,
            "Unable to find image 'rlm-no-such-image-xyz:1' locally | docker: Error response from daemon: pull "
            "access denied for rlm-no-such-image-xyz, repository does not exist or may require 'docker login'",
            _missing("rlm-no-such-image-xyz:1"),
        ),
        (BAD_FLAG, "unknown flag: --bogus", ""),
        (
            NO_PYTHON,
            NO_PYTHON.splitlines()[0],
            "the image has no python3 on its PATH; use an image with Python 3, or set sandbox.python to its interpreter",
        ),
        (DAEMON_DOWN, DAEMON_DOWN.strip(), DOCKER_DOWN_HINT),
        (OLD_DAEMON_DOWN, OLD_DAEMON_DOWN.strip(), DOCKER_DOWN_HINT),
    ],
    ids=["missing-image", "no-such-repo", "bad-flag", "no-python", "daemon-down", "old-daemon-down"],
)
def test_stderr_summary_and_startup_hint_for_real_docker_errors(stderr, summary, hint):
    assert _stderr_summary(stderr) == summary
    assert _startup_hint(stderr) == hint


def test_the_no_python_line_is_kept_whole():
    line = NO_PYTHON.splitlines()[0]
    assert len(line) == 263 and "…" not in _stderr_summary(NO_PYTHON)


def test_stderr_summary_of_nothing_is_empty():
    assert _stderr_summary("") == ""
    assert _stderr_summary("  \n\t\n   \n") == ""


def test_stderr_summary_keeps_the_last_three_lines_of_a_traceback():
    traceback = "\n".join(
        [
            "Traceback (most recent call last):",
            '  File "<string>", line 1, in <module>',
            '  File "/app/a.py", line 2, in run',
            "    step()",
            '  File "/app/b.py", line 3, in step',
            "    load()",
            '  File "/app/c.py", line 4, in load',
            "    open(path)",
            '  File "/app/d.py", line 5, in open',
            "FileNotFoundError: [Errno 2] No such file or directory: 'x'",
        ]
    )
    assert len(traceback.splitlines()) == 10
    assert _stderr_summary(traceback) == (
        "open(path) | File \"/app/d.py\", line 5, in open | FileNotFoundError: [Errno 2] No such file or directory: 'x'"
    )


def test_stderr_summary_shortens_long_lines():
    summary = _stderr_summary("x" * 500)
    assert len(summary) == 300 and summary == "x" * 299 + "…"


def test_stderr_summary_drops_see_help_boilerplate():
    assert _stderr_summary("docker: 'bogus' is not a docker command.\nSee 'docker run --help'.\n") == (
        "docker: 'bogus' is not a docker command."
    )


def _start_error(options, context=None):
    """Start a sandbox that is expected to fail; return the SandboxError's message."""

    async def go():
        sandbox = Sandbox(options)
        try:
            await sandbox.start(context)
        except SandboxError as exc:
            return str(exc)
        finally:
            await sandbox.close()
        raise AssertionError("the sandbox started")

    return run_async(go())


def _fake_launcher(stderr, code):
    """A launcher that prints ``stderr`` and exits with ``code`` without reading its input, as docker does."""
    return [sys.executable, "-c", f"import sys; sys.stderr.write({stderr!r}); sys.exit({code})"]


def test_a_failing_launcher_reports_its_stderr_and_a_hint():
    message = _start_error(SandboxOptions(launcher=_fake_launcher(MISSING_IMAGE, 125)))
    assert message.startswith("sandbox failed to start: exit code 125; Unable to find image")
    assert "not found. Hint: ghcr.io/ishaangupta-yb/rlm-ig-sandbox:0.2.0 is not available" in message
    assert "Run 'docker run --help'" not in message


def test_a_launcher_that_exits_at_once_is_always_a_failed_start():
    # The launcher exits without reading stdin, so writing the worker source and the init
    # message races its exit. A context larger than any pipe buffer makes the write hit the
    # closed pipe every time (on Linux the 32 KB source alone often fits in the buffer).
    # Every attempt must report the exit code, never a closed pipe.
    options = SandboxOptions(launcher=[sys.executable, "-c", "import sys; sys.exit(3)"])
    context = "x" * 1_000_000
    for attempt in range(25):
        message = _start_error(options, context)
        assert message.startswith("sandbox failed to start: exit code 3"), (attempt, message)
        assert "pipe closed" not in message, (attempt, message)


@pytest.mark.skipif(os.name != "posix", reason="uses an executable script as the interpreter")
def test_a_failed_start_without_a_launcher_gets_no_hint(tmp_path):
    fake = tmp_path / "fake-python"
    fake.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write({MISSING_IMAGE!r})\nsys.exit(125)\n")
    fake.chmod(0o755)
    message = _start_error(SandboxOptions(python=str(fake)))
    assert message.startswith("sandbox failed to start: exit code 125; Unable to find image")
    assert "Hint:" not in message


def test_a_crash_mid_run_gets_no_hint_and_restarts():
    async def body(sb):
        crashed = await sb.run("import os\nos._exit(7)")
        after = await sb.run("print(context)")
        return crashed, after

    crashed, after = session(body, context="ctx")
    assert crashed.restarted and "exit code 7" in crashed.error
    assert "Hint:" not in crashed.error
    assert after.stdout.strip() == "ctx"


# -------------------------------------------------- losing, stopping, replacing

posix_only = pytest.mark.skipif(os.name != "posix", reason="uses signals")


async def _answer(kind, msg):
    return {"ok": True, "value": {"j": "answer"}}


async def _never(kind, msg):
    await asyncio.sleep(1000)


@posix_only
def test_a_loop_of_quick_calls_still_hits_the_time_limit():
    calls = 0

    async def refuse(kind, msg):
        nonlocal calls
        calls += 1
        return {"ok": False, "etype": "BudgetExceeded", "error": "spent"}

    async def body(sb):
        loop = "kept = 1\nwhile True:\n    try:\n        ask('x')\n    except Exception:\n        pass"
        result = await asyncio.wait_for(sb.run(loop, refuse), 20)
        return result, await sb.run("kept")

    result, after = session(body, options=SandboxOptions(cell_timeout=0.5))
    assert result.interrupted and calls > 10
    assert after.stdout.strip() == "1"


def test_waiting_for_a_call_does_not_count_against_the_time_limit():
    async def slow(kind, msg):
        await asyncio.sleep(1.5)
        return {"ok": True, "value": {"j": "late"}}

    result = session(lambda sb: sb.run("print(ask('x'))", slow), options=SandboxOptions(cell_timeout=0.5))
    assert result.error is None and result.stdout.strip() == "late"


@posix_only
def test_a_sandbox_is_usable_after_a_run_was_cancelled_during_a_call():
    async def body(sb):
        await sb.run("kept = 7")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sb.run("kept = 8\nask('x')\nkept = 9", _never), 0.5)
        rows = await asyncio.wait_for(sb.inventory(), 10)
        return rows, await sb.run("print(kept, ask('y'))", _answer)

    rows, after = session(body)
    assert [r["name"] for r in rows] == ["kept"]
    assert after.stdout.strip() == "8 answer"


@posix_only
def test_a_cancelled_thread_pool_of_calls_does_not_cost_the_variables():
    cell = (
        "from concurrent.futures import ThreadPoolExecutor\nkept = 1\n"
        "with ThreadPoolExecutor(2) as pool:\n    list(pool.map(ask, 'abcdef'))"
    )

    async def body(sb):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sb.run(cell, _never), 0.5)
        return await sb.run("kept")

    assert session(body).stdout.strip() == "1"


@posix_only
def test_a_cancelled_cell_that_will_not_stop_is_replaced_and_reported():
    stubborn = "import time\nwhile True:\n    try:\n        time.sleep(1)\n    except KeyboardInterrupt:\n        pass"

    async def body(sb):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(sb.run(stubborn), 0.5)
        return await sb.run("1"), await sb.run("2")

    first, second = session(body, context="ctx")
    assert first.restarted and "a cancelled cell did not stop" in first.error
    assert second.stdout.strip() == "2"


def test_a_message_cut_off_by_cancellation_does_not_garble_the_next_one():
    async def body(sb):
        await sb.run("big = 'x' * 30_000_000")
        for delay in (0.02, 0.05, 0.1, 0.15):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(sb.snapshot(), delay)
        return await sb.run("len(big)")

    assert session(body).stdout.strip() == "30000000"


def test_a_call_that_outlives_its_cell_gets_an_error_not_silence():
    async def body(sb):
        await sb.run(
            "from concurrent.futures import ThreadPoolExecutor\nf = ThreadPoolExecutor(1).submit(ask, 'x')", _never
        )
        return await asyncio.wait_for(sb.run("f.result()", _answer), 10)

    result = session(body)
    assert "SubcallError" in result.error and "ended before this call finished" in result.error


@posix_only
@pytest.mark.parametrize("settle", [0, 0.3], ids=["just-now", "a-while-ago"])
def test_a_worker_that_died_between_cells_is_reported(settle):
    async def body(sb):
        await sb.run("mine = 1")
        os.kill(sb._proc.pid, signal.SIGKILL)
        await asyncio.sleep(settle)
        return await sb.run("print('ran')"), await sb.run("print(context, 'mine' in globals())")

    first, second = session(body, context="ctx")
    assert first.restarted and "SIGKILL" in first.error and "every other variable is gone" in first.error
    assert "ran" not in first.stdout
    assert second.stdout.strip() == "ctx False"


@posix_only
def test_check_reports_a_replaced_worker_once_and_a_snapshot_never_comes_from_an_empty_one():
    async def body(sb):
        await sb.run("mine = 1")
        os.kill(sb._proc.pid, signal.SIGKILL)
        with pytest.raises(SandboxError, match="sandbox died"):
            await sb.snapshot()
        return await sb.check(), await sb.check()

    lost, later = session(body)
    assert "SIGKILL" in lost and later == ""


@posix_only
def test_an_interrupted_await_does_not_resume_in_a_later_cell():
    async def body(sb):
        stopped = await sb.run("import asyncio\nn = 0\nwhile True:\n    await asyncio.sleep(0.01)\n    n += 1")
        await sb.run("before = n\nawait asyncio.sleep(0.2)")
        return stopped, await sb.run("n - before")

    stopped, after = session(body, options=SandboxOptions(cell_timeout=0.5))
    assert stopped.interrupted
    assert after.stdout.strip() == "0"


def test_a_cell_may_delete_its_working_directory_and_crash():
    async def body(sb):
        await sb.run("import os, shutil\nshutil.rmtree(os.getcwd())\nos._exit(1)")
        return await sb.run("print('back')")

    assert session(body).stdout.strip() == "back"


# -------------------------------------------------------- snapshots of real code

BUILD = """
from __future__ import annotations
import json, re as regex
from collections import namedtuple
from dataclasses import dataclass
from functools import lru_cache

LIMIT = 3

@dataclass
class Row:
    name: str
    tags: list[Later] = None

class Special(Row):
    pass

try:
    import no_such_module_here
except ImportError:
    def fallback(text):
        return '''<
{}>'''.format(text)

Point = namedtuple('Point', 'x y')

@lru_cache
def slow(n=LIMIT):
    return json.dumps(n)

rows = [Row('a'), Special('b')]
points = [Point(1, 2)]
alias = fallback
"""


def _carry(build, read, context=None):
    """Run ``build``, move its namespace to a fresh worker, run ``read`` there."""

    async def go():
        first, second = Sandbox(SandboxOptions()), Sandbox(SandboxOptions())
        try:
            await first.start(context)
            built = await first.run(build)
            assert built.error is None, built.error
            state = await first.snapshot()
            await second.start(None)
            failed = await second.restore(state)
            return state, failed, await second.run(read)
        finally:
            await first.close()
            await second.close()

    return run_async(go())


def test_snapshot_carries_imports_classes_and_everything_made_from_them():
    read = "print(rows, points, slow(), alias('t') == fallback('t') == '<\\nt>', regex.sub('a', 'b', 'a'))"
    state, failed, out = _carry(BUILD, read)
    assert failed == {} and state["skipped"] == {}
    assert out.error is None, out.error
    assert "Row(name='a', tags=None), Special(name='b', tags=None)" in out.stdout
    assert "[Point(x=1, y=2)] 3 True b" in out.stdout


def test_snapshot_reports_at_once_what_could_never_be_restored():
    build = (
        "if True:\n    def twin():\n        return 1\nelse:\n    def twin():\n        return 2\n"
        "made = type('Made', (), {})\nthings = [made()]\nfine = 1"
    )
    state, failed, _ = _carry(build, "1")
    assert failed == {}
    assert set(state["vars"]) == {"fine", "context"} and set(state["skipped"]) == {"twin", "made", "things"}
    assert "Made, whose source is not known" in state["skipped"]["things"]


def test_a_name_that_was_rebound_is_not_restored_to_its_old_definition():
    state, _, out = _carry("def f():\n    return 'old'\n", "f()")
    assert out.stdout.strip() == "'old'"
    state, _, _ = _carry("def f():\n    return 'old'\ng = f\nf = len\n", "1")
    assert "f" not in state["defs"] and "f" in state["vars"]
    assert "g" in state["skipped"]


def test_grep_hits_survive_a_snapshot_with_path_and_line():
    build = "hits = grep('needle')"
    read = "h = hits[0]\nprint(h.path, h.line, h.match, h.start, h == grep('needle')[0])"
    state, failed, out = _carry(build, read, context={"notes": [{"text": "one\ntwo needle"}]})
    assert failed == {} and state["skipped"] == {}
    assert out.stdout.strip() == "('notes', 0, 'text') 2 needle 8 True"


# ------------------------------------------------------------- fan-out mistakes


@pytest.mark.parametrize(
    "call",
    ["ask_map('q', 'hello')", "ask_map('q', {'a': 1})", "ask_map({'a': 1})", "delegate_map('t', 'hello')"],
)
def test_a_string_or_dict_is_not_taken_for_a_list_of_items(call):
    calls = []

    async def record(kind, msg):
        calls.append(kind)
        return await _answer(kind, msg)

    result = session(lambda sb: sb.run(call, record))
    assert "TypeError" in result.error and "needs" in result.error
    assert calls == []


# ------------------------------------------------- outline, leaves, dig and grep


def cell(code, context=None):
    result = session(lambda sb: sb.run(code), context=context)
    assert result.error is None, result.error
    return result.stdout


def test_leaves_and_dig_agree_on_paths():
    context = {"a": [1, {"b": "x"}], "empty": [], "none": None, ("t", 1): 2}
    out = cell("print(list(leaves()))\nprint(all(dig(context, p) == v for p, v in leaves()))", context)
    assert out.splitlines() == [
        "[(('a', 0), 1), (('a', 1, 'b'), 'x'), (('none',), None), ((('t', 1),), 2)]",
        "True",
    ]


def test_leaves_of_a_missing_value_does_not_walk_the_context():
    assert cell("list(leaves(context.get('nope')))", {"a": [1, 2, 3]}).strip() == "[((), None)]"
    assert "a: list" not in cell("outline(context.get('nope'))", {"a": [1, 2, 3]})


def test_leaves_is_lazy_and_handles_depth_and_cycles():
    out = cell(
        "deep = 'end'\nfor _ in range(20_000): deep = [deep]\n"
        "print(len(next(leaves(deep))[0]))\n"
        "loop = {'x': 1}\nloop['me'] = loop\nprint(list(leaves(loop)))\n"
        "import itertools\nprint(next(leaves([itertools.count, 2])) is not None)"
    )
    assert out.splitlines() == ["20000", "[(('x',), 1)]", "True"]


def test_dig_misses_give_the_default_and_a_text_path_is_an_error():
    out = cell("print(dig({'a': 'text'}, ('a', 0)), dig({'a': [1]}, ('a', 5), 'none'), dig([], ('k',), 3))")
    assert out.strip() == "None none 3"
    assert "takes a tuple of keys" in session(lambda sb: sb.run("dig({'a': 1}, 'a')")).error


def test_outline_folds_records_and_marks_optional_fields():
    context = {"rows": [{"id": i, **({"error": "e"} if i % 2 else {})} for i in range(100)], "last": {"k": 1}}
    out = cell("outline()", context)
    assert "rows: list, 100 items" in out
    assert "id: int x100" in out and "error?: str x50" in out
    assert "k: int" in out and "sample" not in out


def test_outline_counts_categories_and_goes_as_deep_as_fits():
    row = {"kind": "llm", "a": {"b": {"c": {"d": {"e": {"f": {"g": "deep"}}}}}}}
    context = {"rows": [row] * 30 + [{**row, "kind": "http"}] * 10}
    out = cell("outline()", context)
    assert "one of 'llm' x30, 'http' x10" in out and "deep" in out and "not shown" not in out
    out = cell("outline(depth=3)", context)
    assert "'llm' x30" in out and "deep" not in out.replace("deeper", "") and "deeper levels not shown" in out


def test_outline_of_huge_data_reaches_every_part_and_estimates_sizes():
    code = (
        "rows = [{'role': 'a', 'text': 'x' * 10} if i % 2 else {'role': 'b', 'n': 1} for i in range(300_000)]\n"
        "outline({'first': rows, 'second': [[1] * 50 for _ in range(50_000)], 'tail': {'deep': 'z'}})"
    )
    out = cell(code)
    assert "first: list, 300,000 items" in out and "second: list, 50,000 items" in out and "deep: str" in out
    assert "text?: str" in out and "n?: int" in out  # both kinds of record, though they alternate
    assert "role: str" in out and "from a sample of" in out
    chars = int(out.split("text?: str")[1].split("(")[1].split(" chars")[0].replace(",", ""))
    assert 1_300_000 < chars < 1_700_000  # really 1,500,000


@pytest.mark.parametrize(
    "make",
    [
        "{'n': [10 ** 5000]}",
        "{1: 'a', (1, 2): 'b', None: 'c', 'multi\\nline': 'd', 'k' * 3_000_000 + '.txt': 'e'}",
        "{'a': [float('nan'), b'raw', {1, 2}, object()]}",
        "{'files/%d.json' % i: '[' * 5000 for i in range(5)}",
        "{'a': [], 'b': {}, 'c': [[], [1]]}",
    ],
    ids=["huge-int", "odd-keys", "odd-values", "deep-json-files", "empty"],
)
def test_odd_data_can_be_summarised(make):
    out = cell(f"v = {make}\npeek(v)\noutline(v)")
    assert 0 < len(out) < 6000


def test_a_context_with_a_huge_integer_starts():
    assert "dict, 1 keys" in session(lambda sb: sb.run("peek()"), context={"n": [10**5000]}).stdout


def test_dotted_settings_are_not_mistaken_for_files():
    out = cell("peek()", {"app.name": "shop", "db.host": "localhost", "page.title": "Hi"})
    assert "dict, 3 keys" in out and "'shop'" in out
    out = cell("peek()", {"src/app.ts": "let a", "README.md": "# Hi", "Makefile": "all:"})
    assert "dict of 3 files" in out


def test_json_lines_are_not_announced_as_one_json_value():
    assert "JSON Lines" in cell("peek()", '{"a": 1}\n{"a": 2}\n')
    assert "json.loads it" in cell("peek()", '{"a": 1,\n "b": 2}')


def test_the_summary_of_a_large_json_value_is_quick():
    code = (
        "rows = [{'id': i, 'p': {'text': 'word ' * 20, 'xy': [0.5, 1.5]}, 'next': [i]} for i in range(300_000)]\n"
        "import time\nstarted = time.perf_counter()\npeek({'rows': rows})\nprint(time.perf_counter() - started)"
    )
    assert float(cell(code).splitlines()[-1]) < 1


def test_grep_in_nested_data_finds_numbers_and_respects_where():
    context = {"src/a.ts": "x\ntimeout", "src/b.py": "timeout", "n": [{"code": 404, "ok": True}]}
    out = cell(
        "print([(h.path, h.line) for h in grep('timeout', where='*.ts')])\n"
        "print([h.path for h in grep('404')], grep('True'))",
        context,
    )
    assert out.splitlines() == ["[(('src/a.ts',), 2)]", "[('n', 0, 'code')] []"]


# ------------------------------------------------------- containers and systems


@pytest.mark.parametrize(
    "stderr, image, expected",
    [
        ("Error: ghcr.io/x/y:1: manifest unknown", "ghcr.io/x/y:1", "`podman pull ghcr.io/x/y:1`"),
        ("requested access to the resource is denied", "ghcr.io/x/y:1", "--sandbox podman:IMAGE"),
        (
            'Error: short-name "img:1" did not resolve to an alias and no unqualified-search registries are defined',
            "img:1",
            "docker.io/library/img:1",
        ),
        ("Error: crun: executable file `python3` not found in $PATH: No such file", "img", "no python3 on its PATH"),
        ("Cannot connect to Podman. Please verify your connection", "img", "`podman machine start`"),
    ],
    ids=["manifest", "denied", "short-name", "no-python", "not-running"],
)
def test_startup_hint_for_podman(stderr, image, expected):
    hint = _startup_hint(stderr, "podman", image)
    assert expected in hint and "docker pull" not in hint


def test_the_runtime_and_image_come_from_the_preset():
    assert SandboxOptions(preset="podman:img").runtime_and_image() == ("podman", "img")
    assert SandboxOptions(launcher=["/usr/bin/podman", "run", "img"]).runtime_and_image() == ("podman", "")
    assert SandboxOptions(launcher=["nice"]).runtime_and_image() == ("docker", "")


def test_files_are_read_as_utf8_whatever_the_locale(monkeypatch):
    monkeypatch.setenv("LC_ALL", "C")
    code = "open('t', 'wb').write('é€'.encode())\nprint(open('t').read())\nimport sys\nprint(sys.flags.utf8_mode)"
    assert session(lambda sb: sb.run(code)).stdout.split() == ["é€", "1"]
    off = SandboxOptions(env={"PYTHONUTF8": "0"})
    assert session(lambda sb: sb.run("import sys\nsys.flags.utf8_mode"), options=off).stdout.strip() == "0"
    assert "-X utf8" in " ".join(SandboxOptions(preset="docker:img").command(1))
    assert "-X" not in SandboxOptions(preset="docker:img", env={"PYTHONUTF8": "0"}).command(1)


FAKE_DOCKER = """#!{python}
import os, signal, subprocess, sys
here = {here!r}
args = sys.argv[1:]
with open(here + "/log", "a") as log:
    log.write(" ".join(args[:3]) + "\\n")
name = args[args.index("--name") + 1] if "--name" in args else args[-1]
if args[0] == "rm":
    os.kill(int(open(here + "/" + name).read()), signal.SIGKILL)
else:
    # Like the real thing: the container is not a child that dies with this client.
    worker = subprocess.Popen([sys.executable, *args[args.index("img") + 2:]], start_new_session=True)
    open(here + "/" + name, "w").write(str(worker.pid))
    sys.exit(worker.wait())
"""


def _running(pid):
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="looks at /proc")
def test_a_container_too_busy_to_notice_is_removed(tmp_path, monkeypatch):
    script = tmp_path / "docker"
    script.write_text(FAKE_DOCKER.format(python=sys.executable, here=str(tmp_path)))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    async def body(sb):
        pid = int((await sb.run("import os\nos.getpid()")).stdout)
        # One C call that never lets another thread run, so the worker cannot see its stdin close.
        result = await sb.run("sum(range(10 ** 13))")
        gone = not _running(pid)
        return result, gone, int((await sb.run("import os\nos.getpid()")).stdout)

    result, gone, second = session(body, options=SandboxOptions(preset="docker:img", cell_timeout=0.5))
    assert result.restarted and gone
    assert not _running(second)
    log = (tmp_path / "log").read_text().splitlines()
    assert sum(line.startswith("rm -f rlm-") for line in log) == 1  # an orderly close needs no rm


def test_killing_a_worker_on_windows_takes_its_children_too(monkeypatch):
    commands = []

    class Process:
        pid = 4242
        killed = False

        def kill(self):
            self.killed = True

    monkeypatch.setattr(host, "_WINDOWS", True)
    monkeypatch.setattr(host.os, "killpg", lambda *a: (_ for _ in ()).throw(ProcessLookupError()), raising=False)
    monkeypatch.setattr(host.subprocess, "run", lambda command, **kwargs: commands.append(command))
    process = Process()
    Sandbox()._kill(process)
    assert commands == [["taskkill", "/T", "/F", "/PID", "4242"]] and process.killed


def test_a_memory_limit_that_cannot_be_set_is_reported():
    async def body(sb):
        return sb.problems

    if sys.platform == "linux":  # macOS and Windows have no such limit
        assert session(body, options=SandboxOptions(memory_mb=4000)) == []
    # more than the system can count: setrlimit refuses it, as a missing module would
    problems = session(body, options=SandboxOptions(memory_mb=10**15))
    assert len(problems) == 1 and "memory limit" in problems[0] and "not in force" in problems[0]
