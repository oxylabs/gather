"""Append-only ledger of a run's Web API requests (.dataset-builder/ledger.jsonl) in cost units. Requests made while
building (fetches, crawl tests, the parser tester, searches, exec) are not ledgered."""
from __future__ import annotations

import json
import os
from pathlib import Path

from dsb.workspace import now_iso

# shortcut: relative weights, Oxylabs publishes no per-request Web API prices; recalibrate from P8 dashboard deltas.
UNIT_PLAIN, UNIT_RENDER, UNIT_PNG = 1, 3, 1
# The target answered (even with 404/403), so the Web API delivered a result; auth/quota/timeouts/faulted cost 0.
BILLABLE_STATUSES = ("ok", "not_found", "blocked")


def units(*, render: bool = False, png: bool = False) -> int:
    return (UNIT_RENDER if (render or png) else UNIT_PLAIN) + (UNIT_PNG if png else 0)


def record(ws, *, kind: str, url: str, render, ok: bool, units: int, dataset: str | None = None,
           source: str | None = None, **extra) -> dict:
    """kind: run. `extra` (status, png, endpoint, job_id ...) is stored as-is."""
    entry = {"ts": now_iso(), "kind": kind, "url": url, "render": render, "ok": bool(ok), "units": int(units),
             "dataset": dataset, "source": source, **extra}
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
    ws.state_dir.mkdir(parents=True, exist_ok=True)
    # One O_APPEND write per line: concurrent appenders never interleave within a line.
    fd = os.open(ws.state_dir / "ledger.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)
    return entry


def entries(ws, dataset: str | None = None):
    path = ws.state_dir / "ledger.jsonl"
    if not path.exists():
        return
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue  # torn last line after a crash
            if dataset is None or e.get("dataset") == dataset:
                yield e


def totals(ws, dataset: str | None = None) -> dict:
    t = {"requests": 0, "ok": 0, "failed": 0, "units": 0, "by_kind": {}}
    for e in entries(ws, dataset):
        k = t["by_kind"].setdefault(e.get("kind"), {"requests": 0, "units": 0})
        t["requests"] += 1
        t["ok" if e.get("ok") else "failed"] += 1
        t["units"] += e.get("units", 0)
        k["requests"] += 1
        k["units"] += e.get("units", 0)
    return t


def read_usage(usage_path) -> tuple[dict, list[dict]]:
    """Every line templates/crawler/scraper.py appended to DSB_WSA_USAGE_FILE (one per Web API request):
    (totals, ledger rows as record() kwargs)."""
    from dsb.providers.webapi import _result_status  # lazy: keeps the ledger importable without httpx

    # refused: calls scraper.py turned away at its cap (not billed)
    out = {"requests": 0, "units": 0, "refused": 0}
    rows: list[dict] = []
    path = Path(usage_path)
    if not path.exists():
        return out, rows
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            u = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn last line of a killed crawler
        if not isinstance(u, dict):
            continue
        if u.get("refused"):
            out["refused"] += 1
            continue
        code = u.get("status_code")
        # A missing target status means the Web API itself failed (auth, quota, timeout): nothing was delivered.
        status = _result_status(code) if isinstance(code, int) else "failed"
        types = u.get("types") or []
        n = units(render=bool(u.get("render")), png="screenshot" in types) \
            if status in BILLABLE_STATUSES else 0
        rows.append(dict(url=str(u.get("url") or ""), render=u.get("render"), ok=status == "ok", units=n,
                         status=status, status_code=code, types=types))
        out["requests"] += 1
        out["units"] += n
    return out, rows


def ingest_usage(ws, usage_path, *, kind: str, dataset: str | None = None, source: str | None = None) -> dict:
    """Ledger a run's usage file (read_usage). Pass a fresh file per subprocess: ingesting the same file twice
    charges it twice."""
    out, rows = read_usage(usage_path)
    for r in rows:
        record(ws, kind=kind, dataset=dataset, source=source, **r)
    return out
