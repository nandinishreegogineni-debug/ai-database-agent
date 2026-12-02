"""EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) analyser.

Turns a raw plan into
  * metrics      - execution/planning time, buffers, cache hit %, temp I/O, JIT, WAL ...
  * nodes        - a flat, UI-friendly plan tree with inclusive/exclusive time per node
  * findings     - detected performance problems with severity + concrete recommendations
  * scan_info    - per relation: how it was accessed and which columns were filtered (feeds the index advisor)
Works with estimate-only plans too (ANALYZE off), using planner numbers.
"""
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any

SEV_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}
BLOCK = 8192


@dataclass
class Finding:
    code: str
    severity: str
    title: str
    detail: str
    recommendation: str
    node_id: int | None = None
    relation: str | None = None
    columns: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class PlanNode:
    id: int
    depth: int
    parent: int | None
    node_type: str
    label: str
    relation: str | None
    alias: str | None
    index_name: str | None
    est_rows: float
    est_cost: float
    act_rows: float | None
    loops: float | None
    total_ms: float | None       # inclusive wall time (approx, loop-adjusted)
    self_ms: float | None        # exclusive
    self_pct: float | None
    raw: dict = field(repr=False, default_factory=dict)

    def as_dict(self) -> dict:
        d = asdict(self)
        d.pop("raw")
        keep = ("Filter", "Index Cond", "Hash Cond", "Merge Cond", "Join Filter", "Recheck Cond", "Sort Key",
                "Sort Method", "Sort Space Used", "Sort Space Type", "Group Key", "Strategy", "Join Type",
                "Rows Removed by Filter", "Rows Removed by Join Filter", "Hash Batches", "Peak Memory Usage",
                "Workers Planned", "Workers Launched", "Heap Fetches", "Lossy Heap Blocks", "Shared Hit Blocks",
                "Shared Read Blocks", "Temp Written Blocks", "Disk Usage", "Subplan Name", "CTE Name",
                "Parent Relationship")
        d["details"] = {k: self.raw[k] for k in keep if k in self.raw}
        return d


class PlanAnalysis:
    def __init__(self, doc: dict, table_rows: dict[str, int] | None = None):
        """doc: one EXPLAIN JSON document; table_rows: {'schema.table': est_rows} for context."""
        self.doc = doc
        self.table_rows = table_rows or {}
        self.root = doc["Plan"]
        self.analyzed = "Actual Total Time" in self.root
        self.nodes: list[PlanNode] = []
        self.findings: list[Finding] = []
        self.scan_info: dict[str, dict] = {}
        self._flatten(self.root, 0, None, 1.0)
        self._exclusive_times()
        self.metrics = self._metrics()
        self._detect()
        self.findings.sort(key=lambda f: (SEV_ORDER.get(f.severity, 9), f.code))

    # ------------------------------------------------------------------ tree
    def _flatten(self, n: dict, depth: int, parent: int | None, par_div: float) -> None:
        nid = len(self.nodes)
        nt = n["Node Type"]
        rel = n.get("Relation Name")
        schema = n.get("Schema")
        fqrel = f"{schema}.{rel}" if rel and schema else rel
        label = nt
        if n.get("Strategy") and nt == "Aggregate":
            label = f"{n['Strategy'].replace('Hashed', 'Hash').replace('Plain', '')} Aggregate".strip()
        if n.get("Join Type") and "Join" in nt or nt == "Nested Loop":
            label += f" ({n.get('Join Type', '')})"
        if n.get("Index Name"):
            label += f" using {n['Index Name']}"
        if rel:
            label += f" on {fqrel}" + (f" {n['Alias']}" if n.get("Alias") and n["Alias"] != rel else "")
        if n.get("CTE Name"):
            label += f" on {n['CTE Name']}"
        if n.get("Subplan Name"):
            label = f"[{n['Subplan Name']}] " + label

        # parallel: rows/time are averages over (workers + leader); don't multiply by those loops
        div = par_div
        if nt in ("Gather", "Gather Merge"):
            div = float((n.get("Workers Launched") or 0) + 1)
        loops = n.get("Actual Loops")
        eff_loops = None
        if loops is not None:
            eff_loops = max(loops / div, 1.0) if div > 1 else float(loops)
        total_ms = None
        if self.analyzed and n.get("Actual Total Time") is not None:
            total_ms = n["Actual Total Time"] * (eff_loops or 1)
        self.nodes.append(PlanNode(
            id=nid, depth=depth, parent=parent, node_type=nt, label=label, relation=fqrel, alias=n.get("Alias"),
            index_name=n.get("Index Name"), est_rows=n.get("Plan Rows", 0), est_cost=n.get("Total Cost", 0.0),
            act_rows=n.get("Actual Rows"), loops=loops, total_ms=total_ms, self_ms=None, self_pct=None, raw=n))
        for ch in n.get("Plans", []) or []:
            self._flatten(ch, depth + 1, nid, div)

    def _exclusive_times(self) -> None:
        if not self.analyzed:
            return
        children: dict[int, list[PlanNode]] = {}
        for nd in self.nodes:
            if nd.parent is not None:
                children.setdefault(nd.parent, []).append(nd)
        total = self.doc.get("Execution Time") or (self.nodes[0].total_ms or 0) or 1e-9
        for nd in self.nodes:
            kids = sum((c.total_ms or 0) for c in children.get(nd.id, [])
                       if c.raw.get("Parent Relationship") != "InitPlan")
            nd.self_ms = max((nd.total_ms or 0) - kids, 0.0)
            nd.self_pct = round(100.0 * nd.self_ms / total, 1) if total else None

    # ------------------------------------------------------------------ metrics
    def _metrics(self) -> dict:
        r = self.root
        m: dict[str, Any] = {
            "analyzed": self.analyzed,
            "total_cost": r.get("Total Cost"),
            "estimated_rows": r.get("Plan Rows"),
            "planning_ms": self.doc.get("Planning Time"),
            "execution_ms": self.doc.get("Execution Time"),
            "actual_rows": r.get("Actual Rows"),
            "node_count": len(self.nodes),
        }
        if self.analyzed:
            hit, read = r.get("Shared Hit Blocks", 0), r.get("Shared Read Blocks", 0)
            m.update({
                "shared_hit_blocks": hit, "shared_read_blocks": read,
                "cache_hit_pct": round(100.0 * hit / (hit + read), 2) if hit + read else None,
                "data_touched_mb": round((hit + read) * BLOCK / 1048576, 1),
                "temp_written_mb": round(r.get("Temp Written Blocks", 0) * BLOCK / 1048576, 1),
                "io_read_ms": r.get("I/O Read Time"),
                "wal_bytes": r.get("WAL Bytes"),
            })
        jit = self.doc.get("JIT")
        if jit:
            m["jit_ms"] = round((jit.get("Timing") or {}).get("Total", 0), 2)
            m["jit_functions"] = jit.get("Functions")
        m["seq_scans"] = sorted({n.relation for n in self.nodes if n.node_type == "Seq Scan" and n.relation})
        m["indexes_used"] = sorted({n.index_name for n in self.nodes if n.index_name})
        if self.analyzed:
            worst = [n for n in self.nodes if n.act_rows is not None and n.loops
                     and not (n.est_rows > n.act_rows and self._has_ancestor(n, ("Limit",)))]
            if worst:
                q = max(worst, key=lambda n: _ratio(n.est_rows, n.act_rows))
                m["worst_misestimate"] = {"node": q.label, "estimated": q.est_rows, "actual": q.act_rows,
                                          "factor": round(_ratio(q.est_rows, q.act_rows), 1)}
        return m

    # ------------------------------------------------------------------ detection
    def _rel_rows(self, nd: PlanNode) -> float:
        if nd.relation and nd.relation in self.table_rows:
            return float(self.table_rows[nd.relation])
        if self.analyzed and nd.act_rows is not None:
            return (nd.act_rows + nd.raw.get("Rows Removed by Filter", 0)) * max(nd.loops or 1, 1)
        return nd.est_rows

    def _has_ancestor(self, nd: PlanNode, types: tuple[str, ...]) -> bool:
        p = nd.parent
        while p is not None:
            if self.nodes[p].node_type in types:
                return True
            p = self.nodes[p].parent
        return False

    def _filter_columns(self, nd: PlanNode, text: str | None) -> tuple[list[str], list[str]]:
        """Columns of this node's relation referenced in a condition string, plus those wrapped
        in a function/cast (non-sargable)."""
        if not text or not nd.alias:
            return [], []
        a = re.escape(nd.alias)
        cols = list(dict.fromkeys(re.findall(rf'\b{a}\.("?[A-Za-z_][A-Za-z0-9_$]*"?)', text)))
        wrapped = set(re.findall(rf'\b[a-z_]+\((?:[^()]*?\b)?{a}\.([A-Za-z_][A-Za-z0-9_]*)', text, re.I))
        wrapped |= set(re.findall(rf'\({a}\.([A-Za-z_][A-Za-z0-9_]*)\)::', text))
        return [c.strip('"') for c in cols], sorted(wrapped)

    def _detect(self) -> None:
        exe = self.doc.get("Execution Time") or 0
        F = self.findings.append
        for nd in self.nodes:
            raw = nd.raw
            nt = nd.node_type
            # -------- scans
            if nd.relation and nt in ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan"):
                info = self.scan_info.setdefault(nd.relation, {"access": set(), "filter_cols": set(),
                                                               "nonsargable_cols": set(), "aliases": set()})
                info["access"].add(nt)
                if nd.alias:
                    info["aliases"].add(nd.alias)
                fcols, wrapped = self._filter_columns(nd, raw.get("Filter"))
                info["filter_cols"].update(fcols)
                info["nonsargable_cols"].update(wrapped)

            if nt == "Seq Scan" and nd.relation:
                rel_rows = self._rel_rows(nd)
                fcols, wrapped = self._filter_columns(nd, raw.get("Filter"))
                loops = nd.loops or 1
                if self.analyzed:
                    kept = (nd.act_rows or 0) * loops
                    removed = raw.get("Rows Removed by Filter", 0) * loops
                    scanned = kept + removed
                else:
                    scanned = rel_rows
                    kept = nd.est_rows
                    removed = max(scanned - kept, 0)
                frac_removed = removed / scanned if scanned else 0
                if raw.get("Filter") and scanned >= 20000 and frac_removed >= 0.8:
                    sev = "high" if frac_removed >= 0.95 or (nd.self_pct or 0) >= 30 else "medium"
                    rec = f"Add an index on {nd.relation}({', '.join(fcols) or '...'}) - see the index advisor for the verified best column order."
                    if wrapped:
                        rec += (f" Column(s) {', '.join(wrapped)} are wrapped in a function/cast, which prevents index use: "
                                "rewrite as a range on the raw column or create an expression index.")
                    F(Finding("SEQ_SCAN_FILTER", sev,
                              f"Full scan of {nd.relation} discards {frac_removed:.0%} of rows",
                              f"Read {int(scanned):,} rows to keep {int(kept):,}. Filter: {raw.get('Filter')}",
                              rec, nd.id, nd.relation, fcols))
                elif loops > 1 and rel_rows >= 5000 and self.analyzed and not raw.get("Parallel Aware"):
                    F(Finding("SEQ_SCAN_IN_LOOP", "high", f"{nd.relation} is fully scanned {int(loops):,} times",
                              "A sequential scan sits on the inner side of a nested loop.",
                              "Index the join column on this table or let the planner choose a hash join "
                              "(check row estimates / ANALYZE).", nd.id, nd.relation, fcols))
                elif not raw.get("Filter") and rel_rows >= 500000 and (nd.self_pct or 0) >= 30:
                    F(Finding("FULL_SCAN_HOTSPOT", "info",
                              f"Unfiltered scan of {nd.relation} is {nd.self_pct}% of runtime",
                              f"The query reads all ~{int(rel_rows):,} rows of {nd.relation}.",
                              "If this runs often: filter earlier, pre-aggregate in a materialized view, "
                              "use a covering index for an index-only scan, or partition by date.",
                              nd.id, nd.relation))

            # -------- misestimates (report only the node that INTRODUCES the error)
            if self.analyzed and nd.act_rows is not None and nd.loops:
                ratio = _ratio(nd.est_rows, nd.act_rows)
                kids = [c for c in self.nodes if c.parent == nd.id and c.act_rows is not None]
                inherited = any(_ratio(c.est_rows, c.act_rows) * 3 >= ratio for c in kids)
                early_stop = nd.est_rows > (nd.act_rows or 0) and self._has_ancestor(nd, ("Limit",))
                if ratio >= 10 and max(nd.est_rows, nd.act_rows) >= 1000 and not inherited and not early_stop:
                    under = nd.act_rows > nd.est_rows
                    fcols, wrapped = self._filter_columns(nd, raw.get("Filter") or raw.get("Index Cond"))
                    rec = f"Run ANALYZE {nd.relation};" if nd.relation else "Refresh statistics with ANALYZE;"
                    if wrapped:
                        rec += (f" the estimate is poor because {', '.join(wrapped)} is wrapped in a function "
                                "(planner falls back to a default selectivity) - make the predicate sargable.")
                    elif len(fcols) >= 2:
                        rec += (f" columns {', '.join(fcols)} look correlated: CREATE STATISTICS ON "
                                f"{', '.join(fcols)} FROM {nd.relation}; then ANALYZE.")
                    else:
                        rec += " consider ALTER TABLE ... ALTER COLUMN ... SET STATISTICS 1000 for skewed columns."
                    F(Finding("ROW_MISESTIMATE", "medium" if ratio < 100 else "high",
                              f"Row estimate off by {ratio:.0f}x at {nd.label}",
                              f"Planner expected {nd.est_rows:,.0f} rows per loop but got {nd.act_rows:,.0f} "
                              f"({'under' if under else 'over'}-estimate). Bad estimates lead to wrong join "
                              "algorithms and memory sizing.", rec, nd.id, nd.relation, fcols))

            # -------- memory spills
            spill_kb = 0
            if raw.get("Sort Space Type") == "Disk":
                spill_kb = raw.get("Sort Space Used", 0)
            for w in raw.get("Workers", []) or []:
                if w.get("Sort Space Type") == "Disk":
                    spill_kb = max(spill_kb, w.get("Sort Space Used", 0))
            if spill_kb:
                need = _pow2_mb(spill_kb * 2.5 / 1024)
                F(Finding("SORT_SPILL", "high" if spill_kb > 50000 else "medium",
                          f"Sort spilled {spill_kb / 1024:.1f} MB to disk",
                          f"Sort key: {', '.join(raw.get('Sort Key', []))}. External merge sort is slow.",
                          f"Raise work_mem for this query (SET LOCAL work_mem = '{need}MB') or provide the order "
                          "with an index matching the sort key / ORDER BY + LIMIT.", nd.id))
            if (raw.get("Hash Batches") or 1) > 1:
                F(Finding("HASH_SPILL", "medium", f"Hash table spilled into {raw['Hash Batches']} batches",
                          f"Peak memory {raw.get('Peak Memory Usage', '?')} kB; original batches "
                          f"{raw.get('Original Hash Batches', '?')}.",
                          "Increase work_mem or hash_mem_multiplier, or reduce the hashed input (filter / select fewer columns).",
                          nd.id))
            if raw.get("Disk Usage") or (raw.get("HashAgg Batches") or 1) > 1:
                F(Finding("HASHAGG_SPILL", "medium", "Hash aggregate spilled to disk",
                          f"Disk usage {raw.get('Disk Usage', '?')} kB, batches {raw.get('HashAgg Batches', '?')}.",
                          "Increase work_mem / hash_mem_multiplier for this query.", nd.id))
            if raw.get("Lossy Heap Blocks"):
                F(Finding("BITMAP_LOSSY", "low", "Bitmap heap scan became lossy",
                          f"{raw['Lossy Heap Blocks']:,} lossy blocks forced rechecks.",
                          "Increase work_mem so the bitmap stays exact.", nd.id, nd.relation))

            # -------- joins / loops
            if nt == "Nested Loop" and self.analyzed:
                kids = [c for c in self.nodes if c.parent == nd.id]
                if len(kids) == 2 and (kids[1].loops or 0) >= 1000 and (nd.self_pct or 0) + (kids[1].self_pct or 0) >= 20:
                    F(Finding("NESTED_LOOP_HEAVY", "medium",
                              f"Nested loop executes its inner side {int(kids[1].loops):,} times",
                              f"Inner: {kids[1].label}.",
                              "Make sure the inner side is an index lookup on the join key; if the outer row count "
                              "is underestimated, fix statistics so a hash join is chosen.", nd.id))
            if raw.get("Rows Removed by Join Filter", 0) * (nd.loops or 1) >= 100000:
                F(Finding("JOIN_FILTER", "medium", "Join filter throws away many row pairs",
                          f"{raw['Rows Removed by Join Filter'] * (nd.loops or 1):,.0f} pairs removed by: {raw.get('Join Filter')}",
                          "Express the join as equality conditions (so hash/merge join can be used) or pre-filter inputs.",
                          nd.id))
            if raw.get("Parent Relationship") == "SubPlan" and (nd.loops or 0) >= 1000:
                F(Finding("CORRELATED_SUBPLAN", "high", f"Correlated subquery executed {int(nd.loops):,} times",
                          f"{nd.label} runs once per outer row.",
                          "Rewrite as a JOIN / LEFT JOIN LATERAL with pre-aggregation, or EXISTS.", nd.id))

            # -------- other
            if nt == "Index Only Scan" and raw.get("Heap Fetches", 0) > max(1000, 0.1 * (nd.act_rows or 0) * (nd.loops or 1)):
                F(Finding("HEAP_FETCHES", "low", f"Index-only scan on {nd.relation} still visits the heap",
                          f"{raw['Heap Fetches']:,} heap fetches: the visibility map is stale.",
                          f"VACUUM {nd.relation}; (or tune autovacuum for it).", nd.id, nd.relation))
            if nt in ("Gather", "Gather Merge") and "Workers Launched" in raw and \
                    raw["Workers Launched"] < raw.get("Workers Planned", 0):
                F(Finding("PARALLEL_SHORTFALL", "low", "Fewer parallel workers launched than planned",
                          f"{raw.get('Workers Launched')} of {raw.get('Workers Planned')} workers started.",
                          "Increase max_parallel_workers / max_worker_processes or reduce concurrent parallel queries.", nd.id))
            if self.analyzed and exe and nd.self_pct and nd.self_pct >= 40 and nd.node_type not in ("Seq Scan",):
                F(Finding("HOTSPOT", "info", f"{nd.label} takes {nd.self_pct}% of runtime",
                          f"Exclusive time {nd.self_ms:.1f} ms.", "Focus tuning effort on this step.", nd.id, nd.relation))

        # -------- whole-plan checks
        jit = self.doc.get("JIT")
        if jit and exe:
            jt = (jit.get("Timing") or {}).get("Total", 0)
            if jt > 50 and jt > 0.1 * exe:
                F(Finding("JIT_OVERHEAD", "medium", f"JIT compilation took {jt:.0f} ms ({100 * jt / exe:.0f}% of runtime)",
                          f"{jit.get('Functions')} functions compiled.",
                          "For short queries SET jit = off (or raise jit_above_cost)."))
        plan_ms = self.doc.get("Planning Time") or 0
        if plan_ms > 50 and exe and plan_ms > exe:
            F(Finding("PLANNING_SLOW", "low", f"Planning ({plan_ms:.0f} ms) is slower than execution",
                      "Many joins/partitions or huge IN lists inflate planning.",
                      "Use prepared statements, reduce join_collapse_limit, or simplify the query."))
        m = self.metrics
        if self.analyzed and (m.get("shared_read_blocks") or 0) > 10000 and (m.get("cache_hit_pct") or 100) < 80:
            F(Finding("IO_BOUND", "info", f"Only {m['cache_hit_pct']}% of pages were in shared_buffers",
                      f"{m['shared_read_blocks'] * BLOCK / 1048576:.0f} MB read from disk/OS cache.",
                      "A re-run is usually faster (warm cache). Persistent misses: shrink the data read "
                      "(indexes, covering indexes, narrower rows) or increase shared_buffers."))

        for info in self.scan_info.values():
            for k in ("access", "filter_cols", "nonsargable_cols", "aliases"):
                info[k] = sorted(info[k])

    # ------------------------------------------------------------------ output
    def text_tree(self, max_nodes: int = 60) -> str:
        """Compact plan rendering for LLM prompts."""
        out = []
        for nd in self.nodes[:max_nodes]:
            s = "  " * nd.depth + "-> " + nd.label
            if self.analyzed and nd.act_rows is not None:
                s += f"  [est {nd.est_rows:,.0f} / act {nd.act_rows:,.0f} rows x{nd.loops or 1:g}, self {nd.self_ms or 0:.1f} ms]"
            else:
                s += f"  [est {nd.est_rows:,.0f} rows, cost {nd.est_cost:,.0f}]"
            for k in ("Filter", "Index Cond", "Hash Cond", "Join Filter", "Sort Key", "Sort Space Type"):
                if k in nd.raw:
                    s += f" {k}: {nd.raw[k]}"
            out.append(s)
        return "\n".join(out)

    def as_dict(self) -> dict:
        return {
            "metrics": self.metrics,
            "findings": [f.as_dict() for f in self.findings],
            "nodes": [n.as_dict() for n in self.nodes],
            "scan_info": self.scan_info,
        }


def _ratio(est: float, act: float) -> float:
    est, act = max(est or 0, 1), max(act or 0, 1)
    return max(est, act) / min(est, act)


def _pow2_mb(mb: float) -> int:
    mb = max(mb, 8)
    return int(2 ** math.ceil(math.log2(mb)))
