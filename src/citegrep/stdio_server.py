"""MCP over stdio: one JSON-RPC message per line on stdin, one response per
line on stdout. Nothing but protocol messages is ever written to stdout:
``sys.stdout`` is redirected to stderr for the life of the server, so even a
stray ``print()`` or warning cannot corrupt the stream.

stdio has no per-request protocol header, so the session's revision is
tracked here: a client that opens with ``initialize`` gets the version that
handshake negotiated (2025 responses, unchanged); otherwise the session is
treated as stateless ``2026-07-28``."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, BinaryIO
from uuid import uuid4

from citegrep import jsonio
from citegrep.mcp import PARSE_ERROR, PROTOCOL_LATEST, McpServer, error_response

if TYPE_CHECKING:
    from citegrep.metrics import SearchMetrics
    from citegrep.span import SpanReader


def serve_stdio(
    db_path: str,
    status_path: str | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    *,
    metrics: SearchMetrics | None = None,
    span: SpanReader | None = None,
    list_repos: bool = True,
) -> int:
    proto_in = stdin if stdin is not None else sys.stdin.buffer
    proto_out = stdout if stdout is not None else sys.stdout.buffer
    saved_stdout = sys.stdout
    sys.stdout = sys.stderr
    server = McpServer(db_path, status_path, metrics=metrics, transport="mcp_stdio", span=span,
                       list_repos=list_repos)
    sys.stderr.write("citegrep: MCP stdio server ready (db=%s)\n" % db_path)
    sys.stderr.flush()
    session_version: str | None = None
    metrics_context = {"session_id": uuid4().hex} if metrics is not None else {}
    try:
        for raw in proto_in:
            line = raw.strip()
            if not line:
                continue
            try:
                message = jsonio.loads(line)
            except jsonio.JsonInputError as exc:
                message = None
                response = error_response(None, PARSE_ERROR, "Parse error: %s" % exc)
            else:
                response = server.handle(message, session_version or PROTOCOL_LATEST, **metrics_context)
            if (
                isinstance(message, dict)
                and message.get("method") == "initialize"
                and response is not None
                and "result" in response
            ):
                session_version = response["result"].get("protocolVersion")
                if metrics is not None:
                    params = message.get("params")
                    metrics_context["client_info"] = params.get("clientInfo") if isinstance(params, dict) else None
            if response is None:
                continue
            data = jsonio.dumps(response, separators=(",", ":"))
            proto_out.write(data.encode("utf-8") + b"\n")
            proto_out.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        sys.stdout = saved_stdout
    return 0
