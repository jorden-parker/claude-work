from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from codemap.query import (
    HEURISTIC_CONFIDENCE_THRESHOLD,
    MAX_TRAVERSAL_DEPTH,
    STATIC_GRAPH_CAVEAT,
    _chunked,
    _format_disambiguation,
    _normalize_prefix,
    _path_prefix_clause,
    _resolve_symbol_spec,
)
from codemap.store import CodeMapError, CodeMapStore, is_test_path

VALID_MODES: Set[str] = {"auto", "deps", "calls", "impact", "hierarchy"}
VALID_DIRECTIONS: Set[str] = {"both", "in", "out"}
VALID_FORMATS: Set[str] = {"mermaid", "text", "dot", "json", "html"}
MAX_GRAPH_NODES = 200
MAX_GRAPH_EDGES = 400
MAX_COLLAPSE_DIR = 6


@dataclass
class _NodeDraft:
    key: str
    label: str
    kind: str
    path: Optional[str] = None
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    signature: str = ""
    cluster: Optional[str] = None
    is_target: bool = False
    is_test: bool = False
    is_external: bool = False
    hop: int = 0


@dataclass
class _EdgeDraft:
    source_key: str
    target_key: str
    kind: str
    weight: int = 1
    confidence: float = 1.0
    heuristic: bool = False
    line: Optional[int] = None


def _clean_candidate(sym: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "path": sym["path"],
        "language": sym["language"],
        "name": sym["name"],
        "qualified_name": sym["qualified_name"],
        "kind": sym["kind"],
        "start_line": sym["start_line"],
        "end_line": sym["end_line"],
        "signature": sym["signature"],
        "doc": sym["doc"],
        "parent": sym["parent"],
        "is_exported": sym["is_exported"],
    }


def _validate_inputs(
    mode: str,
    direction: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
    min_confidence: float,
    collapse_dir: Optional[int],
) -> Tuple[int, int, int, float]:
    if mode not in VALID_MODES:
        raise CodeMapError(f"Invalid graph mode '{mode}'. Choose from: {', '.join(sorted(VALID_MODES))}.")
    if direction not in VALID_DIRECTIONS:
        raise CodeMapError(
            f"Invalid direction '{direction}'. Choose from: {', '.join(sorted(VALID_DIRECTIONS))}."
        )
    if isinstance(min_confidence, bool) or not isinstance(min_confidence, (int, float)):
        raise CodeMapError("min_confidence must be a number between 0.0 and 1.0.")
    conf = float(min_confidence)
    if math.isnan(conf) or math.isinf(conf) or conf < 0.0 or conf > 1.0:
        raise CodeMapError("min_confidence must be a finite number between 0.0 and 1.0.")
    if collapse_dir is not None:
        if isinstance(collapse_dir, bool) or not isinstance(collapse_dir, int):
            raise CodeMapError(f"collapse_dir must be an integer between 0 and {MAX_COLLAPSE_DIR}.")
        if collapse_dir < 0 or collapse_dir > MAX_COLLAPSE_DIR:
            raise CodeMapError(f"collapse_dir must be between 0 and {MAX_COLLAPSE_DIR}.")
    clamped_depth = max(1, min(int(depth), MAX_TRAVERSAL_DEPTH))
    clamped_nodes = max(1, min(int(max_nodes), MAX_GRAPH_NODES))
    clamped_edges = max(1, min(int(max_edges), MAX_GRAPH_EDGES))
    return clamped_depth, clamped_nodes, clamped_edges, conf


def _empty_payload(
    mode: str,
    target: Optional[str],
    direction: str,
    depth: int,
    found: bool = True,
    ambiguous: bool = False,
    candidates: Optional[List[Dict[str, Any]]] = None,
    collapsed_dir_depth: Optional[int] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "command": "graph",
        "found": found,
        "ambiguous": ambiguous,
        "mode": mode,
        "target": target,
        "direction": direction,
        "depth": depth,
        "collapsed_dir_depth": collapsed_dir_depth,
        "nodes": [],
        "edges": [],
        "clusters": [],
        "cycles": [],
        "stats": {
            "node_count": 0,
            "edge_count": 0,
            "omitted_nodes": 0,
            "omitted_edges": 0,
            "cycle_count": 0,
        },
        "truncated": False,
        "caveat": STATIC_GRAPH_CAVEAT,
    }
    if ambiguous and candidates is not None:
        payload["candidates"] = candidates
    return payload


def _parent_dir(rel_path: Optional[str]) -> Optional[str]:
    if not rel_path:
        return None
    cleaned = rel_path.rstrip("/")
    if "/" not in cleaned:
        return None
    return cleaned.rsplit("/", 1)[0]


def _collapse_path(rel_path: str, depth: int) -> Tuple[str, str]:
    parts = rel_path.split("/")
    if len(parts) == 1:
        return parts[0], "file"
    bucket = "/".join(parts[: min(depth, len(parts) - 1)]) + "/"
    return bucket, "directory"


def _lookup_file(store: CodeMapStore, norm_path: str) -> Optional[sqlite3.Row]:
    return store.conn.execute(
        "SELECT id, path, language, lines FROM files WHERE path = ?",
        (norm_path,),
    ).fetchone()


def _has_dir_files(store: CodeMapStore, norm_prefix: str) -> bool:
    clause, params = _path_prefix_clause("path", norm_prefix)
    row = store.conn.execute(f"SELECT 1 FROM files WHERE {clause} LIMIT 1", params).fetchone()
    return row is not None


def _upsert_node(nodes: Dict[str, _NodeDraft], draft: _NodeDraft) -> _NodeDraft:
    existing = nodes.get(draft.key)
    if existing is None:
        nodes[draft.key] = draft
        return draft
    existing.is_target = existing.is_target or draft.is_target
    existing.hop = min(existing.hop, draft.hop)
    if existing.start_line is None and draft.start_line is not None:
        existing.start_line = draft.start_line
    if existing.end_line is None and draft.end_line is not None:
        existing.end_line = draft.end_line
    if not existing.signature and draft.signature:
        existing.signature = draft.signature
    return existing


def _add_edge(
    edges: Dict[Tuple[str, str, str], _EdgeDraft],
    source_key: str,
    target_key: str,
    kind: str,
    confidence: float = 1.0,
    line: Optional[int] = None,
    is_external_target: bool = False,
) -> None:
    ekey = (source_key, target_key, kind)
    conf_rounded = round(float(confidence), 2)
    is_heur = (not is_external_target) and (float(confidence) < HEURISTIC_CONFIDENCE_THRESHOLD)
    existing = edges.get(ekey)
    if existing is None:
        edges[ekey] = _EdgeDraft(
            source_key=source_key,
            target_key=target_key,
            kind=kind,
            weight=1,
            confidence=conf_rounded,
            heuristic=is_heur,
            line=line,
        )
    else:
        existing.weight += 1
        if conf_rounded > existing.confidence:
            existing.confidence = conf_rounded
            existing.heuristic = (not is_external_target) and (conf_rounded < HEURISTIC_CONFIDENCE_THRESHOLD)
        if line is not None and (existing.line is None or line < existing.line):
            existing.line = line


def _file_node(path: str, lines: Optional[int], is_target: bool = False, hop: int = 0) -> _NodeDraft:
    return _NodeDraft(
        key=path,
        label=path,
        kind="file",
        path=path,
        start_line=1 if lines is not None else None,
        end_line=int(lines) if lines is not None else None,
        signature="",
        cluster=_parent_dir(path),
        is_target=is_target,
        is_test=is_test_path(path),
        is_external=False,
        hop=hop,
    )


def _symbol_key(path: str, qualified_name: str, start_line: int) -> str:
    return f"{path}:{qualified_name}@{start_line}"


def _symbol_node(
    path: str,
    qualified_name: str,
    kind: str,
    start_line: int,
    end_line: int,
    signature: str,
    is_target: bool = False,
    hop: int = 0,
) -> _NodeDraft:
    return _NodeDraft(
        key=_symbol_key(path, qualified_name, start_line),
        label=qualified_name,
        kind=kind,
        path=path,
        start_line=int(start_line),
        end_line=int(end_line),
        signature=signature or "",
        cluster=path,
        is_target=is_target,
        is_test=is_test_path(path),
        is_external=False,
        hop=hop,
    )


def _module_node(path: str, hop: int = 1) -> _NodeDraft:
    label = f"<module:{path}>"
    return _NodeDraft(
        key=label,
        label=label,
        kind="module",
        path=path,
        start_line=1,
        end_line=None,
        signature="",
        cluster=path,
        is_target=False,
        is_test=is_test_path(path),
        is_external=False,
        hop=hop,
    )


def _external_node(name: str, hop: int = 1) -> _NodeDraft:
    return _NodeDraft(
        key=f"ext:{name}",
        label=name,
        kind="external",
        path=None,
        start_line=None,
        end_line=None,
        signature="",
        cluster=None,
        is_target=False,
        is_test=False,
        is_external=True,
        hop=hop,
    )


def _find_cycles(node_ids: Sequence[str], edges: Sequence[Dict[str, Any]]) -> List[List[str]]:
    adj: Dict[str, List[str]] = {nid: [] for nid in node_ids}
    self_loops: Set[str] = set()
    for e in edges:
        src = e["source"]
        dst = e["target"]
        if src == dst:
            self_loops.add(src)
        if src in adj and dst in adj:
            adj[src].append(dst)

    index_counter = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: Set[str] = set()
    sccs: List[List[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index_counter
        indices[v] = index_counter
        lowlink[v] = index_counter
        index_counter += 1
        stack.append(v)
        on_stack.add(v)

        for w in adj.get(v, ()):
            if w not in indices:
                strongconnect(w)
                if lowlink[w] < lowlink[v]:
                    lowlink[v] = lowlink[w]
            elif w in on_stack:
                if indices[w] < lowlink[v]:
                    lowlink[v] = indices[w]

        if lowlink[v] == indices[v]:
            comp: List[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(comp)

    for nid in node_ids:
        if nid not in indices:
            strongconnect(nid)

    in_multi_scc: Set[str] = set()
    for comp in sccs:
        in_multi_scc.update(comp)

    def _nid_order(nid: str) -> Tuple[int, str]:
        if nid.startswith("n") and nid[1:].isdigit():
            return (int(nid[1:]), nid)
        return (10**9, nid)

    cycles: List[List[str]] = []
    for comp in sccs:
        cycles.append(sorted(comp, key=_nid_order))
    for nid in sorted(self_loops, key=_nid_order):
        if nid not in in_multi_scc:
            cycles.append([nid])
    cycles.sort(key=lambda c: _nid_order(c[0]))
    return cycles


def _finalize_graph(
    mode: str,
    target: Optional[str],
    direction: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
    node_drafts: Dict[str, _NodeDraft],
    edge_drafts: Dict[Tuple[str, str, str], _EdgeDraft],
    collapsed_dir_depth: Optional[int] = None,
) -> Dict[str, Any]:
    # Compute raw degrees for ranking
    raw_deg: Dict[str, int] = defaultdict(int)
    for e in edge_drafts.values():
        if e.source_key in node_drafts and e.target_key in node_drafts:
            raw_deg[e.source_key] += 1
            raw_deg[e.target_key] += 1

    ranked_nodes = sorted(
        node_drafts.values(),
        key=lambda n: (
            0 if n.is_target else 1,
            n.hop,
            -raw_deg.get(n.key, 0),
            1 if n.is_test else 0,
            1 if n.is_external else 0,
            n.key,
        ),
    )
    kept_drafts = ranked_nodes[:max_nodes]
    omitted_nodes = max(0, len(ranked_nodes) - len(kept_drafts))
    kept_keys = {n.key for n in kept_drafts}
    node_hop = {n.key: n.hop for n in kept_drafts}

    all_edge_list = [
        e for e in edge_drafts.values() if e.source_key in node_drafts and e.target_key in node_drafts
    ]
    eligible_edges = [
        e for e in all_edge_list if e.source_key in kept_keys and e.target_key in kept_keys
    ]
    eligible_edges.sort(
        key=lambda e: (
            1 if e.heuristic else 0,
            -e.confidence,
            -e.weight,
            min(node_hop[e.source_key], node_hop[e.target_key]),
            e.source_key,
            e.target_key,
            e.kind,
        )
    )
    kept_edge_drafts = eligible_edges[:max_edges]
    omitted_edges = max(0, len(all_edge_list) - len(kept_edge_drafts))
    truncated = omitted_nodes > 0 or omitted_edges > 0

    key_to_id: Dict[str, str] = {n.key: f"n{idx}" for idx, n in enumerate(kept_drafts)}

    nodes_out: List[Dict[str, Any]] = []
    nodes_by_id: Dict[str, Dict[str, Any]] = {}
    for n in kept_drafts:
        nid = key_to_id[n.key]
        entry = {
            "id": nid,
            "key": n.key,
            "label": n.label,
            "kind": n.kind,
            "path": n.path,
            "start_line": n.start_line,
            "end_line": n.end_line,
            "signature": n.signature,
            "cluster": n.cluster,
            "is_target": n.is_target,
            "is_test": n.is_test,
            "is_external": n.is_external,
            "in_cycle": False,
            "in_degree": 0,
            "out_degree": 0,
        }
        nodes_out.append(entry)
        nodes_by_id[nid] = entry

    edges_out: List[Dict[str, Any]] = []
    for e in kept_edge_drafts:
        src_id = key_to_id[e.source_key]
        dst_id = key_to_id[e.target_key]
        nodes_by_id[src_id]["out_degree"] += 1
        nodes_by_id[dst_id]["in_degree"] += 1
        label = f"{e.kind} x{e.weight}" if e.weight > 1 else e.kind
        edges_out.append(
            {
                "source": src_id,
                "target": dst_id,
                "kind": e.kind,
                "label": label,
                "weight": e.weight,
                "confidence": e.confidence,
                "heuristic": e.heuristic,
                "in_cycle": False,
                "line": e.line,
            }
        )

    cycles = _find_cycles([n["id"] for n in nodes_out], edges_out)
    scc_index_of: Dict[str, int] = {}
    for c_idx, comp in enumerate(cycles):
        for nid in comp:
            nodes_by_id[nid]["in_cycle"] = True
            scc_index_of[nid] = c_idx

    for edge in edges_out:
        src = edge["source"]
        dst = edge["target"]
        if src == dst:
            edge["in_cycle"] = True
        elif src in scc_index_of and scc_index_of.get(src) == scc_index_of.get(dst):
            edge["in_cycle"] = True

    cluster_members: Dict[str, List[str]] = defaultdict(list)
    for n in nodes_out:
        if n["cluster"]:
            cluster_members[n["cluster"]].append(n["id"])

    clusters_out: List[Dict[str, Any]] = []
    if len(cluster_members) >= 2:
        for idx, clabel in enumerate(sorted(cluster_members)):
            clusters_out.append(
                {
                    "id": f"c{idx}",
                    "label": clabel,
                    "node_ids": cluster_members[clabel],
                }
            )

    return {
        "command": "graph",
        "found": True,
        "ambiguous": False,
        "mode": mode,
        "target": target,
        "direction": direction,
        "depth": depth,
        "collapsed_dir_depth": collapsed_dir_depth,
        "nodes": nodes_out,
        "edges": edges_out,
        "clusters": clusters_out,
        "cycles": cycles,
        "stats": {
            "node_count": len(nodes_out),
            "edge_count": len(edges_out),
            "omitted_nodes": omitted_nodes,
            "omitted_edges": omitted_edges,
            "cycle_count": len(cycles),
        },
        "truncated": truncated,
        "caveat": STATIC_GRAPH_CAVEAT,
    }


def _apply_dir_collapse(
    node_drafts: Dict[str, _NodeDraft],
    edge_drafts: Dict[Tuple[str, str, str], _EdgeDraft],
    collapse_depth: int,
) -> Tuple[Dict[str, _NodeDraft], Dict[Tuple[str, str, str], _EdgeDraft]]:
    new_nodes: Dict[str, _NodeDraft] = {}
    key_map: Dict[str, str] = {}

    for key, node in node_drafts.items():
        if node.is_external or not node.path:
            key_map[key] = key
            _upsert_node(new_nodes, node)
            continue
        bucket_key, bucket_kind = _collapse_path(node.path, collapse_depth)
        key_map[key] = bucket_key
        if bucket_key not in new_nodes:
            new_nodes[bucket_key] = _NodeDraft(
                key=bucket_key,
                label=bucket_key,
                kind=bucket_kind,
                path=bucket_key,
                start_line=None,
                end_line=None,
                signature="",
                cluster=_parent_dir(bucket_key),
                is_target=node.is_target,
                is_test=node.is_test,
                is_external=False,
                hop=node.hop,
            )
        else:
            existing = new_nodes[bucket_key]
            existing.is_target = existing.is_target or node.is_target
            existing.is_test = existing.is_test and node.is_test
            existing.hop = min(existing.hop, node.hop)

    new_edges: Dict[Tuple[str, str, str], _EdgeDraft] = {}
    for e in edge_drafts.values():
        src_k = key_map.get(e.source_key)
        dst_k = key_map.get(e.target_key)
        if not src_k or not dst_k:
            continue
        if src_k == dst_k:
            continue
        ekey = (src_k, dst_k, e.kind)
        existing_e = new_edges.get(ekey)
        if existing_e is None:
            new_edges[ekey] = _EdgeDraft(
                source_key=src_k,
                target_key=dst_k,
                kind=e.kind,
                weight=e.weight,
                confidence=e.confidence,
                heuristic=e.heuristic,
                line=e.line,
            )
        else:
            existing_e.weight += e.weight
            if e.confidence > existing_e.confidence:
                existing_e.confidence = e.confidence
                existing_e.heuristic = e.heuristic
            if e.line is not None and (existing_e.line is None or e.line < existing_e.line):
                existing_e.line = e.line

    return new_nodes, new_edges


def _build_deps_graph(
    store: CodeMapStore,
    target: Optional[str],
    norm_target: Optional[str],
    direction: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
    include_tests: bool,
    collapse_dir: Optional[int],
    include_external: bool,
) -> Dict[str, Any]:
    file_row = _lookup_file(store, norm_target) if norm_target else None
    is_single_file = file_row is not None

    node_drafts: Dict[str, _NodeDraft] = {}
    edge_drafts: Dict[Tuple[str, str, str], _EdgeDraft] = {}

    if is_single_file:
        assert file_row is not None
        seed_fid = int(file_row["id"])
        seed_path = str(file_row["path"])
        _upsert_node(node_drafts, _file_node(seed_path, file_row["lines"], is_target=True, hop=0))

        visited_fids: Set[int] = {seed_fid}
        fid_to_path: Dict[int, str] = {seed_fid: seed_path}
        frontier: deque[Tuple[int, int]] = deque([(seed_fid, 0)])

        while frontier:
            curr_fid, curr_depth = frontier.popleft()
            if curr_depth >= depth:
                continue
            curr_path = fid_to_path[curr_fid]
            next_depth = curr_depth + 1

            if direction in ("out", "both"):
                out_rows = store.conn.execute(
                    """
                    SELECT i.source, i.line, i.resolved_file_id, tf.path AS tgt_path, tf.lines AS tgt_lines
                    FROM imports i
                    LEFT JOIN files tf ON tf.id = i.resolved_file_id
                    WHERE i.file_id = ?
                    ORDER BY i.line
                    """,
                    (curr_fid,),
                ).fetchall()
                for row in out_rows:
                    if row["resolved_file_id"] is not None:
                        tgt_fid = int(row["resolved_file_id"])
                        tgt_path = str(row["tgt_path"])
                        if not include_tests and is_test_path(tgt_path):
                            continue
                        fid_to_path[tgt_fid] = tgt_path
                        _upsert_node(
                            node_drafts,
                            _file_node(tgt_path, row["tgt_lines"], is_target=False, hop=next_depth),
                        )
                        _add_edge(edge_drafts, curr_path, tgt_path, "imports", 1.0, int(row["line"]))
                        if tgt_fid not in visited_fids:
                            visited_fids.add(tgt_fid)
                            frontier.append((tgt_fid, next_depth))
                    elif include_external and curr_depth == 0:
                        ext_source = str(row["source"] or "").strip()
                        if ext_source:
                            ext_node = _upsert_node(node_drafts, _external_node(ext_source, hop=1))
                            _add_edge(
                                edge_drafts,
                                curr_path,
                                ext_node.key,
                                "imports",
                                1.0,
                                int(row["line"]),
                                is_external_target=True,
                            )

            if direction in ("in", "both"):
                in_rows = store.conn.execute(
                    """
                    SELECT i.file_id, i.line, sf.path AS src_path, sf.lines AS src_lines
                    FROM imports i
                    JOIN files sf ON sf.id = i.file_id
                    WHERE i.resolved_file_id = ?
                    ORDER BY sf.path, i.line
                    """,
                    (curr_fid,),
                ).fetchall()
                for row in in_rows:
                    src_fid = int(row["file_id"])
                    src_path = str(row["src_path"])
                    if not include_tests and is_test_path(src_path):
                        continue
                    fid_to_path[src_fid] = src_path
                    _upsert_node(
                        node_drafts,
                        _file_node(src_path, row["src_lines"], is_target=False, hop=next_depth),
                    )
                    _add_edge(edge_drafts, src_path, curr_path, "imports", 1.0, int(row["line"]))
                    if src_fid not in visited_fids:
                        visited_fids.add(src_fid)
                        frontier.append((src_fid, next_depth))

        collapsed_depth: Optional[int] = None
        if collapse_dir is not None and collapse_dir >= 1:
            collapsed_depth = collapse_dir
            node_drafts, edge_drafts = _apply_dir_collapse(node_drafts, edge_drafts, collapsed_depth)

        return _finalize_graph(
            mode="deps",
            target=target,
            direction=direction,
            depth=depth,
            max_nodes=max_nodes,
            max_edges=max_edges,
            node_drafts=node_drafts,
            edge_drafts=edge_drafts,
            collapsed_dir_depth=collapsed_depth,
        )

    # Repo-wide or directory-scoped deps
    params: List[Any] = []
    where = ""
    if norm_target:
        clause, params = _path_prefix_clause("path", norm_target)
        where = f"WHERE {clause}"

    file_rows = store.conn.execute(
        f"SELECT id, path, lines FROM files {where} ORDER BY path",
        params,
    ).fetchall()

    if norm_target and not file_rows:
        return _empty_payload(
            mode="deps",
            target=target,
            direction=direction,
            depth=depth,
            found=False,
            ambiguous=False,
        )

    scoped_files: Dict[int, sqlite3.Row] = {}
    for r in file_rows:
        p = str(r["path"])
        if not include_tests and is_test_path(p):
            continue
        fid = int(r["id"])
        scoped_files[fid] = r
        _upsert_node(node_drafts, _file_node(p, r["lines"], is_target=False, hop=0))

    scoped_ids = sorted(scoped_files.keys())
    if scoped_ids:
        for chunk in _chunked(scoped_ids):
            placeholders = ",".join("?" for _ in chunk)
            imp_rows = store.conn.execute(
                f"""
                SELECT i.file_id, i.source, i.line, i.resolved_file_id,
                       tf.path AS tgt_path, tf.lines AS tgt_lines
                FROM imports i
                LEFT JOIN files tf ON tf.id = i.resolved_file_id
                WHERE i.file_id IN ({placeholders})
                ORDER BY i.file_id, i.line
                """,
                list(chunk),
            ).fetchall()
            for row in imp_rows:
                src_fid = int(row["file_id"])
                src_path = str(scoped_files[src_fid]["path"])
                if row["resolved_file_id"] is not None:
                    tgt_fid = int(row["resolved_file_id"])
                    tgt_path = str(row["tgt_path"])
                    if not include_tests and is_test_path(tgt_path):
                        continue
                    if norm_target and tgt_fid not in scoped_files:
                        # Include cross-boundary dependency at hop 1 if direction allows
                        if direction not in ("out", "both"):
                            continue
                        _upsert_node(
                            node_drafts,
                            _file_node(tgt_path, row["tgt_lines"], is_target=False, hop=1),
                        )
                    _add_edge(edge_drafts, src_path, tgt_path, "imports", 1.0, int(row["line"]))
                elif include_external:
                    ext_source = str(row["source"] or "").strip()
                    if ext_source:
                        ext_node = _upsert_node(node_drafts, _external_node(ext_source, hop=1))
                        _add_edge(
                            edge_drafts,
                            src_path,
                            ext_node.key,
                            "imports",
                            1.0,
                            int(row["line"]),
                            is_external_target=True,
                        )

        if norm_target and direction in ("in", "both"):
            for chunk in _chunked(scoped_ids):
                placeholders = ",".join("?" for _ in chunk)
                in_rows = store.conn.execute(
                    f"""
                    SELECT i.file_id, i.resolved_file_id, i.line,
                           sf.path AS src_path, sf.lines AS src_lines
                    FROM imports i
                    JOIN files sf ON sf.id = i.file_id
                    WHERE i.resolved_file_id IN ({placeholders})
                    ORDER BY sf.path, i.line
                    """,
                    list(chunk),
                ).fetchall()
                for row in in_rows:
                    src_fid = int(row["file_id"])
                    if src_fid in scoped_files:
                        continue
                    src_path = str(row["src_path"])
                    if not include_tests and is_test_path(src_path):
                        continue
                    tgt_path = str(scoped_files[int(row["resolved_file_id"])]["path"])
                    _upsert_node(
                        node_drafts,
                        _file_node(src_path, row["src_lines"], is_target=False, hop=1),
                    )
                    _add_edge(edge_drafts, src_path, tgt_path, "imports", 1.0, int(row["line"]))

    collapsed_depth = None
    file_paths = [n.path for n in node_drafts.values() if not n.is_external and n.path]
    if collapse_dir is not None:
        if collapse_dir >= 1:
            collapsed_depth = collapse_dir
    elif len(file_paths) > max_nodes:
        chosen = 3
        for d in (1, 2, 3):
            buckets = {_collapse_path(p, d)[0] for p in file_paths}
            if len(buckets) <= max_nodes:
                chosen = d
                break
        collapsed_depth = chosen

    if collapsed_depth is not None:
        node_drafts, edge_drafts = _apply_dir_collapse(node_drafts, edge_drafts, collapsed_depth)

    return _finalize_graph(
        mode="deps",
        target=target,
        direction=direction,
        depth=depth,
        max_nodes=max_nodes,
        max_edges=max_edges,
        node_drafts=node_drafts,
        edge_drafts=edge_drafts,
        collapsed_dir_depth=collapsed_depth,
    )


def _fetch_symbols_by_ids(store: CodeMapStore, sym_ids: Sequence[int]) -> Dict[int, sqlite3.Row]:
    result: Dict[int, sqlite3.Row] = {}
    if not sym_ids:
        return result
    for chunk in _chunked(list(sym_ids)):
        placeholders = ",".join("?" for _ in chunk)
        rows = store.conn.execute(
            f"""
            SELECT s.id, s.file_id, s.name, s.qualified_name, s.kind,
                   s.start_line, s.end_line, s.signature, f.path
            FROM symbols s
            JOIN files f ON f.id = s.file_id
            WHERE s.id IN ({placeholders})
            """,
            list(chunk),
        ).fetchall()
        for r in rows:
            result[int(r["id"])] = r
    return result


def _traverse_symbol_edges(
    store: CodeMapStore,
    seed_ids: Sequence[int],
    allowed_kinds: Tuple[str, ...],
    direction: str,
    depth: int,
    min_confidence: float,
    include_tests: bool,
    include_external: bool,
    node_drafts: Dict[str, _NodeDraft],
    edge_drafts: Dict[Tuple[str, str, str], _EdgeDraft],
) -> None:
    seed_rows = _fetch_symbols_by_ids(store, seed_ids)
    sym_key_by_id: Dict[int, str] = {}
    visited_syms: Set[int] = set()
    frontier: deque[Tuple[int, int]] = deque()

    for sid, row in sorted(seed_rows.items()):
        path = str(row["path"])
        draft = _symbol_node(
            path=path,
            qualified_name=str(row["qualified_name"]),
            kind=str(row["kind"]),
            start_line=int(row["start_line"]),
            end_line=int(row["end_line"]),
            signature=str(row["signature"] or ""),
            is_target=True,
            hop=0,
        )
        _upsert_node(node_drafts, draft)
        sym_key_by_id[sid] = draft.key
        visited_syms.add(sid)
        frontier.append((sid, 0))

    kind_placeholders = ",".join("?" for _ in allowed_kinds)

    while frontier:
        curr_id, curr_depth = frontier.popleft()
        if curr_depth >= depth:
            continue
        curr_key = sym_key_by_id[curr_id]
        next_depth = curr_depth + 1

        if direction in ("out", "both"):
            sql = f"""
                SELECT e.target_symbol_id, e.target_name, e.receiver, e.kind, e.line, e.confidence,
                       tgt.qualified_name AS tgt_qname, tgt.kind AS tgt_kind,
                       tgt.start_line AS tgt_start, tgt.end_line AS tgt_end,
                       tgt.signature AS tgt_sig, tf.path AS tgt_path
                FROM edges e
                LEFT JOIN symbols tgt ON tgt.id = e.target_symbol_id
                LEFT JOIN files tf ON tf.id = tgt.file_id
                WHERE e.source_symbol_id = ?
                  AND e.is_extra_candidate = 0
                  AND e.kind IN ({kind_placeholders})
                  AND (e.confidence >= ? OR e.target_symbol_id IS NULL)
                ORDER BY e.confidence DESC, e.line
            """
            params: List[Any] = [curr_id, *allowed_kinds, min_confidence]
            for row in store.conn.execute(sql, params).fetchall():
                if row["target_symbol_id"] is not None:
                    tgt_sid = int(row["target_symbol_id"])
                    tgt_path = str(row["tgt_path"])
                    if not include_tests and is_test_path(tgt_path):
                        continue
                    draft = _symbol_node(
                        path=tgt_path,
                        qualified_name=str(row["tgt_qname"]),
                        kind=str(row["tgt_kind"]),
                        start_line=int(row["tgt_start"]),
                        end_line=int(row["tgt_end"]),
                        signature=str(row["tgt_sig"] or ""),
                        is_target=False,
                        hop=next_depth,
                    )
                    _upsert_node(node_drafts, draft)
                    sym_key_by_id[tgt_sid] = draft.key
                    _add_edge(
                        edge_drafts,
                        curr_key,
                        draft.key,
                        str(row["kind"]),
                        float(row["confidence"]),
                        int(row["line"]),
                    )
                    if tgt_sid not in visited_syms:
                        visited_syms.add(tgt_sid)
                        frontier.append((tgt_sid, next_depth))
                elif include_external and curr_depth == 0:
                    ext_label = (
                        f"{row['receiver']}.{row['target_name']}"
                        if row["receiver"]
                        else str(row["target_name"])
                    )
                    ext_node = _upsert_node(node_drafts, _external_node(ext_label, hop=1))
                    _add_edge(
                        edge_drafts,
                        curr_key,
                        ext_node.key,
                        str(row["kind"]),
                        float(row["confidence"]),
                        int(row["line"]),
                        is_external_target=True,
                    )

        if direction in ("in", "both"):
            sql = f"""
                SELECT e.source_symbol_id, e.kind, e.line, e.confidence,
                       sf.path AS src_path,
                       src.qualified_name AS src_qname, src.kind AS src_kind,
                       src.start_line AS src_start, src.end_line AS src_end,
                       src.signature AS src_sig
                FROM edges e
                JOIN files sf ON sf.id = e.file_id
                LEFT JOIN symbols src ON src.id = e.source_symbol_id
                WHERE e.target_symbol_id = ?
                  AND e.is_extra_candidate = 0
                  AND e.kind IN ({kind_placeholders})
                  AND e.confidence >= ?
                ORDER BY e.confidence DESC, sf.path, e.line
            """
            params = [curr_id, *allowed_kinds, min_confidence]
            for row in store.conn.execute(sql, params).fetchall():
                src_path = str(row["src_path"])
                if not include_tests and is_test_path(src_path):
                    continue
                if row["source_symbol_id"] is not None:
                    src_sid = int(row["source_symbol_id"])
                    draft = _symbol_node(
                        path=src_path,
                        qualified_name=str(row["src_qname"]),
                        kind=str(row["src_kind"]),
                        start_line=int(row["src_start"]),
                        end_line=int(row["src_end"]),
                        signature=str(row["src_sig"] or ""),
                        is_target=False,
                        hop=next_depth,
                    )
                    _upsert_node(node_drafts, draft)
                    sym_key_by_id[src_sid] = draft.key
                    _add_edge(
                        edge_drafts,
                        draft.key,
                        curr_key,
                        str(row["kind"]),
                        float(row["confidence"]),
                        int(row["line"]),
                    )
                    if src_sid not in visited_syms:
                        visited_syms.add(src_sid)
                        frontier.append((src_sid, next_depth))
                else:
                    mod = _upsert_node(node_drafts, _module_node(src_path, hop=next_depth))
                    _add_edge(
                        edge_drafts,
                        mod.key,
                        curr_key,
                        str(row["kind"]),
                        float(row["confidence"]),
                        int(row["line"]),
                    )


def _build_calls_graph(
    store: CodeMapStore,
    target: Optional[str],
    norm_target: Optional[str],
    direction: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
    min_confidence: float,
    include_tests: bool,
    include_external: bool,
    pre_resolved_symbol: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if not target:
        raise CodeMapError("Target symbol or file is required for 'calls' mode.")

    seed_ids: List[int] = []
    if pre_resolved_symbol is not None:
        seed_ids = [int(pre_resolved_symbol["id"])]
    else:
        file_row = _lookup_file(store, norm_target) if norm_target else None
        if file_row is not None:
            seed_ids = [
                int(r["id"])
                for r in store.conn.execute(
                    "SELECT id FROM symbols WHERE file_id = ? ORDER BY start_line",
                    (int(file_row["id"]),),
                ).fetchall()
            ]
        else:
            matches = _resolve_symbol_spec(store, target)
            if not matches:
                return _empty_payload(
                    mode="calls",
                    target=target,
                    direction=direction,
                    depth=depth,
                    found=False,
                    ambiguous=False,
                )
            if len(matches) > 1:
                return _empty_payload(
                    mode="calls",
                    target=target,
                    direction=direction,
                    depth=depth,
                    found=True,
                    ambiguous=True,
                    candidates=[_clean_candidate(m) for m in matches],
                )
            seed_ids = [int(matches[0]["id"])]

    node_drafts: Dict[str, _NodeDraft] = {}
    edge_drafts: Dict[Tuple[str, str, str], _EdgeDraft] = {}

    if seed_ids:
        _traverse_symbol_edges(
            store=store,
            seed_ids=seed_ids,
            allowed_kinds=("calls", "inherits", "implements"),
            direction=direction,
            depth=depth,
            min_confidence=min_confidence,
            include_tests=include_tests,
            include_external=include_external,
            node_drafts=node_drafts,
            edge_drafts=edge_drafts,
        )

    return _finalize_graph(
        mode="calls",
        target=target,
        direction=direction,
        depth=depth,
        max_nodes=max_nodes,
        max_edges=max_edges,
        node_drafts=node_drafts,
        edge_drafts=edge_drafts,
    )


def _build_impact_graph(
    store: CodeMapStore,
    target: Optional[str],
    norm_target: Optional[str],
    direction: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
    min_confidence: float,
    include_tests: bool,
) -> Dict[str, Any]:
    if not target:
        raise CodeMapError("Target symbol or file is required for 'impact' mode.")

    # Impact is reverse blast-radius: default "both" -> "in"
    effective_direction = "in" if direction == "both" else direction

    file_row = _lookup_file(store, norm_target) if norm_target else None
    is_file_target = file_row is not None

    node_drafts: Dict[str, _NodeDraft] = {}
    edge_drafts: Dict[Tuple[str, str, str], _EdgeDraft] = {}

    seed_symbol_ids: Set[int] = set()
    seed_file_ids: Set[int] = set()
    fid_to_row: Dict[int, Tuple[str, Optional[int]]] = {}
    sym_key_by_id: Dict[int, str] = {}
    target_leaf: Optional[str] = None
    target_sym_key: Optional[str] = None

    if is_file_target:
        assert file_row is not None
        fid = int(file_row["id"])
        fpath = str(file_row["path"])
        seed_file_ids.add(fid)
        fid_to_row[fid] = (fpath, file_row["lines"])
        _upsert_node(node_drafts, _file_node(fpath, file_row["lines"], is_target=True, hop=0))
        for r in store.conn.execute(
            "SELECT id, qualified_name, kind, start_line, end_line, signature FROM symbols WHERE file_id = ?",
            (fid,),
        ).fetchall():
            sid = int(r["id"])
            seed_symbol_ids.add(sid)
            sym_key_by_id[sid] = _symbol_key(fpath, str(r["qualified_name"]), int(r["start_line"]))
    else:
        matches = _resolve_symbol_spec(store, target)
        if not matches:
            return _empty_payload(
                mode="impact",
                target=target,
                direction=effective_direction,
                depth=depth,
                found=False,
                ambiguous=False,
            )
        if len(matches) > 1:
            return _empty_payload(
                mode="impact",
                target=target,
                direction=effective_direction,
                depth=depth,
                found=True,
                ambiguous=True,
                candidates=[_clean_candidate(m) for m in matches],
            )
        sym = matches[0]
        sid = int(sym["id"])
        fid = int(sym["file_id"])
        seed_symbol_ids.add(sid)
        seed_file_ids.add(fid)
        f_info = store.conn.execute("SELECT path, lines FROM files WHERE id = ?", (fid,)).fetchone()
        fid_to_row[fid] = (sym["path"], f_info["lines"] if f_info is not None else None)
        draft = _symbol_node(
            path=sym["path"],
            qualified_name=sym["qualified_name"],
            kind=sym["kind"],
            start_line=sym["start_line"],
            end_line=sym["end_line"],
            signature=sym["signature"],
            is_target=True,
            hop=0,
        )
        _upsert_node(node_drafts, draft)
        sym_key_by_id[sid] = draft.key
        target_sym_key = draft.key
        target_leaf = sym["qualified_name"].split(".", 1)[0]

    # Pre-fetch seed symbol metadata for file targets (only materialize if referenced by an edge)
    seed_sym_rows = _fetch_symbols_by_ids(store, sorted(seed_symbol_ids)) if is_file_target else {}

    visited_syms: Set[int] = set(seed_symbol_ids)
    file_best_depth: Dict[int, int] = {fid: 0 for fid in seed_file_ids}
    sym_frontier: List[int] = sorted(seed_symbol_ids)
    file_queue: deque[Tuple[int, int]] = deque((fid, 0) for fid in sorted(seed_file_ids))

    # Reverse symbol edges
    for curr_depth in range(depth):
        if not sym_frontier:
            break
        next_depth = curr_depth + 1
        next_sym_frontier: List[int] = []
        for chunk in _chunked(sym_frontier):
            placeholders = ",".join("?" for _ in chunk)
            rows = store.conn.execute(
                f"""
                SELECT e.source_symbol_id, e.target_symbol_id, e.file_id, e.kind, e.line, e.confidence,
                       sf.path AS src_path, sf.lines AS src_lines,
                       src.qualified_name AS src_qname, src.kind AS src_kind,
                       src.start_line AS src_start, src.end_line AS src_end, src.signature AS src_sig
                FROM edges e
                JOIN files sf ON sf.id = e.file_id
                LEFT JOIN symbols src ON src.id = e.source_symbol_id
                WHERE e.target_symbol_id IN ({placeholders})
                  AND e.is_extra_candidate = 0
                  AND e.kind IN ('calls', 'inherits', 'implements')
                  AND e.confidence >= ?
                ORDER BY e.confidence DESC, sf.path, e.line
                """,
                [*chunk, min_confidence],
            ).fetchall()

            for row in rows:
                src_path = str(row["src_path"])
                if not include_tests and is_test_path(src_path):
                    continue
                tgt_sid = int(row["target_symbol_id"])
                tgt_key = sym_key_by_id[tgt_sid]
                if is_file_target and tgt_key not in node_drafts and tgt_sid in seed_sym_rows:
                    sr = seed_sym_rows[tgt_sid]
                    _upsert_node(
                        node_drafts,
                        _symbol_node(
                            path=str(sr["path"]),
                            qualified_name=str(sr["qualified_name"]),
                            kind=str(sr["kind"]),
                            start_line=int(sr["start_line"]),
                            end_line=int(sr["end_line"]),
                            signature=str(sr["signature"] or ""),
                            is_target=True,
                            hop=0,
                        ),
                    )

                src_fid = int(row["file_id"])
                fid_to_row[src_fid] = (src_path, row["src_lines"])
                if next_depth < file_best_depth.get(src_fid, depth + 1):
                    file_best_depth[src_fid] = next_depth
                    file_queue.append((src_fid, next_depth))

                if row["source_symbol_id"] is not None:
                    src_sid = int(row["source_symbol_id"])
                    src_draft = _symbol_node(
                        path=src_path,
                        qualified_name=str(row["src_qname"]),
                        kind=str(row["src_kind"]),
                        start_line=int(row["src_start"]),
                        end_line=int(row["src_end"]),
                        signature=str(row["src_sig"] or ""),
                        is_target=False,
                        hop=next_depth,
                    )
                    _upsert_node(node_drafts, src_draft)
                    sym_key_by_id[src_sid] = src_draft.key
                    _add_edge(
                        edge_drafts,
                        src_draft.key,
                        tgt_key,
                        str(row["kind"]),
                        float(row["confidence"]),
                        int(row["line"]),
                    )
                    if src_sid not in visited_syms:
                        visited_syms.add(src_sid)
                        next_sym_frontier.append(src_sid)
                else:
                    mod = _upsert_node(node_drafts, _module_node(src_path, hop=next_depth))
                    _add_edge(
                        edge_drafts,
                        mod.key,
                        tgt_key,
                        str(row["kind"]),
                        float(row["confidence"]),
                        int(row["line"]),
                    )
        sym_frontier = next_sym_frontier

    # Reverse file imports
    while file_queue:
        curr_fid, curr_depth = file_queue.popleft()
        if curr_depth >= depth or curr_depth != file_best_depth.get(curr_fid):
            continue
        next_depth = curr_depth + 1
        curr_path, curr_lines = fid_to_row[curr_fid]

        imp_rows = store.conn.execute(
            """
            SELECT i.file_id, sf.path AS src_path, sf.lines AS src_lines, i.line, i.imported_name
            FROM imports i
            JOIN files sf ON sf.id = i.file_id
            WHERE i.resolved_file_id = ?
            ORDER BY sf.path, i.line
            """,
            (curr_fid,),
        ).fetchall()

        for row in imp_rows:
            src_fid = int(row["file_id"])
            src_path = str(row["src_path"])
            if not include_tests and is_test_path(src_path):
                continue
            if not is_file_target and curr_depth == 0:
                imp_name = row["imported_name"]
                if imp_name and imp_name != "*" and imp_name != target_leaf and not is_test_path(src_path):
                    continue
            fid_to_row[src_fid] = (src_path, row["src_lines"])
            src_fnode = _upsert_node(
                node_drafts,
                _file_node(src_path, row["src_lines"], is_target=False, hop=next_depth),
            )
            if not is_file_target and curr_depth == 0 and target_sym_key is not None:
                dst_key = target_sym_key
            else:
                dst_fnode = _upsert_node(
                    node_drafts,
                    _file_node(curr_path, curr_lines, is_target=(curr_fid in seed_file_ids), hop=curr_depth),
                )
                dst_key = dst_fnode.key
            _add_edge(edge_drafts, src_fnode.key, dst_key, "imports", 1.0, int(row["line"]))
            if next_depth < file_best_depth.get(src_fid, depth + 1):
                file_best_depth[src_fid] = next_depth
                file_queue.append((src_fid, next_depth))

    return _finalize_graph(
        mode="impact",
        target=target,
        direction=effective_direction,
        depth=depth,
        max_nodes=max_nodes,
        max_edges=max_edges,
        node_drafts=node_drafts,
        edge_drafts=edge_drafts,
    )


def _build_hierarchy_graph(
    store: CodeMapStore,
    target: Optional[str],
    norm_target: Optional[str],
    direction: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
    min_confidence: float,
    include_tests: bool,
    include_external: bool,
) -> Dict[str, Any]:
    node_drafts: Dict[str, _NodeDraft] = {}
    edge_drafts: Dict[Tuple[str, str, str], _EdgeDraft] = {}

    if norm_target:
        file_row = _lookup_file(store, norm_target)
        if file_row is not None:
            seed_ids = [
                int(r["id"])
                for r in store.conn.execute(
                    "SELECT id FROM symbols WHERE file_id = ? ORDER BY start_line",
                    (int(file_row["id"]),),
                ).fetchall()
            ]
            if seed_ids:
                _traverse_symbol_edges(
                    store=store,
                    seed_ids=seed_ids,
                    allowed_kinds=("inherits", "implements"),
                    direction=direction,
                    depth=depth,
                    min_confidence=min_confidence,
                    include_tests=include_tests,
                    include_external=include_external,
                    node_drafts=node_drafts,
                    edge_drafts=edge_drafts,
                )
            # Drop isolated non-participating symbols from file scope so hierarchy stays clean
            connected: Set[str] = set()
            for e in edge_drafts.values():
                connected.add(e.source_key)
                connected.add(e.target_key)
            node_drafts = {k: v for k, v in node_drafts.items() if k in connected}
            return _finalize_graph(
                mode="hierarchy",
                target=target,
                direction=direction,
                depth=depth,
                max_nodes=max_nodes,
                max_edges=max_edges,
                node_drafts=node_drafts,
                edge_drafts=edge_drafts,
            )

        if not _has_dir_files(store, norm_target):
            matches = _resolve_symbol_spec(store, target or norm_target)
            if not matches:
                return _empty_payload(
                    mode="hierarchy",
                    target=target,
                    direction=direction,
                    depth=depth,
                    found=False,
                    ambiguous=False,
                )
            if len(matches) > 1:
                return _empty_payload(
                    mode="hierarchy",
                    target=target,
                    direction=direction,
                    depth=depth,
                    found=True,
                    ambiguous=True,
                    candidates=[_clean_candidate(m) for m in matches],
                )
            _traverse_symbol_edges(
                store=store,
                seed_ids=[int(matches[0]["id"])],
                allowed_kinds=("inherits", "implements"),
                direction=direction,
                depth=depth,
                min_confidence=min_confidence,
                include_tests=include_tests,
                include_external=include_external,
                node_drafts=node_drafts,
                edge_drafts=edge_drafts,
            )
            return _finalize_graph(
                mode="hierarchy",
                target=target,
                direction=direction,
                depth=depth,
                max_nodes=max_nodes,
                max_edges=max_edges,
                node_drafts=node_drafts,
                edge_drafts=edge_drafts,
            )

    # Repo-wide or directory-scoped hierarchy
    params: List[Any] = [min_confidence]
    dir_filter = ""
    if norm_target:
        src_clause, src_params = _path_prefix_clause("sf.path", norm_target)
        tgt_clause, tgt_params = _path_prefix_clause("tf.path", norm_target)
        dir_filter = f"AND ({src_clause} OR (tf.path IS NOT NULL AND {tgt_clause}))"
        params.extend(src_params)
        params.extend(tgt_params)

    rows = store.conn.execute(
        f"""
        SELECT e.source_symbol_id, e.target_symbol_id, e.target_name, e.receiver,
               e.kind, e.line, e.confidence,
               sf.path AS src_path,
               src.qualified_name AS src_qname, src.kind AS src_kind,
               src.start_line AS src_start, src.end_line AS src_end, src.signature AS src_sig,
               tf.path AS tgt_path,
               tgt.qualified_name AS tgt_qname, tgt.kind AS tgt_kind,
               tgt.start_line AS tgt_start, tgt.end_line AS tgt_end, tgt.signature AS tgt_sig
        FROM edges e
        JOIN files sf ON sf.id = e.file_id
        LEFT JOIN symbols src ON src.id = e.source_symbol_id
        LEFT JOIN symbols tgt ON tgt.id = e.target_symbol_id
        LEFT JOIN files tf ON tf.id = tgt.file_id
        WHERE e.is_extra_candidate = 0
          AND e.kind IN ('inherits', 'implements')
          AND (e.confidence >= ? OR e.target_symbol_id IS NULL)
          {dir_filter}
        ORDER BY e.confidence DESC, sf.path, e.line
        """,
        params,
    ).fetchall()

    for row in rows:
        src_path = str(row["src_path"])
        if not include_tests and is_test_path(src_path):
            continue
        if row["source_symbol_id"] is not None:
            src_node = _upsert_node(
                node_drafts,
                _symbol_node(
                    path=src_path,
                    qualified_name=str(row["src_qname"]),
                    kind=str(row["src_kind"]),
                    start_line=int(row["src_start"]),
                    end_line=int(row["src_end"]),
                    signature=str(row["src_sig"] or ""),
                    is_target=False,
                    hop=0,
                ),
            )
        else:
            src_node = _upsert_node(node_drafts, _module_node(src_path, hop=0))

        if row["target_symbol_id"] is not None:
            tgt_path = str(row["tgt_path"])
            if not include_tests and is_test_path(tgt_path):
                continue
            tgt_node = _upsert_node(
                node_drafts,
                _symbol_node(
                    path=tgt_path,
                    qualified_name=str(row["tgt_qname"]),
                    kind=str(row["tgt_kind"]),
                    start_line=int(row["tgt_start"]),
                    end_line=int(row["tgt_end"]),
                    signature=str(row["tgt_sig"] or ""),
                    is_target=False,
                    hop=0,
                ),
            )
            _add_edge(
                edge_drafts,
                src_node.key,
                tgt_node.key,
                str(row["kind"]),
                float(row["confidence"]),
                int(row["line"]),
            )
        elif include_external:
            ext_label = (
                f"{row['receiver']}.{row['target_name']}"
                if row["receiver"]
                else str(row["target_name"])
            )
            ext_node = _upsert_node(node_drafts, _external_node(ext_label, hop=1))
            _add_edge(
                edge_drafts,
                src_node.key,
                ext_node.key,
                str(row["kind"]),
                float(row["confidence"]),
                int(row["line"]),
                is_external_target=True,
            )

    return _finalize_graph(
        mode="hierarchy",
        target=target,
        direction=direction,
        depth=depth,
        max_nodes=max_nodes,
        max_edges=max_edges,
        node_drafts=node_drafts,
        edge_drafts=edge_drafts,
    )


def build_graph(
    store: CodeMapStore,
    target: Optional[str] = None,
    mode: str = "auto",
    direction: str = "both",
    depth: int = 2,
    max_nodes: int = 40,
    max_edges: int = 80,
    min_confidence: float = 0.0,
    include_tests: bool = True,
    collapse_dir: Optional[int] = None,
    include_external: bool = False,
) -> Dict[str, Any]:
    clamped_depth, clamped_nodes, clamped_edges, conf = _validate_inputs(
        mode=mode,
        direction=direction,
        depth=depth,
        max_nodes=max_nodes,
        max_edges=max_edges,
        min_confidence=min_confidence,
        collapse_dir=collapse_dir,
    )

    raw_target = target.strip() if target is not None else ""
    target_out: Optional[str] = None if (not raw_target or raw_target == ".") else raw_target
    norm_target = _normalize_prefix(target_out) if target_out else None

    if mode == "auto":
        if target_out is None:
            return _build_deps_graph(
                store=store,
                target=None,
                norm_target=None,
                direction=direction,
                depth=clamped_depth,
                max_nodes=clamped_nodes,
                max_edges=clamped_edges,
                include_tests=include_tests,
                collapse_dir=collapse_dir,
                include_external=include_external,
            )
        if norm_target and (_lookup_file(store, norm_target) is not None or _has_dir_files(store, norm_target)):
            return _build_deps_graph(
                store=store,
                target=target_out,
                norm_target=norm_target,
                direction=direction,
                depth=clamped_depth,
                max_nodes=clamped_nodes,
                max_edges=clamped_edges,
                include_tests=include_tests,
                collapse_dir=collapse_dir,
                include_external=include_external,
            )
        matches = _resolve_symbol_spec(store, target_out)
        if not matches:
            return _empty_payload(
                mode="calls",
                target=target_out,
                direction=direction,
                depth=clamped_depth,
                found=False,
                ambiguous=False,
            )
        if len(matches) > 1:
            return _empty_payload(
                mode="calls",
                target=target_out,
                direction=direction,
                depth=clamped_depth,
                found=True,
                ambiguous=True,
                candidates=[_clean_candidate(m) for m in matches],
            )
        return _build_calls_graph(
            store=store,
            target=target_out,
            norm_target=norm_target,
            direction=direction,
            depth=clamped_depth,
            max_nodes=clamped_nodes,
            max_edges=clamped_edges,
            min_confidence=conf,
            include_tests=include_tests,
            include_external=include_external,
            pre_resolved_symbol=matches[0],
        )

    if mode == "deps":
        return _build_deps_graph(
            store=store,
            target=target_out,
            norm_target=norm_target,
            direction=direction,
            depth=clamped_depth,
            max_nodes=clamped_nodes,
            max_edges=clamped_edges,
            include_tests=include_tests,
            collapse_dir=collapse_dir,
            include_external=include_external,
        )

    if mode == "calls":
        return _build_calls_graph(
            store=store,
            target=target_out,
            norm_target=norm_target,
            direction=direction,
            depth=clamped_depth,
            max_nodes=clamped_nodes,
            max_edges=clamped_edges,
            min_confidence=conf,
            include_tests=include_tests,
            include_external=include_external,
        )

    if mode == "impact":
        return _build_impact_graph(
            store=store,
            target=target_out,
            norm_target=norm_target,
            direction=direction,
            depth=clamped_depth,
            max_nodes=clamped_nodes,
            max_edges=clamped_edges,
            min_confidence=conf,
            include_tests=include_tests,
        )

    return _build_hierarchy_graph(
        store=store,
        target=target_out,
        norm_target=norm_target,
        direction=direction,
        depth=clamped_depth,
        max_nodes=clamped_nodes,
        max_edges=clamped_edges,
        min_confidence=conf,
        include_tests=include_tests,
        include_external=include_external,
    )


_MERMAID_ESCAPE_RE = re.compile(r'%%|[&"<>;]')
_MERMAID_ESCAPE_MAP: Dict[str, str] = {
    "%%": "#37;#37;",
    "&": "#amp;",
    '"': "#quot;",
    "<": "#lt;",
    ">": "#gt;",
    ";": "#59;",
}


def _escape_mermaid(text: str) -> str:
    cleaned = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return _MERMAID_ESCAPE_RE.sub(lambda m: _MERMAID_ESCAPE_MAP[m.group(0)], cleaned)


def _escape_dot(text: str) -> str:
    cleaned = text.replace("\r", "")
    cleaned = cleaned.replace("\\", "\\\\")
    cleaned = cleaned.replace('"', '\\"')
    cleaned = cleaned.replace("\n", "\\n")
    return cleaned


def _format_mermaid(payload: Dict[str, Any]) -> str:
    if not payload.get("found", True):
        return f"Target not found: '{payload.get('target')}'."
    if payload.get("ambiguous"):
        return _format_disambiguation(str(payload.get("target") or ""), payload.get("candidates", []))

    nodes: List[Dict[str, Any]] = payload.get("nodes", [])
    edges: List[Dict[str, Any]] = payload.get("edges", [])
    clusters: List[Dict[str, Any]] = payload.get("clusters", [])
    if not nodes:
        target_str = payload.get("target") or "."
        return f"Graph [{payload.get('mode')}] target={target_str}: (empty — {payload.get('caveat', STATIC_GRAPH_CAVEAT)})"

    nodes_by_id = {n["id"]: n for n in nodes}
    lines: List[str] = ["flowchart LR"]
    dual_cycle_targets: List[str] = []

    def _node_line(node: Dict[str, Any], indent: str) -> str:
        nid = node["id"]
        lbl = _escape_mermaid(str(node["label"]))
        cls = ""
        if node.get("is_target") and node.get("in_cycle"):
            cls = ":::target"
            dual_cycle_targets.append(nid)
        elif node.get("is_target"):
            cls = ":::target"
        elif node.get("in_cycle"):
            cls = ":::cycle"
        elif node.get("is_external"):
            cls = ":::external"
        return f'{indent}{nid}["{lbl}"]{cls}'

    clustered_ids: Set[str] = set()
    for cluster in clusters:
        cid = cluster["id"]
        clabel = _escape_mermaid(str(cluster["label"]))
        lines.append(f'  subgraph {cid}["{clabel}"]')
        for nid in cluster.get("node_ids", []):
            if nid in nodes_by_id:
                clustered_ids.add(nid)
                lines.append(_node_line(nodes_by_id[nid], "    "))
        lines.append("  end")

    for node in nodes:
        if node["id"] not in clustered_ids:
            lines.append(_node_line(node, "  "))

    cycle_edge_indices: List[int] = []
    for idx, edge in enumerate(edges):
        arrow = "-.->" if edge.get("heuristic") else "-->"
        raw_label = str(edge.get("label") or edge.get("kind") or "")
        if edge.get("heuristic") and not raw_label.startswith("~"):
            raw_label = "~" + raw_label
        elabel = _escape_mermaid(raw_label)
        if elabel:
            lines.append(f'  {edge["source"]} {arrow}|"{elabel}"| {edge["target"]}')
        else:
            lines.append(f'  {edge["source"]} {arrow} {edge["target"]}')
        if edge.get("in_cycle"):
            cycle_edge_indices.append(idx)

    for nid in dual_cycle_targets:
        lines.append(f"  class {nid} cycle")
    for idx in cycle_edge_indices:
        lines.append(f"  linkStyle {idx} stroke:#d32f2f,stroke-width:2px")

    lines.append("  classDef target fill:#e3f2fd,stroke:#1565c0,stroke-width:2px")
    lines.append("  classDef cycle fill:#ffebee,stroke:#d32f2f,stroke-width:2px")
    lines.append("  classDef external fill:#f5f5f5,stroke:#757575,stroke-dasharray:4 2")
    return "\n".join(lines)


def _format_text(payload: Dict[str, Any]) -> str:
    if not payload.get("found", True):
        return f"Target not found: '{payload.get('target')}'."
    if payload.get("ambiguous"):
        return _format_disambiguation(str(payload.get("target") or ""), payload.get("candidates", []))

    mode = payload.get("mode", "deps")
    target_str = payload.get("target") or "."
    stats = payload.get("stats", {})
    node_count = stats.get("node_count", len(payload.get("nodes", [])))
    edge_count = stats.get("edge_count", len(payload.get("edges", [])))
    cycle_count = stats.get("cycle_count", len(payload.get("cycles", [])))

    header = f"Graph [{mode}] target={target_str} ({node_count} nodes, {edge_count} edges, {cycle_count} cycles)"
    if payload.get("collapsed_dir_depth") is not None:
        header += f" [collapsed dir depth={payload['collapsed_dir_depth']}]"

    nodes: List[Dict[str, Any]] = payload.get("nodes", [])
    edges: List[Dict[str, Any]] = payload.get("edges", [])
    cycles: List[List[str]] = payload.get("cycles", [])

    if not nodes:
        return f"{header}\n  (empty — {payload.get('caveat', STATIC_GRAPH_CAVEAT)})"

    lines: List[str] = [header]
    nodes_by_id = {n["id"]: n for n in nodes}

    def _display_node(nid: str) -> str:
        n = nodes_by_id[nid]
        label = str(n["label"])
        tags: List[str] = []
        if n.get("is_target"):
            tags.append("target")
        if n.get("in_cycle"):
            tags.append("cycle")
        if n.get("is_external"):
            tags.append("external")
        if tags:
            return f"{label} [{' '.join(tags)}]"
        return label

    touched_nodes: Set[str] = set()
    if edges:
        edges_by_src: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for e in edges:
            edges_by_src[e["source"]].append(e)
            touched_nodes.add(e["source"])
            touched_nodes.add(e["target"])
        for src_id in [n["id"] for n in nodes if n["id"] in edges_by_src]:
            for e in edges_by_src[src_id]:
                arrow = "-.->" if e.get("heuristic") else "-->"
                raw_label = str(e.get("label") or e.get("kind") or "")
                if e.get("heuristic") and not raw_label.startswith("~"):
                    raw_label = "~" + raw_label
                cyc_suffix = " [cycle]" if e.get("in_cycle") else ""
                lines.append(
                    f"  {_display_node(e['source'])} {arrow} {_display_node(e['target'])} [{raw_label}]{cyc_suffix}"
                )

    isolated = [n for n in nodes if n["id"] not in touched_nodes]
    if isolated:
        lines.append("Nodes:")
        for n in isolated:
            lines.append(f"  {_display_node(n['id'])}")

    if cycles:
        lines.append("Cycles:")
        for comp in cycles:
            chain = " -> ".join(str(nodes_by_id[nid]["label"]) for nid in comp if nid in nodes_by_id)
            first_label = str(nodes_by_id[comp[0]]["label"]) if comp and comp[0] in nodes_by_id else ""
            lines.append(f"  {chain} -> {first_label}")

    if payload.get("truncated"):
        lines.append(
            f"Truncated: omitted {stats.get('omitted_nodes', 0)} nodes, {stats.get('omitted_edges', 0)} edges."
        )

    if mode in ("calls", "impact", "hierarchy") or not edges:
        lines.append(f"Note: {payload.get('caveat', STATIC_GRAPH_CAVEAT)}")

    return "\n".join(lines)


def _format_dot(payload: Dict[str, Any]) -> str:
    if not payload.get("found", True):
        return f"Target not found: '{payload.get('target')}'."
    if payload.get("ambiguous"):
        return _format_disambiguation(str(payload.get("target") or ""), payload.get("candidates", []))

    nodes: List[Dict[str, Any]] = payload.get("nodes", [])
    edges: List[Dict[str, Any]] = payload.get("edges", [])
    clusters: List[Dict[str, Any]] = payload.get("clusters", [])
    if not nodes:
        target_str = payload.get("target") or "."
        return f"Graph [{payload.get('mode')}] target={target_str}: (empty — {payload.get('caveat', STATIC_GRAPH_CAVEAT)})"

    nodes_by_id = {n["id"]: n for n in nodes}
    lines: List[str] = ["digraph codemap {", "  rankdir=LR;", "  node [shape=box];"]

    def _dot_node_line(node: Dict[str, Any], indent: str) -> str:
        attrs = [f'label="{_escape_dot(str(node["label"]))}"']
        if node.get("is_target"):
            attrs.extend(['style="filled"', 'fillcolor="#e3f2fd"', 'color="#1565c0"'])
        elif node.get("in_cycle"):
            attrs.extend(['style="filled"', 'fillcolor="#ffebee"', 'color="#d32f2f"'])
        elif node.get("is_external"):
            attrs.extend(['style="dashed"', 'color="#757575"'])
        if node.get("is_target") and node.get("in_cycle"):
            attrs.append('penwidth="2"')
            attrs.append('color="#d32f2f"')
        return f'{indent}{node["id"]} [{", ".join(attrs)}];'

    clustered_ids: Set[str] = set()
    for idx, cluster in enumerate(clusters):
        clabel = _escape_dot(str(cluster["label"]))
        lines.append(f"  subgraph cluster_{idx} {{")
        lines.append(f'    label="{clabel}";')
        for nid in cluster.get("node_ids", []):
            if nid in nodes_by_id:
                clustered_ids.add(nid)
                lines.append(_dot_node_line(nodes_by_id[nid], "    "))
        lines.append("  }")

    for node in nodes:
        if node["id"] not in clustered_ids:
            lines.append(_dot_node_line(node, "  "))

    for edge in edges:
        raw_label = str(edge.get("label") or edge.get("kind") or "")
        if edge.get("heuristic") and not raw_label.startswith("~"):
            raw_label = "~" + raw_label
        attrs = [f'label="{_escape_dot(raw_label)}"']
        if edge.get("heuristic"):
            attrs.append("style=dashed")
        if edge.get("in_cycle"):
            attrs.append('color="#d32f2f"')
        lines.append(f'  {edge["source"]} -> {edge["target"]} [{", ".join(attrs)}];')

    lines.append("}")
    return "\n".join(lines)


def format_graph(payload: Dict[str, Any], fmt: str = "mermaid") -> str:
    if fmt not in VALID_FORMATS:
        raise CodeMapError(f"Invalid graph format '{fmt}'. Choose from: {', '.join(sorted(VALID_FORMATS))}.")
    if fmt == "json":
        return json.dumps(payload, indent=2)
    if fmt == "html":
        from codemap.graph_html import format_html

        return format_html(payload)
    if fmt == "text":
        return _format_text(payload)
    if fmt == "dot":
        return _format_dot(payload)
    return _format_mermaid(payload)
