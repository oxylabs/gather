"""Full local runs: snapshot -> discovery (streaming) -> pinned-profile fetch -> sandboxed parse -> records.

Ports dataset_runs/{validation,config_snapshot,diagnostics,router}.py, worker/batch_processor.py and
finalizer/* onto local files under .dataset-builder/runs/<run_id>/:
  snapshot/  run.json  progress.json  done.sqlite  discovery/<src>/discovered.jsonl
  out/<src>.jsonl  errors.jsonl  raw/<sha256(key)>.(html|json).gz  STOP
  out/<src>.v<n>.jsonl (records before a parser refresh)  qa/ (checkpoints, actions, quarantine; see qa.py)
Exports are the user's deliverables, so they go to <workspace>/exports/<dataset>-<date>.<format> (see export_run).
A run QA paused (status 'paused', run.json pause) goes on with continue_run, or with a plain resume.
"""
from __future__ import annotations

import asyncio
import collections
import csv
import gzip
import hashlib
import json
import math
import os
import secrets
import shutil
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path


from dsb import crawl, ledger
from dsb import spec as S
from dsb.fetch import _thin
from dsb.geo import normalize_geo
from dsb.parser import sandbox, schema_prep
from dsb.providers.webapi import WebApiClient
from dsb.workspace import atomic_write, atomic_write_json, is_slug, now_iso, setting, sqlite_escapes

DEFAULT_BREAKER = {"min_samples": 20, "max_failure_rate": 0.5, "max_block_rate": 0.3, "max_thin_rate": 0.5}
STOP_STATUSES = ("auth", "quota")  # account-level problems: every further request would fail too
# shortcut: WSA-era numbers (measured 2026-10-21 against the live WSA), re-measure on the Web API (P2/P8)
LATENCY_S = {"plain": 2.0, "rendered": 21.0, "target": 5.0}
RATE_LIMITED_STOP = 10  # URLs out of retries on HTTP 429 before a run stops (resumable): too much concurrency
RAW_BYTES_DEFAULT = 60_000
RECORD_BYTES = 2_000
# shortcut: a run capped at this many URLs per source or fewer counts as the test stage's sample (the test skill
# runs about 20); anything bigger, or uncapped, is the full run. Upgrade when runs record their purpose.
SAMPLE_MAX_URLS = 25
SINK_MARKERS = ("emit(", "save_urls(", "ChunkedUrlSink")
_ACTIVE: set[str] = set()  # runs executing in this process


class RunError(RuntimeError):
    pass


class FundamentalChange(RunError):
    """QA.md section 4: what only the user may decide (geo, locale, domains, approved values). The engine refuses it
    so that a skill mistake cannot override the rule; the caller stops and asks with AskUserQuestion."""

    def __init__(self, message: str, details=None):
        super().__init__(message)
        self.details = details or []


class AllowanceExceeded(RunError):
    """The remediation would go past what is left of the QA allowance (QA.md section 2), a cap nobody raises."""

    def __init__(self, projected: int, remaining: int):
        super().__init__("the QA repair would go past the run's QA allowance, so it was not made")
        self.projected, self.remaining = projected, remaining


# ---------------------------------------------------------------------------- run directory helpers


def runs_dir(ws) -> Path:
    return ws.state_dir / "runs"


def _plain_run_id(run_id) -> bool:
    return isinstance(run_id, str) and Path(run_id).name == run_id and not run_id.startswith(".")


def run_dir(ws, run_id: str) -> Path:
    if not _plain_run_id(run_id):
        raise RunError(f"invalid run id {run_id!r}")
    d = runs_dir(ws) / run_id
    if not (d / "run.json").is_file():
        raise RunError(f"unknown run {run_id!r}")
    return d


def _meta_problem(meta, run_id: str) -> str | None:
    """run.json names become paths (runs/<run_id>, out/<source>.jsonl, snapshot/<source>): a run.json in runs/<id>/
    must name that run, and plain dataset and source names."""
    if not isinstance(meta, dict) or meta.get("run_id") != run_id:
        return f"its run_id is not {run_id!r}"
    if "dataset" in meta and not is_slug(meta["dataset"]):
        return f"invalid dataset {meta['dataset']!r}"
    if "sources" in meta and not (isinstance(meta["sources"], list) and all(map(is_slug, meta["sources"]))):
        return f"invalid sources {meta['sources']!r}"
    return None


def load_run(ws, run_id: str) -> dict:
    meta = json.loads((run_dir(ws, run_id) / "run.json").read_text(encoding="utf-8"))
    if problem := _meta_problem(meta, run_id):
        raise RunError(f"run {run_id}: run.json is not this run's ({problem}); nothing was done")
    return meta


def run_metas(ws, ds: str | None = None) -> list[dict]:
    """run.json of every run (of a dataset), newest first. Run ids sort by start time."""
    out = []
    root = runs_dir(ws)
    for d in sorted(root.iterdir(), reverse=True) if root.is_dir() else []:
        try:
            meta = json.loads((d / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not _plain_run_id(d.name) or _meta_problem(meta, d.name):
            continue
        if ds is None or meta.get("dataset") == ds:
            out.append(meta)
    return out


def latest_run(ws, ds: str) -> dict | None:
    runs = run_metas(ws, ds)
    return runs[0] if runs else None


def list_runs(ws, ds: str | None = None, limit: int = 10) -> list[dict]:
    """Runs list (newest first) with live counters from progress.json. `run_id` and `pid` are kept so that
    is_active() works on these rows; a 'running' run whose process died is reported as stopped (resumable)."""
    out = []
    for meta in run_metas(ws, ds)[:limit]:
        try:
            prog = json.loads((runs_dir(ws) / meta["run_id"] / "progress.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prog = {}
        status = meta.get("status")
        if status == "running" and not is_active(meta):
            status = "stopped"
            if prog.get("status", "running") == "running" and prog:
                # The cockpit mod reads progress.json only; without this a crashed run shows as running with Stop.
                prog.update(status="stopped", reason="process exited", updated_at=now_iso())
                atomic_write_json(runs_dir(ws) / meta["run_id"] / "progress.json", prog, ws.root)
        stats = prog or meta.get("stats") or {}
        pause = meta.get("pause") if status == "paused" else None  # resumable, never shown as failed
        out.append({"id": meta["run_id"], "run_id": meta["run_id"], "pid": meta.get("pid"),
                    "dataset": meta.get("dataset"), "sources": meta.get("sources"), "status": status,
                    "phase": prog.get("phase"), "limit": (meta.get("limits") or {}).get("max_urls"),
                    "started_at": meta.get("started_at"), "finished_at": meta.get("finished_at"),
                    "records": stats.get("records"), "failed": stats.get("failed"),
                    "pause": {"reason": pause.get("reason"), "status": (pause.get("checkpoint") or {}).get("status")}
                    if pause else None, "qa": prog.get("qa")})
    return out


def is_sample(meta: dict) -> bool:
    """True for a run capped at SAMPLE_MAX_URLS URLs per source or fewer (run.json limits.max_urls)."""
    cap = (meta.get("limits") or {}).get("max_urls")
    return isinstance(cap, int) and 0 < cap <= SAMPLE_MAX_URLS


def delete_run(ws, run_id: str) -> dict:
    """Remove runs/<id>/ (records, raw pages); refused while the run is active (dataset_runs delete_run). Its
    exports under <workspace>/exports/ are the user's files and stay."""
    with ws.lock():
        meta = load_run(ws, run_id)
        if is_active(meta):
            raise RunError(f"run {run_id} is active; stop it before deleting it")
        shutil.rmtree(runs_dir(ws) / run_id)
    return {"deleted": run_id}


def _new_run_id() -> str:
    # Milliseconds keep two runs started in the same second in start order (lists sort by id).
    now = datetime.now(timezone.utc)
    return now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond // 1000:03d}Z-" + secrets.token_hex(3)


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def is_active(meta: dict) -> bool:
    """A run executes here, or in another live process. A 'running' run whose process died is resumable."""
    if meta.get("run_id") in _ACTIVE:
        return True
    return meta.get("status") == "running" and meta.get("pid") != os.getpid() and _pid_alive(meta.get("pid"))


def _key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def connect_done(ws, path: Path, **kw) -> sqlite3.Connection:
    """sqlite3.connect for a run's done.sqlite, refused before SQLite opens it when it, or a file SQLite writes
    beside it, would carry a write outside the workspace."""
    root = ws.root
    if (p := sqlite_escapes(root, path)) is not None:
        raise RunError(f"outside_workspace: {p} (SQLite writes it for {path}) resolves to {os.path.realpath(p)} or "
                       f"is a hard link, so writing it could change a file outside the workspace {root}. Nothing was "
                       "opened or written. Ask the user to replace it with a real file inside the run folder.")
    return sqlite3.connect(path, **kw)


def _db(ws, path: Path) -> sqlite3.Connection:
    con = connect_done(ws, path, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS items (key TEXT PRIMARY KEY, source TEXT, url TEXT, status TEXT,
                   stage TEXT, reason TEXT, error TEXT, status_code INTEGER, records INTEGER DEFAULT 0,
                   raw TEXT, attempts INTEGER DEFAULT 0, fetched_at TEXT, updated_at TEXT)""")
    return con


def to_records(result) -> list[dict]:
    """A parser may return one object or a list of them (listing pages); scalars become {"value": ...}."""
    if result is None:
        return []
    items = result if isinstance(result, list) else [result]
    return [r if isinstance(r, dict) else {"value": r} for r in items if r is not None]


# ---------------------------------------------------------------------------- validation and snapshot


def resolve_profile(spec, source_dir: Path) -> dict:
    """The pinned fetch profile: render 'auto' resolves from parser_config.json requires_js (config_snapshot); a
    country name becomes its ISO-2 code (crawlers and exports send it as is; a postal code passes through)."""
    f = spec.fetch
    render = f.render
    if render == "auto":
        try:
            cfg = json.loads((source_dir / "parser" / "parser_config.json").read_text(encoding="utf-8"))
            render = "html" if cfg.get("requires_js") is True else None
        except (OSError, ValueError, AttributeError):
            render = None
    return {"render": render, "geo_location": normalize_geo(f.geo_location) if f.geo_location else None,
            "user_agent_type": f.user_agent_type}


def validate_sources(ws, ds: str, sources: list[str]) -> dict:
    """Port of validate_run_start: everything a source needs before a run may start. {src: SourceSpec}."""
    specs, errors = {}, []
    for src in sources:
        sd = ws.source_dir(ds, src)
        try:
            spec = S.load_source(ws, ds, src)
        except (OSError, S.SpecError) as e:
            errors.append(f"{src}: source.yaml: {e}")
            continue
        strategy = (spec.discovery or {}).get("strategy", "code")
        if spec.kind == "site":
            if strategy == "code":
                main = sd / "crawler" / "main.py"
                if not main.is_file():
                    errors.append(f"{src}: crawler/main.py not found; build the crawler first")
                elif not any(m in main.read_text(encoding="utf-8", errors="replace") for m in SINK_MARKERS):
                    errors.append(f"{src}: crawler/main.py never streams URLs to the sink (no emit()); "
                                  "it would exit without discovering anything")
            if not (sd / "parser" / "parser.py").is_file():
                errors.append(f"{src}: parser/parser.py not found; assemble the parser first")
        else:
            if not (spec.extract or {}).get("endpoint"):
                errors.append(f"{src}: extract.endpoint is not set")
            if not (sd / (spec.extract or {}).get("map", "map.py")).is_file():
                errors.append(f"{src}: map.py not found; write it in the map stage")
            if strategy == "code":
                errors.append(f"{src}: {spec.kind} sources need declarative discovery (target_search or url_list)")
        if strategy not in ("code", *crawl.DECLARATIVE):
            errors.append(f"{src}: unknown discovery strategy {strategy!r}")
        specs[src] = spec
    if errors:
        raise RunError("cannot start the run:\n- " + "\n- ".join(errors))
    return specs


def _copy(src: Path, dst: Path) -> None:
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _tree_hash(root: Path, extra: bytes = b"") -> str:
    h = hashlib.sha256(extra)
    # What crawl.crawler_files copies in: a crawler that ran from the snapshot leaves __pycache__ behind, which
    # must not change the version when continue_run re-hashes the tree after refreshing the parser.
    for p in sorted(x for x in root.rglob("*") if x.is_file() and x.suffix != ".log"
                    and not (set(x.relative_to(root).parts) & crawl.SKIP_PARTS)):
        h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()[:12]


def snapshot(ws, ds: str, specs: dict, snap: Path) -> dict:
    """Immutable copy of crawler, parser/map, schema and profile; _extractor_version = its hash per source."""
    dd = ws.dataset_dir(ds)
    _copy(dd / "dataset.yaml", snap / "dataset.yaml")
    _copy(dd / "schema.json", snap / "schema.json")
    schema_bytes = (snap / "schema.json").read_bytes() if (snap / "schema.json").is_file() else b""
    out = {}
    for src, spec in specs.items():
        sd, d = ws.source_dir(ds, src), snap / src
        d.mkdir(parents=True, exist_ok=True)
        _copy(sd / "source.yaml", d / "source.yaml")
        disc = spec.discovery or {}
        strategy = disc.get("strategy", "code")
        if strategy == "code":
            for p in crawl.crawler_files(sd / "crawler"):
                _copy(p, d / "crawler" / p.relative_to(sd / "crawler"))
            crawl.sync_canonical(d / "crawler")  # the canonical storage.py always wins
        if disc.get("file"):
            _copy(sd / disc["file"], d / disc["file"])
        if spec.kind == "site":
            _copy(sd / "parser" / "parser.py", d / "parser" / "parser.py")
            _copy(sd / "parser" / "parser_config.json", d / "parser" / "parser_config.json")
        else:
            _copy(sd / spec.extract.get("map", "map.py"), d / "map.py")
        profile = resolve_profile(spec, sd)
        atomic_write_json(d / "profile.json", profile)
        out[src] = {"kind": spec.kind, "strategy": strategy, "profile": profile,
                    "extractor_version": _tree_hash(d, schema_bytes)}
    return out


# ---------------------------------------------------------------------------- the runner


class _Stopped(Exception):
    pass


class _Runner:
    def __init__(self, ws, meta: dict, client, limits: dict, progress_cb, stop_check):
        self.ws, self.meta, self.client, self.limits = ws, meta, client, limits
        self.progress_cb, self.stop_check = progress_cb, stop_check
        self.rd = runs_dir(ws) / meta["run_id"]
        self.db = _db(ws, self.rd / "done.sqlite")
        self.keep_raw = bool(limits.get("keep_raw", True))
        self.breaker = {**DEFAULT_BREAKER, **(limits.get("breaker") or {})}
        self.concurrency = int(limits.get("concurrency") or getattr(client, "concurrency", 8) or 8)
        parse_workers = sandbox.pool_size(limits.get("parse_concurrency"))
        self.parse_sem = asyncio.Semaphore(parse_workers)
        self.pool = sandbox.SandboxPool(parse_workers)
        self.stop_reason: str | None = None
        self.stop_kind: str | None = None
        self.session = {}  # per source: processed/failed/blocked/thin in this session (circuit breaker)
        self.rate_limited = 0  # URLs that ran out of retries on HTTP 429 in this session (not in the breaker)
        self.discovered = {src: 0 for src in meta["sources"]}
        self.unfinished: dict[str, str] = {}  # retry_failed only: what the retry left undone, per source
        self.phase = {src: "discovery" for src in meta["sources"]}
        self.crawl_msg = {}
        self.disc_stats: dict[str, dict] = {}  # per source: the live discovery stats (pages_fetched) for progress
        self.wsa_seconds: collections.deque = collections.deque(maxlen=200)  # recent Web API response times
        self.started = time.monotonic()
        self.processed = 0
        self._last_progress = 0.0
        schema_path = self.rd / "snapshot" / "schema.json"
        self.schema = schema_prep.prepare(schema_prep.normalize_envelope(json.loads(schema_path.read_text("utf-8")))) \
            if schema_path.is_file() else None
        (self.rd / "out").mkdir(exist_ok=True)
        (self.rd / "raw").mkdir(exist_ok=True)
        self.errors = open(self.rd / "errors.jsonl", "a", encoding="utf-8")
        self.outs = {}
        self._init_qa()

    def _init_qa(self) -> None:
        """In-run quality control (qa.py): when the next checkpoint is due and whether the run is paused for one."""
        from dsb import qa  # lazy: qa imports this module

        self.qa, self.cfg = qa, qa.config(self.limits)
        self.pause: dict | None = None  # set by a checkpoint that asks for a pause
        self.pause_text: str | None = None
        self.pause_until = 0.0
        self.cp_busy = False
        self.nrec = {src: 0 for src in self.meta["sources"]}
        for src, n in self.db.execute("SELECT source, SUM(records) FROM items WHERE status='ok' GROUP BY source"):
            self.nrec[src] = n or 0
        self.next_check: dict[str, int] = {}
        self.had_cp = {c["source"] for c in qa.checkpoints(self.ws, self.meta["run_id"]) if not c.get("final")}
        # the requeued URLs (continue_run marks them 'requeued'): their refetch counts as remediation spend
        self.requeued = {k for (k,) in self.db.execute("SELECT key FROM items WHERE status='requeued'")}
        self.qa_prog: dict = {"state": "off" if self.cfg["mode"] == "off" else
                              "fixing" if (self.meta.get("qa") or {}).get("fixing") else "ok"}

    # --- stop handling
    def stopping(self) -> bool:
        if self.stop_reason is None:
            if (self.rd / "STOP").exists():
                self._stop("stopped by the user (STOP file)", "user")
            elif self.stop_check and self.stop_check():
                self._stop("stopped by the user", "user")
        return self.stop_reason is not None

    def _stop(self, reason: str, kind: str) -> None:
        if self.stop_reason is None:
            self.stop_reason, self.stop_kind = reason, kind

    def discovery_halted(self) -> bool:
        """A QA pause stops page fetching at once but lets discovery finish for a grace period: a crawler killed
        halfway restarts from its first page on continue, which costs listing requests twice."""
        return self.stopping() or (self.pause is not None and time.monotonic() > self.pause_until)

    # --- quality control
    def _step(self, src: str) -> int:
        """Records between two checkpoints: every_pct of the URLs the source is expected to have."""
        cap = self.limits.get("max_urls")
        found = self.discovered.get(src, 0)
        total = found if self.meta["discovery"].get(src, {}).get("done") else max(found, cap or 0)
        total = min(total, cap) if cap else total
        return max(1, math.ceil(total * self.cfg["every_pct"] / 100)) if total else int(self.cfg["first_check"])

    def _qa_refresh(self, state: str | None = None) -> None:
        cps = self.qa.checkpoints(self.ws, self.meta["run_id"])
        warn = bool(cps) and cps[-1]["status"] != "ok"
        self.qa_prog = {"state": state or ("warn" if warn else "ok"), "checkpoints": len(cps),
                        "quarantined": len(self.qa.quarantined(self.ws, self.meta["run_id"])),
                        "last_actions": self.qa.actions(self.ws, self.meta["run_id"], 5)}

    async def qa_tick(self, src: str) -> None:
        """After every processed URL: run the source's checkpoint when it is due, and pause on a pause verdict (or,
        in auto mode, the source's first checkpoint, which the run skill cross-validates)."""
        if self.cfg["mode"] == "off" or self.pause is not None or self.cp_busy or self.stopping():
            return
        if src not in self.next_check:
            self.next_check[src] = (self.nrec[src] + self._step(src) if src in self.had_cp
                                    else int(self.cfg["first_check"]))
        if self.nrec[src] < self.next_check[src]:
            return
        self.cp_busy = True
        at = self.nrec[src]
        try:
            cp = await asyncio.to_thread(self.qa.checkpoint, self.ws, self.meta["run_id"], src)
        except Exception as e:  # a failing check must not kill a paid run: log it and try again one step later
            self.qa.log_action(self.ws, self.meta["run_id"], {"kind": "qa_error", "source": src,
                                                              "error": f"{type(e).__name__}: {e}"})
            cp = None
        finally:
            self.cp_busy = False
            self.next_check[src] = at + self._step(src)
        if cp is None:
            return
        self.had_cp.add(src)
        self.meta.setdefault("qa", {})["fixing"] = False  # this checkpoint has judged whatever continue_run changed
        if cp["status"] == "pause" or cp["cross_validate"]:
            self._pause(src, cp)
        self._qa_refresh("paused" if self.pause else None)

    def _pause(self, src: str, cp: dict) -> None:
        flags = [f"{f['check']}:{f['field']}" if f.get("field") else f["check"] for f in cp["flags"]]
        why = "flags " + ", ".join(flags) if cp["status"] == "pause" else "first checkpoint, to cross-validate"
        self.pause = {"reason": "qa", "source": src, "checkpoint": cp}
        self.pause_text = f"QA checkpoint on {src} after {cp['n']} records: {why}"
        self.pause_until = time.monotonic() + float(self.cfg["pause_grace_s"])
        self.qa.log_action(self.ws, self.meta["run_id"], {"kind": "pause", "source": src, "n": cp["n"],
                                                          "status": cp["status"], "flags": flags,
                                                          "cross_validate": cp["cross_validate"]})

    # --- progress
    def counts(self) -> dict:
        per = {src: {"ok": 0, "failed": 0, "blocked": 0, "thin": 0, "records": 0} for src in self.meta["sources"]}
        for src, status, reason, n, recs in self.db.execute(
                "SELECT source, status, reason, COUNT(*), SUM(records) FROM items GROUP BY source, status, reason"):
            c = per.setdefault(src, {"ok": 0, "failed": 0, "blocked": 0, "thin": 0, "records": 0})
            c["ok" if status == "ok" else "failed"] += n
            c["records"] += recs or 0
            if reason in ("blocked", "thin"):
                c[reason] += n
        return per

    async def progress(self, force: bool = False, status: str = "running") -> dict | None:
        now = time.monotonic()
        if not force and now - self._last_progress < 1.0:
            return None
        self._last_progress = now
        per = self.counts()
        cap = self.limits.get("max_urls")
        sources = {}
        for src, c in per.items():
            total = min(self.discovered.get(src, 0), cap) if cap else self.discovered.get(src, 0)
            sources[src] = {**c, "phase": self.phase.get(src), "discovered": self.discovered.get(src, 0),
                            "done": c["ok"] + c["failed"], "total": max(total, c["ok"] + c["failed"]),
                            "crawl_message": self.crawl_msg.get(src),
                            "discovery_pages": (self.disc_stats.get(src) or {}).get("pages_fetched")}
        done = sum(s["done"] for s in sources.values())
        total = sum(s["total"] for s in sources.values())
        elapsed = now - self.started
        rate = self.processed / elapsed if elapsed > 0 and self.processed else None
        phases = {s["phase"] for s in sources.values()}
        p = {"run_id": self.meta["run_id"], "dataset": self.meta["dataset"], "status": status,
             "phase": "paused" if status == "paused" else "discovery" if "discovery" in phases
             else ("fetch" if status == "running" else "done"),
             "done": done, "total": total, "ok": sum(s["ok"] for s in sources.values()),
             "failed": sum(s["failed"] for s in sources.values()),
             "blocked": sum(s["blocked"] for s in sources.values()),
             "thin": sum(s["thin"] for s in sources.values()),
             "records": sum(s["records"] for s in sources.values()),
             "discovered": sum(self.discovered.values()),
             "urls_per_second": round(rate, 2) if rate else None,
             # why a run is as fast as it is: parallel requests / the Web API's response time is its ceiling
             **self._wsa_ceiling(),
             "eta_seconds": int(max(0, total - done) / rate) if rate and status == "running" else None,
             "started_at": self.meta.get("started_at"), "updated_at": now_iso(),
             "reason": self.stop_reason or self.pause_text or self.meta.get("reason"), "sources": sources,
             "qa": self.qa_prog}
        atomic_write_json(self.rd / "progress.json", p)
        if self.progress_cb:
            await crawl._maybe_await(self.progress_cb(done, total or None, f"{p['phase']}: {done}/{total} pages, "
                                                                          f"{p['records']} records, {p['failed']} failed"))
        return p

    def _wsa_ceiling(self) -> dict:
        if not self.wsa_seconds:
            return {}
        med = sorted(self.wsa_seconds)[len(self.wsa_seconds) // 2]
        slots = int(getattr(self.client, "concurrency", 0) or self.concurrency)
        return {"wsa_seconds": round(med, 2), "request_slots": slots,
                "max_pages_per_second": round(slots / med, 1) if med else None}

    # --- per item
    def _out(self, src: str):
        if src not in self.outs:
            self.outs[src] = open(self.rd / "out" / f"{src}.jsonl", "a", encoding="utf-8")
        return self.outs[src]

    def _mark(self, key, src, url, status, *, stage=None, reason=None, error=None, status_code=None, records=0,
              raw=None, fetched_at=None):
        self.db.execute(
            """INSERT INTO items (key, source, url, status, stage, reason, error, status_code, records, raw, attempts,
               fetched_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)
               ON CONFLICT(key) DO UPDATE SET status=excluded.status, stage=excluded.stage, reason=excluded.reason,
               error=excluded.error, status_code=excluded.status_code, records=excluded.records, raw=excluded.raw,
               attempts=items.attempts+1, fetched_at=excluded.fetched_at, updated_at=excluded.updated_at""",
            (key, src, url, status, stage, reason, (error or "")[:1000] or None, status_code, records, raw,
             fetched_at, now_iso()))

    def _fail(self, key, src, url, stage, reason, error, *, status_code=None, raw=None, fetched_at=None):
        self.errors.write(json.dumps({"_source": src, "_url": url, "_run_id": self.meta["run_id"], "stage": stage,
                                      "reason": reason, "status_code": status_code, "error": error,
                                      "_fetched_at": fetched_at}, ensure_ascii=False) + "\n")
        self.errors.flush()
        self._mark(key, src, url, "failed", stage=stage, reason=reason, error=error, status_code=status_code,
                   raw=raw, fetched_at=fetched_at)

    def _breaker(self, src: str) -> None:
        s = self.session[src]
        n = s["processed"]
        if n < self.breaker["min_samples"]:
            return
        for key, limit in (("blocked", "max_block_rate"), ("thin", "max_thin_rate"), ("failed", "max_failure_rate")):
            rate = s[key] / n
            if rate > self.breaker[limit]:
                self._stop(f"circuit breaker: {src} {key} rate {rate:.0%} > {self.breaker[limit]:.0%} "
                           f"after {n} pages", "breaker")
                return

    async def fetch(self, src: str, item: dict):
        snap = self.meta["snapshot"][src]
        prof = snap["profile"]
        url = item["url"]
        if snap["kind"] == "site":
            kw = dict(render=prof["render"], geo_location=prof["geo_location"], user_agent_type=prof["user_agent_type"])
        else:
            ext = self.extract[src]
            kw = dict(endpoint=ext["endpoint"], geo_location=prof["geo_location"],
                      user_agent_type=prof["user_agent_type"], extra={**(ext.get("params") or {}),
                                                                      **(item.get("params") or {})})
        geo = WebApiClient.build_request(url, **kw)[0].get("location")
        res = await self.client.fetch(url, **kw)
        billable = res.status in ledger.BILLABLE_STATUSES
        units = ledger.units(render=bool(kw.get("render"))) if billable else 0
        # QA remediation spend (counts against the allowance): a requeued URL costs all of it, any other URL only
        # the difference to the profile the run was started with
        base = snap.get("base_profile") if snap["kind"] == "site" else None
        extra = units if crawl.item_key(item) in self.requeued else \
            max(0, units - ledger.units(render=bool(base["render"]))) if base and billable else 0
        if extra:
            qa = self.meta.setdefault("qa", {})
            qa["spend"] = qa.get("spend", 0) + extra
        ledger.record(self.ws, kind="run", url=url, render=kw.get("render"), ok=res.ok, units=units,
                      dataset=self.meta["dataset"], source=src, status=res.status, run_id=self.meta["run_id"],
                      seconds=res.seconds, **({"qa_units": extra} if extra else {}))
        if res.seconds is not None:
            self.wsa_seconds.append(res.seconds)
        return res, geo

    async def process(self, src: str, item: dict) -> None:
        snap = self.meta["snapshot"][src]
        key, url = crawl.item_key(item), item["url"]
        fetched_at = now_iso()
        s = self.session.setdefault(src, {"processed": 0, "failed": 0, "blocked": 0, "thin": 0})
        res, geo = await self.fetch(src, item)
        self.processed += 1
        if res.status == "rate_limited":  # our own concurrency, not the site: kept out of the breaker rates
            self._fail(key, src, url, "fetch", res.status, res.error, fetched_at=fetched_at)
            self.rate_limited += 1
            if self.rate_limited >= RATE_LIMITED_STOP:
                self._stop(f"Web API rate_limited: {self.rate_limited} requests still got HTTP 429 after their "
                           "retries; lower max_concurrency and resume", "rate_limited")
            return
        s["processed"] += 1
        if not res.ok:
            s["failed"] += 1
            s["blocked"] += res.status == "blocked"
            self._fail(key, src, url, "fetch", res.status, res.error, status_code=res.status_code, fetched_at=fetched_at)
            if res.status in STOP_STATUSES:
                self._stop(f"Web API {res.status}: {res.error}", res.status)
            self._breaker(src)
            return
        site = snap["kind"] == "site"
        payload = res.html if site else res.parsed
        raw = None
        if self.keep_raw:
            raw = f"{_key_hash(key)}.{'html' if site else 'json'}.gz"
            body = payload if site else json.dumps(payload, ensure_ascii=False)
            # off the event loop: compressing a 1 MB page takes milliseconds that every other request waits for
            # level 6: level 9 took 33 ms of CPU for a 1.5 MB page, 2.6x level 6, for a few % smaller files
            await asyncio.to_thread(lambda: atomic_write(self.rd / "raw" / raw, gzip.compress(
                body.encode("utf-8"), compresslevel=6, mtime=0)))
        data, err = await self._parse(src, payload, url, self.rd / "snapshot" / src)
        rows = to_records(data)
        if err or not rows:
            s["failed"] += 1
            # only for a page that gave no records: a full lxml parse on the event loop for every page cost throughput
            thin = not err and site and await asyncio.to_thread(_thin, payload)
            reason = "error" if err else ("thin" if thin else "empty")
            s["thin"] += reason == "thin"
            self._fail(key, src, url, "parse", reason, err or "parser returned nothing", status_code=res.status_code,
                       raw=raw, fetched_at=fetched_at)
            self._breaker(src)
            return
        violations = sum(1 for r in rows if self.schema and schema_prep.data_errors(r, self.schema))
        self.meta.setdefault("schema_violations", {}).setdefault(src, 0)
        self.meta["schema_violations"][src] += violations
        prov = {"_source": src, "_url": url, "_fetched_at": fetched_at, "_run_id": self.meta["run_id"],
                "_extractor_version": snap["extractor_version"], "_geo": geo}
        out = self._out(src)
        for r in rows:
            out.write(json.dumps({**prov, **{k: v for k, v in r.items() if k not in prov}}, ensure_ascii=False,
                                 default=str) + "\n")
        out.flush()
        self.nrec[src] = self.nrec.get(src, 0) + len(rows)
        self._mark(key, src, url, "ok", records=len(rows), status_code=res.status_code, raw=raw, fetched_at=fetched_at)
        self._breaker(src)

    async def _parse(self, src, payload, url, snap_src: Path):
        if self.meta["snapshot"][src]["kind"] == "site":
            path, func = snap_src / "parser" / "parser.py", "parse"
        else:
            path, func = snap_src / "map.py", "map"
        async with self.parse_sem:
            return await asyncio.to_thread(self.pool.run, path, func, payload, url)

    # --- per source
    async def source(self, src: str) -> None:
        snap = self.meta["snapshot"][src]
        state = self.meta["discovery"].setdefault(src, {"done": False})
        disc_dir = self.rd / "discovery" / src
        disc_dir.mkdir(parents=True, exist_ok=True)
        disc_file = disc_dir / "discovered.jsonl"
        cap = self.limits.get("max_urls")
        retry = self.meta.get("mode") == "retry_failed"
        attempted = dict(self.db.execute("SELECT key, status FROM items WHERE source=?", (src,)))
        wanted = (lambda status: status == "failed") if retry else (lambda status: status != "ok")
        queue: asyncio.Queue = asyncio.Queue()
        seen: set[str] = set()

        def offer(item: dict) -> None:
            k = crawl.item_key(item)
            if k in seen or (cap and len(seen) >= cap):
                return
            seen.add(k)
            self.discovered[src] = len(seen)
            if wanted(attempted.get(k)):
                queue.put_nowait(item)

        async def worker():
            while True:
                item = await queue.get()
                if item is None or self.stopping() or self.pause is not None:
                    return
                try:
                    await self.process(src, item)
                except Exception as e:  # one bad page must not stop the run
                    self._fail(crawl.item_key(item), src, item["url"], "process", "error", f"{type(e).__name__}: {e}")
                await self.progress()
                await self.qa_tick(src)

        workers = [asyncio.create_task(worker()) for _ in range(self.concurrency)]
        try:
            if retry:  # retry-failed-batches: no discovery, failed items only
                for it in crawl.read_discovered(disc_file):
                    offer(it)
                # The retry cannot finish what it never offered: the run must stay resumable, not 'completed'.
                pending = len(seen - attempted.keys())
                if not state.get("done"):
                    self.unfinished[src] = "discovery unfinished"
                elif pending:
                    self.unfinished[src] = f"{pending} URLs not fetched yet"
            else:
                state.pop("error", None)  # this session works out its own discovery outcome; a resume must not inherit
                state.pop("cap_hit", None)
                if state.get("done"):
                    for it in crawl.read_discovered(disc_file):
                        offer(it)
                    # a continued run still shows the discovery it did, not a count that restarts at 0
                    self.disc_stats[src] = {"pages_fetched": state.get("pages_fetched")}
                    if state.get("message"):
                        self.crawl_msg[src] = state["message"]
                elif snap["strategy"] == "code":
                    await self._crawl(src, disc_file, offer, state)
                else:
                    await self._declarative(src, disc_file, offer, state)
        except asyncio.CancelledError:  # Ctrl-C / task.cancel(): workers must not drain the billed backlog first
            self._stop("cancelled", "user")
            raise
        finally:
            self.phase[src] = "fetch"
            for _ in workers:
                queue.put_nowait(None)
            await asyncio.gather(*workers)
            self.phase[src] = "done"

    async def _crawl(self, src, disc_file: Path, offer, state: dict) -> None:
        cap = self.limits.get("max_urls")
        max_pages = self.limits.get("max_pages") or (max(cap // 10, 100) if cap else None)
        offset = 0

        def tail():
            nonlocal offset
            if not disc_file.is_file():
                return
            with open(disc_file, "rb") as f:
                f.seek(offset)
                chunk = f.read()
            end = chunk.rfind(b"\n") + 1  # only complete lines; a torn tail is read next time
            offset += end
            for line in chunk[:end].splitlines():
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and isinstance(d.get("url"), str):
                    offer(d)

        async def on_progress(data: dict):
            if data.get("message"):
                self.crawl_msg[src] = data["message"]
            if isinstance(data.get("pages_fetched"), int):
                self.disc_stats[src] = {"pages_fetched": data["pages_fetched"]}
            tail()

        async def poll():
            while True:
                await asyncio.sleep(0.5)
                tail()
                await self.progress()  # throttled to 1/s; without it a long crawl looks like a hang

        # scraper.py meters every request into the usage file and refuses more than the cap.
        est_cap = (self.meta.get("request_caps") or {}).get(src)
        usage = disc_file.parent / "wsa_usage.jsonl"
        usage.unlink(missing_ok=True)  # a restarted crawl must not ledger the previous session's lines again
        poller = asyncio.create_task(poll())
        try:
            res = await crawl.run_crawler(self.rd / "snapshot" / src / "crawler", disc_file.parent, creds=self.creds,
                                          max_pages=max_pages, max_urls=cap,
                                          timeout=float(self.limits.get("crawl_timeout") or 24 * 3600),
                                          on_progress=on_progress, sanitize_root=self.ws.root,
                                          base_url=getattr(self.client, "base_url", None),
                                          stop_check=self.discovery_halted,
                                          usage_file=usage,
                                          max_requests=est_cap or max_pages)
        finally:
            poller.cancel()
            used = ledger.ingest_usage(self.ws, usage, kind="run", dataset=self.meta["dataset"], source=src)
        tail()
        pages = int(res["last_progress"].get("pages_fetched") or 0)
        state.update(exit_code=res["exit_code"], pages_fetched=pages, duration_ms=res["duration_ms"],
                     requests=used["requests"], units=used["units"], message=self.crawl_msg.get(src),
                     dropped=crawl.read_dropped(disc_file.parent) or None)
        if res["stopped"]:
            return  # stopping during discovery: the sink keeps what was found; the crawl restarts on resume
        if res["timed_out"] or res["exit_code"] != 0:
            state["error"] = "crawler timed out" if res["timed_out"] else \
                f"crawler exited with {res['exit_code']}: {(res['stderr_lines'] or [''])[-1][:300]}"
        elif not self.discovered[src]:
            state["error"] = "crawler discovered 0 URLs"
        elif est_cap and (not max_pages or est_cap < max_pages) and used["refused"] \
                and (not cap or self.discovered[src] < cap):
            # The estimate is an extrapolation from a few crawl-test pages; scraper.py turned requests away at that
            # cap (it logs each one) before the URL limit was reached, so discovery was cut short.
            state["cap_hit"] = {"requests": used["requests"], "discovered": self.discovered[src]}
            state["error"] = (f"discovery stopped at the request cap ({est_cap} requests) with {self.discovered[src]}"
                              f"{f' of {cap}' if cap else ''} URLs found; re-estimate and resume to continue")
        else:
            state["done"] = True

    async def _declarative(self, src, disc_file: Path, offer, state: dict) -> None:
        spec = S.read_source(self.rd / "snapshot" / src / "source.yaml")
        # Every page discovery reads is logged: a resume (a QA continue included) goes on from the next page, with
        # the URLs found so far, instead of fetching the whole listing again.
        log = disc_file.parent / "pages.jsonl"
        known = crawl.read_discovered(disc_file) if log.is_file() else []
        for it in known:
            offer(it)
        f = open(disc_file, "a" if log.is_file() else "w", encoding="utf-8")

        def on_item(item):
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
            f.flush()
            offer(item)

        stats: dict = {}
        self.disc_stats[src] = stats
        try:
            await crawl.discover(spec, _LedgeredClient(self, src), source_dir=self.rd / "snapshot" / src,
                                 max_pages=self.limits.get("max_pages"), max_urls=self.limits.get("max_urls"),
                                 stats=stats, on_item=on_item, log_path=log, known=known)
            state["done"] = bool(self.discovered[src])
            if not state["done"]:
                state["error"] = "discovery found 0 items"
        except _Stopped:
            pass  # the run ends 'stopped'; a resume goes on from the logged pages
        except Exception as e:
            state["error"] = f"discovery failed: {type(e).__name__}: {e}"
        finally:
            f.close()
            state["pages_fetched"] = stats.get("pages_fetched")
            with open(disc_file.parent / "chains.jsonl", "w", encoding="utf-8") as fh:  # as storage.chain_end writes
                fh.writelines(json.dumps(c, ensure_ascii=False) + "\n" for c in stats.get("chains") or [])
            if stats.get("loops"):  # stopped chains, for the report: the site keeps a next link past its last page
                state["pagination_loops"] = stats["loops"][:20]

    async def execute(self) -> None:
        from dsb.creds import load_webapi_creds

        self.extract = {}
        self.creds = None
        for src in self.meta["sources"]:
            spec = S.read_source(self.rd / "snapshot" / src / "source.yaml")
            self.extract[src] = spec.extract or {}
            if self.meta["snapshot"][src]["strategy"] == "code" and not self.meta["discovery"].get(src, {}).get("done"):
                self.creds = self.creds or getattr(self.client, "creds", None) or load_webapi_creds()
        await self.progress(force=True)
        error = None
        try:
            await asyncio.gather(*(self.source(src) for src in self.meta["sources"]))
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        finally:
            for f in self.outs.values():
                f.flush()
        try:
            self.check_discovery()
            if any(d.get("checks") for d in self.meta["discovery"].values()) and self.qa_prog.get("state") == "ok":
                self.qa_prog["state"] = "warn"  # the status line's QA badge
        except Exception as e:  # a check must never fail a finished run
            self.meta.setdefault("discovery_check_error", f"{type(e).__name__}: {e}")
        if self.pause is not None and self.cfg["mode"] != "off":
            try:  # settle the pause: pages that finished after the verdict and match a quarantined template go out too
                await asyncio.to_thread(self.qa.settle, self.ws, self.meta["run_id"], self.pause["source"])
            except Exception:
                pass  # the verdict that paused the run stands; the next checkpoint repeats the sweep
        # `done` discovery has no error: whatever is stored beside it is left over from an earlier session.
        disc_errors = {s: d["error"] for s, d in self.meta["discovery"].items() if d.get("error") and not d.get("done")}
        reason = self.stop_reason or error or ("; ".join(f"{s}: {e}" for s, e in disc_errors.items()) or None)
        if self.stop_reason:
            status = "stopped"
        elif self.pause is not None and not error:  # resumable, and never shown as failed
            status, reason = "paused", self.pause_text
        elif reason:
            status = "failed"
        elif self.unfinished:  # retry_failed ran no discovery and skipped URLs it never attempted
            left = "; ".join(f"{s}: {m}" for s, m in sorted(self.unfinished.items()))
            status, reason = "stopped", f"retry covered the failed URLs only; {left}; resume to finish"
        else:
            status = "completed"
        self.meta.update(status=status, finished_at=None if status == "paused" else now_iso(), reason=reason)
        if status == "paused":
            self.meta["pause"] = {**self.pause, "at": now_iso()}
        else:
            self.meta.pop("pause", None)
        p = await self.progress(force=True, status=status)
        self.meta["stats"] = {k: p[k] for k in ("done", "total", "ok", "failed", "blocked", "thin", "records",
                                                "discovered")}
        self.meta["failure_stage"] = failure_stage(self.meta)
        _save_run(self.ws, self.meta)
        await self._qa_wrapup(status)

    def check_discovery(self) -> None:
        """Signs that a discovery which ended normally stopped early (crawl.assess: the site's own total, why each
        listing chain ended, sibling sources of the same site). They are warnings: `checks` in the source's
        discovery state, shown by the run's outcome, the QA summary and the report."""
        cap, fams = self.limits.get("max_urls"), {}
        for src in self.meta["sources"]:
            state = self.meta["discovery"].get(src) or {}
            for k in ("checks", "expected", "chains"):
                state.pop(k, None)
            if not state.get("done"):
                continue
            n, disc = self.discovered[src], self.rd / "discovery" / src
            chains = crawl.read_chains(disc)
            capped = bool(cap or self.limits.get("max_pages"))  # a limited run never meant to cover the site
            ct = crawl.latest_crawl_test(self.ws, self.meta["dataset"], src) or {}
            exp, origin, share = (ct.get("expected_total") or {}).get("count"), \
                f"counted on the site by crawl test {ct.get('run_id')}", crawl.COVERAGE_MIN
            if not exp and expected_urls(self.limits, src):  # an estimate, not a count: a looser bar
                exp, origin, share = expected_urls(self.limits, src), "the run's expected_urls estimate", 0.8
            flags = crawl.assess(n, chains, expected=exp, expected_from=origin, dropped=state.get("dropped") or 0,
                                 capped=capped, min_share=share)
            if exp:
                state["expected"] = {"count": exp, "from": origin}
            if chains:
                state["chains"] = crawl.chain_summary(chains)
            if flags:
                state["checks"] = flags
            if not capped:
                domains = S.read_source(self.rd / "snapshot" / src / "source.yaml").domains
                first = next(iter(crawl.read_discovered(disc / "discovered.jsonl")[:1]), {}).get("url")
                fams[src] = (crawl.site_family(domains, first), n)
        for src, flag in crawl.sibling_outliers(fams).items():
            self.meta["discovery"][src].setdefault("checks", []).append(flag)

    async def _qa_wrapup(self, status: str) -> None:
        """The final checkpoint of a completed run, then the QA summary into run.json. The final checkpoint never
        pauses (the run is over): its verdict is part of the summary for the report."""
        q = self.meta.setdefault("qa", {})
        if self.cfg["mode"] == "off":
            q["mode"] = "off"
        else:
            try:
                if status == "completed":
                    for src in self.meta["sources"]:
                        await asyncio.to_thread(self.qa.checkpoint, self.ws, self.meta["run_id"], src, final=True)
                q.update(await asyncio.to_thread(self.qa.summary, self.ws, self.meta["run_id"]))
            except Exception as e:  # reporting must not turn a finished run into a failed one
                q["error"] = f"{type(e).__name__}: {e}"
            q["fixing"] = False
            self._qa_refresh("paused" if status == "paused" else None)
        _save_run(self.ws, self.meta)
        await self.progress(force=True, status=status)

    def close(self) -> None:
        self.pool.close()
        for f in self.outs.values():
            f.close()
        self.errors.close()
        self.db.close()


class _LedgeredClient:
    """Discovery requests of declarative sources go through the run's ledger (kind 'run')."""

    def __init__(self, runner: _Runner, src: str):
        self.runner, self.src = runner, src

    async def fetch(self, url, **kw):
        if self.runner.discovery_halted():  # a long listing chain would keep billing after Stop
            raise _Stopped()
        res = await self.runner.client.fetch(url, **kw)
        ledger.record(self.runner.ws, kind="run", url=url, render=kw.get("render"), ok=res.ok,
                      units=ledger.units(render=bool(kw.get("render"))) if res.status in ledger.BILLABLE_STATUSES else 0,
                      dataset=self.runner.meta["dataset"], source=self.src, status=res.status,
                      run_id=self.runner.meta["run_id"], discovery=True)
        await self.runner.progress()  # a long listing walk must not look like a hang
        return res

    async def check_endpoint(self, endpoint, query=""):
        return await self.runner.client.check_endpoint(endpoint, query)

    async def check_params(self, endpoint, params):
        return await self.runner.client.check_params(endpoint, params)


def failure_stage(meta: dict) -> str | None:
    """Port of diagnostics._infer_failure_stage for local runs."""
    status = meta.get("status")
    if status not in ("failed", "stopped"):
        return None
    reason = (meta.get("reason") or "").lower()
    if "circuit breaker" in reason:
        return "circuit_breaker"
    if reason.startswith("web api "):
        return "account"
    if "crawler" in reason or "discover" in reason:
        return "crawler"
    if status == "stopped":
        return "stopped_by_user"
    if not (meta.get("stats") or {}).get("discovered"):
        return "crawler"
    return "processing"


def _save_run(ws, meta: dict) -> None:
    atomic_write_json(runs_dir(ws) / meta["run_id"] / "run.json", meta)


def _prune_unfinished(ws, rd: Path, sources: list[str]) -> None:
    """Drop record lines of URLs not marked ok (a crash between writing records and marking them done)."""
    con = _db(ws, rd / "done.sqlite")
    ok = {u for (u,) in con.execute("SELECT url FROM items WHERE status='ok'")}
    con.close()
    for src in sources:
        path = rd / "out" / f"{src}.jsonl"
        if not path.is_file():
            continue
        kept = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    if json.loads(line).get("_url") in ok:
                        kept.append(line if line.endswith("\n") else line + "\n")
                except ValueError:
                    continue
        atomic_write(path, "".join(kept))


async def _check_endpoints(ws, ds: str, sources: list[str], client) -> None:
    """Dedicated scrapers and parameters change over time: refuse a run whose target/serp source names an endpoint
    or a parameter the Web API no longer lists, before anything is spent."""
    problems = []
    for src in sources:
        try:
            spec = S.load_source(ws, ds, src)
        except (OSError, S.SpecError):
            continue  # validate_sources reports it
        for key, sec in (("discovery", spec.discovery or {}), ("extract", spec.extract or {})):
            if ep := sec.get("endpoint"):
                if p := await client.check_endpoint(ep) or await client.check_params(ep, sec.get("params")):
                    problems.append(f"{src}: {key}: {p}")
    if problems:
        raise RunError("; ".join(problems) + " (net.scrapers shows the current endpoints and parameters)")


async def run(ws, ds: str, sources=None, *, limits=None, client, progress_cb=None, stop_check=None) -> str:
    """Start, resume or retry a full run and wait for it to end. Returns the run id.

    limits: max_urls (per source), max_pages (crawler), keep_raw (default True), concurrency, parse_concurrency,
    breaker {min_samples, max_failure_rate, max_block_rate, max_thin_rate}, crawl_timeout, estimate_id, run_id.
    The mode comes from the estimate (estimate_id): 'resume' continues its run (unfinished discovery restarts,
    items marked ok are skipped, failed ones retried), 'retry_failed' re-attempts only the failed items of its run,
    'new' starts a new run. limits.run_id resumes that run directly. The client must not carry a ledger hook:
    requests are ledgered here as kind 'run'."""
    from dsb import qa  # lazy: qa imports this module

    limits = dict(limits or {})
    qa.config(limits)  # a bad limits.qa fails before anything is created or marked running
    est = load_estimate(ws, limits["estimate_id"]) if limits.get("estimate_id") else {}
    if est.get("dataset") not in (None, ds):
        raise RunError(f"estimate {est['id']} is for dataset {est['dataset']!r}, not {ds!r}")
    mode = est.get("mode") or "new"
    run_id = limits.get("run_id") or (est.get("run_id") if mode != "new" else None)
    if not run_id:  # free (GET /v1/scrapers, OPTIONS), before the lock: a scraper or parameter the Web API
        await _check_endpoints(ws, ds, list(sources or S.load_dataset(ws, ds).sources), client)  # dropped
    with ws.lock():
        runs = run_metas(ws, ds)
        target = None
        if run_id:
            target = next((r for r in runs if r["run_id"] == run_id), None)
            if target is None:
                raise RunError(f"unknown run {run_id!r}")
            sources = target["sources"]
        else:
            sources = list(sources or S.load_dataset(ws, ds).sources)
            if not sources:
                raise RunError(f"dataset {ds} has no sources")
        for r in runs:
            if is_active(r) and set(r["sources"]) & set(sources):
                raise RunError(f"run {r['run_id']} is already active for {sorted(set(r['sources']) & set(sources))}; "
                               "stop it or wait for it to end")
        if target is not None:
            meta = target
            rd = runs_dir(ws) / meta["run_id"]
            (rd / "STOP").unlink(missing_ok=True)
            _prune_unfinished(ws, rd, meta["sources"])
            meta.pop("pause", None)  # a paused run resumes like a stopped one (continue_run does it with a repair)
            meta["resumes"] = meta.get("resumes", 0) + 1
            meta["limits"] = {**meta.get("limits", {}), **{k: v for k, v in limits.items() if k != "run_id"}}
            limits = meta["limits"]
            mode = "retry_failed" if mode == "retry_failed" else "resume"
        else:
            specs = validate_sources(ws, ds, sources)
            run_id = _new_run_id()
            rd = runs_dir(ws) / run_id
            rd.mkdir(parents=True)
            meta = {"run_id": run_id, "dataset": ds, "sources": sources, "limits": limits,
                    "estimate_id": limits.get("estimate_id"), "started_at": now_iso(), "discovery": {},
                    "snapshot": snapshot(ws, ds, specs, rd / "snapshot")}
        # The estimate's discovery requests cap each crawler subprocess (DSB_WSA_MAX_REQUESTS).
        meta.update(status="running", pid=os.getpid(), resumed_at=now_iso() if meta.get("resumes") else None,
                    finished_at=None, reason=None, mode=mode,
                    request_caps={s: v.get("discovery_requests") for s, v in (est.get("per_source") or {}).items()}
                    if est else meta.get("request_caps") or {})  # a resume without an estimate keeps the cap
        _save_run(ws, meta)
        _ACTIVE.add(meta["run_id"])
    runner = None
    try:
        runner = _Runner(ws, meta, client, limits, progress_cb, stop_check)
        await runner.execute()
    except BaseException as e:
        # Cancelled (e.g. from /tasks) means stopped and resumable; anything else is a failure.
        cancelled = isinstance(e, (asyncio.CancelledError, KeyboardInterrupt))
        meta.update(status="stopped" if cancelled else "failed", finished_at=now_iso(),
                    reason="cancelled" if cancelled else f"{type(e).__name__}: {e}")
        meta["failure_stage"] = failure_stage(meta)
        _save_run(ws, meta)
        prog = runs_dir(ws) / meta["run_id"] / "progress.json"
        if prog.is_file():
            atomic_write_json(prog, {**json.loads(prog.read_text(encoding="utf-8")), "status": meta["status"],
                                     "reason": meta["reason"], "updated_at": now_iso()})
        raise
    finally:
        _ACTIVE.discard(meta["run_id"])
        if runner is not None:
            runner.close()
    return meta["run_id"]


# ---------------------------------------------------------------------------- continue after a QA pause

TECHNICAL_FETCH = ("render", "user_agent_type")  # what QA may change; geo, locale and cookies are the user's


def _profile_override(meta: dict, rd: Path, profile: dict | None) -> dict:
    """{source: new pinned profile} for what a technical override changes. Refuses (FundamentalChange) whatever
    changes the meaning of the values: geo_location, locale, domains, cookies/headers (QA.md section 4); an
    unchanged geo_location is no change."""
    if not profile:
        return {}
    if not isinstance(profile, dict):
        raise RunError("profile must be an object like {\"render\": \"html\"}")
    snaps = meta["snapshot"]
    bad = sorted(k for k, v in profile.items() if k not in TECHNICAL_FETCH and not (
        k == "geo_location" and all(v == snap["profile"].get("geo_location") for snap in snaps.values())))
    if bad:
        raise FundamentalChange(
            f"refused: profile changes {', '.join(bad)}. Only {', '.join(TECHNICAL_FETCH)} may change without the "
            "user: geo_location, locale, domains and cookies/headers decide what the values mean (QA.md "
            "section 4). Stop and ask the user with AskUserQuestion.", bad)
    if "render" in profile and profile["render"] not in (True, False, None, "html"):
        raise RunError(f"profile.render must be 'html', true, false or null (got {profile['render']!r})")
    if profile.get("user_agent_type") not in (None, *S.USER_AGENT_TYPES):
        raise RunError(f"profile.user_agent_type must be one of {', '.join(S.USER_AGENT_TYPES)} "
                       f"(got {profile['user_agent_type']!r})")
    out = {}
    for src, snap in snaps.items():
        new = dict(snap["profile"])
        if "render" in profile and snap["kind"] == "site":
            new["render"] = "html" if profile["render"] in (True, "html") else None
        if "user_agent_type" in profile:
            new["user_agent_type"] = profile["user_agent_type"]
        if new != snap["profile"]:
            out[src] = new
    return out


def expected_urls(limits: dict | None, src: str) -> int | None:
    """limits.expected_urls for one source: one number for every source, or {source: number}."""
    v = (limits or {}).get("expected_urls")
    v = v.get(src) if isinstance(v, dict) else v
    return int(v) if v else None


def _check_expected_urls(limits: dict, sources: list[str]) -> None:
    v = limits.get("expected_urls")
    values = v.values() if isinstance(v, dict) else [] if v is None else [v]
    if any(isinstance(n, bool) or not isinstance(n, (int, float)) or n < 0 or n != int(n) for n in values):
        raise RunError("limits.expected_urls must be a whole number, or {source: number} per source")
    if isinstance(v, dict) and (unknown := sorted(set(v) - set(sources))):
        raise RunError(f"limits.expected_urls names sources this estimate does not have: {unknown} "
                       f"(sources: {sources})")


def _total_urls(rd: Path, meta: dict, src: str) -> int:
    """URLs the source is expected to have: what discovery found, or (discovery unfinished) the best projection."""
    lim = meta.get("limits") or {}
    cap = lim.get("max_urls")
    found = len(crawl.read_discovered(rd / "discovery" / src / "discovered.jsonl"))
    done = (meta.get("discovery") or {}).get(src, {}).get("done")
    n = found if done else max(found, expected_urls(lim, src) or 0, cap or 0)
    return min(n, cap) if cap else n


def _unit(profile: dict, snap: dict) -> int:
    return ledger.units(render=bool(profile["render"]) and snap["kind"] == "site")


def _consented_units(ws, meta: dict, rd: Path) -> int:
    """The run's consented units: the estimate's, or (an unbounded run) the units projected for its URLs."""
    try:
        est = load_estimate(ws, meta["estimate_id"]) if meta.get("estimate_id") else {}
    except RunError:
        est = {}
    if est.get("units") is not None:
        return int(est["units"])
    return sum(_total_urls(rd, meta, src) * _unit(snap.get("base_profile") or snap["profile"], snap)
               for src, snap in meta["snapshot"].items())


def _allowance(ws, meta: dict, rd: Path) -> dict:
    from dsb import qa  # lazy: qa imports this module

    q = meta.get("qa") or {}
    consented = _consented_units(ws, meta, rd)
    total = int(consented * qa.config(meta.get("limits"))["allowance_pct"] / 100) + int(q.get("extra_allowance", 0))
    spent = int(q.get("spend", 0))
    return {"consented": consented, "allowance": total, "spent": spent, "remaining": max(0, total - spent)}


def qa_allowance(ws, run_id: str, limits: dict | None = None) -> dict:
    """The QA remediation allowance of a run, in units: {consented, allowance (allowance_pct of the run's units, plus
    the extra_allowance of runs from before 2026-11-18), spent (requeues and a dearer profile so far), remaining}.
    With `limits`: what it will be once run() resumes or retries the run with them."""
    meta = load_run(ws, run_id)
    if limits:
        meta["limits"] = {**meta.get("limits", {}), **{k: v for k, v in limits.items() if k != "run_id"}}
    return _allowance(ws, meta, runs_dir(ws) / run_id)


def _projected_extra(ws, meta: dict, rd: Path, new_profiles: dict, requeue: dict) -> int:
    """Units the remediation adds: every requeued URL is fetched again at the new price, and every URL not fetched
    yet costs the difference between the new profile and the one the run started with."""
    con = _db(ws, rd / "done.sqlite")
    total = 0
    for src, snap in meta["snapshot"].items():
        new_u = _unit(new_profiles.get(src, snap["profile"]), snap)
        base_u = _unit(snap.get("base_profile") or snap["profile"], snap)
        fetched = con.execute("SELECT COUNT(*) FROM items WHERE source=?", (src,)).fetchone()[0]
        total += requeue.get(src, 0) * new_u + max(0, _total_urls(rd, meta, src) - fetched) * max(0, new_u - base_u)
    con.close()
    return total


def _requeue_rows(ws, rd: Path, urls) -> list[tuple]:
    """(key, source, url) of the ok items behind these URLs."""
    con = _db(ws, rd / "done.sqlite")
    urls, rows = list(urls), []
    for i in range(0, len(urls), 500):
        chunk = urls[i:i + 500]
        rows += con.execute(f"SELECT key, source, url FROM items WHERE status='ok' AND url IN "
                            f"({','.join('?' * len(chunk))})", chunk).fetchall()
    con.close()
    return rows


def _requeue(ws, rd: Path, rows: list[tuple]) -> None:
    """Mark the items 'requeued' (the run fetches them again); their old records go to qa/requeued.jsonl first,
    because resume prunes the records of items that are not ok."""
    urls = {r[2] for r in rows}
    saved = []
    for src in {r[1] for r in rows}:
        path = rd / "out" / f"{src}.jsonl"
        if path.is_file():
            with open(path, encoding="utf-8") as f:
                saved += [line if line.endswith("\n") else line + "\n" for line in f if _line_url(line) in urls]
    if saved:
        (rd / "qa").mkdir(exist_ok=True)
        with open(rd / "qa" / "requeued.jsonl", "a", encoding="utf-8") as f:
            f.writelines(saved)
    con = _db(ws, rd / "done.sqlite")
    con.executemany("UPDATE items SET status='requeued', stage=NULL, reason='qa requeue', error=NULL, records=0, "
                    "updated_at=? WHERE key=?", [(now_iso(), r[0]) for r in rows])
    con.close()


def _line_url(line: str):
    try:
        return json.loads(line).get("_url")
    except ValueError:
        return None


def _definition_changes(ws, meta: dict, rd: Path) -> list[str]:
    """What the QA loop must never change (QA.md section 4), as it is now against the run's snapshot: the schema, the
    entity keys, and each source's definition (domains, discovery, geo, cookies, browser instructions ...).
    fetch.render is left out: assemble pins it from the parser, which is a technical change."""
    ds, snap, changed = meta["dataset"], rd / "snapshot", []

    def source(path: Path) -> dict:
        spec = S.read_source(path)
        spec.fetch.render = None
        return asdict(spec)

    try:
        live, kept = ws.dataset_dir(ds) / "schema.json", snap / "schema.json"
        if live.is_file() and kept.is_file() and \
                json.loads(live.read_text("utf-8")) != json.loads(kept.read_text("utf-8")):
            changed.append("schema.json")
        if (snap / "dataset.yaml").is_file() and (S.read_dataset(snap / "dataset.yaml").entity or None) != \
                (S.load_dataset(ws, ds).entity or None):
            changed.append("dataset.yaml entity keys")
        for src in meta["snapshot"]:
            live, kept = ws.source_dir(ds, src) / "source.yaml", snap / src / "source.yaml"
            if live.is_file() and kept.is_file() and source(live) != source(kept):
                changed.append(f"{src}/source.yaml")
    except Exception:  # an unreadable definition (bad yaml included) is nothing to refresh a parser into
        changed.append("an unreadable schema or source definition")
    return changed


def _refresh_parser(ws, meta: dict, rd: Path) -> set[str]:
    """Copy the current parser (map.py for target sources) into the run's snapshot; the sources where it differs."""
    changed = set()
    for src, snap in meta["snapshot"].items():
        sd, d = ws.source_dir(meta["dataset"], src), rd / "snapshot" / src
        if snap["kind"] == "site":
            pairs = [(sd / "parser" / "parser.py", d / "parser" / "parser.py"),
                     (sd / "parser" / "parser_config.json", d / "parser" / "parser_config.json")]
        else:
            pairs = [(sd / S.load_source(ws, meta["dataset"], src).extract.get("map", "map.py"), d / "map.py")]
        if not pairs[0][0].is_file():
            raise RunError(f"{src}: {pairs[0][0].name} not found; assemble the parser before refreshing it")
        for a, b in pairs:
            if a.is_file() and (not b.is_file() or a.read_bytes() != b.read_bytes()):
                _copy(a, b)
                changed.add(src)
    return changed


async def continue_run(ws, run_id: str, *, client, refresh_parser: bool = False, requeue_quarantined: bool = False,
                       profile: dict | None = None, progress_cb=None, stop_check=None) -> str:
    """Continue a run that QA paused (QA.md section 2); returns the run id once it ends or pauses again.

    refresh_parser: copy the current parser into the run's snapshot and re-parse the records collected so far from
    raw/, in place and at no request cost (the old records stay in out/<src>.v<n>.jsonl; `_extractor_version`
    becomes the new hash). requeue_quarantined: fetch the quarantined URLs again, with `profile` (render,
    user_agent_type) for them and the rest of the run. Without any of the three the pause is acknowledged: the same
    pause flags no longer pause the run again (they stay warnings).

    The extra spend of requeues and a dearer profile is projected first and refused (AllowanceExceeded) beyond
    what is left of the allowance (allowance_pct of the consented units). A profile changing geo_location, locale
    or domains is refused (FundamentalChange). Both checks run before anything is changed."""
    from dsb import qa  # lazy: qa imports this module

    meta = load_run(ws, run_id)
    if meta.get("status") != "paused" or (meta.get("pause") or {}).get("reason") != "qa":
        raise RunError(f"run {run_id} is {meta.get('status')}, not paused by QA; resume other runs with "
                       "an estimate (lab.estimate resume_run_id)")
    rd = runs_dir(ws) / run_id
    new_profiles = _profile_override(meta, rd, profile)
    if refresh_parser and (changed_defs := _definition_changes(ws, meta, rd)):
        raise FundamentalChange(
            f"refused: {', '.join(changed_defs)} changed since the run started. A new parser may only change how the "
            "existing fields are read; the schema, the entity keys and the source definition are the user's decision "
            "(QA.md section 4). Stop and ask the user with AskUserQuestion.", changed_defs)
    rows = _requeue_rows(ws, rd, qa.quarantined(ws, run_id)) if requeue_quarantined else []
    projected = _projected_extra(ws, meta, rd, new_profiles, Counter(r[1] for r in rows))
    if projected > (remaining := _allowance(ws, meta, rd)["remaining"]):
        raise AllowanceExceeded(projected, remaining)

    with ws.lock():  # flip it to running so nothing else (another process included) touches it while it is repaired
        meta = load_run(ws, run_id)
        if meta.get("status") != "paused" or is_active(meta):
            raise RunError(f"run {run_id} changed state while continuing: {meta.get('status')}")
        paused_reason, paused_qa = meta.get("reason"), json.loads(json.dumps(meta.get("qa")))
        meta.update(status="running", pid=os.getpid(), reason="QA repair in progress")
        _save_run(ws, meta)
        _ACTIVE.add(run_id)
    q = meta.setdefault("qa", {})
    remediation = bool(new_profiles or rows or refresh_parser)
    try:
        if remediation:
            q["fixing"] = True
        else:
            flags = (meta["pause"].get("checkpoint") or {}).get("flags") or []
            q["ack"] = sorted({*q.get("ack", []), *(f"{f['check']}:{f.get('field') or ''}" for f in flags
                                                    if f["severity"] == "pause")})
        q["continues"] = q.get("continues", 0) + 1
        schema_path = rd / "snapshot" / "schema.json"
        schema_bytes = schema_path.read_bytes() if schema_path.is_file() else b""
        # first, what can fail for lack of a file: nothing is changed yet when it does
        changed = _refresh_parser(ws, meta, rd) if refresh_parser else set()
        touched = set(new_profiles)
        for src, new in new_profiles.items():
            snap = meta["snapshot"][src]
            snap.setdefault("base_profile", dict(snap["profile"]))  # what the run started with: the allowance baseline
            snap["profile"] = new
            atomic_write_json(rd / "snapshot" / src / "profile.json", new)
        if rows:
            _requeue(ws, rd, rows)
            qa.unquarantine(ws, run_id, [r[2] for r in rows])
        reparsed = None
        for src in touched | changed:
            meta["snapshot"][src]["extractor_version"] = _tree_hash(rd / "snapshot" / src, schema_bytes)
        _save_run(ws, meta)
        if changed:  # minutes on a big run: not on the event loop (the MCP server answers meanwhile)
            reparsed = await asyncio.to_thread(_reparse, ws, meta, "snapshot", 4, True, changed)
        qa.log_action(ws, run_id, {
            "kind": "continue", "refresh_parser": refresh_parser, "parser_changed": sorted(changed),
            "requeued": len(rows),
            "profile": profile or None, "projected_spend": projected, "acknowledged": not remediation,
            "reparsed": {s: v["ok"] for s, v in (reparsed or {}).get("sources", {}).items()} or None})
    except BaseException:  # a failed repair leaves the run paused and retryable
        meta.update(status="paused", reason=paused_reason)
        meta.pop("qa", None) if paused_qa is None else meta.update(qa=paused_qa)
        _save_run(ws, meta)
        raise
    finally:
        _ACTIVE.discard(run_id)
    return await run(ws, meta["dataset"], None, limits={"run_id": run_id}, client=client, progress_cb=progress_cb,
                     stop_check=stop_check)


# ---------------------------------------------------------------------------- reparse


def reparse(ws, run_id: str, parser: str = "snapshot", *, workers: int = 4, keep_old: bool = False) -> dict:
    """Re-apply the snapshot (or the current) parser/map.py to the raw pages kept by the run. No requests.
    keep_old copies the records as they were to out/<src>.v<n>.jsonl first (continue_run's refresh_parser)."""
    if parser not in ("snapshot", "current"):
        raise ValueError("parser must be 'snapshot' or 'current'")
    meta = load_run(ws, run_id)
    if is_active(meta):
        raise RunError(f"run {run_id} is active; stop it before reparsing")
    return _reparse(ws, meta, parser, workers, keep_old)


def _reparse(ws, meta: dict, parser: str, workers: int, keep_old: bool, only: set | None = None) -> dict:
    run_id = meta["run_id"]
    rd = runs_dir(ws) / run_id
    schema_bytes = (rd / "snapshot" / "schema.json").read_bytes() if (rd / "snapshot" / "schema.json").is_file() else b""
    con = _db(ws, rd / "done.sqlite")
    summary = {"run_id": run_id, "parser": parser, "sources": {}}
    for src in [s for s in meta["sources"] if only is None or s in only]:
        snap = meta["snapshot"][src]
        site = snap["kind"] == "site"
        rel = Path("parser/parser.py") if site else Path("map.py")
        if parser == "snapshot":
            code = rd / "snapshot" / src / rel
            version = snap["extractor_version"]
        else:
            sd = ws.source_dir(meta["dataset"], src)
            code = sd / rel if site else sd / S.load_source(ws, meta["dataset"], src).extract.get("map", "map.py")
            version = "current-" + hashlib.sha256(code.read_bytes() + schema_bytes).hexdigest()[:12]
        rows = con.execute("SELECT key, url, raw, fetched_at, status_code FROM items "
                           "WHERE source=? AND raw IS NOT NULL AND status != 'requeued'", (src,)).fetchall()
        out_path = rd / "out" / f"{src}.jsonl"
        geo = _geo_by_url(out_path)
        reparsed_urls = {r[1] for r in rows if (rd / "raw" / r[2]).is_file()}
        kept = []  # records of pages without raw HTML stay as they were
        if out_path.is_file():
            with open(out_path, encoding="utf-8") as f:
                for line in f:
                    try:
                        if json.loads(line).get("_url") not in reparsed_urls:
                            kept.append(line if line.endswith("\n") else line + "\n")
                    except ValueError:
                        continue

        def one(row):
            key, url, raw, fetched_at, code_ = row
            path = rd / "raw" / raw
            if not path.is_file():
                return row, None, "missing raw", True
            body = gzip.decompress(path.read_bytes()).decode("utf-8", "replace")
            payload = body if site else json.loads(body)
            data, err = sandbox_pool.run(code, "parse" if site else "map", payload, url)
            return row, data, err, False

        stats = {"reparsed": 0, "ok": 0, "failed": 0, "missing_raw": 0, "records": 0}
        lines = []
        sandbox_pool = sandbox.SandboxPool(workers)
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(one, rows))
        finally:
            sandbox_pool.close()
        errors = open(rd / "errors.jsonl", "a", encoding="utf-8")
        for (key, url, raw, fetched_at, status_code), data, err, missing in results:
            if missing:
                stats["missing_raw"] += 1
                continue
            stats["reparsed"] += 1
            recs = to_records(data)
            if err or not recs:
                stats["failed"] += 1
                reason = "error" if err else "empty"
                con.execute("UPDATE items SET status='failed', stage='parse', reason=?, error=?, records=0, "
                            "updated_at=? WHERE key=?", (reason, err or "parser returned nothing", now_iso(), key))
                errors.write(json.dumps({"_source": src, "_url": url, "_run_id": run_id, "stage": "parse",
                                         "reason": reason, "error": err, "reparse": parser}) + "\n")
                continue
            stats["ok"] += 1
            stats["records"] += len(recs)
            prov = {"_source": src, "_url": url, "_fetched_at": fetched_at, "_run_id": run_id,
                    "_extractor_version": version, "_geo": geo.get(url)}
            for r in recs:
                lines.append(json.dumps({**prov, **{k: v for k, v in r.items() if k not in prov}},
                                        ensure_ascii=False, default=str) + "\n")
            con.execute("UPDATE items SET status='ok', stage=NULL, reason=NULL, error=NULL, records=?, updated_at=? "
                        "WHERE key=?", (len(recs), now_iso(), key))
        errors.close()
        if keep_old and stats["reparsed"] and out_path.is_file():
            n = 1 + len(list(out_path.parent.glob(f"{src}.v*.jsonl")))
            shutil.copy2(out_path, out_path.with_name(f"{src}.v{n}.jsonl"))
            stats["kept_as"] = f"{src}.v{n}.jsonl"
        atomic_write(out_path, "".join(kept + lines))
        summary["sources"][src] = stats
    con.close()
    meta.setdefault("reparses", []).append({"at": now_iso(), "parser": parser,
                                            "sources": {s: v["ok"] for s, v in summary["sources"].items()}})
    _save_run(ws, meta)
    return summary


def _geo_by_url(path: Path) -> dict:
    geo = {}
    if path.is_file():
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                geo.setdefault(d.get("_url"), d.get("_geo"))
    return geo


# ---------------------------------------------------------------------------- export (union-schema writers)


def iter_records(ws, run_id: str, sources=None):
    meta = load_run(ws, run_id)
    rd = runs_dir(ws) / run_id
    for src in sources or meta["sources"]:
        path = rd / "out" / f"{src}.jsonl"
        if not path.is_file():
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue  # torn last line of an interrupted run


def explode_record(rec: dict, field: str) -> list[dict]:
    """One row per element of a list field (listing schemas); objects become `field.key` columns."""
    value = rec.get(field)
    if not isinstance(value, list) or not value:
        return [rec]
    base = {k: v for k, v in rec.items() if k != field}
    rows = []
    for el in value:
        if isinstance(el, dict):
            rows.append({**base, **{f"{field}.{k}": v for k, v in el.items()}})
        else:
            rows.append({**base, field: el})
    return rows


def flatten(value, prefix: str = "") -> dict:
    """records-table.tsx flatten: nested objects -> dotted columns, arrays -> JSON text."""
    if not isinstance(value, dict):
        return {prefix or "value": json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value}
    out = {}
    for k, v in value.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(flatten(v, key))
        elif isinstance(v, list):
            out[key] = json.dumps(v, ensure_ascii=False)
        else:
            out[key] = v
    return out


def _as_str(value):
    """parquet_writer._as_str: every column is a string so one schema fits all part files."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


EXPORT_RECORD = "export.json"


def exported(ws, run_id: str) -> bool:
    return (runs_dir(ws) / str(run_id) / EXPORT_RECORD).is_file()


def _reserve(out_dir: Path, base: str, suffixes: list[str]) -> tuple[str, list[Path]]:
    """The first of <base>, <base>-2, <base>-3 ... for which no <stem><suffix> exists yet, with its files created
    empty (exclusively, so a parallel export can't take them): an export never overwrites a file."""
    n = 1
    while True:
        stem, made = base if n == 1 else f"{base}-{n}", []
        try:
            for s in suffixes:
                path = out_dir / f"{stem}{s}"
                with open(path, "x"):
                    made.append(path)
            return stem, made
        except FileExistsError:
            for p in made:
                p.unlink(missing_ok=True)
            n += 1


def export_run(ws, run_id: str, formats=("csv",), explode: str | None = None, *,
               include_quarantined: bool = False, dedupe: bool = True) -> dict:
    """Write <workspace>/exports/<dataset>-<YYYY-MM-DD>.<format> for each format (-2, -3 ... when that name is
    taken: nothing is overwritten) and record the manifest in the run's export.json (absolute paths, `dir` is the
    folder). Partial runs export what they have. Two passes like the finalizer: the column union first, then
    streaming writes. Quarantined records (qa.py) stay out unless include_quarantined, and dedupe removes repeats
    (the same content under one dataset.yaml entity key, else under one URL) and keeps the latest; the manifest
    counts both (quarantined_excluded, duplicates_removed), and key_collisions the entity keys shared by records
    that differ (all kept: the key is coarser than a record)."""
    from dsb import qa  # lazy: qa imports this module

    meta = load_run(ws, run_id)
    formats = tuple(dict.fromkeys(formats))
    unknown = set(formats) - {"jsonl", "csv", "parquet"}
    if unknown or not formats:
        raise ValueError(f"unknown formats {sorted(unknown)}" if unknown else "name at least one format")
    rd = runs_dir(ws) / run_id
    name = meta["dataset"]
    out_dir = ws.make_export_dir(ws.exports_dir)
    sel = qa.select(ws, run_id, include_quarantined=include_quarantined, dedupe=dedupe)
    order = [f for f in ("jsonl", "csv", "parquet") if f in formats]
    stem, reserved = _reserve(out_dir, f"{name}-{datetime.now().strftime('%Y-%m-%d')}", [f".{f}" for f in order])
    try:
        manifest = _write_export(ws, run_id, meta, rd, out_dir, stem, order, explode, sel, include_quarantined,
                                 dedupe)
    except BaseException:
        for p in reserved:
            p.unlink(missing_ok=True)
        raise
    atomic_write_json(rd / EXPORT_RECORD, manifest)
    return manifest


def _write_export(ws, run_id, meta, rd, out_dir, stem, formats, explode, sel, include_quarantined, dedupe) -> dict:
    name = meta["dataset"]

    def rows():
        for pos, rec in enumerate(iter_records(ws, run_id)):
            if pos not in sel["skip"]:
                yield from (explode_record(rec, explode) if explode else [rec])

    columns: list[str] = []
    seen: set[str] = set()
    count = 0
    for r in rows():
        count += 1
        for c in flatten(r):
            if c not in seen:
                seen.add(c)
                columns.append(c)
    columns.sort(key=lambda c: 0 if c.startswith("_") else 1)  # provenance first, then first-seen order
    files = []

    if "jsonl" in formats:
        path = out_dir / f"{stem}.jsonl"
        with open(path, "w", encoding="utf-8") as f:
            for r in rows():
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
        files.append({"format": "jsonl", "path": str(path), "rows": count, "size": path.stat().st_size})
    if "csv" in formats:
        path = out_dir / f"{stem}.csv"
        with open(path, "w", encoding="utf-8-sig", newline="") as f:  # BOM: Excel needs it
            w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
            w.writeheader()
            for r in rows():
                w.writerow({k: _as_str(v) for k, v in flatten(r).items()})
        files.append({"format": "csv", "path": str(path), "rows": count, "size": path.stat().st_size})
    if "parquet" in formats:
        import pyarrow as pa  # lazy: slow to import, and only exports need it
        import pyarrow.parquet as pq

        schema = pa.schema([pa.field(c, pa.string()) for c in columns])
        path = out_dir / f"{stem}.parquet"
        writer = pq.ParquetWriter(path, schema, compression="snappy")
        buf = []
        for r in rows():
            flat = flatten(r)
            buf.append({c: _as_str(flat.get(c)) for c in columns})
            if len(buf) >= 50_000:
                writer.write_table(pa.Table.from_pylist(buf, schema=schema))
                buf = []
        if buf or not count:
            writer.write_table(pa.Table.from_pylist(buf, schema=schema))
        writer.close()
        files.append({"format": "parquet", "path": str(path), "rows": count, "size": path.stat().st_size})
    ents = rd / "entities.jsonl"  # merged entities (lab.entities op=merge): listed next to the per-source files
    if ents.is_file():
        with open(ents, encoding="utf-8") as f:
            files.append({"format": "entities", "path": str(ents), "rows": sum(1 for _ in f), "size": ents.stat().st_size})
    manifest = {"run_id": run_id, "dataset": name, "dir": str(out_dir), "record_count": count, "columns": columns,
                "partial": meta.get("status") != "completed", "status": meta.get("status"), "explode": explode,
                "include_quarantined": include_quarantined, "dedupe": dedupe,
                "quarantined_excluded": sel["quarantined_excluded"], "duplicates_removed": sel["duplicates_removed"],
                "key_collisions": sel["key_collisions"], "files": files, "created_at": now_iso()}
    return manifest


# ---------------------------------------------------------------------------- estimate


def _avg_fixture_bytes(sd: Path) -> int:
    sizes = [p.stat().st_size for p in (sd / "fixtures").glob("page_*.html.gz")]
    return int(sum(sizes) / len(sizes)) if sizes else RAW_BYTES_DEFAULT


def _concurrency(limits: dict, ws=None) -> int:
    try:
        return max(1, int(limits.get("concurrency") or setting("max_concurrency", ws) or 8))
    except ValueError:
        return 8


def _continued_run(ws, ds: str, run_id: str | None, retry_failed: bool) -> dict:
    meta = load_run(ws, run_id) if run_id else latest_run(ws, ds)
    if meta is None:
        raise RunError(f"dataset {ds} has no runs to {'retry' if retry_failed else 'resume'}")
    if meta.get("dataset") != ds:
        raise RunError(f"run {meta['run_id']} belongs to dataset {meta.get('dataset')!r}, not {ds!r}")
    if is_active(meta):
        raise RunError(f"run {meta['run_id']} is still active")
    if not retry_failed and meta.get("status") == "completed":
        raise RunError(f"run {meta['run_id']} is completed; nothing to resume (retry_failed re-attempts failures)")
    return meta


def disk_free_bytes(ws) -> int | None:
    try:
        return shutil.disk_usage(ws.root).free
    except OSError:
        return None


def storage_shortfall(ws, est: dict, keep_raw: bool) -> dict | None:
    """Recheck the workspace volume immediately before launch, including estimates from earlier releases."""
    sizes = est.get("disk_bytes_by_retention") or {}
    needed = sizes.get("with_raw" if keep_raw else "records_only")
    if needed is None and keep_raw == (est.get("limits") or {}).get("keep_raw", True):
        needed = est.get("disk_bytes")
    available = disk_free_bytes(ws)
    if needed is not None and available is not None and needed > available:
        return {"status": "not_started", "reason": "insufficient_disk", "disk_bytes": needed,
                "disk_free_bytes": available, "keep_raw": keep_raw, "max_urls": (est.get("limits") or {}).get("max_urls")}
    return None


def estimate(ws, ds: str, sources=None, limits=None, *, resume_run_id: str | None = None,
             retry_failed: bool = False) -> dict:
    """Requests by kind, cost units, duration and disk for a run, stored as .dataset-builder/estimates/<id>.json.
    Without max_urls a crawled source is unbounded: its page count is unknown until discovery ends, so its cost
    is None unless limits.expected_urls gives a projection (used for the cost figures only, never as a cap).
    resume_run_id / retry_failed estimate continuing that run (retry_failed alone: the latest run); the stored
    `mode` (new | resume | retry_failed) and `run_id` are what run() executes."""
    limits = dict(limits or {})
    meta = None
    if resume_run_id or retry_failed:
        meta = _continued_run(ws, ds, resume_run_id, retry_failed)
        sources = meta["sources"]
        limits = {**{k: v for k, v in (meta.get("limits") or {}).items() if k not in ("estimate_id", "run_id")},
                  **limits}
        con = _db(ws, runs_dir(ws) / meta["run_id"] / "done.sqlite")
        done = {(src, st): n for src, st, n in con.execute("SELECT source, status, COUNT(*) FROM items "
                                                           "GROUP BY source, status")}
        con.close()
    else:
        sources = list(sources or S.load_dataset(ws, ds).sources)
    _check_expected_urls(limits, sources)
    cap = limits.get("max_urls")
    keep_raw = bool(limits.get("keep_raw", True))
    concurrency = _concurrency(limits, ws)
    per_source, by_kind = {}, {}
    units = seconds = 0.0
    records_disk = raw_disk = 0
    unbounded = []
    for src in sources:
        sd = ws.source_dir(ds, src)
        if meta:  # the run's snapshot, not today's files
            spec = S.read_source(runs_dir(ws) / meta["run_id"] / "snapshot" / src / "source.yaml")
            profile = meta["snapshot"][src]["profile"]
        else:
            spec = S.load_source(ws, ds, src)
            profile = resolve_profile(spec, sd)
        disc = spec.discovery or {}
        strategy = disc.get("strategy", "code")
        render = bool(profile["render"])
        test = crawl.latest_crawl_test(ws, ds, src)
        urls = cap
        per_page = 0
        if strategy == "url_list":
            n = len(disc.get("urls") or []) + len(disc.get("queries") or []) * int(disc.get("pages") or 1)
            if disc.get("file") and (sd / disc["file"]).is_file():
                n += sum(1 for ln in (sd / disc["file"]).read_text(encoding="utf-8").splitlines()
                         if ln.strip() and not ln.lstrip().startswith("#"))
            urls = min(n, cap) if cap else n
        elif strategy == "target_search" and not cap:
            urls = None
        # discovery requests
        if strategy == "code":
            per_page = (test.get("urls_found") or 0) / max(test.get("pages_fetched") or 1, 1) if test else 0
            hit = ((meta or {}).get("discovery") or {}).get(src, {}).get("cap_hit")
            if hit and hit["discovered"]:  # a capped session measured the real URLs per request
                per_page = hit["discovered"] / max(hit["requests"], 1)
            disc_reqs = math.ceil(urls / per_page) if urls and per_page else (limits.get("max_pages") or 0)
            if limits.get("max_pages"):
                disc_reqs = min(disc_reqs, limits["max_pages"]) if disc_reqs else limits["max_pages"]
            disc_kind = "rendered" if render else "plain"
        elif strategy == "target_search":
            disc_reqs = len(disc.get("queries") or []) * int(disc.get("pages") or 1)
            disc_kind = "target"
        elif strategy in ("sitemap", "listing"):
            per_page = (test.get("urls_found") or 0) / max(test.get("pages_fetched") or 1, 1) if test else 0
            disc_reqs = math.ceil(urls / per_page) if urls and per_page else len(disc.get("sitemaps") or
                                                                                  disc.get("entry_points") or [])
            disc_kind = "rendered" if render and strategy == "listing" else "plain"
        else:
            disc_reqs, disc_kind = 0, "plain"
        projected = expected_urls(limits, src) if urls is None and not meta else None
        cost_disc = max(disc_reqs, math.ceil(projected / per_page)) if projected and per_page else disc_reqs
        pages = urls or projected or 0
        if meta:
            failed, ok = done.get((src, "failed"), 0), done.get((src, "ok"), 0)
            disc_state = (meta.get("discovery") or {}).get(src) or {}
            if retry_failed:
                urls = pages = failed
                disc_reqs = 0
            elif disc_state.get("done"):  # resume: the discovered items not finished yet, no discovery requests
                n = len(crawl.read_discovered(runs_dir(ws) / meta["run_id"] / "discovery" / src / "discovered.jsonl"))
                urls = min(n, cap) if cap else n
                pages = max(0, urls - ok)
                disc_reqs = 0
            elif urls:
                pages = max(0, urls - ok)
        if urls is None:
            unbounded.append(src)
        page_kind = ("rendered" if render else "plain") if spec.kind == "site" else "target"
        known = urls is not None or projected is not None
        src_units = cost_disc * ledger.units(render=disc_kind == "rendered") + \
            pages * ledger.units(render=page_kind == "rendered")
        src_seconds = (cost_disc * LATENCY_S[disc_kind] + pages * LATENCY_S[page_kind]) / max(concurrency, 1)
        raw = _avg_fixture_bytes(sd) if spec.kind == "site" else 20_000
        records_disk += pages * RECORD_BYTES
        raw_disk += pages * raw
        src_disk = pages * (RECORD_BYTES + (raw if keep_raw else 0))
        for kind, n in ((f"discovery_{disc_kind}", disc_reqs), (page_kind, pages)):
            if n:
                by_kind[kind] = by_kind.get(kind, 0) + n
        per_source[src] = {"kind": spec.kind, "strategy": strategy, "urls": urls, "render": profile["render"],
                           "discovery_requests": disc_reqs, "page_requests": pages if known else None,
                           "projected_urls": projected, "units": int(src_units) if known else None,
                           "est_seconds": int(src_seconds) if known else None, "disk_bytes": int(src_disk) if known else None,
                           "per_url_units": ledger.units(render=page_kind == "rendered"),
                           "crawl_test": test["run_id"] if test else None}
        if not known:
            units = seconds = None
        if units is not None:
            units += src_units
            seconds = max(seconds, src_seconds)  # sources run side by side under one concurrency cap
    sizes = {} if units is None else {"records_only": records_disk, "with_raw": records_disk + raw_disk}
    mode = "retry_failed" if retry_failed else ("resume" if meta else "new")
    est = {"id": secrets.token_hex(4), "dataset": ds, "sources": sources, "limits": limits, "mode": mode,
           "run_id": meta["run_id"] if meta else None,
           "requests_by_kind": by_kind, "units": None if units is None else int(units),
           "est_seconds": None if seconds is None else int(seconds), "disk_free_bytes": disk_free_bytes(ws),
           "disk_bytes": sizes.get("with_raw" if keep_raw else "records_only"), "disk_bytes_by_retention": sizes,
           "concurrency": concurrency, "unbounded": unbounded, "per_source": per_source, "created_at": now_iso()}
    atomic_write_json(ws.state_dir / "estimates" / f"{est['id']}.json", est)
    return est


def load_estimate(ws, estimate_id: str) -> dict:
    path = ws.state_dir / "estimates" / f"{estimate_id}.json"
    if not path.is_file():
        raise RunError(f"unknown estimate {estimate_id!r}; call estimate first")
    return json.loads(path.read_text(encoding="utf-8"))
