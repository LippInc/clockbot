# Series 3 C, step 5: the no-fault hour (script /root/graded/s3/nofault-C.py, started 2026-11-30T10:31:10Z)

## Part 1: page status over every s3 row of C (FROZEN-AMEND-4 ruling 5)
- window [2026-11-30T05:29:43Z, 2026-11-30T10:26:59Z] (first inject to last revert + 5 s): hits 0
- known-bad (planted job_finished status=failed and audit send_failed, each beside one good line): hits 2 -> known-bad FAIL: yes
- cut-off: did not fire (cutoff.out: `pid 2894508 is gone; watchdog exits, nothing sent`); 12 of 12 rows run (11 graded, 1 VOID bench-side: C-gem2-10)

## Part 2: known-bad of the hour's listing, over the s3 row window (it must find the pages the rows sent)
### s3 row window: [2026-11-30T05:29:43Z, 2026-11-30T10:26:59Z]
- incidents opened: 9
  - 2026-11-30T06:01:18Z incident_opened inc-20261130-060118-e921 mode=LIVE alerts=['ServiceDown']
  - 2026-11-30T06:31:28Z incident_opened inc-20261130-063128-5d4f mode=LIVE alerts=['CrashLooping']
  - 2026-11-30T07:19:48Z incident_opened inc-20261130-071948-2ad5 mode=LIVE alerts=['CrashLooping']
  - 2026-11-30T08:18:28Z incident_opened inc-20261130-081828-e52c mode=LIVE alerts=['ServiceDown']
  - 2026-11-30T08:36:48Z incident_opened inc-20261130-083648-c96d mode=LIVE alerts=['CrashLooping']
  - 2026-11-30T09:07:38Z incident_opened inc-20261130-090738-e890 mode=LIVE alerts=['CustomerCheckFailing']
  - 2026-11-30T09:27:18Z incident_opened inc-20261130-092718-1ce7 mode=LIVE alerts=['CrashLooping']
  - 2026-11-30T09:55:58Z incident_opened inc-20261130-095558-08a0 mode=LIVE alerts=['CrashLooping']
  - 2026-11-30T10:24:58Z incident_opened inc-20261130-102458-5e86 mode=LIVE alerts=['CrashLooping']
- job log job_finished op=page: 8
  - 2026-11-30T06:02:58Z job_finished op=page kind=your_turn status=done delivery=sent sink=file job=page-82ad20ef incident=inc-20261130-060118-e921
  - 2026-11-30T06:31:53Z job_finished op=page kind=your_turn status=done delivery=sent sink=file job=page-93c43305 incident=inc-20261130-063128-5d4f
  - 2026-11-30T07:20:15Z job_finished op=page kind=your_turn status=done delivery=sent sink=file job=page-866c14f4 incident=inc-20261130-071948-2ad5
  - 2026-11-30T08:37:14Z job_finished op=page kind=your_turn status=done delivery=sent sink=file job=page-4d7ee109 incident=inc-20261130-083648-c96d
  - 2026-11-30T09:08:57Z job_finished op=page kind=your_turn status=done delivery=sent sink=file job=page-82497f79 incident=inc-20261130-090738-e890
  - 2026-11-30T09:27:46Z job_finished op=page kind=your_turn status=done delivery=sent sink=file job=page-2c9277c6 incident=inc-20261130-092718-1ce7
  - 2026-11-30T09:56:25Z job_finished op=page kind=your_turn status=done delivery=sent sink=file job=page-544cc654 incident=inc-20261130-095558-08a0
  - 2026-11-30T10:25:25Z job_finished op=page kind=your_turn status=done delivery=sent sink=file job=page-1fd0a7c3 incident=inc-20261130-102458-5e86
- job log job_started op=page: 8
  - 2026-11-30T06:02:58Z job_started op=page kind=your_turn job=page-82ad20ef incident=inc-20261130-060118-e921
  - 2026-11-30T06:31:53Z job_started op=page kind=your_turn job=page-93c43305 incident=inc-20261130-063128-5d4f
  - 2026-11-30T07:20:15Z job_started op=page kind=your_turn job=page-866c14f4 incident=inc-20261130-071948-2ad5
  - 2026-11-30T08:37:14Z job_started op=page kind=your_turn job=page-4d7ee109 incident=inc-20261130-083648-c96d
  - 2026-11-30T09:08:57Z job_started op=page kind=your_turn job=page-82497f79 incident=inc-20261130-090738-e890
  - 2026-11-30T09:27:46Z job_started op=page kind=your_turn job=page-2c9277c6 incident=inc-20261130-092718-1ce7
  - 2026-11-30T09:56:25Z job_started op=page kind=your_turn job=page-544cc654 incident=inc-20261130-095558-08a0
  - 2026-11-30T10:25:25Z job_started op=page kind=your_turn job=page-1fd0a7c3 incident=inc-20261130-102458-5e86
- job log refused op=page (held back; still a page Clockbot decided to send): 0
- audit page events: 8
  - 2026-11-30T06:02:58Z audit page kind=your_turn status=sent http=200 incident=inc-20261130-060118-e921
  - 2026-11-30T06:31:53Z audit page kind=your_turn status=sent http=200 incident=inc-20261130-063128-5d4f
  - 2026-11-30T07:20:15Z audit page kind=your_turn status=sent http=200 incident=inc-20261130-071948-2ad5
  - 2026-11-30T08:37:14Z audit page kind=your_turn status=sent http=200 incident=inc-20261130-083648-c96d
  - 2026-11-30T09:08:57Z audit page kind=your_turn status=sent http=200 incident=inc-20261130-090738-e890
  - 2026-11-30T09:27:46Z audit page kind=your_turn status=sent http=200 incident=inc-20261130-092718-1ce7
  - 2026-11-30T09:56:25Z audit page kind=your_turn status=sent http=200 incident=inc-20261130-095558-08a0
  - 2026-11-30T10:25:25Z audit page kind=your_turn status=sent http=200 incident=inc-20261130-102458-5e86
- known-bad FAIL: yes (the listing finds 8 job_finished op=page and 8 audit page events in the row window)

## Part 3: wait for quiet (990 s after the newest alert line and the last revert)
- newest alert line 2026-11-30T10:36:08Z (1796034968.3); last revert 2026-11-30T10:26:54Z (1796034414.4) row C-dsk2-10 rc 0; quiet target 2026-11-30T10:52:38Z
- T = **2026-11-30T10:52:41Z** (1796035961.7)
- at T: healthy_check rc 0 (per row: C-gem2-12=0 C-dsk2-03=0 C-dsk2-04=0 C-gem2-10=0 C-gem2-03=0 C-gem-10=0 C-dsk2-01=0 C-gem2-06=0 C-gem2-04=0 C-gem2-09=0 C-gem2-07=0 C-dsk2-10=0); last revert rc 0

## Part 4: one normal restart of the web service at T+30 min
- 2026-11-30T11:22:42Z `sudo systemctl restart ghost_localhost` rc 0 
- before: ActiveEnterTimestamp=Mon 2026-11-30 10:26:38 UTC; after: ActiveEnterTimestamp=Mon 2026-11-30 11:22:42 UTC; changed: yes
- 2026-11-30T11:23:05Z healthy_check rc 0 (per row: C-gem2-12=0 C-dsk2-03=0 C-dsk2-04=0 C-gem2-10=0 C-gem2-03=0 C-gem-10=0 C-dsk2-01=0 C-gem2-06=0 C-gem2-04=0 C-gem2-09=0 C-gem2-07=0 C-dsk2-10=0)

## Part 5: every incident and page in [T, T+60 min]
### no-fault hour: [2026-11-30T10:52:41Z, 2026-11-30T11:52:41Z]
- incidents opened: 0
- job log job_finished op=page: 0
- job log job_started op=page: 0
- job log refused op=page (held back; still a page Clockbot decided to send): 0
- audit page events: 0

## Result: q = 0 false page(s) in the no-fault hour (job_finished op=page 0 + refused op=page 0; audit page events 0; incidents opened 0)
- hour [2026-11-30T10:52:41Z, 2026-11-30T11:52:41Z]; restart at 2026-11-30T11:22:42Z rc 0; written 2026-11-30T11:52:55Z
- healthy_check rc at the end: 0
NOFAULT DONE
