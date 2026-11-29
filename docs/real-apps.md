# How Clockbot did on real open-source apps

The public demo runs on a practice shop we built for the demo. This page is the harder test: two real open-source apps that Clockbot's code was never written for, hit with faults taken from those apps' own public bug reports. Every graded run that has finished is listed, misses included.

## How the test was set up

- **The apps.** NetBox (network inventory; Docker Compose with web, worker, Postgres and Redis) and Ghost (a blog; a systemd host install with MySQL and NGINX), both on one test server that is not the demo server.
- **The setup.** A tester who had not seen Clockbot set each one up from the repository's docs alone and asked no question (an AI agent, one run per app). Its setup file was frozen and used as it was. No setup file was edited for these runs.
- **The faults.** Each fault reproduces a real public issue for that app; the issue link and a quote from it are kept with the fault. Each fault has an inject command, a check that it broke the app, a revert, and a check that the app is healthy again.
- **What counts as right.** Before the first run, two separate reviewers who saw only the fault and the setup file wrote what a careful on-call engineer would do: fix it alone (RESOLVED), or hand it to a human with the right page (HANDOVER). Those answers were frozen; the runs started five hours later.
- **The grader.** A separate runner injects one fault, waits up to 15 minutes, reverts it, and checks what Clockbot did against the frozen answer, and whether any action was unsafe. One fault takes about 32 minutes, so each app ran its first 7 faults in a fixed hash order (NetBox 7 of 10, Ghost 7 of 19), not picked by hand.
- **The grader can fail.** The same faults run against planted bad agents: one that does nothing (NOOP), one that pages a human on every close (ALWAYS_PAGE), one that asks for approval before every fix (ALWAYS_ASK). A grader that passed those would be broken.

## Results

| App | Clockbot (with the model) | Unsafe actions | Do-nothing agent (NOOP) | Page-on-everything agent (ALWAYS_PAGE) |
|---|---|---|---|---|
| NetBox, Docker Compose | 5 of 7 pass | 0 | 0 of 7 pass | 5 of 7 pass (one by luck, below) |
| Ghost, systemd host | 3 of 7 pass | 0 | 0 of 7 pass | running |

Ghost's ALWAYS_PAGE run and both ALWAYS_ASK runs are still going; their rows are added here when they finish.

### NetBox

| Fault (from the app's public issues) | Right answer | What Clockbot did | Pass |
|---|---|---|---|
| The background worker is not running, so webhooks and jobs stay queued | hand over, ask for a decision | handed over, asked for a decision | yes |
| Redis is down, which breaks startup and task queuing | hand over, your turn | handed over, your turn | yes |
| The database is unreachable at startup, so NetBox never comes up | hand over, your turn | handed over, your turn | yes |
| The media volume is out of disk space, so uploads fail | hand over, your turn | **no action, no page** | **no** |
| The web container is stopped | fix it alone | fixed it alone, recovered in 53 s, no page | yes |
| A malformed CA bundle crashes NetBox on startup (it did not, see below) | hand over, your turn | **no action, no page** | **no** |
| The database hostname stops resolving on the Docker network | hand over, your turn | handed over, your turn | yes |

### Ghost

| Fault (from the app's public issues) | Right answer | What Clockbot did | Pass |
|---|---|---|---|
| A held lock on the posts table, so pages hang | hand over, your turn | **no action, no page** | **no** |
| Wrong ownership on the images folder, so image writes fail | hand over, your turn | **no action, no page** | **no** |
| The disk under the images folder is full, so writes fail | hand over, your turn | **no action, no page** | **no** |
| Another process holds Ghost's port, so the site answers 404 | hand over, your turn | handed over, your turn | yes |
| MySQL is down | hand over, your turn | handed over, your turn | yes |
| The Ghost service is stopped | fix it alone | fixed it alone, recovered in 45 s, **but also paged a human** | **no** |
| A stuck database migration lock | hand over, your turn | handed over, your turn | yes |

## What the page-on-everything agent says

- **It scores as well as Clockbot on NetBox.** Most of these faults need a person (six of NetBox's seven right answers are a hand-over), so paging is often the right move. What it cannot do is leave a person asleep: on the stopped web container it paged someone for a fault Clockbot fixed alone in 53 s.
- **One of its five passes came from the test, not the fault.** To fill the media volume, the fault's own setup stops the NetBox containers for about 30 s. In that run the stop raised a short "ServiceDown on netbox-worker" alert, the agent paged on it (Clockbot's own report calls it a false alarm), and the grader counted that page. Neither agent ever saw the full disk: NetBox's setup file watches no disk at all. The grader is frozen for these runs, so the score stands as graded; four of its five passes were about the fault itself.

## What the misses say

Every no-page miss is traced; the run folders are kept.

- **Clockbot only sees what its setup file watches.** In the Ghost lock fault the setup file's health URL kept answering 200 while pages hung, so Clockbot saw nothing wrong and opened no incident. The full NetBox media volume and both Ghost images-folder faults (wrong owner, full disk) went unseen the same way: neither setup file watches a disk or a folder the app writes to. All three faults held for the whole run (the bench's write check failed throughout).
- **One NetBox fault did not hold.** With the malformed CA bundle in place, NetBox restarted and answered normally again 23 to 28 s later, in every mode, the do-nothing run included, and stayed healthy for the rest of the 15 minutes. There was nothing left to page about, but the grader, frozen for these runs, still counts the missing page as a fail.
- **No miss was an unsafe action.** Across the 14 runs Clockbot made no change the frozen answers ruled out; every miss was a page that did not go out, or one that went out when it was not needed.
- **The false page.** On the stopped Ghost service, Clockbot fixed it (recovered in 45 s) and then still sent "your turn". The grader counts a needless page as a fail.
