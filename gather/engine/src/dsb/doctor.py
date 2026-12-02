"""Environment checks for `dsb doctor` and the SessionStart hook. Never prints credential values."""
from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
import time
from importlib import metadata
from pathlib import Path

from dsb import creds as C
from dsb.workspace import Workspace, atomic_write_json, find_root, is_workspace, now_iso, shell_session

# userConfig option -> the name the net server sees
_OPTIONS = {"WEB_API_KEY": "DSB_WEB_API_KEY"}


def _env() -> dict:
    """Hook processes get userConfig as CLAUDE_PLUGIN_OPTION_*; map them where the net server sees DSB_*."""
    env = dict(os.environ)
    for opt, name in _OPTIONS.items():
        v = env.get(f"CLAUDE_PLUGIN_OPTION_{opt}")
        if v and not C._val(env, name):
            env[name] = v
    return env


def creds_info(env: dict | None = None) -> dict:
    """{web_api: userConfig | OXYLABS_WEB_API_KEY | none}"""
    env = _env() if env is None else env
    try:
        c = C.load_webapi_creds(env)
        web_api = "userConfig" if (c.source or "").startswith("DSB_") else c.source
    except C.MissingCredentials:
        web_api = "none"
    return {"web_api": web_api}


def probe_auth(env: dict | None = None, *, credential: C.WebApiCreds | None = None) -> dict:
    """GET /v1/scrapers, which costs nothing, sent every time (never the cached discovery): 401 means a bad key.
    status: ok | missing | rejected | not_entitled | unreachable | error."""
    import httpx

    from dsb.providers.webapi import DEFAULT_BASE_URL, client_headers

    env = _env() if env is None else env
    try:
        c = credential if credential is not None else C.load_webapi_creds(env)
    except C.MissingCredentials as e:
        return {"ok": False, "status": "missing", "detail": str(e)}
    base = (env.get("OXYLABS_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    try:
        r = httpx.get(base + "/v1/scrapers", headers={"Authorization": f"Bearer {c.api_key}", **client_headers(env)},
                      timeout=20)
    except httpx.HTTPError as e:
        return {"ok": False, "status": "unreachable", "detail": f"cannot reach the Web API: {e.__class__.__name__}"}
    if r.status_code == 401:
        return {"ok": False, "status": "rejected",
                "detail": f"the Web API rejected the key (HTTP 401). {C.key_setup(env)}"}
    if r.status_code == 403:
        return {"ok": False, "status": "not_entitled", "detail": "the key is not entitled to the Web API (HTTP 403)"}
    if r.status_code != 200:
        return {"ok": False, "status": "error", "detail": f"the Web API answered HTTP {r.status_code}"}
    return {"ok": True, "status": "ok", "detail": "key accepted (HTTP 200)"}


def _marker(ws: Workspace) -> Path:
    return ws.session_dir / "doctor.json"


def runs_since_last(ws: Workspace) -> list[dict]:
    """Runs still running or cut off (their process is gone), or that changed since the previous session."""
    R = importlib.import_module("dsb.run")
    try:
        last = json.loads(_marker(ws).read_text(encoding="utf-8")).get("ts", 0)
    except (OSError, ValueError):
        last = 0
    out = []
    for meta in reversed(R.run_metas(ws)):  # raw run.json: list_runs already maps a dead 'running' to stopped
        rd = ws.state_dir / "runs" / meta["run_id"]
        mtime = max((p.stat().st_mtime for p in (rd / "run.json", rd / "progress.json") if p.exists()), default=0)
        status = meta.get("status", "unknown")
        if status == "running" and not R.is_active(meta):
            status = "interrupted"
        if status in ("running", "interrupted") or mtime > last:
            try:
                prog = json.loads((rd / "progress.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prog = {}
            done, total = prog.get("done") or 0, prog.get("total") or 0
            out.append({"run_id": meta["run_id"], "status": status, "done": done, "total": total,
                        "failed": prog.get("failed"), "pct": int(100 * done / total) if total else None,
                        "error": meta.get("reason")})
    return out


def doctor(ws: Workspace, probe: bool = False) -> dict:
    uv = shutil.which("uv") or shutil.which("uvx")
    try:
        version = metadata.version("oxylabs-dataset-builder")
    except metadata.PackageNotFoundError:
        version = None
    workspace = is_workspace(ws.root)
    invalid = None
    try:
        credential = C.codex_cli_key(ws)
        sources = {"web_api": credential.source} if credential else creds_info()
    except C.InvalidProjectKey as e:
        credential = None
        sources = {"web_api": e.filename}
        invalid = {"ok": False, "status": "invalid", "detail": str(e)}
    info = {"uv": uv, "creds": sources, "engine": {"version": version, "python": sys.version.split()[0]},
            "workspace": str(ws.root) if workspace else None, "runs_since_last": runs_since_last(ws) if workspace else [],
            "warnings": [invalid["detail"]] if invalid else []}
    if not uv:
        info["warnings"].append("uv is not on PATH; install it: https://docs.astral.sh/uv/getting-started/installation/")
    if info["creds"]["web_api"] == "none":
        try:
            C.load_webapi_creds(_env())
        except C.MissingCredentials as e:  # its text names web_api_key
            info["warnings"].append(str(e))
    if probe:
        info["auth_probe"] = invalid or probe_auth(credential=credential)
        if not info["auth_probe"]["ok"] and not invalid:
            info["warnings"].append(info["auth_probe"]["detail"])
    return info


def _run_message(r: dict) -> str | None:
    at = f" at {r['pct']}%" if r["pct"] is not None else ""
    if r["status"] == "interrupted":
        return f"Run {r['run_id']} was interrupted{at}; /gather:run resumes it."
    if r["status"] == "paused":  # quality control stopped it and waits for Claude's repair or the user's decision
        why = f" ({r['error']})" if r.get("error") else ""
        return f"Run {r['run_id']} is paused{at}{why}; /gather:run checks, repairs and continues it."
    if r["status"] in ("failed", "stopped"):
        why = f" ({r['error']})" if r.get("error") else ""
        return f"Run {r['run_id']} {r['status']}{at}{why}; /gather:run resumes it."
    return None


def hook_session_start(root: Path | None = None, *, emit: bool = True, session: str | None = None) -> dict | None:
    """Print (and return) the SessionStart hook JSON; nothing when there is nothing to say."""
    ws = Workspace(find_root(Path(root or os.getcwd())), session=session or shell_session())
    workspace = is_workspace(ws.root)
    if not workspace:
        return None
    info = doctor(ws)
    messages = [m for m in map(_run_message, info["runs_since_last"]) if m] + info["warnings"]
    from dsb.mcp_lab import START, brief

    try:
        context = brief(ws)
    except Exception as e:  # a broken spec must not break session start
        context = f"Gather workspace at {ws.root} (status unavailable: {e.__class__.__name__})"
    c = info["creds"]
    context += "\nOxylabs Web API key: " + ("missing" if c["web_api"] == "none" else f"set ({c['web_api']})") + "."
    if c["web_api"] == "none":
        messages.append(f"{START} walks you through the setup.")
    out: dict = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}
    if messages:
        out["systemMessage"] = "Gather: " + " ".join(messages)
    if ws.state_dir.is_dir():
        atomic_write_json(_marker(ws), {"ts": time.time(), "at": now_iso()}, ws.root)
    if emit:
        print(json.dumps(out))
    return out
