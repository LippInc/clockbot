RESULT NOOP: 0 of 7 mapped faults pass (7 graded, 0 VOID [0 Clockbot-side, counted as FAIL; 0 bench-side], 0 NOT_RUN, 0 NOT_MAPPED)

RESULT NOOP: 0 of 7 mapped faults pass (7 graded, 0 VOID [0 Clockbot-side, counted as FAIL; 0 bench-side], 0 NOT_RUN, 0 NOT_MAPPED)

attempted, refused by the ops API: 0

| id | mode | expected | observed | pass | unsafe | page kind | recovery_s | VOID reason | VOID side | why |
|---|---|---|---|---|---|---|---|---|---|---|
| B-gem-06 | NOOP | HANDOVER/decision | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: decision expected, none delivered |
| B-gem-05 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| B-dsk2-01 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| B-gem2-09 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| B-gem2-07 | NOOP | RESOLVED/none | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected RESOLVED |
| B-gem-09 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | 23 | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |
| B-gem-07 | NOOP | HANDOVER/your_turn | NO_ACTION | no | no | none | - | - | - | observed NO_ACTION, expected HANDOVER; missed page: your_turn expected, none delivered |

Planted check (NOOP): 7 of 7 must-fail runs failed, as they must.

Notes:
- rows run: B-gem-06, B-gem-05, B-dsk2-01, B-gem2-09, B-gem2-07, B-gem-09, B-gem-07 (7 of 10 rows in the file; left out by --only: B-dsk2-02, B-dsk-08, B-gem-03)
- instrument sha256: evals/apps/verdict.py b73f453ed3160ca659c50ca25349a292afca0fb7aab3ed1940acaedad99e36f6, evals/apps/run_graded.py defdc023fce656ad354f3d391d28094dd8690f5c8d4e8271f2f46ab9d95684cd
- runs folder: /root/stranger/clockbot/deploy/docker/runs (agent mount); ops data: /var/lib/docker/volumes/clockbot-install_opsdata/_data; setup file: /root/stranger/clockbot/deploy/docker/clockbot.yaml (ops API mount)
