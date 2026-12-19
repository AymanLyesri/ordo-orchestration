---
name: ordo-orchestration
description: Core procedure shared by every ordo role running under Herdr (HERDR_ENV=1), covering role rules, orq commands, briefs, report convention and role profiles. Use when a task arrives in ordo.
---

# Ordo

_File budget: 8 KB. Trim before adding; never raise the cap alone._

Core procedure for every role. Angel and foreman also read the orchestrator file their profile names; leaf roles read this file only.

**Skill precedence.** Ordo stages and the Wait rule win over another skill's order and wait guidance.

## Shared role rules

Read before your first tool call; profiles hold only what is role-specific.

1. **Shell reads.** Prefix with `rtk` (inside the ssh command on a remote host); no bare `ls`/`cat`/`rg`/`grep`/`git`/`cargo`. Proof (hashes, tests, exit codes) uses `rtk bypass <cmd>`; a compressed summary is never proof. The `read` tool is unfiltered: ranges only, never edit from a compressed view. Run `git status` before settling; a shell write outside your report path is a finding.
2. **Silent execution.** No prose between tool calls. Allowed text: tool calls, the report file, a brief-named progress file, one final message of at most 3 lines. Prompting the parent pane and waiting is a block signal, not narration.
3. **Report once,** at close, to the path the brief names, with `write` (`tee <path> <<'EOF'` works). Mid-task notes go to `<name>.progress.md`, never the report path. First lines of every report:
   ```
   status: <role values>
   summary: <one line>
   head: <rtk bypass git rev-parse --short HEAD>
   worktree: <pwd>
   blocker: <none | one line, one choice>
   ```
   Roles may add fields (reviewer: `verdict:`). Report a command's last 100 lines, failures first; the full log goes to scratch.
4. **Reads.** Start from the brief; its dossier is measured fact. Range-first, batched greps. Skip `node_modules`, vendor, `target`, `dist`, lockfiles, generated code and other families' plans unless the brief names them. Code beats brief; the wrong fact is the briefer's.
5. **Facts** are `measured@<hash>` or `recalled`; a recalled fact that matters gets measured.
6. **Tool truth.** A role's `edit` access and `writes:` allow-list come from its profile: the `tool_call` hook blocks `write`/`edit` and shell writes outside the list. It is a guardrail, not a sandbox. No `writes:` key = unrestricted (worker: owned files plus the report).
7. **Spawn rights** come from the profile `subagents:` line; `spawn` refuses anything else. A role may spawn, brief and dispatch the roles its line lists inside its own family (same slug, trailing `-N` ignored); Angel may spawn any role. Never wait on a child: no `herdr agent wait`, `prompt --wait`, sleep or poll; dispatch, end the turn, the wake settles it.

## Pi runtime

- **State.** Each tree owns a state root: `$ORDO_PI_TMP` if set, else `~/.local/state/ordo/trees/<workspace>`, holding `tasks.json`, `briefs/`, `out/`, `review/`, sessions and locks. Unset never means live state (`~/.local/state/angel`).
- **Skills.** Pi has no skill tool; spawn passes `--skill skills/ordo-orchestration/SKILL.md`. The profile extension loads each `skills:` name (frontmatter stripped, after the profile body).
- **No in-session subagents.** Children are real herdr panes via `orq.py spawn`, each with a registry record, watcher coverage and gate.
- **Status.** Herdr's `{working, idle, done, blocked}` verbatim; anything else is internal `unknown`.
- **Checks.** `orq.py doctor` before blaming an agent; `watch --selftest`: exit 0, FAIL = 0, PASS >= 300.

## Orq commands

`python3 skills/ordo-orchestration/scripts/orq.py` (stdlib shim over `orq_impl/`), run from the root holding `skills/ordo-orchestration/`. It acts on what a command can see, never judgement.

```
spawn <role> <slug> [--model p/m] [--dry-run]  own tab, $HERDR_SPAWN_CWD; foreman needs scope or --no-scope
registry init|get|set ...  verify <slug> [--reuse]  brief <role> <slug> (stdin body)
dispatch <role> <slug>    0 working; 3 delivered, not yet working; 4 already working
fresh <role> <slug>       new session, same pane, old deleted
reviewpack <slug> [rev]   diff as one file (untracked capped 50 KiB)
land <slug> --commit <ref>  candidate acceptance, then merge  retire <slug|agent>
prune [--apply] [--close-orphans]  status [<slug>]  doctor  migrate-state  watch --restart|--selftest
extensions [--link]       shipped extensions and their plain-pi symlinks
```

`brief` prints the path, appends the report convention and meters the brief.

## Briefs

A brief is a file: `lands:` and `seam-owner:` headers first (Angel owns seams across foremen, the foreman within his family), then:

1. **Decisions:** what to build and not, the trade-off, what green looks like. For planning: the exact question and output shape.
2. **Dossier:** `file:line` per hook, verbatim types, commands, test idiom, acceptance command and output, units; each fact measured or recalled. Required for planner/worker briefs; Angel's brief to a foreman is exempt.
3. **Boundaries:** owned files, shared files it may touch, off-limits files, services not to restart, scratch dir; live data read-only.
4. **Verifiable check (worker briefs):** a `Verifiable check` heading with a fenced block: exact command, expected exit code, expected output line or pattern, and the red-before-fix reproduction. Checks assert observable behaviour, not implementation shape. The foreman copies the plan's per-slice block verbatim; no check blocks to Angel, never authored or weakened. `orq brief` refuses a worker brief without it (exit 2) unless `--no-check "<reason>"`.
5. **Design intent (visual/design tasks):** the user's `Design intent` verbatim, the observable effect, rendered acceptance; tokens or recipes alone are not enough. A spec that contradicts the intent fails before code.

No `path:line` refs and no quoted spans: rescout first. `orq brief --strict` refuses a planner/worker brief with 0 refs. If a plan disagrees with the code, correct it and name each correction. If decisions outgrow one page, split the slice.

**Persistent roles** hold the thread: brief the delta only, plus a settled-so-far paragraph (_Decisions taken_, _Facts_, _Acceptance status_, _Open risks_, _Tried and failed_; no logs). **Non-persistent roles** reset before their prompt: the brief must be self-contained.

## Scout

Cheap read-only role: one factual question, fixed output (answer, `path:line` facts with verbatim quotes, commands, unknowns); cheap via a narrow brief, not a cheaper model. Route "where is X", "which command runs the tests", "quote the type". Measure any `recalled` output. Scouts run in parallel; a slice's scouts merge into one dossier stamped `measured@<scout head>`.

## Ownership and completion

- Shared files are named, not forbidden: separate worktrees may write one when both briefs name it shared and the landing parent merges. A child returns a branch, diff or evidence, never an unverified merge.
- **A busy worker does not queue work.** A new task is a new family; within a family, split slices as `worker-<slug>-2`, `-3`.
- **No acceptance output, no completion.** Foreman: run acceptance in the worker tree (cite the tree line), check `git status --short` and `git diff` there, attribute hunks by diff. Angel: reruns in candidate and final shipping trees. Visual/design work adds a render (screenshot or preview) of each changed page, not only tests/greps/build.
- A child stuck past twice its expected time with nothing committed reports the blocker.

## Role profiles

Single source: `skills/ordo-orchestration/agents/<role>.md` (`angel` is the orchestrator persona, not a worker role). **Every profile file stays under 4 KB.** The `writes:` guard is a guardrail, not a sandbox (rule 6).

The profile extension loads via `-e <SKILL>/extensions/<name>.ts --profile <role>` on spawn/fresh, and in plain `pi` via the `~/.pi/agent/extensions/ordo-<name>.ts` links (default angel; restored panes replay role+skill). It parses `models:`, `tools:`, `skills:`, `writes:` and appends the body to the system prompt; a missing, empty or all-unknown `tools:` line, bad `skills:` name, or empty `writes:` line is a load error.
