"""Command mixin for emulating `redis-py`'s JSON functionality."""

from __future__ import annotations

import copy
import itertools
import json
import math
import struct
from functools import lru_cache
from json import JSONDecodeError
from typing import Any, Callable, ClassVar

from jsonpath_ng import DatumInContext, Fields, Index, JSONPath, Root
from jsonpath_ng.exceptions import JsonPathParserError
from jsonpath_ng.ext.parser import parse

from fakeredis import _helpers as helpers
from fakeredis import _msgs as msgs
from fakeredis._command_args_parsing import Float, Int, extract_args
from fakeredis._commands import Key, command
from fakeredis._core import CommandItem, Database, delete_keys
from fakeredis._helpers import SimpleString
from fakeredis._typing import JsonType, ServerType
from fakeredis.commands_mixins._mixin_base import CommandsMixinBase
from fakeredis.model import JSONDocument, ZSet

JSON_NEW_OBJECT_NOT_AT_ROOT_MSG = "ERR new objects must be created at the root"


def _key_not_found(server_type: ServerType) -> helpers.SimpleError:
    """The error a JSON command answers with when the key does not exist.

    Dragonfly reports the plain `no such key`, where RedisJSON spells the operation out.
    """
    return helpers.SimpleError(msgs.NO_KEY_MSG if server_type == "dragonfly" else msgs.JSON_KEY_NOT_FOUND)


def _new_object_not_at_root(server_type: ServerType) -> helpers.SimpleError:
    """The error for creating a key with a path other than the root."""
    if server_type == "dragonfly":
        return _key_not_found(server_type)
    return helpers.SimpleError(JSON_NEW_OBJECT_NOT_AT_ROOT_MSG)


def _get_document(key: CommandItem, server_type: ServerType) -> JSONDocument | None:
    """The document stored at `key`, or None if the key does not exist."""
    if key.value is None or isinstance(key.value, JSONDocument):
        return key.value
    names_json = server_type in ("redis", "valkey")
    raise helpers.SimpleError(msgs.JSON_WRONG_REDIS_TYPE if names_json else msgs.WRONGTYPE_MSG)


def _get_existing_document(key: CommandItem, server_type: ServerType) -> JSONDocument:
    document = _get_document(key, server_type)
    if document is None:
        raise _key_not_found(server_type)
    return document


# Marks a JSON.ARRPOP match that is not an array, which servers report differently from an empty array.
_NOT_AN_ARRAY = object()


def _path_is_legacy(path_str: bytes | str | None) -> bool:
    """Whether `path_str` is a legacy path (`.a`) rather than a JSONPath (`$.a`).

    An omitted path counts as legacy: the reply is shaped for the single root match.
    """
    if path_str is None:
        return True
    if isinstance(path_str, str):
        path_str = path_str.encode()
    return not path_str.startswith(b"$")


def _format_path(path: bytes | str) -> str:
    path_str = path.decode() if isinstance(path, bytes) else path
    if path_str == ".":
        return "$"
    elif path_str.startswith("."):
        return "$" + path_str
    elif path_str.startswith("$"):
        return path_str
    else:
        return "$." + path_str


@lru_cache(maxsize=64)
def _parse_jsonpath(path: str | bytes, server_type: ServerType = "redis") -> JSONPath:
    if server_type == "dragonfly" and "[?" in (path.decode() if isinstance(path, bytes) else path):
        # Dragonfly's JSONPath has no filter expressions: `$.a[?(@.b>1)]` is a syntax error, while wildcards and
        # recursive descent parse as they do on RedisJSON.
        raise helpers.SimpleError(msgs.SYNTAX_ERROR_MSG)
    path_str: str = _format_path(path)
    try:
        return parse(path_str)
    except JsonPathParserError:
        raise helpers.SimpleError(msgs.JSON_PATH_DOES_NOT_EXIST.format(path_str))


def _path_is_root(path: JSONPath) -> bool:
    return path == Root()


def _dict_deep_merge(source: JsonType, destination: dict[str, Any]) -> dict[str, Any]:
    """Deep merge of two dictionaries"""
    if not isinstance(source, dict):
        return destination
    for key, value in source.items():
        if value is None and key in destination:
            del destination[key]
        elif isinstance(value, dict):
            node = destination.setdefault(key, {})
            _dict_deep_merge(value, node)
        else:
            destination[key] = value

    return destination


class JSONObject:
    """Argument converter for JSON objects."""

    DECODE_ERROR = msgs.JSON_WRONG_REDIS_TYPE
    ENCODE_ERROR = msgs.JSON_WRONG_REDIS_TYPE

    @classmethod
    def decode(cls, value: bytes) -> Any:
        """Deserialize the supplied bytes into a valid Python object."""
        try:
            return json.loads(value)
        except JSONDecodeError:
            raise helpers.SimpleError(cls.DECODE_ERROR)

    @classmethod
    def encode(cls, value: Any) -> bytes:
        """Serialize the supplied Python object into a valid, JSON-formatted byte-encoded string."""
        return json.dumps(value).encode()


_INT64_MIN, _INT64_MAX = -(1 << 63), (1 << 63) - 1


def _decode_json_number(value: bytes) -> int | float:
    """Parse a numeric command argument given as JSON text, keeping `2` an integer and `2.0` a double."""
    try:
        number = json.loads(value)
    except (JSONDecodeError, UnicodeDecodeError):
        raise helpers.SimpleError(msgs.JSON_EXPECTED_VALUE_MSG)
    if type(number) not in {int, float}:
        raise helpers.SimpleError(msgs.JSON_BAD_INPUT_NUMBER_MSG)
    if not math.isfinite(number):
        # json.loads reads `NaN` and `Infinity`, which are not JSON, and turns `1e400` into infinity.
        if value.strip().lstrip(b"-")[:1].isdigit():
            raise helpers.SimpleError(msgs.JSON_NUMBER_OUT_OF_RANGE_MSG.format(len(value)))
        raise helpers.SimpleError(msgs.JSON_EXPECTED_VALUE_MSG)
    if type(number) is int and (not _INT64_MIN <= number <= _INT64_MAX or value.strip() == b"-0"):
        return float(number)  # what does not fit an integer is read as a double, and so is `-0`
    return number  # type: ignore[no-any-return]


def _encode_json_numbers(value: Any) -> bytes:
    """Serialize numbers as RedisJSON writes them in a RESP2 reply: no spaces, and `1e30` rather than `1e+30`."""
    return json.dumps(value, separators=(",", ":")).replace("e+", "e").encode()


def _quantize_fp16(value: float) -> float:
    return struct.unpack("<e", struct.pack("<e", value))[0]  # type: ignore[no-any-return]


def _quantize_fp32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]  # type: ignore[no-any-return]


def _quantize_bf16(value: float) -> float:
    bits: int = struct.unpack("<I", struct.pack("<f", value))[0]
    # Round float32 to bfloat16 (top 16 bits), using round-to-nearest-even.
    rounded = (bits + 0x7FFF + ((bits >> 16) & 1)) >> 16
    if (rounded & 0x7F80) == 0x7F80:  # rounded to infinity => out of bfloat16 range
        raise OverflowError
    return struct.unpack("<f", struct.pack("<I", (rounded << 16) & 0xFFFFFFFF))[0]  # type: ignore[no-any-return]


def _quantize_fp64(value: float) -> float:
    return value


# FPHA type token -> (name used in error messages, quantizer)
_FPHA_TYPES: dict[bytes, tuple[str, Callable[[float], float]]] = {
    b"fp16": ("F16", _quantize_fp16),
    b"bf16": ("BF16", _quantize_bf16),
    b"fp32": ("F32", _quantize_fp32),
    b"fp64": ("F64", _quantize_fp64),
}


def _shortest_float_in_type(quantized: float, quantizer: Callable[[float], float]) -> float:
    """Return the double parsed from the shortest decimal string that round-trips through the FP type.

    This matches how real redis prints FPHA values: the stored FP16/BF16/FP32 value is rendered with the fewest digits
    that still parse back to the same value in that type (e.g. FP16(0.1) prints as 0.1).
    """
    for precision in range(1, 18):
        candidate = float(f"{quantized:.{precision}g}")
        try:
            if quantizer(candidate) == quantized:
                return candidate
        except OverflowError:
            continue
    return quantized


def _number_token_positions(raw: bytes) -> list[tuple[int, int]]:
    """Scan a JSON document for number tokens, returning (line, column-after-token) for each.

    Positions are 1-based, matching the `value out of range ... at line L column C` errors of real redis.
    """
    positions = []
    line, col = 1, 1
    i, n = 0, len(raw)
    in_string = False
    while i < n:
        c = raw[i]
        if in_string:
            if c == ord("\\"):
                i += 1
                col += 1
            elif c == ord('"'):
                in_string = False
            i += 1
            col += 1
        elif c == ord('"'):
            in_string = True
            i += 1
            col += 1
        elif c == ord("\n"):
            line += 1
            col = 1
            i += 1
        elif c == ord("-") or ord("0") <= c <= ord("9"):
            while i < n and raw[i] in b"0123456789+-.eE":
                i += 1
                col += 1
            positions.append((line, col))
        else:
            i += 1
            col += 1
    return positions


def _apply_fpha(value: JsonType, fpha_type: bytes, raw: bytes) -> JsonType:
    """Convert homogeneous numeric arrays in `value` to the requested floating-point type.

    Every number in an array whose elements are all numbers is quantized to the FP type; an out-of-range number raises
    the same error as real redis, pointing at its position in `raw`.
    """
    type_name, quantizer = _FPHA_TYPES[fpha_type]
    # Index of the current number in document order, used to locate the offending token on error.
    number_index = itertools.count()

    def convert(item: float) -> float:
        index = next(number_index)
        try:
            quantized = quantizer(float(item))
        except OverflowError:
            line_col = _number_token_positions(raw)[index]
            raise helpers.SimpleError(msgs.JSON_VALUE_OUT_OF_RANGE_MSG.format(type_name, *line_col))
        return _shortest_float_in_type(quantized, quantizer)

    def walk(node: JsonType) -> JsonType:
        if type(node) in (int, float):
            next(number_index)
            return node
        if isinstance(node, list):
            if len(node) > 0 and all(type(item) in (int, float) for item in node):
                return [convert(item) for item in node]
            return [walk(item) for item in node]
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        return node

    return walk(value)


def _json_write_iterate(
    method: Callable[[JsonType], tuple[JsonType | None, Any, bool]],
    key: CommandItem,
    path_str: str | bytes,
    allow_result_none: bool = False,
    server_type: ServerType = "redis",
) -> JsonType:
    """Implement json.* write commands.
    Iterate over values with path_str in key and running method to get new value for path item.
    """
    document = _get_existing_document(key, server_type)
    path = _parse_jsonpath(path_str, server_type)
    found_matches = path.find(document.value)
    if len(found_matches) == 0:
        raise helpers.SimpleError(msgs.JSON_PATH_NOT_FOUND_OR_NOT_STRING.format(path_str))

    curr_value = copy.deepcopy(document.value)
    res: list[JsonType] = []
    for item in found_matches:
        new_value, res_val, update = method(item.value)
        if update:
            curr_value = item.full_path.update(curr_value, new_value)
        res.append(res_val)

    key.update(JSONDocument(curr_value))

    if len(path_str) > 1 and path_str[0] == ord(b"."):
        if allow_result_none:
            return res[-1]
        else:
            return next(x for x in reversed(res) if x is not None)
    if len(res) == 1 and (path_str[0] != ord(b"$") or path_str == b"."):
        return res[0]
    return res


def _json_read_iterate(
    method: Callable[[JsonType], Any | None],
    key: CommandItem,
    *args: Any,
    error_on_zero_matches: bool = False,
    server_type: ServerType = "redis",
) -> list[Any | None] | Any | None:
    path_str = args[0] if len(args) > 0 else "$"
    document = _get_document(key, server_type)
    if document is None:
        if path_str[0] == ord(b"$"):
            raise _key_not_found(server_type)
        else:
            return None

    path = _parse_jsonpath(path_str, server_type)
    found_matches = path.find(document.value)
    if error_on_zero_matches and len(found_matches) == 0 and path_str[0] != ord(b"$"):
        raise helpers.SimpleError(msgs.JSON_PATH_NOT_FOUND_OR_NOT_STRING.format(path_str))
    res = [method(item.value) for item in found_matches]

    if len(path_str) > 1 and path_str[0] == ord(b"."):
        return res[0] if len(res) > 0 else None
    if len(res) == 1 and (len(args) == 0 or path_str[0] == ord(b".")):
        return res[0]

    return res


class JSONCommandsMixin(CommandsMixinBase):
    """`CommandsMixin` for enabling RedisJSON compatibility in `fakeredis`."""

    TYPES_EMPTY_VAL_DICT: ClassVar[dict[type[object], Any]] = {
        dict: {},
        int: 0,
        float: 0.0,
        list: [],
    }
    TYPE_NAMES: ClassVar[dict[type[object], bytes]] = {
        dict: b"object",
        int: b"integer",
        float: b"number",
        bytes: b"string",
        list: b"array",
        set: b"set",
        str: b"string",
        bool: b"boolean",
        type(None): b"null",
        ZSet: b"zset",
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._db: Database

    def _legacy_path_reply(self, res: Any, legacy: bool) -> list[Any | None] | Any | None:
        """Shape the reply to a legacy path the way the server under test shapes it.

        Under RESP3 dragonfly answers a legacy path with the one-element array it answers a
        JSONPath with -- `JSON.STRLEN j .a` is `[5]`, not the `5` RedisJSON sends. Under RESP2,
        for a JSONPath, and for a null -- which is what a path that matched nothing answers
        with -- the two agree.
        """
        if res is None or not legacy or self.server_type != "dragonfly" or self._client_info.protocol_version != 3:
            return res
        return [res]

    def _read_iterate(
        self,
        method: Callable[[JsonType], Any | None],
        key: CommandItem,
        *args: Any,
        error_on_zero_matches: bool = False,
    ) -> list[Any | None] | Any | None:
        res = _json_read_iterate(
            method, key, *args, error_on_zero_matches=error_on_zero_matches, server_type=self.server_type
        )
        return self._legacy_path_reply(res, _path_is_legacy(args[0] if len(args) > 0 else None))

    def _write_iterate(
        self,
        method: Callable[[JsonType], tuple[JsonType | None, Any, bool]],
        key: CommandItem,
        path_str: str | bytes,
        allow_result_none: bool = False,
        legacy: bool | None = None,
    ) -> list[Any | None] | Any | None:
        """`legacy` overrides the path form for a command that defaults an omitted path to `$`."""
        res = _json_write_iterate(
            method, key, path_str, allow_result_none=allow_result_none, server_type=self.server_type
        )
        return self._legacy_path_reply(res, _path_is_legacy(path_str) if legacy is None else legacy)

    def _get_single(
        self,
        document: JSONDocument,
        path_str: str | bytes,
        always_return_list: bool = False,
    ) -> Any:
        path: JSONPath = _parse_jsonpath(path_str, self.server_type)
        path_value = path.find(document.value)
        val = [i.value for i in path_value]
        if len(val) == 1 and not always_return_list:
            return val[0]
        return val

    @command(name=["JSON.DEL", "JSON.FORGET"], fixed=(Key(),), repeat=(bytes,))
    def json_del(self, key: CommandItem, path_str: bytes = b"$") -> int:
        document = _get_document(key, self.server_type)
        if document is None:
            return 0

        path = _parse_jsonpath(path_str, self.server_type)
        if _path_is_root(path):
            delete_keys(key)
            return 1
        curr_value = copy.deepcopy(document.value)

        # Resolve every match against the original document before deleting anything: re-running the path after a
        # deletion would match the array elements that shifted into the deleted positions.
        def location(datum: DatumInContext | None) -> tuple[Any, Any] | None:
            """The container holding `datum` and its key or (non-negative) index there."""
            if datum is None or datum.context is None:
                return None
            container, step = datum.context.value, datum.path
            if isinstance(step, Fields):
                return container, step.fields[0]
            if isinstance(step, Index):
                return container, step.indices[0] % len(container)
            return None

        def slot_id(datum: DatumInContext | None) -> tuple[int, Any] | None:
            loc = location(datum)
            return None if loc is None else (id(loc[0]), loc[1])

        matches = path.find(curr_value)
        matched = {slot_id(m) for m in matches} - {None}
        to_delete: dict[int, tuple[Any, set[Any]]] = {}
        for m in matches:
            loc, ancestor = location(m), m.context
            while ancestor is not None and slot_id(ancestor) not in matched:
                ancestor = ancestor.context
            if loc is None or ancestor is not None:
                continue  # Inside a match that is itself deleted.
            to_delete.setdefault(id(loc[0]), (loc[0], set()))[1].add(loc[1])

        for container, slots in to_delete.values():
            for slot in sorted(slots, reverse=True):
                del container[slot]

        key.update(JSONDocument(curr_value))
        return sum(len(slots) for _, slots in to_delete.values())

    def _json_set(self, key: CommandItem, path_str: bytes, value: JsonType, *args: Any) -> SimpleString | None:
        path = _parse_jsonpath(path_str, self.server_type)
        is_root = _path_is_root(path)
        if self.server_type == "dragonfly" and is_root and not isinstance(key.value, JSONDocument):
            document = None  # Dragonfly replaces a key of another type
        else:
            document = _get_document(key, self.server_type)
        if document is not None and not isinstance(document.value, dict) and not is_root:
            raise helpers.SimpleError(msgs.JSON_WRONG_REDIS_TYPE)
        (nx, xx), _ = extract_args(args, ("nx", "xx"))
        if xx and nx:
            raise helpers.SimpleError(msgs.SYNTAX_ERROR_MSG)
        if document is None and not is_root:
            if xx and self.server_type not in ("dragonfly", "kividb"):
                return None
            raise _new_object_not_at_root(self.server_type)
        path_exists = document is not None and len(path.find(document.value)) > 0
        if (nx and path_exists) or (xx and not path_exists):
            return None
        new_value = path.update_or_create(None if document is None else document.value, value)
        key.update(JSONDocument(new_value))
        return helpers.OK

    @command(
        name="JSON.SET",
        fixed=(Key(), bytes, bytes),
        repeat=(bytes,),
        flags=msgs.FLAG_DO_NOT_CREATE,
    )
    def json_set(self, key: CommandItem, path_str: bytes, value_bytes: bytes, *args: bytes) -> SimpleString | None:
        """Set the JSON value at key `name` under the `path` to `obj`.

        For more information see `JSON.SET <https://redis.io/commands/json.set>`_.
        """
        fpha: bytes | None = None
        left_args: list[bytes] = []
        i = 0
        while i < len(args):
            if helpers.casematch(args[i], b"fpha"):
                if i + 1 >= len(args):
                    raise helpers.SimpleError(msgs.WRONG_ARGS_MSG6.format("json.set"))
                fpha = args[i + 1].lower()
                i += 2
            else:
                left_args.append(args[i])
                i += 1
        if fpha is not None:
            # The FPHA argument was added in redis 8.8
            if self.version < (8, 8) or self.server_type != "redis":
                raise helpers.SimpleError(msgs.SYNTAX_ERROR_MSG)
            if fpha not in _FPHA_TYPES:
                raise helpers.SimpleError(msgs.JSON_INVALID_FPHA_TYPE_MSG)
        value = JSONObject.decode(value_bytes)
        if fpha is not None:
            value = _apply_fpha(value, fpha, value_bytes)
        return self._json_set(key, path_str, value, *left_args)

    @command(name="JSON.GET", fixed=(Key(),), repeat=(bytes,))
    def json_get(self, key: CommandItem, *args: bytes) -> bytes | None:
        document = _get_document(key, self.server_type)
        if document is None:
            return None
        # Without a path, Redis reads the root, as if given the legacy path "."
        paths = [arg for arg in args if not helpers.casematch(b"noescape", arg)] or [b"."]
        no_wrapping_array = len(paths) == 1 and paths[0][0] == ord(b".")

        formatted_paths: list[str] = [_format_path(path) for path in paths]
        path_values = [self._get_single(document, path, len(formatted_paths) > 1) for path in formatted_paths]

        # Emulate the behavior of `redis-py`:
        #   - if only one path was supplied => return a single value
        #   - if more than one path was specified => return one value for each specified path
        if no_wrapping_array or (len(path_values) == 1 and isinstance(path_values[0], list)):
            return JSONObject.encode(path_values[0])
        if len(path_values) == 1:
            return JSONObject.encode(path_values)
        return JSONObject.encode(dict(zip(formatted_paths, path_values)))

    @command(name="JSON.MGET", fixed=(bytes,), repeat=(bytes,))
    def json_mget(self, *args: bytes) -> list[bytes | None]:
        if len(args) < 2:
            raise helpers.SimpleError(msgs.WRONG_ARGS_MSG6.format("json.mget"))
        path_str = args[-1]
        items = [self._db.get(key) for key in args[:-1]]
        # A key of another type is reported like a missing one
        return [
            JSONObject.encode(self._get_single(item.value, path_str))
            if item is not None and isinstance(item.value, JSONDocument)
            else None
            for item in items
        ]

    @command(name="JSON.TOGGLE", fixed=(Key(),), repeat=(bytes,))
    def json_toggle(self, key: CommandItem, *args: bytes) -> list[Any] | bytes | bool | None:
        document = _get_existing_document(key, self.server_type)
        path_str = args[0] if len(args) > 0 else b"$"
        path = _parse_jsonpath(path_str, self.server_type)
        found_matches = path.find(document.value)

        curr_value = copy.deepcopy(document.value)
        res: list[bool | None] = []
        for item in found_matches:
            if type(item.value) is bool:
                curr_value = item.full_path.update(curr_value, not item.value)
                res.append(not item.value)
            else:
                res.append(None)
        if all(x is None for x in res):
            raise _key_not_found(self.server_type)
        key.update(JSONDocument(curr_value))

        if self.server_type == "dragonfly":
            # Dragonfly answers a legacy path with the JSON text of the new value and a JSONPath with 0/1, where
            # RedisJSON answers with booleans either way.
            if _path_is_legacy(path_str):
                return self._legacy_path_reply(JSONObject.encode(res[0]), True)
            toggled: list[Any] = [int(x) if type(x) is bool else x for x in res]
            return toggled

        if len(res) == 1 and (len(args) == 0 or (len(args) == 1 and args[0] == b".")):
            return res[0]

        return res

    @command(name="JSON.CLEAR", fixed=(Key(),), repeat=(bytes,))
    def json_clear(self, key: CommandItem, *args: bytes) -> int:
        document = _get_existing_document(key, self.server_type)
        path_str: bytes = args[0] if len(args) > 0 else b"$"
        path = _parse_jsonpath(path_str, self.server_type)
        found_matches = path.find(document.value)
        curr_value = copy.deepcopy(document.value)
        res = 0
        for item in found_matches:
            new_val = self.TYPES_EMPTY_VAL_DICT.get(type(item.value), None)
            if new_val is not None:
                curr_value = item.full_path.update(curr_value, new_val)
                res += 1

        key.update(JSONDocument(curr_value))
        return res

    @command(name="JSON.STRAPPEND", fixed=(Key(), bytes), repeat=(bytes,))
    def json_strappend(
        self, key: CommandItem, path_str: bytes, *args: bytes
    ) -> list[JsonType | None] | JsonType | None:
        if len(args) == 0:
            raise helpers.SimpleError(msgs.WRONG_ARGS_MSG6.format("json.strappend"))
        addition = JSONObject.decode(args[0])

        def strappend(val: JsonType) -> tuple[JsonType | None, int | None, bool]:
            if type(val) is str:
                new_value = val + addition
                return new_value, len(new_value), True
            else:
                return None, None, False

        return self._write_iterate(strappend, key, path_str)

    @command(name="JSON.ARRAPPEND", fixed=(Key(), bytes), repeat=(bytes,))
    def json_arrappend(
        self, key: CommandItem, path_str: bytes, *args: bytes
    ) -> list[JsonType | None] | JsonType | None:
        if len(args) == 0:
            raise helpers.SimpleError(msgs.WRONG_ARGS_MSG6.format("json.arrappend"))

        addition = [JSONObject.decode(item) for item in args]

        def arrappend(val: JsonType) -> tuple[JsonType | None, int | None, bool]:
            if type(val) is list:
                new_value = val + addition
                return new_value, len(new_value), True
            else:
                return None, None, False

        return self._write_iterate(arrappend, key, path_str)

    @command(name="JSON.ARRINSERT", fixed=(Key(), bytes, Int), repeat=(bytes,))
    def json_arrinsert(
        self, key: CommandItem, path_str: bytes, index: int, *args: bytes
    ) -> list[JsonType | None] | JsonType | None:
        if len(args) == 0:
            raise helpers.SimpleError(msgs.WRONG_ARGS_MSG6.format("json.arrinsert"))

        addition = [JSONObject.decode(item) for item in args]

        def arrinsert(val: JsonType) -> tuple[JsonType | None, int | None, bool]:
            if type(val) is list:
                new_value = val[:index] + addition + val[index:]
                return new_value, len(new_value), True
            else:
                return None, None, False

        return self._write_iterate(arrinsert, key, path_str)

    @command(name="JSON.ARRPOP", fixed=(Key(),), repeat=(bytes,))
    def json_arrpop(self, key: CommandItem, *args: bytes) -> JsonType:
        path_str: bytes | str = args[0] if len(args) > 0 else "$"
        index = Int.decode(args[1]) if len(args) > 1 else -1

        def arrpop(val: JsonType) -> tuple[JsonType, bytes | None, bool]:
            if type(val) is list and len(val) > 0:
                ind = index if index < len(val) else -1
                res = val.pop(ind)
                return val, JSONObject.encode(res), True
            # An empty array has nothing to pop; a match that is no array at all is reported differently again, so the
            # two are told apart below rather than here.
            return None, (None if type(val) is list else _NOT_AN_ARRAY), False  # type:ignore[return-value]

        res: Any = _json_write_iterate(arrpop, key, path_str, allow_result_none=True, server_type=self.server_type)
        if isinstance(res, list):
            return [None if item is _NOT_AN_ARRAY else item for item in res]
        if res is _NOT_AN_ARRAY:
            # Flattening a legacy path down to one value, dragonfly reports a match that is no array as the JSON text
            # `null`, where RedisJSON sends a null reply.
            res = b"null" if self.server_type == "dragonfly" else None
        # An omitted path is a legacy path here, whatever the `$` default says.
        return self._legacy_path_reply(res, _path_is_legacy(args[0] if len(args) > 0 else None))

    @command(name="JSON.ARRTRIM", fixed=(Key(),), repeat=(bytes,))
    def json_arrtrim(self, key: CommandItem, *args: bytes) -> JsonType:
        path_str: bytes = args[0] if len(args) > 0 else b"$"
        start = Int.decode(args[1]) if len(args) > 1 else 0
        stop = Int.decode(args[2]) if len(args) > 2 else None

        def arrtrim(val: JsonType) -> tuple[JsonType | None, int | None, bool]:
            if type(val) is list:
                start_ind = min(start, len(val))
                stop_ind = len(val) if stop is None or stop == -1 else stop + 1
                if stop_ind < 0:
                    stop_ind = len(val) + stop_ind + 1
                new_val = val[start_ind:stop_ind]
                return new_val, len(new_val), True
            else:
                return None, None, False

        return self._write_iterate(arrtrim, key, path_str, legacy=_path_is_legacy(args[0] if len(args) > 0 else None))

    @command(
        name="JSON.NUMINCRBY",
        fixed=(Key(), bytes, Float),
        repeat=(bytes,),
        flags=msgs.FLAG_SKIP_CONVERT_TO_RESP2,
    )
    def json_numincrby(
        self, key: CommandItem, path_str: bytes, inc_by: float, *_: bytes
    ) -> list[JsonType | None] | JsonType | None:
        def numincrby(val: JsonType | None) -> tuple[JsonType | None, float | None, bool]:
            if val is not None and type(val) in {int, float}:
                new_value = val + inc_by  # type: ignore
                return new_value, new_value, True
            else:
                return None, None, False

        return self._number_reply(_json_write_iterate(numincrby, key, path_str, server_type=self.server_type))

    @command(
        name="JSON.NUMMULTBY",
        fixed=(Key(), bytes, Float),
        repeat=(bytes,),
        flags=msgs.FLAG_SKIP_CONVERT_TO_RESP2,
    )
    def json_nummultby(self, key: CommandItem, path_str: bytes, mult_by: float, *_: bytes) -> JsonType:
        def nummultby(val: JsonType | None) -> tuple[JsonType | None, float | None, bool]:
            if type(val) in {int, float}:
                new_value = val * mult_by  # type: ignore
                return new_value, new_value, True
            else:
                return None, None, False

        return self._number_reply(_json_write_iterate(nummultby, key, path_str, server_type=self.server_type))

    @command(
        name="JSON.NUMPOWBY",
        fixed=(Key(), bytes, bytes),
        repeat=(bytes,),
        server_types=("redis",),
    )
    def json_numpowby(self, key: CommandItem, path_str: bytes, encoded_exponent: bytes, *args: bytes) -> Any:
        if len(args) > 0 and self.version >= (8, 6):  # earlier versions ignore trailing arguments
            raise helpers.SimpleError(msgs.WRONG_ARGS_MSG6.format("json.numpowby"))
        exponent = _decode_json_number(encoded_exponent)
        document = _get_existing_document(key, self.server_type)
        found_matches = _parse_jsonpath(path_str, self.server_type).find(document.value)

        curr_value = copy.deepcopy(document.value)
        res: list[int | float | None] = []
        for item in found_matches:
            if type(item.value) not in {int, float}:
                res.append(None)
                continue
            try:
                new_value = self._json_pow(item.value, exponent)
            except helpers.SimpleError:
                key.update(JSONDocument(curr_value))  # the matches before the failing one stay written
                raise
            curr_value = item.full_path.update(curr_value, new_value)
            res.append(new_value)
        key.update(JSONDocument(curr_value))

        if self._client_info.protocol_version == 3:
            return res  # every match, for a legacy path too
        if not _path_is_legacy(path_str):
            return _encode_json_numbers(res)
        numbers = [item for item in res if item is not None]
        if len(numbers) == 0:
            if self.version >= (8, 2):
                raise helpers.SimpleError(msgs.JSON_PATH_NOT_FOUND_OR_NOT_NUMBER)
            raise helpers.SimpleError(msgs.JSON_PATH_NOT_FOUND_OR_NOT_NUMBER_WITH_PATH.format(_format_path(path_str)))
        return _encode_json_numbers(numbers[-1])

    def _json_pow(self, base: float, exponent: float) -> int | float:
        """Raise a JSON number to a power the way RedisJSON does: two integers stay an integer, anything else is a
        double.
        """
        if type(base) is int and type(exponent) is int:
            if self.version < (8, 8):
                # Before Redis 8.8 the exponent is truncated to 32 bits and the result wraps around 64 bits, so a
                # negative exponent is a huge one and `2 ** -1` is 0.
                wrapped = pow(base, exponent % (1 << 32), 1 << 64)
                return wrapped - (1 << 64) if wrapped > _INT64_MAX else wrapped
            if not 0 <= exponent < (1 << 32) or (abs(base) > 1 and exponent > 63):
                raise helpers.SimpleError(msgs.JSON_NUMERIC_OVERFLOW_MSG)
            result: int = base**exponent
            if not _INT64_MIN <= result <= _INT64_MAX:
                raise helpers.SimpleError(msgs.JSON_NUMERIC_OVERFLOW_MSG)
            return result
        try:
            return math.pow(base, exponent)
        except (ValueError, OverflowError):  # NaN (a root of a negative number) or infinity
            raise helpers.SimpleError(msgs.JSON_RESULT_NOT_A_NUMBER_MSG)

    # Read operations
    @command(name="JSON.ARRINDEX", fixed=(Key(), bytes, bytes), repeat=(bytes,))
    def json_arrindex(self, key: CommandItem, path_str: bytes, encoded_value: bytes, *args: bytes) -> JsonType:
        start_arg = Int.decode(args[0]) if len(args) > 0 else 0
        stop_arg = Int.decode(args[1]) if len(args) > 1 else 0
        expected_value = JSONObject.decode(encoded_value)

        def check_index(value: JsonType) -> int | None:
            if type(value) is not list:
                return None
            # A start past the end is read as the last element, and a stop of 0 as the end of the array
            length = len(value)
            last = length if self.server_type == "kividb" else length - 1  # KiviDB finds nothing past the end
            start = max(0, length + start_arg) if start_arg < 0 else min(start_arg, max(0, last))
            stop = max(0, length + stop_arg) if stop_arg < 0 else min(stop_arg or length, length)
            for index in range(start, stop):
                if value[index] == expected_value and type(value[index]) is type(expected_value):
                    return index
            return -1

        return self._read_iterate(check_index, key, path_str, error_on_zero_matches=True)

    @command(name="JSON.STRLEN", fixed=(Key(),), repeat=(bytes,))
    def json_strlen(self, key: CommandItem, *args: bytes) -> list[int | None] | int | None:
        return self._read_iterate(lambda val: len(val) if type(val) is str else None, key, *args)

    @command(name="JSON.ARRLEN", fixed=(Key(),), repeat=(bytes,))
    def json_arrlen(self, key: CommandItem, *args: bytes) -> list[int | None] | int | None:
        return self._read_iterate(lambda val: len(val) if type(val) is list else None, key, *args)

    @command(name="JSON.OBJLEN", fixed=(Key(),), repeat=(bytes,))
    def json_objlen(self, key: CommandItem, *args: bytes) -> list[int | None] | int | None:
        return self._read_iterate(lambda val: len(val) if type(val) is dict else None, key, *args)

    def _resp3_wrapping_list(self, res: Any, wrap_list: bool = False) -> Any:
        if self._resp_version == 2:
            return res
        if isinstance(res, list) and not wrap_list:
            return res
        return [res]

    def _number_reply(self, res: JsonType) -> list[Any | None] | Any | None:
        """Shape a JSON.NUMINCRBY / JSON.NUMMULTBY reply.

        RedisJSON wraps the new value in an array under RESP3. Dragonfly does not, and
        under RESP2 sends the JSON text of the value rather than the value itself.
        """
        if self.server_type != "dragonfly":
            return self._resp3_wrapping_list(res)
        if self._client_info.protocol_version == 2:
            return JSONObject.encode(res)
        return res

    @command(name="JSON.TYPE", fixed=(Key(),), repeat=(bytes,))
    def json_type(self, key: CommandItem, *args: bytes) -> list[bytes | None] | bytes | None:
        res = _json_read_iterate(
            lambda val: self.TYPE_NAMES.get(type(val), None), key, *args, server_type=self.server_type
        )
        if self.server_type == "dragonfly":
            if self._client_info.protocol_version == 3 and isinstance(res, list):
                # Dragonfly wraps every match of a JSONPath in an array of its own, where RedisJSON wraps the
                # whole reply in one.
                wrapped: list[Any] = [[item] for item in res]
                return wrapped
            return self._legacy_path_reply(res, _path_is_legacy(args[0] if len(args) > 0 else None))
        return self._resp3_wrapping_list(res, wrap_list=True)  # type:ignore

    @command(name="JSON.OBJKEYS", fixed=(Key(),), repeat=(bytes,))
    def json_objkeys(self, key: CommandItem, *args: bytes) -> list[bytes | None] | bytes | None:
        return self._read_iterate(lambda val: [i.encode() for i in val] if type(val) is dict else None, key, *args)

    @command(name="JSON.MSET", fixed=(), repeat=(Key(), bytes, JSONObject))
    def json_mset(self, *args: Any) -> SimpleString:
        if len(args) < 3 or len(args) % 3 != 0:
            raise helpers.SimpleError(msgs.WRONG_ARGS_MSG6.format("json.mset"))
        new_keys: set[bytes] = set()
        for i in range(0, len(args), 3):
            key, path_str = args[i], args[i + 1]
            if self.server_type != "dragonfly":
                _get_document(key, self.server_type)  # refuse a key of another type before anything is written
            if key.value is None and key.key not in new_keys:
                if not _path_is_root(_parse_jsonpath(path_str, self.server_type)):
                    # Refused before anything is written: JSON.MSET is atomic
                    raise _new_object_not_at_root(self.server_type)
                new_keys.add(key.key)
        for i in range(0, len(args), 3):
            key, path_str, value = args[i], args[i + 1], args[i + 2]
            self._json_set(key, path_str, value)
        return helpers.OK

    @command(name="JSON.MERGE", fixed=(Key(), bytes, JSONObject), repeat=())
    def json_merge(self, key: CommandItem, path_str: bytes, value: JsonType) -> SimpleString | None:
        path: JSONPath = _parse_jsonpath(path_str, self.server_type)
        document = _get_document(key, self.server_type)
        if document is None:
            return self._json_set(key, path_str, value)
        if not isinstance(document.value, dict) and not _path_is_root(path):
            raise helpers.SimpleError(msgs.JSON_WRONG_REDIS_TYPE)
        matching = path.find(document.value)
        for item in matching:
            _dict_deep_merge(value, item.value)
        if len(matching) > 0:
            key.updated()
        return helpers.OK
