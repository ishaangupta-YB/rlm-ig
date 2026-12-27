"""JSON Schema support without dependencies.

Two jobs: turn a Python type into a schema (:func:`to_schema`), and check a
value against a schema (:func:`validate`). The validator covers the subset of
JSON Schema that typed Python and Pydantic actually emit. Other keywords
(``format``, ``if``, ``contains``, ...) are shown to the model but not checked.
"""

from __future__ import annotations

import collections.abc as cabc
import contextlib
import dataclasses
import enum
import json
import re
import types
import typing
from typing import Any

from .errors import SchemaError

_PRIMITIVES: dict[Any, dict] = {
    str: {"type": "string"},
    int: {"type": "integer"},
    float: {"type": "number"},
    bool: {"type": "boolean"},
    type(None): {"type": "null"},
    list: {"type": "array"},
    tuple: {"type": "array"},
    set: {"type": "array"},
    dict: {"type": "object"},
}


def to_schema(spec: Any) -> dict | None:
    """Convert ``spec`` to a JSON Schema dict.

    Accepts a schema dict (returned unchanged), a Pydantic model class, a
    dataclass, a ``TypedDict``, or an ordinary type hint such as ``int``,
    ``list[str]`` or ``dict[str, float] | None``.
    """
    if spec is None:
        return None
    if isinstance(spec, dict):
        check_schema(spec)
        return spec
    try:
        schema = _hoist(_from_hint(spec))
    except SchemaError:
        raise
    except Exception as exc:
        raise SchemaError(f"cannot build a JSON Schema from {spec!r}: {exc}") from exc
    check_schema(schema)
    return schema


def _hoist(schema: dict) -> dict:
    """Move ``$defs`` of embedded schemas to the root, where their ``$ref`` values look.

    Pydantic emits a complete schema per model, so ``list[Model]`` holds one
    below ``items``. A name used for two different definitions gets a suffix.
    """
    shared: dict[str, Any] = {}

    def visit(node: Any, names: dict[str, str]) -> Any:
        if isinstance(node, list):
            return [visit(item, names) for item in node]
        if not isinstance(node, dict):
            return node
        own = node.get("$defs")
        if isinstance(own, dict):
            names = dict(names)
            for name, body in own.items():
                new, n = name, 2
                while new in originals and originals[new] != body:
                    new, n = f"{name}_{n}", n + 1
                originals[new] = body
                names[name] = new
            for name, body in own.items():
                if names[name] not in shared:
                    shared[names[name]] = {}
                    shared[names[name]] = visit(body, names)
        out = {}
        for key, item in node.items():
            if key == "$defs":
                continue
            if key == "$ref" and isinstance(item, str) and item.startswith("#/$defs/"):
                out[key] = "#/$defs/" + names.get(item[8:], item[8:])
            else:
                out[key] = visit(item, names)
        return out

    originals: dict[str, Any] = {}
    out = visit(schema, {})
    return {**out, "$defs": shared} if shared else out


_KEYED = ("properties", "patternProperties", "$defs", "definitions")
_LISTED = ("allOf", "anyOf", "oneOf", "prefixItems")
_NESTED = ("items", "additionalProperties", "not")


def check_schema(schema: Any) -> None:
    """Raise :class:`SchemaError` for a schema that could not be checked against.

    Run before any model is paid: a pattern that does not compile or a
    reference that leads nowhere would otherwise surface with the first answer.
    """

    def visit(node: Any, path: str) -> None:
        if isinstance(node, bool) or node is None:
            return
        if not isinstance(node, dict):
            raise SchemaError(f"schema {path}: expected an object, got {_kind(node)}")
        kinds = node.get("type")
        for kind in kinds if isinstance(kinds, list) else [kinds] if kinds is not None else []:
            if not isinstance(kind, str) or kind not in _TYPE_CHECKS:
                raise SchemaError(f"schema {path}: unknown type {kind!r}; use one of {', '.join(_TYPE_CHECKS)}")
        for pattern in [node.get("pattern"), *(node.get("patternProperties") or {})]:
            if pattern is not None:
                try:
                    re.compile(pattern)
                except (re.error, TypeError) as exc:
                    raise SchemaError(f"schema {path}: pattern {pattern!r} does not work in Python: {exc}") from None
        seen = set()
        target = node
        while isinstance(target, dict) and "$ref" in target:
            ref = target["$ref"]
            if ref in seen:
                raise SchemaError(f"schema {path}: $ref {ref!r} only refers to itself")
            seen.add(ref)
            target = _resolve(ref, schema)
        for key in _KEYED:
            for name, sub in (node.get(key) or {}).items():
                visit(sub, f"{path}.{key}.{name}")
        for key in _LISTED:
            for i, sub in enumerate(node.get(key) or []):
                visit(sub, f"{path}.{key}[{i}]")
        for key in _NESTED:
            if isinstance(node.get(key), dict):
                visit(node[key], f"{path}.{key}")

    try:
        visit(schema, "$")
    except (AttributeError, TypeError) as exc:
        raise SchemaError(f"the schema is malformed: {exc}") from exc


def _from_hint(hint: Any) -> dict:
    if hint is Any or hint is object:
        return {}
    if hint in _PRIMITIVES:
        return dict(_PRIMITIVES[hint])
    if hasattr(hint, "model_json_schema"):  # Pydantic v2 model
        return hint.model_json_schema()
    if hasattr(hint, "schema") and hasattr(hint, "__fields__"):  # Pydantic v1 model
        return hint.schema()
    origin = typing.get_origin(hint)
    args = typing.get_args(hint)
    if origin in (list, set, frozenset, cabc.Sequence, cabc.Iterable, cabc.Collection):
        return {"type": "array", "items": _from_hint(args[0])} if args else {"type": "array"}
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return {"type": "array", "items": _from_hint(args[0])}
        if args:
            return {
                "type": "array",
                "prefixItems": [_from_hint(a) for a in args],
                "minItems": len(args),
                "maxItems": len(args),
            }
        return {"type": "array"}
    if origin is dict:
        if len(args) == 2:
            return {"type": "object", "additionalProperties": _from_hint(args[1])}
        return {"type": "object"}
    if origin is typing.Literal:
        return {"enum": list(args)}
    if origin is typing.Union or origin is types.UnionType:
        return {"anyOf": [_from_hint(a) for a in args]}
    if origin is typing.Annotated:
        return _from_hint(args[0])
    if isinstance(hint, type) and issubclass(hint, enum.Enum):
        return {"enum": [member.value for member in hint]}
    if dataclasses.is_dataclass(hint) and isinstance(hint, type):
        hints = typing.get_type_hints(hint)
        props, required = {}, []
        for f in dataclasses.fields(hint):
            props[f.name] = _from_hint(hints.get(f.name, Any))
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                required.append(f.name)
        # `build` cannot accept other keys, so do not let the model submit any.
        return {"type": "object", "properties": props, "required": required, "additionalProperties": False}
    if isinstance(hint, type) and issubclass(hint, dict) and hasattr(hint, "__annotations__"):  # TypedDict
        hints = typing.get_type_hints(hint)
        required = sorted(getattr(hint, "__required_keys__", hints.keys()))
        return {"type": "object", "properties": {k: _from_hint(v) for k, v in hints.items()}, "required": required}
    raise SchemaError(
        f"unsupported output type {hint!r}; use a JSON Schema dict, a basic type hint, a dataclass, or a Pydantic model"
    )


# ------------------------------------------------------------------ building


def build(hint: Any, value: Any) -> Any:
    """Turn a validated JSON value into ``hint``, recursing into containers.

    Dataclasses are built from dicts at every level, so ``list[Incident]``
    inside a dataclass gives ``Incident`` instances. Pydantic models are built
    with ``model_validate``. ``list[X]``, ``tuple[X, ...]``, ``dict[str, X]``
    and ``X | None`` are followed into. ``TypedDict``, ``Literal``, enum and
    plain values are returned unchanged. Raises ``TypeError`` or
    ``ValueError`` when ``value`` does not fit ``hint``.
    """
    if hint is Any or hint is None:
        return value
    if hasattr(hint, "model_validate"):  # Pydantic v2 model
        return hint.model_validate(value)
    origin = typing.get_origin(hint)
    args = typing.get_args(hint)
    if origin is typing.Annotated:
        return build(args[0], value)
    if origin is typing.Literal:
        return value
    if origin is typing.Union or origin is types.UnionType:
        if value is None and type(None) in args:
            return None
        failures = []
        for arg in args:
            if arg is type(None):
                continue
            try:
                return build(arg, value)
            except (TypeError, ValueError, KeyError) as exc:
                failures.append(f"{arg!r}: {exc}")
        raise TypeError(f"{value!r} fits none of {hint!r} ({'; '.join(failures)})")
    if origin in (list, set, frozenset, cabc.Sequence, cabc.Iterable, cabc.Collection):
        items = _as_list(value, hint)
        built = [build(args[0], v) for v in items] if args else list(items)
        return built if origin not in (set, frozenset) else origin(built)
    if origin is tuple:
        items = _as_list(value, hint)
        if not args:
            return tuple(items)
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(build(args[0], v) for v in items)
        if len(args) != len(items):
            raise ValueError(f"expected {len(args)} items for {hint!r}, got {len(items)}")
        return tuple(build(a, v) for a, v in zip(args, items, strict=True))
    if origin is dict:
        if not isinstance(value, dict):
            raise TypeError(f"expected an object for {hint!r}, got {type(value).__name__}")
        return {k: build(args[1], v) for k, v in value.items()} if len(args) == 2 else dict(value)
    if dataclasses.is_dataclass(hint) and isinstance(hint, type):
        if not isinstance(value, dict):
            raise TypeError(f"expected an object for {hint.__name__}, got {type(value).__name__}")
        hints = _field_hints(hint)
        known = {f.name for f in dataclasses.fields(hint) if f.init}
        unknown = set(value) - known
        if unknown:
            raise TypeError(f"{hint.__name__} has no field(s) {', '.join(sorted(unknown))}")
        return hint(**{k: build(hints.get(k, Any), v) for k, v in value.items()})
    if isinstance(hint, type) and issubclass(hint, enum.Enum):
        return value
    if hint in _PRIMITIVES and isinstance(hint, type):
        if not _fits(value, hint):
            raise TypeError(f"expected {hint.__name__}, got {type(value).__name__}")
        return tuple(value) if hint is tuple else set(value) if hint is set else value
    return value  # TypedDict, plain classes, string annotations: leave the JSON value as it is


def _field_hints(cls: type) -> dict[str, Any]:
    try:
        return typing.get_type_hints(cls)
    except Exception:  # noqa: BLE001 - e.g. a forward reference to a class that is not importable
        return {f.name: f.type for f in dataclasses.fields(cls) if not isinstance(f.type, str)}


def _as_list(value: Any, hint: Any) -> list:
    if not isinstance(value, (list, tuple)):
        raise TypeError(f"expected an array for {hint!r}, got {type(value).__name__}")
    return list(value)


def _fits(value: Any, hint: type) -> bool:
    if hint is type(None):
        return value is None
    if hint is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if hint is int:
        return _TYPE_CHECKS["integer"](value)
    if hint in (list, tuple, set):
        return isinstance(value, (list, tuple))
    return isinstance(value, hint)


# ---------------------------------------------------------------- validation

_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "array": lambda v: isinstance(v, (list, tuple)),
    "object": lambda v: isinstance(v, dict),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "integer": lambda v: (isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, float) and v.is_integer()),
}


def validate(value: Any, schema: dict | None, *, limit: int = 12) -> list[str]:
    """Return human-readable problems (empty when ``value`` conforms)."""
    if not schema:
        return []
    errors: list[str] = []
    _check(value, schema, schema, "$", errors, limit)
    return errors[:limit]


def _resolve(ref: str, root: dict) -> dict:
    if not isinstance(ref, str) or not ref.startswith("#"):
        raise SchemaError(f"only local $ref values are supported, got {ref!r}")
    node: Any = root
    for part in ref[1:].strip("/").split("/"):
        if not part:
            continue
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, dict) or part not in node:
            raise SchemaError(f"$ref {ref!r} does not resolve")
        node = node[part]
    return node


def _same(a: Any, b: Any) -> bool:
    """JSON equality: Python thinks ``True == 1``, JSON does not."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return a == b


def _matches(value: Any, schema: Any, root: dict) -> bool:
    probe: list[str] = []
    _check(value, schema, root, "$", probe, 1)
    return not probe


def _check(value: Any, schema: Any, root: dict, path: str, errors: list[str], limit: int) -> None:
    if len(errors) >= limit or schema is True or schema == {}:
        return
    if schema is False:
        errors.append(f"{path}: no value is allowed here")
        return
    if not isinstance(schema, dict):
        return
    if "$ref" in schema:
        _check(value, _resolve(schema["$ref"], root), root, path, errors, limit)

    kind = schema.get("type")
    if kind is not None:
        kinds = kind if isinstance(kind, list) else [kind]
        if not any(_TYPE_CHECKS.get(k, lambda v: True)(value) for k in kinds):
            errors.append(f"{path}: expected {' or '.join(kinds)}, got {_kind(value)}")
            return
    if "enum" in schema and not any(_same(value, option) for option in schema["enum"]):
        errors.append(f"{path}: must be one of {json.dumps(schema['enum'])[:200]}, got {_show(value)}")
    if "const" in schema and not _same(value, schema["const"]):
        errors.append(f"{path}: must equal {_show(schema['const'])}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: must be greater than {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            errors.append(f"{path}: must be less than {schema['exclusiveMaximum']}")
        if (
            schema.get("multipleOf")
            and abs((value / schema["multipleOf"]) - round(value / schema["multipleOf"])) > 1e-9
        ):
            errors.append(f"{path}: not a multiple of {schema['multipleOf']}")
    elif isinstance(value, (list, tuple)):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        if schema.get("uniqueItems"):
            seen = set()
            for item in value:
                key = json.dumps(item, sort_keys=True, default=str)
                if key in seen:
                    errors.append(f"{path}: items are not unique")
                    break
                seen.add(key)
        prefix = schema.get("prefixItems") or []
        for i, sub in enumerate(prefix[: len(value)]):
            _check(value[i], sub, root, f"{path}[{i}]", errors, limit)
        items = schema.get("items")
        if items is not None:
            for i in range(len(prefix), len(value)):
                if len(errors) >= limit:
                    break
                _check(value[i], items, root, f"{path}[{i}]", errors, limit)
    elif isinstance(value, dict):
        props = schema.get("properties") or {}
        for name in schema.get("required") or []:
            if name not in value:
                errors.append(f"{path}: missing required key {name!r}")
        for name, sub in props.items():
            if name in value:
                _check(value[name], sub, root, f"{path}.{name}", errors, limit)
        patterns = schema.get("patternProperties") or {}
        for pattern, sub in patterns.items():
            for name in value:
                if re.search(pattern, str(name)):
                    _check(value[name], sub, root, f"{path}.{name}", errors, limit)
        extra = schema.get("additionalProperties")
        if extra is not None and extra is not True:
            for name in value:
                if name in props or any(re.search(p, str(name)) for p in patterns):
                    continue
                if extra is False:
                    errors.append(f"{path}: unexpected key {name!r}")
                else:
                    _check(value[name], extra, root, f"{path}.{name}", errors, limit)
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            errors.append(f"{path}: fewer than {schema['minProperties']} keys")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errors.append(f"{path}: more than {schema['maxProperties']} keys")

    for sub in schema.get("allOf") or []:
        _check(value, sub, root, path, errors, limit)
    if "anyOf" in schema and not any(_matches(value, sub, root) for sub in schema["anyOf"]):
        errors.append(f"{path}: {_show(value)} matches none of the allowed alternatives")
    if "oneOf" in schema:
        hits = sum(1 for sub in schema["oneOf"] if _matches(value, sub, root))
        if hits != 1:
            errors.append(f"{path}: must match exactly one alternative, matched {hits}")
    if "not" in schema and _matches(value, schema["not"], root):
        errors.append(f"{path}: matches a schema it must not match")


def _kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _show(value: Any) -> str:
    text = json.dumps(value, default=str)
    return text if len(text) <= 80 else text[:77] + "..."


# -------------------------------------------------------------- JSON replies


def parse_json_reply(text: str, schema: dict | None = None) -> Any:
    """Pull one JSON value out of a model reply.

    The whole reply is tried first, then fenced blocks, then JSON objects and
    arrays inside prose. A reply can hold several values: a draft, an example,
    a citation like ``[3]``. With a ``schema``, the last one that satisfies it
    is the answer; without one, the longest. Raises ``ValueError`` when
    nothing parses.
    """
    text = re.sub(r"<think(?:ing)?>.*?</think(?:ing)?>", "", text, flags=re.S)
    with contextlib.suppress(ValueError, RecursionError):
        return json.loads(text.strip())
    found: list[tuple[int, Any]] = []  # (length, value), in reading order
    for match in re.finditer(r"```(?:json|JSON)?\s*\n(.*?)```", text, re.S):
        with contextlib.suppress(ValueError, RecursionError):
            found.append((len(match.group(1)), json.loads(match.group(1).strip())))
    if not any(not validate(value, schema) for _, value in found):
        decoder = json.JSONDecoder()
        position = wasted = 0
        # Every bracket that is never closed makes the decoder read on in vain, so there is a limit to that.
        while wasted < 2_000_000 and (match := re.compile(r"[\[{]").search(text, position)):
            position = match.end()
            try:
                value, position = decoder.raw_decode(text, match.start())
                found.append((position - match.start(), value))
            except json.JSONDecodeError as exc:
                wasted += exc.pos - match.start()
            except RecursionError:
                wasted += 50_000
            except ValueError:  # a number with too many digits
                pass
    if not found:
        raise ValueError("no JSON value found in the reply")
    if schema:
        for _, value in reversed(found):
            if not validate(value, schema):
                return value
    return max(found, key=lambda item: item[0])[1]
