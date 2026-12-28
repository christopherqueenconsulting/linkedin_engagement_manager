# Host crons — inventory and the deployed-tag rule

Every scheduled job that runs on the VPS host (not in Celery beat), for both users, and which
revision of the repo each one executes. Issue #2109.

## The rule: a host cron runs the DEPLOYED tag

`scripts/` is not baked into the image, so a host cron executes whatever checkout its crontab line
names. Those checkouts are ordinary clones nobody pulls: on 2026-09-24 `perf_snapshot.sh` and
`weekly_sdui_drift_check.sh` ran from the dev checkout `/home/lem/linkedin_engagement_manager`,
31 commits behind `main`. A fix could merge, ship in a release and still never reach the cron
that needed it — #2085 was one instance, and #2086 pinned only that one sweep's probe.

So every `lem` cron that runs a repo script goes through **`scripts/run_at_deployed_tag.sh`**:

1. reads the tag `scripts/deploy.sh` last converged prod onto — `/opt/lem/.last_good_tag`;
2. `git fetch --tags`, then adds a **fresh detached worktree** of that tag;
3. runs the script from it with the caller's cwd and arguments, exporting `LEM_DEPLOYED_TAG`;
4. removes the worktree on exit and propagates the script's exit code.

It **fails closed**: an unreadable, malformed or unresolvable tag, or a script that does not exist
at that tag, runs nothing and exits 1. Every run logs `run <script> at <tag> (<sha>)` to
`/home/lem/logs/run_at_deployed_tag.log`, so which revision did the work is readable afterwards.

The wrapper cannot pin itself — cron executes the clone's copy. It is small and changes rarely; a
copy that differs from the deployed tag logs a `WARNING` every run. `git -C /home/lem/cron-runner/repo
pull` clears it.

The clone is **`/home/lem/cron-runner/repo`**, a dedicated clone of the repo. Only its tags and
worktree list ever change; its working tree is never reset or checked out, and it is not the dev
checkout, so `worktree_cleanup.sh` never sees the per-run worktrees.

### Why the tag and not `origin/main`

The jobs talk to the running stack — they `docker exec` into its containers, read its DB, pipe a
probe into its Selenium worker. The tag is the revision that stack is built from, so the script
and the image agree. `origin/main` can be up to one release window (~6h, `docs/zero-downtime-deploys.md`)
ahead of it; the older `model-check` / `li-version-check` / `error-issues-cron` wrappers reset to
`origin/main` for that reason alone and are superseded. Jobs that open PRs against `main`
(`weekly_model_check.sh`, `weekly_linkedin_version_check.sh`) still branch from `origin/main`
internally — only the orchestration runs at the tag.

`weekly_sdui_drift_check.sh` defaults its probe ref to `$LEM_DEPLOYED_TAG` when wrapped, so the
probe matches the image it is piped into (it was `origin/main` under #2086; run by hand it still is).

## Inventory

### `lem` (`crontab -l` as lem)

| Schedule (UTC) | Job | Revision |
|---|---|---|
| `30 23 * * *` | `scripts/perf_snapshot.sh` → `/home/lem/perf-tracking/metrics.jsonl` (count reads: #2431) | deployed tag |
| `40 6 * * 1` | `scripts/weekly_sdui_drift_check.sh` (env `SDUI_PROBE_PROFILE_URL=…`) | deployed tag |
| `0 9 * * 0` | `scripts/weekly_model_check.sh` | deployed tag |
| `30 9 * * 0` | `scripts/weekly_linkedin_version_check.sh` | deployed tag |
| `30 8 * * *` | `scripts/error_to_issues.sh` | deployed tag |
| `0 10 * * 0` | `scripts/todo_to_issues.sh` | deployed tag |
| `0 7 * * 1` | `scripts/worktree_cleanup.sh`, cwd `/home/lem/linkedin_engagement_manager` | deployed tag |
| `*/15 * * * *` | `/home/lem/agent-pipeline/tick.sh --failsafe` | **not a repo script** — the pipeline install, deployed by its own path (`docs/agent-pipeline-v2.md`) |

`worktree_cleanup.sh` sweeps the repo it is **run in** (cwd), not the one it lives in, which is why
its line keeps the `cd` and the wrapper keeps the caller's cwd.

### `deploy` (`sudo crontab -u deploy -l`)

| Schedule (UTC) | Job | Revision |
|---|---|---|
| `0 3 * * *` | `cd /opt/lem && ./scripts/backup.sh >> logs/backup.log 2>&1` | deployed tag — `/opt/lem` **is** the checkout `deploy.sh` moves to each release tag |

## `LEM_NO_PUSH=1`: a job user with no GitHub credential

Off by default. It lets the `deploy` user run `weekly_model_check.sh` and
`weekly_linkedin_version_check.sh` without pushing. Nothing is pushed, no PR or issue is opened, and
the media benchmark loop is skipped.

**Set up, after the release that carries this is deployed** (an older tag ignores `LEM_NO_PUSH`):

1. Give `deploy` its own clone, `/home/deploy/cron-runner/repo`, owned by `deploy`. Never give
   `deploy` write access to a `.git` that another user runs git in (hooks and config there run as
   that user).

   ```sh
   sudo -u deploy git clone https://github.com/christopherqueenconsulting/linkedin_engagement_manager.git /home/deploy/cron-runner/repo
   ```

2. Give `deploy` a Python with the project and dev dependencies (the version check runs pytest):
   `sudo -u deploy bash -c 'cd /home/deploy/cron-runner/repo && poetry install'`, then put its
   `bin/python` path (`poetry env info -p`) in `LEM_PYTHON`.
3. `deploy` needs `docker`, read and write on `/opt/lem/.env` and `/opt/lem/.litellm/config.yaml`
   (and their directories, for the backups), and a state directory the PR opener can read and clean:
   `/home/deploy/weekly-checks`.
4. Back up and edit the crontab (`sudo crontab -u deploy -l > deploy-crontab.bak`, then
   `sudo crontab -u deploy -e`), replacing `<python>`:

   ```
   0 9 * * 0 LEM_NO_PUSH=1 LEM_NO_SUDO=1 LEM_PYTHON=<python> MODEL_CHECK_DIR=/home/deploy/weekly-checks CRON_PIN_LOG=/home/deploy/weekly-checks/pin.log /home/deploy/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/weekly_model_check.sh
   30 9 * * 0 LEM_NO_PUSH=1 LEM_NO_SUDO=1 LEM_PYTHON=<python> LI_VERSION_CHECK_DIR=/home/deploy/weekly-checks CRON_PIN_LOG=/home/deploy/weekly-checks/pin.log /home/deploy/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/weekly_linkedin_version_check.sh
   ```

5. Prove the `deploy` setup before touching `lem`. Each command must succeed:

   ```bash
   sudo -u deploy <python> -m pytest --version
   sudo -u deploy test -w /opt/lem/.env && sudo -u deploy test -w /opt/lem/.litellm/config.yaml && echo writable
   sudo -u deploy env DRY_RUN=1 LEM_NO_PUSH=1 LEM_NO_SUDO=1 LEM_PYTHON=<python> LI_VERSION_CHECK_DIR=/home/deploy/weekly-checks CRON_PIN_LOG=/home/deploy/weekly-checks/pin.log /home/deploy/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/weekly_linkedin_version_check.sh
   sudo tail -n 20 /home/deploy/weekly-checks/pin.log /home/deploy/weekly-checks/li_version_check.log
   ```

   `pin.log` must name the deployed tag with no `ERROR`, and `li_version_check.log` must end with a
   `done` line or `nothing to do`. A wrapper failure sends no email, so do not skip this.
6. As `lem`, back up the crontab (`crontab -l > lem-crontab.bak`), then remove the same two jobs from
   it so they do not run twice.

Each saved file is also named in an alert email. They are in `/home/deploy/weekly-checks/findings/`:

| File | What it is |
|---|---|
| `auto-<name>-<UTC>.patch` | the commit the PR would have carried, for branch `auto/<name>` |
| `model-issues-<UTC>.json`, `provider-issues-<UTC>.json` | the plan to file issues from |

**Who and when:** the operator with a GitHub credential reads that directory after each Sunday run.
A model-swap patch must be merged before the next release, because `deploy.sh` resets `.litellm`
and would bring the retired model back.

**Both file kinds are untrusted input**: the job user can write them, and you act with a credential.

**Opening the PR.** In your own checkout, apply first and check what was actually committed. Run the
first block, then check, then run the second block only if every check passed.

```bash
git fetch origin \
  && git switch -C <branch> origin/main \
  && git am <patch> \
  && git rev-list --count origin/main..HEAD \
  && git log --format=fuller origin/main..HEAD \
  && git diff --no-renames --name-only origin/main..HEAD \
  && git diff origin/main..HEAD
```

Checks, all required:

- The count is `1`.
- The message is the job's own title and `Opened by scripts/weekly_...` text, nothing more. The
  message and author come from the untrusted patch and `--fill` publishes them: do not push if it
  holds issue-closing keywords, `BREAKING CHANGE`, `Release-As` or extra trailers.
- The diff changes no file mode, and every file is one of: `.env.example`,
  `src/cqc_lem/utilities/env_constants.py`, `.litellm/config.yaml`, `.litellm/model_upgrades.yaml`,
  `.litellm/ollama_catalog_snapshot.json`, `.litellm/provider_models_snapshot.json`,
  `.litellm/model_prices_snapshot.json`, `tests/unit/fixtures/ollama/tags.json`, or under
  `docs/model-benchmarks/`. Any other file: do not push. Keep the patch and check the `deploy`
  account and its crontab.

```bash
git push -u origin <branch> && gh pr create --base main --fill
```

If the push is rejected because an old `origin/<branch>` exists, run `gh pr list --head <branch>`.
With no open PR on it: `git push --force-with-lease -u origin <branch>`, then create the PR.

| Case | Do |
|---|---|
| `git am` fails on `auto/model-upgrade` or `auto/li-api-version` | Keep the patch: the live box is already changed, so no later run writes it again. `git am --abort`, then `git am --3way <patch>`, or make the change by hand in a PR. Delete the patch only after that PR merges |
| `git am` fails on any other branch | `git am --abort`, delete the patch; the next run rebuilds it from the repo |
| The change is already on `main` (`git am` says so, or the diff is empty) | `git am --abort`, delete the patch |
| Several patches for one branch | For `auto/model-benchmark` and `auto/media-benchmark` each is its own report: apply each. Otherwise apply the newest (by the UTC in the name) and delete the older ones once its PR merges |
| A release shipped before a model-swap patch merged | `grep -n '<retired model>' /opt/lem/.litellm/config.yaml`; if it is back, run the command below |

```bash
sudo -u deploy env LEM_NO_PUSH=1 LEM_NO_SUDO=1 LEM_PYTHON=<python> MODEL_CHECK_DIR=/home/deploy/weekly-checks CRON_PIN_LOG=/home/deploy/weekly-checks/pin.log /home/deploy/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/weekly_model_check.sh
```

**Filing from a plan.** Read every title and body first, and file nothing that is not a
model-catalog or provider finding: filed issues are labelled `agent:ready` under your name.

```bash
python -m json.tool <file>
python scripts/model_health_check.py --file-issues --plan-file <file>            # model-issues-*
python scripts/model_health_check.py --file-provider-issues --plan-file <file>   # provider-issues-*
```

Delete each file once it is handled.

**Rollback:** remove the two lines from the `deploy` crontab (or restore `deploy-crontab.bak`) and
put them back on `lem` without `LEM_NO_PUSH`.

## Install (owner, once)

```sh
git clone https://github.com/christopherqueenconsulting/linkedin_engagement_manager.git /home/lem/cron-runner/repo
crontab -l > /home/lem/logs/crontab.bak-$(date -u +%Y%m%d)
crontab -e
```

and replace the repo-script lines with:

```cron
30 23 * * * /home/lem/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/perf_snapshot.sh
40 6 * * 1 SDUI_PROBE_PROFILE_URL=https://www.linkedin.com/in/cassidydunn/ /home/lem/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/weekly_sdui_drift_check.sh
0 9 * * 0 /home/lem/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/weekly_model_check.sh
30 9 * * 0 /home/lem/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/weekly_linkedin_version_check.sh
30 8 * * * /home/lem/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/error_to_issues.sh
0 10 * * 0 /home/lem/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/todo_to_issues.sh
0 7 * * 1 cd /home/lem/linkedin_engagement_manager && /home/lem/cron-runner/repo/scripts/run_at_deployed_tag.sh scripts/worktree_cleanup.sh >> /home/lem/logs/worktree_cleanup.log 2>&1
```

Only after the release carrying `scripts/run_at_deployed_tag.sh` is deployed — before that, every
line refuses with `does not exist at <tag>`. The old `/home/lem/{model-check,li-version-check,
error-issues-cron}` clones can be removed once a week of runs shows up in the log.

## Verify

- `crontab -l` — every repo-script line starts with `/home/lem/cron-runner/repo/scripts/run_at_deployed_tag.sh`.
- `grep ' at v' /home/lem/logs/run_at_deployed_tag.log | tail` — each run names the tag in
  `/opt/lem/.last_good_tag` at the time.
- `tail -7 /home/lem/perf-tracking/metrics.jsonl` — `"margin"` is an object, not `null`, on every
  line. It was null on 48 of 63 lines because the block exec'd into `web_app`, the nginx front door
  with no python; it now targets the active `web_api_<color>` from `/opt/lem/.active_color`, and a
  null line records the container's last stderr line in `snapshot.log`.
- `tail -7 /home/lem/perf-tracking/metrics.jsonl` — the `d1` and `cumulative` counts are integers.
  A count may be `null`, and null means **unmeasured, never zero**: every line with a null count has
  a matching `engagement counts unavailable:` line in `/home/lem/perf-tracking/snapshot.log` naming
  the cause or the null fields (`grep 'engagement counts unavailable' snapshot.log | tail`). A
  query failure line also names the DB container (`${MYSQL_HOST}` from `/opt/lem/.env`, default
  `mysql_db`) and the first docker/mysql error the queries printed (`first error: …`); `.env`
  values are read as compose reads them — last assignment wins, quotes and a ` # comment` dropped.
  Rows from **2026-10-08 until the release carrying this null handling is deployed** are all-zero
  read failures, not measurements (posts_tracked was 61 on 2026-10-07), and from 2026-10-20 every
  count is null: exclude both from any series. Restoring the reads is tracked in #2431.
- Alert emails (`weekly_sdui_drift_check.sh`, `weekly_model_check.sh`,
  `weekly_linkedin_version_check.sh`, `error_to_issues.sh`, `triage_issues.sh`) had the same defect:
  each `alert()` exec'd python into `web_app` and swallowed the failure, so none ever sent (#2160).
  Every host cron that execs python now resolves its container through ONE helper,
  `active_api_container` in `scripts/lib/app_container.sh` (overridable per run with
  `APP_CONTAINER=`). A sent alert logs `alert emailed to <addr>` in that job's log; a line reading
  `No such container` or `executable file not found` means the resolution is wrong again.
  `weekly_linkedin_version_check.sh` also recreates that container, not `web_app`, on a version
  bump — its smoke test reads `LI_API_VERSION` off it, and the nginx edge has no `env_file`.
