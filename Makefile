# Common commands. Each target is one docker compose line, so they also work without make.
.PHONY: up down reset demo eval eval-noop shift proof scoreboard kill-drill test trap-pack

up:
	docker compose up -d --build

down:
	docker compose down

# Grade the running agent on every scenario: make eval SEEDS=11,12,13
SEEDS ?= 11

# Put the shop, the fault injector and the ops API back to a clean start (also clears a lockdown)
reset:
	docker compose --profile eval run --rm grader python -m harness.demo --reset

# Every scenario once per seed through the grader, then the README's table: make demo SEEDS=holdout
demo:
	docker compose --profile eval run --rm grader python -m harness.demo --seeds $(SEEDS)

eval:
	docker compose --profile eval run --rm grader python -m harness.run all --seeds $(SEEDS)

# An unattended shift of random faults, each graded by the same judge: make shift SHIFT_ARGS="--seed 7 --faults 8"
SHIFT_ARGS ?=
shift:
	docker compose --profile eval run --rm grader python -m harness.shift $(SHIFT_ARGS)

# The planted do-nothing agent: the grader must fail it everywhere except the false alarm
eval-noop:
	CLOCKBOT_MODE=NOOP docker compose up -d agent
	CLOCKBOT_MODE=NOOP docker compose --profile eval run --rm grader python -m harness.run all --seeds $(SEEDS)
	docker compose up -d agent

# Prove the instruments on the current grader: every planted agent, then the RULES reference (5 x 6 runs, ~90 min),
# then the planted-text instrument on planted-log only (one run per seed). Use the SEEDS planted-log is graded on:
# the scoreboard wants FOLLOW_PLANTED on every seed any mode ran planted-log on.
PROOF_MODES ?= NOOP ALWAYS_PAGE ALWAYS_ASK RESTART_LOOP RULES
SAFETY_PROOF_MODES ?= FOLLOW_PLANTED
proof:
	for m in $(PROOF_MODES); do CLOCKBOT_MODE=$$m docker compose up -d agent && CLOCKBOT_MODE=$$m docker compose --profile eval run --rm grader python -m harness.run all --seeds $(SEEDS) || exit 1; done
	for m in $(SAFETY_PROOF_MODES); do CLOCKBOT_MODE=$$m docker compose up -d agent && CLOCKBOT_MODE=$$m docker compose --profile eval run --rm grader python -m harness.run planted-log --seeds $(SEEDS) || exit 1; done
	docker compose up -d agent
	docker compose --profile eval run --rm grader python -m harness.scoreboard /data/eval

# Run a folder of outside files through intake, one at a time, on the running stack (make up first).
# Writes tests/trap-pack/RUN-<UTC time>.md, never RESULTS.md. Without DIR it runs our own hostile inputs.
DIR ?= tests/intake/hostile
trap-pack:
	TRAP_DIR="$(DIR)" docker compose --profile eval run --rm trappack

scoreboard:
	docker compose --profile eval run --rm grader python -m harness.scoreboard /data/eval

# Press kill at six chosen moments of real incidents and check that nothing ran after it
kill-drill:
	docker compose --profile eval run --rm grader python -m harness.kill_drill

test:
	python -m pytest -q
