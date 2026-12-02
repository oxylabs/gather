"""MCP server `lab`: offline tools (no network; credential values sit in its env only for export's secret scan).
Results stay under ~8k chars; big views paginate."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import re
import sys
import time
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from typing import Literal

import yaml
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.lowlevel.server import request_ctx
from mcp.types import ToolAnnotations

from dsb.workspace import (MODE_GUIDANCE, SETTINGS, STAGE_INPUTS, STATE_DIRNAME, Workspace, atomic_write, atomic_write_json, ensure_gitignore_line, env_setting, escapes, find_root,
                           is_slug, is_workspace, session_key, settings_mode, shell_session, slug_dirs)

LIMIT = 8000
PAGE_CHARS = 7000
VIEWS = ("digest", "discovery", "links", "structured", "markdown", "simplified", "element", "hints")
VALIDATE_KINDS = ("field", "parser", "crawler", "expected", "plan", "schema")
EXPECTED_OPS = ("save", "patch", "show", "approve")
ENTITY_OPS = ("candidates", "matrix", "merge")
ENTITY_FILES = ("observations.jsonl", "candidates.json", "entities.jsonl", "merge_policies.json")
QA_OPS = ("status", "sample", "compare", "quarantine", "unquarantine", "promote", "actions")
# The engine logs these itself (qa.summary counts them): a logged decision may not borrow their names.
QA_ENGINE_KINDS = ("pause", "continue", "promote", "quarantine", "unquarantine", "raise_allowance", "qa_error")
STORAGE_TYPES = ("local", "s3", "kafka")
START = "/gather:start"
_STEM = re.compile(r"^page_\d+$")

# Codex 0.167.2 runs an MCP tool without asking when it is readOnlyHint, or destructiveHint=false with
# openWorldHint=false (core/src/mcp_tool_call.rs requires_mcp_tool_approval). Claude Code ignores these hints.
READS = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITES_HERE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
REWRITES = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
RUNS_CODE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)


# ---------------------------------------------------------------------------
# shared helpers (mcp_net and cli use them too)
# ---------------------------------------------------------------------------


def mod(name: str):
    """Lazy import of an engine module (some are written in parallel; tests swap them via sys.modules)."""
    return importlib.import_module(f"dsb.{name}")


ENGINE_DIR = Path(__file__).resolve().parent  # the dsb package this server process loaded


def code_fingerprint() -> str:
    """Size and mtime of every engine module on disk (changes on an edit, a plugin update or a removed directory)."""
    h = hashlib.sha1()
    try:
        for p in sorted(ENGINE_DIR.rglob("*.py")):
            st = p.stat()
            h.update(f"{p.relative_to(ENGINE_DIR)}:{st.st_size}:{st.st_mtime_ns};".encode())
    except OSError:
        return ""
    return h.hexdigest()


CODEX_RECONNECT = ("In the Codex prompt, enter /quit. In the same project folder at the shell prompt, run "
                   "codex --no-daemon resume --last. In the resumed Codex prompt, enter /mcp verbose to check "
                   "net and lab, then run $gather:start again.")


class EngineServer(FastMCP):
    """FastMCP that refuses tool calls once the engine code on disk changed after the server started. Modules load
    lazily (mod()), so a long-lived server would run new modules against old ones it imported at start-up
    ("module 'dsb.run' has no attribute ..."), and /reload-plugins keeps running plugin servers whose config did not
    change: they must be reconnected instead."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.code = code_fingerprint()
        self.started = time.strftime("%H:%M:%S")

    async def call_tool(self, name, arguments):
        if code_fingerprint() != self.code:
            recovery = CODEX_RECONNECT if os.environ.get("DSB_HOST") == "codex" else (
                "In Claude Code, open /mcp, choose plugin:gather:lab and select Reconnect. Repeat for "
                "plugin:gather:net, or restart Claude Code.")
            raise ToolError(f"engine_stale: the Gather engine in {ENGINE_DIR} changed after this "
                            f"{self.name} server started (at {self.started}). {recovery}")
        return await super().call_tool(name, arguments)


CODEX = "codex"
_bound: Path | None = None  # the project folder set_workspace bound this process to (Codex only)
_bound_session: str | None = None


def _request_session() -> str | None:
    request = request_ctx.get(None)
    meta = request.meta.model_extra if request and request.meta else {}
    if os.environ.get("DSB_HOST") == CODEX:
        if sid := meta.get("sessionId"):
            return session_key("codex", sid)
        if not _bound_session and (sid := meta.get("threadId")):
            return session_key("codex", sid)
    elif sid := meta.get("claudecode/sessionId"):
        return session_key("claude", sid)
    return None


def bound_codex_root() -> Path | None:
    """Only a project explicitly bound by Codex may supply its workspace key file."""
    return find_root(_bound) if os.environ.get("DSB_HOST") == CODEX and _bound is not None else None


def workspace() -> Workspace:
    if os.environ.get("DSB_HOST") == CODEX and _bound is None:
        raise ToolError("workspace_unset: Codex started this server in the plugin folder. Call set_workspace with "
                        "path=<absolute path of the project folder> on the lab and net servers first.")
    return Workspace(find_root(Path.cwd()), session=_request_session() or _bound_session or shell_session())


def bind_workspace(path: str, session_id: str | None = None) -> dict:
    """Bind the host session. Only Codex needs to change the server working directory."""
    global _bound, _bound_session
    codex = os.environ.get("DSB_HOST") == CODEX
    if not codex and not session_id:
        raise ToolError("Changing the workspace is for Codex only. On Claude Code pass the current session_id.")
    p = Path(path).expanduser()
    if not p.is_absolute() or not p.is_dir():
        raise ToolError(f"set_workspace needs the absolute path of an existing folder, not {path!r}")
    root = find_root(p)
    session = session_key("codex" if codex else "claude", session_id) if session_id else None
    if codex:
        os.chdir(p)
        _bound = p.resolve()
    elif root != find_root(Path.cwd()):
        raise ToolError("Claude Code already runs in its project folder. Bind the session in that workspace.")
    _bound_session = session
    ws = workspace()
    return {"cwd": str(Path.cwd()), "workspace": str(root) if is_workspace(root) else None,
            "session_dir": str(ws.session_dir)}


CODEX_ENGINE = "codex-engine"


def note_engine_for_sandbox() -> None:
    """Record this engine and its installed entry points for Codex's CLI and MCP launchers. Both MCP servers call
    this so a later start can reuse the matching environment without opening uv's cache in the sandbox."""
    data = os.environ.get("DSB_PLUGIN_DATA")
    dsb = Path(sys.executable).parent / "dsb"
    if os.environ.get("DSB_HOST") != CODEX or not data or not dsb.is_file():
        return
    try:
        folder = Path(data)
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f".{CODEX_ENGINE}.{os.getpid()}"
        tmp.write_text(f"{ENGINE_DIR.parents[1]}\n{dsb}\n", encoding="utf-8")
        tmp.replace(folder / CODEX_ENGINE)
    except OSError:
        pass


def check_name(value: str, what: str) -> str:
    if not is_slug(value):
        raise ToolError(f"invalid {what} {value!r}: use lowercase letters, digits, '.', '_' or '-'")
    return value


def source_dir(ws: Workspace, ds: str, src: str, *, must_exist: bool = True) -> Path:
    sd = ws.source_dir(check_name(ds, "dataset"), check_name(src, "source"))
    if must_exist and not sd.is_dir():
        raise ToolError(f"source {ds}/{src} does not exist; add it with /gather:source add")
    return sd


def contained(ws: Workspace, *paths: Path) -> None:
    """The WRITES_HERE tools and the approved net tools run without Codex's prompt: refuse a write that a symlink
    would carry outside."""
    if (p := escapes(ws.root, *paths)) is not None:
        raise ToolError(f"outside_workspace: {p} leads through a symlink to {os.path.realpath(p)}, outside the "
                        f"workspace {ws.root}; Gather writes only inside it. Nothing was written. Ask the "
                        "user to replace the symlink with a real folder or file.")


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _is_path_key(k) -> bool:
    return isinstance(k, str) and (k in ("path", "saved", "dir", "file", "cwd") or k.endswith(("_path", "_dir")))


def _clip(obj, cap: int):
    if isinstance(obj, str):
        return obj if len(obj) <= cap else obj[:cap] + f"…[+{len(obj) - cap} chars]"
    if isinstance(obj, dict):
        # A clipped path is useless to the caller: file paths stay whole, the bulky values around them shrink.
        return {k: v if isinstance(v, str) and _is_path_key(k) else _clip(v, cap) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        n = max(5, cap // 20)
        out = [_clip(v, cap) for v in obj[:n]]
        return out + [f"…[+{len(obj) - n} more]"] if len(obj) > n else out
    return obj


def compact(obj, limit: int = LIMIT) -> str:
    """JSON (or text) under `limit` chars: long strings and lists are clipped first, then the text is cut."""
    text = obj if isinstance(obj, str) else _dumps(obj)
    if len(text) <= limit:
        return text
    if not isinstance(obj, str):
        cap = 2000
        while cap >= 40:
            text = _dumps(_clip(obj, cap))
            if len(text) <= limit:
                return text
            cap //= 2
    return text[: limit - 60] + f"\n…[truncated {len(text) - limit + 60} chars]"


def paginate(text: str, offset: int = 0, size: int = PAGE_CHARS) -> str:
    offset = max(0, int(offset or 0))
    chunk = text[offset: offset + size]
    end = offset + len(chunk)
    footer = f"\n\n[chars {offset}-{end} of {len(text)}" + (f"; next offset={end}]" if end < len(text) else "]")
    return chunk + footer


def _read_json(path: Path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def qa_checkpoint(cp: dict, urls: int = 3) -> dict:
    """A QA checkpoint small enough for a tool result or the terminal: the verdict, and per flag the check, field,
    numbers and a few example URLs."""
    keep = ("check", "field", "value", "threshold", "severity", "action", "acknowledged")
    return {**{k: cp[k] for k in ("source", "n", "status", "cross_validate", "quarantined") if k in cp},
            "flags": [{**{k: f[k] for k in keep if f.get(k) is not None}, "urls": (f.get("urls") or [])[:urls]}
                      for f in cp.get("flags") or []]}


def fundamental(e) -> ToolError:
    """A run.FundamentalChange as the tool error the skills turn into an AskUserQuestion (QA.md section 4)."""
    return ToolError(f"fundamental_change: {e} Details: {compact(list(e.details)[:5], 1500)}")


def _fit(res: dict, key: str) -> dict:
    """Drop trailing entries of res[key] until the JSON fits one result. compact() would clip the URLs inside every
    entry instead, and the URLs are what the caller works with."""
    rows, shown = res[key], len(res[key])
    while shown > 1 and len(_dumps({**res, key: rows[:shown]})) > LIMIT - 200:
        shown -= 1
    return res if shown == len(rows) else {**res, key: rows[:shown], f"{key}_total": len(rows)}


# ---------------------------------------------------------------------------
# status: stages, staleness and the next action, derived from files
# ---------------------------------------------------------------------------

SITE_STAGES = ("explore", "crawler", "schema", "fixtures", "expected", "parser")
# integrate's direct mode: the user's own extractor replaces the generated crawler and parser.
DIRECT_STAGES = ("explore", "schema", "fixtures", "expected", "extractor")
TARGET_STAGES = ("schema", "samples", "map")
# After the build stages, every source goes through the same three: a sample run, a full run, the export.
DELIVERY_STAGES = ("test", "run", "export")
DELIVERY_COMMANDS = tuple(f"/gather:{s} " for s in DELIVERY_STAGES)
STAGE_SKILL = {"explore": "explore", "crawler": "crawler", "schema": "schema", "fixtures": "parser",
               "expected": "parser", "parser": "parser", "extractor": "integrate", "samples": "map", "map": "map",
               **{s: s for s in DELIVERY_STAGES}}
COMPLETE_NOTE = ("complete: every stage is done and the latest run is exported. Review it with "
                 "/gather:status, or start a new run with /gather:run.")


def _crawl_test(ws: Workspace, ds: str, src: str, crawler_dir: Path, declarative: bool) -> dict | None:
    crawl = mod("crawl")
    meta = crawl.latest_crawl_test(ws, ds, src, ok_only=False)
    if meta is None:
        return None
    current = declarative or meta.get("crawler_hash") == crawl.crawler_hash(crawler_dir)
    return {"run": meta.get("run_id"), "ok": bool(meta.get("ok")), "urls": meta.get("urls_found"),
            "error": meta.get("error"), "matches_code": current}


def _delivery(ws: Workspace, ds: str, src: str, runs: list[dict]) -> dict:
    """test / run / export of a source from the dataset's run history (newest first). A completed sample run is the
    test, a completed full run is the run, and an export of the latest run (the latest full one when there is one)
    finishes the source: exporting a run is the user's decision that it is the dataset."""
    R = mod("run")
    done = [m for m in runs if m.get("status") == "completed" and src in (m.get("sources") or [])]
    full = [m for m in done if not R.is_sample(m)]
    latest = (full or done or [None])[0]
    exported = bool(latest) and (R.exported(ws, latest["run_id"]) or
                                 (ws.export_dir(ds, latest["run_id"]) / "manifest.json").is_file())
    return {"test": "done" if done else "todo", "run": "done" if full or exported else "todo",
            "export": "done" if exported else "todo"}


def source_status(ws: Workspace, ds: str, src: str, state: dict, runs: list[dict] | None = None) -> dict:
    sd = ws.source_dir(ds, src)
    spec, spec_error = _source_spec(sd)
    kind = spec.kind if spec else _raw_kind(sd)
    fx = sd / "fixtures"
    st: dict = {"kind": kind, "stages": {}}
    if spec_error:
        st["spec_error"] = spec_error
    stages = st["stages"]
    ev = _read_json(sd / "parser" / "eval.json")
    direct = kind == "site" and bool((spec and (spec.extract or {}).get("cmd")) or (ev or {}).get("cmd"))
    stages["schema"] = "done" if (ws.dataset_dir(ds) / "schema.json").is_file() else "todo"
    if kind == "site":
        stages["explore"] = "done" if (sd / "explore" / "plan.json").is_file() else "todo"
        declarative = (spec.discovery or {}).get("strategy", "code") != "code" if spec else False
        if not direct:
            ct = _crawl_test(ws, ds, src, sd / "crawler", declarative)
            st["crawl_test"] = ct
            if not declarative and not (sd / "crawler" / "main.py").is_file():
                stages["crawler"] = "todo"
            else:
                stages["crawler"] = "done" if ct and ct["ok"] and ct["matches_code"] else "untested"
        n_fx = len(mod("parser.expected").stems(fx)) if fx.is_dir() else 0
        n_exp = len(list(fx.glob("page_*_expected.txt"))) if fx.is_dir() else 0
        st["fixtures"], st["expected"] = n_fx, n_exp
        if stems := mod("qa").auto_qa_stems(ws, ds, src):  # QA promoted these on its own authority: nobody read them
            st["review_recommended"] = stems
        stages["fixtures"] = "done" if n_fx else "todo"
        approved = not ws.is_stale(ds, src, "expected") if n_exp else False
        # Expected data usually covers only some fixtures (the rest test generalisation).
        stages["expected"] = "todo" if not n_exp else ("done" if approved else "review")
        fields = sorted(p.name for p in (sd / "parser" / "fields").glob("*") if p.is_dir()) \
            if (sd / "parser" / "fields").is_dir() else []
        st["fields"] = fields
        if ev:
            ov = ev.get("overall")
            st["eval_f1"] = ov.get("f1") if isinstance(ov, dict) else ov
        if direct:
            st["direct"] = True
            stages["extractor"] = "done" if (ev or {}).get("cmd") else "todo"
        else:
            stages["parser"] = "done" if (sd / "parser" / "parser.py").is_file() and ev else "todo"
    else:
        samples = list((fx / "target").glob("*.json")) if (fx / "target").is_dir() else []
        st["samples"] = len(samples)
        stages["samples"] = "done" if samples else "todo"
        stages["map"] = "done" if (sd / "map.py").is_file() else "todo"
    stages.update(_delivery(ws, ds, src, mod("run").run_metas(ws, ds) if runs is None else runs))
    order = (DIRECT_STAGES if direct else SITE_STAGES if kind == "site" else TARGET_STAGES) + DELIVERY_STAGES
    st["stages"] = {k: stages[k] for k in order}
    approvals = state.get("datasets", {}).get(ds, {}).get("sources", {}).get(src, {}).get("approvals", {})
    st["stale"] = sorted(stage for stage in approvals if stage in STAGE_INPUTS and ws.is_stale(ds, src, stage))
    pending = next((k for k in order if st["stages"][k] != "done"), None)
    st["next"] = f"/gather:{STAGE_SKILL[pending]} {src}" if pending else None  # None: nothing left to do
    st["complete"] = pending is None and not spec_error
    if spec_error:  # a broken spec must not look like a plain site source in some stage
        st["next"] = f"fix datasets/{ds}/sources/{src}/source.yaml: {spec_error}"
    return st


def _source_spec(sd: Path):
    """(SourceSpec, None), or (None, why) for a missing or invalid source.yaml."""
    S = mod("spec")
    try:
        return S.read_source(sd / "source.yaml"), None
    except FileNotFoundError:
        return None, "source.yaml is missing"
    except S.SpecError as e:
        return None, "; ".join(e.errors)
    except (OSError, yaml.YAMLError) as e:
        return None, f"cannot read source.yaml: {str(e)[:200]}"


def _raw_kind(sd: Path) -> str:
    """The kind of a source whose spec failed validation, so a broken target source is not routed to explore."""
    try:
        kind = (yaml.safe_load((sd / "source.yaml").read_text(encoding="utf-8")) or {}).get("kind")
    except (OSError, yaml.YAMLError, AttributeError):
        return "site"
    return kind if kind in mod("spec").SOURCE_KINDS else "site"


def _dataset_spec_errors(ws: Workspace, ds: str) -> list[str]:
    path = ws.dataset_dir(ds) / "dataset.yaml"
    try:
        return mod("spec").validate_dataset(yaml.safe_load(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return ["dataset.yaml is missing"]
    except (OSError, yaml.YAMLError) as e:
        return [f"cannot read dataset.yaml: {str(e)[:200]}"]


def status_data(ws: Workspace, dataset: str | None = None) -> dict:
    R = mod("run")
    state = ws.load_state()
    names = [dataset] if dataset else slug_dirs(ws.datasets_dir)
    config = ws.load_config() if ws.session else state
    active = config.get("active_dataset")
    if active and (not is_slug(active) or not ws.dataset_dir(active).is_dir()):
        active = None
    out = {"workspace": str(ws.root), "session_dir": str(ws.session_dir), "active_dataset": active, "datasets": {},
           "runs": R.list_runs(ws, dataset)}
    metas = R.run_metas(ws, dataset)
    for ds in names:
        check_name(ds, "dataset")
        if not ws.dataset_dir(ds).is_dir():
            raise ToolError(f"dataset {ds!r} not found under {ws.datasets_dir}")
        src_root = ws.dataset_dir(ds) / "sources"
        sources = slug_dirs(src_root)
        d = {"sources": {s: source_status(ws, ds, s, state, [m for m in metas if m.get("dataset") == ds])
                         for s in sources}}
        # A build stage of any source comes before test/run/export, which cover the whole dataset.
        todo = [v["next"] for v in d["sources"].values() if v["next"]]
        d["next"] = next((n for n in todo if not n.startswith(DELIVERY_COMMANDS)), todo[0] if todo else None)
        errors = _dataset_spec_errors(ws, ds)
        d["complete"] = bool(sources) and d["next"] is None and not errors
        if errors:
            d["spec_errors"] = errors
            d["next"] = f"fix datasets/{ds}/dataset.yaml: {'; '.join(errors)}"
        elif d["complete"]:
            d["note"] = COMPLETE_NOTE
        elif not sources:
            d["next"] = "/gather:source add"
        out["datasets"][ds] = d
    return out


def publish_for_mod(ws: Workspace, data: dict, *, selected: str | None = None) -> None:
    """Mirror the derived stages into state.json, where the cockpit mod reads them (it can't run the engine)."""
    try:
        with ws.lock():
            state = ws.load_state()
            for ds, d in data["datasets"].items():
                node = state.setdefault("datasets", {}).setdefault(ds, {})
                if d["next"]:
                    node["next"] = d["next"]
                else:  # nothing left to do: the mod suggests no command
                    node.pop("next", None)
                node.pop("run_spent", None)
                for src, s in d["sources"].items():
                    skill = s["next"].split()[0].rsplit(":", 1)[-1] if s["next"] else None  # "fix" for a broken spec
                    ws.source_state(state, ds, src).update(kind=s["kind"], stage=skill or "export",
                                                           status="active" if skill else "done", stale=bool(s["stale"]))
            state["runs"] = mod("run").list_runs(ws)  # all datasets: the pane lists recent runs
            # What this server was configured with, for processes that get no env (Bash: `dsb status --brief`).
            config = ws.load_config() if ws.session else state
            if selected:
                config["active_dataset"] = selected
                data["active_dataset"] = selected
            config.setdefault("settings", {}).update({k: n for k in SETTINGS if (n := env_setting(k)) is not None})
            if ws.session:
                atomic_write_json(ws.session_dir / "state.json", config, ws.root)
            ws.save_state(state)
    except OSError:  # read-only checkout: the mod just shows less
        pass


def refresh_mirror(ws: Workspace) -> None:
    """Re-derive the status and mirror it for the cockpit mod. A run or an export changes the suggested next step,
    and nothing else republishes before the user's next skill."""
    try:
        publish_for_mod(ws, status_data(ws))
    except Exception:  # a courtesy to the mod: never fail the run or export that called it
        pass


def brief(ws: Workspace, *, for_start: bool = False) -> str:
    context = f"Session folder: {ws.session_dir}"
    if for_start:
        return f"{context}\nFor a fresh build, ask Settings after setup and wait for the submitted choice. On handoff, use the choice from this build."
    try:
        profile = ws.read_profile()
        mode = settings_mode(profile.get("settings"))
        basis = profile.get("basis")
        if profile.get("use") == "integrate" or (isinstance(basis, dict) and basis.get("settings") == "default"):
            mode = None
    except (OSError, ValueError):
        mode = None
    if mode:
        context += "\n" + MODE_GUIDANCE[mode]
    if not is_workspace(ws.root):
        return ("No Gather workspace here (no .dataset-builder/ or datasets/<name>/dataset.yaml). "
                f"Start with {START} <url> - <fields>, <how many>, <format> (one line to an export), "
                f"or /gather:new to set it up stage by stage.\n{context}")
    data = status_data(ws)
    publish_for_mod(ws, data)
    lines = [f"Gather workspace: {data['workspace']}"]
    active = data["active_dataset"]
    if active:
        lines.append(f"Active dataset: {active}")
    for ds, d in data["datasets"].items():
        if active and ds != active:
            continue
        lines.append(f"{ds}: " + (f"next {d['next']}" if d["next"] else d["note"]))
        if d.get("spec_errors"):
            lines.append(f"  INVALID dataset.yaml: {'; '.join(d['spec_errors'])}")
        for src, s in d["sources"].items():
            stages = ", ".join(f"{k} {v}" for k, v in s["stages"].items())
            extra = f"; stale approvals: {', '.join(s['stale'])}" if s["stale"] else ""
            if s.get("review_recommended"):
                extra += f"; review recommended (auto-qa fixtures): {', '.join(s['review_recommended'])}"
            if s.get("spec_error"):
                extra += f"; INVALID source.yaml: {s['spec_error']}"
            lines.append(f"  {src} [{s['kind']}{', direct' if s.get('direct') else ''}]: {stages}{extra}")
    recent = [r for r in data["runs"] if not active or r["dataset"] == active]
    for r in recent[:3]:
        paused = " (QA paused it; /gather:run continues it)" if r.get("pause") else ""
        lines.append(f"run {r['id']} ({r['dataset']}): {r['status']}{paused}, {r['records'] or 0} records, "
                     f"{r['failed'] or 0} failed")
    return "\n".join([*lines, context])


# ---------------------------------------------------------------------------
# page / probe helpers
# ---------------------------------------------------------------------------


def _pages(ws: Workspace, ds: str, src: str, item: str) -> list[dict]:
    """Stored variants (rendered first) of a fixture stem, a fixture or explore-cache URL, or an explore-cache
    .html path: [{variant, html, url}]."""
    F, ex = mod("fetch"), mod("parser.expected")
    fx = ws.source_dir(ds, src) / "fixtures"
    stem = item if _STEM.match(item) else None
    if stem is None and item.startswith(("http://", "https://")):
        stem = next((s for s, u in ex.stem_urls(fx).items() if u == item), None)
    if stem:
        contained(ws, fx / "url_map.json", *(fx / (stem + suffix) for suffix in
                  (".html", ".html.gz", "_rendered.html", "_rendered.html.gz")))
        url = ex.stem_urls(fx).get(stem, "")
        out = [{"variant": v, "html": h, "url": url} for v in ("rendered", "raw")
               if (h := ex.read_html(fx, stem, v == "rendered")) is not None]
        if not out:
            raise ToolError(f"fixture {stem} has no stored HTML")
        return out
    cache = (ws.state_dir / "cache").resolve()
    if item.startswith(("http://", "https://")):
        paths = F.cache_paths(ws, item, F.source_profile(ws, ds, src))
        files, url = [(v, paths[v]) for v in ("rendered", "raw")], item
    elif Path(item).is_absolute() and item.endswith(".html") and Path(item).resolve().parent == cache:
        base = Path(item).resolve().with_suffix("")
        files = [("cache", {"html": base.with_suffix(".html")})]
        url = (_read_json(base.with_suffix(".json")) or {}).get("final_url") or ""
    else:
        raise ToolError(f"{item!r} is not a fixture stem (page_N), a URL or an explore cache .html path")
    out = [{"variant": v, "html": p["html"].read_text(encoding="utf-8", errors="replace"), "url": url}
           for v, p in files if p["html"].is_file()]
    if not out:
        raise ToolError(f"{item} is neither a fixture nor in the explore cache (a URL resolves only while the fetch "
                        "profile is unchanged); pass the `cache_path` net.fetch returned for it, or fetch it first")
    return out


def _validate_plan(plan, diagram: str | None) -> dict:
    errors: list[str] = []
    if not isinstance(plan, dict):
        errors.append("explore/plan.json is missing or not valid JSON")
    else:
        for key in ("user_summary", "site_info", "target_page_type", "navigation_paths", "page_types", "crawl_plan"):
            if key not in plan:
                errors.append(f"plan.json: missing {key!r}")
        paths = plan.get("navigation_paths") or []
        if not isinstance(paths, list) or not paths:
            errors.append("plan.json: navigation_paths must be a non-empty list")
        elif not any(isinstance(p, dict) and p.get("entry_points") for p in paths):
            errors.append("plan.json: no navigation path has entry_points")
        site, cp = plan.get("site_info"), plan.get("crawl_plan")
        if not isinstance(site, dict):
            errors.append("plan.json: site_info must be an object")
            site = {}
        if not isinstance(cp, dict):
            cp = {}
        if not cp.get("steps"):
            errors.append("plan.json: crawl_plan.steps is empty")
        if site.get("sitemap_gz") not in (None, "sibling", "unreadable"):
            errors.append("plan.json: site_info.sitemap_gz must be sibling or unreadable")
        for i, api in enumerate(cp.get("discovered_apis") or []):
            if not isinstance(api, dict) or not isinstance(api.get("replay"), dict):
                errors.append(f"plan.json: crawl_plan.discovered_apis.{i} has no replay: fetch its endpoint with "
                              "net.fetch(mode='single') and record ok, status_code, cache_path")

        def walk(node, path):  # numbers become limits in generated code (DIAGRAM.md rule 1)
            if isinstance(node, dict):
                for k, v in node.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and re.search(
                            r"count|estimate|total|limit|max|pages", k, re.I):
                        errors.append(f"plan.json: numeric {path}{k}={v}; use a descriptive string")
                    walk(v, f"{path}{k}.")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    walk(v, f"{path}{i}.")
        walk(plan, "")
    if diagram is None:
        errors.append("explore/diagram.mmd is missing")
    else:
        errors += [f"diagram.mmd: {e}" for e in mod("html").validate_mermaid(diagram)]
    return {"passed": not errors, "errors": errors}


# ---------------------------------------------------------------------------
# the server
# ---------------------------------------------------------------------------

mcp = EngineServer("lab", instructions=(
    "Offline Gather tools: workspace status, fixture views, probes, expected data, validation, "
    "assembly, evaluation, estimates, reports, entity review and export. No network."))


@mcp.tool(annotations=READS)
async def choose(question: str, ctx: Context, options: list[str] | None = None, allow_custom: bool = False) -> str:
    """Ask one non-secret build question in the client's selection dialog when its native question tool is unavailable."""
    capability = ctx.session.client_params.capabilities.elicitation
    if capability is None or (capability.form is None and capability.url is not None):
        return compact({"status": "unsupported"})
    choices = list(dict.fromkeys(options or []))
    custom = "Enter a different answer"
    field = {"type": "string", "title": "Answer"}
    if choices:
        field["enum"] = choices + ([custom] if allow_custom and custom not in choices else [])
    while True:
        result = await ctx.session.elicit_form(question, {"type": "object", "properties": {"answer": field},
                                                           "required": ["answer"]}, ctx.request_context.request_id)
        if result.action != "accept":
            return compact({"status": result.action})
        answer = (result.content or {}).get("answer")
        if not isinstance(answer, str) or not answer.strip() or ("enum" in field and answer not in field["enum"]):
            return compact({"status": "no_answer"})
        if "enum" in field and allow_custom and answer == custom:
            del field["enum"]
            continue
        return compact({"status": "answered", "answer": answer})


@mcp.tool(annotations=READS)
def set_workspace(path: str, session_id: str | None = None) -> str:
    """Bind the project folder and current agent session. Returns the absolute session_dir for profile and drafts."""
    return compact(bind_workspace(path, session_id))


def _explore_context(ws: Workspace, dataset: str, source: str) -> dict:
    sd = source_dir(ws, dataset, source)
    plan_path = sd / "explore/plan.json"
    diagram_path = sd / "explore/diagram.mmd"
    notes_path = sd / "explore/notes.md"
    contained(ws, sd / "source.yaml", plan_path, diagram_path, notes_path, ws.session_dir / "profile.json")
    spec, error = _source_spec(sd)
    if error:
        raise ToolError(error)
    profile = ws.read_profile()
    result = {"dataset": dataset, "source": source, "start_url": spec.extra.get("start_url"), "domains": spec.domains,
              "fetch": spec.fetch.to_dict(), "preferences": spec.preferences,
              "profile": {k: profile[k] for k in ("goal", "settings", "start") if k in profile}, "plan": None}
    if plan_path.exists():
        plan = _read_json(plan_path)
        if not isinstance(plan, dict):
            raise ToolError("explore/plan.json must contain a JSON object")
        summary = {k: plan[k] for k in ("user_summary", "target_page_type", "recommended_crawl_strategy",
                                        "url_patterns", "declarative_discovery") if k in plan}
        discovery = summary.get("declarative_discovery")
        if isinstance(discovery, dict) and isinstance(discovery.get("sitemaps"), list) and len(discovery["sitemaps"]) > 4:
            locations = discovery.pop("sitemaps")
            summary["saved_sitemap_list"] = {"count": len(locations), "first": locations[0], "last": locations[-1]}
        result["plan"] = summary
    if diagram_path.is_file():
        result["diagram"] = diagram_path.read_text(encoding="utf-8")
    if notes_path.is_file():
        result["notes"] = notes_path.read_text(encoding="utf-8")
    return result


@mcp.tool(annotations=WRITES_HERE)
def status(dataset: str | None = None, view: Literal["full", "next", "explore"] = "full",
           source: str | None = None) -> str:
    """Stages (build, then test, run, export), staleness, runs and the next action per dataset/source, derived from
    the workspace files. Use view="next" for the next action. Use view="explore" with dataset/source on resume
    to read the source settings, saved plan summary, diagram and notes together."""
    ws = workspace()
    if view == "explore":
        if not dataset or not source:
            raise ToolError("Pass dataset and source with view=explore")
        return compact(_explore_context(ws, dataset, source))
    if source is not None:
        raise ToolError("source applies to view=explore")
    if not is_workspace(ws.root):
        return compact({"workspace": None, "next": START})
    R = mod("run")
    contained(ws, ws.state_path, ws.session_dir / "state.json", ws.state_dir / "lock",
              *(R.runs_dir(ws) / str(m.get("run_id")) / "progress.json" for m in R.run_metas(ws)))
    data = status_data(ws, dataset)
    publish_for_mod(ws, data, selected=dataset)
    if view == "next":
        datasets = {}
        for ds, details in data["datasets"].items():
            sources = {}
            for src, state in details["sources"].items():
                sources[src] = {k: state[k] for k in ("next", "spec_error", "stale", "review_recommended")
                                if state.get(k)}
            datasets[ds] = {"next": details["next"], "sources": sources}
            if details.get("spec_errors"):
                datasets[ds]["errors"] = details["spec_errors"]
        return compact({"active_dataset": data["active_dataset"], "datasets": datasets})
    return compact(data)


def _working_path(ws: Workspace, path: Path) -> Path:
    contained(ws, path)
    if path.resolve() != path:
        raise ToolError(f"Expected a plugin working file at {path}, found a symlink")
    return path


def _schema_draft(ws: Workspace, dataset: str | None) -> Path:
    folder = ws.session_dir / "drafts"
    if dataset is not None:
        folder /= check_name(dataset, "dataset")
    return _working_path(ws, folder / "schema.json")


Document = Literal["README.md", "dataset.yaml", "source.yaml", "explore/plan.json", "explore/diagram.mmd",
                   "explore/notes.md"]


def _document_text(path: Path, document: Document, content: dict | str, old_text: str | None,
                   identifier: str) -> tuple[str, str | None]:
    if isinstance(content, str):
        text = content
    elif document.endswith(".yaml"):
        text = yaml.safe_dump(content, allow_unicode=True, sort_keys=False)
    elif document.endswith(".json"):
        text = json.dumps(content, ensure_ascii=False, indent=2) + "\n"
    else:
        raise ToolError(f"{document} needs text")

    if path.exists() and not path.is_file():
        raise ToolError(f"Expected a regular file at {path}")
    previous = path.read_bytes().decode("utf-8") if path.exists() else None
    if old_text is not None:
        if not isinstance(content, str) or not old_text or previous is None or previous.count(old_text) != 1:
            raise ToolError("Read the current document and supply a unique old_text and its replacement text.")
        text = previous.replace(old_text, text, 1)
    if document.endswith(".yaml"):
        spec = mod("spec")
        data = yaml.safe_load(text)
        errors = spec.validate_dataset(data) if document == "dataset.yaml" else spec.validate_source(data)
        if errors:
            raise ToolError("; ".join(errors))
        if data["name" if document == "dataset.yaml" else "id"] != identifier:
            raise ToolError(f"The identifier in {document} must match its workspace folder.")
    elif document == "explore/plan.json" and not isinstance(json.loads(text), dict):
        raise ToolError("explore/plan.json must contain a JSON object")
    return text, previous


@mcp.tool(annotations=REWRITES)
def save_document(dataset: str, document: Document | None = None, content: dict | str | None = None,
                  source: str | None = None, old_text: str | None = None,
                  documents: dict[Document, dict | str] | None = None, validate_plan: bool = False) -> str:
    """Save one document with document/content, or a batch with documents={filename: content}.
    Use one batch for dataset.yaml, README.md and source.yaml, and one for the three explore files.
    Supply source when the batch contains source files. For a single revision old_text must match once.
    YAML/JSON accept objects or text. Markdown/Mermaid require text. Set validate_plan=true on the explore batch
    to check the plan and diagram before saving. A failed gate reports its errors and writes no documents."""
    if documents is None:
        if document is None or content is None:
            raise ToolError("Supply document and content, or a documents mapping")
        documents = {document: content}
    elif not documents or any(arg is not None for arg in (document, content, old_text)):
        raise ToolError("Supply a nonempty documents mapping on its own")

    if validate_plan and not {"explore/plan.json", "explore/diagram.mmd"} <= documents.keys():
        raise ToolError("Pass the plan and diagram together with validate_plan")
    ws = workspace()
    dd = ws.dataset_dir(check_name(dataset, "dataset"))
    dataset_docs = {"dataset.yaml", "README.md"}
    needs_source = bool(documents.keys() - dataset_docs)
    if needs_source != (source is not None):
        raise ToolError("Supply source for source documents only")
    sd = source_dir(ws, dataset, source, must_exist="source.yaml" not in documents) if source is not None else None
    _working_path(ws, ws.state_dir / "lock")
    with ws.lock():
        pending = {}
        contents = {}
        for name, value in documents.items():
            folder = dd if name in dataset_docs else sd
            path = _working_path(ws, folder / name)
            text, previous = _document_text(path, name, value, old_text, dataset if name in dataset_docs else source)
            contents[name] = text
            if text != previous:
                pending[path] = text
        if validate_plan:
            gate = _validate_plan(json.loads(contents["explore/plan.json"]), contents["explore/diagram.mmd"])
            if not gate["passed"]:
                raise ToolError("; ".join(gate["errors"]))
        if "dataset.yaml" in documents:
            ensure_gitignore_line(ws.root, STATE_DIRNAME + "/")
        # Publish the stage markers last so a failed batch can be retried before the next stage starts.
        for path in sorted(pending, key=lambda p: p.name in ("dataset.yaml", "plan.json")):
            atomic_write(path, pending[path], ws.root)
    return compact({"ok": True, "passed": True} if validate_plan else {"ok": True})


@mcp.tool(annotations=REWRITES)
def session(profile: dict | None = None, schema_draft: dict | None = None, dataset: str | None = None) -> str:
    """Update this build's profile or stage a schema draft for a dataset. Profile keys replace previous values,
    null removes a key, and basis entries merge. A named draft can be approved with validate(kind=schema,
    save_draft=true). Returns a short acknowledgement."""
    ws = workspace()
    if (profile is None) == (schema_draft is None):
        raise ToolError("Supply one of profile or schema_draft")
    if dataset is not None and schema_draft is None:
        raise ToolError("dataset applies to a schema draft")
    _working_path(ws, ws.state_dir / "lock")
    with ws.lock():
        if profile is not None:
            path = _working_path(ws, ws.session_dir / "profile.json")
            current = ws.read_profile()
            for key, value in profile.items():
                if value is None:
                    current.pop(key, None)
                elif key == "basis" and isinstance(value, dict):
                    current[key] = {**(current.get(key) or {}), **value}
                else:
                    current[key] = value
            atomic_write_json(path, current, ws.root)
        else:
            # Property order carries the user's field order into the parser and export.
            atomic_write(_schema_draft(ws, dataset), json.dumps(schema_draft, ensure_ascii=False, indent=2) + "\n",
                         ws.root)
    return compact({"ok": True})


@mcp.tool(annotations=WRITES_HERE)
def progress(dataset: str, open_browser: bool = True) -> str:
    """Open the live dashboard on a desktop and return its URL and opened status. Use before a full run.
    Pass open_browser=false for just the link. Over SSH the response includes a port-forward command."""
    ws = workspace()
    check_name(dataset, "dataset")
    contained(ws, ws.dataset_dir(dataset) / "dataset.yaml", ws.state_dir / "runs")
    try:
        return compact(mod("progress").link(ws, dataset, open_browser=open_browser))
    except OSError:
        return compact({"available": False, "message": "The local monitor could not open. Use gather:status for run progress."})


@mcp.tool(annotations=READS)
def page(dataset: str, source: str, stem_or_url: str, view: str = "digest", offset: int = 0,
         xpath: str | None = None, location_contains: str = "") -> str:
    """A view of a fixture (page_N), a fixture/explored URL or an explore-cache .html path: digest | links |
    discovery (offline sitemap counts, groups, first/last URLs; location_contains narrows the locations) |
    structured | markdown | simplified | element (the subtree an `xpath` matches in its ancestor chain,
    <=6000 chars) | hints (markdown of each field's picker hint for this page). Long views are paginated: pass the
    `next offset` from the footer."""
    if view not in VIEWS:
        raise ToolError(f"view must be one of {VIEWS}")
    if view == "element" and not (xpath or "").strip():
        raise ToolError("view=element needs xpath")
    if location_contains and view != "discovery":
        raise ToolError("location_contains requires discovery view")
    ws = workspace()
    sd = source_dir(ws, dataset, source)
    pages = _pages(ws, dataset, source, stem_or_url)
    html_text, url, variant = pages[0]["html"], pages[0]["url"], pages[0]["variant"]
    if view == "discovery":
        return compact(mod("fetch").discovery_view(html_text, url, location_contains))
    H = mod("html")
    if view == "digest":
        text = H.digest(html_text, url)["text"]
    elif view == "links":
        text = "\n".join(f"{x['url']}  {x.get('text', '')[:80]}" for x in H.links(html_text, url))
    elif view == "structured":
        text = json.dumps(H.structured(html_text), ensure_ascii=False, indent=1, default=str)
    elif view == "markdown":
        text = H.extractor_markdown(html_text)
    elif view == "simplified":
        text = H.simplify(html_text)
    elif view == "element":
        text = H.element_context(html_text, xpath)
        if text is None:
            raise ToolError(f"xpath {xpath!r} matches no element on {stem_or_url}")
    else:
        hints = _read_json(sd / "fixtures" / "field_hints.json") or {}
        # hint_extractor.py:84-91: per field, the first hint recorded for this page's URL.
        mine = {f: [h["xpath"] for h in hs if isinstance(h, dict) and h.get("url") == url
                    and (h.get("xpath") or "").strip()][:1] for f, hs in hints.items() if isinstance(hs, list)}
        mine = {f: x for f, x in mine.items() if x}
        sub = H.hint_subtrees(html_text, mine)
        text = "\n\n".join(f"## {f}\n{md}" for f, md in sub.items())
        if missing := sorted(set(mine) - set(sub)):
            text += f"\n\nhint XPath matched nothing for: {', '.join(missing)}"
        text = text.strip() or f"no picker hints for {url or stem_or_url} in fixtures/field_hints.json"
    return paginate(f"[{stem_or_url} · {variant} · {view}]\n" + text, offset)


@mcp.tool(annotations=WRITES_HERE)
async def pick(dataset: str, source: str, stem: str = "page_1", field: str | None = None, open_browser: bool = True,
         record: list[dict] | None = None, candidates: list[str] | None = None, wait_for: str | None = None,
         name_pick: str | None = None) -> str:
    """The click-to-select picker: a saved page of the source, rendered in the user's browser, where they click the
    values they want (a price, a title, every size of a list) and may name each one. Starts a local server on
    127.0.0.1 (once per source; later calls reuse it) and opens the page in the default browser. Returns its URL,
    the saved pages and every pick so far ({id, stem, url, field, xpath, selector, textPreview, suggestedName,
    isRepeatable}). When opened, call pick(wait_for=picker_id, dataset=..., source=...) until the browser
    returns outcome "done" with its picks or "stopped". "waiting" means to repeat the same bounded wait. `field`
    pre-fills the field name, for re-picking one field. Needs saved pages (net.fetch mode="fixture").
    If the browser or its local server cannot open, returns opened=false and numbered candidates from the saved
    page. Present relevant candidates immediately for selection by number. url can be null. An optional
    ssh_command is available when a remote user specifically wants to forward the browser link.
    Chat fallback, nothing opened: `candidates` is a list of text fragments seen on page `stem` (case-insensitive;
    "" lists its first text elements) and returns `candidates` [{n, xpath, text}], at most 40, for the user to choose
    from by number; `record` is a list of {xpath, field?, stem?, type?, repeated?} for the chosen ones, saved to
    fixtures/field_hints.json and selections.jsonl exactly like clicks (`recorded` holds their ids).
    To assign a field and its hint to an existing pick, pass name_pick=<pick id> and field."""
    ws = workspace()
    sd = source_dir(ws, dataset, source)
    P = mod("picker")
    stems = sorted({m.group(1) for f in (sd / "fixtures").glob("page_*.html.gz")
                    if (m := re.match(r"(page_\d+)", f.name))}, key=lambda x: int(x.split("_")[1]))
    if not stems:
        raise ToolError(f"{source} has no saved pages yet: capture 1-3 target pages with "
                        "net.fetch(dataset, source, urls, mode=\"fixture\") first")
    if stem not in stems:
        raise ToolError(f"no saved page {stem!r}; saved pages: {', '.join(stems)}")
    if field and not P._field_ok(field):
        raise ToolError(f"field {field!r} is not a field name (letters, digits, _, . and [])")
    contained(ws, *(sd / "fixtures" / f for f in P.PICK_FILES))
    if name_pick is not None:
        if not field or record is not None or candidates is not None or wait_for is not None:
            raise ToolError("Supply name_pick and field together to name an existing pick.")
        if P.rename_selection(sd / "fixtures", name_pick, field) is None:
            raise ToolError("This pick no longer exists.")
        return compact({"ok": True})
    if wait_for is not None:
        server = P.current_server(ws, dataset, source)
        if server is None or server.picker_id != wait_for:
            raise ToolError("This picker session has ended. Open the picker again to continue.")
        await asyncio.to_thread(server.finished.wait, 20)
        result = {"picker_id": wait_for, "outcome": server.outcome}
        if result["outcome"] == "done":
            result["picks"] = server.final_picks
        return compact(result)
    chosen = []
    for i, p in enumerate(record or []):
        if not isinstance(p, dict) or not isinstance(p.get("xpath"), str) or not p["xpath"].strip():
            raise ToolError(f"record[{i}] needs an xpath")
        st = p.get("stem") or stem
        if st not in stems:
            raise ToolError(f"record[{i}]: no saved page {st!r}; saved pages: {', '.join(stems)}")
        page = _pages(ws, dataset, source, st)[0]
        sel = P.chat_pick(page["html"], p, st, page["url"] or None)
        if sel is None:
            raise ToolError(f"record[{i}]: xpath {p['xpath']!r} matches no element on {st}")
        if (sel := P._clean(sel)) is None:
            raise ToolError(f"record[{i}]: field must be a name like price or offers[].price, type one of "
                            f"{', '.join(P.TYPES)}, repeated true or false")
        chosen.append(sel)
    recorded = [P.record_selection(sd / "fixtures", sel)["id"] for sel in chosen]
    chat = record is not None or candidates is not None
    try:
        url = P.serve(ws, dataset, source, stem, field=field, reopen=open_browser and not chat)
    except OSError:
        url = None  # Text selections use saved fixtures even when the host denies a local listener.
    opened = bool(url and open_browser and not chat and P.open_in_browser(url))
    picks = [{k: v for k, v in s.items() if k != "at"} for s in P.selections(sd / "fixtures")]
    out = {"url": url, "opened": opened, "pages": stems, "picks": picks}
    if url:
        out["picker_id"] = P.current_server(ws, dataset, source).picker_id
    if record is not None:
        out["recorded"] = recorded
    if not opened and open_browser and not chat:
        out.update(P.unopened_help(url))
        candidates = [""]
    else:
        out["tell_user"] = None
    if candidates is not None:
        out["candidates"] = P.candidates(_pages(ws, dataset, source, stem)[0]["html"], candidates)
    return compact(out)


@mcp.tool(annotations=READS)
async def probe(dataset: str, source: str, selector: str, stems: list[str] | None = None) -> str:
    """Values an XPath (or 'css:<selector>') matches, with counts, or 're:<python regex>' over the raw HTML
    (first 20 matches with 80 chars of context; a slow pattern is stopped, so bound it: [^<>]{0,200}, not [^<>]*).
    Runs on each fixture (or `stems`: fixture stems, fixture or explore-cache URLs), raw and rendered."""
    ws = workspace()
    fx = source_dir(ws, dataset, source) / "fixtures"
    H = mod("html")
    regex = selector.startswith("re:")
    if regex:
        try:
            re.compile(selector[3:])
        except re.error as e:
            raise ToolError(f"invalid regex {selector[3:]!r}: {e}") from e
    pages = [(item, p) for item in stems or mod("parser.expected").stems(fx) for p in _pages(ws, dataset, source, item)]
    out = []
    if regex:
        try:
            found = await mod("regex_guard").spans(selector[3:], [p["html"] for _, p in pages], 20)
        except ValueError as e:
            raise ToolError(str(e)) from e
        for (item, p), spans in zip(pages, found):
            html_text = p["html"]
            out.append({"stem": item, "variant": p["variant"], "matches": [
                {"match": html_text[s:e][:200], "context": html_text[max(0, s - 80): e + 80]} for (s, e), _ in spans]})
        return compact({"selector": selector, "results": out})
    for item, p in pages:
        try:
            hits = H.probe(p["html"], selector)
        except ValueError as e:
            raise ToolError(str(e)) from e
        out.append({"stem": item, "variant": p["variant"], "distinct": len(hits), "values": hits[:8]})
    return compact({"selector": selector, "results": out})


@mcp.tool(annotations=REWRITES)
def expected(dataset: str, source: str, op: str, stem: str, data: dict | None = None,
             reviewer: str | None = None) -> str:
    """Expected data for a fixture. op: save (data = full record), patch (data = {field or dotted.path: value}),
    show, approve (records the human approval of the current expected set; stem is ignored)."""
    if op not in EXPECTED_OPS:
        raise ToolError(f"op must be one of {EXPECTED_OPS}")
    ws = workspace()
    sd = source_dir(ws, dataset, source)
    if op == "approve":
        if not list((sd / "fixtures").glob("page_*_expected.txt")):
            raise ToolError("nothing to approve: no expected files yet")
        a = ws.record_approval(dataset, source, "expected", reviewer or "user")
        return compact({"ok": True, "approved_by": a["by"], "at": a["at"]})
    if not _STEM.match(stem or ""):
        raise ToolError(f"invalid stem {stem!r}; expected page_N")
    ex = mod("parser.expected")
    if op == "show":
        got = ex.load(ws, dataset, source, stem)
        return compact({"stem": stem, "data": got} if got is not None else {"stem": stem, "data": None,
                                                                           "note": "no expected file"})
    if data is None:
        raise ToolError(f"op={op} needs data")
    if op == "save":
        return compact(ex.save(ws, dataset, source, stem, data, reviewer))
    return compact(ex.patch(ws, dataset, source, stem, data, reviewer or "user"))


def _validate_schema(ws: Workspace, dataset: str, save_draft: bool, name: str | None,
                     field_description: str | None) -> dict:
    sp = mod("parser.schema_prep")
    updating = save_draft or field_description is not None
    if updating:
        _working_path(ws, ws.state_dir / "lock")
    with ws.lock() if updating else nullcontext():
        target = ws.dataset_dir(dataset) / "schema.json"
        path = _schema_draft(ws, dataset) if save_draft else target
        if updating:
            _working_path(ws, target)
        if not path.is_file():
            raise ToolError(f"{path} is missing")
        text = path.read_text(encoding="utf-8")
        document = json.loads(text)
        schema = sp.normalize_envelope(document)
        errors = sp.validate_schema_rules(schema)
        if not errors and updating:
            fields = schema.get("properties") if isinstance(schema, dict) else None
            if not isinstance(fields, dict) or not fields:
                errors.append("A dataset schema needs named fields in properties.")
            elif field_description is not None:
                if name not in fields:
                    errors.append(f"Unknown schema field {name!r}.")
                else:
                    fields[name]["description"] = field_description
                    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
            if not errors:
                atomic_write(target, text, ws.root)
        return {"passed": not errors, "errors": errors}


@mcp.tool(annotations=RUNS_CODE)
def validate(dataset: str, source: str, kind: str, name: str | None = None,
             implementation: str | dict | None = None, save_draft: bool = False, field_description: str | None = None) -> str:
    """Deterministic gates: field (name = field), parser, crawler, expected, plan, schema.
    Supply implementation to install the generated field module or a crawler file before checking it.
    For a crawler, name defaults to main.py and may also name a template helper or a test_runs probe.
    For test_runs/api_discovery_<timestamp>.json pass the report object as implementation.
    For schema, save_draft validates and saves this dataset's staged draft. To update one field in the existing
    schema instead, pass name and field_description. With neither, only check the existing file."""
    if kind not in VALIDATE_KINDS:
        raise ToolError(f"kind must be one of {VALIDATE_KINDS}")
    ws = workspace()
    sd = source_dir(ws, dataset, source, must_exist=kind != "schema")
    if implementation is not None and kind not in ("field", "crawler"):
        raise ToolError("implementation applies to a field or crawler")
    probe_report = kind == "crawler" and re.fullmatch(r"test_runs/api_discovery_[a-zA-Z0-9_-]{1,64}\.json", name or "")
    if isinstance(implementation, dict):
        if not probe_report:
            raise ToolError("A generated code module needs text")
        implementation = json.dumps(implementation, indent=2, ensure_ascii=False) + "\n"
    if (save_draft or field_description is not None) and kind != "schema":
        raise ToolError("save_draft and field_description apply only to a schema")
    if field_description is not None and (save_draft or not name):
        raise ToolError("Supply name and field_description to update a field in the existing schema.")
    if kind == "field":
        if not name or not mod("parser.schema_prep").FIELD_NAME.fullmatch(name):  # the schema gate's own pattern
            raise ToolError(f"kind=field needs a field name (got {name!r})")
        if implementation is not None:
            path = mod("parser.validate").field_file(sd, name)
            atomic_write(_working_path(ws, path), implementation, ws.root)
        res = mod("parser.validate").validate_field(ws, dataset, source, name)
    elif kind == "parser":
        res = mod("parser.validate").validate_parser(ws, dataset, source)
    elif kind == "expected":
        res = mod("parser.validate").validate_expected(ws, dataset, source)
    elif kind == "crawler":
        if implementation is not None:
            filename = name or "main.py"
            allowed = {"main.py", "discovery_spider.py", "navigation.py", "requirements.txt", "Dockerfile",
                       "test_runs/probe_js.py", "test_runs/validate_pagination.py"}
            if probe_report:
                if not isinstance(json.loads(implementation), dict):
                    raise ToolError("A crawler API discovery report must be a JSON object")
            elif filename not in allowed:
                raise ToolError(f"Unknown crawler file {filename!r}")
            atomic_write(_working_path(ws, sd / "crawler" / filename), implementation, ws.root)
        res = mod("crawl").check_crawler(ws, dataset, source)
    elif kind == "plan":
        plan_file, diagram_file = sd / "explore/plan.json", sd / "explore/diagram.mmd"
        contained(ws, plan_file, diagram_file)
        diagram = diagram_file.read_text(encoding="utf-8") if diagram_file.is_file() else None
        res = _validate_plan(_read_json(plan_file), diagram)
    else:
        res = _validate_schema(ws, dataset, save_draft, name, field_description)
    return compact(res)


@mcp.tool(annotations=WRITES_HERE)
def assemble(dataset: str, source: str) -> str:
    """Bundle parser/fields/* into the self-contained parser/parser.py, then pin source.yaml fetch.render."""
    ws = workspace()
    sd = source_dir(ws, dataset, source)
    contained(ws, *(sd / "parser" / f for f in ("parser.py", "parser.py.tmp", "parser_config.json")),
              sd / "source.yaml")
    try:
        path = mod("parser.assemble").assemble(ws, dataset, source)
    except FileNotFoundError as e:
        raise ToolError(str(e)) from e
    return compact({"path": str(path), "render_pinned": mod("parser.assemble").pin_render(ws, dataset, source)})


@mcp.tool(annotations=RUNS_CODE)
def evaluate(dataset: str, source: str, cmd: str | None = None, min_f1: float | None = None,
             mapper: str | None = None) -> str:
    """Precision/recall/F1 per field over the fixtures (parser.py, or `cmd --html <file> --url <url>`).
    On target/serp sources, supply mapper to install the generated map.py before evaluating it."""
    ws = workspace()
    sd = source_dir(ws, dataset, source)
    if mapper is not None:
        spec = mod("spec").load_source(ws, dataset, source)
        if cmd is not None or spec.kind not in ("target", "serp"):
            raise ToolError("mapper applies to a target or serp source evaluated without cmd")
        if spec.extract.get("map", "map.py") != "map.py":
            raise ToolError("This source uses a custom mapper. Edit the configured module directly.")
        atomic_write(_working_path(ws, sd / "map.py"), mapper, ws.root)
    return compact(mod("parser.evaluate").evaluate(ws, dataset, source, cmd=cmd, min_f1=min_f1))


@mcp.tool(annotations=READS)
def pick_fixtures(dataset: str, source: str, n: int = 6) -> str:
    """Representative URLs from the latest successful crawl test, grouped by path template."""
    ws = workspace()
    source_dir(ws, dataset, source)
    return compact({"urls": mod("crawl").pick_fixtures(ws, dataset, source, n=max(1, min(int(n), 20)))})


@mcp.tool(annotations=WRITES_HERE)
def estimate(dataset: str, sources: list[str] | None = None, limits: dict | None = None,
             resume_run_id: str | None = None, retry_failed: bool = False) -> str:
    """URLs, requests, time and disk of a run; returns the estimate id that net.run requires. resume_run_id continues
    that stopped run (finished URLs are skipped); retry_failed re-attempts the failed URLs of resume_run_id (default:
    the latest run) in the same run. Both take sources and limits from that run. For a requested size set limits.max_urls
    (per source). disk_bytes_by_retention compares keeping raw pages with records only. disk_free_bytes is the space
    available on the workspace volume when measured."""
    ws = workspace()
    check_name(dataset, "dataset")
    for s in sources or []:
        source_dir(ws, dataset, s)
    contained(ws, ws.state_dir / "estimates")
    R = mod("run")
    try:
        est = R.estimate(ws, dataset, sources, limits, resume_run_id=resume_run_id, retry_failed=retry_failed)
    except R.RunError as e:
        raise ToolError(str(e)) from e
    return compact(without_costs(est))


def without_costs(est: dict) -> dict:
    """An estimate without its cost units: what one request costs differs per user (prices, free trials), so nothing
    shows it. The stored estimate keeps them for the run's QA allowance."""
    return {**{k: v for k, v in est.items() if k != "units"},
            "per_source": {s: {k: v for k, v in (d or {}).items() if k not in ("units", "per_url_units")}
                           for s, d in (est.get("per_source") or {}).items()}}


@mcp.tool(annotations=WRITES_HERE)
def report(dataset: str, run_id: str | None = None, fmt: str = "md") -> str:
    """Run (or sample/expected review) report: coverage, null rates, errors by reason. fmt: md | json | html."""
    if fmt not in ("md", "json", "html"):
        raise ToolError("fmt must be md, json or html")
    ws = workspace()
    check_name(dataset, "dataset")
    if fmt == "html":
        R = mod("run")
        rid = run_id or (R.latest_run(ws, dataset) or {}).get("run_id")
        src_root = ws.dataset_dir(dataset) / "sources"
        contained(ws, *([R.runs_dir(ws) / rid / "report.html"] if rid else
                        [ws.state_dir / "review" / dataset / f"{p.name}.html"
                         for p in (src_root.iterdir() if src_root.is_dir() else ()) if p.is_dir()]))
    res = mod("report").report(ws, dataset, run_id=run_id, fmt=fmt)
    return compact({"path": str(res)} if isinstance(res, Path) else res)


@mcp.tool(annotations=WRITES_HERE)
def export(dataset: str, out_dir: str | None = None, storage_type: str = "local") -> str:
    """Write a standalone project (crawler, parser, run.py, README) for the dataset; default folder
    <workspace>/exports/<dataset>/project, and <folder>-2, -3 ... when that one holds anything (nothing is
    replaced). The result holds its absolute path. storage_type (local | s3 | kafka) is the exported run.py's
    default output sink."""
    if storage_type not in STORAGE_TYPES:
        raise ToolError(f"storage_type must be one of {STORAGE_TYPES}")
    ws = workspace()
    check_name(dataset, "dataset")
    out = Path(out_dir) if out_dir else None
    return compact({"path": str(mod("export").export_project(ws, dataset, out, storage_type=storage_type))})


def _entity_call(dataset: str, run_id: str, fn):
    ws = workspace()
    check_name(dataset, "dataset")
    R = mod("run")
    try:
        rd = R.run_dir(ws, run_id)  # a run id becomes a path
        contained(ws, *(rd / f for f in ENTITY_FILES))
        return fn(ws, mod("merge"))
    except (R.RunError, ValueError) as e:
        raise ToolError(str(e)) from e


@mcp.tool(annotations=WRITES_HERE)
def observations(dataset: str, run_id: str) -> str:
    """Join run records into runs/<id>/observations.jsonl by the dataset's exact entity keys (entity_id, null when no
    key is filled). Returns counts (records, with_key, entities, multi_source, groups_by_key, conflicts per field)
    and the file's path; Grep the file, never read it whole."""
    def go(ws, M):
        M.observations(ws, dataset, run_id)
        return M.observation_stats(ws, dataset, run_id)
    return compact(_entity_call(dataset, run_id, go))


@mcp.tool(annotations=WRITES_HERE)
def entities(dataset: str, run_id: str, op: str, policies: dict | None = None, merges: list[list[str]] | None = None,
             threshold: float = 0.88) -> str:
    """Multi-source entity review of a run. op: candidates (fuzzy groups of records across sources that may be one
    entity, for the user to confirm; threshold 0-1), matrix (field x source fill rates, value conflicts and the
    merge policy per field: the coverage-matrix artifact's data), merge (writes runs/<id>/entities.jsonl; policies
    {field | '*': prefer | latest | min | max | union | keep_all | vote | {policy, prefer: [sources]}}; merges =
    the candidate groups the user confirmed, each a list of entity ids to unify)."""
    if op not in ENTITY_OPS:
        raise ToolError(f"op must be one of {ENTITY_OPS}")
    if not 0 < threshold <= 1:
        raise ToolError("threshold must be above 0 and at most 1")

    def go(ws, M):
        if op == "candidates":
            return M.candidates(ws, dataset, run_id, float(threshold))
        if op == "matrix":
            return M.coverage_matrix(ws, dataset, run_id, policies)
        return {"path": str(M.merge(ws, dataset, run_id, policies, merges))}
    return compact(_entity_call(dataset, run_id, go))


def _qa_source(meta: dict, source: str | None) -> str:
    sources = meta.get("sources") or []
    src = source or (meta.get("pause") or {}).get("source") or (sources[0] if len(sources) == 1 else None)
    if src is None:
        raise ToolError(f"run {meta['run_id']} has several sources {sources}: pass source")
    if src not in sources:
        raise ToolError(f"run {meta['run_id']} has no source {src!r} (sources: {sources})")
    return src


def _qa_summary(s: dict) -> dict:
    """The QA summary as the agent sees it: whether the QA allowance has room left, never its units (see
    without_costs)."""
    allowance = s.get("allowance")
    return {**{k: v for k, v in s.items() if k not in ("allowance", "remediation_spend")},
            "allowance_left": None if allowance is None else allowance["remaining"] > 0}


@mcp.tool(annotations=REWRITES)
def qa(dataset: str, run_id: str, op: str, source: str | None = None, k: int = 5, urls: list[str] | None = None,
       extracted: dict | None = None, expected: dict | None = None, reason: str | None = None,
       action: dict | None = None, n: int = 20) -> str:
    """In-run quality control of a run. source defaults to the one that paused it. op: status (why the run paused:
    the checkpoint's flags with example URLs, the QA summary and allowance, the last actions), sample (k random ok
    records, or `urls`: each with its values and the absolute page_md_path an extractor agent reads), compare
    (extracted = {url: values} from independent extractions: per-field agreement and the disagreements), quarantine
    and unquarantine (urls, reason: the records stay in out/ but leave checkpoints, reports and exports), promote
    (urls, expected = {url: values}: stored pages become auto-qa fixtures; values contradicting human-approved
    expected data are refused as fundamental_change), actions (the decision log with `fix_attempts` per field; pass
    `action` = {kind, ...} to log one, not a kind the engine writes)."""
    if op not in QA_OPS:
        raise ToolError(f"op must be one of {QA_OPS}")
    ws = workspace()
    check_name(dataset, "dataset")
    R, Q = mod("run"), mod("qa")
    try:
        meta = R.load_run(ws, run_id)  # also validates the id
        if meta.get("dataset") != dataset:
            raise ToolError(f"run {run_id} belongs to dataset {meta.get('dataset')!r}, not {dataset!r}")
        if op == "actions":
            if action is not None:
                if not isinstance(action, dict) or not isinstance(action.get("kind"), str) or \
                        action["kind"] in QA_ENGINE_KINDS:
                    raise ToolError(f"action needs a kind of your own (not {', '.join(QA_ENGINE_KINDS)}): "
                                    "{kind: 'fix_attempt', field: ..., ...}")
                return compact({"logged": Q.log_action(ws, run_id, action)})
            every = Q.actions(ws, run_id)
            res = {"counts": dict(Counter(a.get("kind") for a in every)),
                   "fix_attempts": dict(Counter(a["field"] for a in every
                                                if a.get("kind") == "fix_attempt" and a.get("field")))}
            rows = every[-max(1, min(int(n), 100)):]
            while len(rows) > 1 and len(_dumps({**res, "actions": rows})) > LIMIT - 200:
                rows = rows[1:]  # what does not fit is the oldest: the newest decisions are the ones that matter
            return compact({**res, "actions": rows})
        if op in ("quarantine", "unquarantine"):
            if not urls:
                raise ToolError(f"op={op} needs urls")
            res = Q.quarantine(ws, run_id, urls, reason, source=source) if op == "quarantine" \
                else Q.unquarantine(ws, run_id, urls)
            return compact(res)
        src = _qa_source(meta, source)
        if op == "status":
            pause = meta.get("pause")
            return compact({"run": {"id": run_id, "status": meta.get("status"), "reason": meta.get("reason")},
                            "pause": {"source": pause.get("source"), "at": pause.get("at"),
                                      "checkpoint": qa_checkpoint(pause.get("checkpoint") or {}, urls=10)}
                            if pause else None,
                            "summary": _qa_summary(Q.summary(ws, run_id)), "last_actions": Q.actions(ws, run_id, 8)})
        if op == "sample":
            res = {"source": src, "samples": Q.sample(ws, run_id, src, k=max(1, min(int(k), 10)), urls=urls),
                   "note": "give each extractor agent only its page_md_path and the field list, never these values"}
            return compact(_fit(res, "samples"))
        if op == "compare":
            if not isinstance(extracted, dict) or not extracted:
                raise ToolError("op=compare needs extracted: {url: {field: value}} from the sample-extractor agents")
            sampled = Q.sample(ws, run_id, src, urls=list(extracted))
            return compact(_fit(Q.compare(ws, dataset, src, sampled, extracted), "disagreements"))
        if not urls or not isinstance(expected, dict):  # promote
            raise ToolError("op=promote needs urls and expected: {url: {field: value}} from the extractor agents")
        stems = Q.promote(ws, dataset, src, run_id, urls, expected)
        return compact({"stems": stems, "review_recommended": Q.auto_qa_stems(ws, dataset, src),
                        "note": "they are fixtures now: validate every field again (kind=field) before assembling"})
    except R.FundamentalChange as e:
        raise fundamental(e) from e
    except R.RunError as e:
        raise ToolError(str(e)) from e


def main() -> None:
    note_engine_for_sandbox()
    mcp.run()
