# Changelog

All notable changes to Jarvis. Versions follow [Semantic Versioning](https://semver.org/); every `v*` tag publishes the Docker image `ghcr.io/dommy1985/jarvis:<version>` (linux/amd64 + linux/arm64).

Upgrade order when a release touches the server–runner contract: server first, then the runner. Migrations under `db/migrations/` apply automatically when the server connects to the database.

## [Unreleased]

## [0.3.1] - 2026-12-10

### Added
- **Scroll forward through today's briefing (`avanti` / `next`)** (`jarvis/briefing.py`, `jarvis/planner.py`, `jarvis/server.py`, `locales/`). Write `avanti` (aliases `altre`, `prossime` in `it`; `next`, `more` in `en`) as a standalone Telegram reply to append the next batch of items without skipping or snoozing today's tasks:
  - Promotes up to 3 unused, still-eligible reserves from `briefing_reserves` first (instant, zero model calls).
  - Once reserves are exhausted, asks the planner (`planner.plan_more`) for the next batch excluding all `task_id`s already in today's `briefing_items` (respecting `focus`, `available_hours`, `track_record`, and `daily_cap_usd` step-down), spilling any extra items and new reserves back into `briefing_reserves`.
  - Replies with only the newly appended items (always `proposed`, to be confirmed with `ok`) so long briefings never truncate the new batch. Server-only with zero DB migrations and no runner/n8n contract changes.

## [0.3.0] - 2026-12-09

### Added
- **Provider model resolution (`agy` `default` & floating aliases)** (`jarvis/providers/base.py`, `jarvis/providers/agy.py`, `runner/runner.py`). Added optional `Provider.list_models_cmd()`, `parse_models()`, and `resolve_model()` hooks. On `agy`:
  - `model: default` omits `--model` across execute/plan/review/structured/probe commands (and maps quota buckets fail-open to `gemini-*`).
  - Unambiguous floating aliases (e.g. `carbon-high`, `carbon-medium`, `claude-sonnet-high`) resolve against `agy models` to the highest numeric version available; ambiguous aliases (e.g. bare `carbon`) and retired slugs fail fast in preflight with the available models list instead of guessing.
  - When a floating alias resolves to a new slug (e.g. across server-side upgrades even without a CLI version bump), the runner re-probes the new slug, updates the preflight cache, and the server sends an informational Telegram notice (`preflight.model_changed_head` / `preflight.model_changed_line`). Zero DB migrations; backward-compatible with older servers/runners.

### Fixed
- **`agy` probe and run JSON error reporting** (`jarvis/providers/agy.py`). `parse_probe()` now reads `data.get("error") or data.get("response")` (preventing blank `agy: ERROR:` preflight alerts when CLI JSON returns `"error"`), and `parse_output()` reports `status == "ERROR"` payloads clearly without changing normal exit-0 `SUCCESS` parsing.

## [0.2.0] - 2026-12-09

Upgrade order: deploy the server first so `0018_run_cost.sql` runs automatically (creating a pre-migration snapshot first), then update the runner.

### Added
- **Hang watchdog for streaming agents** (#16, #46). Tracks stdout/stderr output activity for providers with `streams_output` (`claude`, `agy`); if an agent produces no output for `runner.agent_idle_minutes` (default `20`, `0` disables), the runner terminates the process group and fails the run with step, idle duration, and the `go N` resume hint.
- **Startup & hourly model preflight** (#17, #44). Probes configured executors in an empty temp directory at runner startup and hourly when idle, caching passing probes in `~/.jarvis/preflight-cache.json` keyed by `(cli, version, model)`. Failing executors are reported to `/runner/preflight` (2h TTL, per-runner), avoided via fallback, and trigger a single masked Telegram notice.
- **Cost tracking and budget caps per run kind** (#18, #45). Added `cost` and `max_budget` provider capabilities (`claude` parses `total_cost_usd`/tokens and enforces `--max-budget-usd`; subscription CLIs without them are skipped), `runs` cost/token columns (`0018_run_cost.sql`), optional `budget:` config (`max_budget_usd` per kind `execute`/`plan`/`review`/`realign`, plus `daily_cap_usd` + `cheaper_executor` planner step-down), and yesterday's spend line in the briefing when `> 0`.
- **Pre-migration SQLite snapshots** (#19, #40). Before applying pending migrations on a disk database, `jarvis.db.migrate()` creates an atomic `VACUUM INTO` snapshot in `<db_dir>/snapshots/pre-<migration>.db` (retaining the last 5).
- **Remember permission denials across attempts** (#21, #42). The runner extracts denied tool calls (`permission_denials` from Claude `stream-json` `result`, `denied_actions` from `agy`) at the end of execution/repair runs and sends them via `permission_denials` on `/runner/update`. The server masks and stores them at the tail of `run_log` (no DB migration) and passes them via `denied_tools` on `/runner/claim` for `go N`, `repair`, and `fallback` (excluding read-only `plan` and `review` runs, and resetting after an approved merged PR), adding a localized note to the prompt so the agent does not retry the refused commands.
- **Planner outcome track record & weekly briefing summary** (#22, #43). Feeds recent per-executor/model run and PR outcome counts (`track_record`) to the morning planner prompt as data (omitted when empty) and adds a compact 7-day outcome summary line to the Telegram briefing.

### Security
- **Reject hidden Unicode in previews** (#20, #41). GitHub command interpretation/validation/preview (`jarvis/commands.py`) and plan previews/approval/revision (`jarvis/runs.py`) now detect and refuse payloads containing bidi controls (`U+202A`–`U+202E`, `U+2066`–`U+2069`) or Unicode tag characters (`U+E0000`–`U+E007F`), including subdivision flag emoji that rely on tag characters. Plan notifications replace tainted previews with a localized refusal notice and block `approve`.

### Migrations
- `0018_run_cost.sql` (adds `cost_usd`, `input_tokens`, `output_tokens` to `runs`).

## [0.1.11] - 2026-12-09

### Added
- **Optional pluggable classifier for PR feedback** (#38, #39). Added `jarvis/classifier/` with a stdlib-only TypeSafe AI Jev backend (`typesafe_jev`, `TYPESAFE_API_KEY`). Off by default and opt-in per project (`classifier: true` plus `classifier:` config). Supports `shadow` (default, log-only) and `filter` modes to suppress non-actionable PR comments while preserving CI failures, caching decisions in `runs.feedback`, capping calls per tick fail-open, and surfacing an advisory `prompt_injection_signal` warning for trusted/bot comments. Server-only with zero DB migrations.

## [0.1.10] - 2026-11-26

### Fixed
- **Submodule pinned to an orphaned commit** (#36, #37). When the app pointed its submodule at a commit that is no longer on any origin branch (squash merge, branch deleted), a submodule task branched from it and its PR carried the already-merged pre-squash commits. For the task's own submodule the runner now moves it to `origin/<default>` before the agent starts and notes it in the PR. Nothing changes for a pointer on a live branch or a tag, a shallow clone, or when git fails.

## [0.1.8] - 2026-11-02

### Added
- **Parallel runs** (#24, #27). `runner.max_parallel` (default 1) lets the runner execute several unrelated runs at once. The server starts the oldest queued run that does not conflict with a running one: same project or submodule family, a project with `parallel_safe: false`, the same CLI when the provider is not `concurrent` (Copilot), the same CLI when it was rate limited in the last minutes, or the same parent PR. `queue` on Telegram shows why a run waits.
- **Planner dependencies and stacked PRs** (#25, #28). The planner may mark that an item needs the code of an earlier one (`depends_on`, shown as "⛓ after N"). The dependent run waits while the other is queued or running, then starts on its branch (`agent/<id>`) with a draft PR stacked on it, or waits for the merge if that PR touches a submodule. A failed or never-started dependency does not block and the owner is notified. When the PR below merges, Jarvis proposes `repair N`, which rebases the stacked PR onto the normal base and retargets it.
- **`go 1 3 together`** (#25). Groups runs that ignore the dependency and same-project rules; `parallel_safe: false` and non-concurrent CLIs still apply.
- **Mailbox between active runs** (#26, #29). With `max_parallel > 1` each executor gets `jarvis-msg` (`peers`, `send`, `ask`, `reply`, `inbox`) to ask another running agent about its task. A local proxy on 127.0.0.1 with a per-run token forces the sender and strips secrets; messages are stored in `run_messages`, written to both runs' logs, limited in size and count, and always framed as untrusted data. Claude receives unread messages after each tool through a PostToolUse hook; other CLIs poll as the prompt says.

### Changed
- The runner sends the runs it is still executing with each claim, so only missing runs are treated as orphans. An old runner keeps one run at a time, and so does a new runner with an old server.
- Runner internals: one thread per run, locks on the API, pending file, SSH tunnel and per-repo git state, git auto-gc off in worktrees. SIGTERM stops running jobs as failed (worktree kept); the launchd/systemd stop timeout is 180 s.
- `stop`, `log` and `follow` without a number ask which run when more than one is active.
- Locale is per context (`i18n.using()`), safe across threads.

### Migrations
- `0015_parallel.sql`, `0016_run_messages.sql`.

### Known limits
- Inbox messages are marked read on the server: a proxy call that times out can lose them.
- A dependency whose plan is still only proposed blocks the dependent run.
- A stacked PR whose base PR is closed without merging is not flagged.

## [0.1.7] - 2026-10-30

### Added
- **`N skip` replaces the item** with a reserve the planner proposed (up to 5) and snoozes the task for `planner.skip_snooze_days`. After `planner.skip_ask_after` skips Jarvis suggests `N never` (or closing the GitHub issue).
- **`N never`** drops a task from planning until it is added by hand.

### Fixed
- Ingest: the last open task of a complete source was never closed when the snapshot had no tasks (`NOT IN (NULL)`).
- Runner: an unreadable line in `pending-updates.jsonl` no longer blocks delivery; it moves to `.bad` and the file is rewritten atomically.

### Migrations
- `0014_skip_memory.sql`.

## [0.1.6] - 2026-10-29

### Added
- Queuing a run with `go` assigns the GitHub issue to the owner (only on repos under `commands.write_owners`).
- `close_issue` GitHub command, and a prompt to close the issue after the run's PR merges.

### Fixed
- Unused import in `runs.py` (ruff F401) that failed CI.

## [0.1.5] - 2026-10-22

### Fixed
- A run left `running` after a runner restart blocked the queue for `stale_hours` with no message. It now fails at the next claim, the item goes back to approved, and Telegram tells where it stopped and offers `go N`, `go N note:` and `go N plan`. The runner claims only after delivering every pending outcome.

## [0.1.4] - 2026-10-22

### Added
- Agent questions to the owner (#8). Plan mode highlights the plan's open questions on Telegram and suggests `revise N <answer>`; an execution run that ends without changes because it needs clarification sends a Telegram notice that the agent made no changes and asks for clarification.
- `go N note: <text>` passes instructions to the agent; the note follows `approve`, `revise` and quota retries.

### Migrations
- `0013_owner_note.sql`.

## [0.1.3] - 2026-10-22

### Fixed
- Antigravity (`agy`): waiting and command notification lines no longer end up in PR descriptions and repair comments (#7).
- `install-runner.sh`: waits for the LaunchAgent to unload and retries the bootstrap ("Bootstrap failed: 5"), with a hint when it still fails.

## [0.1.2] - 2026-10-21

### Changed
- Plans on Telegram are readable: links to local files and absolute worktree paths are stripped, headings and bold are rendered, and the plan prompt asks for short single-line points.

### Docs
- Article about the project and animated architecture diagram in the README.

## [0.1.1] - 2026-10-20

### Changed
- Docker image built for linux/amd64 and linux/arm64 (v0.1.0 was amd64 only).

## [0.1.0] - 2026-10-20

First public release: a self-hosted assistant that collects your tasks (GitHub, optionally Jira), proposes each morning what to do and with which AI coding CLI, and runs the approved tasks in git worktrees ending in draft PRs, driven from a Telegram topic.

- Providers for Claude Code, Antigravity (`agy`) and GitHub Copilot CLI behind one interface, with ordered fallbacks on quota or missing CLI.
- Planner and GitHub commands work with any provider.
- English by default, Italian built in (`owner.locale`).
- One machine or split mode (server on a VPS, runner on a laptop over an SSH tunnel); macOS LaunchAgent and Linux systemd unit for the runner.
- Cross-review by a different model family before the draft PR, optional read-only plan first.

[Unreleased]: https://github.com/dommy1985/Jarvis/compare/v0.1.10...HEAD
[0.1.10]: https://github.com/dommy1985/Jarvis/compare/v0.1.9...v0.1.10
[0.1.8]: https://github.com/dommy1985/Jarvis/compare/v0.1.7...v0.1.8
[0.1.7]: https://github.com/dommy1985/Jarvis/compare/v0.1.6...v0.1.7
[0.1.6]: https://github.com/dommy1985/Jarvis/compare/v0.1.5...v0.1.6
[0.1.5]: https://github.com/dommy1985/Jarvis/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/dommy1985/Jarvis/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/dommy1985/Jarvis/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/dommy1985/Jarvis/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/dommy1985/Jarvis/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/dommy1985/Jarvis/releases/tag/v0.1.0
