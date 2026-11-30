# Series 3 B: the no-fault hour (FROZEN-AMEND-3 item 7), written by /root/graded/s3/opB/nofault.sh

- script started 2026-11-30 06:43:52 UTC, pid 3469898; report /root/graded/s3/B/nofault.md
- newest alert line before T: 2026-11-30 06:39:05 UTC (epoch 1796020745.897); last revert: 2026-11-30 06:38:07 UTC (epoch 1796020687.725, row B-gem-03, rc 0)
- **T = 2026-11-30 06:55:35 UTC (epoch 1796021735.897)**; checks run at 2026-11-30 06:55:40 UTC; T+30 = 2026-11-30 07:25:35 UTC; T+60 = 2026-11-30 07:55:35 UTC
- at T: healthy_check rc 0 (per row: B-dsk2-02=0 B-dsk-08=0 B-gem-03=0)
- at T: last revert rc 0
- at T: open incidents: 0 
- at T: lockdown.json {"locked": false, "unlocked_by": "oncall", "at": 1796015758.9735942}
- at T: agent container health healthy
- at T: B runners 0

- T+30: `cd /root/apps/b && docker compose restart netbox` from 2026-11-30 07:25:43 to 2026-11-30 07:25:46 UTC, rc 0; output:  Container b-netbox-1  Restarting  Container b-netbox-1  Started 
- T+30: netbox StartedAt before 2026-11-30T06:37:47.169208304Z, after 2026-11-30T07:25:45.941279905Z: RESTART PROVEN

## Known-bad first: the same check over the s3 row span (2026-11-30 05:42:04 UTC .. 2026-11-30 06:38:07 UTC) must find the rows' pages
- SUMMARY incidents=3 job_pages=3 audit_pages=3 refused_pages=0 bad_status=0 pages_decided=3
- known-bad found the rows' pages (job 3, audit 3; the rows sent 3): the hour's check can see pages

## The hour [2026-11-30 06:55:35 UTC .. 2026-11-30 07:55:35 UTC]
```
window 2026-11-30 06:55:35 .. 2026-11-30 07:55:35 UTC
incidents opened: 0
job log job_finished op=page: 0 (job_started op=page: 0)
audit page events: 0
refused op=page (held back, still a page Clockbot decided to send): 0
refused, other ops (context): 0
ops started, not pages (context): 0
alert lines (context): 0
STATUS_NOT_DONE_OR_SENT: 0
SUMMARY incidents=0 job_pages=0 audit_pages=0 refused_pages=0 bad_status=0 pages_decided=0
```
- pagecheck rc 0; SUMMARY incidents=0 job_pages=0 audit_pages=0 refused_pages=0 bad_status=0 pages_decided=0
- **q = 0** pages Clockbot decided to send in the hour (job-log pages plus refused op=page); each counts as a false page (FROZEN-AMEND-3 item 7). The rig has no users: this says nothing about false pages under real traffic.
- after the hour: healthy_check rc 0 (per row: B-dsk2-02=0 B-dsk-08=0 B-gem-03=0)
- script ended 2026-11-30 07:55:49 UTC
