#!/usr/bin/env python3
"""Command-line interface for the AI DB Tuning Agent.

  python cli.py check                         # verify the DB role is read-only + extensions
  python cli.py ask "top 5 countries by revenue in 2025"
  python cli.py tune "SELECT ... "            # or --file query.sql
  python cli.py chat                          # interactive DBA agent (tool use)
  python cli.py workload --limit 10
  python cli.py health
  python cli.py adduser alice --role analyst  # app users (only they can log in to the web UI)
  python cli.py serve --port 8000
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys


def _agent():
    from agent.core import DBTuningAgent
    return DBTuningAgent()


def _out(obj, as_json: bool, renderer) -> None:
    from agent.db import jsonable
    print(json.dumps(jsonable(obj), indent=2) if as_json else renderer(obj))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles: never crash on non-ASCII output
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="AI DB Tuning Agent (read-only)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check", help="verify read-only role, extensions and LLM config")
    sub.add_parser("llm-check", help="test the configured AI models (Ollama / Gemini) with a tiny request")
    p = sub.add_parser("ask", help="English question -> SQL -> run -> analyse -> tune")
    p.add_argument("question")
    p.add_argument("--no-exec", action="store_true")
    p.add_argument("--no-tune", action="store_true")
    p.add_argument("--force", action="store_true", help="bypass the cost firewall")
    p.add_argument("--pii", action="store_true", help="do not mask PII columns")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("tune", help="analyse and tune a SQL query")
    p.add_argument("sql", nargs="?")
    p.add_argument("--file")
    p.add_argument("--no-exec", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("chat", help="interactive DBA chat agent")
    p.add_argument("--analyst", action="store_true", help="restrict to analyst tools")
    p = sub.add_parser("workload", help="pg_stat_statements analysis")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--order-by", default="total", choices=["total", "mean", "calls", "io", "temp"])
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("health", help="database health check")
    p.add_argument("--json", action="store_true")
    sub.add_parser("schema", help="print the schema as the LLM sees it")
    p = sub.add_parser("adduser", help="create/update an app user")
    p.add_argument("username")
    p.add_argument("--role", choices=["analyst", "dba"], default="analyst")
    p.add_argument("--pii", action="store_true", help="allow seeing unmasked PII")
    p.add_argument("--password", help="(prompted if omitted)")
    sub.add_parser("users", help="list app users")
    p = sub.add_parser("disable", help="disable an app user")
    p.add_argument("username")
    p = sub.add_parser("serve", help="run the web UI / API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    a = ap.parse_args()

    from agent import report
    from agent.config import settings

    if a.cmd in ("adduser", "users", "disable"):
        from agent.auth import UserStore
        us = UserStore(settings.users_file)
        if a.cmd == "adduser":
            pw = a.password or getpass.getpass(f"Password for {a.username}: ")
            us.upsert(a.username, pw, a.role, a.pii)
            print(f"user '{a.username}' saved with role {a.role}{' (PII access)' if a.pii else ''} -> {settings.users_file}")
        elif a.cmd == "users":
            for u in us.list():
                print(u)
        else:
            us.set_active(a.username, False)
            print(f"user '{a.username}' disabled")
        return 0

    if a.cmd == "llm-check":
        import time
        from agent.llm import FallbackLLM, LLMError, build_llms
        llms, errors = build_llms(settings)
        ok = True
        for name, err in errors.items():
            ok = False
            print(f"[FAIL] {name}: {err}")
        for name, p in llms.items():
            if name == "auto":
                continue
            t0 = time.time()
            try:
                r = p.chat("You are a health check. Reply with the single word OK.",
                           [{"role": "user", "content": "ping"}], max_tokens=512)
                print(f"[ OK ] {name}: {p.describe()} answered {r.text.strip()[:30]!r} in {time.time() - t0:.1f}s"
                      f" | tool calling: {'yes' if p.supports_tools else 'NO (chat tab will use the SQL pipeline)'}")
            except LLMError as e:
                ok = False
                print(f"[FAIL] {name}: {e}")
        if "auto" in llms:
            a_ = llms["auto"]
            print(f"\nDefault ('auto'): {a_.describe()}" +
                  ("  (falls back automatically)" if isinstance(a_, FallbackLLM) else ""))
        else:
            print("\nNo AI model is usable - English questions and chat are disabled (SQL tuning still works).")
        return 0 if ok and llms else 1

    if a.cmd == "serve":
        import uvicorn
        uvicorn.run("app.server:app", host=a.host, port=a.port)
        return 0

    ag = _agent()
    try:
        if a.cmd == "check":
            st = ag.status()
            print(json.dumps({k: st[k] for k in ("database", "readonly_role", "llm", "llm_error", "llm_tool_use",
                                                 "extensions", "tables")}, indent=2, default=str))
            return 0 if st["readonly_role"]["ok"] else 2
        if a.cmd == "ask":
            r = ag.ask(a.question, execute=not a.no_exec, tune=not a.no_tune, pii_access=a.pii, force=a.force)
            _out(r, a.json, report.render_analysis)
        elif a.cmd == "tune":
            sql = open(a.file).read() if a.file else (a.sql or sys.stdin.read())
            r = ag.analyze_sql(sql, execute=not a.no_exec, force=a.force)
            _out(r, a.json, report.render_analysis)
        elif a.cmd == "workload":
            _out(ag.workload_report(a.limit, a.order_by), a.json, report.render_workload)
        elif a.cmd == "health":
            _out(ag.health_report(), a.json, report.render_health)
        elif a.cmd == "schema":
            print(ag.schema.render(list(ag.schema.tables().values())))
        elif a.cmd == "chat":
            msgs: list[dict] = []
            print("DBA agent (read-only). Ctrl-D to exit.")
            while True:
                try:
                    q = input("\nyou> ").strip()
                except EOFError:
                    break
                if not q:
                    continue
                msgs.append({"role": "user", "content": q})
                r = ag.chat(msgs, dba=not a.analyst)
                for t in r.get("trace", []):
                    print(f"  · {t['tool']}({json.dumps(t['args'])[:120]}) {t['ms']} ms")
                ans = r.get("answer") or r.get("error") or ""
                print(f"\nagent> {ans}")
                msgs.append({"role": "assistant", "content": ans})
    finally:
        ag.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
