# Changelog

## 0.8.0 — 2026-12-08

Speaks client protocol 3. Server-owned per-role worker board protocol (`taskmill-protocol`), bundled starter role playbooks, hardened `taskmill init`, and `taskmill-fa skill install`.

### Breaking

- **Client protocol bumped from 2 to 3:** requires a `taskmill-harness` server supporting protocol v3 (which serves `protocol_files` per agent in the fleet manifest). `taskmill-protocol` is now a reserved skill name — the client refuses to sync if a user-owned `taskmill-protocol` folder exists in `skill_path` (#103).
  - **Upgrade step:** Deploy a protocol-v3-capable `taskmill-harness` server first, and remove any custom `taskmill-protocol` directory from `skill_path` before upgrading.
- **`DEFAULT_SERVER_URL` changed from `http://localhost:8000` to `https://taskmill.dev`:** affects `taskmill init`, `taskmill-fa`, and `ClientSettings` when neither `server_url` nor `TASKMILL_URL` is configured (#105).
  - **Upgrade step:** For local-development or self-hosted setups without an explicit `server_url` in `config.yaml`, set `TASKMILL_URL=http://localhost:8000` (or pass `--server-url http://localhost:8000`) when running `taskmill init` or `taskmill-fa`.

### Changes

- **Server-owned `taskmill-protocol` sync and `AGENTS.md` composition:** sync server-provided per-role protocol files into each worker sandbox's `.agents/skills/taskmill-protocol/` (unlinking parent symlinks safely), prepend `AGENTS.md` context from the server, and auto-load `taskmill-protocol` on worker turns (#103).
- **Bundled starter role playbooks & hardened `taskmill init`:** bundle 5 starter role playbooks (`dev`, `qa`, `reviewer`, `squad-lead`, `plan-critic`), default `skill_path` to `${TASKMILL_HOME:-~/.taskmill}/skills`, seed starters only when no real skills (`<name>/SKILL.md`) exist, warn if any default role playbook is missing, and preserve existing user skills across upgrades (#105).
- **`taskmill-fa skill install`:** install or update the bundled `front-agent` skill into an AI assistant's skills directory with diff preview, confirmation prompt, atomic replacement, and explicit listing of extra non-dotfile entries to be removed (#105).

## 0.7.1 — 2026-12-04

Speaks client protocol 2. Post-turn auto-merge permission re-verification and periodic turn heartbeat with 409 lease fencing.

### Changes

- **Post-turn `auto_merge_permitted` re-verification:** re-check server `auto_merge_permitted` right before executing `MERGE_PR` so stale turn contracts cannot auto-merge after ticket policy changes (#99).
- **Periodic turn heartbeats and 409 lease fencing:** send periodic `/heartbeat` renewals while a turn runs and abort immediately on `409 Conflict` when the server fences the lease; gracefully stops heartbeating on `404` for older servers (#100).

## 0.7.0 — 2026-12-03

Speaks client protocol 2. Client-side security hardening (HTTPS enforcement for non-loopback servers, device-login URL origin validation, ticket key / skill name / username validation).

### Breaking

- **Non-loopback `http://` server URLs are now rejected across `ClientSettings`, `taskmill init`, `taskmill-fa`, and `taskmill-unattended`:** remote servers must use `https://`; plaintext `http://` is only permitted for loopback hosts (`localhost`, `127.0.0.1`, `::1`).
  - **Upgrade step:** Switch any remote `server_url` in `config.yaml`, `TASKMILL_URL` environment variables, or saved credentials (`~/.taskmill/front-agent/credentials.json`, `~/.taskmill/unattended/`) from `http://` to `https://` before upgrading.

### Changes

- **Device-login browser URL validation:** validate the `verification_uri_complete` scheme and origin against the configured server URL before calling `open_url`, skipping browser auto-open on mismatch.
- **Ticket key and skill name validation:** validate `ticket_key` in workspace cleanup and SSE stream adapters, validate skill names in `SkillFolder` and control plane adapters, and omit unsafe names in `SkillFolder.available`.
- **Username validation and logging hardening:** reject control characters and newlines in `is_safe_username` and format rejected unsafe usernames with `%r` in warning logs.
- **Settings and test hardening:** document `load_client_settings` path resolution with a `_SCALAR_PATH_FIELDS` guard and add TH-157 test polish.

## 0.6.0 — 2026-12-02

Speaks client protocol 2. Config path resolution hardening, per-gate refusal routing, Claude Write scoping, live-agent username validation, and end-of-turn retry resilience.

### Breaking

- **Relative and `~` paths in `config.yaml` now resolve against `config.yaml`'s parent directory instead of the caller's CWD:** applies to `sandbox_root`, `agent_keys_dir`, `skill_path`, `read_dirs`, `log_file`, and `github_apps.<role>.key_path` (CLI `--set` overrides are not rebased).
  - **Upgrade step:** If your existing `config.yaml` uses CWD-relative paths (such as `.taskmill/github-bot/<role>.private-key.pem`), replace them with absolute paths or paths relative to `config.yaml`'s directory before upgrading. Production configs that already use absolute paths are unaffected.
- **`taskmill admin github-app add` no longer auto-enables `vsc_impersonate_mode: true` and stores default worker bot keys under `~/.taskmill/client/github-bot/`:**
  - **Upgrade step:** On fresh configs, explicitly set `vsc_impersonate_mode: true` (or `false`) in `config.yaml` after running `taskmill admin github-app add` before starting `taskmill up`. Existing configs with `vsc_impersonate_mode` already set are unaffected.

### Changes

- **Per-gate `gate_refusals` routing:** `TurnContract` and `PostTurnGateRunner` honor server-supplied `gate_refusals` (protocol v2 additive field) so `PR_GREEN` failures on QA/Reviewer send back to Dev while preserving pending-checks `API_ERROR` handling.
- **Claude `Write`-only path scoping:** `claude_policy._scope_paths` emits `Edit(/{cwd}/**)` when bare `Write` is in `allowed_tools` so `Write`-only agents can write inside `cwd` without `denied`.
- **Live-agent username validation:** validate `is_safe_username` at `HttpManagerControlPlane.get_agents()` and `AgentManager._reconcile_agent()`, skipping only offending manifests with a warning (#81).
- **`taskmill init` path normalization:** resolve relative `skill_path` values to absolute paths before writing `config.yaml`.
- **End-of-turn retry resilience:** extend end-of-turn completion retry window to 15s, retry `fail_turn` on transient server restarts, and catch `Exception` in `TurnExecutor._shield_complete_turn`.
- **Personal `gh` mode prompt hint:** inform agents when running in personal `gh` mode (#78).
- **Unattended runner polish:** auto-archive crashed sessions, include issue number in session title, and rename parked label to `unattended-parked` (#82).

## 0.5.0 — 2026-12-01

### Breaking

- **Per-app folders under the taskmill home:** each app keeps its state in its own subfolder of `~/.taskmill` (or `$TASKMILL_HOME`); nothing sits loose at the root. Only defaults move; an explicit `--config` and paths set inside the YAML are untouched.
  - `client/`: `config.yaml`, `sandbox/` (pidfile and saved manager login), `agent-keys/`, `client.log`, and QA scripted-runtime files (`scripted-scenario.json`, `scripted-runtime.log`)
  - `front-agent/`: `credentials.json` (was `front-agent.json`), `github-app.yaml` and its `.pem`
  - `unattended/`: unchanged

## 0.4.2 — 2026-12-01

Speaks client protocol 2. Test env for local QA (#73); existing configs keep working with no change.

### Changes

- **`TASKMILL_HOME`:** When set, the client keeps its state (config, sandbox, agent keys, log, pidfile, front-agent and unattended settings) under that folder instead of `~/.taskmill`; `taskmill up` passes it to the detached client. Runtime logins stay in the real home.
- **Test env for QA:** new config keys `env` (`prod` default, or `test`), `runtimes` (per provider, `real` or `scripted`) and `merge_gate` (`real` or `scripted`). The scripted runtime plays a scenario file and reports a PR with `set_pr` over MCP; the scripted gate reports every PR open, mergeable and green and merges nothing. Under `env: prod` any scripted value fails the config load, so a normal client cannot use them; `env: test` refuses a server that is not loopback (localhost, 127.0.0.1, ::1). The CLI of a scripted provider is not required on PATH. `AGENTS.md` "Run for verification" has the recipe.

## 0.4.1 — 2026-12-01

Speaks client protocol 2. Per-agent Antigravity MCP server scoping (#70) and runspace cleanup hardening.

### Changes

- **Antigravity MCP isolation:** Scope the board MCP server key written to `<cwd>/.agents/mcp_config.json` per agent (`taskmill_board_<username>`, with safe sanitization for non-slug usernames) so concurrent Antigravity agents across roles do not overwrite each other's cached tool schemas (#70).
- **Runspace cleanup hardening:** Harden `AgentManager` deleted-agent runspace cleanup scheduling.

## 0.4.0 — 2026-12-01

Speaks client protocol 2. Fail-fast Antigravity permission guard and release/SemVer discipline (#68).

### Breaking

- **Antigravity hosts require explicit `runtime_args.agy`:** Any host with a live (non-archived) `antigravity` agent in its fleet now refuses `taskmill up` (and `taskmill admin daemon`) unless `runtime_args.agy` includes `--dangerously-skip-permissions`. Hosts with only Claude or Codex agents are unaffected.
  - **Upgrade step:** Before upgrading or running `taskmill up`, add `runtime_args: { agy: ["--dangerously-skip-permissions"] }` to your client config YAML. Automated deploy scripts that stop the client before running `taskmill up` will leave the client stopped if this flag is missing.

### Changes

- **Turn-time Antigravity guard:** `AntigravityAgentRuntime.query()` fails immediately with `TurnFailure.AUTH_ERROR` (no retry or nudge) if invoked without `--dangerously-skip-permissions` (e.g. when an Antigravity agent is added after startup) (#68).
- **Release & SemVer discipline:** Documented pre-1.0 minor / post-1.0 major bump and `### Breaking` changelog rules in `AGENTS.md` (#68).

## 0.3.11 — 2026-12-01

Speaks client protocol 2. Clean, actionable default `INFO` logs for `taskmill-client` (#66).

- **Silence noisy HTTP and SSE plumbing logs:** Configure `httpx` and `httpcore` loggers to `WARNING` at default `INFO` level, and demote repetitive `fleet_changed` / `work_changed` SSE plumbing logs to `DEBUG` (#66).
- **Turn lifecycle & redacted 1-line action summaries:** Emit unified `[<agent>][<ticket>]` turn start, finish, failure, and cancellation logs with duration from `AgentWorker`, plus redacted single-line `INFO` summaries for `tool_use` and `skill` actions (working even at default `activity_level="off"`) (#66).

## 0.3.10 — 2026-12-01

Speaks client protocol 2. Authenticated & cached GitHub App bot-ID lookup (#62), configurable `runtime_args` for `agy` and `codex`, and deleted-agent local runspace cleanup.

- **GitHub App token minting reliability:** Authenticate `GET /users/<slug>[bot]` with the freshly minted installation token (5,000 req/hr instead of anonymous 60 req/hr per IP), disable PyGithub's unbounded `GithubRetry` rate-limit sleep (`retry=None`), cache immutable bot IDs per app, and lock per `(app_id, key_path)` instead of globally (#62).
- **Configurable `runtime_args`:** Support per-runtime extra CLI arguments for `agy` and `codex` in client config.
- **Deleted-agent runspace cleanup:** Clean up a deleted agent's local runspace directory after its in-flight turn drains.

## 0.3.9 — 2026-11-30

Speaks client protocol 2. Dedicated local Front Agent GitHub App support (#59–#60) and configurable unattended prompt file (#58).

- **Local Front Agent GitHub App (`--role front_agent` & `taskmill-fa gh-token`):** Add `front_agent` role to `taskmill admin github-app add` (stored in `~/.taskmill/front-agent/github-app.yaml` + `.pem`, isolated from worker `config.yaml`, with pre-manifest `--config` overwrite guard), add `taskmill-fa gh-token` (exit `0` token, `3` not configured, `1` fail-fast), and wire `taskmill-unattended` to use the FA bot token when configured (#59, #60).
- **Configurable unattended prompt file:** Support `prompt_file` and autopilot default prompt in `taskmill-unattended` (#58).

## 0.3.8 — 2026-11-28

Speaks client protocol 2. Claude `tool_result` activities from `UserMessage` (#15), unattended dispatcher (#53–#55), and wording/docs updates (#49, #52).

- **Claude `UserMessage` tool results:** Emit `tool_result` activities (with `tool_call_id` correlation for fail-closed redaction) from Claude SDK `UserMessage` blocks so `full` activity mode captures Claude tool outputs (#15).
- **Unattended front-agent dispatcher:** Display ask kind and add `--run-id` heartbeat to `taskmill-fa plan wait` (#53), add `taskmill-unattended` 0-token dispatcher binary (#54), and rename skill prompt reference to `front-agent-unattended` (#55).
- **PR gate wording & security docs:** Update `PR_SET` gate refusal wording from feature to task (#49) and document host-secret non-exposure rule in `AGENTS.md` (#52).

## 0.3.7 — 2026-11-27

Speaks client protocol 2. Removes Claude account rate-limit window reporting (#50).

- **Remove Claude account usage reporting:** Removed `AccountUsage`, `UsageWindow`, `AgentRuntime.usage()`, undocumented Claude `unifiedWindows` parsing, and `PUT /api/agent-daemon/usage` (D6). Ticket-level token/cost reporting and client-side rate-limit pausing (`UsagePause`) are unchanged (#50).

## 0.3.6 — 2026-11-27

Speaks client protocol 2. Graceful and forceful shutdown modes for `taskmill down` (#47).

- **Graceful & forceful shutdown (`taskmill down --mode`):** Added `--mode {gracefully,forcefully}` (default `gracefully` with 30-minute default timeout, `forcefully` with 30-second default timeout). Graceful mode sends `SIGUSR1` to stop accepting new work and wait for all in-flight turns to complete cleanly before exiting, failing closed without killing the client on timeout; forceful mode sends `SIGTERM` to cancel turns immediately (including while already draining) (#47).

## 0.3.5 — 2026-11-27

Speaks client protocol 2. Post-dogfooding redaction, layering, and PR traceability fixes (#44–#45).

- **Secret redaction hardening:** Redact prefixed secret env keys, OAuth/API-key headers, `Basic`/`Token` auth headers, and CLI/package credential paths, with non-secret metric guards (#44).
- **Core layering & PR badge links:** Isolate `httpx` behind `TransientControlPlaneError`, enforce external I/O/SDK/framework blacklist in `import-linter`, add repo `AGENTS.md`, and render PR/comment badge `Ref` as clickable board ticket links (#45).

## 0.3.4 — 2026-11-27

Speaks client protocol 2. Autonomous safety fixes from TH-60 (#38–#42) and FA / CI fixes (#35–#37).

- **Worktree git exclude & MCP cleanup (S1):** Resolve the real git common dir in `exclude_from_git` for git worktrees and clean up Antigravity `mcp_config.json` (#38).
- **Redaction call-ID correlation (S2):** Replace FIFO redaction matching with tool-call ID correlation and expand secret patterns (#39).
- **Empty status checks & head OID guard (C2):** Retry empty `statusCheckRollup` as pending in `PR_GREEN` and require `head_oid` when merging (#40).
- **Personal-mode auto-merge guard (C3):** Disable personal-mode auto-merge and require explicit `vsc_impersonate_mode` (#41).
- **Post-merge safety & turn completion shielding (C1):** Guard `MERGE_PR` against stopped requests and shield/retry `complete_turn` after merge (#42).
- **Front-agent & CI:** Distinguish answerable asks from root handoffs and ignore planning children in `is_settled` (#35); exit 10 in `plan wait` when a released child is blocked by an `HS-*` ticket (#37); isolate `uv` cache per self-hosted runner (#36).

## 0.3.3 — 2026-11-26

Speaks client protocol 2. Server-owned core skills & FA/PR-gate updates (#32–#34).

- **Server-owned core skills:** Consume server-owned `core_skills`, report tenant available skills, and unify `.agents/skills` (#34).
- **PR auto-closing guard:** Refuse PRs with auto-closing issue references in `PR_GREEN` (#33).
- **Front-agent delta wait:** Add opt-in `--since` flag to `taskmill-fa plan wait` (#32).

## 0.3.2 — 2026-11-25

Speaks client protocol 2. TH-43 planning audit follow-up (#29).

- **Antigravity & MCP header activity paths:** Added `Path` and `key` to `activity_redactor._HEADER_KEYS` so `header`-level `tool_use` activities for Antigravity (`read_file`, `edit_file`, `write_file`) and board MCP tools include their target file path or ticket key instead of bare tool names.

## 0.3.1 — 2026-11-25

Speaks client protocol 2. Dogfooding Wave 1 fixes from TH-43 (#28).

- **No auto-open browser by default:** `taskmill-fa login`, `taskmill login`, `taskmill init`, and `taskmill admin github-app add` now print the URL/code without opening a browser tab automatically; pass `--open-browser` to opt in.
- **Impersonation config guard:** `validate_impersonation_apps` now fails fast at startup when `github_apps` is non-empty and `vsc_impersonate_mode` is omitted (explicit `vsc_impersonate_mode: false` remains allowed for personal mode).
- **`plan_critic` & `squad_lead` GitHub App manifest:** Added `plan_critic` to `SUPPORTED_APP_ROLES` and `ROLE_PERMISSIONS` (read-only including `issues: read`), added `issues: read` to `squad_lead`, and wired CLI `--role` choices from `SUPPORTED_APP_ROLES`.
- **Immediate escalation on provider OAuth/auth expiry:** Added `TurnFailure.AUTH_ERROR` across Claude, Codex, and Antigravity runtimes with immediate `give_up=True` on strike 1 (preserving the saved session).

## 0.3.0 — 2026-11-24

Speaks client protocol 2. Internal architecture refactor (S1–S5, taskmill-harness#609) with breaking Python API changes for embedded test/harness callers.

- **Worker decomposition (S1):** Extracted `RequestTracker` and `TurnExecutor` from `AgentWorker`, split failure policy from reporting, and made `AgentRunError` immutable with `with_context(...)` (#25).
- **Pure-I/O PR gateway & core gate rules (S2):** Simplified `PullRequestGateway` to `fetch_pr(...) -> PullRequestSnapshot` and `merge(...)` (removing `check_gates`/`GateCheckResult`), and moved `ClientGate` evaluation into pure rules in `core/service/harness/post_turn_merge.py` (#25).
- **Typed fleet manifests & collapsed wrappers (S3):** Typed `AgentManifest` fields with `Role`, `AgentProvider`, and `AgentStatus` enums; removed `AgentRuntimes` wrapper (pass single `AgentRuntime` directly to `AgentWorker`, fixing per-provider usage reporting); collapsed `SkillCatalog`/`FolderSkillCatalog` into `pkg.skills.SkillFolder` (#25).
- **Claude runtime policy & error classification (S4):** Extracted `claude_policy.py` and unified CLI error classification via `_CliErrorInfo` (#20).
- **CLI error boundary & FA typing (S5):** Unified `app/client/` error exits on `ClientCommandError`, introduced typed `Plan` and context-managed `TaskmillApi` in `app/fa/`, and replaced raw socket parsing in `pkg/github_app_manifest.py` with `http.server` (#21).
- **Post-merge robustness fixes:** Scoped role impersonation validation to startup with per-agent skipping on later syncs, skipped unknown enum values per manifest in `HttpManagerControlPlane.get_agents()`, preserved mid-turn stop checks arriving during turn setup, and ensured empty `httpx.HTTPError` messages print the error type (#26).

## 0.2.2 — 2026-11-23

Speaks client protocol 2.

- **Turn completion payload:** Serialize `give_up_if_refused` in `complete_turn` requests so refusal-give-up semantics propagate to the server (#14).
- **PR merge safety & timeouts:** Return `GateCheckResult` (including verified `head_oid`) from `PullRequestGateway.check_gates`, pass `expected_head_oid` explicitly on `merge`, and enforce `gh` subprocess timeouts (#16).
- **CLI & runtime robustness:** Update stale CLI hint commands and guard subprocess runtime `splitlines()` parsing against blank output (#17).

## 0.2.1 — 2026-11-22

Speaks client protocol 2.

- **Per-provider usage pause:** Share a single `UsagePause` per `AgentProvider` across fleet workers so a rate-limit pause on one provider pauses all workers of that provider without stalling workers on other providers (#12).
- **Client cleanup & deduplication:** Removed dead server-only code and unused dependencies, deduplicated subprocess runtimes, stream-JSON turns, and HTTP control planes, and extracted runner logic from `main.py` (#10).
- **CLI fixes:** Addressed ADR 0042 post-merge review findings (#9).

## 0.2.0 — 2026-11-22

Speaks client protocol 2. Implements ADR 0042 (clean break from `v0.1.0` CLI layout).

- **Separate CLIs:** `taskmill` is now the user-facing local client CLI; `taskmill-fa` is the dedicated Front Agent CLI (`login`, `plan wait`, `ask answer`).
- **Top-level `taskmill` commands:** `init`, `login`, `up` (`--foreground` replaces `run`), `down` (replaces `stop`), `status`, `logs` (`--follow`).
- **Admin group:** `taskmill admin github-app add`, `taskmill admin key rotate <agent>`, `taskmill admin daemon --agent <name>`.
- **Default state under `~/.taskmill/`:** `config.yaml`, `sandbox/`, `agent-keys/`, `client.log`, and `front-agent.json`.
- **FA server URL persistence:** `taskmill-fa login --url <url>` saves `server_url` in `~/.taskmill/front-agent.json` and resolves `--url` -> `$TASKMILL_URL` -> saved `server_url` -> `~/.taskmill/config.yaml` -> `http://localhost:4000`.
- **Domain:** Added `WorkType.PLANNING` to match server ADR 0041.
- **Upgrade note:** Existing local users relying on relative `./.taskmill/` defaults should stop the `v0.1.0` client before upgrading, run `taskmill init` (or migrate `.taskmill/` to `~/.taskmill/`), and re-run `taskmill-fa login`.

## 0.1.0 — 2026-11-19

Speaks client protocol 2.

- First release of the taskmill client as its own repository, split from the taskmill server.
- `taskmill` command line: `login`, `plan`, `ask`, and the `client` group (`login`, `key`, `run`, `start`, `stop`, `daemon`, `github-app`).
- Every request to the server now carries a `User-Agent: taskmill-client/<version>` header, next to the `X-Taskmill-Client-Protocol` header.
