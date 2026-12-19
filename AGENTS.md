# AGENTS.md

Ordo is a role-based orchestration layer for Pi coding agents running under Herdr: markdown role profiles, a Python orchestration CLI and four Pi extensions.

## Layout

- `agents/` - role profiles, one `.md` per role.
- `extensions/` - Pi extensions: every `extensions/*.ts` is shipped.
- `scripts/` - `orq.py` shim plus the `orq_impl/` Python package (stdlib only, nothing to install).
- `tests/` - `bun:test` TypeScript tests for the extensions.

## Commands

Run from the repo root. There is no package manager manifest; Python needs only the stdlib, and the tests need `bun` on PATH.

- `python3 scripts/orq.py ...` - orchestration CLI; `--help` lists the subcommands.
- `bun test tests` - runs the extension tests. Not a green gate: 1 test fails at `feac8e9` in this environment.
- `python3 scripts/orq.py watch --selftest` - watcher self-check without a model. Expect exit 0, `FAIL = 0`, `PASS >= 300`.
- `python3 scripts/orq.py doctor` - environment and profile sanity check; run it before blaming an agent.

## Conventions

- `agents/*.md` are the single source for model, subagents, persistent, tools, writes and skills: change a pin in the profile, not in code or docs.
- Extensions load two ways: spawn/fresh/dispatch pass `-e <SKILL>/extensions/<name>.ts` for every shipped `extensions/*.ts`, then `--profile <role>`; plain `pi` auto-discovers the `~/.pi/agent/extensions/ordo-<name>.ts` symlinks applied by `python3 scripts/orq.py extensions --link` and applies the default angel profile; `doctor` requires every shipped extension linked; identical realpaths are deduped by pi, and when both load in one session the discovered copy yields to the explicit `-e` copy.
- Prefix shell reads with `rtk`; use `rtk bypass <cmd>` for proof (hashes, tests, exit codes) - a compressed summary is never proof.
- Keep the file budgets in each file's header: `SKILL.md` 8 KB, `ORCHESTRATION.md` 8 KB, each profile in `agents/` its own (4 KB). Trim or move detail before adding; never raise a cap alone.
- The "Shell reads" block in `SKILL.md` is hash-checked by `doctor`: do not reformat it.

## Pointers

- `SKILL.md` - shared procedure for every role.
- `ORCHESTRATION.md` - orchestrator-only: routing, task families, watcher, landing, review gate.
