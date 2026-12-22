# Container resource limits and the capacity review

Every long-running service in the production stack has a memory ceiling, set in `docker-compose.yml` and the prod overlay `docker-compose.prod.yml`. This page lists those ceilings, records what the 2026-12-22 review found, and gives a short runbook for repeating that review as the number of users grows.

Browser capacity is a separate question. `SE_NODE_MAX_SESSIONS`, the Selenium node count and the Chrome memory budget are sized in [Selenium Grid](SELENIUM_GRID.md) and [VPS scaling & concurrency plan](scaling-plan.md), and a test (`tests/unit/app/test_selenium_capacity.py`) keeps them honest. Nothing here changes that sizing.

## How the limits are set

Limits are written as `deploy.resources.limits` (`memory` and `cpus`) on each service. No service sets `mem_limit` or `memswap_limit`, so Docker applies its default for swap: the container may use up to twice its memory limit in RAM plus swap combined. A 1 GiB limit therefore means up to 2 GiB of RAM plus swap, and raising `memory` raises that combined ceiling in step. This is why the review below never needs a separate swap setting per container.

Two limits can be overridden from the box's `.env`: `LITELLM_MEM_LIMIT` and `LITELLM_CPU_LIMIT`. Flower's retained history is tuned with `CELERY_FLOWER_MAX_TASKS` (default 10000, read by `compose/local/celery/flower/start-no-wait`). None of these has to be present in `.env`.

The prod overlay repeats the memory value for `flower` and `litellm`, so a change to either has to be made in both files: `docker-compose.yml` for the base value, `docker-compose.prod.yml` for what production actually runs.

## Current limits

This table is the effective configuration of the production topology (base file, prod overlay and the Grid overlay), as rendered by `docker compose ... config`. `selenium-chrome` is the standalone browser that the Grid topology parks behind a profile; it only runs on the documented rollback path.

| Service | Memory limit | CPU limit | Notes |
|---|---|---|---|
| `web_app` (nginx edge) | 128 MiB | none | Routes to the blue or green API |
| `web_api_blue` | 2 GiB | 2 | Warm standby or live, swapped by `scripts/deploy.sh` |
| `web_api_green` | 2 GiB | 2 | Same |
| `celery_worker` | 4 GiB | 3 | Reserves 1 CPU |
| `celery_worker_selenium` | 2 GiB | 1 | Reserves 0.5 CPU |
| `celery_worker_selenium_prepost` | 2 GiB | 1 | Reserves 0.5 CPU |
| `celery_worker_selenium_outreach` | 2 GiB | 1 | Reserves 0.5 CPU |
| `celery_worker_selenium_content` | 2 GiB | 1 | Reserves 0.5 CPU |
| `celery_beat` | 1 GiB | none | |
| `flower` (container `celery_flower`) | 1 GiB | none | Raised from 512 MiB on 2026-12-22 |
| `redis` | 1 GiB | none | Broker and result backend |
| `mysql` | 2 GiB | none | |
| `litellm` | 2 GiB | 2.5 | Raised from 1500 MiB on 2026-12-22 |
| `proxy-forwarder` | 256 MiB | 0.5 | |
| `cloudflared` | 256 MiB | none | |
| `selenium-hub` | 512 MiB | 0.5 | Routes only, runs no browser |
| `selenium-node-chrome` | 1536 MiB each | 1 each | Eight replicas; sized in the Grid docs |
| `selenium-node-debug` | 3 GiB | 2 | Probe and Selenium MCP browser, off the session pool |
| `selenium-chrome` (standalone, rollback only) | 8 GiB | 8 | Not started under the Grid topology |
| `flyway` | none | none | One-shot migration job, exits when done |

The limits add up to roughly 39 GiB, which is more than the 31 GiB of RAM on the box. That is intentional: a limit is a ceiling for one container, not a reservation, and the containers do not all peak together. The measured usage, not the sum of ceilings, is what the review below watches.

## Findings from the 2026-12-22 review

Measured on the production VPS (31 GiB RAM, 22 GiB available, 4 GiB swap file). The host itself was under no pressure, and no container had been OOM-killed in the previous 14 days. Two containers were squeezed against their own limits.

**`celery_flower` at 512 MiB.** The cgroup showed `memory.current` at 511 MiB and `memory.swap.current` at 340 MiB, with the `max` counter in `memory.events` at 120,446. The container was marked `unhealthy`, and the host showed a sustained 12 to 17 MB/s of swap traffic in and out with 9 to 11% iowait. After a reboot Flower filled about 850 MiB of RAM plus swap in roughly 36 minutes. That growth rate means the history it keeps is unbounded in practice: Flower's own default is to remember up to 100,000 task events, and nothing in our start script lowered it.

The fix has two parts. The memory limit is now 1 GiB, which gives a combined RAM-plus-swap ceiling of 2 GiB. And `start-no-wait` (and the older `start` script) now passes `--max_tasks`, defaulting to 10000 and overridable with `CELERY_FLOWER_MAX_TASKS`. The value 10000 is a judgement, not a measurement: it is one tenth of Flower's default, which keeps plenty of recent task history for debugging while cutting the largest in-memory structure by an order of magnitude. After the next deploy, take a fresh reading with the runbook below. If Flower's `memory.current` still climbs towards its limit, lower `CELERY_FLOWER_MAX_TASKS` rather than raising the limit again.

Two Flower settings were deliberately left alone. `--purge_offline_workers` is not passed, because [the Celery and Flower guide](celery-flower-guide.md) explains that a worker that is really down should stay visible as offline, and since node names were pinned (#1869) the worker list no longer grows with each deploy. The persistent state file (`FLOWER_PERSISTENT=True` in prod, `/data/flower.db` on the `flower_db` volume) is unchanged.

**`litellm` at 1500 MiB.** `memory.current` was 1489 MiB, 99% of its limit, and the `max` counter stood at 80. It was not thrashing the way Flower was, but it was running on the edge, so the limit is now 2 GiB. LiteLLM runs several gunicorn workers (`LITELLM_NUM_WORKERS`, default 3), and its memory grows with them.

Everything else had headroom.

## Review runbook (about two minutes)

Run this on the box, as a user that can use Docker and read `/sys/fs/cgroup`. It only reads; it changes nothing. Do it monthly, and after any release that adds users or adds a Celery lane.

**1. Per-container memory counters.** This prints one line per running container: current memory, swap in use, the limit, how many times the container hit its limit (`max`) and how many times the kernel killed a process in it (`oom_kill`).

```bash
for id in $(docker ps -q); do
  name=$(docker inspect -f '{{.Name}}' "$id" | tr -d /)
  full=$(docker inspect -f '{{.Id}}' "$id")
  d=/sys/fs/cgroup/system.slice/docker-${full}.scope
  [ -d "$d" ] || { echo "$name: no cgroup at $d"; continue; }
  cur=$(( $(cat "$d/memory.current") / 1048576 ))
  swp=$(( $(cat "$d/memory.swap.current") / 1048576 ))
  lim=$(cat "$d/memory.max")
  [ "$lim" = max ] || lim=$(( lim / 1048576 ))
  max=$(awk '$1=="max"{print $2}' "$d/memory.events")
  oom=$(awk '$1=="oom_kill"{print $2}' "$d/memory.events")
  echo "$name cur=${cur}MiB swap=${swp}MiB limit=${lim}MiB max_events=${max} oom_kill=${oom}"
done
```

The counters count since the container last started. A large number is not alarming on its own; what matters is whether it is still rising. Run the loop twice, a minute apart, or compare with the previous month's figures. The cgroup path above is the systemd layout (`system.slice/docker-<id>.scope`); if a container reports no cgroup, check the path with `systemd-cgls` before assuming the container is healthy.

**2. Host swap traffic, pressure and memory.**

```bash
vmstat 1 5
cat /proc/pressure/memory
free -h
journalctl -k | grep -i oom
```

In `vmstat`, look at the `si` and `so` columns (swap in and out, in KB per second). In `/proc/pressure/memory`, the `some` and `full` lines show how long tasks have waited on memory; look at `avg60` and `avg300`. `journalctl -k | grep -i oom` lists kernel OOM kills; "Memory cgroup out of memory" means a container hit its own limit, while "Out of memory: Killed process" with no cgroup named means the whole host ran out.

## How to read the numbers

These thresholds are rules of thumb from the 2026-12-22 review, not measured limits. Adjust them if you have better evidence.

| What you see | What it means | What to do |
|---|---|---|
| One container's `max_events` rising between readings and its `swap` above zero | The container is thrashing against its own limit | Raise that container's memory limit (50% to 100%) in both compose files. Leave host swap alone. |
| `oom_kill` above zero for a container | A process in it was killed at its limit | Raise its limit now, then look for a leak or an unbounded cache, as with Flower |
| `cur` steady near the limit but `max_events` flat and `swap` zero | Tight, but not hurting yet | Note it; recheck next review |
| `si`/`so` non-zero in all five `vmstat` samples while `free -h` shows plenty available | Swap traffic is coming from one squeezed container, not the host | Find the container with step 1 and fix its limit |
| `free -h` available memory low (under about 2 GiB) or host swap more than half used, or host-level OOM kills in the journal | The host is short of memory | Only now consider a bigger swap file or more RAM; first check whether a single container is the cause |
| `/proc/pressure/memory` `full` above zero for a sustained period | Real stalls from memory pressure | Treat as the row above, and find who is paying with step 1 |

Host swap (a 4 GiB file) is enlarged only when free swap runs short or the host itself suffers OOM kills. Swapping that is confined to one container's limit is fixed by that container's limit, not by more host swap, because extra host swap just lets the squeezed container thrash for longer.

After changing a limit, apply it with the normal release flow (`docs/DEPLOYMENT.md`), update the table above, and take one fresh reading a day later to confirm the `max_events` counter has stopped rising.
