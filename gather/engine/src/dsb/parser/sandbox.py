"""Run generated parser code in a credential-free subprocess (port of dataset_runs/worker/parser_pool.py
and parser/runner.py): env allowlist, tmp cwd and HOME, empty PYTHONPATH, rlimits."""
from __future__ import annotations

import json
import os
import queue
import select
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ENV_ALLOW = ("PATH", "LANG", "TMPDIR", "SYSTEMROOT")
CPU_SECONDS = 60
MEMORY_BYTES = 1 << 30

_WORKER = r'''
import inspect, json, os, sys, types
import lxml
from lxml import html as lxml_html

def accepts_url(fn):
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return True
    if any(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in params):
        return True
    return len([p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]) >= 2

_compiled = {}

def call(payload):
    path = payload["path"]
    key = (path, os.stat(path).st_mtime_ns)
    if key not in _compiled:  # compiled once per file version; executed afresh for every page
        with open(path, encoding="utf-8") as f:
            _compiled[key] = compile(f.read(), path, "exec", dont_inherit=True)
    if payload.get("bare"):
        # a field exactly as the generated parser.py loads it (assemble._load): fresh module, nothing injected
        module = types.ModuleType("dsb_field_" + payload["func"].removeprefix("parse_"))
        module.__file__ = path
        ns = module.__dict__
    else:
        ns = {"lxml": lxml, "html": lxml_html, "etree": lxml.etree, "__file__": path, "__name__": "parser"}
    exec(_compiled[key], ns)
    fn = ns.get(payload["func"])
    if not callable(fn):
        raise RuntimeError(payload["func"] + "() not found")
    return fn(payload["html"], payload["url"]) if accepts_url(fn) else fn(payload["html"])

def answer(text):
    try:
        return json.dumps({"ok": True, "data": call(json.loads(text))}, default=str)  # ASCII: stdout follows LANG
    except BaseException as exc:
        return json.dumps({"ok": False, "error": type(exc).__name__ + ": " + str(exc)})

out = sys.stdout
sys.stdout = sys.stderr  # parser prints must not corrupt the result line
if "--serve" in sys.argv:  # a pool worker: one JSON request per line in, one JSON answer per line out
    for line in sys.stdin:
        out.write(answer(line) + "\n")
        out.flush()
else:
    out.write(answer(sys.stdin.read()))
'''


def _set_rlimits() -> None:
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    except (ValueError, OSError):
        # shortcut: macOS rejects every memory rlimit (EINVAL), so only CPU + timeout bound it there
        if sys.platform != "darwin":
            raise


def sandbox_env(home: str) -> dict[str, str]:
    env = {k: os.environ[k] for k in ENV_ALLOW if k in os.environ}
    env.update(HOME=home, PYTHONPATH="")
    return env


def run_field(module_path: str | Path, func: str, html: str, url: str = "", timeout: int = 30,
              bare: bool = False) -> tuple[Any, str | None]:
    """Call `func(html, url)` (or `func(html)`) from `module_path` in the sandbox. Returns (data, error).
    bare: load the file as a parse_<field> module the way the assembled parser does, without the injected
    lxml/html/etree names that whole-file parse()/map() get."""
    payload = json.dumps({"path": str(Path(module_path).resolve()), "func": func, "html": html, "url": url or "",
                          "bare": bare})
    with tempfile.TemporaryDirectory(prefix="dsb-sandbox-") as tmp:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", _WORKER],
                input=payload.encode("utf-8"), capture_output=True, timeout=timeout, cwd=tmp,
                env=sandbox_env(tmp), preexec_fn=_set_rlimits if os.name == "posix" else None,
            )
        except subprocess.TimeoutExpired:
            return None, f"Parser timeout after {timeout}s"
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f"Sandbox failed to start: {exc}"
    try:
        result = json.loads(proc.stdout.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        err = proc.stderr.decode("utf-8", errors="replace")[-500:]
        return None, err or f"Parser subprocess exit {proc.returncode}"
    if result.get("ok"):
        return result.get("data"), None
    return None, result.get("error") or "Parser error"


def run_parser(parser_path: str | Path, html: str, url: str = "", timeout: int = 30) -> tuple[Any, str | None]:
    """Run `parse(html_text, url)` (or legacy 1-arg `parse`) from parser_path. Returns (data, error)."""
    return run_field(parser_path, "parse", html, url, timeout)


def pool_size(limit=None) -> int:
    """Parse workers for a run: the run's parse_concurrency, else every core but one for the engine (2 to 8)."""
    return max(1, int(limit)) if limit else max(2, min(8, (os.cpu_count() or 3) - 1))


class _Worker:
    """One long-lived sandbox process (same env, cwd, HOME and rlimits as run_field) that parses page after page."""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="dsb-sandbox-")
        self.err_path = Path(self.tmp.name) / ".stderr"
        with open(self.err_path, "ab") as err:  # append mode: the parent may truncate it between calls
            self.proc = subprocess.Popen(
                [sys.executable, "-I", "-c", _WORKER, "--serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=err, cwd=self.tmp.name, env=sandbox_env(self.tmp.name),
                preexec_fn=_set_rlimits if os.name == "posix" else None)
        self.calls = 0

    def call(self, request: bytes, timeout: float) -> tuple[Any, str | None, bool]:
        """(data, error, alive). Not alive: the worker timed out or died and must be replaced."""
        self.calls += 1
        os.truncate(self.err_path, 0)
        try:
            self.proc.stdin.write(request)
            self.proc.stdin.flush()
        except OSError:
            return None, self._died(), False
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            return None, f"Parser timeout after {timeout}s", False
        line = self.proc.stdout.readline()
        if not line:
            return None, self._died(), False
        try:
            result = json.loads(line.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None, self._died(), False
        if result.get("ok"):
            return result.get("data"), None, True
        return None, result.get("error") or "Parser error", True

    def _died(self) -> str:
        try:
            rc = self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            rc = None
        err = self.err_path.read_bytes()[-500:].decode("utf-8", errors="replace") if self.err_path.exists() else ""
        return err or f"Parser subprocess exit {rc}"

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for f in (self.proc.stdin, self.proc.stdout):
            f.close()
        self.tmp.cleanup()


class SandboxPool:
    """run_field for many pages (a run, a reparse): long-lived sandbox workers, so a page costs its parse instead
    of a Python and lxml start (about 65 ms, 3-5x a generated parser). Each call still executes the parser file in a
    fresh namespace, as run_field does. A worker is replaced after MAX_CALLS pages (RLIMIT_CPU counts per process),
    after a timeout, and when it dies; a call that a worn worker could not answer is tried once on a fresh one.
    Thread-safe: callers run in threads (asyncio.to_thread, a ThreadPoolExecutor)."""

    MAX_CALLS = 200

    def __init__(self, size: int) -> None:
        self._slots: queue.LifoQueue = queue.LifoQueue()
        for _ in range(max(1, size)):
            self._slots.put(None)  # spawned on first use
        self._closed = False

    def run(self, module_path: str | Path, func: str, html: str, url: str = "", timeout: int = 30,
            bare: bool = False) -> tuple[Any, str | None]:
        if os.name != "posix":  # select() on pipes is POSIX only
            return run_field(module_path, func, html, url, timeout, bare)
        request = (json.dumps({"path": str(Path(module_path).resolve()), "func": func, "html": html,
                               "url": url or "", "bare": bare}) + "\n").encode("ascii")
        worker = self._slots.get()
        try:
            for attempt in (1, 2):
                fresh = worker is None
                if fresh:
                    worker = _Worker()
                data, err, alive = worker.call(request, timeout)
                if not alive:
                    worker.close()
                    worker = None
                    if not fresh and not err.startswith("Parser timeout") and attempt == 1:
                        continue  # a worn worker died (e.g. its CPU rlimit): once more on a fresh one
                elif worker.calls >= self.MAX_CALLS:
                    worker.close()
                    worker = None
                return data, err
        finally:
            if self._closed and worker is not None:
                worker.close()
                worker = None
            self._slots.put(worker)

    def close(self) -> None:
        self._closed = True
        while True:
            try:
                worker = self._slots.get_nowait()
            except queue.Empty:
                return
            if worker is not None:
                worker.close()
