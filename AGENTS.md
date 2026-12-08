# Instructions for Agent sessions in this repo

[`README.md`](README.md) explains what this repository is, its layout, how to run it locally, and the CLI entrypoints (`taskmill` and `taskmill-fa`).
This file is the short list of rules for any agent session working in `taskmill-client`.

## Standards

- **Architecture:** hexagonal layering (`app` -> `infra` -> `core`, with `pkg` for pure helpers), enforced by `lint-imports` in `pyproject.toml`.
- **Python:** Python 3.12+, strict `mypy` typing, `ruff` lint & format, and focused unit/integration tests under `tests/`.
- **Git:** Conventional Commits (`feat(scope): ...`, `fix(scope): ...`), small focused PRs, and green CI before handoff.

## How we work here

- **The project owner owns the component interfaces** — port/domain signatures, client config shape, and protocol contracts with the server. Before changing an interface, state what will change in a sentence or two and wait for a yes.
- **Public repository:** never commit private notes, tokens, keys, or internal ops details. Open new tracking issues in `taskmill-harness`, not in this repository.

## Hard rules

1. **Keep `core/` free of external I/O, SDK, and framework libraries:** wrap SDKs in `pkg/` or adapt them behind a Port in `infra/` (enforced by `lint-imports` in `pyproject.toml`). Pure value/crypto helpers and stdlib stay allowed.
2. **Never expose host machine secrets:** `taskmill-client` runs on a user's machine alongside local credentials, tokens, keys, and environment variables. Never leak host secrets into server payloads, activity streams, logs, error messages, telemetry, worker agent environments, or git/PR outputs — and never weaken existing security gates (activity redaction fail-closed correlation, secret patterns, personal-mode auto-merge refusal, and `head_oid` merge guards).
3. **Every git or GitHub write action uses a bot identity**, never a personal account. Read-only calls are exempt.
4. **Run all CI gates before pushing:** inspect `.github/workflows/ci.yml` and run `ruff check scripts src tests`, `ruff format --check scripts src tests`, `mypy`, `lint-imports`, `python scripts/check_domain_classes.py`, `python scripts/check_file_length.py`, and `pytest`.
5. **Release & SemVer discipline:** every release tag updates `pyproject.toml` and `CHANGELOG.md`. Any breaking change — including changing a default or config requirement that can break existing unattended clients — must be a **minor** bump pre-1.0 (`0.x.0`, **major** post-1.0), never a patch bump, and must include a `### Breaking` section in `CHANGELOG.md` stating the exact upgrade action.

## Run for verification

QA and the dev's own check run the client against a local, isolated board with scripted runtimes and a scripted pull request gate: no real AI runtime, no GitHub. Never use the production fleet or `~/.taskmill`. They are chosen in the client config, which is test-only: `env` is `prod` (default) or `test`, and under `prod` the client refuses to start when `runtimes.<provider>: scripted` or `merge_gate: scripted` is set (hard rule 2: never weaken merge guards; keep that check at config load). `env: test` in turn refuses any server that is not localhost, 127.0.0.1 or ::1.

1. **Board and registration** (checkout of `taskmill-harness` `main`): `scripts/qa_env.sh up <ticket-key>`, then `scripts/qa_client.sh up <ticket-key>`. They print `BOARD_URL`, `TASKMILL_HOME` (an isolated folder inside the ticket's state, removed by `qa_env.sh down`) and the demo login; use them as printed.
2. **Client login** (this repo, `export TASKMILL_HOME=<printed>`): run `uv run taskmill init --server <BOARD_URL> --skill-path "$TASKMILL_HOME/skills" --force &` (it prints a code), then `scripts/qa_client.sh approve <ticket-key> <code>` in the harness checkout.
3. **Switch to the scripted adapters:** append `cat "$TASKMILL_HOME/test-config.yaml" >> "$TASKMILL_HOME/client/config.yaml"` (that is `env: test`, every provider `scripted`, `merge_gate: scripted`).
4. **Script the turns** (optional): `$TASKMILL_HOME/client/scripted-scenario.json`, read on every turn, keys all optional: `status`, `summary`, `delay_seconds`, `error` (fails the turn), `pr_url` (a developer reports it with `set_pr`; the scripted gate then passes it). Without it a turn completes with no PR. Write it before `taskmill up`: seeded tickets are picked up at once.
5. **Start:** `uv run taskmill up`, then `taskmill status`.
6. **Trigger and check:** create a ticket in `todo` with story points (`POST /api/tickets`); `taskmill logs` shows each agent's `Turn started` / `Turn finished`, and `$TASKMILL_HOME/client/scripted-runtime.log` has one JSON line per turn (provider, agent, ticket; never a token).
7. **Clean up:** `taskmill down`, `scripts/qa_env.sh down <ticket-key>`.
