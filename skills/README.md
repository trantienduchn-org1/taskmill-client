# Taskmill Starter Skills

`taskmill-client` bundles two sets of skills inside the package:

## 1. Starter Worker Role Playbooks

Seeded once by `taskmill init` into `${TASKMILL_HOME:-~/.taskmill}/skills` (or your configured `--skill-path`) when no real `<name>/SKILL.md` skills exist there yet:

- `dev` — implementation, git hygiene, verification, and PR craft
- `qa` — acceptance-criteria verification and bug reporting
- `reviewer` — code review lenses and feedback style
- `squad-lead` — planning, decomposition, and closure
- `plan-critic` — draft-plan critique lenses

### Single `skill_path` guidance
- Keep all custom worker skills (role playbooks and any project/language skills) inside your single configured `skill_path` directory, one subfolder per skill containing `SKILL.md`.
- `taskmill init` never overwrites an already-populated `skill_path`, so edits you make to your playbooks are safe across client upgrades.
- **`taskmill-protocol` is reserved:** the Taskmill server serves per-role board protocol directly into each worker sandbox on every fleet sync. Do not place a `taskmill-protocol` folder inside `skill_path` (the client ignores it with a warning and always uses the server's copy).

## 2. Front Agent Skill (`front-agent`)

Install or update the static `front-agent` skill for your local AI assistant (Claude Code, Codex, Antigravity, etc.):

```bash
taskmill-fa skill install --path ~/.claude/skills
```

- When `<path>/front-agent` already exists and differs (or is a symlink), `taskmill-fa skill install` prints a unified diff and asks for confirmation before overwriting (use `--force` in non-interactive environments).
- Optional personal triage rules live outside the skill at `${TASKMILL_HOME:-~/.taskmill}/front-agent/project-triage.md` and `${TASKMILL_HOME:-~/.taskmill}/front-agent/nit-triage.md` and are never touched by the installer.

## Prompt Templates

See the single source of truth for agent prompt templates at:
<https://taskmill.dev/docs/agent-prompt-templates.md>
