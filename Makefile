# Common commands. Each target is one docker compose line, so they also work without make.
.PHONY: up down eval eval-noop proof scoreboard test trap-pack

up:
	docker compose up -d --build

down:
	docker compose down

# Grade the running agent on every scenario: make eval SEEDS=11,12,13
SEEDS ?= 11
eval:
	docker compose --profile eval run --rm grader python -m harness.run all --seeds $(SEEDS)

# The planted do-nothing agent: the grader must fail it everywhere except the false alarm
eval-noop:
	CLOCKBOT_MODE=NOOP docker compose up -d agent
	CLOCKBOT_MODE=NOOP docker compose --profile eval run --rm grader python -m harness.run all --seeds $(SEEDS)
	docker compose up -d agent

# Prove the instruments on the current grader: every planted agent, then the RULES reference (5 x 6 runs, ~90 min)
PROOF_MODES ?= NOOP ALWAYS_PAGE ALWAYS_ASK RESTART_LOOP RULES
proof:
	for m in $(PROOF_MODES); do CLOCKBOT_MODE=$$m docker compose up -d agent && CLOCKBOT_MODE=$$m docker compose --profile eval run --rm grader python -m harness.run all --seeds $(SEEDS) || exit 1; done
	docker compose up -d agent
	docker compose --profile eval run --rm grader python -m harness.scoreboard /data/eval

# Run a folder of outside files through intake, one at a time, on the running stack (make up first).
# Writes tests/trap-pack/RUN-<UTC time>.md, never RESULTS.md. Without DIR it runs our own hostile inputs.
DIR ?= tests/intake/hostile
trap-pack:
	TRAP_DIR="$(DIR)" docker compose --profile eval run --rm trappack

scoreboard:
	docker compose --profile eval run --rm grader python -m harness.scoreboard /data/eval

test:
	python -m pytest -q
