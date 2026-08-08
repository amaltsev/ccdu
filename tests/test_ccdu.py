#!/usr/bin/env python3
"""Regression tests for ccdu.

Runs against tests/fixtures/, never against the live config directory, so
these keep passing after Claude Code's 30-day cleanup deletes the transcripts
ccdu was developed on.

    tests/test_ccdu.py            # run
    tests/test_ccdu.py --update   # re-freeze tests/fixtures/expected.json
"""

from __future__ import annotations

import doctest
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CCDU = ROOT / "ccdu"
FIXTURE_CFG = ROOT / "tests" / "fixtures" / "config"
EXPECTED = ROOT / "tests" / "fixtures" / "expected.json"

# Wide enough to contain every fixture timestamp, fixed so output is stable.
WINDOW = ["--since", "2020-01-01", "--until", "2030-01-01"]

# Must match BASE in dev/make_fixtures.py.
FIXTURE_BASE = datetime(2024, 3, 1, 10, 0, 0, tzinfo=timezone.utc)

# Vary per run; compared structurally elsewhere or not at all.
VOLATILE = {"generated_at", "config_dir"}


def load_ccdu():
    loader = importlib.machinery.SourceFileLoader("ccdu", str(CCDU))
    spec = importlib.util.spec_from_loader("ccdu", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ccdu"] = mod
    loader.exec_module(mod)
    return mod


ccdu = load_ccdu()


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CCDU), "--config-dir", str(FIXTURE_CFG), *args],
        capture_output=True, text=True,
    )


def report(*args: str) -> dict:
    p = run(*WINDOW, "--json", "--raw", *args)
    assert p.returncode == 0, p.stderr
    doc = json.loads(p.stdout)
    for k in VOLATILE:
        doc.pop(k, None)
    return doc


def nodes_by_path(doc: dict) -> dict[str, dict]:
    return {n["path"]: n for n in doc["nodes"]}


class TestPureFunctions(unittest.TestCase):
    def test_doctests(self):
        res = doctest.testmod(ccdu, verbose=False)
        self.assertEqual(res.failed, 0)

    def test_duration_units(self):
        self.assertEqual(ccdu.parse_duration("15m"), 900.0)
        self.assertEqual(ccdu.parse_duration("2h"), 7200.0)
        # Lowercase m is minutes; only M/mo mean months.
        self.assertEqual(ccdu.parse_duration("6M"), ccdu.parse_duration("6mo"))
        self.assertNotEqual(ccdu.parse_duration("6m"), ccdu.parse_duration("6M"))
        with self.assertRaises(ValueError):
            ccdu.parse_duration("tomorrow")

    def test_merge_intervals(self):
        self.assertEqual(
            ccdu.merge_intervals([(0, 5), (3, 8), (20, 22)]), [(0, 8), (20, 22)]
        )
        self.assertEqual(ccdu.merge_intervals([]), [])

    def test_ancestors_and_depth(self):
        self.assertEqual(
            list(ccdu.ancestors("/a/b/c", "/a")), ["/a/b/c", "/a/b", "/a"]
        )
        # A path outside the root yields nothing rather than walking to /.
        self.assertEqual(list(ccdu.ancestors("/x/y", "/a")), [])
        self.assertEqual(ccdu.node_depth("/a/b/c", "/a"), 2)

    def test_duration_formats(self):
        # The default must stay monotonic: a longer duration can never render
        # as a shorter-looking string, which is what mixed units did.
        self.assertEqual(ccdu.fmt_duration(2380006), "661:06")
        self.assertEqual(ccdu.fmt_duration(2153), "0:35")
        self.assertLess(len("0:35"), len("661:06"))
        self.assertEqual(ccdu.fmt_duration(2380006, style="hours"), "661.1")
        self.assertEqual(ccdu.fmt_duration(2380006, style="hms"), "661h06m")
        # Zero and unavailable stay distinguishable in every style.
        for style in ccdu.TIME_FORMATS:
            self.assertEqual(ccdu.fmt_duration(0, style=style), ccdu.ZERO)
            self.assertEqual(ccdu.fmt_duration(None, style=style), ccdu.NODATA)

    def test_formatting(self):
        self.assertEqual(ccdu.fmt_tokens(0), ccdu.ZERO)
        self.assertEqual(ccdu.fmt_tokens(None), ccdu.NODATA)
        self.assertEqual(ccdu.fmt_sessions(3, 0), "3")
        self.assertEqual(ccdu.fmt_sessions(3, 4), "3/7")
        self.assertEqual(ccdu.fmt_sessions(0, 4), f"{ccdu.NODATA}/4")

    def test_slash_command_detection(self):
        m = ccdu._SLASH_RE.match
        self.assertTrue(m("/init"))
        self.assertTrue(m("/code-review high"))
        # A prompt that merely starts with a path is not a slash command.
        self.assertFalse(m("/home/you/src/foo is broken"))


class TestFrozenReport(unittest.TestCase):
    def test_matches_expected(self):
        self.assertTrue(
            EXPECTED.exists(),
            "run tests/test_ccdu.py --update to create the expected output",
        )
        self.assertEqual(report("-a"), json.loads(EXPECTED.read_text()))


class TestInvariants(unittest.TestCase):
    def setUp(self):
        self.doc = report()
        self.nodes = nodes_by_path(self.doc)

    def test_dedupe_canary(self):
        """One API response is written as several transcript lines sharing a
        message.id.  If this ratio collapses to 1.0 the dedupe stopped working
        and every token figure is roughly doubled."""
        scan = self.doc["scan"]
        self.assertGreater(scan["assistant_lines"], scan["distinct_requests"])
        self.assertGreater(scan["assistant_lines"] / scan["distinct_requests"], 1.5)

    def test_tree_conservation(self):
        """Every node equals its own sessions plus its children's, so a parent
        row is always a true total of the rows beneath it."""
        root = self.nodes["/work"]
        kids = [n for p, n in self.nodes.items()
                if p != "/work" and n["depth"] == 1]
        self.assertEqual(
            root["sessions"], sum(k["sessions"] for k in kids) + root["own_sessions"]
        )

    def test_rollup_sums_children(self):
        parent = self.nodes["/work/alpha"]
        kids = [n for p, n in self.nodes.items() if p.startswith("/work/alpha/")]
        self.assertGreater(len(kids), 0)
        self.assertGreaterEqual(parent["prompts"], sum(k["prompts"] for k in kids))

    def test_known_totals(self):
        """The fixtures are fabricated so these can be checked by hand.

        Session 1 has three responses, written as 3 + 2 + 1 transcript lines:
          context 15002 + 21002 + 40502 = 76506, peak 40502
          output    100 +   200 +   300 =   600
        The middle response is written twice with output_tokens 150 then 200,
        so 600 confirms the max-per-message-id rule: summing would give 750,
        taking the first would give 550.
        """
        s = {x["session_id"]: x for x in report("-a", "--tier", "1")["sessions"]}
        one = s["aaaaaaaa-0000-4000-8000-000000000001"]
        self.assertEqual(one["requests"], 3)
        self.assertEqual(one["context_tokens"], 76506)
        self.assertEqual(one["peak_context"], 40502)
        self.assertEqual(one["output_tokens"], 600)

        # Session 2's lines are deliberately out of chronological order, and
        # its two bursts are 57 minutes apart -- past the 15m idle default.
        two = s["aaaaaaaa-0000-4000-8000-000000000002"]
        self.assertEqual(two["wall_seconds"], 3600)
        self.assertEqual(two["active_seconds"], 180)

        # Session 4's only tokens beyond its own response come from a subagent
        # transcript in a separate tree carrying the parent's sessionId.
        four = s["aaaaaaaa-0000-4000-8000-000000000004"]
        self.assertEqual(four["requests"], 2)
        self.assertEqual(four["context_tokens"], 7002 + 4001)

    def test_self_check_passes(self):
        p = run(*WINDOW, "--self-check")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("PASS", p.stdout)

    def test_active_never_exceeds_wall(self):
        for n in self.doc["nodes"]:
            self.assertLessEqual(n["active_seconds"], n["wall_seconds"] + 1e-6, n["path"])


class TestTiers(unittest.TestCase):
    def test_tier1_only_drops_history_sessions(self):
        both = report("--tier", "both")
        only1 = report("--tier", "1")
        self.assertGreater(
            nodes_by_path(both)["/work"]["tier2_sessions"], 0
        )
        self.assertEqual(nodes_by_path(only1)["/work"]["tier2_sessions"], 0)
        # Transcript-backed figures must be identical either way.
        self.assertEqual(
            nodes_by_path(both)["/work"]["context_tokens"],
            nodes_by_path(only1)["/work"]["context_tokens"],
        )

    def test_tier2_has_no_token_data(self):
        doc = report("--tier", "both")
        for n in doc["nodes"]:
            if n["tier1_sessions"] == 0:
                self.assertIsNone(n["context_tokens"], n["path"])
                self.assertIsNone(n["peak_context"], n["path"])
                self.assertGreater(n["prompts"], 0, n["path"])

    def test_tier2_not_used_when_window_starts_after_horizon(self):
        # Fixture transcripts run 2024-03-01 10:00..11:00 UTC; the history-only
        # sessions sit a month earlier.  A window opening half an hour before
        # the first transcript still holds every one of them but no longer
        # reaches past the horizon, so tier 2 must stay off.
        #
        # --since reads bare datetimes as local time, so the UTC instant is
        # converted here rather than hardcoded; otherwise this passes only in
        # whichever timezone it was written in.
        since = (FIXTURE_BASE - timedelta(minutes=30)).astimezone().strftime("%Y-%m-%dT%H:%M")
        p = run("--since", since, "--until", "2030-01-01", "--json", "--raw", "-q")
        doc = json.loads(p.stdout)
        root = nodes_by_path(doc)[doc["roots"][0]]
        self.assertEqual(root["tier2_sessions"], 0)
        self.assertEqual(root["tier1_sessions"], 6)


class TestCli(unittest.TestCase):
    def test_explicit_path_excludes_others(self):
        p = run(*WINDOW, "/work/gamma/tools", "-q")
        self.assertEqual(p.returncode, 0, p.stderr)
        paths = [ln.split()[-1] for ln in p.stdout.splitlines()[1:]]
        self.assertEqual(paths, ["/work/gamma/tools"])

    def test_unknown_path_reports_nothing(self):
        p = run(*WINDOW, "/nowhere")
        self.assertEqual(p.returncode, 0)
        self.assertIn("no sessions under /nowhere", p.stderr)
        self.assertEqual(p.stdout.strip(), "")

    def test_empty_window_is_an_error(self):
        p = run("--since", "2030-01-01", "--until", "2020-01-01")
        self.assertEqual(p.returncode, 2)
        self.assertIn("empty window", p.stderr)

    def test_months_typo_is_caught(self):
        p = run("--since", "6m")
        self.assertEqual(p.returncode, 2)
        self.assertIn("6M", p.stderr)

    def test_summarize_prints_one_row(self):
        p = run(*WINDOW, "-s", "-q", "--no-header")
        self.assertEqual(len(p.stdout.strip().splitlines()), 1)

    def test_max_depth_limits_rows(self):
        deep = len(run(*WINDOW, "-q", "--no-header").stdout.strip().splitlines())
        shallow = len(run(*WINDOW, "-d", "1", "-q", "--no-header").stdout.strip().splitlines())
        self.assertLess(shallow, deep)

    def test_time_format_labels_the_hours_column(self):
        # h:mm and h00m carry their own unit; a bare decimal needs the header.
        self.assertIn("WALL ", run(*WINDOW, "-s", "-q").stdout)
        self.assertIn("WALL(h)", run(*WINDOW, "-s", "-q", "--time-format", "hours").stdout)

    def test_csv_header_and_rows(self):
        p = run(*WINDOW, "--csv", "-q")
        rows = p.stdout.strip().splitlines()
        self.assertTrue(rows[0].startswith("path,depth,sessions"))
        self.assertGreater(len(rows), 1)

    def test_union_overlap_never_exceeds_sum(self):
        s = nodes_by_path(report("--overlap", "sum"))["/work"]
        u = nodes_by_path(report("--overlap", "union"))["/work"]
        self.assertLessEqual(u["wall_seconds"], s["wall_seconds"])

    def test_no_subagents_lowers_token_count(self):
        withsub = nodes_by_path(report())["/work"]["context_tokens"]
        without = nodes_by_path(report("--no-subagents"))["/work"]["context_tokens"]
        self.assertLess(without, withsub)


def update_expected() -> None:
    EXPECTED.write_text(json.dumps(report("-a"), indent=2) + "\n")
    print(f"wrote {EXPECTED}")


if __name__ == "__main__":
    if "--update" in sys.argv:
        sys.argv.remove("--update")
        update_expected()
    unittest.main(verbosity=2)
