---
name: skill-creator
description: Create, revise or validate an Agent Skill (SKILL.md) for a reusable workflow.
---

Identify the intended trigger, expected output and one realistic example from the request.
Use a lowercase hyphenated name up to 64 characters. Write the description for selection,
and the body for execution. Include only decisions, checks and resources specific to the task.

Start with SKILL.md alone. Keep the common steps, required checks and output format there.
For longer workflows, move optional rules and examples into references/. Link each file
from SKILL.md with a clear condition, for example:

    For schema changes, read [migration checks](references/migrations.md) before editing.

Use paths relative to the Skill directory. Links are not expanded automatically. Tell the
model to use read_skill with the selected path only when that condition applies. The first
page lists a limited number of resource names. Never rely on that list being complete.
Use templates/ for reusable output layouts, assets/ for source material and scripts/ for
repeatable operations. Reading a script does not run it. Keep credentials out of the Skill.

Use the skill_command argument list returned by read_skill as the command prefix in
run_command, quoting each argument for the active shell. Run from the project root.
Append one of these argument lists:

- create NAME --description DESCRIPTION --body INSTRUCTIONS
- validate PATH_TO_SKILL_DIRECTORY

Creation defaults to .agents/skills/NAME. Add --global only for a requested personal Skill.
For longer project Skills write .agents/skills/NAME/SKILL.md with the file tools directly.
Start with YAML between two lines containing --- and quote the name and description strings.
Follow with the Markdown instructions. For edits, inspect existing files and preserve
unrelated metadata, resources and invocation policy. Never overwrite a different Skill.

Validate the finished directory. Review resource warnings even when validation succeeds.
Check that the example fits the description, follow the links it needs and verify the
expected output. Report the path, validation outcome and a sample $name invocation.
