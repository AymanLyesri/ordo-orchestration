"""CLI entry point: argparse wiring for every orq subcommand.

Extracted from orq.py (batch C2). All set_defaults/type callables are read
via their defining module (spawn./brief_dispatch./prune./watcher./
status_doctor./registry./verify.) at parser-build time, so patching a
defining module (as the selftest does) takes effect on the next main()
call. Entry guards (refuse_leaf/caller_*) live in paths.py; this module only wires
argparse. `--selftest` is intercepted here before cmd_watch dispatch.
"""
from __future__ import annotations

import argparse
import os
import sys

from . import brief_dispatch, land, lifecycle, migrate_state, paths, prune, registry, reviewpack, spawn, status_doctor, verify, watcher


def cmd_migrate_state(args) -> int:
    paths.refuse_leaf("migrate state")
    if os.environ.get("ORDO_PI_TMP"):
        print("orq: ORDO_PI_TMP is already an exact tree root; migrate-state only splits the default shared base")
        return 1
    result = migrate_state.migrate_legacy(paths.BASE)
    if result.get("skipped"):
        print(f"migrate-state: skipped ({result['skipped']}): {result.get('base')}")
        return 0
    print(f"migrate-state: {result['base']}")
    for ws, counts in sorted(result.get("trees", {}).items()):
        detail = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "empty"
        print(f"  {ws}: {detail}")
    if not result.get("trees"):
        print("  (nothing to migrate)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orq", description="Herdr orchestration: spawn, brief, watch, retire.")
    sub = parser.add_subparsers(dest="command", required=True)

    spawn_p = sub.add_parser("spawn", help="new family agent in its own tab")
    spawn_p.add_argument("role", choices=paths.ROLES)
    spawn_p.add_argument("slug")
    spawn_p.add_argument("--model", metavar="PROVIDER/MODEL", default=None)
    spawn_p.add_argument("--dry-run", action="store_true")
    spawn_p.add_argument("--no-scope", metavar="REASON", default=None)
    spawn_p.set_defaults(func=spawn.cmd_spawn)

    brief = sub.add_parser("brief", help="write a brief file and print the dispatch line")
    brief.add_argument("role", choices=paths.ROLES)
    brief.add_argument("slug")
    brief.add_argument("--strict", action="store_true", help="refuse planner/worker brief with 0 file:line refs")
    brief.add_argument("--no-check", metavar="REASON", default=None, help="worker brief without Verifiable check needs a non-empty reason")
    brief.set_defaults(func=brief_dispatch.cmd_brief)

    dispatch = sub.add_parser("dispatch", help="prompt a live agent, and prove it started")
    dispatch.add_argument("role", choices=paths.ROLES)
    dispatch.add_argument("slug")
    dispatch.set_defaults(func=brief_dispatch.cmd_dispatch)

    fresh = sub.add_parser("fresh", help="new session in the same pane; refuses mid-slice")
    fresh.add_argument("role", choices=[role for role in paths.ROLES if role != "foreman"])
    fresh.add_argument("slug")
    fresh.add_argument("--keep-old", action="store_true", help="leave the previous session on disk")
    fresh.set_defaults(func=lifecycle.cmd_fresh)

    retire = sub.add_parser("retire", help="close a family's panes, delete its sessions")
    retire.add_argument("target", help="slug, or one agent name")
    retire.add_argument("--force", action="store_true",
                        help="close panes even while working/blocked; bypasses the busy refusal only (writes no registry last_force)")
    retire.add_argument("--keep-sessions", action="store_true", help="leave the transcripts behind")
    retire.set_defaults(func=lifecycle.cmd_retire)

    prune_p = sub.add_parser("prune", help="sweep dead agent sessions and stale pane ids")
    prune_p.add_argument("--apply", action="store_true", help="delete, do not just report")
    prune_p.add_argument("--close-orphans", action="store_true",
                         help="with --apply, also close the idle panes listed and unlisted agentless orphan panes")
    prune_p.add_argument("--older-than", type=float, default=1.0, metavar="HOURS")
    prune_p.add_argument("--idle-hours", type=float, default=paths.IDLE, metavar="HOURS",
                         help="leave a family alone until it has been idle this long")
    prune_p.add_argument("--all-workspaces", action="store_true",
                         help="prune every workspace, not just this pane's (default)")
    prune_p.set_defaults(func=prune.cmd_prune)

    pack = sub.add_parser("reviewpack", help="the diff as one file for a reviewer")
    pack.add_argument("slug")
    pack.add_argument("rev", nargs="?", default="HEAD")
    pack.add_argument("--repo", default=os.getcwd())
    pack.set_defaults(func=reviewpack.cmd_reviewpack)

    watch = sub.add_parser("watch", help="the event watcher (daemon)")
    watch.add_argument("--pane")
    watch.add_argument("--workspace")
    watch.add_argument("--restart", action="store_true")
    watch.add_argument("--stop", action="store_true")
    watch.add_argument("--selftest", action="store_true")
    watch.add_argument("--print-wake", metavar="AGENT")
    watch.add_argument("--print-wake-status", default=None)
    watch.add_argument("wake_status", nargs="?", default=None, help="status for --print-wake")
    watch.set_defaults(func=watcher.cmd_watch)

    status = sub.add_parser("status", help="what is running, and where")
    status.add_argument("slug", nargs="?", default=None)
    status.set_defaults(func=status_doctor.cmd_status)

    doctor = sub.add_parser("doctor", help="check the wiring this skill depends on")
    doctor.set_defaults(func=status_doctor.cmd_doctor)

    extensions_p = sub.add_parser("extensions", help="list shipped extensions and their plain-pi discovery links")
    extensions_p.add_argument("--link", action="store_true", help="create/replace discovery symlinks, remove stale ordo-* ones")
    extensions_p.set_defaults(func=status_doctor.cmd_extensions)

    migrate_p = sub.add_parser("migrate-state", help="split a flat shared state root into per-tree directories")
    migrate_p.set_defaults(func=cmd_migrate_state)

    registry_p = sub.add_parser("registry", help="read or update one registry record (locked)")
    regsub = registry_p.add_subparsers(dest="registry_command", required=True)
    reg_get = regsub.add_parser("get", help="print a record, or one key of it, as JSON")
    reg_get.add_argument("slug")
    reg_get.add_argument("key", nargs="?", default=None)
    reg_get.set_defaults(func=registry.cmd_registry_get)
    reg_set = regsub.add_parser("set", help="set one field of a record from a JSON value")
    reg_set.add_argument("slug")
    reg_set.add_argument("key")
    reg_set.add_argument("value", metavar="json-value")
    reg_set.add_argument("--force", action="store_true",
                         help="bypass the shipped gate, recorded as last_force; the verify key is still refused even with --force")
    reg_set.set_defaults(func=registry.cmd_registry_set)
    reg_init = regsub.add_parser("init", help="create a planning registry record")
    reg_init.add_argument("slug")
    reg_init.add_argument("--task", required=True)
    reg_init.set_defaults(func=registry.cmd_registry_init)

    verify_p = sub.add_parser("verify", help="run acceptance_cmd in the record (shipping) worktree; prints exit/head/tree/worktree")
    verify_p.add_argument("slug")
    verify_p.add_argument("--timeout", type=verify._timeout_arg, default=None, metavar="SECONDS",
                          help=f"bound the run in seconds (record acceptance_timeout or 600, max {registry.VERIFY_MAX_TIMEOUT_S})")
    verify_p.add_argument("--reuse", action="store_true",
                          help="reuse stored verify iff rechecked clean at current HEAD now; refused falls through to a run")
    verify_p.set_defaults(func=verify.cmd_verify)

    land_p = sub.add_parser("land", help="land a commit on green (verified, staged, retired), or init green")
    land_p.add_argument("slug", nargs="?", default=None,
                        help="slug (required, also for --init-green)")
    land_p.add_argument("--commit", metavar="REF", default=None,
                        help="commit to merge onto green")
    land_p.add_argument("--init-green", action="store_true",
                        help="set refs/ordo/green to shipping HEAD after acceptance passes")
    land_p.set_defaults(func=land.cmd_land)

    args = parser.parse_args(argv)
    try:
        if getattr(args, "command", None) == "watch" and getattr(args, "selftest", False):
            from .selftest import selftest
            return selftest()
        if (getattr(args, "command", None) == "watch"
                and (getattr(args, "restart", False) or getattr(args, "stop", False))):
            paths.refuse_leaf("run the watcher")
            _pane = args.pane or paths.require_pane()
            _root = paths.resolve_root(_pane)
            if args.stop:
                _caller = paths.self_pane()
                if _caller:
                    _caller_root = paths.resolve_root(_caller)
                    if _caller_root != _caller:
                        print(f"watch --stop from non-root {_caller} does not stop the tree watcher for root {_caller_root}")
                        return 1
            if _root != _pane and args.stop:
                print(f"watch --stop from non-root {_pane} does not stop the tree watcher for root {_root}")
                return 1
            if _root != _pane:
                print(spawn.ensure_watcher(_pane))
                try:
                    print("\n".join(paths._tail_lines(paths.LOG, 4)))
                except OSError:
                    print("(no log yet)")
                return 0
        return args.func(args)
    except paths.OrqError as error:
        print(f"orq: {error}", file=sys.stderr)
        return 1
