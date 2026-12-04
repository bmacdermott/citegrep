"""MCP over stdio: one JSON-RPC message per line on stdin, one response per
line on stdout. Nothing but protocol messages is ever written to stdout:
``sys.stdout`` is redirected to stderr for the life of the server, so even a
stray ``print()`` or warning cannot corrupt the stream.

stdio has no per-request protocol header, so the session's revision is
tracked here: a client that opens with ``initialize`` gets the version that
handshake negotiated (2025 responses, unchanged); otherwise the session is
treated as stateless ``2026-07-28``."""

from __future__ import annotations

import json
import sys
from typing import BinaryIO

from citegrep.mcp import PARSE_ERROR, PROTOCOL_LATEST, McpServer, error_response


def serve_stdio(
    db_path: str,
    status_path: str | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> int:
    proto_in = stdin if stdin is not None else sys.stdin.buffer
    proto_out = stdout if stdout is not None else sys.stdout.buffer
    saved_stdout = sys.stdout
    sys.stdout = sys.stderr
    server = McpServer(db_path, status_path)
    sys.stderr.write("citegrep: MCP stdio server ready (db=%s)\n" % db_path)
    sys.stderr.flush()
    session_version: str | None = None
    try:
        for raw in proto_in:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                message = None
                response = error_response(None, PARSE_ERROR, "Parse error: body is not valid JSON")
            else:
                response = server.handle(message, session_version or PROTOCOL_LATEST)
            if (
                isinstance(message, dict)
                and message.get("method") == "initialize"
                and response is not None
                and "result" in response
            ):
                session_version = response["result"].get("protocolVersion")
            if response is None:
                continue
            data = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
            proto_out.write(data.encode("utf-8") + b"\n")
            proto_out.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        sys.stdout = saved_stdout
    return 0
