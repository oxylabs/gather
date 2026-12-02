"""Oxylabs Web API credentials from host settings, the environment or a Codex project key file."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from urllib.parse import quote

from dotenv import dotenv_values
from dotenv.parser import parse_stream

from dsb.workspace import Workspace, atomic_write, atomic_write_json, ensure_gitignore_line, inside

KEY_FILE = ".env.gather"
LEGACY_KEY_FILE = ".env.dsb"
KEY_NAME = "OXYLABS_WEB_API_KEY"
CONFIGURE_HINT = "/plugin configure gather@dataset-builder"
EXPORT_KEY = "`export OXYLABS_WEB_API_KEY=<your key>`"
CODEX_KEY_SETUP = (f"Run `$gather:start` in Codex. Choose the project {KEY_FILE} file and Gather "
                   "creates OXYLABS_WEB_API_KEY= for you to fill in, or paste the key into the chat for this session.")
KEY_SETUP = {
    "claude-code": f"Run `{CONFIGURE_HINT}`, set web_api_key, then `/reload-plugins` (or run {EXPORT_KEY} in the "
                   "terminal that starts Claude Code, then start it again).",
    "plugin-dir": "This plugin was loaded with `claude --plugin-dir`, where /plugin configure does not apply: quit "
                  f"Claude Code, run {EXPORT_KEY} in that terminal, then start `claude --plugin-dir <plugin folder>` "
                  "again.",
    "codex": CODEX_KEY_SETUP,
}
KEY_SETUP_ANY = (f"An installed Claude Code plugin: run `{CONFIGURE_HINT}`, set web_api_key, then `/reload-plugins`. "
                 f"With `claude --plugin-dir`: run {EXPORT_KEY} in the terminal that starts it, then start it again. "
                 f"With Codex: {CODEX_KEY_SETUP}")


class MissingCredentials(RuntimeError):
    pass


class InvalidProjectKey(ValueError):
    def __init__(self, filename: str, message: str):
        super().__init__(message)
        self.filename = filename


@dataclass(frozen=True)
class WebApiCreds:
    api_key: str
    source: str | None = None  # which env var supplied it, e.g. "DSB_WEB_API_KEY"

    def __repr__(self) -> str:  # never print secrets
        return f"WebApiCreds(source={self.source!r})"


def _val(env: Mapping[str, str], name: str) -> str | None:
    v = (env.get(name) or "").strip()
    # An unset userConfig option reaches the server as the literal "${user_config.x}".
    if not v or (v.startswith("${") and v.endswith("}")):
        return None
    return v


def plugin_host(env: Mapping[str, str] | None = None) -> str | None:
    """codex, plugin-dir (`claude --plugin-dir`), claude-code (an installed plugin), or None when this process
    can't tell (a plain terminal)."""
    env = os.environ if env is None else env
    if (env.get("DSB_HOST") or "").strip() == "codex":
        return "codex"
    data = _val(env, "DSB_PLUGIN_DATA") or _val(env, "CLAUDE_PLUGIN_DATA")
    if not data:
        return None
    # Claude Code 2.1.326 names the data folder after the plugin id, and --plugin-dir loads it as <name>@inline.
    return "plugin-dir" if Path(data).name.lower().endswith("-inline") else "claude-code"


def key_setup(env: Mapping[str, str] | None = None) -> str:
    """How to set the key where this process runs; both ways when it can't tell."""
    return KEY_SETUP.get(plugin_host(env) or "", KEY_SETUP_ANY)


def _key_file_text(root: Path, filename: str) -> str | None:
    path = inside(root, root / filename)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, encoding="utf-8", newline="") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InvalidProjectKey(filename, f"{filename} must be a regular file in this project.")
        try:
            return f.read()
        except UnicodeDecodeError:
            raise InvalidProjectKey(filename, f"Save {filename} as a UTF-8 text file.") from None


def project_key(root: Path) -> WebApiCreds | None:
    for filename in (KEY_FILE, LEGACY_KEY_FILE):
        text = _key_file_text(root, filename)
        if text is None:
            continue
        values = dotenv_values(stream=StringIO(text), interpolate=False)
        key = (values.get(KEY_NAME) or "").strip()
        if not key:
            return None
        if not re.fullmatch(r"[!-~]+", key):
            raise InvalidProjectKey(filename, f"Enter a single Web API key after {KEY_NAME}= in {filename}.")
        return WebApiCreds(key, filename)
    return None


def codex_cli_key(ws: Workspace) -> WebApiCreds | None:
    if (ws.session or "").startswith("codex-") or plugin_host() == "codex":
        return project_key(ws.root)
    return None


def prepare_key_file(ws: Workspace, key: str | None = None) -> Path:
    """Prepare just the assignment when no key was supplied. An explicit key replaces that assignment."""
    path = ws.root / KEY_FILE
    with ws.lock():
        text = _key_file_text(ws.root, KEY_FILE) or ""
        ensure_gitignore_line(ws.root, "/" + KEY_FILE)

        bindings = list(parse_stream(StringIO(text)))
        exists = any(b.key == KEY_NAME for b in bindings)
        if key is None and exists:
            if stat.S_IMODE(path.lstat().st_mode) != 0o600:
                atomic_write(path, text, ws.root)
            return path
        value = key or ""
        if value and not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", value):
            value = "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
        line = f"{KEY_NAME}={value}\n"
        if exists:
            text = "".join(line if b.key == KEY_NAME else b.original.string for b in bindings)
        else:
            text += ("\n" if text and not text.endswith("\n") else "") + line
        atomic_write(path, text, ws.root)
    return path


def load_webapi_creds(env: Mapping[str, str] | None = None) -> WebApiCreds:
    """Raise MissingCredentials (with how to set the key) when no key."""
    env = os.environ if env is None else env
    for name in ("DSB_WEB_API_KEY", "OXYLABS_WEB_API_KEY"):
        if k := _val(env, name):
            return WebApiCreds(api_key=k, source=name)
    raise MissingCredentials(f"No Oxylabs Web API key. {key_setup(env)}")


FINGERPRINTS = "secret_fingerprints.json"


def write_fingerprints(creds: WebApiCreds, data_dir: str | Path) -> Path:
    """Salted SHA-256 of each credential, so the offline lab server can spot leaked values without holding them."""
    salt = os.urandom(16).hex()
    values = (creds.api_key,)
    items = [{"len": len(v), "sha256": hashlib.sha256((salt + v).encode()).hexdigest()}
             for v in values if v and len(v) >= 6]
    path = Path(data_dir) / FINGERPRINTS
    atomic_write_json(path, {"salt": salt, "items": items})
    return path


def fingerprint_matcher(data_dir: str | Path) -> Callable[[str], bool] | None:
    """contains(text) -> True when text holds a fingerprinted credential; None when net wrote no fingerprints."""
    try:
        fp = json.loads((Path(data_dir) / FINGERPRINTS).read_text(encoding="utf-8"))
        salt, known = fp["salt"], {(i["len"], i["sha256"]) for i in fp["items"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    lengths = sorted({n for n, _ in known})

    def contains(text: str) -> bool:
        return any((n, hashlib.sha256((salt + text[i:i + n]).encode()).hexdigest()) in known
                   for n in lengths for i in range(len(text) - n + 1))
    return contains


def creds_env(creds: WebApiCreds) -> dict[str, str]:
    """Env vars for a generated-crawler subprocess (templates/crawler/scraper.py reads these)."""
    return {"OXYLABS_WEB_API_KEY": creds.api_key}


_SECRET_VARS = ("DSB_WEB_API_KEY", "OXYLABS_WEB_API_KEY")
_PATTERNS = [
    (re.compile(r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?)(bearer|basic)\s+[^\s'\",]+"), r"\1\2 ***"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 ***"),
    (re.compile(r"((?:https?|wss?)://)[^/\s:@]+:[^/\s@]+@"), r"\1***:***@"),
]


def redact(text: str, creds: WebApiCreds | None = None, env: Mapping[str, str] | None = None) -> str:
    """Mask credential values (from creds and the env), their base64 / base64url forms (Basic auth tokens, debug
    dumps) and URL-quoted forms, plus auth headers and user:pass@ URLs. Best effort: code that holds a credential can
    print it in other encodings."""
    env = os.environ if env is None else env
    values = {_val(env, n) for n in _SECRET_VARS}
    if creds:
        values.add(creds.api_key)
    # Short values (e.g. a 3-char username) would mangle ordinary text; patterns still catch headers.
    values = {v for v in values if v and len(v) >= 4}
    # Unpadded, so a token sent without "=" padding is masked too.
    values |= {enc(v.encode()).decode().rstrip("=") for v in values
               for enc in (base64.b64encode, base64.urlsafe_b64encode)} | {quote(v, safe="") for v in values}
    for v in sorted(values, key=len, reverse=True):
        text = text.replace(v, "***")
    for rx, repl in _PATTERNS:
        text = rx.sub(repl, text)
    return text
