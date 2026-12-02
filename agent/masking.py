"""PII masking for query results.

Two independent nets:
  1. Column lineage (sqlglot): every output column whose value is derived from a PII source column
     (e.g. customers.email, even through aliases / CTEs / functions) is masked.
  2. Value patterns: any string that looks like an e-mail address or phone number is masked,
     whatever column it came from.
Users with pii_access=True see raw values.
"""
from __future__ import annotations

import logging
import re

import sqlglot
from sqlglot.lineage import lineage

logging.getLogger("sqlglot").setLevel(logging.ERROR)

_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[A-Za-z]{2,}$")
_PHONE = re.compile(r"^\+?[\d\s().-]{8,20}$")


def mask_value(v):
    if v is None or isinstance(v, (bool, int, float)):
        return v
    s = str(v)
    if _EMAIL.match(s):
        user, dom = s.split("@", 1)
        return f"{user[:1]}***@{dom}"
    digits = re.sub(r"\D", "", s)
    if _PHONE.match(s) and len(digits) >= 8:
        return "*" * (len(digits) - 4) + digits[-4:]
    if len(s) <= 2:
        return "**"
    return s[:1] + "*" * min(len(s) - 1, 8)


class Masker:
    def __init__(self, pii_columns: list[str], schema_for_lineage: dict | None = None):
        self.pii = {c.lower() for c in pii_columns}
        self.schema = schema_for_lineage or {}

    def _is_pii_leaf(self, leaf: str) -> bool:
        leaf = leaf.lower().strip('"')
        col = leaf.rsplit(".", 1)[-1]
        return col in self.pii or leaf in self.pii

    def pii_columns(self, sql: str, columns: list[str]) -> tuple[set[int], str]:
        """Indexes of output columns derived from PII. Returns (indexes, method)."""
        idx: set[int] = set()
        if not self.pii:
            return idx, "none"
        try:
            parsed = sqlglot.parse_one(sql, read="postgres")
            refs_pii = any(c.name.lower() in self.pii for c in parsed.find_all(sqlglot.exp.Column)) or \
                parsed.find(sqlglot.exp.Star) is not None
            if not refs_pii:
                return idx, "lineage"
            for i, col in enumerate(columns):
                try:
                    node = lineage(col, sql, schema=self.schema, dialect="postgres")
                    if any(self._is_pii_leaf(n.name) for n in node.walk() if not n.downstream):
                        idx.add(i)
                except Exception:  # noqa: BLE001 - unresolved column: fall back to its name
                    if col.lower() in self.pii:
                        idx.add(i)
            return idx, "lineage"
        except Exception:  # noqa: BLE001
            return {i for i, c in enumerate(columns) if c.lower() in self.pii}, "name"

    def apply(self, sql: str, columns: list[str], rows: list[list]) -> tuple[list[list], dict]:
        cols, method = self.pii_columns(sql, columns)
        pattern_hits = 0
        out = []
        for r in rows:
            nr = []
            for i, v in enumerate(r):
                if i in cols and isinstance(v, str):
                    nr.append(mask_value(v))
                elif isinstance(v, str) and (_EMAIL.match(v) or (_PHONE.match(v) and len(re.sub(r"\D", "", v)) >= 10)):
                    pattern_hits += 1
                    nr.append(mask_value(v))
                else:
                    nr.append(v)
            out.append(nr)
        return out, {"masked_columns": [columns[i] for i in sorted(cols)], "method": method,
                     "pattern_masked_values": pattern_hits}
