#!/usr/bin/env python3
"""Compare ccdu's numbers against Claude Code's own bookkeeping.

This is a development tool, deliberately NOT a shipped ccdu mode.  It reads
two undocumented internal files whose formats will drift:

  history.jsonl    an independent record of submitted prompts
  stats-cache.json Claude Code's own token accounting -- the numbers behind
                   /usage.  Not an independent measurement: it is derived from
                   the same transcripts ccdu reads, so agreement means "two
                   parsers agree", not "the data is right".  It is also
                   recomputed lazily, so it lags by days.

Shipping a --verify built on these would eventually fail for reasons having
nothing to do with ccdu's correctness, which trains you to ignore it.  The
durable checks live in `ccdu --self-check` and tests/test_ccdu.py.

Run it when changing the scanner:

    dev/crosscheck.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CCDU = ROOT / "ccdu"

# The stats-cache.json schema this script was validated against.
KNOWN_STATS_VERSION = 4

SLASH_RE = re.compile(r"^/[A-Za-z][A-Za-z0-9_:-]*(?:\s|$)")


def ok(label: str, passed: bool, detail: str = "") -> bool:
    print(f"  [{'ok  ' if passed else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    return passed


def info(label: str, detail: str = "") -> None:
    print(f"  [info] {label}" + (f"  {detail}" if detail else ""))


def ccdu_json(cfg: Path, *args: str) -> dict:
    p = subprocess.run(
        [sys.executable, str(CCDU), "--config-dir", str(cfg),
         "--json", "--raw", "-q", *args],
        capture_output=True, text=True,
    )
    if p.returncode != 0:
        sys.exit(f"ccdu failed: {p.stderr}")
    return json.loads(p.stdout)


def count_prompts(cfg: Path) -> tuple[dict[str, int], dict[str, int]]:
    """Independently count human prompts per session, split by promptSource.

    Deliberately a second implementation rather than a call into ccdu: an
    agreement between two copies of the same code proves nothing.
    """
    typed: dict[str, int] = defaultdict(int)
    queued: dict[str, int] = defaultdict(int)
    for f in (cfg / "projects").glob("*/*.jsonl"):
        sid = f.stem
        for line in f.open(encoding="utf-8", errors="replace"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("type") != "user":
                continue
            origin = d.get("origin")
            if not isinstance(origin, dict) or origin.get("kind") != "human":
                continue
            if d.get("promptSource") == "typed":
                typed[sid] += 1
            else:
                queued[sid] += 1
    return dict(typed), dict(queued)


def check_history(cfg: Path, since: str) -> bool:
    """Prompt counts must be consistent with history.jsonl.

    Two systematic differences, both measured rather than assumed:

      * history.jsonl records slash commands, which never produce a human user
        line in a transcript.  They are filtered out here.
      * history.jsonl records only *typed* prompts.  Prompts queued while
        Claude was working (promptSource == "queued") never reach it -- 11 of
        them in the reference corpus.  ccdu counts those, correctly: they are
        questions the user asked.

    So the comparison is against typed prompts only, and the invariant is
    history >= typed.  A systematic break in the origin.kind=="human"
    discriminator would violate it across dozens of sessions; a stray
    classification edge case violates it once, which is tolerated.
    """
    print("\nhistory.jsonl")
    path = cfg / "history.jsonl"
    if not path.exists():
        return ok("history.jsonl present", False)

    start = datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp()
    per_session: dict[str, int] = defaultdict(int)
    slash = total = 0
    for line in path.open(encoding="utf-8", errors="replace"):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        ts = d.get("timestamp")
        if not isinstance(ts, (int, float)) or ts / 1000.0 < start:
            continue
        total += 1
        if SLASH_RE.match(str(d.get("display", "")).lstrip()):
            slash += 1
            continue
        per_session[d["sessionId"]] += 1

    typed, queued = count_prompts(cfg)
    both = set(typed) & set(per_session)
    violations = [s for s in both if per_session[s] < typed[s]]
    exact = sum(1 for s in both if per_session[s] == typed[s])

    info(f"{total} history entries ({slash} slash commands), "
         f"{len(both)} sessions in both sources, {exact} matching exactly")
    info(f"typed prompts: history={sum(per_session[s] for s in both)} "
         f"transcripts={sum(typed[s] for s in both)}  "
         f"(+{sum(queued.values())} queued, absent from history by design)")

    # ccdu must agree with this independent count on the combined total.
    doc = ccdu_json(cfg, "--since", since, "--tier", "1", "-s")
    expect = sum(typed.values()) + sum(queued.values())
    passed = ok("ccdu prompt total matches an independent count",
                doc["nodes"][0]["prompts"] == expect,
                f"ccdu={doc['nodes'][0]['prompts']} independent={expect}")

    tolerance = max(1, len(both) // 50)
    passed &= ok(f"history >= typed prompts (at most {tolerance} exceptions)",
                 len(violations) <= tolerance,
                 f"{len(violations)} of {len(both)} sessions")
    for s in sorted(violations, key=lambda s: typed[s] - per_session[s], reverse=True)[:10]:
        print(f"         {s[:8]}  history={per_session[s]}  typed={typed[s]}")
    return passed


def check_stats_cache(cfg: Path) -> bool:
    """Token totals must stay consistent with Claude Code's own accounting.

    Two measured facts shape what can honestly be compared:

      * `dailyModelTokens` sums to exactly `modelUsage.inputTokens +
        outputTokens` over the whole file (21,281,676 in the reference
        corpus), so it excludes cache reads and cache creation -- which are
        99% of the tokens actually processed.
      * Its per-day buckets do not line up with per-request timestamps at all.
        Adjacent days over 2026-07-08..07-31 gave ratios from 0.00 to 3.53,
        so it must attribute a session's tokens to one session-level date.

    That leaves the cumulative total as the only sound comparison.  It is a
    one-sided bound rather than an equality, because the cache is cumulative
    and keeps counting transcripts that cleanup has since deleted -- ccdu sits
    at ~0.75 of it with half the sessions gone.  The bound is still the check
    that matters: losing the message.id dedupe would roughly double every
    token figure and push the ratio to ~1.5.
    """
    print("\nstats-cache.json")
    path = cfg / "stats-cache.json"
    if not path.exists():
        return ok("stats-cache.json present", False)
    cache = json.loads(path.read_text())

    version = cache.get("version")
    if version != KNOWN_STATS_VERSION:
        info(f"schema version {version} != validated {KNOWN_STATS_VERSION}; skipping",
             "(update KNOWN_STATS_VERSION after re-checking the field names)")
        return True

    usage = cache.get("modelUsage", {}).values()
    mu_io = sum(u.get("inputTokens", 0) + u.get("outputTokens", 0) for u in usage)
    mu_all = mu_io + sum(
        u.get("cacheReadInputTokens", 0) + u.get("cacheCreationInputTokens", 0)
        for u in usage
    )

    daily = {d["date"]: d for d in cache.get("dailyModelTokens", [])}
    if not daily:
        return ok("dailyModelTokens present", False)
    dmt_total = sum(sum(d.get("tokensByModel", {}).values()) for d in daily.values())
    passed = ok("dailyModelTokens still means input+output only",
                dmt_total == mu_io,
                f"daily={dmt_total:,} modelUsage(in+out)={mu_io:,}")
    if not passed:
        print("         semantics changed; the comparison below may be meaningless")

    # A per-day comparison looks tempting and is worthless: measured ratios
    # over 2026-07-08..07-31 ranged from 0.00 to 3.53 on adjacent days, which
    # means dailyModelTokens buckets a session's tokens by some session-level
    # date rather than by each request's own timestamp.  Only the cumulative
    # total sums that attribution difference back out.
    doc_all = ccdu_json(cfg, "--since", "2000-01-01", "--tier", "1", "-s")
    node = doc_all["nodes"][0]
    ccdu_all = node["context_tokens"] + node["output_tokens"]
    ccdu_io = node["input_tokens"] + node["output_tokens"]

    surviving = node["tier1_sessions"]
    known = cache.get("totalSessions") or 0
    if known:
        info(f"sessions: {surviving} transcripts survive of {known} the cache "
             f"remembers ({100 * surviving / known:.0f}%)")
    info(f"all tokens:    ccdu={ccdu_all:,}  modelUsage={mu_all:,}  "
         f"ratio {ccdu_all / mu_all:.2f}")
    info(f"input+output:  ccdu={ccdu_io:,}  modelUsage={mu_io:,}  "
         f"ratio {ccdu_io / mu_io:.2f}")
    info("ccdu is expected to fall short: the cache is cumulative and still "
         "counts deleted transcripts")

    # The upper bound is the real check.  ccdu currently sits at ~0.75; if the
    # message.id dedupe broke, every token figure would roughly double and the
    # ratio would jump to ~1.5, well past this bound.
    ratio = ccdu_all / mu_all
    passed &= ok("ccdu does not exceed the cumulative modelUsage total",
                 ratio <= 1.05,
                 f"ratio {ratio:.2f}"
                 + ("  <- a ratio near 1.5 means the message.id dedupe is gone"
                    if ratio > 1.05 else ""))
    # A floor, so that gross under-counting does not pass silently.
    passed &= ok("ccdu accounts for most of the surviving corpus",
                 ratio >= 0.30, f"ratio {ratio:.2f}")
    return passed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config-dir",
                    default=os.environ.get("CLAUDE_CONFIG_DIR",
                                           str(Path.home() / ".claude")))
    ap.add_argument("--since", default="2000-01-01",
                    help="window start for the history check (default: all time)")
    args = ap.parse_args()
    cfg = Path(args.config_dir)
    print(f"crosscheck against {cfg}")

    results = [check_history(cfg, args.since), check_stats_cache(cfg)]
    failed = results.count(False)
    print(f"\n{'PASS' if not failed else f'{failed} FAILED'}")
    return 4 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
