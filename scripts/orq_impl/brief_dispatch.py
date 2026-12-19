"""Brief/dispatch: report convention, cmd_brief, cmd_dispatch, meter.

Extracted from orq.py (batch A).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

from . import paths, registry, spawn

# Shared shell rule lives in SKILL.md (hashed by status_doctor.py) and the
# report templates live in agents/*.md profiles. Injected
# text carries only the dynamic report path/header/log rule below; keeping
# that profile text there is the ordoprofile dependency.
REFS_RE = re.compile(r"[A-Za-z0-9_./-]+\.(?:rs|ts|tsx|js|md|json|sh|py):[0-9]+")
VERIFY_CHECK_RE = re.compile(
    r"(?ms)^#{1,6}[ \t]+Verifiable check[ \t]*\r?\n"
    r"(?:(?!^#{1,6}[ \t]).)*?"
    r"^[ \t]*```[^\n]*\r?\n"
    r"(?:(?!^[ \t]*```).)+?"
    r"^[ \t]*```[ \t]*\r?$"
)
def report_convention(report: Path) -> str:
    progress = report.with_name(report.stem + ".progress.md")
    return (
        "\n## Report\n"
        f"When the work is done or blocked, write your report to {report}:\n"
        f"Long tasks: milestone commentary in {progress}, not in the report.\n"
        "Report header, canonical ordered keys, one line each, applicable "
        "keys only: status: summary: head: tree: worktree: blocker: "
        "evidence: log:\n"
        "Caps: status <=80 chars; others <=240 (log/worktree token <=120).\n"
        "log: name the path holding the full acceptance output (convention: "
        "<report-stem>.log beside the report; a verify "
        "OUT/{slug}.verify.log may be cited).\n"
        "The file is the deliverable; do not paste the report into chat.\n"
    )


def cmd_brief(args) -> int:
    role, slug = args.role, args.slug
    try:
        registry.validate_slug(slug)
    except paths.OrqError as error:
        print(f"orq: {error}", file=sys.stderr)
        return 2
    name = f"{role}-{slug}"
    caller = paths.caller_role()
    if caller is not None and caller not in ("angel", *paths.ROLES):
        print(f"refusing: unknown caller role {caller!r} does not brief agents.")
        return 1
    if caller is not None and not paths.caller_may_manage(caller, paths.caller_name(), name):
        allowed = ", ".join(paths.subagents_of(caller)) or "none"
        print(f"refusing: {caller} cannot brief {name}; its profile lists subagents: "
              f"{allowed}. Report the need upward.")
        return 1
    if sys.stdin.isatty():
        print(f"body on stdin: orq brief {role} {slug} < draft.md")
        return 2

    body = sys.stdin.read()
    if not body.strip():
        print("refusing: empty brief body on stdin; nothing written")
        return 2
    no_check = getattr(args, "no_check", None)
    if no_check is not None and not no_check.strip():
        print("refusing: --no-check requires a non-empty reason; nothing written")
        return 2
    if getattr(args, "strict", False) and role in ("planner", "worker") and not REFS_RE.findall(body):
        print(f"refusing: strict brief for {role} has 0 file:line refs; rescout first; nothing written or rotated")
        return 2
    if role == "worker" and no_check is None and not VERIFY_CHECK_RE.search(body):
        print('refusing: worker brief has no "Verifiable check" heading with a fenced code block; '
              'add one or pass --no-check "<reason>"; nothing written or rotated')
        return 2
    brief = paths.BRIEFS / f"{name}.md"
    report = paths.OUT / f"{name}.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    report.parent.mkdir(parents=True, exist_ok=True)
    meter(body, role)
    # Every role, scout included: the wake reads the report file, and a scout
    # briefed without the convention settles in-pane with nothing to read
    # (scout-stablepairs, 2026-12-05).
    body += report_convention(report)
    if report.exists():
        report.replace(report.with_suffix(".prev.md"))
    tmp = brief.with_name(f"{brief.name}.{os.getpid()}.tmp")
    paths.atomic_write(tmp, brief, body)

    print(f"brief:  {brief} ({len(body)} B)")
    print(f"report: {report}")
    print("dispatch:")
    print(f"  orq dispatch {role} {slug}")
    print()
    return 0


def cmd_dispatch(args) -> int:
    """Prompt a live agent, and prove it started.

    `herdr agent prompt` answers an envelope. A missing agent is an `error`
    object with no status field, so a caller that reads the status prints its own
    default and believes it dispatched - that is how a brief goes to an agent the
    auto-retire sweep closed an hour ago. This checks the registry, the live
    agent list and the envelope, then waits for `working`; any disagreement is a
    non-zero exit, not a sentence. Exit 0 needs a transition to `working`
    observed after the pre-prompt snapshot; exit 3 is prompt delivered but not
    yet working; exit 4 is already working at the snapshot, so no transition
    is attributable to this call (and it does not prompt).
    """
    name = f"{args.role}-{args.slug}"

    def checked(rows):
        for row in rows:
            if not isinstance(row, dict):
                raise paths.OrqError(f"agent list returned a non-object row for {name}: {row!r}")
        return rows

    def target_row():
        return next((row for row in checked(paths.agent_rows(paths.self_ws() or None))
                     if row.get("name") == name), None)

    caller = paths.caller_role()
    if caller is not None and caller not in ("angel", *paths.ROLES):
        print(f"refusing: unknown caller role {caller!r} does not dispatch. "
              "Report the need upward.")
        return 1
    if caller is not None and not paths.caller_may_manage(caller, paths.caller_name(), name):
        allowed = ", ".join(paths.subagents_of(caller)) or "none"
        print(f"refusing: {caller} cannot dispatch {name}; its profile lists subagents: "
              f"{allowed}. Report the need upward.")
        return 1
    brief = paths.input_file(paths.BRIEFS, f"{name}.md")
    if not brief.exists():
        print(f"no brief: {brief}\n  write it first: orq brief {args.role} {args.slug}")
        return 2
    try:
        reg = registry.load_registry()
    except paths.OrqError:
        record = None
    else:
        # A slice (`3dchart-2`) keys on its family record, as `family_record` does.
        record = reg.get(args.slug)
        if record is None:
            record = reg.get(re.sub(r"-\d+$", "", args.slug))
    if record is None:
        print(f"refusing: no registry record for {args.slug}; spawn it first:\n"
              f"  orq spawn {args.role} {args.slug}")
        return 1
    if record.get("stage") not in ("planning", "working", "review", "shipped"):
        print(f"refusing: {args.slug} is {record.get('stage')!r} in the registry; "
              f"spawn it first:\n  orq spawn {args.role} {args.slug}")
        return 1
    before = target_row()
    if before is None:
        print(f"refusing: no live agent named {name} in this workspace:\n"
              f"  orq spawn {args.role} {args.slug}")
        return 1
    if before.get("agent_status") == "working":
        print(f"refusing: {name} is already working; no transition observed, "
              f"so this dispatch did not prompt it (exit 4)")
        return 4
    persistent = paths.persistent_of(args.role)
    sid = None
    if not persistent:
        if before.get("agent_status") == "blocked":
            print(f"refusing: {name} is blocked; reset it between briefs, not during one")
            return 1
        # A reused non-persistent agent must start from a clean context; the
        # registry marker says whether the current sid was already prompted.
        entry = registry.agent_entry(reg, name)
        needs_reset = not (entry is not None and "prompted_sid" in entry
                           and entry.get("prompted_sid") is None)
        if needs_reset:
            sid = spawn.reset_agent(args.role, name, before)
        else:
            sid = registry.agent_sid(name, before)
    proc = paths.run(["herdr", "agent", "prompt", name, f"Read {brief} and execute it."], timeout=120)
    try:
        answer = json.loads(proc.stdout)
    except json.JSONDecodeError:
        answer = {}
    if proc.returncode != 0 or answer.get("error"):
        reason = (answer.get("error") or {}).get("message") or (proc.stderr or proc.stdout).strip()[:200]
        print(f"prompt failed: {reason}")
        return 1
    if not persistent:
        # Best-effort: a delivered prompt is never failed by its marker write.
        def _mark_prompted(data):
            entry = registry.agent_entry(data, name)
            if entry is not None:
                entry["prompted_sid"] = sid or "unknown"

        try:
            registry.registry_update(_mark_prompted)
        except paths.OrqError as error:
            print(f"warning: registry prompted_sid update failed for {name}: {error}", file=sys.stderr)
    # Dispatch proof poll: bounded synchronous wait <=6s (12 x 0.5s).
    for _ in range(12):
        time.sleep(0.5)
        row = target_row()
        if row and row.get("agent_status") == "working":
            try:
                paths.register_chain_dispatch(paths.self_pane(), row.get("pane_id"))
            except Exception:
                pass  # best-effort: registration never fails a proven dispatch
            print(f"dispatched {name} ({row.get('pane_id')}) working")
            return 0
    print(f"prompt returned but {name} is not working")
    print("delivered, not yet working — check herdr agent get, do not resubmit (exit 3)")
    return 3


def meter(body: str, role: str) -> None:
    if role not in ("planner", "worker"):
        return  # foreman and every other role are exempt (silent)
    refs = len(REFS_RE.findall(body))
    quoted = len(re.findall(r"`[^`]+`", body))
    measured = len(re.findall(r"\bmeasured\b", body, re.IGNORECASE))
    bad = [
        line for line in body.splitlines()
        if re.search(r"look around|explore the (code|repo)|survey the|understand the codebase|"
                     r"figure out where|read the relevant files", line, re.IGNORECASE)
    ]
    assigned = [
        line for line in body.splitlines()
        if re.search(r"\b(check|verify|confirm|measure|inspect|trace|find|locate|read)\b.*"
                     r"(\b(file|line|code|tree|repo|function|type|route|test|spec)\b"
                     r"|[A-Za-z0-9_./-]+\.(?:rs|ts|tsx|md|json|sh|py):?[0-9]*)", line, re.IGNORECASE)
    ]
    print(f"meter: refs {refs}  quoted {quoted}  measured {measured}  chores {len(assigned)}")
    if bad:
        print("  PROBLEM: the brief asks the model to explore:")
        for line in bad[:5]:
            print(f"    {line.strip()}")
    if refs < 3:
        print("  PROBLEM: fewer than 3 file:line facts. A planner turn without a dossier is")
        print("           the 8x case: send scout-<slug> first and put its facts in the brief.")
    if len(assigned) > 2:
        print(f"  WARN: {len(assigned)} lines assign verification work; each is a tool call:")
        for line in assigned[:5]:
            print(f"    {line.strip()}")
        print("        Turn these into facts with scout, or you are paying for discovery.")
