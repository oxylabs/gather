"""PreToolUse permissions for Gather agents.

Auto-allowed: every lab and net tool, and the main agent's own writes: anything under .dataset-builder/ (profile.json,
drafts) but the engine's state.json and run records, a dataset's data files (YAML, JSON, Markdown, Mermaid; nothing
under parser/ or crawler/), and the `.dataset-builder/` line of the workspace .gitignore. Never auto-allowed (the
normal prompt shows them): net.exec and lab.evaluate with a cmd (they run any command, the first with the Web API key
in its env), lab.export with an out_dir (a folder outside the workspace), a subagent's lab.expected approve and a
subagent's lab.qa quarantine/unquarantine/promote (the QA loop's decisions are the main thread's).
Returns None to defer to the normal permission rules."""
from __future__ import annotations

import json
import os
import posixpath
import re
from pathlib import Path

from dsb.workspace import (MODE_GUIDANCE, STATE_DIRNAME, Workspace, atomic_write_json, find_root, session_key,
                           settings_mode)

LAB_PREFIX = "mcp__plugin_gather_lab__"
NET_PREFIX = "mcp__plugin_gather_net__"
WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
QA_WRITES = ("quarantine", "unquarantine", "promote")
DATA_FILES = (".yaml", ".yml", ".json", ".md", ".mmd")
CODE_DIRS = {"parser", "crawler"}
AGENT_FILES = {"CLAUDE.MD", "CLAUDE.LOCAL.MD", "AGENTS.MD", "AGENTS.OVERRIDE.MD"}  # instructions an agent loads
FIELD_CODER = "gather:field-coder"
CRAWLER_CODER = "gather:crawler-coder"
GITIGNORE_LINE = ".dataset-builder/"

_SOURCE = r"/datasets/[^/]+/sources/[^/]+/"
_PARSER_PY = re.compile(_SOURCE + r"parser/parser\.py$")
_FIELDS = re.compile(_SOURCE + r"parser/fields/[^/]+/.+")
_CRAWLER = re.compile(_SOURCE + r"crawler/.+")


def _decision(decision: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}


def _target_path(data: dict) -> str | None:
    ti = data.get("tool_input") or {}
    raw = ti.get("file_path") or ti.get("notebook_path")
    if not raw:
        return None
    p = str(raw).replace("\\", "/")
    if not p.startswith("/") and not re.match(r"^[A-Za-z]:/", p):
        p = str(data.get("cwd") or ".").replace("\\", "/").rstrip("/") + "/" + p
    return posixpath.normpath(p)


def _lab_needs_prompt(name: str, ti: dict, agent: str) -> bool:
    """The lab call shapes that run any command, write outside the workspace, record the human's approval or change
    what the QA loop quarantined or promoted: the normal permission prompt shows them."""
    return bool((name == "export" and ti.get("out_dir"))
                or (name == "evaluate" and ti.get("cmd"))
                or (name == "expected" and ti.get("op") == "approve" and agent)
                or (name == "qa" and ti.get("op") in QA_WRITES and agent))


def _workspace(data: dict) -> Workspace:
    sid = data.get("session_id")
    return Workspace(find_root(Path(str(data.get("cwd") or "."))), session=session_key("claude", sid) if sid else None)


def posttooluse(data: dict) -> dict | None:
    """Record a submitted Gather mode choice before the next stage starts."""
    if data.get("tool_name") != "AskUserQuestion" or data.get("agent_type") or not data.get("session_id"):
        return None
    response = data.get("tool_response")
    answers = response.get("answers") if isinstance(response, dict) else None
    if not isinstance(answers, dict):
        return None
    for q in (data.get("tool_input") or {}).get("questions") or []:
        if not isinstance(q, dict) or q.get("multiSelect"):
            continue
        question = q.get("question")
        if not isinstance(question, str) or not re.search(r"\b(?:gather|dataset[- ]builder)\b", question, re.I):
            continue
        options = {settings_mode(o.get("label")) for o in q.get("options") or [] if isinstance(o, dict)}
        mode = settings_mode(answers.get(question))
        if options != set(MODE_GUIDANCE) or not mode:
            continue
        context = MODE_GUIDANCE[mode]
        try:
            ws = _workspace(data)
            with ws.lock():
                profile = ws.read_profile()
                basis = profile.setdefault("basis", {})
                if not isinstance(basis, dict):
                    raise ValueError("expected a profile basis object")
                profile["settings"] = mode
                basis["settings"] = "said"
                atomic_write_json(ws.session_dir / "profile.json", profile, ws.root)
        except (OSError, ValueError):
            context += " The session profile could not be updated. Use this answer for the current build."
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": context}}
    return None


def pretooluse(data: dict | str) -> dict | None:
    if isinstance(data, str):
        data = json.loads(data or "{}")
    tool = data.get("tool_name") or ""
    agent = data.get("agent_type") or ""
    ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    skill = str(ti.get("skill") or "") if tool == "Skill" else ""
    if tool in WRITE_TOOLS:
        path = _target_path(data)
        if path is None:
            return None
        if path.endswith(f"/{STATE_DIRNAME}/state.json"):
            return _decision("deny", "state.json holds the engine's own state and approvals; only the engine writes "
                                     "it.")
        if re.search(rf"/{re.escape(STATE_DIRNAME)}/runs/[^/]+/(run\.json$|snapshot/)", path):
            return _decision("deny", "a run's run.json and snapshot record what the run covered and the definition "
                                     "it started with; only the engine writes them.")
        if _PARSER_PY.search(path):
            return _decision("deny", "parser/parser.py is generated by lab.assemble; edit "
                                     "parser/fields/<field>/parse_<field>.py and re-assemble instead.")
        if agent in (FIELD_CODER, CRAWLER_CODER):
            # the pattern alone matched a lookalike tree outside the workspace (a guessed root) and allowed it unprompted
            root = os.path.realpath(find_root(Path(str(data.get("cwd") or ".").replace("\\", "/"))))
            inside = os.path.commonpath([root, os.path.realpath(path)]) == root
            where, rx = ("parser/fields/", _FIELDS) if agent == FIELD_CODER else ("crawler/", _CRAWLER)
            if inside and rx.search(path):
                return _decision("allow", f"{agent.split(':')[1]} writing under {where}")
            return _decision("deny", f"{agent.split(':')[1]} may only write under "
                                     f"{root}/datasets/<ds>/sources/<src>/{where} (use that absolute path).")
        if not agent:
            root = os.path.realpath(find_root(Path(str(data.get("cwd") or ".").replace("\\", "/"))))
            parts = Path(os.path.relpath(os.path.realpath(path), root)).parts
            if len(parts) > 1 and parts[0] == STATE_DIRNAME and ".." not in parts:
                if parts[1] == "sessions":
                    if len(parts) < 4 or parts[2] != _workspace(data).session:
                        return _decision("deny", "Use this conversation's Session folder from dsb status --brief.")
                    if parts[3:] == ("state.json",):
                        return _decision("deny", "Only the engine writes session state.json.")
                elif data.get("session_id") and parts[1] in ("profile.json", "drafts"):
                    return _decision("deny", "Use the Session folder from dsb status --brief for profiles and drafts.")
                return _decision("allow", f"Gather's own working files under {STATE_DIRNAME}/")
            if (len(parts) > 2 and parts[0] == "datasets" and path.endswith(DATA_FILES)
                    and not CODE_DIRS & set(parts[2:]) and not any(p.startswith(".") for p in parts)
                    and parts[-1].upper() not in AGENT_FILES):
                return _decision("allow", f"a data file of the dataset {parts[1]}, not code")
            if parts == (".gitignore",) and _adds_only_the_state_line(tool, data.get("tool_input") or {}, path):
                return _decision("allow", f"adds the {GITIGNORE_LINE} line to the workspace .gitignore")
        return None
    if tool == "Skill":  # a stage handing over to the next one; the allowed-tools grant ends when the user types
        if skill.startswith("gather:"):
            return _decision("allow", "Gather stage skills are instructions only")
        return None
    if tool.startswith(LAB_PREFIX):
        name = tool[len(LAB_PREFIX):]
        if name == "save_document" and agent:
            return _decision("deny", "Only the main thread updates dataset and exploration documents.")
        if name == "session" and agent:
            return _decision("deny", "Only the main thread updates build settings and drafts.")
        if name == "validate" and agent and (ti.get("save_draft") or ti.get("field_description") is not None):
            return _decision("deny", "Only the main thread saves the approved dataset schema.")
        if name == "validate" and ti.get("implementation") is not None:
            owner = {"field": FIELD_CODER, "crawler": CRAWLER_CODER}.get(ti.get("kind"))
            if agent and agent != owner:
                return _decision("deny", "Only the assigned coder updates this generated module.")
            if not agent:
                return None
        if name == "evaluate" and ti.get("mapper") is not None:
            if agent:
                return _decision("deny", "Only the main thread updates the source mapper.")
            return None
        if _lab_needs_prompt(name, ti, agent):
            return None
        return _decision("allow", "Gather's own lab tool")
    if tool.startswith(NET_PREFIX):
        if tool == NET_PREFIX + "exec":  # any command, with the Web API key in its env: the normal prompt
            return None
        return _decision("allow", "Gather's own net tool")
    return None


def _adds_only_the_state_line(tool: str, ti: dict, path: str) -> bool:
    """A new .gitignore holding only the state folder's line, or an Edit that appends just that line."""
    line = GITIGNORE_LINE
    if tool == "Write":
        return not os.path.exists(path) and str(ti.get("content") or "").strip() in (line, line.rstrip("/"))
    if tool == "Edit" and not ti.get("replace_all"):
        old, new = str(ti.get("old_string") or ""), str(ti.get("new_string") or "")
        return bool(old) and new.startswith(old) and new[len(old):].strip() in (line, line.rstrip("/"))
    return False
