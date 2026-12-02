"""Plain-text / markdown rendering of agent results (used by the CLI)."""
from __future__ import annotations


def _n(v, d=1):
    if v is None:
        return "-"
    return f"{v:,.{d}f}" if isinstance(v, float) else (f"{v:,}" if isinstance(v, int) else str(v))


def render_table(columns: list[str], rows: list[list], max_rows: int = 20, max_width: int = 28) -> str:
    if not columns:
        return "(no columns)"
    cells = [[str(c) for c in columns]] + [["null" if v is None else str(v) for v in r] for r in rows[:max_rows]]
    cells = [[c if len(c) <= max_width else c[: max_width - 1] + "…" for c in row] for row in cells]
    w = [max(len(row[i]) for row in cells) for i in range(len(columns))]
    line = "+".join("-" * (x + 2) for x in w)
    out = [" | ".join(c.ljust(w[i]) for i, c in enumerate(cells[0])), line]
    out += [" | ".join(c.ljust(w[i]) for i, c in enumerate(r)) for r in cells[1:]]
    if len(rows) > max_rows:
        out.append(f"... {len(rows) - max_rows} more rows")
    return "\n".join(out)


def render_analysis(r: dict) -> str:
    L: list[str] = []
    st = r.get("status")
    if st == "clarification":
        return f"? Clarification needed: {r['clarification']}"
    if st == "blocked":
        return f"BLOCKED: {r.get('error')}"
    if st == "error" and not r.get("performance"):
        return f"ERROR: {r.get('error')}"
    g = r.get("generation")
    if g:
        L.append(f"## Generated SQL  ({g.get('llm')}, {g.get('attempts')} attempt(s))")
        if g.get("explanation"):
            L.append(g["explanation"])
        if g.get("assumptions"):
            L.append("Assumptions: " + "; ".join(g["assumptions"]))
    else:
        L.append("## SQL")
    L += ["```sql", r["sql"], "```"]
    if r.get("cost_firewall"):
        L.append("!! " + r["cost_firewall"]["message"])
    for e in r.get("errors", []):
        L.append(f"!! {e}")
    res = r.get("result")
    if res:
        L.append(f"\n## Results  ({res['row_count']} rows{' - truncated' if res['truncated'] else ''}, {_n(res['elapsed_ms'])} ms)")
        if (res.get("masking") or {}).get("masked_columns"):
            L.append("PII masked: " + ", ".join(res["masking"]["masked_columns"]))
        L.append(render_table(res["columns"], res["rows"]))
    p = r.get("performance")
    if p:
        m = p["metrics"]
        L.append(f"\n## Performance  grade {p['grade']} ({p['score']}/100)")
        L.append(f"execution {_n(m.get('execution_ms'))} ms | planning {_n(m.get('planning_ms'))} ms | cost {_n(m.get('total_cost'))} | "
                 f"rows {_n(m.get('actual_rows', m.get('estimated_rows')))} | cache hit {_n(m.get('cache_hit_pct'))}% | "
                 f"temp {_n(m.get('temp_written_mb'))} MB")
        for f in p["findings"] + p["lint"]:
            L.append(f"  [{f['severity'].upper():6}] {f['title']}\n           -> {f['recommendation']}")
        L.append("\nPlan:\n" + p["plan_text"])
    t = r.get("tuning")
    if t:
        L.append("\n## Tuning recommendations (nothing was changed - review and apply)")
        if t.get("ai_summary"):
            L.append("AI diagnosis: " + t["ai_summary"])
        for rec in r.get("recommendations", []):
            L.append(f"\n#{rec['priority']} [{rec['type']}{', verified' if rec['verified'] else ''}] {rec['title']}")
            L.append(f"   impact: {rec.get('impact')}")
            L.append("   " + rec["action"].replace("\n", "\n   "))
        if not r.get("recommendations"):
            L.append("No change worth making was found.")
        for x in t.get("rewrites", []):
            if not x.get("accepted"):
                L.append(f"\n(rejected {x.get('source')} rewrite: {x.get('verdict')})")
    if r.get("timings_ms"):
        L.append("\ntimings: " + ", ".join(f"{k} {v} ms" for k, v in r["timings_ms"].items()))
    return "\n".join(L)


def render_health(h: dict) -> str:
    L = [f"Health score: {h['score']}/100  ({h['overview']['database']}, {h['overview']['size']})"]
    for c in h["checks"]:
        L.append(f"  [{c['status'].upper():7}] {c['check']}: {c['summary']}")
        if c.get("recommendation"):
            L.append(f"            -> {c['recommendation']}")
    return "\n".join(L)


def render_workload(w: dict) -> str:
    if not w.get("available"):
        return w.get("note", "workload analysis unavailable")
    L = ["## Workload-wide index recommendations"]
    for i, x in enumerate(w["workload_index_recommendations"], 1):
        L.append(f"#{i} {x['ddl']}   (helps {len(x['queries'])} queries, ~{x['weighted_exec_ms']:,.0f} ms of recorded time)")
    L.append("\n## Top statements")
    for i, q in enumerate(w["top_queries"], 1):
        L.append(f"\n#{i} {q.get('pct_total_time')}% of time | {q['calls']} calls | mean {q['mean_exec_time']} ms")
        L.append("   " + q["query"][:300].replace("\n", " "))
        for f in (q.get("plan") or {}).get("findings", []) + q.get("lint", []):
            L.append(f"   [{f['severity']}] {f['title']}")
        for x in (q.get("index_advice") or {}).get("recommended") or []:
            gain = x.get("gain_pct_alone")
            L.append(f"   -> {x['ddl']}  " + (f"(-{gain}% cost)" if gain is not None else "(heuristic, not verified)"))
        if q.get("analysis_note"):
            L.append("   note: " + q["analysis_note"])
    return "\n".join(L)
