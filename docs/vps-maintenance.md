# VPS maintenance runbook

This is the operator's guide to `scripts/ops/vps_maintenance.sh`, the script that brings the production VPS (Ubuntu 24.04) up to date in a safe order. It covers operating-system and third-party package upgrades and the reboot that sometimes follows. It does not deploy the application: releases go through [the deploy runbook](DEPLOYMENT.md) and `scripts/deploy.sh`.

**Owner and record.** The infrastructure owner (the person who owns production operations) owns the monthly run. Record each run as a comment on a GitHub issue titled `VPS maintenance <YYYY-MM>`: the date, which host, the before-snapshot file name, the summary the script printed, and anything that failed.

## Host facts this runbook relies on

These facts live on the host, not in this repository, so none of them is proven by the repo. Treat each as expected and confirm it on each host before relying on it:

| Fact | Confirm on each host with |
|---|---|
| Unattended-upgrades reboots automatically at a set time (expected: 08:00 UTC) | `grep -H Automatic-Reboot /etc/apt/apt.conf.d/*` |
| The Docker family is excluded from unattended upgrades (expected: listed in `Package-Blacklist` in `52lem-unattended.conf`) | `grep -A8 Package-Blacklist /etc/apt/apt.conf.d/52lem-unattended.conf` |
| `cloud-init` is held | `apt-mark showhold` |
| The Docker daemon has live-restore on | `docker info --format '{{.LiveRestoreEnabled}}'` prints `true` |

What a read-only observation on 2026-12-22 on the production VPS showed (raw output: https://github.com/christopherqueenconsulting/linkedin_engagement_manager/issues/3070#issuecomment-7960491730). The production VPS and the dev checkout host are the same machine. Below, the one line that confirms each fact on any host:

| Observed on that host | Confirm on any host with |
|---|---|
| `Automatic-Reboot "true"` and `Automatic-Reboot-Time "08:00"` in `52lem-unattended.conf` | `grep -H '^Unattended-Upgrade::Automatic-Reboot' /etc/apt/apt.conf.d/*` |
| The Docker family in `Package-Blacklist` in `52lem-unattended.conf` | `grep -A8 Package-Blacklist /etc/apt/apt.conf.d/52lem-unattended.conf` |
| `cloud-init` held | `apt-mark showhold` |

Nothing here states what any second host does.

## Why a script, and why this order

Ubuntu's own updates install themselves through `unattended-upgrades`. Third-party packages are meant to be manual: Docker, containerd, cloudflared, cloudflare-warp, gh, tailscale and monarx come from vendor repositories. Left alone they go stale.

The script does that manual work in a fixed order, cheapest and safest first:

1. **P0 preflight, read-only.** Nothing changes. It reports disk space on `/` and `/boot`, held packages, the upgradable list split into Ubuntu, third-party and held, whether a reboot is pending, the last unattended-upgrades result, container health, the app health URL, the tunnel and tailscale. A failure here (a full disk, an unhealthy container, a down tunnel) stops an `--apply` run, because upgrading a sick box makes it harder to tell what broke it.
2. **P1 low-risk third-party, one package at a time.** cloudflared, gh, cloudflare-warp, tailscale, monarx-agent: only those that are installed and upgradable. Each upgrade is followed by its own check before the next one starts. One at a time means a failure points at exactly one package.
3. **P2 the Docker engine family.** docker-ce, docker-ce-cli, docker-ce-rootless-extras, containerd.io, docker-buildx-plugin, docker-compose-plugin. This comes last of the upgrades because it is the only one that restarts the container daemon, and so the only one that can take the app down. It sits behind four gates; see below.
4. **P3 reboot decision.** Report-only unless you pass `--reboot`. The reboot is last because it interrupts everything and because most of the time you can simply let the automatic window do it, once you have confirmed what that window is on this host.
5. **post.** A health check to run after a reboot. It is never part of the default run.

`cloud-init` is a special case and is covered at the end.

### Dry run and apply behave differently on failure

In `--apply` mode the first failed check ends the run, and later phases do not start. A dry run changes nothing, so it keeps going past failed checks to show the whole plan, and its exit code still reports the first failure (1). In a dry run a missed P2 gate prints `WOULD REFUSE ...` and does not change the exit code.

### The four P2 gates

All four must pass before the Docker family is touched. A dry run evaluates gates 1 to 3 and prints each result; gate 4 (the typed yes) only exists in an apply run.

1. **Live-restore on the running daemon, and no major version jump.** `docker info --format '{{.LiveRestoreEnabled}}'` must print `true`. That is the running daemon, not the file: `/etc/docker/daemon.json` can say `true` while the daemon was never reloaded, so the file is only printed as a hint. The script also refuses when the installed and candidate `docker-ce` major versions differ, because live-restore is only expected to cover upgrades within a release line (this is from Docker's documentation, not tested here); plan an outage for a major jump.
2. **Healthy containers.** No container may be unhealthy or restarting.
3. **A fresh, valid database dump.** `--confirm-backup <path>` names, on the box itself, either a `db-*.sql.gz` file or a directory holding one. The newest such file must be non-empty, younger than 24 hours, and pass `gzip -t`. A chrome-profile archive, an empty file, an old dump or a corrupt one does not count. `scripts/backup.sh` writes `db-<stamp>.sql.gz` under `/opt/lem/backups`.
4. **A yes.** Typed at a terminal, or `--yes` when there is none. `--yes` records that the operator made the decision; it is not a second person approving.

If live-restore is not on, enable it before P2: it is set in `/etc/docker/daemon.json` (`"live-restore": true`, as `scripts/vps_bootstrap.sh` writes it), then `sudo systemctl reload docker`, then confirm with `docker info --format '{{.LiveRestoreEnabled}}'`. A plain `systemctl restart docker` while it is still off stops the containers, so reload, do not restart, and do it in a quiet period.

## How to run it

Every mode is a dry run unless you pass `--apply`. A dry run changes nothing, needs no root, and prints each command it would run. Start there.

### On the box

```
scripts/ops/vps_maintenance.sh                    # dry run of P0 to P3
sudo scripts/ops/vps_maintenance.sh --apply --phase 0,1
```

`--apply` refuses (exit 3) unless it runs as root. Run long applies inside `tmux` or `screen` so a dropped connection does not interrupt an upgrade halfway; the script also ignores hangup signals in apply mode, but a multiplexer is the better protection.

### From the Mac

```
scripts/ops/vps_maintenance.sh --ssh <user@host>                       # dry run, remote
scripts/ops/vps_maintenance.sh --ssh <user@host> --apply --phase 0,1
```

The launcher pipes the same script to the host with `ssh <host> 'sudo bash -s -- <args>' < script`, so the box runs the file you have checked out. SSH runs in batch mode, so it never prompts for a password, and the only things on the command line are the flags below. Nothing secret goes there, and none is needed. The launcher prints the sha256 of the file it sends and the git commit, and warns on `--apply` if the checkout is not a clean `main`. Run `--apply` only from a clean checkout of `main`, and compare the printed hash with the one you expect.

The remote `sudo` must be passwordless for the account you use, and that account is therefore arbitrary root on the host. Use a dedicated operations account with key-only login, not a personal account, and keep its key off shared machines. The launcher half is written for the stock macOS bash 3.2 and BSD tools (no `mapfile`, no `${var,,}`); the tests run it on Linux only, so treat the first Mac run as a dry run.

A remote apply is not protected by `tmux`. If the session may drop, start a session on the box first, or run the apply under `systemd-run` (for example `sudo systemd-run --unit=lem-maint --collect <path-to-script> --apply ...`), and read the log afterwards. Over `--ssh` use the public route to the host, not tailscale: upgrading tailscale in P1 can drop your own session. The typed-yes prompt needs a terminal and the piped script has none, so over `--ssh` P2 needs `--yes`, which means the decision is yours before you run it.

### Flags

| Flag | Meaning |
|---|---|
| `--dry-run` | The default. Print, change nothing. |
| `--apply` | Make changes. Root only. |
| `--phase LIST` | Run only these phases: `0`, `1`, `2`, `3`, `post`. Comma list or repeat the flag. Phases always run in order. |
| `--ssh USER@HOST` | Pipe the script to a host (Mac side). |
| `--confirm-backup PATH` | P2 gate 3: a `db-*.sql.gz` dump, or a directory holding one, younger than 24 hours and passing `gzip -t`. The path is read on the box, not on the Mac. |
| `--yes` | P2 gate 4: skip the typed prompt. Required when there is no terminal. |
| `--reboot` | P3: reboot if a reboot is pending. |
| `--include-cloud-init` | Print the manual cloud-init steps. Does nothing else. |
| `--no-refresh` | Skip the `apt-get update` that apply mode runs first. |

### Environment overrides

Health checks: `LEM_HEALTH_URL` (default `http://127.0.0.1:<port>/health`), `LEM_HEALTH_PORT` (default 8000), `LEM_HEALTH_CONTAINERS` (default `web_api_blue web_api_green`), `LEM_API_PORT` (default 8000), `LEM_HEALTH_TIMEOUT` (seconds to wait for health after a change, default 60) and `LEM_HEALTH_INTERVAL` (seconds between tries, default 3; 0 means try once).

Gate-related, dry-run only: `LOG_DIR` (default `/var/log/lem-maintenance`), `MIN_FREE_ROOT_MB`, `MIN_FREE_BOOT_MB`, `REBOOT_REQUIRED_FILE`, `DOCKER_DAEMON_JSON`, `UU_CONF`, `UU_LOG`. In `--apply` mode these seven are ignored with a printed warning, so a stray `sudo VAR=value script --apply` cannot move a gate. (The unit tests use a test-only switch to keep them; do not set it on a real box.) Over `--ssh` none of your local variables reach the host anyway.

The production overlay publishes no host port for the edge, so a curl to the host URL usually cannot answer. When it fails the script asks the API containers themselves, the way `scripts/deploy.sh` does: `docker exec web_api_blue curl http://localhost:8000/health`, then the green one. Either answering 200 counts.

### Exit codes

0 ok. 1 a check failed. 2 usage error. 3 refused: a precondition was not met, so nothing was done.

### What it writes

In apply mode, into the log directory (created `0750`, owned by root, never a symlink or someone else's directory; files `0600`): `<UTC timestamp>-before.txt` (every package and its version, taken before any change) and `<UTC timestamp>-run.log` (everything the run printed, including each package command's own output). The run ends with a summary of what changed, what failed and what to do next. In a dry run it only prints.

The script never deletes old logs. Keep a year of them, and prune by hand: `sudo find /var/log/lem-maintenance -type f -mtime +365 -delete`.

## Monthly checklist

Copy this into the month's `VPS maintenance <YYYY-MM>` issue.

1. Dry run from the Mac and read it through: `scripts/ops/vps_maintenance.sh --ssh <user@host>`. Anything under "failed" is fixed first. Confirm the host facts table above on this host, and read the last health-check result (`journalctl -u lem-update-report.service -n 40 --no-pager`) once it is installed.
2. Take a fresh database backup on the box: `sudo /opt/lem/scripts/backup.sh`. Name the newest dump: `sudo ls -t /opt/lem/backups | grep '^db-' | head -1`. That file, under `/opt/lem/backups/`, is the path for step 5.
3. Apply P0 and P1: `--ssh <user@host> --apply --phase 0,1`. Read the summary.
4. Before P2, save the installed Docker packages as `.deb` files while the repository still offers them: `cd /var/backups && sudo apt-get download docker-ce=<installed version> docker-ce-cli=<installed version> containerd.io=<installed version>` (versions from the before-snapshot or `dpkg-query -W docker-ce`).
5. If the Docker family is upgradable and the box is idle: `--ssh <user@host> --apply --phase 2 --confirm-backup /opt/lem/backups/<that db-... file> --yes`.
6. Check the reboot line. If a reboot is pending, either wait for the automatic window (once confirmed on this host) or run `--apply --phase 3 --reboot` at a quiet time.
7. After any reboot: `--ssh <user@host> --apply --phase post`. Expect `POST-REBOOT CHECK: PASS`.
8. Repeat on the second VPS, in the order in the next section.
9. Comment on the month's issue: date, host, before-snapshot file name, the summary, failures.

## The two-VPS order

This runbook names no hosts: the canary is `<canary-host>` and the second is `<second-host>` (placeholders, filled in by the owner). Nothing in this repository records the second host's reboot time or settings, so confirm every fact below on each host rather than assuming the two match.

The order, every month:

1. **Canary first.** Run the whole monthly checklist (dry run, P0 and P1, P2 if due, the reboot decision) on `<canary-host>` only. Do not start the second host the same day.
2. **Different reboot times.** The two hosts must not reboot together, or one bad update takes both down at once. Set `Unattended-Upgrade::Automatic-Reboot-Time` on `<second-host>` to a different time from the canary's. Recommended: give the canary the earlier one, so whatever an update breaks shows on the canary first. Compare the two times (command below) before the second host is touched.
3. **Post-reboot health check.** After every reboot of either host, automatic or manual, run `--phase post` and expect `POST-REBOOT CHECK: PASS`. For a manual reboot the P3 summary prints the exact command. For the automatic one, run it the same morning, after the reboot time. `--phase post` also fails on any failed systemd unit, including a failed `lem-update-report.service`; the next section says how to tell that apart from a real post-reboot failure.
4. **Wait one daily cycle.** Leave at least a day after the canary's reboot, with its post check passing. Read its latest health-check result in the journal (`journalctl -u lem-update-report.service -n 40 --no-pager`, next section) and look for new warnings. Only then repeat the checklist on `<second-host>`.

Confirm each fact with one line, on each host. These commands only read.

| Fact | Run on each host | Read |
|---|---|---|
| Automatic reboot is on, and at what time (the two hosts must differ) | `grep -H '^Unattended-Upgrade::Automatic-Reboot' /etc/apt/apt.conf.d/*` | `Automatic-Reboot "true"` and a different `Automatic-Reboot-Time` on each host. The plain `grep -H Automatic-Reboot /etc/apt/apt.conf.d/*` also works but shows the commented-out defaults in `50unattended-upgrades` |
| The Docker family stays out of unattended upgrades | `grep -A8 Package-Blacklist /etc/apt/apt.conf.d/52lem-unattended.conf` | `docker-ce`, `docker-ce-cli`, `docker-ce-rootless-extras`, `containerd.io`, `docker-buildx-plugin`, `docker-compose-plugin` listed |
| `cloud-init` is still held | `apt-mark showhold` | `cloud-init` |
| Live-restore is on in the running daemon | `docker info --format '{{.LiveRestoreEnabled}}'` | `true` |
| The last reboot happened when expected | `uptime -s` | A boot time just after that host's reboot time, in UTC (`TZ=UTC uptime -s`) |
| The post-reboot check passes | `sudo scripts/ops/vps_maintenance.sh --phase post \| grep 'POST-REBOOT CHECK'` | `POST-REBOOT CHECK: PASS`. It changes nothing without `--apply` |
| The weekly update report is scheduled | `systemctl list-timers lem-update-report.timer --no-pager` | A `NEXT` time in the future |
| The health check is wired into that report (once installed, next section) | `systemctl cat lem-update-report.service \| grep ExecStartPost` | `ExecStartPost=-/usr/local/sbin/lem-update-health-check --record` (the default install; without the `-` if you chose the failing variant) |

From the Mac, the reboot-time comparison is one loop: `for h in <canary-host> <second-host>; do ssh "$h" "grep -H '^Unattended-Upgrade::Automatic-Reboot-Time' /etc/apt/apt.conf.d/*"; done`.

Read-only observation on 2026-12-22 on the production VPS, which is also the host that holds the dev checkout (raw output: https://github.com/christopherqueenconsulting/linkedin_engagement_manager/issues/3070#issuecomment-7960491730), and nothing about the second host: `Automatic-Reboot-WithUsers "true"` alongside the reboot lines above (same grep), and `lem-update-report.timer` set to `OnCalendar=Mon 09:00 UTC` with `Persistent=true` and `RandomizedDelaySec=15m`. Confirm the timer on any host with `systemctl list-timers lem-update-report.timer --no-pager` (next run) and `systemctl cat lem-update-report.timer` (the schedule and the delay).

## Update health check

`scripts/ops/update_health_check.sh` answers one question between monthly runs: has this host been left alone too long? It is read-only, needs no root and never calls `sudo`. It warns when:

| Check | Warns when | Evidence it reads, without root |
|---|---|---|
| Pending updates | an upgradable package has been pending more than 7 days | `apt list --upgradable` for the pending set, `apt-mark showhold` to leave held packages out (a hold is a decision). apt prints no dates, so the age comes from the script's own first-seen file (see `--record`) |
| Reboot | `/var/run/reboot-required` is more than 2 days old | the file's modification time |
| unattended-upgrades | the log has `ERROR` or `CRITICAL` lines from the last 7 days | `/var/log/unattended-upgrades/unattended-upgrades.log`, dated lines only |

It also prints, for context only, the age of the apt stamps `update-success-stamp` and `unattended-upgrades-stamp` in `/var/lib/apt/periodic`, so you can see how fresh the package index behind the pending list is.

A finding is one `WARN` line on stderr and exit code 1. A fact the script cannot establish is an `UNKNOWN` line on stderr and is never counted as OK:

- The unattended-upgrades log directory is root-only on Ubuntu. Run as a normal user the script says `UNKNOWN`, not `OK`. A log with no entries in the last 7 days is also `UNKNOWN`, because silence is not proof that it ran cleanly.
- A package's age is `UNKNOWN` until a first-seen record proves it. The first `--record` run on a host cannot know how long a package was already pending, so ages build up from that run onward: the first run more than 7 days after a package was first recorded can warn about it (with a weekly timer that is the second or third run; check `RandomizedDelaySec` in `systemctl cat lem-update-report.timer`). A package missing from a recent record is provably newer than the record, so it counts as young. "Recent" allows one day of slack beyond 7 days, so timer jitter does not turn every new package `UNKNOWN`.
- The first run after install is exit 4: there is no record yet, so every pending package's age is `UNKNOWN`. That is expected, not a fault.
- **The Docker family routinely warns.** `docker-ce`, `docker-ce-cli`, `docker-ce-rootless-extras`, `containerd.io`, `docker-buildx-plugin` and `docker-compose-plugin` are blacklisted from unattended upgrades on purpose, and the monthly run is the only thing that upgrades them. Between two monthly runs they will routinely show as pending for more than 7 days. That is not an incident: the action is the monthly P2, behind its four gates. The same goes for the other third-party packages in P1. Treat a warning that names something else (an Ubuntu package unattended-upgrades should have installed) as the one to look into.

Exit codes: 0 every check OK, 1 at least one warning, 2 usage error, 4 no warning but at least one unknown.

```
scripts/ops/update_health_check.sh             # check; writes nothing
scripts/ops/update_health_check.sh --record    # check, then update the first-seen file
```

`--record` is the only write the script ever makes: one small file, `/var/lib/lem-update-health/pending-first-seen` when run as root, otherwise under `$XDG_STATE_HOME` or `~/.local/state`. It lists each pending package with the time this check first saw it. It is not a system file, and deleting it only resets the ages to unknown. The limits (`PENDING_MAX_DAYS`, `REBOOT_MAX_DAYS`, `UU_ERROR_DAYS`) can be changed through the environment.

### Install it on a host (by hand, as root, canary first)

The weekly `lem-update-report` (`/usr/local/sbin/lem-update-report`, run by `lem-update-report.timer`) exists only on the host. Nothing in this repository installs it, so this change does not touch any host. Do the following yourself, on `<canary-host>` first and on `<second-host>` after the canary has run once. Run it from a clean checkout of `main`.

1. Install the script under a stable name: `sudo install -m 0755 -o root -g root scripts/ops/update_health_check.sh /usr/local/sbin/lem-update-health-check`. Compare `sha256sum scripts/ops/update_health_check.sh /usr/local/sbin/lem-update-health-check`: the two hashes must match.
2. Check, read-only, how the unit is sandboxed before you add anything to it: `systemctl show -p User,ProtectSystem,ReadWritePaths,PrivateTmp lem-update-report.service`. The health check needs to read the unattended-upgrades log (root-only) and write `/var/lib/lem-update-health`, so it expects:

   - `User=` empty (or `User=root`). Anything else cannot read the log, and the log fact stays `UNKNOWN`.
   - `ProtectSystem=no` (or `yes`/`full`, which leave `/var` writable). `ProtectSystem=strict` is only acceptable if `ReadWritePaths=` covers `/var/lib/lem-update-health`.

   Read-only observation on 2026-12-22 on the production VPS, which is also the host that holds the dev checkout (raw output: https://github.com/christopherqueenconsulting/linkedin_engagement_manager/issues/3070#issuecomment-7960491730): `User=`, `ProtectSystem=no`, `ReadWritePaths=` empty, `PrivateTmp=no`. If a host differs, do not install the default as is. Either add `ReadWritePaths=/var/lib/lem-update-health` to the same drop-in (and `User=root` if a user is set), or run the script from a unit of its own with those settings. If you cannot do either, leave `--record` out: the check then writes nothing, every package age stays `UNKNOWN`, and the reboot and log checks still work.
3. List what the unit already has, so you know what is yours later: `systemctl cat lem-update-report.service`. Each `# /etc/systemd/system/lem-update-report.service.d/<name>.conf` header is an existing drop-in; leave those alone. Then add a drop-in of your own with a name that says what it is, so the report script itself is not edited and the rollback below removes only this file: `sudo systemctl edit --drop-in=lem-health-check lem-update-report.service`, and put this in the editor:

   ```
   [Service]
   ExecStartPost=-/usr/local/sbin/lem-update-health-check --record
   ```

   `systemctl edit` reloads systemd for you. The leading `-` is the default on purpose: systemd ignores the script's exit code, so a health warning (exit 1) or an unknown (exit 4) never fails `lem-update-report.service`, and so never makes `--phase post` fail. The result is read in the journal.
4. Run it once now and read the result: `sudo systemctl start lem-update-report.service`, then `journalctl -u lem-update-report.service -n 40 --no-pager`. Expect exit 4 on this first run: there is no first-seen record yet, so package ages are `UNKNOWN` (see above). It is read, not acted on.
5. Check with the table above: `systemctl cat lem-update-report.service | grep ExecStartPost`.

Optional variant, a loud failure: write `ExecStartPost=/usr/local/sbin/lem-update-health-check --record` (no `-`). Then any warning or unknown makes `lem-update-report.service` fail, and a failed unit is visible in `systemctl --failed`. Know the cost: `vps_maintenance.sh --phase post` checks `systemctl --failed`, so while that unit is failed the post-reboot check prints `FAIL`, and it stays failed until the next successful weekly run. To tell that apart from a real post-reboot failure, run `systemctl --failed` (is `lem-update-report.service` the only unit listed?) and `journalctl -u lem-update-report.service -n 40 --no-pager` (is it the health check's WARN or UNKNOWN line?). If so, the reboot itself is fine, and the warning is the thing to act on. The default `-` install avoids this entirely.

Roll back: remove only the drop-in you created, `sudo rm /etc/systemd/system/lem-update-report.service.d/lem-health-check.conf && sudo systemctl daemon-reload` (use the file name you gave it if it differs). Do not use `systemctl revert`: it removes every local override of the unit, including any that were there before you started. Then `sudo rm /usr/local/sbin/lem-update-health-check` and, if you want the record gone too, `sudo rm -r /var/lib/lem-update-health`.

### Autoclean interval (documented here; not applied)

The package cache under `/var/cache/apt/archives` is never cleaned automatically while `APT::Periodic::AutocleanInterval` is `"0"`. Read-only observation on 2026-12-22 on the production VPS, which is also the host that holds the dev checkout (raw output: https://github.com/christopherqueenconsulting/linkedin_engagement_manager/issues/3070#issuecomment-7960491730), confirmed on any host with `apt-config dump | grep AutocleanInterval` and `grep -H AutocleanInterval /etc/apt/apt.conf.d/10periodic`: the first printed `APT::Periodic::AutocleanInterval "0";`, set by `/etc/apt/apt.conf.d/10periodic`. This change does not apply the setting (no agent has root). To apply it by hand, as root, on each host (a file that sorts after `10periodic` wins):

```
echo 'APT::Periodic::AutocleanInterval "7";' | sudo tee /etc/apt/apt.conf.d/52lem-autoclean.conf
apt-config dump | grep AutocleanInterval
```

The second command must print `APT::Periodic::AutocleanInterval "7";`. Autoclean removes cached `.deb` files that can no longer be downloaded, so it can remove a saved older version. The checklist step 4 copies of the Docker `.deb` files are in `/var/backups`, outside the cache, so they are not affected. Roll back by deleting the file: `sudo rm /etc/apt/apt.conf.d/52lem-autoclean.conf`.

## Rollback, per phase

Every failure prints its rollback command. The pattern is the same, using the version recorded in the before-snapshot:

```
apt-get install -y --allow-downgrades <package>=<old version>
```

`--allow-downgrades` is needed because apt refuses to go backwards without it. If the old version is no longer offered, fetch it from the signed repository that is already configured, not from a web download: `apt-get download <package>=<old version>` (if the repository still has it), then `dpkg -i <file>.deb`. If the repository no longer has it, use the copy saved in checklist step 4, or in `/var/cache/apt/archives` if it is still there. Only as a last resort fetch the vendor's package by hand, and verify the vendor's published checksum or signature before `dpkg -i`.

- **P0:** nothing to roll back; it changes nothing.
- **P1:** the package that just failed is the only one touched. Run the printed command, then re-check (`systemctl is-active cloudflared`, `tailscale status`, the app health URL). Packages upgraded earlier in the same run stay upgraded; they passed their checks.
- **P2:** the script prints one command that pins every Docker package to its old version. A downgrade does not bring a missing container back. To bring the stack back after a daemon stop or a downgrade, run `cd /opt/lem && sudo ./scripts/compose.sh up -d`, then check `docker ps` and the health URL. The dump you confirmed is the fallback if data is affected; the restore steps are in [the deploy runbook](DEPLOYMENT.md).
- **P3:** a reboot cannot be undone. When it fires over `--ssh`, the connection drops and `ssh` can exit non-zero; that is expected, not a failure. Then run `--phase post`. If the box does not return, use the provider console. The database and volumes are on disk and survive.
- **post:** read-only.

### If a run is interrupted

If the connection dropped or the script was killed during a package step, the package database may be half-configured. On the box, as root:

1. `dpkg --audit` lists packages left unfinished.
2. `dpkg --configure -a` finishes them.
3. `apt-get -f install` repairs broken dependencies.
4. Find the logs: `ls -t /var/log/lem-maintenance/` shows the newest `*-run.log` (what ran and how far it got) and `*-before.txt` (every package version before the run).
5. Re-run `--phase 0` and read it before doing anything else. The script is idempotent: a package already current is skipped.

If the Docker family was in progress, also check `docker ps` and the health URL, and use the P2 recovery command above if containers are missing.

## What the script deliberately will not do

- Change anything without `--apply`, or run `--apply` without root.
- Continue after a failed check in an apply run. The first failure ends the run, and later phases do not start.
- Touch the Docker family unless all four gates pass.
- Let a package change remove other packages (`--no-remove`) or stop at a config-file prompt (`--force-confold` keeps your local files).
- Reboot unless `/var/run/reboot-required` exists, `--reboot` was passed, and nothing failed in the run.
- Unhold, upgrade or hold `cloud-init`, ever.
- Upgrade the application, the compose stack, images or the database. That is `scripts/deploy.sh`. It takes no lock against a deploy or another maintenance run (apt's own lock stops two package runs); do not run both at once.
- Take a secret on the command line or write one to a log.
- Restart services behind your back: apt runs with `NEEDRESTART_MODE=l`, so needrestart lists what needs a restart instead of doing it.

## cloud-init

`cloud-init` is expected to be held; confirm with `apt-mark showhold`. It was seen held in a read-only observation on 2026-12-22 on the production VPS, which is also the host that holds the dev checkout (raw output: https://github.com/christopherqueenconsulting/linkedin_engagement_manager/issues/3070#issuecomment-7960491730); `apt-mark showhold` confirms it on any host. The reason for the hold was not recorded, and whether to release it has not been decided by the owner. Until it is decided, the script only reports the held package and its candidate version in P0, and nothing in any phase changes it.

`--include-cloud-init` exists so the decision can be acted on later by hand. In this version it only prints the manual steps (unhold, upgrade, check `cloud-init status --wait`, hold again) and runs none of them. Do not unhold it from the script, and do not unhold it at all until the owner has decided and the reason for the original hold has been found out.

## Related

- [VPS deployment runbook](DEPLOYMENT.md) for releases, backups and the health endpoints.
- [Container resource limits](container-resource-limits.md) for the memory and CPU ceilings that decide whether a container is unhealthy.
- [Production logs](production-logs.md) for where to look when a post-check fails.
