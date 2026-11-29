# Watch more than the default draft

`setup.py init` writes a draft that watches one health page per service, keeps an impact list for those pages, and
pages to a local file. That misses the faults where the app keeps answering its health pages while customers are
broken: the public site down, data folders that no longer take writes, error lines piling up in a log. `setup.py
check` prints the list of what a file's default lines do not see (the "Not watched" list). Each section below adds
one of them: copy the block into the file, fix the paths and names, then run `python tools/setup.py check
clockbot.yaml` after each edit; every block on this page loads.

## The front door

A service's own health page can answer while the address your customers use is broken. A `front_door` probe asks the
page customers open and follows redirects (`init` writes this block for you when you run it with `--front-door <url>`):

```yaml
readings:
  front_door:
    probe: "https://your-site.example/"
    follow: true
    samples: 2
    fail_min: 2
    label: "the front door"
impact:
  - {reading: front_door, op: "==", value: 1, for_s: 120}
```

`for_s` gives the line room to be wrong before it pages: while services are still starting, the front door can fail
for a while (check warns when an impact line waits less than the services' start time).

## A page that reads the database

A login, admin or API page often renders without the database, so it is a poor health page. Pick a page that shows
data a customer expects: a product list, a recent-posts page. It must need no login, and the URL must hold no
secret: probe URLs can appear in Clockbot's own logs and pages.

```yaml
readings:
  data_page:
    probe: "https://your-site.example/products"
    follow: true
    samples: 2
    fail_min: 2
    label: "a page that reads the database"
impact:
  - {reading: data_page, op: "==", value: 1, for_s: 120}
```

## A health page for each service

The list's per-service line ("only whether it runs, not whether it answers") means the service has no `health:` URL.
Write one under the service, indented like the service's other lines:

    health: "http://web:8000/healthz"

`init` writes an impact line for every service that has a health URL; add it too. `<service>.up` is built in: it is 1
while the service's health URL answers.

```yaml
impact:
  - {reading: web.up, op: "==", value: 1}
```

## Error lines in the app's own log

A health page can be fine while the app is writing errors into its own log. A `log_count` reading counts the log
lines of the last minute (60 seconds) that contain a piece of text. The reading's id prefix names the service
(`web.log_errors` reads the log of the service named `web`), and the service needs a `logs:` line (`docker`,
`systemd` or `file:<absolute path>`):

```yaml
readings:
  web.log_errors:
    log_count: " ERROR "
    label: "error lines in the web log"
impact:
  - {reading: web.log_errors, op: "<", value: 20, for_s: 300}
```

How to pick the number: count the busiest normal minute, a few times (Docker:
`docker logs <container> --since 1m 2>&1 | grep -c " ERROR "`; systemd:
`journalctl -u <unit> --since -1m | grep -c " ERROR "`), or divide one normal hour's count by 60 and add headroom,
and set `value:` above it. The `2>&1` matters: the reading counts both output streams, and many apps log their
errors to stderr, so a count without it comes out too low (the journal keeps both streams, so `journalctl` needs
no flag).

The impact line means: customers are fine while the minute's count stays below `value:`. The line must keep failing
for `for_s` before it pages, so a short burst does not page on its own.

This check is not on by default: during setup there is no traffic, so there is nothing to measure a normal minute
from; and just after a fix the lines an outage left behind are still in the log, so a default number would page
either too soon or never.

## 5xx lines in the web front's access log

If a web front (nginx, Apache, Caddy) stands in front of the app, its access log says how often customers got a 5xx
answer. Add the front as a watched-only service with its log file, then count:

```yaml
readings:
  front.fivexx:
    log_count: '" 5[0-9][0-9] '
    label: "5xx lines in the access log"
impact:
  - {reading: front.fivexx, op: "<", value: 5, for_s: 120}
```

The pattern matches the status field of the common combined log format (`"GET / HTTP/1.1" 502 15 ...`); check it
against your own log format. Pick `value:` the same way as above: count the 5xx lines of a normal minute and set it
above that.

## Whether the app can still write its data folders (host installs)

A full disk or a changed folder owner stops writes while every health page still answers. A `writable` reading
checks whether the service's user could still write into the folder: the answer is computed from the folder's
owner, mode, mount and free space, and nothing is written. The impact line is what turns the reading into a page:

```yaml
readings:
  web.data_writes:
    writable: "/srv/notes-web/data"
    user: "www-data"
impact:
  - {reading: web.data_writes, op: "==", value: 1}
```

## Pages to a phone

The draft pages to a local file (`pages-sent.jsonl`), which nobody watches. Delete that line and switch on one of the
commented page lines above it (ntfy or Slack):

```yaml
page: {kind: "ntfy", url_env: "NTFY_URL"}
```

`NTFY_URL` names the environment variable that holds the topic's address; the Slack twin is
`page: {kind: "slack", url_env: "SLACK_WEBHOOK_URL"}`.
