"""Workspace layout, state.json (atomic), the workspace lock and stage staleness/approvals."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

STATE_DIRNAME = ".dataset-builder"


def settings_mode(value: object) -> str | None:
    """Read a saved mode or a submitted picker label, including the host's recommendation suffix."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(recommended|personali[sz]ed)(?: settings| mode)?(?: \(recommended\))?",
                         value.strip().casefold())
    if match:
        return "recommended" if match[1] == "recommended" else "personalized"
    return None


MODE_GUIDANCE = {
    "recommended": "Recommended settings. After the start interview, make the build decisions. After a capped sample export, offer the collection choices.",
    "personalized": ("Personalized settings. Ask each applicable question, including the scope of a new run. "
                     "Mark the suggested option (Recommended) and wait for the user's choice."),
}


def session_key(host: str, session_id: str) -> str:
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        raise ValueError("invalid agent session ID")
    if host not in ("codex", "claude"):
        raise ValueError("unknown agent host")
    return f"{host}-{session_id}"


def shell_session() -> str | None:
    """The host's conversation ID. Codex workers share their root session ID."""
    if sid := os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return session_key("claude", sid)
    if sid := os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID"):
        return session_key("codex", sid)
    return None


# Which inputs each stage depends on; an approval is stale once any of these hashes changes.
STAGE_INPUTS = {
    "explore": ("source",),
    "crawler": ("source", "explore", "crawler"),
    "schema": ("schema",),
    "expected": ("schema", "fixtures", "expected"),
    "fields": ("schema", "fixtures", "profile", "fields"),
    "parser": ("schema", "fixtures", "profile", "fields"),
    "run": ("schema", "profile", "crawler", "parser"),
}
# Build order for resets: resetting a stage drops its approval and every later one.
STAGE_ORDER = ("explore", "crawler", "schema", "fixtures", "expected", "fields", "parser", "run")
RESET_STAGES = ("explore", "crawler", "schema", "fixtures", "expected", "parser")


SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


# userConfig numbers that engine code reads (run._concurrency, the net client).
SETTINGS = ("max_concurrency",)


def _number(raw) -> int | None:
    try:
        return int(float(raw))
    except (TypeError, ValueError, OverflowError):  # unset, or an unexpanded "${user_config.x}"
        return None


def env_setting(key: str, env=None) -> int | None:
    """DSB_<KEY> (the MCP servers), else CLAUDE_PLUGIN_OPTION_<KEY> (hook processes)."""
    env = os.environ if env is None else env
    for prefix in ("DSB_", "CLAUDE_PLUGIN_OPTION_"):
        if (n := _number(env.get(prefix + key.upper()))) is not None:
            return n
    return None


def setting(key: str, ws: "Workspace | None" = None) -> int | None:
    """Use the host setting when available, then the mirror for this workspace and session."""
    n = env_setting(key)
    if n is None and ws is not None:
        n = _number((ws.load_config().get("settings") or {}).get(key))
    return n


def is_slug(name) -> bool:
    return isinstance(name, str) and SLUG.fullmatch(name) is not None


def check_slug(name: str, what: str) -> str:
    """Dataset and source names become paths (rmtree, open): '', '.', '..', '/' and absolute paths never pass."""
    if not is_slug(name):
        raise ValueError(f"invalid {what} {name!r}: use lowercase letters, digits, '.', '_' or '-'")
    return name


def slug_dirs(parent: Path) -> list[str]:
    """Slug-named subdirectories; stray folders (MNIST, .ipynb_checkpoints) are neither datasets nor sources."""
    return sorted(p.name for p in parent.iterdir() if p.is_dir() and is_slug(p.name)) if parent.is_dir() else []


def is_workspace(d: Path) -> bool:
    """A bare datasets/ proves nothing (ML repos, ~/datasets): only our state dir or a dataset spec does."""
    return (d / STATE_DIRNAME).is_dir() or any((d / "datasets").glob("*/dataset.yaml"))


def find_root(start: Path) -> Path:
    start = Path(start).resolve()
    for d in (start, *start.parents):
        if is_workspace(d):
            return d
    return start


def escapes(root: Path, *paths: Path) -> Path | None:
    """The first path that, or whose folder, resolves through symlinks to a place outside root. root is the workspace
    root as resolved when the server bound it (Workspace.root), never resolved again: a workspace folder replaced by
    a symlink later can't move the boundary with it."""
    real_root = Path(root)
    for p in map(Path, paths):
        if any(not Path(os.path.realpath(q)).is_relative_to(real_root) for q in (p.parent, p)):
            return p
    return None


class OutsideWorkspace(ValueError):
    pass


def inside(root: Path, path: Path) -> Path:
    """path with its folder resolved through symlinks, for a write that happens now: refused when it, or the file a
    symlink at path leads to, lies outside root (resolved once, as for escapes())."""
    p = Path(path)
    real = Path(os.path.realpath(p.parent)) / p.name
    real_root = Path(root)
    if not (real.parent.is_relative_to(real_root) and Path(os.path.realpath(real)).is_relative_to(real_root)):
        raise OutsideWorkspace(f"outside_workspace: {p} leads to {os.path.realpath(p)}, outside the workspace {root}; "
                               "Gather writes only inside it. Nothing was written. Ask the user to replace "
                               "the symlink with a real folder or file.")
    return real


def open_inside(root: Path, path: Path, mode: str = "a+"):
    """open() for appending or locking that checks where the file is when it opens it."""
    p = inside(root, path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p = inside(root, p)
    return os.fdopen(os.open(p, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644), mode)


def ensure_gitignore_line(root: Path, line: str) -> None:
    """Append a plugin-owned line under the caller's workspace lock."""
    with open_inside(root, root / ".gitignore") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected a regular .gitignore in the project")
        f.seek(0)
        text = f.read()
        if line not in text.splitlines():
            f.write(("\n" if text and not text.endswith("\n") else "") + line + "\n")


def sqlite_escapes(root: Path, db: Path) -> Path | None:
    """escapes() for an SQLite database, or the first of its files that is a hard link (written in place)."""
    # SQLite 3.53.1, measured 2026-11-17: -wal and -shm land beside the file a symlink resolves to, and a mode=ro
    # read of a WAL database creates them too.
    real = os.path.realpath(db)
    files = [Path(db), *(Path(f"{base}{s}") for base in (db, real) for s in ("-journal", "-wal", "-shm"))]
    if (p := escapes(root, *files)) is not None:
        return p
    return next((p for p in files if p.is_file() and p.stat().st_nlink > 1), None)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_write(path: Path, data: str | bytes, root: Path | None = None) -> None:
    """Write via a temp file in the same dir + rename, so readers never see a partial file. With root: only inside
    it, checked as the file is written."""
    path = Path(path) if root is None else inside(root, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if root is not None:
        path = inside(root, path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, obj, root: Path | None = None) -> None:
    atomic_write(path, json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n", root)


def _hash_paths(paths: list[Path], base: Path) -> str | None:
    files = sorted(p for p in paths if p.is_file())
    if not files:
        return None
    h = hashlib.sha256()
    for p in files:
        h.update(str(p.relative_to(base)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


# Per-process re-entrancy: flock locks belong to the open file, so a nested lock() in the same
# process would deadlock on a second open(); count depth per lock path instead.
_guard = threading.Lock()
_rlocks: dict[str, threading.RLock] = {}
_held: dict[str, list] = {}


class Workspace:
    def __init__(self, root: Path | str, *, session: str | None = None):
        self.root = Path(root).resolve()
        self.session = session

    @property
    def session_dir(self) -> Path:
        """Mutable build configuration. A standalone CLI uses the original workspace layout."""
        if self.session is None:
            return self.state_dir
        return self.state_dir / "sessions" / self.session

    def read_profile(self) -> dict:
        path = inside(self.root, self.session_dir / "profile.json")
        if self.session and (path.parent != self.session_dir or path.is_symlink()):
            raise ValueError("expected a profile in this conversation's session folder")
        profile = self._read_json(path)
        if not isinstance(profile, dict):
            raise ValueError("expected a profile object")
        return profile

    @property
    def state_dir(self) -> Path:
        return self.root / STATE_DIRNAME

    @property
    def datasets_dir(self) -> Path:
        return self.root / "datasets"

    @property
    def state_path(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def exports_dir(self) -> Path:
        return self.root / "exports"

    def export_dir(self, ds: str, name: str) -> Path:
        """A dataset's export folder, visible in the repo (unlike .dataset-builder/): exports/<ds>/project for the
        standalone project, exports/<ds>/<run id> for run exports made before 2026-11-18 (now single files in
        exports/, see run.export_run)."""
        return self.exports_dir / check_slug(ds, "dataset") / name

    def make_export_dir(self, path: Path) -> Path:
        """mkdir -p an export folder; under exports/ that also lists exports/ in the workspace .gitignore (create
        or append, once): exports are data, and a repo should not pick them up by accident."""
        path.mkdir(parents=True, exist_ok=True)
        if path.is_relative_to(self.exports_dir):
            gitignore = self.root / ".gitignore"
            try:
                text = gitignore.read_text(encoding="utf-8") if gitignore.is_file() else ""
                if not any(line.strip().strip("/") == "exports" for line in text.splitlines()):
                    with gitignore.open("a", encoding="utf-8") as f:  # append in place: keeps the user's file mode
                        f.write(("\n" if text and not text.endswith("\n") else "") + "exports/\n")
            except OSError:  # read-only checkout: the export itself still works
                pass
        return path

    def dataset_dir(self, ds: str) -> Path:
        return self.datasets_dir / check_slug(ds, "dataset")

    def source_dir(self, ds: str, src: str) -> Path:
        return self.dataset_dir(ds) / "sources" / check_slug(src, "source")

    def load_state(self) -> dict:
        return self._read_json(self.state_path)

    @staticmethod
    def _read_json(path: Path) -> dict:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def load_config(self) -> dict:
        return self._read_json(inside(self.root, self.session_dir / "state.json"))

    def save_state(self, state: dict) -> None:
        atomic_write_json(self.state_path, state, self.root)

    @contextmanager
    def lock(self):
        """Exclusive workspace lock (fcntl on .dataset-builder/lock); re-entrant within a thread."""
        key = str(self.state_dir / "lock")
        with _guard:
            rl = _rlocks.setdefault(key, threading.RLock())
        with rl:
            entry = _held.get(key)
            if entry is None:
                f = open_inside(self.root, Path(key))
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                entry = _held[key] = [f, 0]
            entry[1] += 1
            try:
                yield
            finally:
                entry[1] -= 1
                if entry[1] == 0:
                    del _held[key]
                    fcntl.flock(entry[0].fileno(), fcntl.LOCK_UN)
                    entry[0].close()

    @staticmethod
    def source_state(state: dict, ds: str, src: str) -> dict:
        """The mutable per-source node: state['datasets'][ds]['sources'][src]."""
        return state.setdefault("datasets", {}).setdefault(ds, {}).setdefault("sources", {}).setdefault(src, {})

    def _input_hash(self, ds: str, src: str, name: str) -> str | None:
        sd, dd = self.source_dir(ds, src), self.dataset_dir(ds)
        if name == "schema":
            return _hash_paths([dd / "schema.json"], dd)
        if name == "source":
            return _hash_paths([sd / "source.yaml"], sd)
        if name == "profile":
            from dsb import spec  # lazy: spec imports workspace helpers

            try:
                prof = spec.read_source(sd / "source.yaml").fetch.to_dict()
            except FileNotFoundError:
                return None
            return hashlib.sha256(json.dumps(prof, sort_keys=True).encode()).hexdigest()
        if name == "fixtures":
            fx = sd / "fixtures"
            return _hash_paths([fx / "url_map.json", *fx.glob("page_*.html.gz")], sd)
        if name == "expected":  # a patch after approval must invalidate it
            return _hash_paths(list((sd / "fixtures").glob("page_*_expected.txt")), sd)
        if name == "fields":
            return _hash_paths(list((sd / "parser" / "fields").rglob("*.py")), sd)
        if name == "parser":
            return _hash_paths([sd / "parser" / "parser.py"], sd)
        if name in ("explore", "crawler"):
            return _hash_paths([p for p in (sd / name).rglob("*") if "__pycache__" not in p.parts], sd)
        raise ValueError(f"unknown input {name!r}")

    def hash_inputs(self, ds: str, src: str, stage: str) -> dict:
        if stage not in STAGE_INPUTS:
            raise ValueError(f"unknown stage {stage!r}; expected one of {sorted(STAGE_INPUTS)}")
        return {name: self._input_hash(ds, src, name) for name in STAGE_INPUTS[stage]}

    def record_approval(self, ds: str, src: str, stage: str, by: str, hashes: dict | None = None) -> dict:
        """Store {by, at, hashes}; hashes default to the current inputs (pass the reviewed ones to be exact)."""
        approval = {"by": by, "at": now_iso(), "hashes": hashes if hashes is not None else self.hash_inputs(ds, src, stage)}
        with self.lock():
            state = self.load_state()
            self.source_state(state, ds, src).setdefault("approvals", {})[stage] = approval
            self.save_state(state)
        return approval

    def is_stale(self, ds: str, src: str, stage: str) -> bool:
        """True when the stage was never approved or any input changed since the approval."""
        approval = self.source_state(self.load_state(), ds, src).get("approvals", {}).get(stage)
        return approval is None or approval.get("hashes") != self.hash_inputs(ds, src, stage)

    def reset_stage(self, ds: str, src: str | None, stage: str, delete_files: bool = False) -> dict:
        """Clear the approvals of `stage` and every later stage (all sources when src is None). With delete_files,
        also remove that stage's generated files; source.yaml is never touched."""
        if stage not in RESET_STAGES:
            raise ValueError(f"unknown stage {stage!r}; expected one of {', '.join(RESET_STAGES)}")
        if not self.dataset_dir(ds).is_dir():
            raise ValueError(f"dataset {ds!r} not found")
        sources = [check_slug(src, "source")] if src else slug_dirs(self.dataset_dir(ds) / "sources")
        later = STAGE_ORDER[STAGE_ORDER.index(stage):]
        cleared, deleted = {}, []
        with self.lock():
            state = self.load_state()
            for s in sources:
                src_state = self.source_state(state, ds, s)
                approvals = src_state.get("approvals", {})
                cleared[s] = sorted(k for k in approvals if k in later)
                for k in cleared[s]:
                    del approvals[k]
            self.save_state(state)
            if delete_files:
                for path in self._stage_files(ds, sources, stage):
                    if path.is_dir():
                        shutil.rmtree(path)
                    elif path.exists():
                        path.unlink()
                    else:
                        continue
                    deleted.append(str(path.relative_to(self.root)))
        return {"dataset": ds, "stage": stage, "cleared": cleared, "deleted": deleted}

    def _stage_files(self, ds: str, sources: list[str], stage: str) -> list[Path]:
        if stage == "schema":
            return [self.dataset_dir(ds) / "schema.json"]
        out = []
        for s in sources:
            sd = self.source_dir(ds, s)
            if stage in ("explore", "crawler", "fixtures"):
                out.append(sd / stage)
            elif stage == "expected":
                out += sorted((sd / "fixtures").glob("page_*_expected.txt"))
            elif stage == "parser":
                out += [sd / "parser", sd / "map.py"]  # map.py is a target source's parser
        return out

    def delete_dataset(self, ds: str) -> dict:
        """Remove datasets/<ds>, its runs and its state; refused while one of its runs is active."""
        from dsb import run  # lazy: run imports workspace helpers

        if not self.dataset_dir(ds).is_dir():
            raise ValueError(f"dataset {ds!r} not found")
        with self.lock():
            runs = run.run_metas(self, ds)
            if active := [r["run_id"] for r in runs if run.is_active(r)]:
                raise run.RunError(f"run {active[0]} of {ds} is active; stop it before deleting the dataset")
            for r in runs:
                shutil.rmtree(run.runs_dir(self) / r["run_id"], ignore_errors=True)
            shutil.rmtree(self.dataset_dir(ds))
            state = self.load_state()
            state.get("datasets", {}).pop(ds, None)
            if state.get("active_dataset") == ds:
                state.pop("active_dataset")
            self.save_state(state)
        return {"deleted": ds, "runs": [r["run_id"] for r in runs]}
