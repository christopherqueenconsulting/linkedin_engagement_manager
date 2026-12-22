# VPS maintenance runbook

This is the operator's guide to `scripts/ops/vps_maintenance.sh`, the script that brings the production VPS (Ubuntu 24.04) up to date in a safe order. It covers operating-system and third-party package upgrades and the reboot that sometimes follows. It does not deploy the application: releases go through [the deploy runbook](DEPLOYMENT.md) and `scripts/deploy.sh`.

## Why a script, and why this order

Ubuntu's own updates install themselves: `unattended-upgrades` runs daily, takes the security and `-updates` pockets, and reboots at 08:00 UTC when a kernel or library needs it (`/etc/apt/apt.conf.d/52lem-unattended.conf`). Third-party packages never install unattended, on purpose. Docker, containerd, cloudflared, cloudflare-warp, gh, tailscale and monarx come from vendor repositories, and the config also blacklists the Docker family, so a human upgrades them. Left alone they go stale.

The script does that human work in a fixed order, cheapest and safest first:

1. **P0 preflight, read-only.** Nothing changes. It reports disk space on `/` and `/boot`, held packages, the upgradable list split into Ubuntu, third-party and held, whether a reboot is pending, the last unattended-upgrades result, container health, the app health URL, the tunnel and tailscale. A failure here (a full disk, an unhealthy container, a down tunnel) stops the run, because upgrading a sick box makes it harder to tell what broke it.
2. **P1 low-risk third-party, one package at a time.** cloudflared, gh, cloudflare-warp, tailscale, monarx-agent: only those that are installed and upgradable. Each upgrade is followed by its own check before the next one starts. One at a time means a failure points at exactly one package.
3. **P2 the Docker engine family.** docker-ce, docker-ce-cli, docker-ce-rootless-extras, containerd.io, docker-buildx-plugin, docker-compose-plugin. This is last of the upgrades because it is the only one that restarts the container daemon, and so the only one that can take the app down. It is gated; see below.
4. **P3 reboot decision.** Report-only unless you pass `--reboot`. The reboot is last because it interrupts everything and because most of the time you can simply let the 08:00 UTC window do it.
5. **post.** A health check to run after a reboot. It is never part of the default run.

`cloud-init` is a special case and is covered at the end.

## How to run it

Every mode is a dry run unless you pass `--apply`. A dry run changes nothing, needs no root, and prints each command it would run. Start there.

### On the box

```
scripts/ops/vps_maintenance.sh                    # dry run of P0 to P3
sudo scripts/ops/vps_maintenance.sh --apply --phase 0,1
```

`--apply` refuses (exit 3) unless it runs as root. Run long applies inside `tmux` or `screen` so a dropped connection does not interrupt an upgrade halfway.

### From the Mac

```
scripts/ops/vps_maintenance.sh --ssh <user@host>                       # dry run, remote
scripts/ops/vps_maintenance.sh --ssh <user@host> --apply --phase 0,1
```

The launcher pipes the same script to the host with `ssh <host> 'sudo bash -s -- <args>' < script`, so the box runs exactly the file you have checked out. SSH runs in batch mode, so it never prompts for a password, and the only things on the command line are the flags below. Nothing secret goes there, and none is needed. The remote `sudo` must be passwordless for the account you use. The launcher half is written for the stock macOS bash 3.2 and BSD tools (no `mapfile`, no `${var,,}`); the tests run it on Linux only, so treat the first Mac run as a dry run.

Two cautions for remote runs. First, the typed-yes prompt in P2 needs a terminal, and the piped script has none, so pass `--yes` once you have decided. Second, if you reach the box over tailscale, upgrading tailscale in P1 can drop your own session; use the public route, or the provider console, for that step.

### Flags

| Flag | Meaning |
|---|---|
| `--dry-run` | The default. Print, change nothing. |
| `--apply` | Make changes. Root only. |
| `--phase LIST` | Run only these phases: `0`, `1`, `2`, `3`, `post`. Comma list or repeat the flag. Phases always run in order. |
| `--ssh USER@HOST` | Pipe the script to a host (Mac side). |
| `--confirm-backup PATH` | P2: a backup file or directory that exists, is non-empty and is newer than 24 hours. |
| `--yes` | P2: skip the typed prompt. Required when there is no terminal. |
| `--reboot` | P3: reboot if a reboot is pending. |
| `--include-cloud-init` | Print the manual cloud-init steps. Does nothing else. |
| `--no-refresh` | Skip the `apt-get update` that apply mode runs first. |

Environment overrides, all optional: `LOG_DIR` (default `/var/log/lem-maintenance`), `LEM_HEALTH_URL` or `LEM_HEALTH_PORT` (default `http://127.0.0.1:8000/health`), `LEM_HEALTH_CONTAINERS` (default `web_api_blue web_api_green`), `LEM_API_PORT`, `LEM_HEALTH_TIMEOUT`, `MIN_FREE_ROOT_MB`, `MIN_FREE_BOOT_MB`.

The production overlay publishes no host port for the edge, so a curl to the host URL usually cannot answer. When it fails the script asks the API containers themselves, the way `scripts/deploy.sh` does: `docker exec web_api_blue curl http://localhost:8000/health`, then the green one. Either answering 200 counts.

### Exit codes

0 ok. 1 a check failed. 2 usage error. 3 refused: a precondition was not met, so nothing was done.

### What it writes

In apply mode, into `$LOG_DIR`: `<UTC timestamp>-before.txt` (every package and its version, taken before any change) and `<UTC timestamp>-run.log` (one line per action). The run ends with a summary of what changed, what failed and what to do next. In a dry run it only prints.

## Monthly checklist

Copy this into the task or note for the month.

1. Dry run from the Mac and read it through: `scripts/ops/vps_maintenance.sh --ssh <user@host>`. Anything under "failed" is fixed first.
2. Take or locate a fresh database backup (`sudo /opt/lem/scripts/backup.sh`; the newest file under `/opt/lem/backups/` should be stamped within the last day).
3. Apply P0 and P1: `--ssh <user@host> --apply --phase 0,1`. Read the summary.
4. If the Docker family is upgradable and the box is idle: `--ssh <user@host> --apply --phase 2 --confirm-backup <newest backup path> --yes`.
5. Check the reboot line. If a reboot is pending, either wait for the 08:00 UTC window or run `--apply --phase 3 --reboot` at a quiet time.
6. After any reboot: `--ssh <user@host> --apply --phase post`. Expect `POST-REBOOT CHECK: PASS`.
7. Repeat on the second VPS (next section).
8. Note the date and the before-snapshot file name in the month's change log.

## The two-VPS rule

Run on the canary VPS first, and leave at least a day before the second. Check the canary with `--phase post` and by watching it through one daily cycle. The two hosts use different auto-reboot times, so they never reboot together; confirm that in each host's `/etc/apt/apt.conf.d/52lem-unattended.conf` rather than assuming. This document names no hosts: the canary is `<canary-host>` and the second is `<second-host>` (placeholder, to be filled in by the owner).

## Rollback, per phase

Every failure prints its rollback command. The pattern is the same, using the version recorded in the before-snapshot:

```
apt-get install -y --allow-downgrades <package>=<old version>
```

`--allow-downgrades` is needed because apt refuses to go backwards without it. If the old version is no longer offered by the vendor repository, download that version's `.deb` from the vendor and install it with `dpkg -i`.

- **P0:** nothing to roll back; it changes nothing.
- **P1:** the package that just failed is the only one touched. Run the printed command, then re-check (`systemctl is-active cloudflared`, `tailscale status`, the app health URL). Packages upgraded earlier in the same run stay upgraded; they passed their checks.
- **P2:** the script prints one command that pins every Docker package to its old version. Run it, then `docker ps` and the health URL. The backup you confirmed is the fallback if data is affected; the restore steps are in [the deploy runbook](DEPLOYMENT.md).
- **P3:** a reboot cannot be undone. If the box does not return, use the provider console. The database and volumes are on disk and survive.
- **post:** read-only.

## What the script deliberately will not do

- Change anything without `--apply`, or run `--apply` without root.
- Continue after a failed check. The first failure ends the run, and later phases do not start.
- Touch the Docker family without a fresh backup, healthy containers, `live-restore` set to true, and a yes from a person. The `live-restore` setting in `/etc/docker/daemon.json` is what lets containers keep running while the daemon restarts; without it the script refuses.
- Reboot unless `/var/run/reboot-required` exists, `--reboot` was passed, and nothing failed in the run.
- Unhold, upgrade or hold `cloud-init`, ever.
- Upgrade the application, the compose stack, images or the database. That is `scripts/deploy.sh`.
- Take a secret on the command line or write one to a log.
- Restart services behind your back: apt runs with `NEEDRESTART_MODE=l`, so needrestart lists what needs a restart instead of doing it.

## cloud-init

`cloud-init` is held (`apt-mark showhold` lists it) and the script leaves it held. The reason for the hold was not recorded, and whether to release it has not been decided by the owner. Until it is decided, the script only reports the held package and its candidate version in P0, and nothing in any phase changes it.

`--include-cloud-init` exists so the decision can be acted on later by hand. In this version it only prints the manual steps (unhold, upgrade, check `cloud-init status --wait`, hold again) and runs none of them. Do not unhold it from the script, and do not unhold it at all until the owner has decided and the reason for the original hold has been found out.

## Related

- [VPS deployment runbook](DEPLOYMENT.md) for releases, backups and the health endpoints.
- [Container resource limits](container-resource-limits.md) for the memory and CPU ceilings that decide whether a container is unhealthy.
- [Production logs](production-logs.md) for where to look when a post-check fails.
