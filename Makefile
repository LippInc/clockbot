# Common commands. Each target is one docker compose line, so they also work without make.
.PHONY: up down eval eval-noop scoreboard test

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

scoreboard:
	docker compose --profile eval run --rm grader python -m harness.scoreboard /data/eval

test:
	python -m pytest -q
