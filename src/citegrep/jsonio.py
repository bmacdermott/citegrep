"""JSON in and out for untrusted transports (HTTP bodies, stdio lines).

``loads`` turns every malformed input into :class:`JsonInputError` instead
of an exception that escapes the request handler:

* invalid JSON or bytes that are not UTF-8;
* nesting deep enough to exhaust the decoder's recursion
  (``[[[[...]]]]``), and anything nested deeper than ``MAX_JSON_DEPTH``;
* a lone UTF-16 surrogate written as an escape (``"\\ud800"``). Python's
  decoder accepts it, but the resulting string cannot be encoded as UTF-8,
  so it would later fail inside SQLite or while writing the response.

``dumps`` always returns text that encodes as UTF-8.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Real requests nest a handful of levels (JSON-RPC envelope, params,
# arguments, clientInfo). The limit only has to stop pathological input.
MAX_JSON_DEPTH = 64

_SURROGATE = re.compile("[\ud800-\udfff]")


class JsonInputError(ValueError):
    """The input is not acceptable JSON. The message is safe to return."""


def has_surrogate(text: str) -> bool:
    return _SURROGATE.search(text) is not None


def loads(data: bytes | str) -> Any:
    try:
        value = json.loads(data)
    except RecursionError:
        raise JsonInputError("JSON is nested too deeply (max %d levels)" % MAX_JSON_DEPTH) from None
    except (ValueError, UnicodeDecodeError):
        raise JsonInputError("body is not valid JSON") from None
    _check(value)
    return value


def _check(value: Any) -> None:
    """Walk ``value`` without recursion: depth and string contents."""
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, str):
            if has_surrogate(item):
                raise JsonInputError("JSON string contains an unpaired UTF-16 surrogate")
        elif isinstance(item, (dict, list)):
            if depth > MAX_JSON_DEPTH:
                raise JsonInputError("JSON is nested too deeply (max %d levels)" % MAX_JSON_DEPTH)
            if isinstance(item, dict):
                for key, child in item.items():
                    if has_surrogate(key):
                        raise JsonInputError("JSON string contains an unpaired UTF-16 surrogate")
                    stack.append((child, depth + 1))
            else:
                stack.extend((child, depth + 1) for child in item)


def dumps(value: Any, **kwargs: Any) -> str:
    """``json.dumps(value, ensure_ascii=False)``, or with ``\\u`` escapes
    when some string cannot be encoded as UTF-8."""
    text = json.dumps(value, ensure_ascii=False, **kwargs)
    if has_surrogate(text):
        text = json.dumps(value, ensure_ascii=True, **kwargs)
    return text
