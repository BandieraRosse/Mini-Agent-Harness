---
name: skill-creator
description: Create, revise, review or validate an Agent Skill (SKILL.md) and its supporting resources for a reusable workflow.
---

## Define the job

Identify a realistic request, the intended result and any decisions the Skill should
improve. Infer these from the user's example when possible. For a review, report
findings without changing files. For an edit, inspect the existing Skill first and
preserve unrelated metadata, resources and invocation policy.

Write the description for selection: say what the Skill does and when to use it.
If a similar request needs different handling, name that boundary. For example,
a slide-deck Skill may cover presentation outlines but not a standalone chart.
Keep procedures out of the description.

## Write for execution

- Include guidance that changes decisions: local conventions, non-obvious trade-offs,
  failure conditions and observable checks. Omit generic tutorials.
- For open-ended work, describe the outcome and let the agent choose the approach.
  Reserve fixed steps for operations where order or precision matters. Don't turn a
  sample layout or a single user's example into a requirement for every task.
- Preserve the user's scope, chosen tools and approval boundaries. Say when to stop
  if an operation could overwrite work or repeat an external action. Explicit-only
  discovery is not authorization. If requested, set `policy.allow_implicit_invocation`
  to the boolean `false` in `agents/openai.yaml`.

Start with SKILL.md alone. Keep shared steps, essential constraints and output
requirements there. Add templates/ for reusable layouts, assets/ for source material
and scripts/ when deterministic work would otherwise be repeated. Keep secrets out.

Move substantial conditional guidance into references/. Link each resource directly
from SKILL.md with a relative Markdown link and a reason to read it, for example:

    For schema changes, read [migration checks](references/migrations.md) before editing.

Links are not expanded automatically. Use `read_skill` with the current Skill's returned
name and relative path; never hardcode an installation scope. The first page lists
only a bounded set of resources. Reading a script does not execute it.

## Create and check

Use the `skill_command` argument list returned by `read_skill` as the command prefix in
`run_command` from the project root. Quote each argument for the active shell. Append:

- `create NAME --description DESCRIPTION --body INSTRUCTIONS` for a new Skill, or
- `validate PATH_TO_SKILL_DIRECTORY` for validation.

Use 1–64 lowercase letters and digits with single hyphens between words. Creation
defaults to `.agents/skills/NAME`. Add `--global` only for a requested personal Skill.
For longer project Skills write `.agents/skills/NAME/SKILL.md` directly after checking
for conflicts. Put quoted `name` (matching the directory) and `description` in YAML
between two `---` lines, followed by Markdown. Never overwrite a different Skill.

Validate the finished directory and investigate resource warnings even on success.
Check the example against the description, follow required links and verify the
result. For complex changes also try a nearby non-trigger and a missing prerequisite.
For example, a slide outline should not create a deck, and a missing renderer must
not lead to a claim of visual verification. Test scripts safely when authorized.
Report the path, checks performed, unverified behavior and a sample `$name` invocation.
