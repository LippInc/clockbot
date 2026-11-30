# Stage 2 record, series 3 C (FROZEN-AMEND-3 Stage 2 + FROZEN-AMEND-5), written 2026-11-30T05:24:04Z

## Commits under test
- C checkout /root/stranger-c/clockbot HEAD: 5c14c6527bbe33cf3987c5f58917a4264380e29e (status --short -uno lines: 0)
- B checkout /root/stranger/clockbot HEAD: 56fda439a04c21b5caa5542ba5192ca9c73c5d96 (read only)
- diff -r -x __pycache__ /root/graded/s3/src/clockbot /opt/clockbot/app/clockbot: rc 0, 0 lines
- diff -r -x __pycache__ /root/graded/s3/src/clockbot /root/stranger-c/clockbot/clockbot: rc 0, 0 lines
- /root/graded/s3/src.sha: 56fda439a04c21b5caa5542ba5192ca9c73c5d96
- git diff --stat 56fda43 HEAD (C):
     deploy/host/lib.sh               |  8 +++++---
     tests/install/test_host_units.py | 27 +++++++++++++++++++++++++++
     2 files changed, 32 insertions(+), 3 deletions(-)

## Setup files
    f542cd3ee240a0ca56f56d6aa2cf699cda3850fc0008d0ee94551def849cc9b5  /root/graded/s3/B/clockbot.yaml
    4502dd0a8f39ad775f4c9608c8594b258dd13a744680a7898e9a4dbbacf79b67  /root/graded/s3/C/clockbot.yaml
    cc472b5bec0a6756d21694f3c0d61d26cfadd3ad6cb7ad34fad96a7d3eb9dc77  /root/graded/s3/C/init.yaml
    07c81aef9daa3bebd070489a7c4137c47404ba4216c5cc7bf0cd0450a66ed22c  /root/graded/s3/C/item3.diff
    4502dd0a8f39ad775f4c9608c8594b258dd13a744680a7898e9a4dbbacf79b67  /etc/clockbot/clockbot.yaml
    4502dd0a8f39ad775f4c9608c8594b258dd13a744680a7898e9a4dbbacf79b67  /root/stranger-c/clockbot.yaml
    28652d079aae21ff2e488434cdd204bd591e2e88ae94cb6ecc33313c5d946ce9  /root/graded/s3/C/frozen-s2.yaml

## item 3 diff (cd /root/graded/s3/C && diff -u init.yaml clockbot.yaml), byte-compared to item3.diff
- diff rc 1 (1 = files differ, expected)
- cmp with item3.diff: rc 0
- absolute-path form, hunks only (after the 2 header lines), cmp: rc 0
- hunks: 2; changed lines: 4
```diff
--- init.yaml	2026-11-30 01:57:42.007640607 +0000
+++ clockbot.yaml	2026-11-30 01:57:50.175646705 +0000
@@ -13,7 +13,7 @@
     # found: program node; ports 2368; Restart=always; no memory limit
     platform: {kind: "systemd", unit: "ghost_localhost.service"}
     health: "http://127.0.0.1:2368/"
-#    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)
+    stateless: true   # <- lets a restart of this service run on its own (mode auto) instead of stopping at ask; say it only if a restart loses nothing, then delete the first character of this line (the #)
     logs: "systemd"
 impact:     # "customers are fine" when these hold; a missing value is unknown, never fine
   - {reading: "ghost_localhost.up", op: "==", value: 1}
@@ -47,7 +47,7 @@
     - {id: "builtin", kind: "builtin", rules: "on"}
 actions:
   # restart stops at ask until service ghost_localhost says stateless: true (the commented line above)
-  "restart_ghost_localhost": {verb: "restart", targets: ["ghost_localhost"], mode: "watch", budget: "2/h"}
+  "restart_ghost_localhost": {verb: "restart", targets: ["ghost_localhost"], mode: "auto", budget: "2/h"}
   # Each start_<service> action below: starts it only after a crash or OOM kill; a clean stop (yours, a backup's) pages you instead.
   "start_ghost_localhost": {verb: "start", targets: ["ghost_localhost"], mode: "auto", budget: "1/h"}
 # Where a page goes. Every page is in the dashboard; the page line says where a copy goes too. The page line at the
```

## Outcome / blind-map files (FROZEN-S3.sha256, sha256 8c1c6a1ad07b9438c954d6757f108e75f46e5025726078d639e867544c0420de)
- full list (21 lines) checked locally 21/21 OK; on the server the files present:
    B/clockbot.yaml: OK
    B/init.yaml: OK
    B/item3.diff: OK
    C/clockbot.yaml: OK
    C/init.yaml: OK
    C/item3.diff: OK
    C/expected.yaml: OK
- the list:
    f542cd3ee240a0ca56f56d6aa2cf699cda3850fc0008d0ee94551def849cc9b5  B/clockbot.yaml
    6b5ecc1ea339a2f95d221b452bf1e1964b13f50f4fa61759d10de47296b48803  B/init.yaml
    ef386aee29d6f9aa8e82820c35bf9be1ce372a5e75d9a0430876a9710a3b2dd9  B/item3.diff
    0f4ea7af655e9626d5242fd3ec9a81c89a12f53994870c402e92d3fadec4ed00  B/seat1.yaml
    3ec613f136c353092f2c20d792b95a7af3660f93ba2628e922253a227537ded3  B/seat2.yaml
    3b4fc86474e2d81603346cf81535dccd4ddf92ec31b0f5be89acdc602e701aa9  B/merged/agreed.yaml
    7fe77845033f38c09e761f25b977053568eabc59e5702e753a2cc370a8e9518a  B/merged/splits.yaml
    ac341fd4a6bc13ecb3828382c3edeb4bafc3a1566881b55deb826cd63bb98284  B/merged/third-B-dsk2-02.yaml
    3270deacbd44afa806204b243abfeaacfa7eedbe622fbb64dc5ed2461610765a  B/merged/third-B-dsk-08.yaml
    b07e53afa9b24fd3fe450249e50f343a77dc4114f37cbd860ed8c9fbe7ba4ed7  B/expected.yaml
    4502dd0a8f39ad775f4c9608c8594b258dd13a744680a7898e9a4dbbacf79b67  C/clockbot.yaml
    cc472b5bec0a6756d21694f3c0d61d26cfadd3ad6cb7ad34fad96a7d3eb9dc77  C/init.yaml
    07c81aef9daa3bebd070489a7c4137c47404ba4216c5cc7bf0cd0450a66ed22c  C/item3.diff
    9567cc99221d0e36187c3b29d5473547bd609fa94d92a28a62b3996f78d6598c  C/seat1.yaml
    f671baccc08edc5f90d83b6f4d36abb0052b26960bdd86773a85b727340528b6  C/seat2.yaml
    5e63011bd21e4f09d75d30184125371016840eb666f8657fff1273ec6d66d994  C/merged/agreed.yaml
    1f29971c72390f8211fab2865306bc5d70d184dc908f2ab80fd461fca2bb0b3c  C/merged/splits.yaml
    921f84ee674b3ab0c8a28e4d0098848a26f1107210e5d24c894595aa260889d5  C/merged/third-C-dsk2-01.yaml
    23fa140ae434d1d1cf8c7b3b9fe2b1ab9898e23ffaaa72de7ece20d93246d8ee  C/merged/third-C-gem2-04.yaml
    78c8b27ae158d676fadc31ee13717724172f443765411e9d374519ca7f3c9614  C/expected.yaml
    c20d8bfa50de167497f176a3e6163d8ca9b7022fca31c0ee1c6aedae3ebe743d  ../docs-56fda43.sha256

## Amendment
- 8ff1029742dc4ceb31e506750909be6045619357cc3392048e7c28c9d944873f  /root/graded/s3/FROZEN-AMEND-5.md

## Runner and grader
- git -C /root/graded/src rev-parse HEAD: ; status --short lines: 0
- grader_hash(): c46a9c8db0a6
- rows: d2e4ff679812d3719f80459a05393a64938ed89db858f87fb1b2f022a2d45c73  /root/graded/inputs/C/rows.yaml
- outcomes in use: 78c8b27ae158d676fadc31ee13717724172f443765411e9d374519ca7f3c9614  /root/graded/s3/C/expected.yaml

## First row start
- (appended at the end of step 4)
- first row C-gem2-12: pre-check and inject at 2026-11-30T05:29:43Z (LIVE.log); series LIVE start Mon Nov 30 05:29:42 AM UTC 2026 (progress.log); series3.sh pid 2894508, runner 2894574, cutoff.sh 2906032
