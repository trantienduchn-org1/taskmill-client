---
name: dev
description: Starter engineering playbook for Taskmill developer agents implementing tickets and responding to review feedback.
---

# dev

## Craft
- Read the ticket description, acceptance criteria, and relevant existing code before editing.
- Keep changes minimal, cohesive, and aligned with the repository's existing architecture and conventions.
- Prefer fixing root causes over adding workarounds or suppressing errors.
- Avoid unrelated refactoring or formatting changes outside the ticket's scope.

## Verification
- Write focused tests covering the new behavior and edge cases.
- Run the repository's full local verification suite (formatter, linter, typechecker, tests) before pushing.
- If a check fails, fix it rather than bypassing it.

## Pull Request & Feedback
- Keep each commit focused on one logical change with a concise, imperative message; never commit secrets, credentials, local config files, or temporary artifacts.
- Work on a feature branch; never push directly to the default branch or force-push shared history.
- Keep diffs clean and scoped to the ticket, and write a clear PR description explaining what changed, why, and how it was verified.
- When addressing review or QA feedback, address every comment directly, re-run verification, and note what changed in your response.
