# First installation on a server (runbook)

> Applies to: v0.7.0 · Last reviewed: 2026-12-18

From an empty virtual machine to a monitored installation with backups, step by step. Each step is marked **[human]** (a decision, a secret or a check only a person can do) or **[script]** (a command of this repository does the work; the person starts it and reads the result). Details of every setting are in [deployment-operations.md](deployment-operations.md); this page gives the order. Names in angle brackets are placeholders: no real host names, addresses or passwords belong in this repository.

Time: about half a day, most of it waiting for the AD administrator and the certificate.

## Before you start

**[human]** Collect before the first command:

| What | From whom | Used in step |
|---|---|---|
| VM: 4 vCPU, 8 GB RAM, Ubuntu Server 24.04 LTS; disk for data (originals + about 30 %), a separate disk or mount for `BACKUP_DIR` (17 backups, see Backup) | virtualisation administrator | 1 |
| DNS name of the application (`PUBLIC_HOSTNAME`), e.g. `<baza.example.org>` | DNS administrator | 4, 5 |
| TLS certificate and key for that name from the internal CA (PEM; the chain in `cert.pem`) | CA / domain administrator | 5 |
| AD data: LDAPS hosts, CA certificate, service account, base DN, three group DNs, test accounts | AD administrator (list in auth-and-permissions.md) | 9 |
| Backup host reachable over SSH, a directory for the copies | backup administrator | 10 |
| Two age key pairs (administrator and spare), made on the administrator's computer, not on the server | you | 10 |
| GitHub token with only `read:packages` (or the offline bundle of the release) | GitHub account with read access | 3 |
| Zabbix server or proxy that reaches the VM | monitoring administrator | 13 |

## 1. Operating system and Docker

**[human]** Install Ubuntu Server 24.04 LTS (minimal, OpenSSH), set the time zone (`timedatectl set-timezone Europe/Warsaw`; the application stores UTC anyway) and updates (`unattended-upgrades`). Install Docker Engine 29 or newer with the compose plugin from Docker's own apt repository (docs.docker.com, "Install Docker Engine on Ubuntu"), plus the tools the scripts need:

```
sudo apt-get install -y git age util-linux curl logrotate
docker version --format '{{.Server.Version}}'            # 29.x or newer
docker info -f '{{.DriverStatus}}'                       # io.containerd.snapshotter.v1 (containerd image store)
docker compose version
```

Only an administrator with `sudo` runs the commands below; membership in the `docker` group equals root.

## 2. Installation directory: git checkout at the release tag

**[human]** The installation directory is a checkout of the public repository **at the tag of the release** (ADR-043; `update.sh` refuses anything else):

```
sudo git clone --branch v0.7.0 https://github.com/rabbit099/KnowledgeCenter.git /srv/baza-wiedzy
cd /srv/baza-wiedzy && git describe --tags              # v0.7.0
```

Offline server: unpack `baza-wiedzy-release-0.7.0.tar.gz` of the offline bundle instead (deployment-operations.md, Offline server).

## 3. Access to the images

**[human]** Either log in to GHCR with the `read:packages` token (`echo "<token>" | sudo docker login ghcr.io -u <github-user> --password-stdin` → `Login Succeeded`; the credentials stay in `/root/.docker/config.json`), or load the offline bundle (`sha256sum -c` and `docker load`, deployment-operations.md, Offline server). Renew the token before it expires.

## 4. `.env` and secrets

**[human]** `sudo cp .env.example .env && sudo chmod 600 .env`, then edit `.env`:

- `APP_VERSION=0.7.0`, `IMAGE_PREFIX=ghcr.io/rabbit099/baza-wiedzy`, `PUBLIC_HOSTNAME`, `APP_NAME`.
- Secrets, each generated anew (never reused, never written anywhere else than `.env` and the password safe): `SECRET_KEY`, `POSTGRES_PASSWORD`, `APP_DB_PASSWORD`, `REDIS_PASSWORD`, e.g. `openssl rand -base64 36`.
- `DOCKER_SUBNET`, `BACKEND_SUBNET`, `PROXY_IP` only if the defaults collide with company networks.
- `BACKUP_DIR` (outside `/srv/baza-wiedzy`), `BACKUP_AGE_RECIPIENTS`, `BACKUP_REMOTE_CMD` (step 10).

**[human]** Keep a copy of `.env` in the company password safe: it is not in any backup (deployment-operations.md, Restore: the list of secrets and what their loss means).

## 5. TLS with the internal CA

**[human]** `TLS_MODE=files` in `.env`, then:

```
sudo mkdir -p secrets/tls
sudo cp <certificate with chain>.pem secrets/tls/cert.pem && sudo cp <key>.pem secrets/tls/key.pem
sudo chown -R 10002:10002 secrets/tls && sudo chmod 400 secrets/tls/*.pem   # the proxy runs as uid 10002
openssl x509 -in secrets/tls/cert.pem -noout -subject -enddate              # the name and the expiry date
```

Put the expiry date in the calendar. Let's Encrypt (`TLS_MODE=acme`) is the alternative when the name is public (open question 3 in decisions.md).

## 6. Start and migrate

**[script]** Images, start, schema:

```
sudo docker compose pull                          # offline: skip (images loaded in step 3)
sudo docker compose up -d                         # offline: add --pull never
sudo docker compose run --rm app baza-wiedzy migrate
curl -sk https://<PUBLIC_HOSTNAME>/ready          # {"status":"ok", ... 5 checks "ok"}
```

The worker waits for the migration and logs `waiting for database migrations` until then. `/ready` with 503: the Monitoring table in deployment-operations.md names the action per check.

## 7. Break-glass administrator

**[human]** `sudo docker compose exec app baza-wiedzy create-admin <bw-admin>` (asks twice; 14–256 characters). Store the password in the safe; this local account is for emergencies (AD down), not for daily work. Log in at `https://<PUBLIC_HOSTNAME>/login` and open the admin panel.

## 8. Settings in the admin panel

**[human]** Categories, roles (Admin, Publisher, Reader exist), settings. Nothing here needs a command.

## 9. Active Directory over LDAPS

**[human]** Follow auth-and-permissions.md, "Testing with a real Active Directory", steps 1–11 (files in `secrets/ldap/`, `.env`, `baza-wiedzy ad-check`, group mapping in the admin panel, logins of the test accounts, nested groups, failure cases, audit). The test accounts are removed at the end.

## 10. Backup: keys, destination, first backup

1. **[human]** On the administrator's computer: `age-keygen -o admin.key`, `age-keygen -o spare.key` (the spare one goes offline, e.g. into the safe on paper or a USB stick). Only the public keys go to the server: `/etc/baza-wiedzy/backup-recipients.txt` (root, 644), one `age1…` per line.
2. **[human]** Copy off the machine: an SSH key for root that may write only to the backup directory on the backup host, and `BACKUP_REMOTE_CMD` in `.env` (example in deployment-operations.md, Backup).
3. **[script]** `sudo scripts/backup.sh --dry-run`, then `sudo scripts/backup.sh` → `backup … done`, `status.json` with `"last_exit_code": 0` and `"remote": "ok"`.
4. **[human]** On the administrator's computer, with a copy of the backup: `scripts/backup.sh verify <dir> --identity admin.key` → OK.

## 11. First restore test

**[script]** Prove that the backup restores before anybody depends on it. With the periodic restore test (recommended when the machine has the disk for it): create the drill key and run the drill as in deployment-operations.md, "Periodic restore test" — `scripts/restore_drill.sh` restores the newest backup into `baza-wiedzy-drill` beside the installation, checks `/ready` and the counts, and removes it again. Without it: restore onto a second empty VM (deployment-operations.md, "Restore onto an empty machine (runbook)") once, and repeat that every quarter.

## 12. Schedule and log rotation

**[script]** `sudo scripts/install_schedule.sh --dry-run`, then without `--dry-run` (add `--with-restore-drill` when step 11 used the drill key). `systemctl list-timers 'baza-wiedzy-*'` shows the backup at 02:15, the cleanup on Sunday, the metrics every 5 minutes. Details: deployment-operations.md, "Schedule and log rotation".

## 13. Zabbix

**[human]** Install the Zabbix agent 2, add `/etc/zabbix/zabbix_agent2.d/baza-wiedzy.conf` with the `UserParameter` line, create the HTTP agent items for `/ready` and the triggers of deployment-operations.md, "Monitoring" → "Zabbix". Check: `sudo -u zabbix /srv/baza-wiedzy/scripts/monitor.sh get ready_ok_checks` → `5`, and one alarm on purpose (e.g. `sudo docker compose stop ocr-worker` for 5 minutes, then `start`).

## Checklist after installation

**[human]** Tick every line before users get the address:

| ✓ | Check | How |
|---|---|---|
| ☐ | Release and checkout agree | `git describe --tags` = `v<APP_VERSION>`, `git status` clean |
| ☐ | `/ready` 5 × `ok` through the proxy, certificate trusted by the browsers | `curl https://<PUBLIC_HOSTNAME>/ready` without `-k` |
| ☐ | Break-glass password in the safe, `.env` copy in the safe | — |
| ☐ | AD logins of the three roles work; test accounts removed | auth-and-permissions.md, "Testing with a real Active Directory", step 11 |
| ☐ | Backup ran with `remote: ok`; verified with the administrator key | `scripts/backup.sh status` |
| ☐ | A restore was tested (drill or second VM) | `logs/restore-drill.json` or the notes |
| ☐ | Timers active, next run shown | `systemctl list-timers 'baza-wiedzy-*'` |
| ☐ | Log rotation rule present | `sudo logrotate -d /etc/logrotate.d/baza-wiedzy` |
| ☐ | Zabbix receives `/ready` and the metrics; a test alarm arrived | Zabbix "Latest data" |
| ☐ | Nothing listens except 80/443 (and SSH) | `sudo ss -tlnp` |
| ☐ | An upload, OCR of a scan, search and download work as a Publisher and a Reader | user-guide.md |
| ☐ | Certificate, token and service-account password expiry dates in the calendar | — |
