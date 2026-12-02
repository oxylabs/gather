"""`dsb` command line: status, doctor, hooks, and the terminal paths for runs and exports."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import sys
import time
from pathlib import Path

from dsb.workspace import RESET_STAGES, Workspace, find_root, session_key, shell_session, slug_dirs


def _ws() -> Workspace:
    return Workspace(find_root(Path.cwd()), session=shell_session())


def _print(obj) -> None:
    print(obj if isinstance(obj, str) else json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _sources(ws: Workspace, ds: str, given: str | None) -> list[str]:
    if given:
        return [s for s in given.split(",") if s]
    return slug_dirs(ws.dataset_dir(ds) / "sources")


def _terminal_creds():
    """A plain shell never gets the /plugin configure values: they only reach the plugin's own processes."""
    from dsb import creds

    try:
        return creds.codex_cli_key(_ws()) or creds.load_webapi_creds()
    except creds.MissingCredentials as e:
        raise creds.MissingCredentials(
            "No Oxylabs Web API key in this shell. Export OXYLABS_WEB_API_KEY here; values saved with "
            f"`{creds.CONFIGURE_HINT}` only reach the plugin inside Claude Code.") from e


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_status(a) -> int:
    from dsb import mcp_lab

    if a.brief or a.for_start:
        try:
            _print(mcp_lab.brief(_ws(), for_start=a.for_start))
        except Exception as e:  # --brief feeds skill preambles: never fail
            _print(f"Gather status unavailable: {e.__class__.__name__}: {e}")
        return 0
    ws = _ws()
    data = mcp_lab.status_data(ws, a.dataset)
    mcp_lab.publish_for_mod(ws, data, selected=a.dataset)
    _print(data)
    return 0


def cmd_doctor(a) -> int:
    from dsb import doctor

    if a.hook:
        doctor.hook_session_start(Path.cwd())
        return 0
    info = doctor.doctor(_ws(), probe=a.probe)
    if a.json:
        _print(info)
    else:
        c = info["creds"]
        lines = [f"uv: {info['uv'] or 'missing'}", f"engine: {info['engine']['version']} (python {info['engine']['python']})",
                 f"Web API key: {c['web_api']}",
                 f"workspace: {info['workspace'] or 'none here'}"]
        if "auth_probe" in info:
            lines.append(f"auth probe: {info['auth_probe']['detail']}")
        lines += [f"run {r['run_id']}: {r['status']} {r['done']}/{r['total']}" for r in info["runs_since_last"]]
        lines += [f"warning: {w}" for w in info["warnings"]]
        _print("\n".join(lines))
    return 1 if info["warnings"] else 0


def cmd_hook(a) -> int:
    if a.event == "session-start":
        from dsb import doctor

        data = {}
        if not sys.stdin.isatty():
            try:
                data = json.loads(sys.stdin.read() or "{}")
            except ValueError:
                pass
        try:
            sid = data.get("session_id")
            doctor.hook_session_start(Path(data.get("cwd") or "."), session=session_key("claude", sid) if sid else None)
        except Exception as e:  # a hook must never block the session
            print(f"Gather session check failed: {e.__class__.__name__}", file=sys.stderr)
        return 0
    from dsb import hooks

    try:
        data = json.loads(sys.stdin.read() or "{}")
        out = hooks.posttooluse(data) if a.event == "posttooluse" else hooks.pretooluse(data)
    except Exception as e:  # defer to normal permission rules
        print(f"Gather skipped {a.event}: {e.__class__.__name__}", file=sys.stderr)
        return 0
    if out:
        print(json.dumps(out))
    return 0


def cmd_validate(a) -> int:
    from dsb import mcp_lab

    res = json.loads(mcp_lab.validate(a.dataset, a.source, a.kind, a.name))
    _print(res)
    return 0 if res.get("passed") else 1


def cmd_evaluate(a) -> int:
    from dsb.parser import evaluate

    res = evaluate.evaluate(_ws(), a.dataset, a.source, cmd=a.cmd, min_f1=a.min_f1)
    _print({"overall": res.get("overall"), "per_field": res.get("per_field")})
    return 1 if res.get("overall", {}).get("passed") is False else 0


def _print_pause(ws: Workspace, run_id: str) -> bool:
    """When QA paused the run: say what it found and how to go on (True)."""
    from dsb import mcp_lab, mcp_net
    from dsb import run as R

    meta = mcp_net._json(R.runs_dir(ws) / str(run_id) / "run.json")
    if meta.get("status") != "paused":
        return False
    print(f"\nrun {run_id} paused by QA: {meta.get('reason')}")
    _print(mcp_lab.qa_checkpoint((meta.get("pause") or {}).get("checkpoint") or {}))
    print("Nothing is lost: the run is resumable. To have your agent diagnose and repair the cause, invoke "
          "the gather:run skill in this workspace. To accept these flags and "
          f"continue as is: {mcp_net._dsb(f'run --continue {run_id}')}")
    return True


def _progress_line(*args, **kw):
    print("\r" + " ".join(str(x) for x in args if x is not None), end="", file=sys.stderr)


def cmd_continue(a) -> int:
    """Continue a run QA paused, accepting the flags that paused it (no repair: there is no Claude in a terminal)."""
    from dsb import mcp_net
    from dsb import run as R

    if a.qa:
        print("--qa applies to a new run; a continued run keeps its own.", file=sys.stderr)
        return 1
    ws = _ws()
    c = _terminal_creds()
    meta = R.load_run(ws, a.continue_run)
    if a.dataset and a.dataset != meta.get("dataset"):
        print(f"run {a.continue_run} belongs to dataset {meta.get('dataset')!r}, not {a.dataset!r}.", file=sys.stderr)
        return 1
    run_id = asyncio.run(R.continue_run(ws, a.continue_run, client=mcp_net._client(c), progress_cb=_progress_line))
    mcp_net.refresh_mirror(ws)
    if not _print_pause(ws, run_id):
        print(f"\nrun {run_id} finished")
    return 0


def cmd_run(a) -> int:
    from dsb import mcp_net
    from dsb import run as R

    if a.continue_run:
        return cmd_continue(a)
    if not a.dataset:
        print("gather run: name a dataset (or --continue <run_id>).", file=sys.stderr)
        return 1
    ws = _ws()
    c = _terminal_creds()
    sources = a.sources.split(",") if a.sources else None
    if a.estimate:
        est = mcp_net.load_estimate(ws, a.dataset, sources, a.estimate)
        sources = sources or est.get("sources")  # run what the estimate priced, not every source of the dataset
        if a.max_urls and a.max_urls != (est.get("limits") or {}).get("max_urls"):
            print(f"--max-urls differs from estimate {a.estimate}'s limit; drop --estimate to estimate afresh.",
                  file=sys.stderr)
            return 1
    else:
        limits = {k: v for k, v in (("max_urls", a.max_urls), ("expected_urls", a.expected_urls)) if v}
        if a.no_keep_raw:
            limits["keep_raw"] = False
        est = R.estimate(ws, a.dataset, sources, limits)
    limits = dict(est.get("limits") or {})
    keep_raw = False if a.no_keep_raw else limits.get("keep_raw", True)
    if keep_raw != limits.get("keep_raw", True):
        est = R.estimate(ws, a.dataset, sources, {**limits, "keep_raw": keep_raw},
                         resume_run_id=est.get("run_id"), retry_failed=est.get("mode") == "retry_failed")
    print(f"Estimate {est.get('id')}: {mcp_net.estimate_text(est)}")
    if shortfall := R.storage_shortfall(ws, est, keep_raw):
        print(f"Run did not start. Estimated {shortfall['disk_bytes']:,} bytes, "
              f"with {shortfall['disk_free_bytes']:,} bytes available in the workspace.")
        return 1
    if a.max_urls:
        limits["max_urls"] = a.max_urls
    limits.update(keep_raw=keep_raw, estimate_id=est.get("id"))
    # No Claude here to cross-check or repair: checks only flag and pause (the estimate's own limits.qa tuning stays)
    limits["qa"] = {**(limits["qa"] if isinstance(limits.get("qa"), dict) else {}), "mode": a.qa or "checks"}

    # Ctrl-C cancels; the runner records the run as resumable. `touch runs/<id>/STOP` stops it cleanly.
    run_id = asyncio.run(R.run(ws, a.dataset, sources, limits=limits, client=mcp_net._client(c),
                               progress_cb=_progress_line))
    mcp_net.refresh_mirror(ws)
    if not _print_pause(ws, run_id):
        print(f"\nrun {run_id} finished")
    return 0


def cmd_reparse(a) -> int:
    from dsb import run as R

    _print(R.reparse(_ws(), a.run_id, parser=a.parser))
    return 0


def _outputs(ws: Workspace, ds: str) -> tuple:
    """The formats dataset.yaml declares; CSV when it can't be read (an export must not need it)."""
    from dsb import spec

    try:
        return tuple(spec.load_dataset(ws, ds).outputs) or ("csv",)
    except Exception:
        return ("csv",)


def cmd_export(a) -> int:
    """Both kinds print absolute paths and never overwrite: the result file goes to
    <workspace>/exports/<dataset>-<YYYY-MM-DD>[-N].<format>, the standalone project to
    <workspace>/exports/<dataset>/project[-N]/."""
    ws = _ws()
    if a.run:
        from dsb import mcp_lab
        from dsb import run as R

        manifest = R.export_run(ws, a.run, formats=tuple(a.formats.split(",")) if a.formats else _outputs(ws, a.dataset),
                                explode=a.explode)
        mcp_lab.refresh_mirror(ws)  # the cockpit stops suggesting the export
        _print(manifest)
    else:
        from dsb import export

        _print({"path": str(export.export_project(ws, a.dataset, a.out, storage_type=a.storage_type))})
    return 0


def cmd_report(a) -> int:
    from dsb import report

    res = report.report(_ws(), a.dataset, run_id=a.run, fmt=a.fmt)
    _print(str(res) if isinstance(res, Path) else res)
    return 0


def cmd_progress(a) -> int:
    from dsb import picker, progress

    with progress.make_server(_ws(), a.dataset) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Run progress at {url} (Ctrl-C to close the monitor)", flush=True)
        if not a.no_open:
            picker.open_in_browser(url)
        if picker.no_local_browser() == "ssh":
            print(picker.ssh_tunnel(url), flush=True)
        server.serve_forever()
    return 0


def cmd_pick(a) -> int:
    from dsb import picker

    picker.serve(_ws(), a.dataset, a.source, a.stem, open_browser=not a.no_open, block=True)
    return 0


def cmd_drift(a) -> int:
    from dsb import drift

    ws = _ws()
    _print({s: drift.check_drift(ws, a.dataset, s) for s in _sources(ws, a.dataset, a.source)})
    return 0


def _meta(run_dir: Path) -> dict:
    try:
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def cmd_gc(a) -> int:
    ws = _ws()
    cutoff = time.time() - a.days * 86400
    removed = 0
    for p in (ws.state_dir / "cache").glob("*") if (ws.state_dir / "cache").is_dir() else []:
        if p.is_file() and p.stat().st_mtime < cutoff:
            p.unlink()
            removed += 1
    root = ws.state_dir / "crawl_test"
    for src in root.iterdir() if root.is_dir() else []:
        runs = sorted((p for p in src.glob("run_*") if p.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True)
        # The crawler gate's evidence stays: the newest test, and the newest passing one per dataset and crawler
        # code (check_crawler verifies the code as it is now, which may not be the latest test's).
        keep, seen = set(runs[:1]), set()
        for p in runs:
            meta = _meta(p)
            key = (meta.get("dataset"), meta.get("crawler_hash"))
            if meta.get("ok") and key not in seen:
                seen.add(key)
                keep.add(p)
        for p in runs:
            if p not in keep and p.stat().st_mtime < cutoff:
                shutil.rmtree(p)
                removed += 1
    print(f"removed {removed} cache files / crawl-test dirs older than {a.days} days")
    return 0


def _refuse_without_yes(a, what: str) -> bool:
    if not a.yes:
        print(f"Refusing to {what} without --yes (it cannot be undone).", file=sys.stderr)
    return not a.yes


def cmd_reset(a) -> int:
    scope = f"{a.dataset}/{a.source}" if a.source else a.dataset
    if _refuse_without_yes(a, f"reset the {a.stage} stage of {scope}" + (" and delete its files" if a.files else "")):
        return 1
    _print(_ws().reset_stage(a.dataset, a.source, a.stage, delete_files=a.files))
    return 0


def cmd_delete_run(a) -> int:
    from dsb import run as R

    if _refuse_without_yes(a, f"delete run {a.run_id}"):
        return 1
    _print(R.delete_run(_ws(), a.run_id))
    return 0


def cmd_delete(a) -> int:
    if _refuse_without_yes(a, f"delete dataset {a.dataset}, its sources and its runs"):
        return 1
    _print(_ws().delete_dataset(a.dataset))
    return 0


def cmd_crawl_test(a) -> int:
    from dsb import crawl

    c = _terminal_creds()
    ws = _ws()
    _print(asyncio.run(crawl.crawl_test(ws, a.dataset, a.source, a.max_pages, a.max_urls, c)))
    return 0


def cmd_migrate(a) -> int:
    from dsb import spec

    ws = _ws()
    problems = []
    for p in sorted(ws.datasets_dir.glob("*/dataset.yaml")) + sorted(ws.datasets_dir.glob("*/sources/*/source.yaml")):
        try:
            (spec.read_dataset if p.name == "dataset.yaml" else spec.read_source)(p)
        except Exception as e:
            problems.append(f"{p}: {e}")
    _print("\n".join(problems) or f"specs are at spec_version {spec.SPEC_VERSION}; nothing to migrate")
    return 1 if problems else 0


# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gather", description="Gather engine")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("status", help="workspace stages and next action")
    s.add_argument("dataset", nargs="?")
    s.add_argument("--for-start", action="store_true", help="omit previous build decisions from the start preamble")
    s.add_argument("--brief", action="store_true", help="short text; always exits 0")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("progress", help="view a dataset's live run progress in a local browser")
    s.add_argument("dataset")
    s.add_argument("--no-open", action="store_true", help="print the URL without opening the browser")
    s.set_defaults(fn=cmd_progress)

    s = sub.add_parser("doctor", help="check uv, credentials and runs")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--hook", action="store_true", help="print the SessionStart hook JSON")
    s.add_argument("--probe", action="store_true", help="check the Web API key (GET /v1/scrapers, free)")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("hook", help="Claude Code hook entry points (JSON on stdin)")
    s.add_argument("event", choices=["session-start", "pretooluse", "posttooluse"])
    s.set_defaults(fn=cmd_hook)

    s = sub.add_parser("validate")
    s.add_argument("dataset")
    s.add_argument("source")
    s.add_argument("kind", choices=["field", "parser", "crawler", "expected", "plan", "schema"])
    s.add_argument("name", nargs="?")
    s.set_defaults(fn=cmd_validate)

    s = sub.add_parser("evaluate")
    s.add_argument("dataset")
    s.add_argument("source")
    s.add_argument("--cmd")
    s.add_argument("--min-f1", type=float)
    s.set_defaults(fn=cmd_evaluate)

    s = sub.add_parser("run", help="full run in a terminal (starts at once)")
    s.add_argument("dataset", nargs="?", help="required unless --continue")
    s.add_argument("--sources")
    s.add_argument("--max-urls", type=int)
    s.add_argument("--expected-urls", type=int, help="projected URL count of an unbounded run, for its time estimate "
                                                     "(never a cap)")
    s.add_argument("--estimate")
    s.add_argument("--no-keep-raw", action="store_true")
    s.add_argument("--qa", choices=["checks", "off"],
                   help="in-run quality control (default checks: pause when a check trips; off: none)")
    s.add_argument("--continue", dest="continue_run", metavar="RUN_ID",
                   help="continue a run QA paused, accepting the flags that paused it")
    s.add_argument("--yes", action="store_true", help="accepted for older scripts; a run never asks")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("reparse")
    s.add_argument("run_id")
    s.add_argument("--parser", choices=["snapshot", "current"], default="snapshot")
    s.set_defaults(fn=cmd_reparse)

    s = sub.add_parser("export")
    s.add_argument("dataset")
    s.add_argument("--run")
    s.add_argument("--formats", help="with --run: comma-separated jsonl, csv, parquet (default: the dataset's outputs)")
    s.add_argument("--explode", metavar="FIELD", help="with --run: one row per element of this list field (a listing's "
                                                      "items), its keys as FIELD.<key> columns")
    s.add_argument("--out", help="standalone project folder (default: exports/<dataset>/project)")
    s.add_argument("--storage-type", choices=["local", "s3", "kafka"], default="local",
                   help="the exported run.py's default output sink")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("report")
    s.add_argument("dataset")
    s.add_argument("--run")
    s.add_argument("--fmt", choices=["md", "json", "html"], default="md")
    s.set_defaults(fn=cmd_report)

    s = sub.add_parser("pick")
    s.add_argument("--serve", action="store_true", required=True)
    s.add_argument("dataset")
    s.add_argument("source")
    s.add_argument("stem", nargs="?", default="page_1")
    s.add_argument("--no-open", action="store_true", help="print the URL without opening a browser")
    s.set_defaults(fn=cmd_pick)

    s = sub.add_parser("drift")
    s.add_argument("dataset")
    s.add_argument("source", nargs="?")
    s.set_defaults(fn=cmd_drift)

    s = sub.add_parser("gc", help="prune the explore cache and old crawl-test runs")
    s.add_argument("--cache-days", "--days", dest="days", type=int, default=14)
    s.set_defaults(fn=cmd_gc)

    s = sub.add_parser("reset", help="clear a stage's approvals (and later ones); --files deletes its files")
    s.add_argument("dataset")
    s.add_argument("source", nargs="?")
    s.add_argument("--stage", required=True, choices=list(RESET_STAGES))
    s.add_argument("--files", action="store_true")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_reset)

    s = sub.add_parser("delete-run", help="delete a run's records and raw pages")
    s.add_argument("run_id")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_delete_run)

    s = sub.add_parser("delete", help="delete a dataset, its sources and its runs")
    s.add_argument("dataset")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(fn=cmd_delete)

    s = sub.add_parser("crawl-test", help="crawl test in a terminal (uses OXYLABS_WEB_API_KEY from the environment)")
    s.add_argument("dataset")
    s.add_argument("source")
    s.add_argument("--max-pages", type=int, default=3)
    s.add_argument("--max-urls", type=int, default=50)
    s.set_defaults(fn=cmd_crawl_test)

    s = sub.add_parser("migrate")
    s.set_defaults(fn=cmd_migrate)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # importing the MCP servers runs FastMCP's INFO logging setup, which makes httpx print every Web API request
    logging.getLogger("httpx").setLevel(logging.WARNING)
    a = build_parser().parse_args(argv)
    if a.command == "status" and a.brief:
        return cmd_status(a)
    try:
        return a.fn(a) or 0
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        from dsb.creds import redact

        print(f"gather {a.command}: {redact(str(e))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
