# Real-app graded runs: the raw data

Every graded run behind [`docs/real-apps.md`](../../docs/real-apps.md), copied from the test server as it was written. NetBox is app `B`, Ghost is app `C`. Nothing here is edited except three things: folders the server named `runs/` are named `rows/` here (this repo ignores every `runs/` folder), and server paths under `/root/graded/` that point into those folders say `rows` too; each runner log sits inside its mode folder (on the server it sits next to it); one path on the lead's laptop is blanked as `<local checkout>` (`series2/upgrade.md`). Paths that point into Clockbot's own run folders on the server (`/var/lib/clockbot-agent/runs`, `/root/stranger/.../runs`) are left as recorded.

## Layout

| Folder | What it holds |
|---|---|
| `inputs/B`, `inputs/C` | Frozen before the first graded run (sha256 in `inputs/FROZEN.sha256`): every kept fault with its public issue link and quote and its inject, check, revert and healthy-check commands; the rows as the runner reads them; the setup file the tester wrote; the two blind reviewers' answers and the merged, frozen answer the grader uses |
| `series1/<app>/<mode>` | Series 1: Clockbot (`LIVE`) and the three planted agents, 7 faults each, at commit `d2c28a8`. The planted agents are bad on purpose, to show the grader can fail them: `NOOP` does nothing, `ALWAYS_PAGE` pages a human on every close, `ALWAYS_ASK` asks for approval before every fix |
| `series2/<app>/LIVE`, `series2/B-planted/<mode>` | Series 2: the same faults on the code-stop commit `56fda43`; NetBox's planted agents ran again because what the grader reads about pages changed. `upgrade.md` and `FROZEN.sha256` record the upgrade and the freeze. NetBox's `ALWAYS_ASK` re-run was still running when this folder was copied |
| `series3/<app>/LIVE` | Series 3: 15 faults no version of Clockbot had run. `clockbot.yaml` is the setup file used, `init.yaml` what Clockbot's `init` wrote, `item3.diff` the one change between them; `expected.yaml` the frozen answers. The freeze record is `series3/FROZEN-S3.sha256`, `STAGE2-B.md`, `STAGE2-C.md` and `FROZEN-AMEND-5.md` |
| `series3/<app>/nofault` | The no-fault hour: no fault, one ordinary restart of the web service; any page counts as a false page |
| `series3/<app>/retest` | The re-test of known misses on the fresh setup files (its own frozen answers in `expected.yaml`, freeze `series3/RETEST.sha256`), reported apart, never added into a series |
| `afterfix-73432c8/C-dsk2-03`, `afterfix-73432c8/C-dsk2-11` | The two Ghost faults where Clockbot had restarted, run once more after the restart fix on commit `73432c8`. Labelled, not graded, never added into a series, even though each `summary.md` counts its one row as graded (see `LABEL.txt`) |

A row marked `VOID` is a fault that did not take on our server (the app kept working), so it is not graded.

## Reading one run

Each mode folder has `summary.md` (one line per fault, the result line at the top), `summary.json`, and the runner's log `<mode>.log`. In `rows/` each fault has:
- `<id>.json`: the verdict. Expected outcome and page, what was observed, pass, unsafe operations, timings, the incidents it saw, every op and page in the window.
- `<id>.steps.jsonl`: the runner's own steps (inject, the fault taking, observation, revert).
- `<id>/incidents/<incident>/`: Clockbot's trace for that incident. `report.md` and `report.json` are the incident report; `audit.jsonl` is the hash-chained audit log (every tool call, finding, proposal, check and decision); `row.json` is the runner's note of which row it was.
