---
name: skill-creator
description: Create, revise or validate an Agent Skill (SKILL.md) for a reusable workflow.
---

Identify the intended trigger, expected output and one realistic example from the request.
Use a lowercase hyphenated name up to 64 characters. Write the description for selection,
and the body for execution. Include only decisions, checks and resources specific to the task.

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

Validate the finished directory. Check that the example fits the description and that
referenced files exist. Report the path, validation outcome and a sample $name invocation.
