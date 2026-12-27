"""Sandbox worker: a persistent Python namespace driven over a pipe.

This file is deliberately self-contained (standard library only, no imports
from the rest of the package). The host never imports it into the worker
process; it ships the *source text* down the worker's stdin, so the same code
runs unchanged under a local interpreter, a container, or anything else that
can start ``python`` and connect its standard streams.

Wire format, both directions: an ASCII decimal length, a newline, then that
many bytes of UTF-8 JSON.

Trust boundary: everything this process sends to the host is plain JSON. The
host may send pickles down (it is the trusted side); it never unpickles
anything that comes back up.
"""

import ast
import asyncio
import base64
import builtins
import collections
import fnmatch
import inspect
import io
import itertools
import json
import linecache
import os
import pickle
import re
import reprlib
import signal
import sys
import threading
import time
import traceback
import types

# --------------------------------------------------------------------------
# wire
# --------------------------------------------------------------------------


class Wire:
    def __init__(self, rfile, wfile):
        self._r = rfile
        self._w = wfile
        self._lock = threading.Lock()

    def send(self, msg):
        data = json.dumps(msg, ensure_ascii=False, default=_json_fallback).encode("utf-8", "surrogatepass")
        with self._lock:
            self._w.write(b"%d\n" % len(data))
            self._w.write(data)
            self._w.flush()

    def recv(self):
        header = self._r.readline()
        if not header:
            return None
        size = int(header)
        data = self._r.read(size)
        if len(data) < size:
            return None
        return json.loads(data.decode("utf-8", "surrogatepass"))


def _json_fallback(obj):
    return repr(obj)


# --------------------------------------------------------------------------
# value conversion
# --------------------------------------------------------------------------


def jsonable(value, _depth=0):
    """Reduce a Python value to something JSON can carry without losing shape.

    Containers are converted recursively, common value objects are unwrapped,
    and anything else degrades to its repr rather than failing.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else repr(value)
    if _depth > 60:
        return repr(value)
    if isinstance(value, dict):
        return {(k if isinstance(k, str) else str(k)): jsonable(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset, collections.deque)):
        items = sorted(value, key=repr) if isinstance(value, (set, frozenset)) else value
        return [jsonable(v, _depth + 1) for v in items]
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return base64.b64encode(bytes(value)).decode("ascii")
    for attr in ("model_dump", "_asdict", "to_dict", "tolist"):
        method = getattr(value, attr, None)
        if callable(method):
            try:
                return jsonable(method(), _depth + 1)
            except Exception:
                pass
    if hasattr(value, "__dataclass_fields__"):
        return {name: jsonable(getattr(value, name), _depth + 1) for name in value.__dataclass_fields__}
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            pass
    return repr(value)


def is_plain(value, _depth=0):
    """True when ``jsonable(value)`` is lossless (only JSON-native types)."""
    if value is None or isinstance(value, (bool, int, str)):
        return True
    if isinstance(value, float):
        return value == value and value not in (float("inf"), float("-inf"))
    if _depth > 60:
        return False
    if isinstance(value, dict):
        return all(isinstance(k, str) and is_plain(v, _depth + 1) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(is_plain(v, _depth + 1) for v in value)
    return False


def decode(blob):
    if blob is None:
        return None
    if "p" in blob:
        return pickle.loads(base64.b64decode(blob["p"]))
    return blob.get("j")


def as_text(value):
    """Render a value for inclusion in a prompt."""
    if isinstance(value, str):
        return value
    return json.dumps(jsonable(value), ensure_ascii=False)


def text_size(value):
    """``len(as_text(value))``, by the fast road when there is one.

    Runs on the whole context at every start. For plain nested data the C
    encoder is several times faster than ``jsonable`` and gives the same text.
    """
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    try:
        return len(json.dumps(value, ensure_ascii=False, default=jsonable))
    except (TypeError, ValueError, RecursionError):
        pass
    try:
        return len(as_text(value))
    except (TypeError, ValueError, RecursionError):
        return len(brief(value))


# --------------------------------------------------------------------------
# output capture
# --------------------------------------------------------------------------


class Capture(io.TextIOBase):
    """Bounded text sink that keeps the beginning and the end of the stream."""

    def __init__(self, limit):
        self._limit = max(int(limit), 1000)
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self._head = []
            self._head_len = 0
            self._tail = collections.deque()
            self._tail_len = 0
            self._dropped = 0

    def writable(self):
        return True

    def write(self, text):
        if not isinstance(text, str):
            text = str(text)
        written = len(text)
        with self._lock:
            room = self._limit - self._head_len
            if room > 0:
                part = text[:room]
                self._head.append(part)
                self._head_len += len(part)
                text = text[room:]
            if text:
                self._tail.append(text)
                self._tail_len += len(text)
                while self._tail_len - len(self._tail[0]) >= self._limit:
                    gone = self._tail.popleft()
                    self._tail_len -= len(gone)
                    self._dropped += len(gone)
        return written

    def flush(self):
        pass

    def isatty(self):
        return False

    def getvalue(self):
        with self._lock:
            head = "".join(self._head)
            tail = "".join(self._tail)
            dropped = self._dropped
            if len(tail) > self._limit:
                dropped += len(tail) - self._limit
                tail = tail[-self._limit :]
            if dropped:
                return "%s\n... [%s characters omitted] ...\n%s" % (head, format(dropped, ","), tail)
            return head + tail


# --------------------------------------------------------------------------
# errors visible to model-written code
# --------------------------------------------------------------------------


class SubcallError(RuntimeError):
    """A sub-model call, sub-agent, or tool failed."""


class BudgetExceeded(SubcallError):
    """The run's budget is spent; no further sub-calls are possible."""


class DelegationRefused(SubcallError):
    """The host declined to start a sub-agent for the reason given."""


class ToolError(SubcallError):
    """A host tool raised."""


class _Submit(BaseException):
    def __init__(self, value):
        self.value = value


class Failed:
    """Placeholder for one failed item in a ``*_map`` result. Falsy."""

    __slots__ = ("error",)

    def __init__(self, error):
        self.error = error

    def __bool__(self):
        return False

    def __repr__(self):
        return "Failed(%r)" % (self.error,)

    __str__ = __repr__


_ERRORS = {
    "BudgetExceeded": BudgetExceeded,
    "DelegationRefused": DelegationRefused,
    "ToolError": ToolError,
    "ValueError": ValueError,
    "TypeError": TypeError,
}

# --------------------------------------------------------------------------
# helpers exposed in the namespace
# --------------------------------------------------------------------------

_brief = reprlib.Repr()
_brief.maxlevel = 4
_brief.maxlist = _brief.maxtuple = _brief.maxset = _brief.maxfrozenset = _brief.maxdeque = 30
_brief.maxdict = 30
_brief.maxstring = _brief.maxother = 600
_brief.maxlong = 80


def brief(value, limit=2000):
    try:
        text = _brief.repr(value)
    except Exception as exc:  # a broken __repr__ must not break the cell
        text = "<%s: repr failed: %s>" % (type(value).__name__, exc)
    if len(text) > limit:
        text = text[: limit - 20] + "...[+%d chars]" % (len(text) - limit + 20)
    return text


def _clip(text, n):
    text = text.replace("\n", "\\n")
    return text if len(text) <= n else text[:n] + "..."


def _size(value):
    try:
        return len(value)
    except Exception:
        return None


# --------------------------------------------------------------------------
# nested data: outline, leaves, dig
# --------------------------------------------------------------------------

# A dict with more keys than this whose values all look alike is treated as a
# table keyed by data (ids, names, dates), not as a record with fields.
_MAP_KEYS = 25
_OUTLINE_NODES = 100000
_OUTLINE_DEPTH = 100
_JSON_SAMPLE_CHARS = 4000000


class _Context:
    """Default of helpers that mean ``context`` when called without a value.

    ``None`` would be the wrong default: ``leaves(record.get("x"))`` must not
    silently walk everything when the record has no ``x``.
    """

    def __repr__(self):
        return "context"


_CONTEXT = _Context()


def _looks_like_json(text):
    head = text[:200].lstrip()
    if head[:1] not in ("{", "["):
        return False
    tail = text[-200:].rstrip()
    return tail[-1:] == ("}" if head[0] == "{" else "]")


def _looks_like_json_lines(text):
    first, newline, rest = text[:20000].partition("\n")
    if not newline or not rest.strip() or not _looks_like_json(first.strip()):
        return False
    try:
        json.loads(first)
    except (ValueError, RecursionError):
        return False
    return True


def _children(path, node):
    for key, item in node.items() if isinstance(node, dict) else enumerate(node):
        yield path + (key,), item


def leaves(value=_CONTEXT):
    """Every scalar inside nested dicts and lists, as ``(path, value)`` pairs.

    ``path`` is a tuple of keys and indexes that ``dig`` accepts. Walks
    ``context`` when called without an argument. Lazy, so it can be filtered
    or stopped early on data of any size.
    """
    if value is _CONTEXT:
        value = _NS.get("context")
    if not isinstance(value, (dict, list, tuple)):
        yield (), value
        return
    # An explicit stack, because data can nest deeper than Python can recurse.
    # ``open_ids`` holds the containers being walked, to step over a cycle.
    stack, open_ids = [(id(value), _children((), value))], {id(value)}
    while stack:
        for path, node in stack[-1][1]:
            if not isinstance(node, (dict, list, tuple)):
                yield path, node
            elif id(node) not in open_ids:
                open_ids.add(id(node))
                stack.append((id(node), _children(path, node)))
                break
        else:
            open_ids.discard(stack.pop()[0])


def dig(value, path, default=None):
    """The value at ``path`` (as produced by ``leaves`` and ``grep``), or ``default``."""
    if isinstance(path, str):
        raise TypeError("dig() takes a tuple of keys and indexes, e.g. ('rows', 0, 'name'); got the str %r" % path)
    for step in path:
        if isinstance(value, str):  # an index into text is never what a path means
            return default
        try:
            value = value[step]
        except (KeyError, IndexError, TypeError):
            return default
    return value


def _path_text(path):
    out = ""
    for step in path:
        if step == "*" or isinstance(step, int):
            out += "[%s]" % step
        elif isinstance(step, str) and step.isidentifier():
            out += ("." if out else "") + step
        else:
            out += "[%s]" % _clip(_key_text(step), 90)
    return out or "(top)"


class _Shape:
    """What was seen at one place in the structure, merged over list items."""

    __slots__ = ("kinds", "chars", "samples", "fields", "items", "count", "sizes", "cut", "values")

    def __init__(self):
        self.kinds = collections.Counter()
        self.chars = 0
        self.samples = []
        self.fields = {}
        self.items = None
        self.count = 0
        self.sizes = None  # (smallest, largest, how many)
        self.cut = 0  # records whose later fields were not looked at
        self.values = collections.Counter()  # short strings and how often; None once there are many


def _keyed_by_data(value):
    if len(value) <= _MAP_KEYS:
        return False
    return len({type(v) for v in itertools.islice(value.values(), 200)}) == 1


def _scalar_text(value):
    """``str(value)`` for a leaf, whatever it is and however large."""
    if isinstance(value, str):
        return value
    try:
        return str(value) if isinstance(value, (int, float)) else brief(value)
    except ValueError:  # Python refuses to print integers with thousands of digits
        return "<int, %d bits>" % value.bit_length()


def _merge_shape(shape, value, allow, state, weight=1.0, depth=0):
    """Add ``value`` to ``shape``, looking at no more than about ``allow`` values.

    Every part gets a fair share of what is left, and a list too long for its
    share is sampled evenly. Going straight through instead would spend
    everything on the start of the first long list. ``weight`` is how many
    values each one looked at stands for, so that sizes stay comparable.
    Returns ``(values looked at, characters of leaf data)``.
    """
    shape.count += 1
    used, total = 1, 0
    if isinstance(value, (dict, list, tuple)):
        is_dict = isinstance(value, dict)
        table = is_dict and _keyed_by_data(value)
        shape.kinds["map" if table else "object" if is_dict else "list"] += 1
        size = len(value)
        if table or not is_dict:
            low, high, seen = shape.sizes or (size, size, 0)
            shape.sizes = (min(low, size), max(high, size), seen + 1)
        if size and depth >= _OUTLINE_DEPTH:  # absurdly deep, or it contains itself
            shape.cut += 1
            state["sampled"] = True
            return used, total
        floor, entries = 1, value.items() if is_dict else enumerate(value)
        if (table or not is_dict) and size > allow:
            # A useful share for some items beats a glance at every item. The
            # golden ratio spreads the picks without falling in step with a
            # pattern in the data, such as alternating question and answer.
            floor, picks = 40, max(allow // 40, min(allow, 10))
            if table:
                entries = itertools.islice(entries, 0, None, -(-size // picks))
            else:
                entries = ((n, value[int(n * 0.6180339887498949 % 1 * size)]) for n in range(picks))
            weight *= size / picks
            size = picks
            state["sampled"] = True
        for i, (key, item) in enumerate(entries):
            if used >= allow and i:
                shape.cut += 1
                state["sampled"] = True
                break
            if table or not is_dict:
                child = shape.items = shape.items or _Shape()
            else:
                child = shape.fields.get(key)
                if child is None:
                    child = shape.fields[key] = _Shape()
            share = max(floor, (allow - used) // (size - i))
            seen, chars = _merge_shape(child, item, min(share, max(1, allow - used)), state, weight, depth + 1)
            used += seen
            total += chars
    else:
        if isinstance(value, str):
            kind = "str holding JSON" if len(value) > 40 and _looks_like_json(value) else "str"
            total = len(value) * weight
        elif value is None:
            kind = "null"
        else:
            kind, total = type(value).__name__, len(_scalar_text(value)) * weight
        shape.kinds[kind] += 1
        if shape.values is not None and value is not None:
            if isinstance(value, str) and len(value) <= 40 and (value in shape.values or len(shape.values) < 12):
                shape.values[value] += 1
            else:
                shape.values = None
        if len(shape.samples) < 3 and value is not None and value != "":
            shown = _clip(repr(value[:80]) if isinstance(value, str) else _scalar_text(value), 60)
            if shown not in shape.samples:
                shape.samples.append(shown)
    shape.chars += total
    return used, total


def _shape_lines(shape, label, depth, max_depth, total, out, limit):
    if len(out) >= limit:
        return
    kinds = [k for k in shape.kinds if k != "map"]
    if shape.kinds["map"]:
        kinds.append("map keyed by data")
    text = "%s%s: %s" % ("  " * (depth + 1), label, " | ".join(kinds))
    if shape.sizes:
        low, high, seen = shape.sizes
        size = format(low, ",") if low == high else "%s-%s" % (format(low, ","), format(high, ","))
        text += ", %s item%s" % (size, "" if high == 1 else "s") + (" each" if seen > 1 else "")
    if shape.count > 1 and not shape.sizes:
        text += " x%s" % format(shape.count, ",")
    if total and shape.chars >= 1000:
        text += " (%s chars, %d%%)" % (format(round(shape.chars), ","), round(100 * shape.chars / total))
    if shape.samples and not shape.fields and shape.items is None:
        if shape.values and sum(shape.values.values()) >= 2 * len(shape.values):  # a category, not free text
            text += "  one of " + ", ".join("%r x%s" % (v, format(n, ",")) for v, n in shape.values.most_common())
        else:
            text += "  e.g. " + ", ".join(shape.samples[:2])
    out.append(text)
    if (shape.fields or shape.items is not None) and depth >= max_depth:
        out[-1] += "  ... deeper levels not shown"
        return
    for i, (key, child) in enumerate(shape.fields.items()):
        if i >= 40:
            out.append("%s... %d more fields" % ("  " * (depth + 2), len(shape.fields) - 40))
            break
        shown = key if isinstance(key, str) and key.isidentifier() and len(key) <= 60 else _clip(_key_text(key), 60)
        if child.count < shape.kinds["object"] - shape.cut:
            shown += "?"
        _shape_lines(child, shown, depth + 1, max_depth, total, out, limit)
    if shape.items is not None:
        _shape_lines(shape.items, "[*]", depth + 1, max_depth, total, out, limit)


def _key_text(key):
    return repr(key[:200]) if isinstance(key, str) else brief(key, 200)


def _outline_text(value, depth=None, limit=80):
    shape, state = _Shape(), {"sampled": False}
    seen, _ = _merge_shape(shape, value, _OUTLINE_NODES, state)
    # As deep as fits: what matters in exported JSON often sits ten levels down.
    out = []
    for level in range(2, 40) if depth is None else (depth,):
        lines = []
        _shape_lines(shape, "(top)", -1, level, shape.chars, lines, limit)
        if out and (len(lines) >= limit or lines == out):
            break
        out = lines
    if len(out) >= limit or any(line.endswith("deeper levels not shown") for line in out):
        out.append("  ... (more; outline() a part of it)")
    if state["sampled"]:
        out.append(
            "  (from a sample of %s values: `x` counts are of the sample, chars are estimates)" % format(seen, ",")
        )
    return "\n".join(out)


def outline(value=_CONTEXT, depth=None):
    """Print the merged structure of nested data (``context`` by default).

    List items are folded together, so ten thousand records print as one.
    Each line shows the types seen, how often, how many characters of actual
    data sit below it, and a sample. ``name?`` is a field some items lack.
    It goes as deep as fits on a page unless ``depth`` says otherwise.
    """
    if value is _CONTEXT:
        value = _NS.get("context")
    if _is_file_map(value):
        print(_describe_files(value, "value"))
        return
    print(_outline_text(value, depth))


def _structure_lines(value):
    """Structure for ``describe``, only where the one-level summary hides something."""
    sample = value.values() if isinstance(value, dict) else value
    if not any(isinstance(v, (dict, list, tuple)) for v in itertools.islice(sample, 50)):
        return []
    text = _outline_text(value, None, 45)
    return ["  structure (merged over items; % is the share of all data characters):", text]


# --------------------------------------------------------------------------
# files: a dict of path -> text, which is how directories and archives load
# --------------------------------------------------------------------------


# Without a folder in front, "db.host" and "page.title" are settings, not files,
# so a bare name counts only with an extension that files really have.
_BARE_FILE = re.compile(
    r"[^/\\]+\.(txt|md|rst|log|csv|tsv|json|jsonl|ndjson|ya?ml|toml|ini|cfg|conf|env|lock|xml|html?|css|scss|svg|sql|"
    r"py|pyi|ipynb|[cm]?[jt]sx?|vue|svelte|rs|go|java|kt|swift|c|cc|cpp|h|hpp|cs|rb|php|pl|r|lua|scala|sh|bash|ps1|bat|"
    r"proto|graphql|tf|gradle|tex|diff|patch|srt|vtt|eml)$",
    re.IGNORECASE,
)
_NESTED_FILE = re.compile(r".*[/\\][^/\\]*\.\w{1,12}$", re.DOTALL)


def _is_file_map(value):
    if not isinstance(value, dict) or not value:
        return False
    named = 0
    for key, item in itertools.islice(value.items(), 200):
        if not isinstance(key, str) or not isinstance(item, str) or len(key) > 1000:
            return False
        named += (_NESTED_FILE.match(key) or _BARE_FILE.match(key)) is not None
    return named * 2 > min(len(value), 200)


def _describe_files(files, name):
    total = sum(len(t) for t in files.values())
    lines = ["%s: dict of %s files (path -> text), %s chars" % (name, format(len(files), ","), format(total, ","))]
    kinds, folders = {}, {}
    for path, text in files.items():
        base = path.rsplit("/", 1)[-1]
        kind = "." + base.rsplit(".", 1)[1].lower() if "." in base else base
        parts = path.split("/")
        for table, key in ((kinds, kind), (folders, "/".join(parts[: min(2, len(parts) - 1)]) or ".")):
            row = table.setdefault(key, [0, 0])
            row[0] += 1
            row[1] += len(text)
    for title, table, keep in (("types", kinds, 14), ("folders", folders, 24)):
        rows = sorted(table.items(), key=lambda kv: -kv[1][1])
        shown = ", ".join("%s x%d (%s)" % (k, n, format(c, ",")) for k, (n, c) in rows[:keep])
        lines.append("  %s: %s%s" % (title, shown, ", +%d more" % (len(rows) - keep) if len(rows) > keep else ""))
    if len(files) <= 60:
        lines.append("  files: " + ", ".join("%s (%s)" % (p, format(len(t), ",")) for p, t in files.items()))
    else:
        big = sorted(files.items(), key=lambda kv: -len(kv[1]))[:12]
        lines.append("  largest: " + ", ".join("%s (%s)" % (p, format(len(t), ",")) for p, t in big))
        top = [p for p in files if "/" not in p][:20]
        if top:
            lines.append("  top level: " + ", ".join(top))
    parsed, room = [], _JSON_SAMPLE_CHARS
    data = [p for p in files if p.lower().endswith(".json")]
    if len(data) * 2 > len(files):
        for path in data[:20]:
            if len(files[path]) <= room:  # this runs at every start, so parse only a little
                room -= len(files[path])
                try:
                    parsed.append(json.loads(files[path]))
                except (ValueError, RecursionError):
                    pass
    if parsed:
        lines.append("  the .json files are text; json.loads(%s[path]) gives this structure" % name)
        lines.append("  (merged over %d of %d files; %% is the share of data characters):" % (len(parsed), len(data)))
        lines.append(_outline_text(parsed, None, 45))
    return "\n".join(lines)


def describe(value, name="context"):
    """A compact structural summary of a value, safe for any size."""
    lines = []
    kind = type(value).__name__
    if value is None:
        return "%s is None (no data was supplied)" % name
    if isinstance(value, str):
        n = len(value)
        lines.append("%s: str, %s chars, %s lines" % (name, format(n, ","), format(value.count("\n") + 1, ",")))
        hints = []
        if _looks_like_json_lines(value):
            hints.append("looks like JSON Lines (json.loads each line, then outline() the list)")
        elif _looks_like_json(value):
            hints.append("looks like JSON (json.loads it, then outline() the result)")
        if re.search(r"^#{1,6} ", value[:20000], re.M):
            hints.append("has markdown headings")
        first = value[:2000].split("\n", 1)[0]
        if first.count(",") >= 3 or first.count("\t") >= 3:
            hints.append("first line looks like a delimited header")
        if hints:
            lines.append("  hints: " + "; ".join(hints))
        if n <= 1200:
            lines.append("  full text: " + repr(value))
        else:
            lines.append("  starts: " + repr(value[:600]))
            lines.append("  ends:   " + repr(value[-300:]))
        return "\n".join(lines)
    if isinstance(value, dict):
        if _is_file_map(value):
            return _describe_files(value, name)
        lines.append("%s: dict, %d keys" % (name, len(value)))
        for i, (k, v) in enumerate(value.items()):
            if i >= 40:
                lines.append("  ... %d more keys" % (len(value) - 40))
                break
            size = _size(v)
            meta = type(v).__name__ + ("" if size is None else ", len %s" % format(size, ","))
            lines.append("  [%s] (%s): %s" % (_clip(_key_text(k), 90), meta, _clip(brief(v, 160), 160)))
        return "\n".join(lines + _structure_lines(value))
    if isinstance(value, (list, tuple)):
        lines.append("%s: %s, %s items" % (name, kind, format(len(value), ",")))
        kinds = collections.Counter(type(v).__name__ for v in itertools.islice(value, 2000))
        if kinds:
            lines.append("  item types: " + ", ".join("%s x%d" % kv for kv in kinds.most_common(5)))
        sizes = [s for s in (_size(v) for v in itertools.islice(value, 2000)) if s is not None]
        if sizes:
            lines.append("  item sizes: min %d, max %d, total %s" % (min(sizes), max(sizes), format(sum(sizes), ",")))
        for i, v in enumerate(value[:3]):
            lines.append("  [%d]: %s" % (i, _clip(brief(v, 300), 300)))
        if len(value) > 4:
            lines.append("  ...")
        if len(value) > 3:
            lines.append("  [%d]: %s" % (len(value) - 1, _clip(brief(value[-1], 300), 300)))
        return "\n".join(lines + _structure_lines(value))
    size = _size(value)
    shape = getattr(value, "shape", None)
    lines.append(
        "%s: %s%s%s"
        % (
            name,
            type(value).__module__ + "." + kind,
            "" if size is None else ", len %s" % format(size, ","),
            "" if shape is None else ", shape %s" % (shape,),
        )
    )
    lines.append("  " + _clip(brief(value, 800), 800))
    return "\n".join(lines)


def chunk(text, size=20000, overlap=0, sep=None):
    """Split text into pieces of at most ``size`` characters.

    Pieces end on a natural boundary when one exists in the last quarter of
    the window: ``sep`` if given, otherwise a blank line, then a newline, then
    a space. ``overlap`` repeats that many trailing characters at the start of
    the next piece. Lists are grouped into sub-lists whose total length stays
    under ``size``.
    """
    if size <= 0:
        raise ValueError("size must be positive")
    if isinstance(text, (list, tuple)):
        groups, current, used = [], [], 0
        for item in text:
            cost = len(item) if hasattr(item, "__len__") else 1
            if current and used + cost > size:
                groups.append(current)
                current, used = [], 0
            current.append(item)
            used += cost
        if current:
            groups.append(current)
        return groups
    if not isinstance(text, str):
        raise TypeError("chunk() takes a str or a list, got %s" % type(text).__name__)
    if overlap < 0 or overlap >= size:
        raise ValueError("overlap must be >= 0 and smaller than size")
    seps = [sep] if sep else ["\n\n", "\n", " "]
    pieces, start, n = [], 0, len(text)
    while start < n:
        end = min(start + size, n)
        if end < n:
            floor = start + (size * 3) // 4
            for s in seps:
                cut = text.rfind(s, floor, end)
                if cut != -1:
                    end = cut + len(s)
                    break
        pieces.append(text[start:end])
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return pieces


class Hit(collections.namedtuple("Hit", "start end match snippet")):
    """One ``grep`` match. ``path`` and ``line`` say where it is.

    Still a four-field tuple, so unpacking and indexing keep working.
    """

    path = ()
    line = 0

    def __repr__(self):
        where = _path_text(self.path) + ", " if self.path else ""
        return "Hit(%sline %d, match=%r, snippet=%r)" % (where, self.line, self.match, self.snippet)


def _texts(value, keep):
    """``(path, text)`` for every string in ``value`` whose path passes ``keep``."""
    if isinstance(value, str):
        yield (), value
        return
    for path, leaf in leaves(value):
        if isinstance(leaf, bool) or leaf is None:
            continue
        if keep is None or keep(path):
            yield path, _scalar_text(leaf)


def _path_filter(where):
    if where is None:
        return None
    globs = [where] if isinstance(where, str) else list(where)
    rules = [re.compile(fnmatch.translate(g), re.IGNORECASE).match for g in globs]

    def keep(path):
        names = [str(p) for p in path if not isinstance(p, int)]
        names += [n.rsplit("/", 1)[-1] for n in names if "/" in n]
        return any(rule(n) for rule in rules for n in names)

    return keep


def grep(pattern, text=None, window=120, limit=50, flags=re.IGNORECASE, where=None):
    """Regex search returning up to ``limit`` hits with surrounding text.

    Each hit has ``.match``, ``.snippet`` (the match with ``window``
    characters on each side), ``.start``, ``.end`` and ``.line``. Searches
    ``context`` when ``text`` is omitted. In a dict or list every string and
    number inside is searched and ``.path`` tells where the hit is; pass
    ``where`` (a glob or a list of globs, such as ``"*.ts"`` or ``"prompt"``)
    to search only under matching keys or file names.
    """
    if text is None:
        text = _NS.get("context")
    if not isinstance(text, (str, dict, list, tuple)):
        raise TypeError("grep() searches a str, dict or list; got %s" % type(text).__name__)
    rule = re.compile(pattern, flags)
    hits = []
    for path, body in _texts(text, _path_filter(where)):
        line, seen = 1, 0
        for m in rule.finditer(body):
            a, b = max(0, m.start() - window), min(len(body), m.end() + window)
            hit = Hit(m.start(), m.end(), m.group(0), body[a:b])
            line += body.count("\n", seen, m.start())
            seen = m.start()
            hit.path, hit.line = path, line
            hits.append(hit)
            if len(hits) >= limit:
                return hits
    return hits


def peek(value=None, name=None):
    """Print a structural summary of a value (``context`` by default)."""
    if value is None and name is None:
        value, name = _NS.get("context"), "context"
    print(describe(value, name or "value"))


# --------------------------------------------------------------------------
# host calls
# --------------------------------------------------------------------------

_WIRE = None
_NS = {}
_PENDING = {}
_PENDING_LOCK = threading.Lock()
_IDS = itertools.count(1)
_TOOL_NAMES = set()


class _Slot:
    __slots__ = ("event", "reply")

    def __init__(self):
        self.event = threading.Event()
        self.reply = None


def host_call(kind, **payload):
    slot = _Slot()
    cid = next(_IDS)
    with _PENDING_LOCK:
        _PENDING[cid] = slot
    try:
        _WIRE.send(dict(payload, op="call", id=cid, kind=kind))
        slot.event.wait()
    finally:
        with _PENDING_LOCK:
            _PENDING.pop(cid, None)
    reply = slot.reply
    if reply is None:
        raise SubcallError("host went away")
    if not reply.get("ok"):
        raise _ERRORS.get(reply.get("etype"), SubcallError)(reply.get("error", "call failed"))
    value = decode(reply.get("value"))
    failed = reply.get("failed")
    if failed:
        for index, message in failed.items():
            value[int(index)] = Failed(message)
        print(
            "[%s] %d of %d items failed; failed entries are falsy Failed(...) objects" % (kind, len(failed), len(value))
        )
    return value


def _check_schema(schema):
    if schema is not None and not isinstance(schema, dict):
        raise TypeError("schema must be a JSON Schema dict, e.g. {'type': 'array', 'items': {'type': 'string'}}")
    return schema


def ask(prompt, data=None, *, schema=None):
    """One sub-model completion. Returns text, or parsed JSON when ``schema`` is given."""
    return host_call(
        "ask",
        prompt=as_text(prompt),
        data=None if data is None else as_text(data),
        schema=_check_schema(schema),
    )


def _check_items(name, items):
    """Refuse things that iterate into nonsense: one model call per character, or per key."""
    if isinstance(items, (str, bytes, bytearray)):
        raise TypeError("%s() needs a list of items, got one %s; split it with chunk()" % (name, type(items).__name__))
    if isinstance(items, dict):
        raise TypeError("%s() needs a list of items, got a dict; pass list(d.items()) or list(d.values())" % name)
    return items


def ask_map(prompt, items=None, *, schema=None):
    """Run ``ask`` over many items in parallel; results keep the input order.

    ``ask_map(prompt, items)`` applies one prompt to every item.
    ``ask_map([p1, p2, ...])`` runs a list of independent prompts.
    """
    if items is None:
        if isinstance(prompt, str):
            raise TypeError("ask_map(prompt, items) needs items, or pass a list of prompts")
        jobs = [{"prompt": as_text(p), "data": None} for p in _check_items("ask_map", prompt)]
    else:
        text = as_text(prompt)
        jobs = [{"prompt": text, "data": as_text(item)} for item in _check_items("ask_map", items)]
    if not jobs:
        return []
    return host_call("ask_map", jobs=jobs, schema=_check_schema(schema))


def _split_tools(tools):
    if tools is None:
        return None, []
    names, sources = [], []
    for t in tools:
        if isinstance(t, str):
            names.append(t)
        elif callable(t) and getattr(t, "__name__", None) in _TOOL_NAMES:
            names.append(t.__name__)
        elif callable(t):
            try:
                sources.append(inspect.getsource(t))
            except (OSError, TypeError):
                raise TypeError("cannot pass %r to a sub-agent: its source is unavailable" % (t,)) from None
        else:
            raise TypeError("tools must be tool names or functions, got %r" % (t,))
    return names, sources


def delegate(task, data=None, *, schema=None, tools=None, whole=False):
    """Hand a sub-task to a sub-agent that has its own REPL. Returns its answer."""
    names, sources = _split_tools(tools)
    return host_call(
        "delegate",
        task=as_text(task),
        data=jsonable(data),
        schema=_check_schema(schema),
        tools=names,
        helpers=sources,
        whole=bool(whole),
    )


def delegate_map(task, items, *, schema=None, tools=None):
    """Run one sub-agent per item in parallel; results keep the input order."""
    names, sources = _split_tools(tools)
    items = [jsonable(item) for item in _check_items("delegate_map", items)]
    if not items:
        return []
    return host_call(
        "delegate_map", task=as_text(task), items=items, schema=_check_schema(schema), tools=names, helpers=sources
    )


def submit(value=None):
    """Finish the task with ``value`` as the answer. Nothing after it runs."""
    raise _Submit(value)


def _make_tool(meta):
    name = meta["name"]

    def tool(*args, **kwargs):
        return host_call("tool", name=name, args=jsonable(list(args)), kwargs=jsonable(kwargs))

    tool.__name__ = tool.__qualname__ = name
    tool.__doc__ = meta.get("doc") or None
    tool.__rlm_signature__ = meta.get("signature") or "(...)"
    return tool


# --------------------------------------------------------------------------
# cell execution
# --------------------------------------------------------------------------

_CELLS = itertools.count(1)
_DEFS = {}  # name -> source of what def, class or a class factory bound to it
_DEF_SITES = {}  # name -> (file, line), only for a def inside an if, try or with
_IMPORTS = {}  # import statement -> the name it binds (None for a star import)
_LOOP = None
_BASELINE = set()

# True only while code from a cell runs. An interrupt that comes later must not
# hit the code that reports the result, or the host would never get one.
_INTERRUPTIBLE = False


def _on_sigint(signum, frame):
    if _INTERRUPTIBLE:
        raise KeyboardInterrupt


def _interruptible(on):
    global _INTERRUPTIBLE
    _INTERRUPTIBLE = on


def _show(value):
    if value is not None:
        print(brief(value))


def _format_error(exc):
    if isinstance(exc, SyntaxError):
        return "".join(traceback.format_exception_only(type(exc), exc)).rstrip()
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename.startswith("<cell ")]
    parts = []
    if frames:
        parts.append("Traceback (most recent call last):\n")
        for frame in frames[-8:]:
            parts.append("  %s, line %s, in %s\n" % (frame.filename, frame.lineno, frame.name))
            if frame.line:
                parts.append("    %s\n" % frame.line.strip())
    parts.extend(traceback.format_exception_only(type(exc), exc))
    return "".join(parts).rstrip()


# Calls whose result is a class, worth replaying when assigned to a name.
_CLASS_FACTORIES = {"namedtuple", "NamedTuple", "TypedDict", "make_dataclass", "Enum", "IntEnum", "StrEnum", "Flag"}
_FUTURE_ANNOTATIONS = "from __future__ import annotations\n"


def _module_level(body, nested=False):
    """``(statement, nested)`` for everything that binds names in the namespace."""
    for node in body:
        yield node, nested
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for part in ("body", "orelse", "finalbody"):
            for item in _module_level(getattr(node, part, None) or [], True):
                yield item
        for handler in getattr(node, "handlers", None) or []:
            for item in _module_level(handler.body, True):
                yield item


def _import_statements(node):
    if isinstance(node, ast.Import):
        for alias in node.names:
            text = "import " + alias.name + (" as " + alias.asname if alias.asname else "")
            yield text, alias.asname or alias.name.split(".")[0]
    elif not node.level and node.module != "__future__":
        for alias in node.names:
            text = "from %s import %s" % (node.module, alias.name) + (" as " + alias.asname if alias.asname else "")
            yield text, None if alias.name == "*" else alias.asname or alias.name


def _forget_def(name):
    _DEFS.pop(name, None)
    _DEF_SITES.pop(name, None)


def _remember_defs(tree, code, filename):
    """Note the source of imports, functions and classes, so a session can replay them."""
    # The same line breaks as the parser: str.splitlines knows several more.
    lines = code.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    nodes = list(_module_level(tree.body))
    postponed = any(
        isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
        for n, _ in nodes
    )
    defined = {}
    for node, nested in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for text, name in _import_statements(node):
                _IMPORTS.pop(text, None)
                _IMPORTS[text] = name
                _forget_def(name)
            continue
        site = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name, first = node.name, min([node.lineno] + [d.lineno for d in node.decorator_list])
            site = (filename, first) if nested else None
        elif isinstance(node, ast.Assign):
            names = [n.id for target in node.targets for n in ast.walk(target) if isinstance(n, ast.Name)]
            for name in names:
                _forget_def(name)  # whatever the name meant before, it no longer does
            func = node.value.func if isinstance(node.value, ast.Call) else None
            called = getattr(func, "id", None) or getattr(func, "attr", None)
            if nested or len(names) != 1 or called not in _CLASS_FACTORIES:
                continue
            name, first = names[0], node.lineno
        else:
            continue
        defined.setdefault(name, []).append(nested)
        source = "\n".join(lines[first - 1 : node.end_lineno])
        if nested:  # keep the indentation: the body may hold multi-line strings
            source = "if True:\n" + source
        _DEFS[name] = (_FUTURE_ANNOTATIONS if postponed else "") + source
        _DEF_SITES.pop(name, None)
        if site:
            _DEF_SITES[name] = site
    for name, places in defined.items():
        if len(places) > 1 and any(places):  # one per branch: no telling which one ran
            _forget_def(name)


def _run_async(coroutine):
    task = _LOOP.create_task(coroutine)
    try:
        _interruptible(True)
        _LOOP.run_until_complete(task)
    finally:
        _interruptible(False)
        if not task.done():
            # Interrupted. Left alone, it would resume inside the next cell that awaits.
            task.cancel()
            _LOOP.run_until_complete(asyncio.wait([task], timeout=1))


def run_cell(code, capture):
    global _LOOP
    number = next(_CELLS)
    filename = "<cell %d>" % number
    linecache.cache[filename] = (len(code), None, code.splitlines(True), filename)
    outcome = {"error": None, "submitted": False, "value": None, "interrupted": False}
    try:
        tree = ast.parse(code, filename)
        _remember_defs(tree, code, filename)
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last = tree.body[-1]
            shown = ast.Expr(ast.Call(ast.Name("__rlm_show__", ast.Load()), [last.value], []))
            tree.body[-1] = ast.copy_location(shown, last)
            ast.fix_missing_locations(tree)
        compiled = compile(tree, filename, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        if compiled.co_flags & inspect.CO_COROUTINE:
            if _LOOP is None:
                _LOOP = asyncio.new_event_loop()
            _run_async(eval(compiled, _NS))
        else:
            try:
                _interruptible(True)
                exec(compiled, _NS)
            finally:
                _interruptible(False)
    except _Submit as done:
        value = done.value
        if callable(value) or isinstance(value, types.ModuleType):
            outcome["error"] = (
                "submit() needs data, not %s. Pass the value itself (str, number, list, dict...)."
                % type(value).__name__
            )
        else:
            outcome["submitted"] = True
            outcome["value"] = jsonable(value)
    except KeyboardInterrupt:
        outcome["interrupted"] = True
        outcome["error"] = "Interrupted: the cell ran past its time limit and was stopped. Variables are intact."
    except SystemExit:
        outcome["error"] = "SystemExit ignored: use submit(value) to finish."
    except BaseException as exc:  # noqa: BLE001 - everything is reported to the model
        outcome["error"] = _format_error(exc)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    _drain_fd_output()
    outcome["stdout"] = capture.getvalue()
    return outcome


# --------------------------------------------------------------------------
# sessions: snapshot, restore, inventory
# --------------------------------------------------------------------------


def _user_names():
    for name, value in list(_NS.items()):
        if name.startswith("_") or isinstance(value, types.ModuleType):
            continue
        if name in _BASELINE and name != "context":
            continue
        yield name, value


def inventory():
    rows = []
    for name, value in _user_names():
        if name == "context":
            continue
        kind = "def" if name in _DEFS and callable(value) else type(value).__name__
        rows.append({"name": name, "type": kind, "preview": _clip(brief(value, 200), 200)})
    return rows


class _CannotSave(Exception):
    pass


class _Pickler(pickle.Pickler):
    """Refuses what would pickle by name but have nothing behind the name later."""

    def __init__(self, file, known):
        super().__init__(file, protocol=4)
        self._known = known

    def reducer_override(self, obj):
        if getattr(obj, "__module__", None) == "__main__":
            name = getattr(obj, "__qualname__", None)  # classes and functions have one, instances do not
            if isinstance(name, str) and name.split(".")[0] not in self._known:
                raise _CannotSave("uses %s, whose source is not known" % name)
        return NotImplemented


def _comes_from_def(name, value):
    if name not in _DEFS or not callable(value):
        return False
    site = _DEF_SITES.get(name)
    if site is None:
        return True
    # A def under an if or except may not be the one that ran.
    code = getattr(inspect.unwrap(value), "__code__", None)
    if code is not None:
        return (code.co_filename, code.co_firstlineno) == site
    return getattr(value, "__module__", None) == "__main__"


def snapshot(max_bytes):
    saved, skipped = {}, {}
    names = dict(_user_names())
    defs = {name: _DEFS[name] for name, value in names.items() if _comes_from_def(name, value)}
    known = _BASELINE.union(defs)
    for name, value in names.items():
        if name in defs:
            continue
        buffer = io.BytesIO()
        try:
            _Pickler(buffer, known).dump(value)
        except _CannotSave as exc:
            skipped[name] = str(exc)
            continue
        except Exception as exc:
            skipped[name] = "not picklable (%s)" % type(exc).__name__
            continue
        if buffer.tell() > max_bytes:
            skipped[name] = "too large (%s bytes)" % format(buffer.tell(), ",")
            continue
        saved[name] = base64.b64encode(buffer.getvalue()).decode("ascii")
    imports = [[text, name] for text, name in _IMPORTS.items() if name is None or name in _NS]
    return {"vars": saved, "defs": defs, "imports": imports, "skipped": skipped}


def restore(state):
    """Put a snapshot back. Returns ``{name: reason}`` for what could not be."""
    failed = {}
    for text, name in state.get("imports") or []:
        try:
            exec(compile(text, "<restored import>", "exec"), _NS)
            _IMPORTS[text] = name
        except Exception as exc:
            failed[name or text] = "%s: %s" % (type(exc).__name__, exc)

    def load(name, source, blob):
        if source is None:
            _NS[name] = pickle.loads(base64.b64decode(blob))
            return
        filename = "<restored %s>" % name
        linecache.cache[filename] = (len(source), None, source.splitlines(True), filename)
        exec(compile(source, filename, "exec"), _NS)
        _DEFS[name] = source

    # A default argument may need a variable, a variable may need a class, a
    # class may need another class: go round until nothing more succeeds.
    pending = [(name, None, blob) for name, blob in (state.get("vars") or {}).items()]
    pending += [(name, source, None) for name, source in (state.get("defs") or {}).items()]
    while pending:
        left = []
        for item in pending:
            try:
                load(*item)
                failed.pop(item[0], None)
            except Exception as exc:
                failed[item[0]] = "%s: %s" % (type(exc).__name__, exc)
                left.append(item)
        if len(left) == len(pending):
            break
        pending = left
    return failed


# --------------------------------------------------------------------------
# main loop
# --------------------------------------------------------------------------
# main loop
# --------------------------------------------------------------------------


_SYNC_MARK = b"\x00\x01rlm-sync\x01\x00"
_SYNCED = threading.Event()


def _pump(fd, capture):
    """Copy raw bytes written to the process-level stdout/stderr into the capture."""
    decoder = __import__("codecs").getincrementaldecoder("utf-8")("replace")
    held = b""
    while True:
        try:
            data = os.read(fd, 65536)
        except OSError:
            return
        if not data:
            return
        data = held + data
        held = b""
        seen = _SYNC_MARK in data
        if seen:
            data = data.replace(_SYNC_MARK, b"")
        else:
            # keep back a possible partial marker at the end of this read
            for k in range(len(_SYNC_MARK) - 1, 0, -1):
                if data.endswith(_SYNC_MARK[:k]):
                    held, data = data[-k:], data[:-k]
                    break
        if data:
            capture.write(decoder.decode(data))
        if seen:
            _SYNCED.set()


def _drain_fd_output():
    """Wait until everything already written to fd 1/2 has reached the capture."""
    if not _PUMPING:
        return
    _SYNCED.clear()
    try:
        os.write(1, _SYNC_MARK)
    except OSError:
        return
    _SYNCED.wait(1.0)


_PUMPING = []


def _apply_limits(config):
    """Returns the problems met, because a limit that is not there must not look as if it were."""
    memory_mb = config.get("memory_mb")
    if memory_mb:
        try:
            import resource

            limit = int(memory_mb) * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except Exception as exc:
            return ["the memory limit of %s MB is not in force on this system (%s)" % (memory_mb, exc)]
    return []


def main():
    global _WIRE, _NS

    # Claim private copies of the protocol streams, then point the process's
    # real stdin at nothing and its stdout/stderr at the capture buffer, so
    # neither model code nor a child process can read or corrupt the protocol.
    proto_in = os.fdopen(os.dup(0), "rb")
    proto_out = os.fdopen(os.dup(1), "wb")
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdin = open(os.devnull, "r")

    _WIRE = Wire(proto_in, proto_out)
    init = _WIRE.recv()
    if not init or init.get("op") != "init":
        os._exit(2)
    config = init.get("config") or {}
    capture = Capture(config.get("capture_limit", 200000))

    try:
        read_fd, write_fd = os.pipe()
        os.dup2(write_fd, 1)
        os.dup2(write_fd, 2)
        os.close(write_fd)
        threading.Thread(target=_pump, args=(read_fd, capture), daemon=True).start()
        _PUMPING.append(True)
    except OSError:
        pass
    sys.stdout = sys.stderr = capture

    problems = _apply_limits(config)

    module = types.ModuleType("__main__")
    sys.modules["__main__"] = module
    _NS = module.__dict__
    _NS.update(
        __builtins__=builtins,
        __rlm_show__=_show,
        context=decode(init.get("context")),
        ask=ask,
        ask_map=ask_map,
        delegate=delegate,
        delegate_map=delegate_map,
        submit=submit,
        peek=peek,
        chunk=chunk,
        grep=grep,
        outline=outline,
        leaves=leaves,
        dig=dig,
        Hit=Hit,
        Failed=Failed,
        SubcallError=SubcallError,
        BudgetExceeded=BudgetExceeded,
        DelegationRefused=DelegationRefused,
        ToolError=ToolError,
    )
    for meta in init.get("tools") or []:
        _NS[meta["name"]] = _make_tool(meta)
        _TOOL_NAMES.add(meta["name"])
    for i, source in enumerate(init.get("helpers") or []):
        try:
            filename = "<helper %d>" % (i + 1)
            linecache.cache[filename] = (len(source), None, source.splitlines(True), filename)
            tree = ast.parse(source, filename)
            _remember_defs(tree, source, filename)
            exec(compile(tree, filename, "exec"), _NS)
        except Exception as exc:
            problems.append("helper %d failed to load: %s: %s" % (i + 1, type(exc).__name__, exc))
    _BASELINE.update(_NS.keys())
    _BASELINE.difference_update(_DEFS.keys())

    inbox = collections.deque()
    ready = threading.Condition()

    def reader():
        while True:
            try:
                msg = _WIRE.recv()
            except Exception:
                msg = None
            if msg is None:
                os._exit(0)
            if msg.get("op") == "reply":
                with _PENDING_LOCK:
                    slot = _PENDING.get(msg.get("id"))
                if slot is not None:
                    slot.reply = msg
                    slot.event.set()
                continue
            with ready:
                inbox.append(msg)
                ready.notify()

    threading.Thread(target=reader, daemon=True).start()

    helper_names = sorted(n for n in _DEFS if n in _NS)
    _WIRE.send(
        {
            "op": "ready",
            "summary": describe(_NS.get("context")),
            "size": text_size(_NS.get("context")),
            "python": "%d.%d.%d" % sys.version_info[:3],
            "helpers": helper_names,
            "problems": problems,
        }
    )

    while True:
        with ready:
            while not inbox:
                try:
                    ready.wait()
                except KeyboardInterrupt:
                    pass  # a late interrupt for a cell that already finished
            msg = inbox.popleft()
        op = msg.get("op")
        try:
            if op == "exec":
                capture.reset()
                started = time.monotonic()
                outcome = run_cell(msg.get("code", ""), capture)
                outcome.update(op="done", id=msg.get("id"), seconds=round(time.monotonic() - started, 4))
                _WIRE.send(outcome)
            elif op == "set_context":
                _NS["context"] = decode(msg.get("context"))
                value = _NS["context"]
                _WIRE.send(
                    {
                        "op": "context",
                        "id": msg.get("id"),
                        "summary": describe(value),
                        "size": text_size(value),
                    }
                )
            elif op == "describe":
                value = _NS.get("context")
                _WIRE.send(
                    {
                        "op": "context",
                        "id": msg.get("id"),
                        "summary": describe(value),
                        "size": text_size(value),
                    }
                )
            elif op == "inventory":
                _WIRE.send({"op": "inventory", "id": msg.get("id"), "rows": inventory()})
            elif op == "snapshot":
                state = snapshot(int(msg.get("max_bytes") or 50_000_000))
                _WIRE.send({"op": "snapshot", "id": msg.get("id"), "state": state})
            elif op == "restore":
                failed = restore(msg.get("state") or {})
                _WIRE.send({"op": "restored", "id": msg.get("id"), "failed": failed})
            elif op == "ping":
                _WIRE.send({"op": "pong", "id": msg.get("id")})
            elif op == "shutdown":
                os._exit(0)
        except KeyboardInterrupt:
            continue
        except BaseException as exc:  # noqa: BLE001
            _WIRE.send({"op": "fault", "id": msg.get("id"), "error": "%s: %s" % (type(exc).__name__, exc)})


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except Exception:
        pass
    main()
