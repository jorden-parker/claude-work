from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from codemap import __version__
from codemap.graph import build_graph, format_graph
from codemap.query import (
    callees,
    callers,
    explore,
    format_callees,
    format_callers,
    format_explore,
    format_gc,
    format_impact,
    format_repo_map,
    format_search,
    format_status,
    impact,
    repo_map,
    search,
    split_symbol_spec,
    status,
)
from codemap.store import CodeMapError, CodeMapStore, gc_caches


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return value


def _confidence_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if not math.isfinite(value) or value < 0.0 or value > 1.0:
        raise argparse.ArgumentTypeError("must be a finite number between 0.0 and 1.0")
    return value


def _add_shared_flags(
    parser: argparse.ArgumentParser,
    is_subparser: bool,
    include_repo: bool = True,
    include_no_sync: bool = True,
) -> None:
    default_repo = argparse.SUPPRESS if is_subparser else None
    default_bool = argparse.SUPPRESS if is_subparser else False
    if include_repo:
        parser.add_argument("--repo", default=default_repo, help="Target repository path (default: current directory)")
    parser.add_argument("--json", dest="as_json", action="store_true", default=default_bool, help="Emit JSON output")
    if include_no_sync:
        parser.add_argument(
            "--no-sync",
            dest="no_sync",
            action="store_true",
            default=default_bool,
            help="Skip automatic incremental index refresh",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codemap",
        description="Lightweight, token-efficient CLI code graph explorer.",
    )
    parser.add_argument("--version", action="version", version=f"codemap {__version__}")
    _add_shared_flags(parser, is_subparser=False)

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_explore = subparsers.add_parser("explore", help="Explore symbols, edges, code excerpts, and impact")
    _add_shared_flags(p_explore, is_subparser=True)
    p_explore.add_argument("query", help="Search query for seed symbols")
    p_explore.add_argument("--scope", default=None, help="Restrict search to path prefix")
    p_explore.add_argument("--max-symbols", type=_positive_int, default=6, help="Maximum seed symbols (default: 6)")
    p_explore.add_argument("--max-lines", type=_positive_int, default=140, help="Maximum excerpt code lines (default: 140)")
    p_explore.add_argument("--max-chars", type=_positive_int, default=5500, help="Maximum excerpt code characters (default: 5500)")
    p_explore.add_argument("--no-code", action="store_true", help="Omit verbatim source excerpts")

    p_search = subparsers.add_parser("search", aliases=["query"], help="Cheap index search without code bodies")
    _add_shared_flags(p_search, is_subparser=True)
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--kind", default=None, help="Filter by symbol kind (class, function, method, route, ...)")
    p_search.add_argument("--path", dest="path_prefix", default=None, help="Filter by path prefix")
    p_search.add_argument("--exported", action="store_true", help="Return exported symbols only")
    p_search.add_argument("--limit", type=_positive_int, default=15, help="Maximum results (capped at 50)")

    p_callers = subparsers.add_parser("callers", help="Show incoming callers/inheritors of a symbol")
    _add_shared_flags(p_callers, is_subparser=True)
    p_callers.add_argument("symbol", help="Symbol name, Qualified.name, or path:symbol")
    p_callers.add_argument("--depth", type=_positive_int, default=1, help="Traversal depth (default: 1)")
    p_callers.add_argument("--no-tests", action="store_true", help="Exclude test files")
    p_callers.add_argument("--limit", type=_positive_int, default=25, help="Maximum entries (default: 25)")

    p_callees = subparsers.add_parser("callees", help="Show outgoing callees/bases of a symbol")
    _add_shared_flags(p_callees, is_subparser=True)
    p_callees.add_argument("symbol", help="Symbol name, Qualified.name, or path:symbol")
    p_callees.add_argument("--depth", type=_positive_int, default=1, help="Traversal depth (default: 1)")
    p_callees.add_argument("--external", action="store_true", help="Include unresolved/external calls")
    p_callees.add_argument("--limit", type=_positive_int, default=25, help="Maximum entries (default: 25)")

    p_impact = subparsers.add_parser("impact", help="Compute reverse blast radius and affected tests")
    _add_shared_flags(p_impact, is_subparser=True)
    p_impact.add_argument("target", help="Symbol spec or repo-relative file path")
    p_impact.add_argument("--depth", type=_positive_int, default=3, help="Maximum hop depth (default: 3)")
    p_impact.add_argument("--limit", type=_positive_int, default=40, help="Maximum impacted items (default: 40)")

    p_map = subparsers.add_parser("map", aliases=["outline"], help="Show file outline or repo/directory architecture map")
    _add_shared_flags(p_map, is_subparser=True)
    p_map.add_argument("path", nargs="?", default=None, help="Optional repo-relative file or directory path")
    p_map.add_argument("--depth", type=_positive_int, default=2, help="Directory grouping depth (default: 2)")
    p_map.add_argument("--limit", type=_positive_int, default=40, help="Maximum outline/module entries (default: 40)")

    p_graph = subparsers.add_parser("graph", help="Generate dependency, call, impact, or hierarchy graph")
    _add_shared_flags(p_graph, is_subparser=True)
    p_graph.add_argument("target", nargs="?", default=None, help="Optional file path, directory prefix, or symbol spec")
    p_graph.add_argument(
        "--mode",
        choices=("auto", "deps", "calls", "impact", "hierarchy"),
        default="auto",
        help="Graph mode (default: auto)",
    )
    p_graph.add_argument(
        "--format",
        dest="fmt",
        choices=("mermaid", "text", "dot", "json", "html"),
        default="mermaid",
        help="Output format (default: mermaid)",
    )
    p_graph.add_argument(
        "--direction",
        choices=("both", "in", "out"),
        default=None,
        help="Traversal direction (default: in for impact, both otherwise)",
    )
    p_graph.add_argument("--depth", type=_positive_int, default=2, help="Traversal depth (default: 2)")
    p_graph.add_argument("--max-nodes", type=_positive_int, default=40, help="Maximum nodes (default: 40)")
    p_graph.add_argument("--max-edges", type=_positive_int, default=80, help="Maximum edges (default: 80)")
    p_graph.add_argument(
        "--min-confidence",
        type=_confidence_float,
        default=0.0,
        help="Minimum edge confidence in [0.0, 1.0] (default: 0.0)",
    )
    p_graph.add_argument("--no-tests", action="store_true", help="Exclude test files")
    p_graph.add_argument(
        "--collapse-dir",
        type=_non_negative_int,
        default=None,
        help="Directory collapse depth for deps graphs (0 disables auto-collapse)",
    )
    p_graph.add_argument("--external", action="store_true", help="Include unresolved/external targets")

    p_index = subparsers.add_parser("index", help="Build or refresh the repository code map")
    _add_shared_flags(p_index, is_subparser=True, include_repo=True, include_no_sync=False)
    p_index.add_argument("path", nargs="?", default=None, help="Optional repository path")
    p_index.add_argument("--full", action="store_true", help="Rebuild index from scratch")

    p_status = subparsers.add_parser("status", aliases=["stats"], help="Show index status and statistics")
    _add_shared_flags(p_status, is_subparser=True)
    p_status.add_argument("path", nargs="?", default=None, help="Optional repository path")
    p_status.add_argument("--reindex", action="store_true", help="Run incremental sync before reporting")
    p_status.add_argument("--full", action="store_true", help="Run full reindex before reporting")

    p_gc = subparsers.add_parser("gc", help="Clean up stale or orphaned cache databases")
    _add_shared_flags(p_gc, is_subparser=True, include_repo=False, include_no_sync=False)
    p_gc.add_argument(
        "--max-age-days",
        type=_non_negative_int,
        default=30,
        help="Delete caches older than N days (default: 30)",
    )
    p_gc.add_argument("--dry-run", action="store_true", help="Report removable caches without deleting")

    return parser


def _emit(payload: Dict[str, Any], formatted: str, as_json: bool, is_error: bool = False) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        stream = sys.stderr if is_error else sys.stdout
        print(formatted, file=stream)


def _normalize_cli_path(
    raw_path: Optional[str],
    repo_root: Path,
    cwd: Path,
    repo_explicit: bool,
) -> Optional[str]:
    if raw_path is None:
        return None
    stripped = raw_path.strip()
    if not stripped:
        return None

    candidate = Path(stripped).expanduser()
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(repo_root).as_posix()
            return None if rel == "." else rel
        except ValueError:
            return stripped

    if not repo_explicit:
        cwd_target = (cwd / candidate).resolve()
        if cwd_target.exists():
            try:
                rel = cwd_target.relative_to(repo_root).as_posix()
                return None if rel == "." else rel
            except ValueError:
                pass

    if stripped in (".", "./"):
        return None

    repo_target = (repo_root / candidate).resolve()
    if repo_target.exists():
        try:
            rel = repo_target.relative_to(repo_root).as_posix()
            return None if rel == "." else rel
        except ValueError:
            pass

    return stripped


def _normalize_symbol_spec_path(
    spec: str,
    repo_root: Path,
    cwd: Path,
    repo_explicit: bool,
) -> str:
    left, right = split_symbol_spec(spec)
    if left is None:
        return right
    norm_left = _normalize_cli_path(left, repo_root, cwd, repo_explicit)
    if not norm_left:
        return right
    return f"{norm_left}:{right}"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command

    try:
        if cmd == "gc":
            if getattr(args, "repo", None) is not None or getattr(args, "no_sync", False):
                raise CodeMapError("gc does not accept --repo or --no-sync")
            payload = gc_caches(max_age_days=args.max_age_days, dry_run=args.dry_run)
            _emit(payload, format_gc(payload), args.as_json)
            return 0

        repo_explicit = args.repo is not None
        repo_arg: Optional[str] = args.repo
        pos_path = getattr(args, "path", None) if cmd in ("index", "status", "stats") else None
        if repo_arg is not None and pos_path:
            raise CodeMapError(f"{cmd} cannot accept both --repo and a positional path")
        if repo_arg is None and pos_path:
            repo_arg = pos_path
        if cmd == "index" and getattr(args, "no_sync", False):
            raise CodeMapError("index does not accept --no-sync")
        repo_path = Path(repo_arg) if repo_arg else None
        cwd = Path.cwd().resolve()

        with CodeMapStore(repo_root=repo_path) as store:
            if cmd == "index":
                payload = status(store, reindex=True, full=args.full)
                payload["command"] = "index"
                _emit(payload, format_status(payload), args.as_json)
                return 0

            if cmd in ("status", "stats"):
                if args.no_sync and (args.reindex or args.full):
                    raise CodeMapError("status cannot combine --no-sync with --reindex or --full")
                if not args.reindex and not args.full and not args.no_sync:
                    store.ensure_synced(sync=True)
                payload = status(store, reindex=args.reindex, full=args.full)
                _emit(payload, format_status(payload), args.as_json)
                return 0

            store.ensure_synced(sync=not args.no_sync)

            if cmd == "explore":
                norm_scope = _normalize_cli_path(args.scope, store.repo_root, cwd, repo_explicit)
                payload = explore(
                    store,
                    query=args.query,
                    scope=norm_scope,
                    max_symbols=args.max_symbols,
                    include_code=not args.no_code,
                    max_lines=args.max_lines,
                    max_chars=args.max_chars,
                )
                _emit(payload, format_explore(payload), args.as_json)
                return 0

            if cmd in ("search", "query"):
                norm_prefix = _normalize_cli_path(args.path_prefix, store.repo_root, cwd, repo_explicit)
                payload = search(
                    store,
                    query=args.query,
                    kind=args.kind,
                    path_prefix=norm_prefix,
                    exported_only=args.exported,
                    limit=args.limit,
                )
                _emit(payload, format_search(payload), args.as_json)
                return 0

            if cmd == "callers":
                norm_sym = _normalize_symbol_spec_path(args.symbol, store.repo_root, cwd, repo_explicit)
                payload = callers(
                    store,
                    symbol=norm_sym,
                    depth=args.depth,
                    include_tests=not args.no_tests,
                    limit=args.limit,
                )
                ok = bool(payload["found"]) and not bool(payload.get("ambiguous"))
                _emit(payload, format_callers(payload), args.as_json, is_error=not ok)
                return 0 if ok else 1

            if cmd == "callees":
                norm_sym = _normalize_symbol_spec_path(args.symbol, store.repo_root, cwd, repo_explicit)
                payload = callees(
                    store,
                    symbol=norm_sym,
                    depth=args.depth,
                    include_external=args.external,
                    limit=args.limit,
                )
                ok = bool(payload["found"]) and not bool(payload.get("ambiguous"))
                _emit(payload, format_callees(payload), args.as_json, is_error=not ok)
                return 0 if ok else 1

            if cmd == "impact":
                left, right = split_symbol_spec(args.target)
                if left is not None:
                    norm_left = _normalize_cli_path(left, store.repo_root, cwd, repo_explicit)
                    norm_target = f"{norm_left}:{right}" if norm_left else right
                else:
                    norm_target = _normalize_cli_path(right, store.repo_root, cwd, repo_explicit) or right
                payload = impact(
                    store,
                    target=norm_target,
                    depth=args.depth,
                    limit=args.limit,
                )
                ok = bool(payload["found"]) and not bool(payload.get("ambiguous"))
                _emit(payload, format_impact(payload), args.as_json, is_error=not ok)
                return 0 if ok else 1

            if cmd in ("map", "outline"):
                norm_path = _normalize_cli_path(args.path, store.repo_root, cwd, repo_explicit)
                payload = repo_map(
                    store,
                    path=norm_path,
                    depth=args.depth,
                    limit=args.limit,
                )
                _emit(payload, format_repo_map(payload), args.as_json)
                return 0

            if cmd == "graph":
                if args.target is None:
                    norm_target = None
                else:
                    path_part, sym_part = split_symbol_spec(args.target)
                    if path_part is not None:
                        norm_path = _normalize_cli_path(path_part, store.repo_root, cwd, repo_explicit)
                        norm_target = f"{norm_path}:{sym_part}" if norm_path else sym_part
                    elif args.target.strip() in ("", ".", "./"):
                        norm_target = None
                    else:
                        norm_target = _normalize_cli_path(args.target, store.repo_root, cwd, repo_explicit)
                direction = args.direction if args.direction is not None else ("in" if args.mode == "impact" else "both")
                payload = build_graph(
                    store,
                    target=norm_target,
                    mode=args.mode,
                    direction=direction,
                    depth=args.depth,
                    max_nodes=args.max_nodes,
                    max_edges=args.max_edges,
                    min_confidence=args.min_confidence,
                    include_tests=not args.no_tests,
                    collapse_dir=args.collapse_dir,
                    include_external=args.external,
                )
                ok = bool(payload["found"]) and not bool(payload.get("ambiguous"))
                as_json = bool(args.as_json) or args.fmt == "json"
                if as_json:
                    _emit(payload, "", as_json=True, is_error=not ok)
                elif not ok:
                    _emit(
                        payload,
                        format_graph(payload, fmt="text" if args.fmt == "html" else args.fmt),
                        as_json=False,
                        is_error=True,
                    )
                else:
                    _emit(payload, format_graph(payload, fmt=args.fmt), as_json=False, is_error=False)
                return 0 if ok else 1

            raise CodeMapError(f"Unknown command: {cmd}")

    except CodeMapError as err:
        if getattr(args, "as_json", False) or getattr(args, "fmt", None) == "json":
            print(json.dumps({"error": str(err)}, indent=2))
        else:
            print(f"codemap: {err}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as err:
        if getattr(args, "as_json", False) or getattr(args, "fmt", None) == "json":
            print(json.dumps({"error": str(err)}, indent=2))
        else:
            print(f"codemap: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("codemap: interrupted", file=sys.stderr)
        return 130
