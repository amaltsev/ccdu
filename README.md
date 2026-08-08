# ccdu — a `du` for Claude Code session activity

Claude Code has no cross-project activity view. `/usage` and `/context` are
scoped to the current session, `/resume` lists sessions without aggregating
them, and the analytics dashboards are org-wide. The data is all sitting in
`$CLAUDE_CONFIG_DIR/projects/**.jsonl`; `ccdu` reads it.

```
$ ccdu
 SESSIONS  PROMPTS      WALL    ACTIVE     TOKENS    OUTPUT   PEAK-CTX   MED-CTX  PATH
      127      524    661:49     91:54      1.46B      7.2M     999.3k    129.1k  /home/you/src
       42      178    147:42     41:43     994.7M      4.0M     999.3k    182.9k  /home/you/src/webapp
       18       76     48:32     16:58     307.6M      1.4M     360.3k    148.7k  /home/you/src/webapp/frontend
        7       24     22:06      8:09     352.0M    968.2k     999.3k    281.5k  /home/you/src/webapp/importer
       21      105     88:41     16:30     189.2M      1.2M     526.9k    106.2k  /home/you/src/mobile/puzzler
       38      173    298:03     22:02     169.0M      1.2M     296.8k     74.8k  /home/you/src/infra
       16       56     37:57      8:47      70.9M    454.9k     296.8k     69.9k  /home/you/src/infra/site
```

Default window is the last 4 weeks. Rows roll up the directory tree the way
`du` does: a parent row is the true total of everything beneath it.

Python 3.11+, standard library only. Drop `ccdu` anywhere on your `$PATH`.

## Columns

| | |
|---|---|
| `SESSIONS` | sessions started in that subtree. `18/31` means only 18 of 31 still have transcripts — see *The 30-day horizon* |
| `PROMPTS` | questions you actually typed (or queued), excluding tool results and slash commands |
| `WALL` | last timestamp minus first, summed over sessions. `h:mm` |
| `ACTIVE` | same, minus idle gaps longer than `--idle-gap` (default 15m) |
| `TOKENS` | context processed: `input + cache_read + cache_creation` over every API response. Dominated by cache reads |
| `OUTPUT` | tokens generated. Separate column because it is 2–3 orders of magnitude smaller |
| `PEAK-CTX` | largest single request's context — how big the window actually got |
| `MED-CTX` | median over all requests. Tells you whether you habitually run near the limit |

## Usage

```
ccdu                              last 4 weeks, full tree
ccdu --since 7d --sort tokens     last week, heaviest directories first
ccdu -d 1                         top level only, like du -d 1
ccdu -s ~/src/myproject           one summary line for one subtree
ccdu -a ~/src/myproject           plus a line per session, with titles
ccdu --since 2026-01-01 --json    machine-readable
```

Time units: `s` seconds, `m` **minutes**, `h` hours, `d` days, `w` weeks,
`M` months, `y` years. Lowercase `m` is minutes so `--idle-gap 15m` reads
naturally; use `M` or `mo` for months. `--since 6m` is rejected with a hint.

Durations default to `h:mm` (`661:06`) because it is the only compact form
that stays monotonic — digit count alone ranks the column. Mixed units lose
that: `1h20m` reads as smaller than `35m53s` until you check the units.
`--time-format hours` gives decimal hours (`661.1`), `--time-format hms`
restores the mixed form (`661h06m`).

`--overlap union` merges overlapping intervals instead of adding them, so
several agents running at once in one directory count as real elapsed time
rather than the sum of their durations.

`--self-check` audits internal invariants. Run `ccdu --help` for everything.

## The 30-day horizon

Claude Code deletes transcripts after `cleanupPeriodDays`, which defaults to
30. On the machine this was built against, `history.jsonl` named 370 sessions
and only 162 transcripts survived — 48% of all recorded prompts predated the
oldest surviving transcript.

So there are two data tiers:

| | transcripts | `history.jsonl` |
|---|---|---|
| retention | ~30 days | months, not cleaned up |
| gives | everything | sessions, prompts, timestamps |

Past the transcript horizon `ccdu` falls back to `history.jsonl` rather than
reporting zeros. Those figures are marked `·`, token columns show `·` for "no
data", and `SESSIONS` shows `with-transcript/total` so the coverage is always
visible. `--tier 1` reports transcripts only; `--tier both` always
cross-references.

To keep more history, set it yourself:

```json
// $CLAUDE_CONFIG_DIR/settings.json
"cleanupPeriodDays": 365
```

157 MB covered 5.6 weeks here, so budget roughly 1.5 GB/year. It only affects
transcripts written from then on.

## Things the transcript format will trip you on

Documented because they cost real debugging time, and anything reading these
files hits them:

- **One API response is written as several lines**, one per content block
  (`thinking` / `text` / `tool_use`), each repeating the *identical* `usage`
  object. Corpus-wide that was 19,696 assistant lines for 9,757 responses.
  Summing them naively makes every token figure **2× too high**. Dedupe on
  `message.id`; take the *max* `output_tokens` across the group, since a
  partial count is sometimes written before the final one.
- **82% of sessions contain backward timestamp jumps**, up to 4.4 hours. File
  order is not chronological order.
- **The encoded project directory name is lossy and aliases.** 27 encoded
  directories mapped to 24 real working directories. Never decode it — read
  `cwd` off each line. 15% of sessions have more than one.
- **Subagent transcripts live in a separate tree** (`<session>/subagents/`)
  and carry the *parent's* `sessionId`. A glob of `projects/*/*.jsonl` misses
  them entirely.
- **`history.jsonl` records only typed prompts**, not ones queued while Claude
  was working, and it does record slash commands (which never produce a
  transcript user line). Both must be accounted for before the two sources can
  be compared.
- **`stats-cache.json`'s `dailyModelTokens` excludes cache tokens** — it sums
  to exactly `inputTokens + outputTokens` — and its per-day buckets do not
  correspond to per-request timestamps. Only its cumulative total is
  comparable.

## Development

```
tests/test_ccdu.py              # 27 tests against tests/fixtures/
tests/test_ccdu.py --update     # re-freeze expected output
dev/make_fixtures.py            # regenerate the fixtures
dev/crosscheck.py               # compare against history.jsonl + stats-cache.json
```

**The fixtures are entirely fabricated** — six invented sessions, ~20 KB,
generated by `dev/make_fixtures.py`. Nothing is copied from a real transcript,
so there is no private project name, path, session id or token count anywhere
in this repo.

An earlier version copied real transcripts and scrubbed them. That was the
wrong trade: scrubbing is a blocklist, so it only removes what you remember to
remove, and project names under the mapped root survived it. Inventing the
data from nothing has no such failure mode, and has two side benefits — the
fixtures are small enough to read, and every number is chosen so the expected
totals can be checked by hand (see `test_known_totals`).

Tests never touch the live config directory, so they keep working after
cleanup deletes the transcripts this was developed on. `dev/crosscheck.py` is
the exception and is deliberately *not* a shipped `ccdu` mode: it reads two
undocumented internal files whose formats will drift, and a verification step
that fails for reasons unrelated to correctness is one you learn to ignore.
