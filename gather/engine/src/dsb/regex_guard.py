"""Agent-written regexes over page HTML, searched in a child process that is killed after REGEX_SECONDS.

Measured 2026-11-17: re:[^<>]*(EUR|Eur)[^<>]* over a 268k-char run without tags took about 5 min per page; Python's
re holds the GIL for the whole search, so in the server process it blocked every other tool call."""
from __future__ import annotations

import asyncio
import json
import re
import sys

REGEX_SECONDS = 10.0

_WORKER = r"""
import itertools, json, re, sys
job = json.load(sys.stdin)
rx = re.compile(job["pattern"])
json.dump([[[m.span(), m.span(1) if rx.groups else m.span()] for m in itertools.islice(rx.finditer(t), job["limit"])]
           for t in job["texts"]], sys.stdout)
"""


class RegexTooSlow(ValueError):
    pass


async def spans(pattern: str, texts: list[str], limit: int) -> list[list[tuple[tuple[int, int], tuple[int, int]]]]:
    """Per text, the first `limit` matches as (span of the match, span of group 1 or of the match; (-1, -1) when
    group 1 did not take part). Raises re.error for a bad pattern, RegexTooSlow past REGEX_SECONDS."""
    re.compile(pattern)
    job = json.dumps({"pattern": pattern, "texts": texts, "limit": limit}).encode()
    proc = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", _WORKER, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(job), REGEX_SECONDS)
    except (asyncio.TimeoutError, asyncio.CancelledError) as e:
        proc.kill()
        await proc.wait()
        if isinstance(e, asyncio.TimeoutError):
            raise RegexTooSlow(
                f"regex too slow: stopped after {REGEX_SECONDS:g} s. Use an anchored or bounded pattern "
                "([^<>]{0,200}EUR, not [^<>]*EUR[^<>]*) or an XPath such as //*[contains(text(), 'EUR')]") from None
        raise
    if proc.returncode:
        lines = err.decode("utf-8", "replace").strip().splitlines()
        raise ValueError(f"regex search failed: {lines[-1] if lines else f'exit {proc.returncode}'}")
    return [[(tuple(m), tuple(g)) for m, g in found] for found in json.loads(out)]
