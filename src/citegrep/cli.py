"""Command line: ``citegrep index | query | serve | status | span``."""

from __future__ import annotations

import argparse
import json
import os
import sys

from citegrep import __version__

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def _commit_arg(text: str) -> str:
    from citegrep.metrics import commit_id

    revision = commit_id(text)
    if revision is None:
        raise argparse.ArgumentTypeError("expected a full Git commit ID")
    return revision


def _add_metrics_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--metrics-file", help="append private retrieval metrics to this local JSONL file")
    parser.add_argument("--metrics-source-revision", type=_commit_arg, help="full source commit ID for metrics provenance")


def _search_metrics(args: argparse.Namespace):
    if not args.metrics_file:
        return None
    from citegrep.metrics import SearchMetrics

    return SearchMetrics(args.metrics_file, args.metrics_source_revision)


def _add_span_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--span-repo",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="allow exact-span reads (read-only Git object commands) from the Git "
        "repository at PATH under NAME (repeatable; off by default)",
    )


def _span_reader(args: argparse.Namespace):
    """A SpanReader for the --span-repo allowlist, None when it is empty, or
    a ValueError for a malformed entry. The span module (the only one that
    runs Git for a request) is imported only when span retrieval is on."""
    if not args.span_repo:
        return None
    from citegrep.span import SpanReader, parse_span_repos

    return SpanReader(parse_span_repos(args.span_repo))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="citegrep",
        description="Read-only, commit-cited, token-budgeted code search over SQLite FTS5.",
    )
    parser.add_argument("--version", action="version", version="citegrep " + __version__)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    p = sub.add_parser("index", help="build or refresh the index from local directories / Git repos")
    p.add_argument("paths", nargs="*", metavar="PATH", help="directories or Git working trees")
    p.add_argument("--db", required=True, help="index database to (re)build")
    p.add_argument("--repo-name", help="repository name (only with exactly one PATH)")
    p.add_argument("--config", help="repos.json listing repositories to index")
    p.add_argument("--status", help="write a JSON run summary to this file")
    p.add_argument("--force", action="store_true", help="rebuild even if inputs are unchanged")
    p.add_argument("--max-file-bytes", type=_positive_int, default=None,
                   help="skip files larger than this (default 4194304)")
    p.add_argument("--fts-max-bytes", type=_positive_int, default=None,
                   help="keep files larger than this out of the index (default 1048576)")

    p = sub.add_parser("query", help="search the index from the command line")
    p.add_argument("query")
    p.add_argument("--db", required=True)
    p.add_argument("--repo")
    p.add_argument("--path-glob")
    p.add_argument("--extension")
    p.add_argument("--limit", default=None, help="1-50 (default 10)")
    p.add_argument("--max-snippet-tokens", default=None, help="1-500 (default 150)")
    p.add_argument("--json", action="store_true", help="print the raw JSON payload")
    _add_metrics_args(p)

    p = sub.add_parser("serve", help="serve the index over MCP stdio or HTTP")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--stdio", action="store_true", help="MCP over stdin/stdout")
    mode.add_argument("--http", action="store_true", help="MCP + OpenAPI over HTTP")
    p.add_argument("--db", required=True)
    p.add_argument("--status", help="indexer status file to report on GET / and repo_status")
    p.add_argument("--bind", action="append", default=None, help="address to bind (repeatable; default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8890)
    p.add_argument("--allowed-origin", action="append", default=[], help="extra allowed Origin (repeatable)")
    p.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        help="extra allowed Host header name (repeatable; '*' disables the Host check)",
    )
    p.add_argument("--legacy-sse", action="store_true", help="answer GET /mcp with an SSE stream for old clients")
    p.add_argument("--access-log", action="store_true", help="log HTTP requests to stderr")
    p.add_argument(
        "--hide-repo-list",
        action="store_true",
        help="do not name the indexed repositories in tool descriptions (repo_status still lists them)",
    )
    _add_metrics_args(p)
    _add_span_args(p)

    p = sub.add_parser("status", help="print index metadata as JSON")
    p.add_argument("--db", required=True)
    p.add_argument("--status", help="indexer status file to include")

    p = sub.add_parser(
        "span",
        help="print exact lines of a file at a commit (Git object store; needs --span-repo)",
        description="Print lines START_LINE-END_LINE of PATH at COMMIT in an allowlisted "
        "repository, byte for byte as in 'git show COMMIT:PATH'. Reads only the Git "
        "object store; never the working tree, HEAD or a search index.",
    )
    p.add_argument("repo", metavar="REPO", help="a NAME given with --span-repo")
    p.add_argument("commit", metavar="COMMIT", help="full lowercase hex commit ID (40 characters, or 64 in SHA-256 repositories)")
    p.add_argument("path", metavar="PATH", help="file path relative to the repository root")
    p.add_argument("start_line", metavar="START_LINE", help="first line, 1-based")
    p.add_argument("end_line", metavar="END_LINE", help="last line, inclusive")
    p.add_argument("--json", action="store_true", help="print the JSON payload")
    _add_span_args(p)
    return parser


def cmd_index(args: argparse.Namespace) -> int:
    from citegrep.filter import DEFAULT_FTS_MAX_BYTES, DEFAULT_MAX_FILE_BYTES
    from citegrep.indexer import ConfigError, build_index, make_specs

    try:
        specs = make_specs(args.paths, args.repo_name, args.config)
    except ConfigError as exc:
        sys.stderr.write("citegrep index: %s\n" % exc)
        return EXIT_USAGE
    code, summary = build_index(
        specs,
        args.db,
        status_path=args.status,
        force=args.force,
        max_file_bytes=args.max_file_bytes or DEFAULT_MAX_FILE_BYTES,
        fts_max_bytes=args.fts_max_bytes or DEFAULT_FTS_MAX_BYTES,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return code


def cmd_query(args: argparse.Namespace) -> int:
    from citegrep.search import format_error, format_results, run_search

    params = {
        "query": args.query,
        "repo": args.repo,
        "path_glob": args.path_glob,
        "extension": args.extension,
        "limit": args.limit,
        "max_snippet_tokens": args.max_snippet_tokens,
    }
    code, payload = run_search(args.db, params, metrics=_search_metrics(args))
    if code != 200:
        sys.stderr.write(format_error(code, payload) + "\n")
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        return EXIT_USAGE if code == 400 else EXIT_FAILURE
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(format_results(payload))
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    from citegrep.search import SearchError, index_status

    try:
        status = index_status(args.db, args.status)
    except SearchError as exc:
        sys.stderr.write("citegrep status: %s (%s)\n" % (exc, args.db))
        return EXIT_FAILURE
    print(json.dumps(status, indent=2, ensure_ascii=False))
    return EXIT_OK


def cmd_span(args: argparse.Namespace) -> int:
    try:
        reader = _span_reader(args)
    except ValueError as exc:
        sys.stderr.write("citegrep span: %s\n" % exc)
        return EXIT_USAGE
    from citegrep.span import format_span, format_span_error, run_span

    ok, payload = run_span(reader, {
        "repo": args.repo,
        "commit": args.commit,
        "path": args.path,
        "start_line": args.start_line,
        "end_line": args.end_line,
    })
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    if ok:
        if not args.json:
            print(format_span(payload))
        return EXIT_OK
    sys.stderr.write(format_span_error(payload) + "\n")
    return EXIT_FAILURE if payload["error"] == "git_error" else EXIT_USAGE


def cmd_serve(args: argparse.Namespace) -> int:
    db_path = os.path.abspath(os.path.expanduser(args.db))
    status_path = os.path.abspath(os.path.expanduser(args.status)) if args.status else None
    metrics = _search_metrics(args)
    try:
        span = _span_reader(args)
    except ValueError as exc:
        sys.stderr.write("citegrep serve: %s\n" % exc)
        return EXIT_USAGE
    if span is not None:
        sys.stderr.write(
            "citegrep: source_span enabled for %s (read-only Git object reads)\n" % ", ".join(span.names)
        )
    if args.stdio:
        from citegrep.http_server import check_database
        from citegrep.stdio_server import serve_stdio

        problem = check_database(db_path)
        if problem:
            sys.stderr.write("citegrep: cannot serve: %s\n" % problem)
            return EXIT_FAILURE
        return serve_stdio(db_path, status_path, metrics=metrics, span=span, list_repos=not args.hide_repo_list)

    from citegrep.http_server import DEFAULT_BIND, ServerConfig, serve_http

    if not 0 <= args.port <= 65535:
        sys.stderr.write("citegrep serve: --port must be 0-65535\n")
        return EXIT_USAGE
    config = ServerConfig(
        db_path=db_path,
        status_path=status_path,
        allowed_origins=tuple(args.allowed_origin),
        allowed_hosts=tuple(args.allowed_host),
        bind_addresses=tuple(args.bind or [DEFAULT_BIND]),
        legacy_sse=args.legacy_sse,
        access_log=args.access_log,
        metrics=metrics,
        span=span,
        list_repos=not args.hide_repo_list,
    )
    return serve_http(config, args.port)


COMMANDS = {"index": cmd_index, "query": cmd_query, "serve": cmd_serve, "status": cmd_status, "span": cmd_span}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return COMMANDS[args.command](args)
    except KeyboardInterrupt:
        return 130
