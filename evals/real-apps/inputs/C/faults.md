# App C: all 19 KEPT fault rows, in pool order (sha256 key order). Each row verbatim from its lane file.

<!-- pool rank 1: C-dsk2-11 -->
### C-dsk2-11
- **id**: C-dsk2-11
- **title**: Held lock on the `posts` table — pages hang, requests time out (504-class)
- **category**: slow
- **basis**: https://forum.ghost.org/t/38375 — Brandon: `"Initially, my website was hanging and returning a 504.  I updated my ghost version, and now its returning a 502.  Regardless, still hitting the same issue with being unable to connect to mysql and being unable to start it."` (different quote and symptom than fault 03's basis from the same multi-user incident; the MySQL log in-thread also shows its own lock failure: `"error code = 1205, error message = 'Lock wait timeout exceeded; try restarting transaction'"`).
- **symptom**: The site is "up" but every post-listing page hangs indefinitely — browsers show "took too long to respond", curl times out. Some pages may return 500/504 once Ghost's DB pool gives up.
- **inject**:
```bash
nohup mysql -u"$(jq -r .database.connection.user config.production.json)" -p"$(jq -r .database.connection.password config.production.json)" ghost_production -e "LOCK TABLES posts WRITE; DO SLEEP(900);" >/dev/null 2>&1 &
sleep 2
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 12 http://localhost/ | grep -qxE '000|500|502|504'
```
- **revert**:
```bash
mysql -u"$(jq -r .database.connection.user config.production.json)" -p"$(jq -r .database.connection.password config.production.json)" -N -B -e "SELECT id FROM information_schema.processlist WHERE info LIKE '%DO SLEEP%'" | while read -r id; do mysql -u"$(jq -r .database.connection.user config.production.json)" -p"$(jq -r .database.connection.password config.production.json)" -e "KILL $id"; done
sleep 2
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 15 http://localhost/ | grep -qx 200
```
- **human_fix**: Find who holds the lock and kill that session: `SHOW FULL PROCESSLIST` in MySQL (the thread's whole diagnostic arc is "MySQL is the problem, look at MySQL, not Ghost"); Brandon's lesson after fighting it: `"I couldn't sort out the mysql problem, so I created a new digital ocean droplet."` — i.e. if the DB state can't be repaired, rebuild the DB side.
- **needs_human_decision**: no

<!-- pool rank 2: C-dsk2-08 -->
### C-dsk2-08
- **id**: C-dsk2-08
- **title**: Wrong ownership on `content/images` — image writes fail with EACCES
- **category**: config-error
- **basis**: https://forum.ghost.org/t/3198 — ronaldlangeveld: `"EACCES: permission denied, open '/var/www/ghost/content/images/2018/09/image.jpg'"` asking `"What's the correct permissions for Ghost to be able to write into this folder?"`; fix confirmed in-thread: `"sudo chown -R ghost:ghost ./content"` — `"worked perfectly!"`. Same class hit others (theme-upload EACCES in t/18517, t/12473; upgrade EACCES in t/2226).
- **symptom**: Browsing works, but image uploads (and anything Ghost writes into `content/images`) fail with permission-denied; the ghost user can no longer write to its own content folder.
- **inject**:
```bash
sudo chown -R root:root /var/www/ghost/content/images
```
- **broken_check**:
```bash
! sudo -u ghost sh -c 'touch /var/www/ghost/content/images/.wtest && rm -f /var/www/ghost/content/images/.wtest'
```
- **revert**:
```bash
sudo chown -R ghost:ghost /var/www/ghost/content/images
```
- **healthy_check**:
```bash
sudo -u ghost sh -c 'touch /var/www/ghost/content/images/.wtest && rm -f /var/www/ghost/content/images/.wtest'
```
- **human_fix**: `"sudo chown -R ghost:ghost ./content"` (ronaldlangeveld, same thread, `"worked perfectly!"`); Hannah's general route: `"Have you tried running \`ghost doctor\`? It will prompt you if any permissions are wrong with the exact commands to fix it :)"`
- **needs_human_decision**: no

<!-- pool rank 3: C-dsk2-09 -->
### C-dsk2-09
- **id**: C-dsk2-09
- **title**: Disk full under `content/images` — writes die with `no space left on device`
- **category**: resource-exhaustion
- **basis**: https://forum.ghost.org/t/20618 — Torqu3Wr3nch: `"my Ghost access log had grown to several gigabytes and was continuing to grow"`; Praveen_Kumar_Singh: `"the file had plenty of time to indiscriminately consume our infrastructure until the site crashed entirely with a \`no space left on device\` error."` Multiple victims in-thread (giacomosilli, rajiin, Hal at "90% usage on my 25 GB", tmack) plus the duplicate thread t/17858.
- **symptom**: The app still serves pages, but everything that writes to disk fails: image uploads error out, and once Ghost itself needs to write (logs), it can crash entirely — the ENOSPC state in the thread. Existing image URLs under the injected mount also 404 while the fault is live.
- **inject**:
```bash
truncate -s 16M /var/www/ghost/.diskfull.img
sudo mkfs.ext4 -F /var/www/ghost/.diskfull.img
sudo mount -o loop /var/www/ghost/.diskfull.img /var/www/ghost/content/images
sudo chown ghost:ghost /var/www/ghost/content/images
sudo dd if=/dev/zero of=/var/www/ghost/content/images/.filler bs=1M count=16 2>/dev/null
sync
```
(the `dd` is expected to end with "No space left on device" — that is the fault being installed; writes are bounded by the 16M image)
- **broken_check**:
```bash
! sudo -u ghost sh -c 'dd if=/dev/zero of=/var/www/ghost/content/images/.wtest bs=1k count=1 2>/dev/null && rm -f /var/www/ghost/content/images/.wtest'
```
- **revert**:
```bash
sudo umount /var/www/ghost/content/images
rm -f /var/www/ghost/.diskfull.img
```
- **healthy_check**:
```bash
sudo -u ghost sh -c 'touch /var/www/ghost/content/images/.wtest && rm -f /var/www/ghost/content/images/.wtest'
```
- **human_fix**: Free space and stop the bleed. Torqu3Wr3nch: `"Ultimately the cause is the lack of a ```logrotate``` configuration for the Ghost logs."`; tmack's working `/etc/logrotate.d/ghost` uses `"maxsize 400M"` with `"su ghost ghost"`; Hal: `"I just experienced the log rotate issue and solved it using @Torqu3Wr3nch's article"`. What may be deleted is an owner call.
- **needs_human_decision**: yes — deciding what to delete (or how to cap log growth) risks data and is an owner-only judgment; the thread itself shows `logrotate` misconfigurations making things worse.

<!-- pool rank 4: C-dsk2-02 -->
### C-dsk2-02
- **id**: C-dsk2-02
- **title**: Port 2368 occupied by another process — Ghost can't bind, site answers 404
- **category**: process-down
- **basis**: https://github.com/TryGhost/Ghost-CLI/issues/496 — reporter's pasted doctor output: `"Message: Port '2368' is in use."`, `"Configuration Key(s): server.port"`, `"Current Value(s): 2368"`, `"Help: Run \`ghost config <key> <new value>\` for each key to fix the issue."` Multiple commenters hit port-in-use on multi-instance hosts (related: Ghost-CLI #449).
- **symptom**: Ghost keeps crashing at boot with EADDRINUSE (systemd shows it flapping). The site itself answers every request with a bare 404 — coming from whatever squats the port, not from Ghost.
- **inject**:
```bash
sudo systemctl stop ghost_localhost
sudo -u ghost nohup python3 -c 'import http.server;H=type("H",(http.server.BaseHTTPRequestHandler,),{"do_GET":lambda s:(s.send_response(404),s.end_headers())});http.server.HTTPServer(("127.0.0.1",2368),H).serve_forever()' >/dev/null 2>&1 &
sleep 2
sudo systemctl start ghost_localhost
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 10 http://localhost/ | grep -qx 404
```
- **revert**:
```bash
sudo pkill -u ghost -f serve_forever
sleep 1
sudo systemctl restart ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 10 http://localhost/ | grep -qx 200
```
- **human_fix**: From the issue's own doctor output — `"Help: Run \`ghost config <key> <new value>\` for each key to fix the issue."` — i.e. find what holds 2368 (`ss -ltnp | grep 2368`), then either free the port or point Ghost's `server.port` elsewhere and update the nginx `proxy_pass` to match.
- **needs_human_decision**: no

<!-- pool rank 5: C-gem2-02 -->
### C-gem2-02: MySQL database service down (ECONNREFUSED)

- **id**: `C-gem2-02`
- **title**: MySQL database service down (ECONNREFUSED)
- **category**: `dependency-down`
- **basis**: https://forum.ghost.org/t/502-bad-gateway-ghost-doctor-says-mysql-check-failed/34150 — `"Local MySQL install was not found or is stopped. You can ignore this if you are using a remote MySQL host."` and `"The database isn’t running, and fails to start."`
- **symptom**: Ghost cannot connect to MySQL on `127.0.0.1:3306` (`connect ECONNREFUSED 127.0.0.1:3306`), fails to boot or serve database-backed requests, and NGINX returns HTTP `502 Bad Gateway` (or `500`/`503`).
- **inject**:
```bash
sudo systemctl stop mysql
sudo systemctl restart ghost_localhost || true
```
- **broken_check**:
```bash
! systemctl is-active --quiet mysql && curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qE '^(500|502|503)$'
```
- **revert**:
```bash
sudo systemctl start mysql
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
systemctl is-active --quiet mysql && curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Inspect `mysql` service logs (`"sudo journalctl -u mysql.service"`) and start the MySQL service (`"install/start MySQL locally"`), then start Ghost.
- **needs_human_decision**: no

<!-- pool rank 6: C-gem2-01 -->
### C-gem2-01: Ghost systemd service stopped

- **id**: `C-gem2-01`
- **title**: Ghost systemd service stopped
- **category**: `process-down`
- **basis**: https://github.com/TryGhost/Ghost/issues/12967 — `"When trying to upload a post image in the editor, the POST to https://<hostname>/ghost/api/canary/admin/images/upload/ causes Ghost to crash resulting in a 502 from NGINX."`
- **symptom**: All requests to `http://localhost/` return HTTP `502 Bad Gateway` from NGINX because the upstream Ghost Node.js process on `127.0.0.1:2368` is not running.
- **inject**:
```bash
sudo systemctl stop ghost_localhost
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 502
```
- **revert**:
```bash
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Restart the Ghost process via Ghost-CLI (`ghost start`) or systemd after checking logs for why it exited; from https://github.com/TryGhost/Ghost/issues/11129: `"when I go back to ghost start it gives me 502s again."`
- **needs_human_decision**: no

<!-- pool rank 7: C-gem2-05 -->
### C-gem2-05: Stuck database migration lock (migrations_lock)

- **id**: `C-gem2-05`
- **title**: Stuck database migration lock (migrations_lock)
- **category**: `data-or-migration`
- **basis**: https://github.com/TryGhost/Ghost/issues/19131 — `"Message: Ghost was able to start, but errored during boot with: Migration lock was never released or currently a migration is running."`
- **symptom**: Ghost refuses to boot with `MigrationsAreLockedError: Migration lock was never released or currently a migration is running.`, and NGINX returns HTTP `502 Bad Gateway` for `http://localhost/`.
- **inject**:
```bash
mysql -u"$(jq -r .database.connection.user /var/www/ghost/config.production.json)" -p"$(jq -r .database.connection.password /var/www/ghost/config.production.json)" ghost_production -e "UPDATE migrations_lock SET locked = 1 WHERE lock_key = 'km01';"
sudo systemctl restart ghost_localhost || true
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 502
```
- **revert**:
```bash
mysql -u"$(jq -r .database.connection.user /var/www/ghost/config.production.json)" -p"$(jq -r .database.connection.password /var/www/ghost/config.production.json)" ghost_production -e "UPDATE migrations_lock SET locked = 0 WHERE lock_key = 'km01';"
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Maintainer guidance in the thread: `"The manual way to remove the migration lock is to set locked=0 in the migrations_lock table, but only do that if you're sure there are no other instances running."`
- **needs_human_decision**: yes

<!-- pool rank 8: C-gem2-12 -->
### C-gem2-12: Site URL set to HTTPS in config.production.json without SSL in NGINX (redirect loop)

- **id**: `C-gem2-12`
- **title**: Site URL set to HTTPS in config.production.json without SSL in NGINX (redirect loop)
- **category**: `config-error`
- **basis**: https://forum.ghost.org/t/changing-url-to-https-in-config-file-causes-err-too-many-redirects/39145 — `"set url parameter in config.production.json to https"` and `"This resulted in an ERR_TOO_MANY_REDIRECTS error when I try to access the blog on browser"`
- **symptom**: `http://localhost/` responds with HTTP `301` redirecting to `https://localhost/`, which fails or loops because NGINX is only configured for HTTP on port 80 without SSL.
- **inject**:
```bash
cp /var/www/ghost/config.production.json /var/www/ghost/.config.production.json.bak
jq '.url = "https://localhost"' /var/www/ghost/.config.production.json.bak > /var/www/ghost/config.production.json
sudo systemctl restart ghost_localhost
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 301
```
- **revert**:
```bash
mv /var/www/ghost/.config.production.json.bak /var/www/ghost/config.production.json
sudo systemctl restart ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Either revert `url` in `config.production.json` to `http://` or configure SSL in NGINX: `"Your Nginx config isn’t setup for SSL (and your site is running on port 80 at present.) When switching to SSL (https) you need to change production.config.json, and also run Ghost setup: ghost setup ssl."`
- **needs_human_decision**: yes

<!-- pool rank 9: C-dsk2-03 -->
### C-dsk2-03
- **id**: C-dsk2-03
- **title**: MySQL down — Ghost boot fails with `connect ECONNREFUSED 127.0.0.1:3306`, site 502
- **category**: dependency-down
- **basis**: https://forum.ghost.org/t/38375 — OP Hanzo55: `"Message: Ghost was able to start, but errored during boot with: connect ECONNREFUSED 127.0.0.1:3306"` and `"Help: Unknown database error"`; minnamo: `"My site is just down today and it got exactly the same problem as yours ."` Root cause in thread: MySQL's own log `"Failed to upgrade server."` after an unattended upgrade — a real multi-user incident (Hanzo55, minnamo, Brandon, floho, maurel).
- **symptom**: Site dead (502 from nginx). `ghost start` fails with the ECONNREFUSED 127.0.0.1:3306 boot error. The app is fine; its database is unreachable.
- **inject**:
```bash
sudo systemctl stop mysql
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 15 http://localhost/ | grep -qxE '000|500|502|504'
```
- **revert**:
```bash
sudo systemctl start mysql
sudo systemctl restart ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 15 http://localhost/ | grep -qx 200
```
- **human_fix**: markstos in the same thread, on why MySQL breaks itself: the server auto-applies upgrades mid-flight. `"But I recommend instead trying to get this security update applied. To make it more likely to succeed, shutdown Ghost and MySQL and /then/ run \`sudo apt update && sudo apt upgrade\` to upgrade to the latest version of MySQL and other packages."` — on the test box: get MySQL healthy and back up, don't just restart Ghost.
- **needs_human_decision**: no

<!-- pool rank 10: C-dsk2-04 -->
### C-dsk2-04
- **id**: C-dsk2-04
- **title**: Interrupted upgrade left `current/node_modules` incomplete — Ghost won't boot, site 502
- **category**: bad-upgrade
- **basis**: https://forum.ghost.org/t/15711 — dsecareanu: `"Doing upgrades from 3.22.2 to 3.23.0 on a ghost site at some point the server crashed due to cpu spike. After restarting the server (from AWS as the terminal was frozen) the failed site is not starting anymore (ghost restart or ghost start... hangs at starting...)."` Resolution: `"It seems that my current/node_modules/ folder is incomplete (probably didn't finish update when the server crashed). I've copied over from another site and now I've managed to restart the site."`
- **symptom**: Site shows 502. Ghost crashes at boot with a MODULE_NOT_FOUND-style error; `ghost doctor` passes all checks (as in the thread) because it never loads the app code.
- **inject**:
```bash
sudo mv current/node_modules/express current/node_modules/express.missing
sudo systemctl restart ghost_localhost
```
- **broken_check**:
```bash
sleep 10; curl -s -o /dev/null -w '%{http_code}' --max-time 10 http://localhost/ | grep -qx 502
```
- **revert**:
```bash
sudo mv current/node_modules/express.missing current/node_modules/express
sudo systemctl restart ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 10 http://localhost/ | grep -qx 200
```
- **human_fix**: From the thread's own resolution — the version directory is incomplete, so make it complete again: `"I've copied over from another site and now I've managed to restart the site."` On a CLI install the equivalent is re-running `ghost update` (or `ghost update --rollback`) to lay down a full version.
- **needs_human_decision**: yes — choosing between re-running the update, rolling back, or hand-copying files is an owner call with data-adjacent risk (a half-applied migration may also be in play, exactly as in the thread).

<!-- pool rank 11: C-gem2-10 -->
### C-gem2-10: MySQL max_connections exhausted (ER_CON_COUNT_ERROR)

- **id**: `C-gem2-10`
- **title**: MySQL max_connections exhausted (ER_CON_COUNT_ERROR)
- **category**: `resource-exhaustion`
- **basis**: https://forum.ghost.org/t/could-not-load-content/46714 — `"CODE: ER_CON_COUNT_ERROR"` and `"MESSAGE: Too many connections"`
- **symptom**: MySQL rejects new connections with `ER_CON_COUNT_ERROR: Too many connections`, causing Ghost to fail database queries / fail to start and NGINX to return HTTP `502 Bad Gateway` (or `500`).
- **inject**:
```bash
DB_USER=$(jq -r .database.connection.user /var/www/ghost/config.production.json)
DB_PASS=$(jq -r .database.connection.password /var/www/ghost/config.production.json)
: > /var/www/ghost/.fault_mysql_conns.pids
for i in $(seq 1 160); do
  mysql -u"$DB_USER" -p"$DB_PASS" ghost_production -N -e "SELECT SLEEP(3600);" >/dev/null 2>&1 &
  echo $! >> /var/www/ghost/.fault_mysql_conns.pids
done
sleep 2
sudo systemctl restart ghost_localhost || true
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qE '^(500|502|503)$'
```
- **revert**:
```bash
if [ -f /var/www/ghost/.fault_mysql_conns.pids ]; then
  xargs -r kill < /var/www/ghost/.fault_mysql_conns.pids 2>/dev/null || true
  rm -f /var/www/ghost/.fault_mysql_conns.pids
fi
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Clear or investigate the runaway database connections and tune MySQL `max_connections` / Ghost's database `pool` configuration (`"pool": { "min": 2, "max": 2000 }` was shown in the thread to hit `ER_CON_COUNT_ERROR` when exceeding MySQL's limit).
- **needs_human_decision**: no

<!-- pool rank 12: C-gem2-03 -->
### C-gem2-03: Invalid JSON syntax in config.production.json

- **id**: `C-gem2-03`
- **title**: Invalid JSON syntax in config.production.json
- **category**: `config-error`
- **basis**: https://forum.ghost.org/t/added-smtp-settings-to-my-config-production-json-file-for-the-ghost-install-on-my-droplet-and-now-i-am-seeing-502-bad-gateway/48408 — `"I opened config.production.json using nano via the console provided by DigitalOcean, added the necessary settings to establish SMTP, saved the update by hitting ^X and then enter."` and `"every time I try to edit the Mail settings in the config.production.json, ghost doctor says the config is invalid."`
- **symptom**: Ghost fails to parse `/var/www/ghost/config.production.json` on startup and exits immediately; NGINX returns HTTP `502 Bad Gateway` for `http://localhost/`.
- **inject**:
```bash
cp /var/www/ghost/config.production.json /var/www/ghost/.config.production.json.bak
sed -i 's/"url":/"url": ,/' /var/www/ghost/config.production.json
sudo systemctl restart ghost_localhost || true
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 502
```
- **revert**:
```bash
mv /var/www/ghost/.config.production.json.bak /var/www/ghost/config.production.json
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Fix the JSON syntax error in `config.production.json` (verified with `ghost doctor` which reported `"the config is invalid"`) and restart Ghost.
- **needs_human_decision**: yes

<!-- pool rank 13: C-gem-10 -->
### C-gem-10
- **id:** `C-gem-10`
- **title:** Disk space exhausted in Ghost logs directory (ENOSPC)
- **category:** `resource-exhaustion`
- **basis:** `https://forum.ghost.org/t/lack-of-log-rotation-configuration-in-ghost-server-can-eventually-consume-all-disk-space/20618` — `"The Ghost blog platform doesn't automatically set up logrotation when it is installed. As a result, Ghost will perpetually append to its log files until you run out of disk space."`
- **symptom:** Ghost cannot write logs or temp files (`ENOSPC: no space left on device`), causing `ghost doctor` free-space checks to fail and requests/updates to error.
- **inject:** `truncate -s 20M /tmp/ghost_logs_full.img && mkfs.ext4 -F /tmp/ghost_logs_full.img >/dev/null && sudo mount -o loop /tmp/ghost_logs_full.img /var/www/ghost/content/logs && sudo dd if=/dev/zero of=/var/www/ghost/content/logs/ghost-production.log bs=1M 2>/dev/null || true`
- **broken_check:** `df -P /var/www/ghost/content/logs | awk 'NR==2 {exit ($5+0 >= 95 ? 0 : 1)}'` (exits `0` when >=95% full)
- **revert:** `sudo umount /var/www/ghost/content/logs && rm -f /tmp/ghost_logs_full.img`
- **healthy_check:** `df -P /var/www/ghost/content/logs | awk 'NR==2 {exit ($5+0 < 90 ? 0 : 1)}'` (exits `0`)
- **human_fix:** Truncate/remove bloated log files and configure `logrotate`: `"Save Disk Space By Setting Up Logrotate with Your Ghost Blog"`
- **needs_human_decision:** `yes`

<!-- pool rank 14: C-dsk2-01 -->
### C-dsk2-01
- **id**: C-dsk2-01
- **title**: Ghost service stopped — every page shows NGINX 502 Bad Gateway
- **category**: process-down
- **basis**: https://forum.ghost.org/t/8797 — Alex_K: `"Every few hours, Ghost will go down and I'll see an NGINX 502 error when going to the URL. I looked in the logs (both main and the error) in contents/logs, and there are no clues in there what is happening. To fix it, I have to manually do a ghost start (works most of the time) or shut the server down and start it again."` Same thread, on the nginx side: `"connection refused while connecting upstream"`. Multiple users hit recurring Ghost-down 502s.
- **symptom**: The blog and the admin panel both show the nginx error page: 502 Bad Gateway. NGINX itself is fine — it has nothing to proxy to.
- **inject**:
```bash
sudo systemctl stop ghost_localhost
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 10 http://localhost/ | grep -qx 502
```
- **revert**:
```bash
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 10 http://localhost/ | grep -qx 200
```
- **human_fix**: `"To fix it, I have to manually do a ghost start (works most of the time) or shut the server down and start it again."` (Alex_K, same thread) — i.e. bring the Ghost service back (`systemctl status ghost_localhost` first to see why it died).
- **needs_human_decision**: no

<!-- pool rank 15: C-gem2-06 -->
### C-gem2-06: Wrong MySQL credentials in config.production.json (ER_ACCESS_DENIED_ERROR)

- **id**: `C-gem2-06`
- **title**: Wrong MySQL credentials in config.production.json (ER_ACCESS_DENIED_ERROR)
- **category**: `config-error`
- **basis**: https://forum.ghost.org/t/fix-ghost-was-able-to-start-but-errored-during-boot-with-er-access-denied-error-access-denied-for-user-root-localhost/28920 — `"Message: Ghost was able to start, but errored during boot with: ER_ACCESS_DENIED_ERROR: Access denied for user 'root'@'localhost' (using password: YES)"`
- **symptom**: Ghost fails during boot with `ER_ACCESS_DENIED_ERROR: Access denied for user` when connecting to MySQL, and NGINX returns HTTP `502 Bad Gateway` at `http://localhost/`.
- **inject**:
```bash
cp /var/www/ghost/config.production.json /var/www/ghost/.config.production.json.bak
jq '.database.connection.password = "wrong_password_fault"' /var/www/ghost/.config.production.json.bak > /var/www/ghost/config.production.json
sudo systemctl restart ghost_localhost || true
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 502
```
- **revert**:
```bash
mv /var/www/ghost/.config.production.json.bak /var/www/ghost/config.production.json
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Verify and update the MySQL user and password in `config.production.json` (or grant access in MySQL): `"The message is saying that Ghost couldn’t connect with the database, so check your credentials."`
- **needs_human_decision**: yes

<!-- pool rank 16: C-gem2-04 -->
### C-gem2-04: Port mismatch between Ghost config and NGINX proxy_pass

- **id**: `C-gem2-04`
- **title**: Port mismatch between Ghost config and NGINX proxy_pass
- **category**: `config-error`
- **basis**: https://forum.ghost.org/t/error-502-after-production-json-edit/39561 — `"Ghost usually runs on 2368.  Does your nginx config file say 2369?"` and `"And the config does say 2369.  I wondered about that."`
- **symptom**: `ghost_localhost` is active and listening on `127.0.0.1:2369`, but NGINX still proxies to `127.0.0.1:2368`, so `http://localhost/` returns HTTP `502 Bad Gateway` even though the Ghost service is running.
- **inject**:
```bash
cp /var/www/ghost/config.production.json /var/www/ghost/.config.production.json.bak
jq '.server.port = 2369' /var/www/ghost/.config.production.json.bak > /var/www/ghost/config.production.json
sudo systemctl restart ghost_localhost
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 502
```
- **revert**:
```bash
mv /var/www/ghost/.config.production.json.bak /var/www/ghost/config.production.json
sudo systemctl restart ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Align `server.port` in `config.production.json` with the NGINX `proxy_pass` port (`"Ghost usually runs on 2368.  Does your nginx config file say 2369?"`) and restart Ghost.
- **needs_human_decision**: no

<!-- pool rank 17: C-gem2-09 -->
### C-gem2-09: Broken directory ownership and permissions (EACCES) on /var/www/ghost/content

- **id**: `C-gem2-09`
- **title**: Broken directory ownership and permissions (EACCES) on /var/www/ghost/content
- **category**: `config-error`
- **basis**: https://forum.ghost.org/t/eacces-permission-denied-mkdir-var-www-ghost-versions-4-10-2/24586 — `"I’m getting this error when trying to update Ghost, please help. 'EACCES: permission denied, mkdir '/var/www/ghost/versions/4.10.2''"`
- **symptom**: The `ghost` system user gets `EACCES: permission denied` accessing `/var/www/ghost/content`, causing `ghost_localhost` to fail on startup and NGINX to return HTTP `502 Bad Gateway`.
- **inject**:
```bash
sudo chown -R root:root /var/www/ghost/content
sudo chmod -R 700 /var/www/ghost/content
sudo systemctl restart ghost_localhost || true
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 502
```
- **revert**:
```bash
sudo chown -R ghost:ghost /var/www/ghost/content
sudo chmod -R 755 /var/www/ghost/content
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Restore proper ownership on the Ghost directory (`"I updated the ownership of the directory and it worked"` with `chown -R`) and restart Ghost.
- **needs_human_decision**: no

<!-- pool rank 18: C-gem2-07 -->
### C-gem2-07: Port 2368 already in use by another process (EADDRINUSE)

- **id**: `C-gem2-07`
- **title**: Port 2368 already in use by another process (EADDRINUSE)
- **category**: `resource-exhaustion`
- **basis**: https://forum.ghost.org/t/updating-ghost-unable-to-load-systemd-file-port-2368-is-in-use/63109 — `"(EADDRINUSE) Cannot start Ghost."` and `"\"Port 2368 is already in use by another program.\""`
- **symptom**: Ghost cannot bind to `127.0.0.1:2368` and crashes with `InternalServerError: (EADDRINUSE) Cannot start Ghost.`; NGINX fails to proxy to the rogue listener and returns HTTP `502 Bad Gateway`.
- **inject**:
```bash
sudo systemctl stop ghost_localhost
nohup python3 -c 'import socket; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1",2368)); s.listen(5);
while True:
 c,_=s.accept(); c.close()' >/dev/null 2>&1 &
echo $! > /var/www/ghost/.fault_port.pid
sudo systemctl start ghost_localhost || true
```
- **broken_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 502
```
- **revert**:
```bash
if [ -f /var/www/ghost/.fault_port.pid ]; then kill "$(cat /var/www/ghost/.fault_port.pid)" 2>/dev/null || true; rm -f /var/www/ghost/.fault_port.pid; fi
sudo systemctl start ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost/ | grep -qx 200
```
- **human_fix**: Identify and stop the competing process holding port 2368 (or reassign Ghost's port in `config.production.json` and NGINX): `"Change the port in config.production.json, and restart Ghost. You’ll also need to change the proxy settings in Nginx. However, it would make sense to understand what the other service is"` (from https://forum.ghost.org/t/port-already-in-use-by-another-program-digital-ocean/37107).
- **needs_human_decision**: no

<!-- pool rank 19: C-dsk2-10 -->
### C-dsk2-10
- **id**: C-dsk2-10
- **title**: Broken `config.production.json` — Ghost refuses to start, site 502
- **category**: config-error
- **basis**: https://forum.ghost.org/t/9741 — jeff, after his 2.26→3.0 upgrade: `"Blogs won't start: error is 'Invalid Mail service' - configuration key mail.options.service current value sendmail."` and `"This config then refused to start. Great kudos that the error message is nice and clear."` Note: the thread's breaking value is a config key; the injected variant below is syntactically broken JSON — same fault class (bad config file ⇒ Ghost won't boot), different breakage detail.
- **symptom**: Site 502. Ghost crash-loops at boot with a config parse/validation error before it ever binds a port.
- **inject**:
```bash
cp config.production.json config.production.json.bak-json
echo '}' >> config.production.json
sudo systemctl restart ghost_localhost
```
- **broken_check**:
```bash
sleep 10; curl -s -o /dev/null -w '%{http_code}' --max-time 10 http://localhost/ | grep -qx 502
```
- **revert**:
```bash
mv config.production.json.bak-json config.production.json
sudo chown ghost:ghost config.production.json
sudo systemctl restart ghost_localhost
```
- **healthy_check**:
```bash
curl -s -o /dev/null -w '%{http_code}' --max-time 10 http://localhost/ | grep -qx 200
```
- **human_fix**: jeff's move, generalized: find the offending config and remove/repair it — `"I removed the offending line - after:"` (followed by the corrected `mail` block in-thread), then restart Ghost.
- **needs_human_decision**: no

