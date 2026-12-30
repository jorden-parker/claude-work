from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from codemap.store import CodeMapError, CodeMapStore, is_test_path

HEURISTIC_CONFIDENCE_THRESHOLD = 0.8
MAX_SEARCH_LIMIT = 50
MAX_LIST_LIMIT = 200
MAX_TRAVERSAL_DEPTH = 6
MAX_EXPLORE_LINES = 500
MAX_EXPLORE_CHARS = 20000
SQL_IN_CHUNK_SIZE = 400
MAX_DISPLAY_TESTS = 25
STATIC_GRAPH_CAVEAT = (
    "static graph can miss callbacks, JSX, and dynamic dispatch; "
    "verify with grep before signature changes or deletions"
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def split_symbol_spec(spec: str) -> Tuple[Optional[str], str]:
    cleaned = spec.strip()
    if not cleaned:
        raise CodeMapError("Symbol name must not be empty.")

    min_idx = 2 if _WINDOWS_DRIVE_RE.match(cleaned) else 0
    n = len(cleaned)
    for idx in range(n - 1, min_idx - 1, -1):
        if cleaned[idx] != ":":
            continue
        prev_is_colon = idx > 0 and cleaned[idx - 1] == ":"
        next_is_colon = idx + 1 < n and cleaned[idx + 1] == ":"
        if prev_is_colon or next_is_colon:
            continue
        left = cleaned[:idx].strip()
        right = cleaned[idx + 1 :].strip()
        if left and right:
            return left, right
    return None, cleaned


def _public_candidate(sym: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "path": sym["path"],
        "start_line": sym["start_line"],
        "end_line": sym["end_line"],
        "kind": sym["kind"],
        "name": sym["name"],
        "qualified_name": sym["qualified_name"],
        "signature": sym["signature"],
    }


def _row_to_symbol(row: sqlite3.Row) -> Dict[str, Any]:
    metadata = {}
    raw_meta = row["metadata_json"]
    if raw_meta:
        try:
            metadata = json.loads(raw_meta)
        except json.JSONDecodeError:
            metadata = {}
    return {
        "id": int(row["id"]),
        "file_id": int(row["file_id"]),
        "path": row["path"],
        "language": row["language"],
        "name": row["name"],
        "qualified_name": row["qualified_name"],
        "kind": row["kind"],
        "start_line": int(row["start_line"]),
        "end_line": int(row["end_line"]),
        "signature": row["signature"],
        "doc": row["doc"],
        "parent": row["parent_qualified_name"],
        "is_exported": bool(row["is_exported"]),
        "metadata": metadata,
    }


def _tokenize_query_parts(query: str) -> Tuple[List[str], List[str]]:
    raw_matches = re.findall(r"[A-Za-z0-9_]+", query)
    raw_tokens: List[str] = []
    raw_seen: Set[str] = set()
    expanded_tokens: List[str] = []
    exp_seen: Set[str] = set()
    for tok in raw_matches:
        lower = tok.lower()
        if lower not in raw_seen:
            raw_seen.add(lower)
            raw_tokens.append(lower)
        if lower not in exp_seen:
            exp_seen.add(lower)
            expanded_tokens.append(lower)
        camel_parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|\d+", tok)
        if len(camel_parts) > 1:
            for part in camel_parts:
                pl = part.lower()
                if pl not in exp_seen and len(pl) >= 2:
                    exp_seen.add(pl)
                    expanded_tokens.append(pl)
    return raw_tokens, expanded_tokens


def _normalize_prefix(prefix: Optional[str]) -> Optional[str]:
    if not prefix:
        return None
    cleaned = prefix.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    if not cleaned or cleaned == ".":
        return None
    return cleaned


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _path_prefix_clause(column: str, norm_prefix: str) -> Tuple[str, List[Any]]:
    return (
        f"({column} = ? OR ({column} >= ? AND {column} < ?))",
        [norm_prefix, norm_prefix + "/", norm_prefix + "0"],
    )


def _chunked(items: Sequence[int], size: int = SQL_IN_CHUNK_SIZE) -> List[Sequence[int]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _search_ranked_symbols(
    store: CodeMapStore,
    query: str,
    kind: Optional[str] = None,
    path_prefix: Optional[str] = None,
    exported_only: bool = False,
    limit: int = 15,
    demote_tests: bool = True,
) -> List[Dict[str, Any]]:
    query_stripped = query.strip()
    if not query_stripped:
        raise CodeMapError("Query must not be empty.")
    query_lower = query_stripped.lower()
    raw_tokens, tokens = _tokenize_query_parts(query_stripped)
    has_long_token = any(len(t) >= 2 for t in tokens)
    if has_long_token:
        tokens = [t for t in tokens if len(t) >= 2]
    if any(len(t) >= 2 for t in raw_tokens):
        raw_tokens = [t for t in raw_tokens if len(t) >= 2]
    raw_token_groups: List[Tuple[str, List[str]]] = []
    seen_group_raw: Set[str] = set()
    for raw_tok in re.findall(r"[A-Za-z0-9_]+", query_stripped):
        rl = raw_tok.lower()
        if has_long_token and len(rl) < 2:
            continue
        if rl in seen_group_raw:
            continue
        seen_group_raw.add(rl)
        camel_parts = [
            p.lower()
            for p in re.findall(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|\d+", raw_tok)
            if len(p) >= 2
        ]
        raw_token_groups.append((rl, camel_parts if len(camel_parts) > 1 else []))
    wants_tests = any(t in ("test", "tests", "spec", "specs") for t in tokens)
    norm_prefix = _normalize_prefix(path_prefix)

    where_clauses: List[str] = []
    base_params: List[Any] = []
    if kind:
        where_clauses.append("s.kind = ?")
        base_params.append(kind.lower())
    if norm_prefix:
        clause, p_params = _path_prefix_clause("f.path", norm_prefix)
        where_clauses.append(clause)
        base_params.extend(p_params)
    if exported_only:
        where_clauses.append("s.is_exported = 1")

    candidate_rows: List[sqlite3.Row] = []
    seen_ids: Set[int] = set()
    bm25_ranks: Dict[int, float] = {}

    # Seed with exact indexed name / qualified_name matches first (UNION enables index scans)
    extra_where = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""
    exact_sql = (
        "SELECT s.*, f.path, f.language "
        "FROM symbols s JOIN files f ON f.id = s.file_id "
        f"WHERE lower(s.name) = ?{extra_where} "
        "UNION "
        "SELECT s.*, f.path, f.language "
        "FROM symbols s JOIN files f ON f.id = s.file_id "
        f"WHERE lower(s.qualified_name) = ?{extra_where} "
        "ORDER BY path, start_line LIMIT ?"
    )
    exact_params: List[Any] = [query_lower, *base_params, query_lower, *base_params, max(limit * 4, 40)]
    for row in store.conn.execute(exact_sql, exact_params).fetchall():
        sid = int(row["id"])
        if sid not in seen_ids:
            seen_ids.add(sid)
            candidate_rows.append(row)

    if store.fts5_enabled and raw_tokens:
        raw_terms = [f'"{tok}"*' for tok in raw_tokens[:8]]
        exp_terms = [f'"{tok}"*' for tok in tokens[:8]]
        fts_queries: List[str] = [" AND ".join(raw_terms)]
        if exp_terms != raw_terms:
            token_groups: List[str] = []
            for raw_tok in re.findall(r"[A-Za-z0-9_]+", query_stripped)[:8]:
                rl = raw_tok.lower()
                if len(rl) < 2 and any(len(t) >= 2 for t in tokens):
                    continue
                camel_parts = [
                    p.lower()
                    for p in re.findall(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|\d+", raw_tok)
                    if len(p) >= 2
                ]
                if len(camel_parts) > 1:
                    sub_and = " AND ".join(f'"{p}"*' for p in camel_parts)
                    token_groups.append(f'("{rl}"* OR ({sub_and}))')
                else:
                    token_groups.append(f'"{rl}"*')
            if token_groups:
                expanded_and = " AND ".join(token_groups)
                if expanded_and not in fts_queries:
                    fts_queries.append(expanded_and)
        if exp_terms != raw_terms:
            fts_queries.append(" OR ".join(exp_terms))
        elif len(raw_terms) > 1:
            fts_queries.append(" OR ".join(raw_terms))
        for fts_q in fts_queries:
            sql = (
                "SELECT s.*, f.path, f.language, bm25(symbols_fts) AS rank "
                "FROM symbols_fts "
                "JOIN symbols s ON s.id = symbols_fts.rowid "
                "JOIN files f ON f.id = s.file_id "
                "WHERE symbols_fts MATCH ?"
            )
            params: List[Any] = [fts_q]
            if where_clauses:
                sql += " AND " + " AND ".join(where_clauses)
                params.extend(base_params)
            sql += " ORDER BY rank, f.path, s.start_line LIMIT ?"
            params.append(max(limit * 6, 80))
            try:
                rows = store.conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for row in rows:
                sid = int(row["id"])
                rank_val = float(row["rank"])
                if sid not in bm25_ranks or rank_val < bm25_ranks[sid]:
                    bm25_ranks[sid] = rank_val
                if sid not in seen_ids:
                    seen_ids.add(sid)
                    candidate_rows.append(row)
            if len(candidate_rows) >= limit * 3:
                break

    if len(candidate_rows) < limit * 2:
        or_parts: List[str] = []
        like_params: List[Any] = []
        if tokens:
            for term in tokens[:6]:
                pat = f"%{_escape_like(term)}%"
                or_parts.append(
                    "(lower(s.name) LIKE ? ESCAPE '\\' OR lower(s.qualified_name) LIKE ? ESCAPE '\\' "
                    "OR lower(s.signature) LIKE ? ESCAPE '\\' OR lower(s.doc) LIKE ? ESCAPE '\\' "
                    "OR lower(f.path) LIKE ? ESCAPE '\\')"
                )
                like_params.extend([pat, pat, pat, pat, pat])
        else:
            pat = f"%{_escape_like(query_lower)}%"
            or_parts.append(
                "(lower(s.name) LIKE ? ESCAPE '\\' OR lower(s.qualified_name) LIKE ? ESCAPE '\\')"
            )
            like_params.extend([pat, pat])
        sql = (
            "SELECT s.*, f.path, f.language "
            "FROM symbols s JOIN files f ON f.id = s.file_id "
            f"WHERE ({' OR '.join(or_parts)})"
        )
        params = list(like_params)
        if where_clauses:
            sql += " AND " + " AND ".join(where_clauses)
            params.extend(base_params)
        sql += " ORDER BY (lower(s.name) = ?) DESC, f.path, s.start_line LIMIT ?"
        params.extend([query_lower, max(limit * 8, 120)])
        for row in store.conn.execute(sql, params).fetchall():
            sid = int(row["id"])
            if sid not in seen_ids:
                seen_ids.add(sid)
                candidate_rows.append(row)

    prepared: List[Tuple[Dict[str, Any], str, str, str, str, str]] = []
    doc_freq: Dict[str, int] = defaultdict(int)
    for row in candidate_rows:
        sym = _row_to_symbol(row)
        name_l = sym["name"].lower()
        qname_l = sym["qualified_name"].lower()
        sig_l = sym["signature"].lower()
        sig_without_name = sig_l.replace(name_l, "", 1) if name_l else sig_l
        doc_l = sym["doc"].lower()
        path_l = sym["path"].lower()
        prepared.append((sym, name_l, qname_l, sig_without_name, doc_l, path_l))
        combined = f"{name_l} {qname_l} {sig_without_name} {doc_l} {path_l}"
        for tok in tokens:
            if tok in combined:
                doc_freq[tok] += 1

    num_docs = len(prepared)
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for sym, name_l, qname_l, sig_without_name, doc_l, path_l in prepared:
        score = 0.0
        if name_l == query_lower or qname_l == query_lower:
            score += 120.0
        elif name_l.startswith(query_lower) or qname_l.startswith(query_lower):
            score += 75.0
        elif query_lower in name_l or query_lower in qname_l:
            score += 50.0

        matched_token_set: Set[str] = set()
        for tok in tokens:
            idf = math.log(1.0 + num_docs / (1.0 + doc_freq.get(tok, 0))) if num_docs else 1.0
            tok_score = 0.0
            if tok == name_l:
                tok_score += 45.0
            elif tok in name_l:
                tok_score += 24.0
            elif tok in qname_l:
                tok_score += 18.0
            if tok in sig_without_name:
                tok_score += 8.0
            if tok in doc_l:
                tok_score += 10.0
            if tok in path_l:
                tok_score += 7.0
            if tok_score > 0.0:
                score += tok_score * idf
                matched_token_set.add(tok)

        rank_val = bm25_ranks.get(sym["id"])
        if rank_val is not None:
            score += min(30.0, max(0.0, -rank_val) * 4.0)

        if raw_token_groups and all(
            (raw_tok in matched_token_set)
            or (bool(parts) and all(p in matched_token_set for p in parts))
            for raw_tok, parts in raw_token_groups
        ):
            score += 25.0
        if sym["is_exported"]:
            score += 3.0
        if sym["kind"] in ("class", "interface", "struct", "trait", "route"):
            score += 2.0
        if demote_tests and not wants_tests and is_test_path(sym["path"]):
            score *= 0.35

        sym["score"] = round(score, 2)
        scored.append((score, sym))

    scored.sort(key=lambda item: (-item[0], item[1]["path"], item[1]["start_line"]))
    return [sym for _, sym in scored[:limit]]


def _resolve_symbol_spec(store: CodeMapStore, spec: str) -> List[Dict[str, Any]]:
    raw_path, sym_part = split_symbol_spec(spec)
    path_filter: Optional[str] = _normalize_prefix(raw_path) if raw_path else None

    def query_matches(column_expr: str, value: str) -> List[Dict[str, Any]]:
        sql = (
            "SELECT s.*, f.path, f.language "
            "FROM symbols s JOIN files f ON f.id = s.file_id "
            f"WHERE {column_expr} = ?"
        )
        params: List[Any] = [value]
        if path_filter:
            suffix = "/" + path_filter
            sql += " AND (f.path = ? OR (length(f.path) > ? AND substr(f.path, length(f.path) - ?) = ?))"
            params.extend([path_filter, len(suffix) - 1, len(suffix) - 1, suffix])
        sql += " ORDER BY f.path, s.start_line"
        return [_row_to_symbol(r) for r in store.conn.execute(sql, params).fetchall()]

    for col, val in (
        ("s.qualified_name", sym_part),
        ("s.name", sym_part),
        ("lower(s.qualified_name)", sym_part.lower()),
        ("lower(s.name)", sym_part.lower()),
    ):
        matches = query_matches(col, val)
        if matches:
            if path_filter:
                exact = [m for m in matches if m["path"] == path_filter]
                if exact:
                    return exact
            return matches
    return []


def _format_disambiguation(spec: str, candidates: Sequence[Dict[str, Any]]) -> str:
    lines = [
        f"Ambiguous symbol '{spec}' ({len(candidates)} matches). Specify path:symbol or Qualified.name:",
    ]
    for cand in candidates[:15]:
        lines.append(
            f"  {cand['path']}:{cand['start_line']} | {cand['kind']} | {cand['qualified_name']}"
        )
    if len(candidates) > 15:
        lines.append(f"  ... (+{len(candidates) - 15} more)")
    return "\n".join(lines)


def _read_bounded_excerpt(
    repo_root: Path,
    rel_path: str,
    start_line: int,
    end_line: int,
    remaining_lines: int,
    remaining_chars: int,
    file_cache: Optional[Dict[str, Optional[List[str]]]] = None,
) -> Tuple[str, int, int, bool]:
    if remaining_lines <= 0 or remaining_chars <= 0:
        return "", 0, 0, True
    if file_cache is not None and rel_path in file_cache:
        all_lines = file_cache[rel_path]
    else:
        abs_path = repo_root / rel_path
        try:
            all_lines = abs_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            all_lines = None
        if file_cache is not None:
            file_cache[rel_path] = all_lines
    if all_lines is None:
        return "", 0, 0, False

    s_idx = max(0, start_line - 1)
    e_idx = min(len(all_lines), max(start_line, end_line))
    slice_lines = all_lines[s_idx:e_idx]
    out: List[str] = []
    used_lines = 0
    used_chars = 0
    truncated = False

    for offset, text in enumerate(slice_lines):
        line_no = s_idx + offset + 1
        formatted = f"{line_no:>4} | {text}"
        if used_lines >= remaining_lines:
            omitted = len(slice_lines) - used_lines
            note = f"     | ... (+{omitted} more lines)"
            if used_chars + len(note) + 1 <= remaining_chars:
                out.append(note)
                used_chars += len(note) + 1
            truncated = True
            break
        if used_chars + len(formatted) + 1 > remaining_chars:
            avail = remaining_chars - used_chars - 1
            if avail >= 20:
                clipped = formatted[: avail - 3].rstrip() + "..."
                out.append(clipped)
                used_lines += 1
                used_chars += len(clipped) + 1
            else:
                omitted = len(slice_lines) - used_lines
                note = f"     | ... (+{omitted} more lines)"
                if used_chars + len(note) + 1 <= remaining_chars:
                    out.append(note)
                    used_chars += len(note) + 1
            truncated = True
            break
        out.append(formatted)
        used_lines += 1
        used_chars += len(formatted) + 1

    return "\n".join(out), used_lines, used_chars, truncated


def search(
    store: CodeMapStore,
    query: str,
    kind: Optional[str] = None,
    path_prefix: Optional[str] = None,
    exported_only: bool = False,
    limit: int = 15,
) -> Dict[str, Any]:
    capped_limit = max(1, min(limit, MAX_SEARCH_LIMIT))
    results = _search_ranked_symbols(
        store,
        query=query,
        kind=kind,
        path_prefix=path_prefix,
        exported_only=exported_only,
        limit=capped_limit,
        demote_tests=True,
    )
    return {
        "command": "search",
        "query": query,
        "count": len(results),
        "results": [
            {
                "path": s["path"],
                "start_line": s["start_line"],
                "end_line": s["end_line"],
                "kind": s["kind"],
                "qualified_name": s["qualified_name"],
                "signature": s["signature"],
                "doc": s["doc"],
                "score": s["score"],
            }
            for s in results
        ],
    }


def format_search(payload: Dict[str, Any]) -> str:
    results = payload["results"]
    if not results:
        return f"No symbols matching '{payload['query']}'."
    lines = [f"Search '{payload['query']}' ({len(results)} results):"]
    for item in results:
        loc = f"{item['path']}:{item['start_line']}-{item['end_line']}"
        lines.append(f"  {loc} | {item['kind']} | {item['qualified_name']} | {item['signature']}")
    return "\n".join(lines)


def explore(
    store: CodeMapStore,
    query: str,
    scope: Optional[str] = None,
    max_symbols: int = 6,
    include_code: bool = True,
    max_lines: int = 140,
    max_chars: int = 5500,
) -> Dict[str, Any]:
    seed_limit = max(1, min(max_symbols, 20))
    seeds = _search_ranked_symbols(
        store,
        query=query,
        path_prefix=scope,
        limit=seed_limit,
        demote_tests=True,
    )
    seed_ids = [s["id"] for s in seeds]
    seed_rank = {sid: rank for rank, sid in enumerate(seed_ids)}
    seed_file_ids = {s["file_id"] for s in seeds}

    connections: List[Tuple[Tuple[int, int, int], Dict[str, Any]]] = []
    seen_conn: Set[Tuple[str, str, str, str, str]] = set()
    caller_ids: Set[int] = set()
    affected_files: Set[str] = set()
    affected_tests: Set[str] = set()

    if seed_ids:
        placeholders = ",".join("?" for _ in seed_ids)
        out_rows = store.conn.execute(
            f"""
            SELECT e.kind, e.line, e.confidence, e.source_symbol_id, e.target_symbol_id,
                   src.qualified_name AS src_qname, sf.path AS src_path,
                   tgt.qualified_name AS tgt_qname, tf.path AS tgt_path, tgt.start_line AS tgt_line
            FROM edges e
            JOIN symbols src ON src.id = e.source_symbol_id
            JOIN files sf ON sf.id = src.file_id
            JOIN symbols tgt ON tgt.id = e.target_symbol_id
            JOIN files tf ON tf.id = tgt.file_id
            WHERE e.source_symbol_id IN ({placeholders})
            ORDER BY e.confidence DESC, e.line
            LIMIT 200
            """,
            seed_ids,
        ).fetchall()
        for row in out_rows:
            key = (row["src_path"], row["src_qname"], row["tgt_path"], row["tgt_qname"], row["kind"])
            if key in seen_conn:
                continue
            seen_conn.add(key)
            src_r = seed_rank.get(int(row["source_symbol_id"]), 99)
            both_seeds = 0 if int(row["target_symbol_id"]) in seed_rank else 1
            connections.append(
                (
                    (both_seeds, src_r, int(row["line"])),
                    {
                        "direction": "out",
                        "from": row["src_qname"],
                        "from_loc": f"{row['src_path']}:{row['line']}",
                        "kind": row["kind"],
                        "to": row["tgt_qname"],
                        "to_loc": f"{row['tgt_path']}:{row['tgt_line']}",
                        "heuristic": float(row["confidence"]) < HEURISTIC_CONFIDENCE_THRESHOLD,
                    },
                )
            )

        in_summary_rows = store.conn.execute(
            f"""
            SELECT DISTINCT e.source_symbol_id, sf.path AS src_path
            FROM edges e
            JOIN files sf ON sf.id = e.file_id
            WHERE e.target_symbol_id IN ({placeholders})
            """,
            seed_ids,
        ).fetchall()
        for row in in_summary_rows:
            if row["source_symbol_id"] is not None:
                caller_ids.add(int(row["source_symbol_id"]))
            affected_files.add(row["src_path"])
            if is_test_path(row["src_path"]):
                affected_tests.add(row["src_path"])

        in_rows = store.conn.execute(
            f"""
            SELECT e.kind, e.line, e.confidence, e.source_symbol_id, e.target_symbol_id,
                   src.qualified_name AS src_qname, sf.path AS src_path,
                   tgt.qualified_name AS tgt_qname, tf.path AS tgt_path, tgt.start_line AS tgt_line
            FROM edges e
            LEFT JOIN symbols src ON src.id = e.source_symbol_id
            JOIN files sf ON sf.id = e.file_id
            JOIN symbols tgt ON tgt.id = e.target_symbol_id
            JOIN files tf ON tf.id = tgt.file_id
            WHERE e.target_symbol_id IN ({placeholders})
            ORDER BY e.confidence DESC, e.line
            LIMIT 200
            """,
            seed_ids,
        ).fetchall()
        for row in in_rows:
            src_label = row["src_qname"] or f"<module:{row['src_path']}>"
            key = (row["src_path"], src_label, row["tgt_path"], row["tgt_qname"], row["kind"])
            if key in seen_conn:
                continue
            seen_conn.add(key)
            tgt_r = seed_rank.get(int(row["target_symbol_id"]), 99)
            both_seeds = 0 if (row["source_symbol_id"] is not None and int(row["source_symbol_id"]) in seed_rank) else 1
            connections.append(
                (
                    (both_seeds, tgt_r, int(row["line"])),
                    {
                        "direction": "in",
                        "from": src_label,
                        "from_loc": f"{row['src_path']}:{row['line']}",
                        "kind": row["kind"],
                        "to": row["tgt_qname"],
                        "to_loc": f"{row['tgt_path']}:{row['tgt_line']}",
                        "heuristic": float(row["confidence"]) < HEURISTIC_CONFIDENCE_THRESHOLD,
                    },
                )
            )

        file_placeholders = ",".join("?" for _ in seed_file_ids)
        # Unbounded impact count for importers so affected_tests / affected_files are never truncated
        importer_paths = store.conn.execute(
            f"""
            SELECT DISTINCT sf.path AS src_path
            FROM imports i
            JOIN files sf ON sf.id = i.file_id
            WHERE i.resolved_file_id IN ({file_placeholders})
            """,
            list(seed_file_ids),
        ).fetchall()
        for row in importer_paths:
            affected_files.add(row["src_path"])
            if is_test_path(row["src_path"]):
                affected_tests.add(row["src_path"])

        imp_rows = store.conn.execute(
            f"""
            SELECT sf.path AS src_path, tf.path AS tgt_path, i.line
            FROM imports i
            JOIN files sf ON sf.id = i.file_id
            JOIN files tf ON tf.id = i.resolved_file_id
            WHERE i.resolved_file_id IN ({file_placeholders})
            ORDER BY sf.path, i.line
            LIMIT 20
            """,
            list(seed_file_ids),
        ).fetchall()
        for row in imp_rows:
            if row["src_path"] != row["tgt_path"]:
                key = (row["src_path"], row["src_path"], row["tgt_path"], row["tgt_path"], "imports")
                if key in seen_conn:
                    continue
                seen_conn.add(key)
                connections.append(
                    (
                        (2, 50, int(row["line"])),
                        {
                            "direction": "import",
                            "from": row["src_path"],
                            "from_loc": f"{row['src_path']}:{row['line']}",
                            "kind": "imports",
                            "to": row["tgt_path"],
                            "to_loc": row["tgt_path"],
                            "heuristic": False,
                        },
                    )
                )

    connections.sort(key=lambda item: item[0])
    ranked_edges = [entry for _, entry in connections[:20]]

    excerpts: List[Dict[str, Any]] = []
    clamped_lines = max(0, min(max_lines, MAX_EXPLORE_LINES))
    clamped_chars = max(0, min(max_chars, MAX_EXPLORE_CHARS))
    remaining_lines = clamped_lines
    remaining_chars = clamped_chars
    budget_truncated = False

    if include_code and seeds and remaining_lines > 0 and remaining_chars > 0:
        per_seed_line_cap = max(12, clamped_lines // max(1, min(len(seeds), 4)))
        file_cache: Dict[str, Optional[List[str]]] = {}
        emitted_ranges: List[Tuple[str, int, int]] = []
        for sym in seeds:
            if any(
                p == sym["path"] and s <= sym["start_line"] and sym["end_line"] <= e
                for p, s, e in emitted_ranges
            ):
                continue
            if remaining_lines <= 0 or remaining_chars < 20:
                budget_truncated = True
                break
            alloc_lines = min(remaining_lines, per_seed_line_cap)
            code_text, used_lines, used_chars, was_cut = _read_bounded_excerpt(
                store.repo_root,
                sym["path"],
                sym["start_line"],
                sym["end_line"],
                alloc_lines,
                remaining_chars,
                file_cache=file_cache,
            )
            remaining_lines -= used_lines
            remaining_chars -= used_chars
            if was_cut:
                budget_truncated = True
            if code_text:
                emitted_end = sym["end_line"] if not was_cut else sym["start_line"] + used_lines - 1
                emitted_ranges.append((sym["path"], sym["start_line"], emitted_end))
                excerpts.append(
                    {
                        "path": sym["path"],
                        "start_line": sym["start_line"],
                        "end_line": sym["end_line"],
                        "qualified_name": sym["qualified_name"],
                        "code": code_text,
                        "truncated": was_cut,
                    }
                )

    return {
        "command": "explore",
        "query": query,
        "scope": scope,
        "seeds": [
            {
                "path": s["path"],
                "start_line": s["start_line"],
                "end_line": s["end_line"],
                "kind": s["kind"],
                "qualified_name": s["qualified_name"],
                "signature": s["signature"],
                "doc": s["doc"],
                "route": s["metadata"].get("route"),
            }
            for s in seeds
        ],
        "edges": ranked_edges,
        "excerpts": excerpts,
        "budget_truncated": budget_truncated,
        "impact_summary": {
            "direct_callers": len(caller_ids),
            "affected_files": len(affected_files),
            "affected_tests": sorted(affected_tests),
        },
    }


def format_explore(payload: Dict[str, Any]) -> str:
    seeds = payload["seeds"]
    if not seeds:
        return f"No symbols found for explore query '{payload['query']}'."
    lines: List[str] = [f"Explore '{payload['query']}' ({len(seeds)} seeds):"]
    lines.append("Symbols:")
    for s in seeds:
        loc = f"{s['path']}:{s['start_line']}-{s['end_line']}"
        route_tag = f" [{s['route']}]" if s.get("route") else ""
        lines.append(f"  {loc} | {s['kind']}{route_tag} | {s['qualified_name']} | {s['signature']}")
        if s["doc"]:
            lines.append(f"    doc: {s['doc']}")

    edges = payload["edges"]
    if edges:
        lines.append("Edges (1-hop):")
        for e in edges:
            prefix = "~" if e["heuristic"] else ""
            lines.append(f"  {e['from']} ({e['from_loc']}) -{prefix}{e['kind']}-> {e['to']} ({e['to_loc']})")

    excerpts = payload["excerpts"]
    if excerpts:
        lines.append("Code:")
        for ex in excerpts:
            lines.append(f"--- {ex['path']}:{ex['start_line']}-{ex['end_line']} ({ex['qualified_name']}) ---")
            lines.append(ex["code"])
    if payload.get("budget_truncated"):
        lines.append("Note: code excerpts truncated by --max-lines/--max-chars budget.")

    summary = payload["impact_summary"]
    tests_str = ", ".join(summary["affected_tests"][:5]) if summary["affected_tests"] else "none"
    if len(summary["affected_tests"]) > 5:
        tests_str += f" (+{len(summary['affected_tests']) - 5} more)"
    lines.append(
        f"Impact: callers={summary['direct_callers']} files={summary['affected_files']} "
        f"tests={len(summary['affected_tests'])} ({tests_str})"
    )
    return "\n".join(lines)


def callers(
    store: CodeMapStore,
    symbol: str,
    depth: int = 1,
    include_tests: bool = True,
    limit: int = 25,
) -> Dict[str, Any]:
    matches = _resolve_symbol_spec(store, symbol)
    if not matches:
        return {"command": "callers", "symbol": symbol, "found": False, "ambiguous": False, "entries": []}
    if len(matches) > 1:
        return {
            "command": "callers",
            "symbol": symbol,
            "found": True,
            "ambiguous": True,
            "candidates": [_public_candidate(m) for m in matches],
            "entries": [],
        }

    target = matches[0]
    capped_limit = max(1, min(limit, MAX_LIST_LIMIT))
    max_depth = max(1, min(depth, MAX_TRAVERSAL_DEPTH))
    visited_symbols: Set[int] = {target["id"]}
    frontier: List[int] = [target["id"]]
    entries: List[Dict[str, Any]] = []
    seen_edges: Set[Tuple[Optional[int], str, int, int]] = set()
    truncated = False

    for curr_depth in range(max_depth):
        if not frontier or truncated:
            break
        next_depth = curr_depth + 1
        next_frontier: List[int] = []
        for chunk in _chunked(frontier):
            if truncated:
                break
            placeholders = ",".join("?" for _ in chunk)
            rows = store.conn.execute(
                f"""
                SELECT e.target_symbol_id, e.source_symbol_id, e.kind, e.line, e.confidence,
                       sf.path AS src_path,
                       src.qualified_name AS src_qname, src.kind AS src_kind, src.start_line AS src_start
                FROM edges e
                JOIN files sf ON sf.id = e.file_id
                LEFT JOIN symbols src ON src.id = e.source_symbol_id
                WHERE e.target_symbol_id IN ({placeholders})
                  AND e.kind IN ('calls', 'inherits', 'implements')
                ORDER BY e.confidence DESC, sf.path, e.line
                """,
                list(chunk),
            ).fetchall()

            for row in rows:
                if not include_tests and is_test_path(row["src_path"]):
                    continue
                src_sid = int(row["source_symbol_id"]) if row["source_symbol_id"] is not None else None
                tgt_sid = int(row["target_symbol_id"])
                edge_key = (src_sid, row["src_path"], int(row["line"]), tgt_sid)
                if edge_key in seen_edges:
                    continue
                seen_edges.add(edge_key)
                if len(entries) >= capped_limit:
                    truncated = True
                    break
                entries.append(
                    {
                        "depth": next_depth,
                        "path": row["src_path"],
                        "line": int(row["line"]),
                        "kind": row["kind"],
                        "caller": row["src_qname"] or f"<module:{row['src_path']}>",
                        "caller_kind": row["src_kind"] or "module",
                        "confidence": round(float(row["confidence"]), 2),
                        "heuristic": float(row["confidence"]) < HEURISTIC_CONFIDENCE_THRESHOLD,
                    }
                )
                if src_sid is not None and src_sid not in visited_symbols:
                    visited_symbols.add(src_sid)
                    next_frontier.append(src_sid)
        frontier = next_frontier

    return {
        "command": "callers",
        "symbol": symbol,
        "found": True,
        "ambiguous": False,
        "target": {
            "path": target["path"],
            "line": target["start_line"],
            "kind": target["kind"],
            "qualified_name": target["qualified_name"],
        },
        "depth": max_depth,
        "limit": capped_limit,
        "truncated": truncated,
        "count": len(entries),
        "entries": entries,
    }


def format_callers(payload: Dict[str, Any]) -> str:
    if not payload["found"]:
        return f"Symbol not found: '{payload['symbol']}'."
    if payload["ambiguous"]:
        return _format_disambiguation(payload["symbol"], payload["candidates"])
    target = payload["target"]
    header = f"Callers of {target['qualified_name']} ({target['path']}:{target['line']}, depth={payload['depth']}):"
    entries = payload["entries"]
    if not entries:
        return header + f"\n  (none — {STATIC_GRAPH_CAVEAT})"
    lines = [header]
    for e in entries:
        indent = "  " * e["depth"]
        mark = "~" if e["heuristic"] else ""
        lines.append(f"{indent}{e['path']}:{e['line']} | {mark}{e['kind']} | {e['caller']} ({e['caller_kind']})")
    if payload.get("truncated"):
        lines.append(f"  ... (truncated at --limit {payload.get('limit', len(entries))})")
    return "\n".join(lines)


def callees(
    store: CodeMapStore,
    symbol: str,
    depth: int = 1,
    include_external: bool = False,
    limit: int = 25,
) -> Dict[str, Any]:
    matches = _resolve_symbol_spec(store, symbol)
    if not matches:
        return {"command": "callees", "symbol": symbol, "found": False, "ambiguous": False, "entries": []}
    if len(matches) > 1:
        return {
            "command": "callees",
            "symbol": symbol,
            "found": True,
            "ambiguous": True,
            "candidates": [_public_candidate(m) for m in matches],
            "entries": [],
        }

    source = matches[0]
    capped_limit = max(1, min(limit, MAX_LIST_LIMIT))
    max_depth = max(1, min(depth, MAX_TRAVERSAL_DEPTH))
    visited_symbols: Set[int] = {source["id"]}
    frontier: List[int] = [source["id"]]
    entries: List[Dict[str, Any]] = []
    seen_edges: Set[Tuple[int, Optional[int], str, int]] = set()
    truncated = False

    for curr_depth in range(max_depth):
        if not frontier or truncated:
            break
        next_depth = curr_depth + 1
        next_frontier: List[int] = []
        for chunk in _chunked(frontier):
            if truncated:
                break
            placeholders = ",".join("?" for _ in chunk)
            sql = f"""
                SELECT e.source_symbol_id, e.target_symbol_id, e.target_name, e.receiver,
                       e.kind, e.line, e.confidence,
                       sf.path AS src_path,
                       tgt.qualified_name AS tgt_qname, tgt.kind AS tgt_kind,
                       tgt.start_line AS tgt_line, tf.path AS tgt_path
                FROM edges e
                JOIN files sf ON sf.id = e.file_id
                LEFT JOIN symbols tgt ON tgt.id = e.target_symbol_id
                LEFT JOIN files tf ON tf.id = tgt.file_id
                WHERE e.source_symbol_id IN ({placeholders})
                  AND e.kind IN ('calls', 'inherits', 'implements')
            """
            if not include_external or curr_depth > 0:
                sql += " AND e.target_symbol_id IS NOT NULL"
            sql += " ORDER BY e.line, e.confidence DESC"

            for row in store.conn.execute(sql, list(chunk)).fetchall():
                curr_id = int(row["source_symbol_id"])
                tgt_sid = int(row["target_symbol_id"]) if row["target_symbol_id"] is not None else None
                if tgt_sid is None and curr_depth > 0:
                    continue
                label = row["tgt_qname"] or (
                    f"{row['receiver']}.{row['target_name']}" if row["receiver"] else row["target_name"]
                )
                edge_key = (curr_id, tgt_sid, label, int(row["line"]))
                if edge_key in seen_edges:
                    continue
                seen_edges.add(edge_key)
                if len(entries) >= capped_limit:
                    truncated = True
                    break
                entries.append(
                    {
                        "depth": next_depth,
                        "call_loc": f"{row['src_path']}:{row['line']}",
                        "kind": row["kind"],
                        "callee": label,
                        "target_loc": f"{row['tgt_path']}:{row['tgt_line']}" if row["tgt_path"] else "external",
                        "callee_kind": row["tgt_kind"] or "external",
                        "resolved": tgt_sid is not None,
                        "confidence": round(float(row["confidence"]), 2),
                        "heuristic": tgt_sid is not None and float(row["confidence"]) < HEURISTIC_CONFIDENCE_THRESHOLD,
                    }
                )
                if tgt_sid is not None and tgt_sid not in visited_symbols:
                    visited_symbols.add(tgt_sid)
                    next_frontier.append(tgt_sid)
        frontier = next_frontier

    return {
        "command": "callees",
        "symbol": symbol,
        "found": True,
        "ambiguous": False,
        "source": {
            "path": source["path"],
            "line": source["start_line"],
            "kind": source["kind"],
            "qualified_name": source["qualified_name"],
        },
        "depth": max_depth,
        "limit": capped_limit,
        "truncated": truncated,
        "count": len(entries),
        "entries": entries,
    }


def format_callees(payload: Dict[str, Any]) -> str:
    if not payload["found"]:
        return f"Symbol not found: '{payload['symbol']}'."
    if payload["ambiguous"]:
        return _format_disambiguation(payload["symbol"], payload["candidates"])
    source = payload["source"]
    header = f"Callees of {source['qualified_name']} ({source['path']}:{source['line']}, depth={payload['depth']}):"
    entries = payload["entries"]
    if not entries:
        return header + "\n  (none)"
    lines = [header]
    for e in entries:
        indent = "  " * e["depth"]
        mark = "~" if e["heuristic"] else ""
        lines.append(
            f"{indent}{e['call_loc']} | {mark}{e['kind']} | {e['callee']} -> {e['target_loc']} ({e['callee_kind']})"
        )
    if payload.get("truncated"):
        lines.append(f"  ... (truncated at --limit {payload.get('limit', len(entries))})")
    return "\n".join(lines)


def impact(
    store: CodeMapStore,
    target: str,
    depth: int = 3,
    limit: int = 40,
) -> Dict[str, Any]:
    capped_limit = max(1, min(limit, MAX_LIST_LIMIT))
    max_depth = max(1, min(depth, MAX_TRAVERSAL_DEPTH))
    norm_path = _normalize_prefix(target) or target.strip()

    file_row = store.conn.execute("SELECT id, path, language FROM files WHERE path = ?", (norm_path,)).fetchone()
    mode = "file" if file_row is not None else "symbol"

    seed_symbol_ids: Set[int] = set()
    seed_file_ids: Set[int] = set()
    target_desc: Dict[str, Any] = {}

    if mode == "file":
        assert file_row is not None
        fid = int(file_row["id"])
        seed_file_ids.add(fid)
        target_desc = {"mode": "file", "path": file_row["path"], "language": file_row["language"]}
        for row in store.conn.execute("SELECT id FROM symbols WHERE file_id = ?", (fid,)).fetchall():
            seed_symbol_ids.add(int(row["id"]))
    else:
        matches = _resolve_symbol_spec(store, target)
        if not matches:
            return {"command": "impact", "target": target, "found": False, "ambiguous": False}
        if len(matches) > 1:
            return {
                "command": "impact",
                "target": target,
                "found": True,
                "ambiguous": True,
                "candidates": [_public_candidate(m) for m in matches],
            }
        sym = matches[0]
        seed_symbol_ids.add(sym["id"])
        seed_file_ids.add(sym["file_id"])
        target_desc = {
            "mode": "symbol",
            "path": sym["path"],
            "line": sym["start_line"],
            "kind": sym["kind"],
            "qualified_name": sym["qualified_name"],
        }

    visited_syms: Set[int] = set(seed_symbol_ids)
    file_best_depth: Dict[int, int] = {fid: 0 for fid in seed_file_ids}
    seen_module_callers: Set[Tuple[int, int]] = set()
    sym_frontier: List[int] = sorted(seed_symbol_ids)
    file_frontiers: Dict[int, Set[int]] = defaultdict(set)
    file_frontiers[0].update(seed_file_ids)
    file_impact_idx: Dict[int, int] = {}
    symbol_impacted_files: Set[int] = set()

    impacted_symbols: List[Dict[str, Any]] = []
    impacted_files: Dict[str, int] = {}
    affected_tests: Set[str] = set()

    if mode == "file" and is_test_path(target_desc["path"]):
        affected_tests.add(target_desc["path"])

    for curr_depth in range(max_depth):
        if not sym_frontier:
            break
        next_depth = curr_depth + 1
        next_sym_frontier: List[int] = []
        for chunk in _chunked(sym_frontier):
            placeholders = ",".join("?" for _ in chunk)
            rows = store.conn.execute(
                f"""
                SELECT e.source_symbol_id, e.file_id, e.kind, e.line, e.confidence,
                       sf.path AS src_path,
                       src.qualified_name AS src_qname, src.kind AS src_kind, src.start_line AS src_line
                FROM edges e
                JOIN files sf ON sf.id = e.file_id
                LEFT JOIN symbols src ON src.id = e.source_symbol_id
                WHERE e.target_symbol_id IN ({placeholders})
                  AND e.kind IN ('calls', 'inherits', 'implements')
                ORDER BY e.confidence DESC, sf.path, e.line
                """,
                list(chunk),
            ).fetchall()

            for row in rows:
                src_fid = int(row["file_id"])
                src_path = row["src_path"]
                line_no = int(row["line"])
                if mode != "file" or src_fid not in seed_file_ids:
                    impacted_files[src_path] = min(impacted_files.get(src_path, next_depth), next_depth)
                if is_test_path(src_path):
                    affected_tests.add(src_path)
                if next_depth < file_best_depth.get(src_fid, max_depth + 1):
                    file_best_depth[src_fid] = next_depth
                    file_frontiers[next_depth].add(src_fid)
                if row["source_symbol_id"] is not None:
                    src_sid = int(row["source_symbol_id"])
                    if src_sid not in visited_syms:
                        visited_syms.add(src_sid)
                        symbol_impacted_files.add(src_fid)
                        impacted_symbols.append(
                            {
                                "depth": next_depth,
                                "path": src_path,
                                "line": int(row["src_line"]),
                                "kind": row["src_kind"],
                                "qualified_name": row["src_qname"],
                                "via": row["kind"],
                                "heuristic": float(row["confidence"]) < HEURISTIC_CONFIDENCE_THRESHOLD,
                            }
                        )
                        next_sym_frontier.append(src_sid)
                else:
                    mod_key = (src_fid, line_no)
                    if mod_key not in seen_module_callers:
                        seen_module_callers.add(mod_key)
                        symbol_impacted_files.add(src_fid)
                        impacted_symbols.append(
                            {
                                "depth": next_depth,
                                "path": src_path,
                                "line": line_no,
                                "kind": "module",
                                "qualified_name": f"<module:{src_path}>",
                                "via": row["kind"],
                                "heuristic": float(row["confidence"]) < HEURISTIC_CONFIDENCE_THRESHOLD,
                            }
                        )
        sym_frontier = next_sym_frontier

    for curr_depth in range(max_depth):
        level_fids = sorted(
            fid for fid in file_frontiers.get(curr_depth, ()) if file_best_depth.get(fid) == curr_depth
        )
        if not level_fids:
            continue
        next_depth = curr_depth + 1
        for chunk in _chunked(level_fids):
            placeholders = ",".join("?" for _ in chunk)
            imp_rows = store.conn.execute(
                f"""
                SELECT DISTINCT i.file_id, sf.path AS src_path, i.line, i.imported_name
                FROM imports i
                JOIN files sf ON sf.id = i.file_id
                WHERE i.resolved_file_id IN ({placeholders})
                ORDER BY sf.path, i.line
                """,
                list(chunk),
            ).fetchall()

            for row in imp_rows:
                src_fid = int(row["file_id"])
                src_path = row["src_path"]
                if mode == "symbol" and curr_depth == 0:
                    target_leaf = target_desc["qualified_name"].split(".", 1)[0]
                    imp_name = row["imported_name"]
                    if imp_name and imp_name != "*" and imp_name != target_leaf and not is_test_path(src_path):
                        continue
                if mode != "file" or src_fid not in seed_file_ids:
                    impacted_files[src_path] = min(impacted_files.get(src_path, next_depth), next_depth)
                if is_test_path(src_path):
                    affected_tests.add(src_path)
                if next_depth < file_best_depth.get(src_fid, max_depth + 1):
                    file_best_depth[src_fid] = next_depth
                    file_frontiers[next_depth].add(src_fid)
                    if mode == "file" or (mode == "symbol" and src_fid not in symbol_impacted_files):
                        existing_idx = file_impact_idx.get(src_fid)
                        entry = {
                            "depth": next_depth,
                            "path": src_path,
                            "line": int(row["line"]),
                            "kind": "file",
                            "qualified_name": src_path,
                            "via": "imports",
                            "confidence": 0.85,
                            "heuristic": False,
                        }
                        if existing_idx is not None:
                            impacted_symbols[existing_idx] = entry
                        else:
                            file_impact_idx[src_fid] = len(impacted_symbols)
                            impacted_symbols.append(entry)

    impacted_symbols.sort(key=lambda item: (item["depth"], item["path"], item["line"]))
    direct_count = sum(1 for item in impacted_symbols if item["depth"] == 1)
    transitive_count = sum(1 for item in impacted_symbols if item["depth"] > 1)
    truncated = len(impacted_symbols) > capped_limit

    return {
        "command": "impact",
        "target": target,
        "found": True,
        "ambiguous": False,
        "resolved_target": target_desc,
        "depth": max_depth,
        "risk": {
            "direct": direct_count,
            "transitive": transitive_count,
            "files": len(impacted_files),
            "tests": len(affected_tests),
        },
        "impacted": impacted_symbols[:capped_limit],
        "total_impacted": len(impacted_symbols),
        "truncated": truncated,
        "tests_to_run": sorted(affected_tests),
    }


def format_impact(payload: Dict[str, Any]) -> str:
    if not payload["found"]:
        return f"Target not found: '{payload['target']}'."
    if payload["ambiguous"]:
        return _format_disambiguation(payload["target"], payload["candidates"])
    resolved = payload["resolved_target"]
    if resolved["mode"] == "file":
        label = f"{resolved['path']} (file)"
    else:
        label = f"{resolved['qualified_name']} ({resolved['path']}:{resolved['line']})"
    risk = payload["risk"]
    lines = [
        f"Impact of {label} (depth={payload['depth']}):",
        f"Risk: direct={risk['direct']} transitive={risk['transitive']} files={risk['files']} tests={risk['tests']}",
    ]
    by_depth: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for item in payload["impacted"]:
        by_depth[item["depth"]].append(item)
    if not by_depth:
        lines.append(f"Impacted: (none — {STATIC_GRAPH_CAVEAT})")
    else:
        for d in sorted(by_depth):
            lines.append(f"Depth {d}:")
            for item in by_depth[d]:
                mark = "~" if item["heuristic"] else ""
                lines.append(
                    f"  {item['path']}:{item['line']} | {item['kind']} | {item['qualified_name']} ({mark}{item['via']})"
                )
        if payload["truncated"]:
            remaining = payload["total_impacted"] - len(payload["impacted"])
            lines.append(f"  ... (+{remaining} more impacted)")

    tests = payload["tests_to_run"]
    lines.append("Tests to run:")
    if tests:
        for t in tests[:MAX_DISPLAY_TESTS]:
            lines.append(f"  {t}")
        if len(tests) > MAX_DISPLAY_TESTS:
            lines.append(f"  ... (+{len(tests) - MAX_DISPLAY_TESTS} more)")
    else:
        lines.append("  (none detected)")
    return "\n".join(lines)


def repo_map(
    store: CodeMapStore,
    path: Optional[str] = None,
    depth: int = 2,
    limit: int = 40,
) -> Dict[str, Any]:
    capped_limit = max(1, min(limit, MAX_LIST_LIMIT))
    norm_path = _normalize_prefix(path)
    if norm_path:
        file_row = store.conn.execute(
            "SELECT id, path, language, lines, parse_warning FROM files WHERE path = ?",
            (norm_path,),
        ).fetchone()
        if file_row is not None:
            return _file_map(store, file_row, limit=capped_limit)
    return _dir_map(store, norm_path, depth=max(1, min(depth, MAX_TRAVERSAL_DEPTH)), limit=capped_limit)


def _file_map(store: CodeMapStore, file_row: sqlite3.Row, limit: int) -> Dict[str, Any]:
    fid = int(file_row["id"])
    import_cap = min(max(1, limit), MAX_LIST_LIMIT)
    imports = store.conn.execute(
        """
        SELECT i.source, i.imported_name, i.alias, i.line, tf.path AS resolved_path
        FROM imports i
        LEFT JOIN files tf ON tf.id = i.resolved_file_id
        WHERE i.file_id = ?
        ORDER BY i.line
        LIMIT ?
        """,
        (fid, import_cap),
    ).fetchall()
    total_imports = int(
        store.conn.execute("SELECT COUNT(*) FROM imports WHERE file_id = ?", (fid,)).fetchone()[0]
    )
    symbols = store.conn.execute(
        """
        SELECT name, qualified_name, kind, start_line, end_line, signature, doc, is_exported, metadata_json
        FROM symbols
        WHERE file_id = ?
        ORDER BY start_line
        LIMIT ?
        """,
        (fid, limit),
    ).fetchall()
    total_symbols = int(
        store.conn.execute("SELECT COUNT(*) FROM symbols WHERE file_id = ?", (fid,)).fetchone()[0]
    )
    importers = store.conn.execute(
        """
        SELECT DISTINCT sf.path
        FROM imports i
        JOIN files sf ON sf.id = i.file_id
        WHERE i.resolved_file_id = ?
        ORDER BY sf.path
        LIMIT 30
        """,
        (fid,),
    ).fetchall()
    total_imported_by = int(
        store.conn.execute(
            "SELECT COUNT(DISTINCT file_id) FROM imports WHERE resolved_file_id = ?",
            (fid,),
        ).fetchone()[0]
    )

    return {
        "command": "map",
        "mode": "file",
        "path": file_row["path"],
        "language": file_row["language"],
        "lines": int(file_row["lines"]),
        "parse_warning": file_row["parse_warning"],
        "imports": [
            {
                "source": r["source"],
                "imported_name": r["imported_name"],
                "alias": r["alias"],
                "resolved_path": r["resolved_path"],
                "line": int(r["line"]),
            }
            for r in imports
        ],
        "total_imports": total_imports,
        "symbols": [
            {
                "start_line": int(r["start_line"]),
                "end_line": int(r["end_line"]),
                "kind": r["kind"],
                "qualified_name": r["qualified_name"],
                "signature": r["signature"],
                "is_exported": bool(r["is_exported"]),
            }
            for r in symbols
        ],
        "total_symbols": total_symbols,
        "imported_by": [r["path"] for r in importers],
        "total_imported_by": total_imported_by,
    }


def _dir_map(store: CodeMapStore, prefix: Optional[str], depth: int, limit: int) -> Dict[str, Any]:
    prefix_cond = ""
    params: List[Any] = []
    if prefix:
        prefix_cond, params = _path_prefix_clause("f.path", prefix)
    where = f"WHERE {prefix_cond}" if prefix_cond else ""

    file_rows = store.conn.execute(
        f"""
        SELECT f.id, f.path, f.language, f.lines, COUNT(s.id) AS symbol_count
        FROM files f
        LEFT JOIN symbols s ON s.file_id = f.id
        {where}
        GROUP BY f.id
        ORDER BY f.path
        """,
        params,
    ).fetchall()

    if prefix and not file_rows:
        raise CodeMapError(f"No indexed files under '{prefix}'.")

    buckets: Dict[str, Dict[str, int]] = defaultdict(lambda: {"files": 0, "symbols": 0, "lines": 0})
    for row in file_rows:
        rel = row["path"]
        sub_rel = rel[len(prefix) + 1 :] if prefix and rel.startswith(prefix + "/") else rel
        parts = sub_rel.split("/")
        if len(parts) == 1:
            bucket_key = parts[0]
        else:
            bucket_key = "/".join(parts[: min(depth, len(parts) - 1)]) + "/"
        buckets[bucket_key]["files"] += 1
        buckets[bucket_key]["symbols"] += int(row["symbol_count"])
        buckets[bucket_key]["lines"] += int(row["lines"])

    sorted_buckets = sorted(buckets.items(), key=lambda kv: (-kv[1]["symbols"], kv[0]))
    total_modules = len(sorted_buckets)
    modules = [{"path": key, **counts} for key, counts in sorted_buckets[:limit]]
    truncated = total_modules > len(modules)

    routes_and_entrypoints: List[Dict[str, Any]] = []
    hubs: List[Dict[str, Any]] = []

    if file_rows:
        entry_filter = f"AND {prefix_cond}" if prefix_cond else ""
        entry_rows = store.conn.execute(
            f"""
            SELECT s.name, s.qualified_name, s.kind, s.start_line, s.metadata_json, f.path
            FROM symbols s
            JOIN files f ON f.id = s.file_id
            WHERE is_test_path(f.path) = 0
              AND (s.kind = 'route' OR s.name IN ('main', 'cli', 'run', 'app', 'handler', 'serve'))
              {entry_filter}
            ORDER BY (s.kind = 'route') DESC, f.path, s.start_line
            LIMIT 15
            """,
            params,
        ).fetchall()
        for r in entry_rows:
            meta: Dict[str, Any] = {}
            if r["metadata_json"]:
                try:
                    meta = json.loads(r["metadata_json"])
                except json.JSONDecodeError:
                    meta = {}
            routes_and_entrypoints.append(
                {
                    "path": r["path"],
                    "line": int(r["start_line"]),
                    "kind": r["kind"],
                    "qualified_name": r["qualified_name"],
                    "route": meta.get("route"),
                }
            )

        hub_filter = f"AND {prefix_cond}" if prefix_cond else ""
        hub_rows = store.conn.execute(
            f"""
            SELECT s.qualified_name, s.kind, s.start_line, f.path, COUNT(e.id) AS fan_in
            FROM edges e
            JOIN symbols s ON s.id = e.target_symbol_id
            JOIN files f ON f.id = s.file_id
            WHERE e.is_extra_candidate = 0
              {hub_filter}
            GROUP BY s.id
            HAVING is_test_path(f.path) = 0
            ORDER BY fan_in DESC, f.path, s.start_line
            LIMIT 12
            """,
            params,
        ).fetchall()
        for r in hub_rows:
            hubs.append(
                {
                    "path": r["path"],
                    "line": int(r["start_line"]),
                    "kind": r["kind"],
                    "qualified_name": r["qualified_name"],
                    "fan_in": int(r["fan_in"]),
                }
            )

    return {
        "command": "map",
        "mode": "directory",
        "path": prefix or ".",
        "depth": depth,
        "total_files": len(file_rows),
        "total_symbols": sum(int(r["symbol_count"]) for r in file_rows),
        "total_modules": total_modules,
        "truncated": truncated,
        "modules": modules,
        "entrypoints": routes_and_entrypoints,
        "hubs": hubs,
    }


def format_repo_map(payload: Dict[str, Any]) -> str:
    if payload["mode"] == "file":
        lines = [f"File Map: {payload['path']} ({payload['language']}, {payload['lines']} lines)"]
        if payload.get("parse_warning"):
            lines.append(f"Warning: {payload['parse_warning']}")
        if payload["imports"]:
            total_imp = payload.get("total_imports", len(payload["imports"]))
            lines.append(f"Imports ({len(payload['imports'])}/{total_imp}):")
            grouped_imports: Dict[Tuple[int, str, Optional[str]], List[str]] = {}
            for imp in payload["imports"]:
                gkey = (imp["line"], imp["source"], imp["resolved_path"])
                names = grouped_imports.setdefault(gkey, [])
                if imp["imported_name"]:
                    names.append(imp["imported_name"])
            for (imp_line, imp_source, resolved_path), names in grouped_imports.items():
                target = f" -> {resolved_path}" if resolved_path else ""
                name_tag = f" ({', '.join(names)})" if names else ""
                lines.append(f"  L{imp_line} {imp_source}{name_tag}{target}")
            if total_imp > len(payload["imports"]):
                lines.append(f"  ... (+{total_imp - len(payload['imports'])} more)")
        lines.append(f"Symbols ({len(payload['symbols'])}/{payload['total_symbols']}):")
        for sym in payload["symbols"]:
            lines.append(
                f"  {sym['start_line']}-{sym['end_line']} | {sym['kind']} | {sym['qualified_name']} | {sym['signature']}"
            )
        if payload["total_symbols"] > len(payload["symbols"]):
            lines.append(f"  ... (+{payload['total_symbols'] - len(payload['symbols'])} more)")
        if payload["imported_by"]:
            total_imp_by = payload.get("total_imported_by", len(payload["imported_by"]))
            lines.append(f"Imported by ({len(payload['imported_by'])}/{total_imp_by}):")
            for p in payload["imported_by"]:
                lines.append(f"  {p}")
            if total_imp_by > len(payload["imported_by"]):
                lines.append(f"  ... (+{total_imp_by - len(payload['imported_by'])} more)")
        return "\n".join(lines)

    lines = [
        f"Repo Map: {payload['path']} ({payload['total_files']} files, {payload['total_symbols']} symbols, depth={payload['depth']})"
    ]
    lines.append("Modules:")
    for mod in payload["modules"]:
        file_word = "file" if mod["files"] == 1 else "files"
        lines.append(f"  {mod['path']} — {mod['files']} {file_word}, {mod['symbols']} symbols, {mod['lines']} lines")
    total_modules = payload.get("total_modules", len(payload["modules"]))
    if payload.get("truncated") or total_modules > len(payload["modules"]):
        lines.append(f"  ... (+{total_modules - len(payload['modules'])} more)")
    if payload["entrypoints"]:
        lines.append("Routes & Entrypoints:")
        for ep in payload["entrypoints"]:
            tag = f" [{ep['route']}]" if ep.get("route") else ""
            lines.append(f"  {ep['path']}:{ep['line']} | {ep['kind']}{tag} | {ep['qualified_name']}")
    if payload["hubs"]:
        lines.append("Top Hubs (by fan-in):")
        for hub in payload["hubs"]:
            lines.append(f"  {hub['fan_in']:>3} <- {hub['path']}:{hub['line']} | {hub['kind']} | {hub['qualified_name']}")
    return "\n".join(lines)


def status(store: CodeMapStore, reindex: bool = False, full: bool = False) -> Dict[str, Any]:
    sync_stats = store.sync(full=full) if (reindex or full) else None
    file_count = int(store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    symbol_count = int(store.conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
    import_count = int(store.conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0])
    resolved_imports = int(
        store.conn.execute("SELECT COUNT(*) FROM imports WHERE resolved_file_id IS NOT NULL").fetchone()[0]
    )
    edge_count = int(
        store.conn.execute("SELECT COUNT(*) FROM edges WHERE is_extra_candidate = 0").fetchone()[0]
    )
    resolved_edges = int(
        store.conn.execute(
            "SELECT COUNT(*) FROM edges WHERE is_extra_candidate = 0 AND target_symbol_id IS NOT NULL"
        ).fetchone()[0]
    )

    by_lang = {
        row["language"]: {"files": int(row["file_count"]), "lines": int(row["line_count"])}
        for row in store.conn.execute(
            "SELECT language, COUNT(*) AS file_count, COALESCE(SUM(lines), 0) AS line_count "
            "FROM files GROUP BY language ORDER BY file_count DESC"
        ).fetchall()
    }
    warnings = [
        {"path": row["path"], "warning": row["parse_warning"]}
        for row in store.conn.execute(
            "SELECT path, parse_warning FROM files WHERE parse_warning IS NOT NULL ORDER BY path LIMIT 20"
        ).fetchall()
    ]

    db_size = 0
    for suffix in ("", "-wal", "-shm"):
        p = store.db_path.with_name(store.db_path.name + suffix)
        if p.exists():
            try:
                db_size += p.stat().st_size
            except OSError:
                pass

    last_sync_ts = store.get_meta("last_sync_ts")
    last_sync_iso = None
    if last_sync_ts:
        try:
            last_sync_iso = datetime.fromtimestamp(float(last_sync_ts), tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        except ValueError:
            last_sync_iso = None

    payload: Dict[str, Any] = {
        "command": "status",
        "repo_root": str(store.repo_root),
        "db_path": str(store.db_path),
        "db_bytes": db_size,
        "fts5_enabled": store.fts5_enabled,
        "files": file_count,
        "symbols": symbol_count,
        "imports": import_count,
        "resolved_imports": resolved_imports,
        "edges": edge_count,
        "resolved_edges": resolved_edges,
        "languages": by_lang,
        "last_sync": last_sync_iso,
        "last_sync_ms": int(store.get_meta("last_sync_ms", "0") or 0),
        "truncated_files": store.get_meta("truncated_files", "0") == "1",
        "total_discovered_files": int(store.get_meta("total_discovered_files", "0") or 0),
        "parse_warnings": warnings,
    }
    if sync_stats is not None:
        payload["sync"] = {
            "added": sync_stats.added,
            "modified": sync_stats.modified,
            "deleted": sync_stats.deleted,
            "unchanged": sync_stats.unchanged,
            "skipped": sync_stats.skipped,
            "duration_ms": sync_stats.duration_ms,
        }
    return payload


def _human_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def format_status(payload: Dict[str, Any]) -> str:
    lines = [
        f"Repo: {payload['repo_root']}",
        f"Cache: {payload['db_path']} ({_human_bytes(payload['db_bytes'])}, fts5={'on' if payload['fts5_enabled'] else 'fallback'})",
        f"Indexed: {payload['files']} files, {payload['symbols']} symbols, "
        f"{payload['resolved_imports']}/{payload['imports']} imports resolved, "
        f"{payload['resolved_edges']}/{payload['edges']} edges resolved",
    ]
    if payload["languages"]:
        lang_summary = ", ".join(
            f"{lang}={info['files']}" for lang, info in payload["languages"].items()
        )
        lines.append(f"Languages: {lang_summary}")
    lines.append(f"Last sync: {payload['last_sync'] or 'never'} ({payload['last_sync_ms']} ms)")
    if payload.get("sync"):
        s = payload["sync"]
        lines.append(
            f"Sync delta: +{s['added']} ~{s['modified']} -{s['deleted']} ={s['unchanged']} skipped={s['skipped']} ({s['duration_ms']} ms)"
        )
    if payload["truncated_files"]:
        lines.append(
            f"Warning: file cap reached ({payload['files']} indexed of {payload['total_discovered_files']} discovered)"
        )
    if payload["parse_warnings"]:
        lines.append(f"Parse warnings ({len(payload['parse_warnings'])}):")
        for w in payload["parse_warnings"]:
            lines.append(f"  {w['path']}: {w['warning']}")
    return "\n".join(lines)


def format_gc(payload: Dict[str, Any]) -> str:
    action = "Would remove" if payload["dry_run"] else "Removed"
    lines = [
        f"Cache GC ({payload['cache_dir']}): checked={payload['checked']} "
        f"removed={len(payload['removed'])} kept={payload['kept']} "
        f"freed={_human_bytes(payload['freed_bytes'])}"
    ]
    for entry in payload["removed"]:
        lines.append(f"  {action}: {entry['db']} ({entry['reason']}, {_human_bytes(entry['bytes'])})")
    return "\n".join(lines)
