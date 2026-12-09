# Architecture

Jarvis proposes, you decide. No irreversible action happens without your approval.

## Components

**Server (`jarvis/`)** runs in Docker, next to n8n. A stdlib HTTP server over SQLite, no public port. It owns:

- the **planner**: one model call per morning that turns your open tasks into a briefing (what to do, with which executor, how long it needs of your attention). It sees only open, *eligible* tasks, plus a compact `track_record` summary of recent per-executor/model run and PR outcomes when available (as historical data, not rules), and returns JSON that is validated against a schema;
- the **briefing and command handling**: your Telegram replies (`ok`, `2 haiku`, `hours 4`, `go 3`, `approve 5`, ...) are parsed deterministically, with no model involved;
- the **GitHub commands**: free-text requests ("open an issue on my-app: new logo", "close issue on my-app: 12") are translated by a model into validated actions (create issue, add to project, set status, assign, close issue), previewed, and executed only after you confirm; new issues are assigned to the owner by default, and unassigned issues are automatically assigned when queued with "vai";
- the **queue and dispatcher** (deterministic): runs, fallback between executors, notifications, outcomes of the PRs opened by runs.

**n8n** does what it is good at: ingest from GitHub and Jira on a cron, the morning trigger, and the Telegram webhook that forwards your replies to the server. The workflows are in `n8n/workflows/` (credentials are not exported).

**Runner (`runner/`)** runs on a machine that has your repos and your logged-in CLIs. It pulls the queue from the server (`/runner/*` routes with their own token), and for each run: creates a git worktree on `agent/<id>`, copies local files you list, runs setup, starts the agent, builds and tests, collects the diff, asks a model from another family for a read-only review (one fix round for serious problems), pushes the branch and opens a **draft PR**. It reports progress, log lines and quota events back. The runner executes up to `runner.max_parallel` runs at once (default 1), one thread each, and every claim lists the runs it is still executing. The server starts a queued run only if it does not conflict with a running one (same project or submodule family, a project marked `parallel_safe: false`, the same CLI when its provider lacks the `concurrent` capability, a CLI that just hit a rate limit in another run, or the same parent PR). A run that is `running` on the server but missing from the runner's list means the runner restarted or crashed: the server fails that run at once, tells you on Telegram which step it stopped at and how to resume (`go N`, `go N note: ...`, `go N plan`). There is at most one runner per id (`JARVIS_RUNNER_ID=mac|vps`, default `mac`): orphan detection is per runner, so a runner never fails the other's runs. **Mac + VPS.** Where a run executes is decided by the run override (`go 4 vps` / `go 4 mac`), then the project's `target` (`mac` by default, `vps`, or `auto`). A run with target `auto` is claimed by the Mac, or by the VPS runner when the Mac has not asked for work for `runner.failover_after_minutes` (default 5). Only queued runs move: a run already `running` on the Mac stays the Mac's until `stale_hours` expires. `max_parallel` is one limit shared by both runners. The VPS runner runs in an isolated container (no n8n secrets, no shared shell) with the toolchain of the projects you enable on it, finds checkouts at each project's `vps_path`, and reaches the server on the internal network; heavy native builds (Android, Gradle) stay on the Mac. The runner claims only after delivering every pending outcome.

**Dependencies.** The planner may mark that an item needs the code of another item of the day (`depends_on`, shown as `⛓ after N`). The dependent run waits while the other is queued or running; once the other has an open PR it starts **stacked** on that branch (`agent/<id>`), and its PR targets it. If the other PR also touches a submodule, the dependent run waits for the merge instead. A dependency that failed or was never started does not block: the run starts from the normal base and you get a notice. When the PR below is merged Jarvis proposes `repair N` for the stacked one, which rebases it onto the normal base (`git rebase --onto`, force-with-lease on its own branch only) and retargets the PR. **Mailbox.** With `max_parallel` > 1 each executor gets `jarvis-msg` (peers, send, ask, reply, inbox) to ask another running agent something that belongs to its task. The runner proxies it on `127.0.0.1` with a per-run token, forces the sender, strips secrets, and the server stores the messages (`run_messages`) and writes them in both runs' logs. Received messages are always framed as untrusted data from another automated agent, never as owner instructions. `ask` waits at most ~90 s and cross waits are rejected.

`go 1 3 together` puts runs in a group that ignores both the dependency and the same-project rule (never `parallel_safe: false` or a non-concurrent CLI).

**Providers (`jarvis/providers/`)** hide the differences between CLIs. A provider builds the command lines (execute, read-only plan, review, structured answer) and parses the output, including quota and login errors. The registry maps the `cli:` field of an executor to a provider. Server and runner share this code, so the runner's checkout must contain `jarvis/`.

**Classifier (`jarvis/classifier/`)** is an optional, server-only, pluggable decision layer (currently supporting `typesafe_jev`, a paid per-token HTTP API authenticated via `TYPESAFE_API_KEY` over stdlib HTTP). It is off by default and requires explicit opt-in both in `classifier:` config and per project (`classifier: true`): when enabled, masked PR comment text (`redact.mask()`) leaves the server to `https://api.typesafe.ai`. On PR outcomes it starts in `shadow` mode (logging scores without altering Telegram notifications or repair behavior) and can be switched to `filter` mode to drop non-actionable comments (surfacing a footnote when other items remain); any error, timeout, or per-tick cap overflow fails open. Classifier calls run alongside GitHub polling under the server DB lock, so `timeout_seconds` (default 2s) and `max_calls_per_tick` (default 5) are kept tight. Its `prompt_injection_signal` evaluates only comments from `TRUSTED` authors and bots (untrusted authors are already excluded by `outcomes.py`) and acts strictly as an advisory heuristic warning, not a fail-closed security boundary.

## Flow

1. n8n ingests tasks; the server normalizes them into SQLite.
2. The planner writes the briefing (informed by recent per-executor track record when non-empty); it is posted in the Telegram topic with a compact 7-day outcome summary line when recent runs exist.
3. You confirm or change it. You can ask for a focused briefing once (`briefing on my-app`). When you skip an item (`3 skip`) the planner's first reserve (a runner-up that did not fit the hours) takes its place, to be confirmed, and the skipped task is not proposed again for `planner.skip_snooze_days` days; after `planner.skip_ask_after` skips Jarvis suggests `3 never`, which drops it from planning until you add it by hand.
4. `go N` queues approved items. You can pass instructions or clarifications with `go N note: <instructions>`. For delicate tasks `go N plan` first runs a read-only planning run; any open questions are highlighted on Telegram so you can reply with `revise {id} <reply>`, then you approve, revise or discard the plan. If an agent stops without changes because it needs clarification, Jarvis sends a dedicated notification proposing `go {pos} note: <clarification>`.
5. The runner executes; `log` and `follow` show the agent's actions as it works.
6. Cross-review by the other model family, one fix round, build and tests again.
7. Draft PR (two linked PRs if the work touches a configured submodule).
8. The server watches the PR (merged, closed, review comments, red CI) and records the outcome. If a PR merges and the linked issue is still open, it asks on Telegram if you want to close it. If a PR gets review comments or fails CI it proposes `repair N`; it never starts on its own.

## Choosing an executor

Priority: your override on Telegram > project rule (`override`) > the planner's proposal > fallback. If the chosen executor is out of quota or its CLI is not installed on the runner machine, the run restarts with the first executor of its `fallbacks` list that was not tried and is not currently avoided. Providers with a usage command (`quota` capability) are checked before a run starts; for the others the server avoids a provider for the reset time reported in its last rate-limit message (default one hour). When the list is exhausted the run stays failed and you are told.

## Data

SQLite (`db/schema.sql` plus numbered migrations): tasks, briefings and items, runs, run log, quota events, GitHub commands, PR outcomes. Before applying pending migrations on a disk database, `jarvis.db.migrate()` creates a `VACUUM INTO` snapshot in `<db_dir>/snapshots/pre-<migration>.db` (keeping the last 5). Back it up by copying with SQLite's backup API (`scripts/backup-jarvis-db.sh` in the original deployment); the WAL files must not be copied by hand.

## Guardrails

- Agents never push; only the runner pushes `agent/<id>` branches and it blocks commits that include files that look like secrets.
- Only tasks you created or labelled (`eligible_label`) are eligible, which protects against prompt injection in ticket text. The ticket text reaches the agent delimited as data.
- Agents get shell access only for the project's own commands and read-only git, depending on the provider's permission model.
- GitHub writes from Telegram need a preview and your confirmation, are limited to `commands.write_owners` and to repos listed in the configuration, and there is no delete action.
- The Telegram handler accepts messages only from the configured user id, in the configured group and topic.
- Secrets live in `.env` and `runner.env`.

## Versioning of the server/runner contract

The runner and the server are deployed separately. New fields are added, not renamed; the runner supplies defaults for fields an older server does not send. When a release needs a migration, deploy the server first (migrations run on connect), then the runner.

- **Permission denials (`permission_denials` / `denied_tools`).** At the end of an execution or repair run, the runner extracts denied tool calls (`permission_denials` in Claude's `stream-json` result, `denied_actions` in `agy`) and sends them in `POST /runner/update` as an optional `permission_denials` list (masked and capped). The server sanitizes, masks, and stores them at the tail of `run_log` (subject to `LOG_PER_RUN` and `LOG_KEEP_DAYS` retention, with no DB migration). On subsequent `go N`, `repair`, or `fallback` claims (`POST /runner/claim`), the server attaches previous denials (since the last approved merged PR for the task, excluding read-only `plan` and `review` runs) as an optional `denied_tools` list so the runner warns the agent not to retry them.
