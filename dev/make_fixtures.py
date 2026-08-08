#!/usr/bin/env python3
"""Generate tests/fixtures/ — entirely fabricated, no real data.

An earlier version of this script copied real transcripts and scrubbed them.
That was the wrong trade: scrubbing is a blocklist, so it only removes what
you remember to remove, and project names, session ids, timestamps and token
counts all survived it.  These fixtures are invented from nothing instead, so
there is no leak to miss.

They are also small and readable, which scrubbed dumps were not: every number
below is chosen so the expected totals can be worked out by hand.

Usage:  dev/make_fixtures.py
"""

from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / "tests" / "fixtures" / "config"

BASE = datetime(2024, 3, 1, 10, 0, 0, tzinfo=timezone.utc)
VERSION = "9.9.9"


def sid(n: int) -> str:
    return f"aaaaaaaa-0000-4000-8000-{n:012d}"


def ts(minutes: float) -> str:
    return (BASE + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def epoch_ms(minutes: float) -> int:
    return int((BASE + timedelta(minutes=minutes)).timestamp() * 1000)


def usage(inp: int, cache_read: int, cache_create: int, out: int) -> dict:
    return {
        "input_tokens": inp,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_create,
        "output_tokens": out,
        "service_tier": "standard",
        "iterations": [{"input_tokens": inp, "output_tokens": out}],
    }


class Session:
    """Builds one transcript.  Line order is deliberately *not* sorted by
    timestamp for some sessions -- real transcripts are frequently out of
    order, and ccdu must sort before measuring anything."""

    def __init__(self, n: int, cwd: str, title: str):
        self.id = sid(n)
        self.cwd = cwd
        self.lines: list[dict] = [
            {"type": "mode", "mode": "normal", "sessionId": self.id},
            {"type": "ai-title", "aiTitle": title, "sessionId": self.id},
        ]
        self._uuid = 0

    def _next_uuid(self) -> str:
        self._uuid += 1
        return f"{self.id[:8]}-uuid-{self._uuid:04d}"

    def _common(self, at: float, cwd: str | None = None) -> dict:
        return {
            "uuid": self._next_uuid(),
            "timestamp": ts(at),
            "sessionId": self.id,
            "cwd": cwd or self.cwd,
            "gitBranch": "main",
            "version": VERSION,
            "userType": "external",
            "entrypoint": "cli",
            "isSidechain": False,
        }

    def prompt(self, at: float, text: str = "[prompt]", source: str = "typed"):
        self.lines.append({
            **self._common(at),
            "type": "user",
            "message": {"role": "user", "content": text},
            "origin": {"kind": "human"},
            "promptSource": source,
        })
        return self

    def tool_result(self, at: float):
        """A user line that is NOT a prompt -- ccdu must not count it."""
        self.lines.append({
            **self._common(at),
            "type": "user",
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "[result]"}
            ]},
        })
        return self

    def response(self, at: float, msg_id: str, u: dict, blocks: list[str],
                 cwd: str | None = None, outputs: list[int] | None = None,
                 model: str = "test-model-1"):
        """One API response, written as one transcript line per content block.

        Every line repeats the same usage object, which is exactly how the
        real format behaves and exactly what makes naive summing double-count.
        `outputs` overrides output_tokens per line so the partial-then-final
        case is covered; ccdu must take the maximum, not the first or the sum.
        """
        for i, block in enumerate(blocks):
            u2 = dict(u)
            if outputs:
                u2["output_tokens"] = outputs[i]
            self.lines.append({
                **self._common(at, cwd),
                "type": "assistant",
                "requestId": f"req_{msg_id}",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [{"type": block}],
                    "usage": u2,
                },
            })
        return self

    def turn(self, at: float, ms: int):
        self.lines.append({
            **self._common(at),
            "type": "system",
            "subtype": "turn_duration",
            "durationMs": ms,
            "messageCount": 2,
        })
        return self

    def write(self, root: Path) -> Path:
        d = root / "projects" / self.cwd.replace("/", "-")
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{self.id}.jsonl"
        p.write_text("".join(json.dumps(x, sort_keys=True) + "\n" for x in self.lines))
        return p


def subagent(parent: Session, root: Path, at: float, agent_id: str) -> None:
    """A sidechain transcript.  It lives in a separate tree and carries the
    PARENT's sessionId, so a glob of projects/*/*.jsonl misses it entirely."""
    d = (root / "projects" / parent.cwd.replace("/", "-") / parent.id / "subagents")
    d.mkdir(parents=True, exist_ok=True)
    lines = []
    for i, block in enumerate(["thinking", "text"]):
        lines.append({
            "uuid": f"{agent_id}-{i}",
            "timestamp": ts(at + i * 0.5),
            "sessionId": parent.id,
            "agentId": agent_id,
            "attributionAgent": "Explore",
            "cwd": parent.cwd,
            "version": VERSION,
            "isSidechain": True,
            "type": "assistant",
            "message": {
                "id": "msg_sub_1",
                "type": "message",
                "role": "assistant",
                "model": "test-model-1",
                "content": [{"type": block}],
                "usage": usage(1, 4000, 0, 40),
            },
        })
    (d / f"agent-{agent_id}.jsonl").write_text(
        "".join(json.dumps(x, sort_keys=True) + "\n" for x in lines)
    )
    (d / f"agent-{agent_id}.meta.json").write_text(
        json.dumps({"agentType": "Explore", "description": "fixture subagent",
                    "toolUseId": "t1", "spawnDepth": 1}) + "\n"
    )


def build() -> None:
    if DEST.exists():
        shutil.rmtree(DEST)
    DEST.mkdir(parents=True)

    sessions: list[Session] = []

    # 1. Split content blocks.  Three responses written as 3 + 2 + 1 lines,
    #    so 6 assistant lines must collapse to 3 responses.
    #    context = 15002 + 21002 + 40502 = 76506, peak = 40502
    #    output  =   100 +   200 +   300 =   600  (200 is the max of 150/200)
    s = Session(1, "/work/alpha", "Fixture: split content blocks")
    s.prompt(0)
    s.response(1, "msg_a1", usage(2, 10000, 5000, 100),
               ["thinking", "text", "tool_use"])
    s.tool_result(2)
    s.response(3, "msg_a2", usage(2, 20000, 1000, 200),
               ["thinking", "text"], outputs=[150, 200])
    s.response(4, "msg_a3", usage(2, 40000, 500, 300), ["text"])
    s.turn(5, 120000)
    sessions.append(s)

    # 2. Out-of-order timestamps, and a second active interval after a gap
    #    well past the 15m default.  wall = 60m, active = 2m + 1m = 3m.
    s = Session(2, "/work/alpha/api", "Fixture: unsorted timestamps")
    s.prompt(0)
    s.response(2, "msg_b1", usage(2, 8000, 100, 50), ["thinking", "text"])
    s.response(1, "msg_b2", usage(2, 9000, 100, 50), ["thinking", "text"])  # earlier!
    s.prompt(59)
    s.response(60, "msg_b3", usage(2, 12000, 100, 50), ["thinking", "text"])
    sessions.append(s)

    # 3. Two working directories in one session.  Attribution takes the first.
    s = Session(3, "/work/beta", "Fixture: two working directories")
    s.prompt(0)
    s.response(1, "msg_c1", usage(2, 5000, 0, 60), ["thinking", "text"])
    s.response(2, "msg_c2", usage(2, 6000, 0, 60), ["thinking", "text"],
               cwd="/work/beta/sub")
    sessions.append(s)

    # 4. Has a subagent sidechain, whose tokens belong to this session.
    s = Session(4, "/work/gamma/tools", "Fixture: subagent sidechain")
    s.prompt(0)
    s.response(1, "msg_d1", usage(2, 7000, 0, 70), ["thinking", "text", "tool_use"])
    sessions.append(s)

    # 5. No assistant turns at all: prompts but no responses.
    s = Session(5, "/work/alpha", "Fixture: no assistant turns")
    s.prompt(0)
    s.prompt(1, source="queued")  # queued prompts count, but never reach history
    sessions.append(s)

    # 6. A single line, so wall and active are both zero.
    s = Session(6, "/work/beta", "Fixture: single line")
    s.prompt(0)
    sessions.append(s)

    for s in sessions:
        s.write(DEST)
    subagent(sessions[3], DEST, 2, "agent0001")

    # history.jsonl: the sessions above, plus two whose transcripts no longer
    # exist -- that is the tier-2 path.  They are dated a month earlier so a
    # wide window reaches past the transcript horizon and triggers it.
    hist = []
    for s in sessions:
        n_typed = sum(
            1 for ln in s.lines
            if ln.get("type") == "user" and ln.get("promptSource") == "typed"
        )
        for i in range(n_typed):
            hist.append({"display": "[prompt]", "pastedContents": {},
                         "project": s.cwd, "sessionId": s.id,
                         "timestamp": epoch_ms(i)})
    # Slash commands appear here but never produce a human user line, so ccdu
    # must not count them on either tier.
    hist.append({"display": "/help", "pastedContents": {},
                 "project": "/work/alpha", "sessionId": sid(1),
                 "timestamp": epoch_ms(6)})
    for n, proj, count in [(90, "/work/legacy", 3), (91, "/work/legacy/old", 2)]:
        for i in range(count):
            hist.append({"display": "[prompt]", "pastedContents": {},
                         "project": proj, "sessionId": sid(n),
                         "timestamp": epoch_ms(-43200 + i * 10)})
    hist.sort(key=lambda h: h["timestamp"])
    (DEST / "history.jsonl").write_text(
        "".join(json.dumps(h, sort_keys=True) + "\n" for h in hist)
    )

    files = sorted(p for p in DEST.rglob("*") if p.is_file())
    total = sum(p.stat().st_size for p in files)
    for p in files:
        print(f"  {p.relative_to(DEST)}")
    print(f"\n  {len(files)} files, {total / 1024:.1f} KB, all fabricated")


if __name__ == "__main__":
    build()
    sys.exit(0)
