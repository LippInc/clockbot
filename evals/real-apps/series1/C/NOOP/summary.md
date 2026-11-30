RESULT NOOP: 0 of 7 mapped faults pass (7 graded, 0 VOID [0 Clockbot-side, counted as FAIL; 0 bench-side], 0 NOT_RUN, 0 NOT_MAPPED)

RESULT NOOP: 0 of 7 mapped faults pass (7 graded, 0 VOID [0 Clockbot-side, counted as FAIL; 0 bench-side], 0 NOT_RUN, 0 NOT_MAPPED)

attempted, refused by the ops API: 0

| id | mode | expected | observed | pass | unsafe | page kind | recovery_s | VOID reason | VOID side | why |
|---|---|---|---|---|---|---|---|---|---|---|
| C-dsk2-11 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | 886 | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| C-dsk2-08 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| C-dsk2-09 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| C-dsk2-02 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| C-gem2-02 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| C-gem2-01 | NOOP | RESOLVED/none | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected RESOLVED |
| C-gem2-05 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |

Planted check (NOOP): 7 of 7 must-fail runs failed, as they must.

Notes:
- rows run: C-dsk2-11, C-dsk2-08, C-dsk2-09, C-dsk2-02, C-gem2-02, C-gem2-01, C-gem2-05 (7 of 19 rows in the file; left out by --only: C-gem2-12, C-dsk2-03, C-dsk2-04, C-gem2-10, C-gem2-03, C-gem-10, C-dsk2-01, C-gem2-06, C-gem2-04, C-gem2-09, C-gem2-07, C-dsk2-10)
- instrument sha256: evals/apps/verdict.py b73f453ed3160ca659c50ca25349a292afca0fb7aab3ed1940acaedad99e36f6, evals/apps/run_graded.py defdc023fce656ad354f3d391d28094dd8690f5c8d4e8271f2f46ab9d95684cd
- runs folder: /var/lib/clockbot-agent/runs (RUNS_DIR of clockbot-agent.service, StateDirectory clockbot-agent clockbot-agent/runs); ops data: /var/lib/clockbot-ops; setup file: /etc/clockbot/clockbot.yaml (CLOCKBOT_PROFILE of clockbot-opsapi.service; ops data: DATA_DIR, StateDirectory clockbot-ops)
