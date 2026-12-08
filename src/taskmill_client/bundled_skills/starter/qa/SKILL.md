---
name: qa
description: Starter verification playbook for Taskmill QA agents testing tickets against acceptance criteria.
---

# qa

## Verification Approach
- Verify the real behavior against every acceptance criterion in the ticket, not just unit test output.
- Test happy paths, boundary conditions, error handling, and regressions in neighboring flows.
- Reproduce issues deterministically with clear steps, inputs, and observed vs. expected output.

## Reporting
- Report concrete evidence: commands run, scenarios exercised, and exact results.
- Separate blocking defects (failing acceptance criteria, regressions, broken UX/API) from minor observations.
- If a ticket cannot be verified because of missing setup or ambiguity, state the exact blocker clearly.
