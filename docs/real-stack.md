# How Clockbot reaches the world

Clockbot's code has no app in it. A specific app arrives as a **setup file** (`clockbot.yaml`): which services exist, on which platform, their health URLs and readings, the alerts that count, and the actions Clockbot may take, each bound to one verb of a closed list. The demo shop in this repo is setup file number 1: [`sandbox/clockbot.yaml:1`](../sandbox/clockbot.yaml) (its own `demo` platform kind, the traffic router, is sandbox-only and a real app has no such line).

Pointing Clockbot at your own app this way is built for Docker Compose and systemd services, with one setup file and no code change (the README's "Use it on your own app"), and it has been tried on one Compose app and one systemd app, each set up by a tester (an AI agent) who had only the repository's docs.

The path from the file to the world, and every step is code on this tree:

1. **The file is the only input.** `CLOCKBOT_PROFILE=<path>` names it; unset or the old `legacy` value is refused with one line, exit code 2 (`clockbot/opsapi/app.py:250`). `clockbot/profile/load.py:1259` reads and cross-checks it offline — no network, no environment values, every reason collected before it refuses. The verbs an action may bind are a closed list in code (`clockbot/profile/verbs.py:41`); the file can never add one, and each verb's code ceiling decides whether it may run unasked.
2. **The ops API is the only hands.** Every read and every change goes through it: `POST /v1/check/{op}` (`clockbot/opsapi/app.py:640`) answers `would_run` or why not, `POST /v1/ops/{op}` (`clockbot/opsapi/app.py:670`) runs the action as a stepped job (`clockbot/opsapi/jobs.py:105`, each step killable). Nothing else in Clockbot touches infrastructure.
3. **The registry turns the file into runnable actions.** `clockbot/opsapi/registry.py:280` builds one entry per action id the file declares: its verb, targets, mode, the params rules, the verb's precondition template and the driver of each target's platform. No request can add an action, a target or a param value.
4. **Decisions come from trusted readings, never from the model.** The verb templates (`clockbot/opsapi/verbs.py:1`) read only the readings source (`clockbot/readings/source.py:120`) and the runtime state the driver reports; the setup file supplies thresholds and targets, never logic. A reading that cannot be read says `not_checked`, which blocks.
5. **Drivers do the reaching.** `clockbot/opsapi/launch.py:158` builds one driver per platform kind the file declares, from environment only, and stops the start naming a kind whose driver it cannot build. Drivers exist for docker, systemd, k8s, vercel and render (`clockbot/profile/verbs.py:13` is the full kind list); a driver is any object with `resolve`, `state`, `steps` and `check` (`clockbot/opsapi/registry.py:8`). It supplies steps and readings; it never decides. Services whose platform has no driver are watched through their `health` URL only.

## What a new app takes

A setup file, and nothing else, when its platforms are ones above. On the repo's own systemd test bed the host install runs against a hand-written setup file for a unit Clockbot has never seen (`tools/install/host_live.sh:189`, the `write_setup` helper): that is a second app end to end. The file's thresholds, `when` lines and runbooks are the owner's words about their own alerts — writing them against the app's real readings is the work, and the loader refuses a file whose actions its services do not support. A platform Clockbot has no driver for needs a driver: that is the one place new code can enter, and it is the only code that talks to that platform.

| Verb | What it does | A common production equivalent |
|---|---|---|
| `restart` | restarts one declared service, through its platform's driver | a rolling restart of one deployment, unit or container |
| `start` | starts one declared service that stopped, only after a crash read from Docker's or systemd's own record (never after a clean stop); an FYI page after each start | a supervisor's restart-on-failure |
| `rollback` | back to the previous release, through the deploy platform's driver | a deploy-tool rollback or canary abort |
| `scale` | a Deployment's replicas between the file's bounds | an HPA's min/max, by hand |
| `set_switch` | the owner's own HTTP call or command, one value from its declared params | a feature flag or config value |
| `run_action` | the owner's own operational HTTP call or command | any existing ops endpoint or runbook command |
| `compress_logs` | gzips rotated files in the one folder the file names, content kept | a forced logrotate run |
| `page` | writes to the local on-call inbox fixed in config | a paging service; the address is never model-chosen |
