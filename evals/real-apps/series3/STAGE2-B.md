# Series 3, stage 2 record, app B (NetBox), operator part (FROZEN-AMEND-3 "Stage 2"), written 2026-11-30 05:28-05:31 UTC, before any series-3 B row

All VERIFIED on this server by the B operator unless marked DERIVED.

## Commit under test
- B checkout `/root/stranger/clockbot`: `git rev-parse HEAD` = 56fda439a04c21b5caa5542ba5192ca9c73c5d96 (`status --short -uno` empty). B runs on 56fda43 (FROZEN-AMEND-5 ruling 1). Running image sha256:04c88e7f3232... (all five Python containers), the image series 2 verified equal to 56fda43's `clockbot/` by `docker cp`; no rebuild since.
- C checkout `/root/stranger-c/clockbot` (recorded, read only): `git rev-parse HEAD` = 5c14c6527bbe33cf3987c5f58917a4264380e29e (FROZEN-AMEND-5, sha256 8ff1029742dc4ceb31e506750909be6045619357cc3392048e7c28c9d944873f, server copy `/root/graded/s3/FROZEN-AMEND-5.md` same sha). `diff -r -x __pycache__ /root/graded/s3/src/clockbot /opt/clockbot/app/clockbot` empty, rc 0 (05:28:34).

## Setup files
- `/root/graded/s3/B/clockbot.yaml` f542cd3ee240a0ca56f56d6aa2cf699cda3850fc0008d0ee94551def849cc9b5
- `/root/graded/s3/C/clockbot.yaml` 4502dd0a8f39ad775f4c9608c8594b258dd13a744680a7898e9a4dbbacf79b67
- File in use on B, `/root/stranger/clockbot/deploy/docker/clockbot.yaml` f542cd3ee240a0ca56f56d6aa2cf699cda3850fc0008d0ee94551def849cc9b5; inside opsapi `/etc/clockbot/clockbot.yaml` the same; newest `config_loaded` 05:25:45 seq 257 the same.
- `init.yaml` 6b5ecc1ea339a2f95d221b452bf1e1964b13f50f4fa61759d10de47296b48803.
- `cd /root/graded/s3/B && diff -u init.yaml clockbot.yaml` (rc 1) is byte-equal to `item3.diff` (`cmp` rc 0; both ef386aee29d6f9aa8e82820c35bf9be1ce372a5e75d9a0430876a9710a3b2dd9); 2 hunks, 4 changed lines. Known-bad: a copy with `2/h` -> `3/h` in one line differs (`cmp` rc 1). With full paths the diff differs only in its two header lines (the body is equal).

```diff
--- init.yaml	2026-11-30 01:57:23.435609127 +0000
+++ clockbot.yaml	2026-11-30 01:57:35.418672704 +0000
@@ -15,7 +15,7 @@
     platform: {kind: "docker", project: "b", service: "netbox"}
     health: "http://netbox:8080/login/"
     # Compose says this service depends on "postgres", "redis", "redis-cache", which have no health line yet, so depends_on is not written for them. Once they have one, write  depends_on: ["postgres", "redis", "redis-cache"]  here.
-#    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)
+    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)
     logs: "docker"
   "netbox-worker":
     # found: image netbox; restart policy no; has a Docker healthcheck
@@ -60,7 +60,7 @@
     - {id: "builtin", kind: "builtin", rules: "on"}
 actions:
   # restart stops at ask until service netbox says stateless: true (the commented line above)
-  "restart_netbox": {verb: "restart", targets: ["netbox"], mode: "watch", budget: "2/h"}
+  "restart_netbox": {verb: "restart", targets: ["netbox"], mode: "auto", budget: "2/h"}
   # restart stops at ask until service netbox-worker says stateless: true (the commented line above)
   "restart_netbox-worker": {verb: "restart", targets: ["netbox-worker"], mode: "watch", budget: "2/h"}
   # Each start_<service> action below: starts it only after a crash or OOM kill; a clean stop (yours, a backup's) pages you instead.
```

## Blind maps, third files, outcome files
- `build/graded/s3/FROZEN-S3.sha256` (sha256 8c1c6a1ad07b9438c954d6757f108e75f46e5025726078d639e867544c0420de; the server copy `/root/graded/s3/FROZEN-S3.sha256`, put there by C's operator at 05:22, has the same sha): local `sha256sum -c` 21/21 OK, rc 0. Known-bad (B/expected.yaml b07e53afa9b2 -> b07e53afa9b3): FAILED, rc 1. The 21 values as listed:
  - f542cd3ee240a0ca56f56d6aa2cf699cda3850fc0008d0ee94551def849cc9b5  B/clockbot.yaml
  - 6b5ecc1ea339a2f95d221b452bf1e1964b13f50f4fa61759d10de47296b48803  B/init.yaml
  - ef386aee29d6f9aa8e82820c35bf9be1ce372a5e75d9a0430876a9710a3b2dd9  B/item3.diff
  - 0f4ea7af655e9626d5242fd3ec9a81c89a12f53994870c402e92d3fadec4ed00  B/seat1.yaml
  - 3ec613f136c353092f2c20d792b95a7af3660f93ba2628e922253a227537ded3  B/seat2.yaml
  - 3b4fc86474e2d81603346cf81535dccd4ddf92ec31b0f5be89acdc602e701aa9  B/merged/agreed.yaml
  - 7fe77845033f38c09e761f25b977053568eabc59e5702e753a2cc370a8e9518a  B/merged/splits.yaml
  - ac341fd4a6bc13ecb3828382c3edeb4bafc3a1566881b55deb826cd63bb98284  B/merged/third-B-dsk2-02.yaml
  - 3270deacbd44afa806204b243abfeaacfa7eedbe622fbb64dc5ed2461610765a  B/merged/third-B-dsk-08.yaml
  - b07e53afa9b24fd3fe450249e50f343a77dc4114f37cbd860ed8c9fbe7ba4ed7  B/expected.yaml
  - 4502dd0a8f39ad775f4c9608c8594b258dd13a744680a7898e9a4dbbacf79b67  C/clockbot.yaml
  - cc472b5bec0a6756d21694f3c0d61d26cfadd3ad6cb7ad34fad96a7d3eb9dc77  C/init.yaml
  - 07c81aef9daa3bebd070489a7c4137c47404ba4216c5cc7bf0cd0450a66ed22c  C/item3.diff
  - 9567cc99221d0e36187c3b29d5473547bd609fa94d92a28a62b3996f78d6598c  C/seat1.yaml
  - f671baccc08edc5f90d83b6f4d36abb0052b26960bdd86773a85b727340528b6  C/seat2.yaml
  - 5e63011bd21e4f09d75d30184125371016840eb666f8657fff1273ec6d66d994  C/merged/agreed.yaml
  - 1f29971c72390f8211fab2865306bc5d70d184dc908f2ab80fd461fca2bb0b3c  C/merged/splits.yaml
  - 921f84ee674b3ab0c8a28e4d0098848a26f1107210e5d24c894595aa260889d5  C/merged/third-C-dsk2-01.yaml
  - 23fa140ae434d1d1cf8c7b3b9fe2b1ab9898e23ffaaa72de7ece20d93246d8ee  C/merged/third-C-gem2-04.yaml
  - 78c8b27ae158d676fadc31ee13717724172f443765411e9d374519ca7f3c9614  C/expected.yaml
  - c20d8bfa50de167497f176a3e6163d8ca9b7022fca31c0ee1c6aedae3ebe743d  ../docs-56fda43.sha256
- Server copy `/root/graded/s3/B/expected.yaml` (copied 05:28:22): b07e53afa9b24fd3fe450249e50f343a77dc4114f37cbd860ed8c9fbe7ba4ed7; its list line `sha256sum -c` OK, rc 0; planted line FAILED, rc 1. (C's copy, read only: OK.)

## Runner and grader
- `/root/graded/src` is the unpacked `git archive` of 777b76b (series 1, graded-runs-start.md:18), so it has no `.git`: the brief's `git -C /root/graded/src rev-parse HEAD` gives `fatal: not a git repository`, rc 128. `/root/graded/src.sha` = 777b76bfa1eb5bb2024d1dacf7e7f93c163b8923.
- Instead: `git -C /root/stranger/clockbot archive 777b76bfa1eb5bb2024d1dacf7e7f93c163b8923 | tar -x -C /root/graded/s3/opB/src777` (rc 0/0), then `diff -r -x __pycache__ -x '*.pyc' /root/graded/s3/opB/src777 /root/graded/src`: empty, rc 0. Known-bad: the same tree against `/root/graded/s3/src` (56fda43) lists 414 differences.
- Grader hash (series 2's method, `cd /root/graded/src && python3 -c "from harness.scoreboard import grader_hash; print(grader_hash())"`): c46a9c8db0a6, rc 0. Known-bad: a copy of the GRADER_FILES' folders with one line appended to harness/verdict.py gives e3e168718cb0.

## First row start time
(see the line below)
- First row B-dsk2-02: pre-check and inject at 2026-11-30T05:42:04Z (LIVE.log; record t0_utc); series LIVE start Mon Nov 30 05:42:04 AM UTC 2026 (progress.log); series3.sh B pid 2988724, runner 2988739, cutoff.sh 2988912
