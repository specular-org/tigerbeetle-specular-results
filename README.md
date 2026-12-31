# TigerBeetle: Specular results

Specular run on [tigerbeetle/tigerbeetle](https://github.com/tigerbeetle/tigerbeetle) at commit `aea893f0298328321d57015d84717082358c2d2d`, finished 2026-12-25. Agent: Claude Code with `claude-opus-5-6`, effort `max`.

> **These results have not been reviewed by a person, so some may be wrong or already known.** Most of the bugs have not been reported to TigerBeetle yet.

## Results

61 candidate findings were checked:

| Result | Count |
|---|---|
| Reproduced | 48 |
| Already reported upstream, not tested again | 10 |
| False positive | 2 |
| Needs a Mac to confirm | 1 |

Of the 48 reproduced bugs, 14 are rated new, 33 partially known, and 1 already reported but not fixed. These ratings reflect only the earlier reports the agent found.

| Severity | Medium likelihood | Low likelihood | Total |
|---|---|---|---|
| Critical | 10 | 9 | 19 |
| High | 12 | 9 | 21 |
| Medium | 4 | 3 | 7 |
| Low | 0 | 1 | 1 |

No bug has a High likelihood. Severity says how bad a bug is; likelihood says how easily a user can hit it.

## Contents

| Path | Contents |
|---|---|
| [summary.md](summary.md) | **Start here.** All bugs in one list |
| [confirmed-bugs.md](confirmed-bugs.md) | Trigger, cause, evidence and suggested fix for each bug |
| [bug-ratings.md](bug-ratings.md) | Severity and likelihood of every finding, with reasons |
| [repro/](repro/) | Tests that reproduce the bugs |
| [confirmation/](confirmation/) | Result and investigation notes for each finding |
| [spec/](spec/) | TLA+ models, configurations and the [model checking report](spec/bug-report.md) |
| [harness/](harness/) | Code used to record traces from TigerBeetle |
| [analysis-report.md](analysis-report.md), [modeling-brief.md](modeling-brief.md) | Code analysis and modeling plan |
| [index.md](index.md), `*.log` | Links by finding, and run logs |

Likelihood was added after the main run by repeating only the rating step with a newer Specular, so the severity ratings also come from that second pass. `pipeline.log`, `pipeline-summary.md`, and the runtime and cost table in `summary.md` describe the main run.

Traces, model checker output, detailed test logs, binaries and agent transcripts are not included, so some files the notes mention are missing. Paths starting with `/mnt/run` refer to the machine used for the run.
