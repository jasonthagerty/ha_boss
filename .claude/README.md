# Claude Code configuration

Files Claude Code reads when working in this repository:

- `settings.json`: shared project settings (checked in).
- `commands/`: project slash commands (`/test`, `/test-file`, `/add-test`, `/lint`,
  `/fix-style`, `/ci-check`, `/setup-dev`, `/review-pr`); see the
  [Development wiki page](../docs/wiki/Development.md#slash-commands).

Personal settings go in `settings.local.json`, which git ignores. Project guidance for
Claude is in [`../CLAUDE.md`](../CLAUDE.md).
