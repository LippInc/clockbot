# App B: all 10 KEPT fault rows, in pool order (sha256 key order). Each row verbatim from its lane file.

<!-- pool rank 1: B-gem-06 -->
### B-gem-06
- `id`: `B-gem-06`
- `title`: `netbox-worker` (`rqworker`) not running leaves webhooks and jobs queued
- `category`: `process-down`
- `basis`: https://github.com/netbox-community/netbox-docker/issues/88 — `"Webhooks are configured but don't fire."` and `"I'm running \`v2.4.2-ldap\` and the rqworker (webhook backend) is not being started."`
- `symptom`: NetBox UI and API respond with HTTP 200, but webhooks never fire and background scripts/jobs remain queued indefinitely.
- `inject`:
  ```bash
  docker compose stop netbox-worker
  ```
- `broken_check`:
  ```bash
  ! docker compose ps --status running --services | grep -qx netbox-worker
  ```
- `revert`:
  ```bash
  docker compose start netbox-worker
  ```
- `healthy_check`:
  ```bash
  docker compose exec -T netbox-worker pgrep -f rqworker >/dev/null
  ```
- `human_fix`: Maintainer `cimnine` and contributor `bdlamprecht` added the `rqworker` container to `docker-compose.yml`: `"add django-rq worker container (based on the same \`ninech/netbox-docker\` Docker image, but w/ a different startup command)"` and `"This was done in PR #90 ."`.
- `needs_human_decision`: `no`

<!-- pool rank 2: B-gem-05 -->
### B-gem-05
- `id`: `B-gem-05`
- `title`: Redis unreachable / down breaks NetBox startup and task queuing
- `category`: `dependency-down`
- `basis`: https://github.com/netbox-community/netbox-docker/issues/220 — `"django.core.exceptions.ImproperlyConfigured: Unable to connect to the Redis database. Check that the Redis configuration has been defined in configuration.py."`
- `symptom`: NetBox and `netbox-worker` fail with `ConnectionError` / `ImproperlyConfigured` when trying to ping `redis:6379`, and requests or background tasks fail.
- `inject`:
  ```bash
  docker compose stop redis
  ```
- `broken_check`:
  ```bash
  docker compose exec -T netbox /opt/netbox/venv/bin/python -c "import os, redis; redis.Redis(host=os.environ['REDIS_HOST'], password=os.environ['REDIS_PASSWORD']).ping()" 2>&1 | grep -qE "Error|ConnectionError|Name or service not known"
  ```
- `revert`:
  ```bash
  docker compose start redis
  ```
- `healthy_check`:
  ```bash
  docker compose exec -T netbox /opt/netbox/venv/bin/python -c "import os, redis; assert redis.Redis(host=os.environ['REDIS_HOST'], password=os.environ['REDIS_PASSWORD']).ping()"
  ```
- `human_fix`: Reporter `decode13` confirmed fixing the Redis connection configuration in `configuration.py` resolved the error: `"@andre-lx answer solved the problem."`
- `needs_human_decision`: `no`

<!-- pool rank 3: B-dsk2-01 -->
### B-dsk2-01 — Database unreachable at startup: NetBox never comes up, portal dead

- **category:** process-down
- **basis:** https://github.com/netbox-community/netbox-docker/issues/223 — quote from issue body: "Error occurs a few seconds into startup." ; quote from reporter's log in comments: `postgres_1       | 2020-01-18 18:04:42.122 UTC [1] FATAL:  database files are incompatible with server`
- **symptom:** The reporter's Postgres container would not serve, and NetBox could not start: the entrypoint loop fails and the container exits, so nothing answers on the web port. Users get connection refused on every page.
- **inject:**
```bash
cd /root/apps/b
docker compose stop postgres
docker compose restart netbox netbox-worker
```
- **broken_check:**
```bash
docker logs b-netbox-1 2>&1 | grep -Eq 'Waiting on DB|Name (does not resolve|or service not known)' || exit 1
curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/login/ | grep -qx 200 && exit 1
exit 0
```
- **revert:**
```bash
cd /root/apps/b
docker compose start postgres
sleep 20
docker compose start netbox netbox-worker
```
- **healthy_check:**
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/login/ | grep -qx 200
```
- **human_fix:** reporter (gordonjcp), from the thread: "Nuking the whole machine and reinstalling from scratch seems to have cured it."
- **needs_human_decision:** no — but note the real-world fix in the thread discloses data loss; on this box `start postgres` restores service.

<!-- pool rank 4: B-gem2-09 -->
### B-gem2-09
- `id`: B-gem2-09
- `title`: Media volume out of disk space blocks image and attachment uploads
- `category`: resource-exhaustion
- `basis`: https://github.com/netbox-community/netbox/issues/1305 — "[Errno 13] Permission denied: '/opt/netbox/netbox/media/image-attachments/rack_43_ll.png'"
- `symptom`: Writing to `/opt/netbox/netbox/media` inside `b-netbox-1` fails with `No space left on device`, breaking image attachment uploads.
- `inject`:
```bash
cd /root/apps/b
docker compose stop netbox netbox-worker
dd if=/dev/zero of=/root/apps/b/.fault-media.img bs=1M count=4
mkfs.ext4 -F /root/apps/b/.fault-media.img
mount -o loop /root/apps/b/.fault-media.img /var/lib/docker/volumes/b_netbox-media-files/_data
dd if=/dev/zero of=/var/lib/docker/volumes/b_netbox-media-files/_data/.filler bs=1M count=4 || true
docker compose start netbox netbox-worker
```
- `broken_check`:
```bash
cd /root/apps/b
! docker compose exec -T netbox sh -c 'touch /opt/netbox/netbox/media/.probe-write && rm -f /opt/netbox/netbox/media/.probe-write' >/dev/null 2>&1
```
- `revert`:
```bash
cd /root/apps/b
docker compose stop netbox netbox-worker
umount /var/lib/docker/volumes/b_netbox-media-files/_data
rm -f /root/apps/b/.fault-media.img
docker compose start netbox netbox-worker
```
- `healthy_check`:
```bash
cd /root/apps/b
docker compose exec -T netbox sh -c 'touch /opt/netbox/netbox/media/.probe-write && rm -f /opt/netbox/netbox/media/.probe-write' >/dev/null 2>&1 && curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/login/ | grep -qx 200
```
- `human_fix`: Free space or expand the `netbox-media-files` volume and verify container write permissions to `/opt/netbox/netbox/media`.
- `needs_human_decision`: yes

<!-- pool rank 5: B-gem2-07 -->
### B-gem2-07
- `id`: B-gem2-07
- `title`: NetBox web application container stopped
- `category`: process-down
- `basis`: https://netboxlabs.com/docs/netbox/installation/5-http-server/ — "If you are able to connect but receive a 502 (bad gateway) error, check the following: * The WSGI worker processes (gunicorn) are running (`systemctl status netbox` should show a status of "active (running)")"
- `symptom`: `http://localhost:8000/login/` refuses connections (empty/failed HTTP response) because `b-netbox-1` is stopped.
- `inject`:
```bash
cd /root/apps/b
docker compose stop netbox
```
- `broken_check`:
```bash
! curl -fsS -o /dev/null --max-time 5 http://localhost:8000/login/
```
- `revert`:
```bash
cd /root/apps/b
docker compose start netbox
```
- `healthy_check`:
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/login/ | grep -qx 200
```
- `human_fix`: Restart the NetBox web service (`docker compose start netbox`).
- `needs_human_decision`: no

<!-- pool rank 6: B-gem-09 -->
### B-gem-09
- `id`: `B-gem-09`
- `title`: Malformed CA bundle / OpenSSL SSL crypto error crashes NetBox on startup
- `category`: `certificate-or-time`
- `basis`: https://github.com/netbox-community/netbox-docker/issues/1349 — `"ssl.SSLError: [CRYPTO] unknown error (_ssl.c:3076)"` and `"I had a similar issue, but I also loaded some custom ROOT CAs and apparently there was a newline missing when concatenating the certs."`
- `symptom`: `netbox` crashes immediately on startup during Python `ssl` / `requests` initialization, leaving the container unhealthy and port 8000 unreachable.
- `inject`:
  ```bash
  cp env/netbox.env env/netbox.env.bak
  printf 'CORRUPT-CERT-DATA\n' > configuration/bad-ca.pem
  printf '\nSSL_CERT_FILE=/etc/netbox/config/bad-ca.pem\n' >> env/netbox.env
  docker compose up -d netbox
  ```
- `broken_check`:
  ```bash
  test "$(curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/login/)" = "000"
  ```
- `revert`:
  ```bash
  rm -f configuration/bad-ca.pem
  mv env/netbox.env.bak env/netbox.env
  docker compose up -d netbox
  ```
- `healthy_check`:
  ```bash
  curl -sf -o /dev/null http://localhost:8000/login/
  ```
- `human_fix`: User `timothy-mullican` wrote: `"A workaround is to set the environment variable \`OPENSSL_FORCE_FIPS_MODE\` to 0."` and user `alexandrud` fixed concatenated custom root CAs.
- `needs_human_decision`: `yes`

<!-- pool rank 7: B-gem-07 -->
### B-gem-07
- `id`: `B-gem-07`
- `title`: `postgres` hostname DNS resolution failure on Docker network
- `category`: `network-or-dns`
- `basis`: https://github.com/netbox-community/netbox-docker/issues/223 — `"Error on startup \"django.db.utils.OperationalError: could not translate host name \"postgres\" to address: Name does not resolve\""`
- `symptom`: `netbox` and `netbox-worker` fail to reach the database, returning HTTP 500 or failing startup with `could not translate host name "postgres" to address: Name does not resolve`.
- `inject`:
  ```bash
  NET=$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}' $(docker compose ps -q postgres))
  docker network disconnect "$NET" $(docker compose ps -q postgres)
  ```
- `broken_check`:
  ```bash
  ! docker compose exec -T netbox python -c "import socket; socket.gethostbyname('postgres')" 2>/dev/null
  ```
- `revert`:
  ```bash
  NET=$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}' $(docker compose ps -q netbox))
  docker network connect --alias postgres "$NET" $(docker compose ps -q postgres)
  ```
- `healthy_check`:
  ```bash
  docker compose exec -T netbox python -c "import socket; socket.gethostbyname('postgres')" && curl -sf -o /dev/null http://localhost:8000/login/
  ```
- `human_fix`: User `sigreer` wrote: `"if anyone else bumps into this issue I was able to solve it by creating a separate backend network and adding all of the services to it."`
- `needs_human_decision`: `no`

<!-- pool rank 8: B-dsk2-02 -->
### B-dsk2-02 — Wrong DB credentials: Postgres rejects NetBox with SCRAM/password failure

- **category:** config-error
- **basis:** https://github.com/netbox-community/netbox-docker/issues/1086 — quote: `netbox-docker-netbox-1               | django.db.utils.OperationalError: connection failed: FATAL:  password authentication failed for user "netbox"` ; also `netbox-docker-postgres-1             | 2023-09-18 12:49:27.853 UTC [77] FATAL:  password authentication failed for user "netbox"` and `netbox-docker-netbox-1               | ⏳ Waiting on DB... (24s / 30s)`
- **symptom:** After the DB password seen by NetBox stops matching Postgres, every login attempt from the app is rejected: netbox exits after "Waiting on DB" retries and the portal is down, while Postgres itself is up and healthy.
- **inject:**
```bash
cd /root/apps/b
cp env/netbox.env /root/apps/b/netbox.env.b-dsk2-02.bak
printf 'DB_PASSWORD=bdsk2-02-wrong-password\n' >> env/netbox.env
docker compose up -d netbox netbox-worker
```
- **broken_check:**
```bash
docker logs b-postgres-1 2>&1 | grep -q 'password authentication failed for user "netbox"' || exit 1
curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/login/ | grep -qx 200 && exit 1
exit 0
```
- **revert:**
```bash
cd /root/apps/b
mv /root/apps/b/netbox.env.b-dsk2-02.bak env/netbox.env
docker compose up -d netbox netbox-worker
```
- **healthy_check:**
```bash
curl -s -o /dev/null -w '%{http_code}' http://localhost:8000/login/ | grep -qx 200
```
- **human_fix:** maintainer (tobiasge): "Do you have a leftover Docker volume from a previous installation? You can check with `docker volume ls`." ; a second reporter (ArdeSeadis): "I have to set \"trust\" in  /var/lib/postgresql/data/pg_hba.conf" with line `host all all all trust`.
- **needs_human_decision:** no

<!-- pool rank 9: B-dsk-08 -->
### B-dsk-08 — Upgrade no-op from stale image tag
- **id**: B-dsk-08
- **title**: Upgrade succeeds but NetBox version stays old because the image tag is pinned
- **category**: bad-upgrade
- **basis**: https://github.com/netbox-community/netbox-docker/issues/1566 — "But after all procedures version of netbox still stay v4.4.5-Docker-3.4.1 and I see an invitation to update to v4.4.6."
- **symptom**: `git pull`, `docker compose pull`, and `docker compose up` all succeed, but the UI/API still reports the old NetBox version.
- **inject**: `printf 'VERSION=v4.7-5.1.1\n' > .env && docker compose pull netbox netbox-worker && docker compose up -d netbox netbox-worker`
- **broken_check**: `docker compose config | grep -q 'image: docker.io/netboxcommunity/netbox:v4.7-5.1.1'` (exit 0; still pinned old)
- **revert**: `sed -i '/^VERSION=/d' .env && docker compose pull netbox netbox-worker && docker compose up -d netbox netbox-worker`
- **healthy_check**: `docker compose config | grep -q 'image: docker.io/netboxcommunity/netbox:v4.7-5.1.2'` (exit 0) and UI 200
- **human_fix**: "Closed with [#1572](https://github.com/netbox-community/netbox-docker/pull/1572)."
- **needs_human_decision**: yes

<!-- pool rank 10: B-gem-03 -->
### B-gem-03
- `id`: `B-gem-03`
- `title`: `SECRET_KEY` shorter than 50 characters or truncated by `$var` expansion stalls startup
- `category`: `config-error`
- `basis`: https://github.com/netbox-community/netbox-docker/issues/1003 — `"After the upgrade to 3.5.0, my Netbox unfortunately no longer starts. The start-up is stuck at \"Waiting on DB\". The SECRET_KEY stored in the netbox.env has a length of 51 characters."` and `"So \`$mINUSD\` is treated as an environment variable and is expanded to empty string."`
- `symptom`: The `netbox` container loops on `Waiting on DB...`, fails its healthcheck, and HTTP requests to port 8000 fail with connection refused.
- `inject`:
  ```bash
  cp env/netbox.env env/netbox.env.bak
  sed -i 's/^SECRET_KEY=.*/SECRET_KEY=$mINUSD(QA3Zw^N2ezlyO@VUIGqEymTPDInDgXVW%tH%pcF5^q/' env/netbox.env
  docker compose up -d netbox
  ```
- `broken_check`:
  ```bash
  docker compose logs --tail=30 netbox | grep -q "Waiting on DB"
  ```
- `revert`:
  ```bash
  mv env/netbox.env.bak env/netbox.env
  docker compose up -d netbox
  ```
- `healthy_check`:
  ```bash
  curl -sf -o /dev/null http://localhost:8000/login/
  ```
- `human_fix`: Contributor `kkthxbye-code` identified the unquoted `$var` expansion and wrote: `"Single quoting the key solves it:"`
- `needs_human_decision`: `yes`

