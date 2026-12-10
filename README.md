# taskmill-client

**[Website](https://taskmill.dev)** · **[Interactive Demo](https://taskmill.dev/demo)** · **[Docs](https://taskmill.dev/docs)** · **[Watch Demo Video](https://youtu.be/qww9k0s2K3Q)**

[![Taskmill demo: GitHub issue to merged PR](https://img.youtube.com/vi/qww9k0s2K3Q/maxresdefault.jpg)](https://youtu.be/qww9k0s2K3Q)

*Watch a GitHub issue become a merged PR — click to play on YouTube, or explore the [interactive demo](https://taskmill.dev/demo) without signing up.*

The local client for [Taskmill](https://taskmill.dev) ([docs](https://taskmill.dev/docs)). It connects your local AI coding agents to a Taskmill board and provides two independent command-line tools installed together:

- `taskmill`: user-facing local client CLI (`init`, `up`, `down`, `status`, `logs`, `login`, `admin`).
- `taskmill-fa`: Front Agent CLI (`login`, `plan wait`, `ask answer`, `gh-token`, `skill install`).

## Install

With [uv](https://docs.astral.sh/uv/):

```bash
uv tool install "git+https://github.com/trantienduchn-org1/taskmill-client@v0.8.0"
```

Or run the install script, which installs uv first if it is missing. Set
`TASKMILL_CLIENT_VERSION` to pick another version:

```bash
./install.sh
```

Check both binaries with `taskmill --help` and `taskmill-fa --help`.

## Quick Start

```bash
taskmill init      # Guided setup: server URL, browser login, seed starter skills, ~/.taskmill/client/config.yaml
taskmill up        # Start the local agent manager in the background
taskmill status    # Check local client PID and server-configured fleet
taskmill logs -f   # Stream client logs
taskmill down      # Gracefully drain and stop the running client (--mode forcefully to cancel immediately)
```

### Skills & Prompt Templates

- **Worker skills (`skill_path`):** `taskmill init` defaults `skill_path` to `${TASKMILL_HOME:-~/.taskmill}/skills` and seeds 5 starter role playbooks (`dev`, `qa`, `reviewer`, `squad-lead`, `plan-critic`) when no real skills exist there yet. Keep all worker skills in that single `skill_path` directory; existing skills are never overwritten on upgrade. See [`skills/README.md`](skills/README.md) for layout details.
- **Board protocol (`taskmill-protocol`):** the server automatically syncs its per-role board protocol into each worker sandbox. `taskmill-protocol` is a reserved skill name — do not create a folder with that name inside `skill_path`.
- **Front Agent skill:** install or update the bundled `front-agent` skill into your AI assistant's skills directory with `taskmill-fa skill install --path <dir>` (prints a diff and prompts before overwriting).
- **Prompt templates:** see <https://taskmill.dev/docs/agent-prompt-templates.md>.

Full documentation is in the server docs: <https://taskmill.dev/docs>.

## Trust model and data

`taskmill-client` connects your local agent runtimes to the taskmill board server:

- **Sent from your machine to the board:** turn status, activity logs (when enabled), turn summaries, questions, and error messages. Your repository source code and local private keys are not uploaded to the board.
- **Sent from the board to your machine:** agent configuration (`opening_prompt`, `AGENTS.md`, allowed tools/skills) and ticket workspace cleanup signals.
- **Recommended environment:** agents execute commands as the OS user running `taskmill-client`. Run the client isolated from personal SSH keys and sensitive local credentials — for example, under a dedicated OS user, a local VM, or a cloud VM service for agents (several offer free tiers with plenty of resources for `taskmill-client`, such as Instabox).

## Develop

```bash
uv sync
uv run ruff check scripts src tests
uv run ruff format --check scripts src tests
uv run mypy
uv run lint-imports
uv run python scripts/check_domain_classes.py
uv run python scripts/check_file_length.py
uv run pytest
```

### State folder and local QA

Every app keeps its local state in its own folder under `~/.taskmill`; nothing sits loose at the root:

- `client/`: `config.yaml`, `sandbox/` (with the pidfile), `agent-keys/`, `client.log`
- `front-agent/`: `credentials.json` (the `taskmill-fa login` token), `github-app.yaml` and its `.pem`
- `unattended/`: `config.yaml`

Set `TASKMILL_HOME` to use another root folder, for an isolated stack; the AI runtimes
keep their logins in your real home either way. For QA runs with no real runtime or GitHub, config `env: test` lets `runtimes` map a provider to
`scripted` and `merge_gate` be `scripted`; the default `env: prod` refuses both at startup. The steps
are in [`AGENTS.md`](AGENTS.md#run-for-verification).

Code lives in `src/taskmill_client/`, in the layers `app` -> `infra` -> `core`, with `pkg` for
helpers that import nothing else of ours. Tests mirror that layout under `tests/`.

## License

Apache License 2.0, see LICENSE.
