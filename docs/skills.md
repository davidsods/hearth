# Skill packages (M4)

Hearth skills are reusable agent routines stored on disk and tracked in SQLite.

## Layout

Each enabled skill lives under `HEARTH_DATA_DIR/skills/<skill-id>/`:

| File | Purpose |
|------|---------|
| `manifest.json` | Machine-readable metadata (`id`, `name`, `description`, `version`, `format`) |
| `SKILL.md` | Human-readable title, description, and **Instructions** section (the playbook) |

Repository example (not auto-installed): `skill_packages/daily-check-in/`.

## Lifecycle

1. **Draft** — the agent calls `propose_skill` (or tests/helpers call `SkillRegistry.create_draft`).
2. **Approve** — the user replies **yes** in chat; the approval gate runs `skill_enable` and writes the package to disk.
3. **Enable** — status becomes `enabled`; the skill appears in the agent system prompt.
4. **Invoke** — the agent (or user) calls `invoke_skill` with the skill id; the daemon returns the instruction playbook.

Behavior-changing skills never enable without an explicit yes (same gate pattern as outbound actions).

## Format version

`format: hearth-skill-v1` in `manifest.json` identifies the current package schema.