from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import rlm_ig as rlm
from fakes.mcp_server import HttpMcpServer
from rlm_ig.tools.mcp import connect

from helpers import block, run_async

SERVER = str(Path(__file__).parent / "fakes" / "mcp_server.py")
STDIO = {"command": sys.executable, "args": [SERVER]}


def with_hub(specs, body):
    async def go():
        hub = await connect(specs)
        try:
            return await body({tool.name: tool for tool in hub.tools})
        finally:
            await hub.close()

    return run_async(go())


@pytest.fixture(params=["stdio", "http"])
def spec(request):
    if request.param == "stdio":
        yield dict(STDIO)
    else:
        with HttpMcpServer() as server:
            yield {"url": server.url, "headers": {"Authorization": "Bearer t0ken"}}


def test_tools_are_discovered_across_pages_with_python_signatures(spec):
    async def body(tools):
        return tools

    tools = with_hub({"calc": spec}, body)
    assert list(tools) == ["calc_add", "calc_echo", "calc_fail", "calc_slow", "calc_list_items"]
    assert tools["calc_add"].signature == "(*, a: int, b: int) -> Any"
    assert tools["calc_echo"].signature == "(*, text: str, shout: bool = None) -> Any"
    assert tools["calc_fail"].signature == "() -> Any"
    assert tools["calc_add"].doc == "Add two integers.\n\nArgs:\n    a: first addend"
    assert tools["calc_add"].is_async


def test_results_are_converted(spec):
    async def body(tools):
        return (
            await tools["calc_add"].fn(a=2, b=40),
            await tools["calc_echo"].fn(text="hi", shout=True),
            await tools["calc_echo"].fn(text="quiet", shout=None),
            await tools["calc_slow"].fn(seconds=0),
            await tools["calc_list_items"].fn(),
        )

    structured, shouted, plain, joined, raw = with_hub({"calc": spec}, body)
    assert structured == {"sum": 42}
    assert (shouted, plain) == ("HI", "quiet")
    assert joined == "done\nreally"
    assert raw == [{"type": "resource", "uri": "x://1"}]


def test_errors_become_tool_errors(spec):
    async def body(tools):
        with pytest.raises(rlm.ToolError, match="calc_fail failed: it broke"):
            await tools["calc_fail"].fn()
        with pytest.raises(rlm.ToolError, match=r"keyword arguments only: calc_add\(\*, a: int, b: int\)"):
            await tools["calc_add"].fn(1, 2)
        with pytest.raises(rlm.ToolError, match="calc_add"):
            await tools["calc_add"].fn(a=1)  # the server raises on the missing argument

    # Over stdio the fake server never answers that last call, so do not wait the default minute.
    with_hub({"calc": {**spec, "timeout": 3}}, body)


def test_allowlist_limits_what_is_exposed(spec):
    async def body(tools):
        return list(tools)

    assert with_hub({"m": {**spec, "tools": ["echo", "add"]}}, body) == ["m_add", "m_echo"]
    with pytest.raises(rlm.ConfigError, match="'m' has no tool named nope"):
        with_hub({"m": {**spec, "tools": ["nope"]}}, body)


def test_stdio_calls_overlap_and_time_out():
    async def body(tools):
        started = time.monotonic()
        await asyncio.gather(*(tools["s_slow"].fn(seconds=0.4) for _ in range(5)))
        elapsed = time.monotonic() - started
        with pytest.raises(rlm.ToolError, match="did not answer"):
            await tools["s_slow"].fn(seconds=3)
        return elapsed

    assert with_hub({"s": {**STDIO, "timeout": 1.5}}, body) < 1.2


def test_http_session_and_headers_are_carried():
    with HttpMcpServer() as server:

        async def body(tools):
            return await tools["web_add"].fn(a=1, b=2)

        assert with_hub({"web": {"url": server.url, "headers": {"Authorization": "Bearer t0ken"}}}, body) == {"sum": 3}
        methods = [entry["method"] for entry in server.seen]
        assert methods == [
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/list",
            "tools/call",
            "DELETE",
        ]
        assert server.seen[0]["session"] is None and all(e["session"] == server.SESSION for e in server.seen[1:])
        assert server.seen[2]["protocol"] == "2025-06-18" and server.seen[2]["auth"] == "Bearer t0ken"


def test_connection_problems_name_the_server():
    async def body(tools):
        return tools

    with pytest.raises(rlm.ConfigError, match="'gone': could not start 'no-such-mcp-binary'"):
        with_hub({"gone": {"command": "no-such-mcp-binary"}}, body)
    with pytest.raises(rlm.ConfigError, match="'dead' could not be initialised"):
        with_hub({"dead": {"command": sys.executable, "args": ["-c", "import sys; sys.exit(3)"]}}, body)
    with pytest.raises(rlm.ConfigError, match="'web' could not be initialised"):
        with_hub({"web": {"url": "http://127.0.0.1:9/mcp", "timeout": 2}}, body)
    with pytest.raises(rlm.ConfigError, match='needs either "command"'):
        with_hub({"odd": {}}, body)


def test_a_failing_server_does_not_leave_the_others_running():
    def running() -> int:
        # Only children of this process: other test runs on the machine have servers too.
        listing = subprocess.run(["ps", "-ewwo", "ppid,args"], capture_output=True, text=True).stdout
        mine = [line.split()[1:4] for line in listing.splitlines()[1:] if line.split()[0] == str(os.getpid())]
        return sum(SERVER in args for args in mine)

    async def body(tools):
        return tools

    with pytest.raises(rlm.ConfigError):
        with_hub({"good": dict(STDIO), "bad": {"command": "no-such-mcp-binary"}}, body)
    with_hub({"good": dict(STDIO)}, body)
    assert running() == 0


def test_name_collisions_between_servers_are_rejected():
    async def body(tools):
        return tools

    # Both names become the identifier prefix "my_srv".
    specs = {"my-srv": {**STDIO, "tools": ["add"]}, "my_srv": {**STDIO, "tools": ["add"]}}
    with pytest.raises(rlm.ConfigError, match="both produce a tool named 'my_srv_add'"):
        with_hub(specs, body)


def test_mcp_tools_are_callable_from_the_repl(cfg):
    from rlm_ig.models.scripted import Scripted

    model = Scripted([block("print(calc_echo(text='ping', shout=True))\nsubmit(calc_add(a=20, b=22)['sum'])")])
    result = rlm.run("Add.", model=model, config=cfg.replace(mcp={"calc": dict(STDIO)}))
    assert result.ok and result.answer == 42
    first = model.turns[0].first
    assert "def calc_add(*, a: int, b: int) -> Any" in first and "Add two integers." in first


# ------------------------------------------------------- servers that misbehave

ODD_SERVER = r"""
import json, sys, time
mode = sys.argv[1]
tools = [
    {"name": "get-item", "inputSchema": {"type": "object", "properties": {"user-id": {"type": "string"}, "class": {}}}},
    {"name": "get_item"},
    {"name": "big"},
]
def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)
for line in sys.stdin:
    message = json.loads(line)
    method, number = message.get("method"), message.get("id")
    if number is None:
        continue
    if method == "initialize":
        if mode == "mute":
            time.sleep(60)
        send({"id": number, "result": ["odd"] if mode == "shape" else {"protocolVersion": "2025-06-18"}})
    elif method == "tools/list":
        page = {"tools": tools if not message["params"] else []}
        if mode == "loop":
            page["nextCursor"] = "again"
        send({"id": number, "result": page})
    elif message["params"]["name"] == "big":
        print("x" * 3_000_000, flush=True)
    else:
        send({"id": ["not", "ours"], "result": {}})
        name = message["params"]["name"]
        send({"id": number, "result": {"content": [{"type": "text", "text": name + str(message["params"]["arguments"])}]}})
        if mode == "deaf":
            sys.stdout.close()
            import os
            os.close(1)
            time.sleep(60)
"""


def odd(mode, **extra):
    return {"command": sys.executable, "args": ["-c", ODD_SERVER, mode], **extra}


def test_a_reply_that_is_too_long_fails_its_call_and_not_the_connection(monkeypatch):
    monkeypatch.setattr("rlm_ig.tools.mcp._MAX_LINE", 2 * 1024 * 1024)

    async def body(tools):
        started = time.monotonic()
        with pytest.raises(rlm.ToolError, match="larger than 2 MB"):
            await tools["o_big"].fn()
        assert time.monotonic() - started < 5
        return await tools["o_get_item"].fn()

    assert with_hub({"o": odd("plain", timeout=10)}, body) == "get-item{}"


def test_calls_after_the_server_hung_up_fail_at_once():
    async def body(tools):
        await tools["o_get_item"].fn()
        await asyncio.sleep(0.3)
        started = time.monotonic()
        with pytest.raises(rlm.ToolError, match="the server exited"):
            await tools["o_get_item"].fn()
        return time.monotonic() - started

    assert with_hub({"o": odd("deaf", timeout=10)}, body) < 1


def test_names_that_meet_on_one_server_and_arguments_that_are_not_python_names():
    async def body(tools):
        assert list(tools) == ["o_get_item", "o_get_item_2", "o_big"]
        assert 'o_get_item(**{"user-id": ..., "class": ...})' in tools["o_get_item"].doc
        return await tools["o_get_item"].fn(**{"user-id": "7"}), await tools["o_get_item_2"].fn()

    assert with_hub({"o": odd("plain")}, body) == ("get-item{'user-id': '7'}", "get_item{}")


def test_a_repeated_cursor_and_a_misshapen_greeting():
    async def body(tools):
        return len(tools)

    assert with_hub({"o": odd("loop", timeout=10)}, body) == 3
    with pytest.raises(rlm.ConfigError, match="'o' could not be initialised"):
        with_hub({"o": odd("shape", timeout=10)}, lambda tools: None)


def test_cancelling_the_connection_stops_every_server():
    def children() -> int:
        out = subprocess.run(["ps", "-ewwo", "ppid,args"], capture_output=True, text=True).stdout
        mine = [line for line in out.splitlines()[1:] if line.split()[0] == str(os.getpid())]
        return sum("not" in line and "ours" in line or SERVER in line for line in mine)

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(connect({"good": dict(STDIO), "mute": odd("mute")}), 1.5)

    run_async(go())
    assert children() == 0


class _Handler(BaseHTTPRequestHandler):
    """A server that forgets its session once, and one tool whose stream never ends."""

    def log_message(self, *args):
        pass

    def do_DELETE(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["content-length"])))
        state, method = self.server.state, message["method"]
        if method == "initialize":
            state["session"] += 1
        elif self.headers.get("mcp-session-id") != str(state["session"]):
            state["refused"] += 1
            self.send_response(404)
            self.end_headers()
            return
        if "id" not in message:
            self.send_response(202)
            self.end_headers()
            return
        if method == "tools/call" and message["params"]["name"] == "stream":
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b": still here\n\n")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                state["hung_up"] = True
                return
        result = {
            "initialize": {"protocolVersion": "2025-06-18"},
            "tools/list": {"tools": [{"name": "hello"}, {"name": "stream"}]},
            "tools/call": {"content": [{"type": "text", "text": "hi"}]},
        }[method]
        data = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        if method == "initialize":
            self.send_header("mcp-session-id", str(state["session"]))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def forgetful():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.state = {"session": 0, "refused": 0, "hung_up": False}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.state, {"url": f"http://127.0.0.1:{server.server_address[1]}/mcp", "timeout": 1}
    server.shutdown()
    server.server_close()


def test_a_lost_http_session_is_renewed_once_for_all_calls(forgetful):
    state, spec = forgetful

    async def body(tools):
        assert await tools["w_hello"].fn() == "hi"
        state["session"] += 1  # as if the server had restarted
        return await asyncio.gather(*(tools["w_hello"].fn() for _ in range(4)))

    assert with_hub({"w": spec}, body) == ["hi"] * 4
    assert state["session"] == 3 and state["refused"] >= 1


def test_an_event_stream_that_never_ends_hits_the_time_limit(forgetful):
    state, spec = forgetful

    async def body(tools):
        started = time.monotonic()
        with pytest.raises(rlm.ToolError, match=r"no reply to tools/call within 1s"):
            await tools["w_stream"].fn()
        elapsed = time.monotonic() - started
        await asyncio.sleep(0.6)
        return elapsed

    assert with_hub({"w": spec}, body) < 1.5
    assert state["hung_up"]  # the thread that was reading has let go too
