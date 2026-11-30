# FaultLab: instructions for AI coding agents

Read **[SOURCE_OF_TRUTH.md](SOURCE_OF_TRUTH.md)** first and follow it. It holds what FaultLab is, the current status, phases,
short- and long-term plans, the owner's rules, the code map and how to verify work. It wins over every older handoff, status
page or prompt in this repository.

- Before you build, check whether a better approach exists now (tools, libraries, repos, services, a simpler design), decide,
  and record why in `docs/ADR_<topic>_<date>.md`.
- Verify the current state yourself (git status, tests, CI) before trusting any document.
- When you end a session, update the snapshot, the short-term plan and the change log in SOURCE_OF_TRUTH.md.

Commands: `./scripts/setup.sh` · `./scripts/test.sh backend` · `./scripts/test.sh frontend build browser`

The previous text of this file is archived in `memory/history/2026-11-29-before-source-of-truth/AGENTS.md`.
