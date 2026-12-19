"""Spawn: role models, ownership gate, watcher ensure, cmd_spawn.

Extracted from orq.py (batch A). Caller identity (agent_rows/caller_name/
caller_role/refuse_leaf) lives in paths.py, the bottom of the DAG, so
registry/verify/prune/watcher need no spawn (or cli) import for it; this
module imports registry one-way.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import paths, registry

# Readiness bound for `herdr agent start`: a healthy start took ~3 s;
# 30 s is herdr's own default.
START_TIMEOUT_MS = 30000


def role_models(role: str) -> list[str]:
    """Ordered `models:` list in agents/<role>.md; empty entries refused."""
    profile = paths.AGENTS / f"{role}.md"
    try:
        text = profile.read_text()
    except OSError as error:
        raise paths.OrqError(f"no role profile for {role}: {error}") from error
    found = re.search(r"^models:[ \t]*(.*)$", text, re.MULTILINE)
    if not found:
        raise paths.OrqError(f"no models: line in {profile}")
    entries = [part.strip() for part in found.group(1).split(",")]
    if not entries or any(not entry for entry in entries):
        raise paths.OrqError(f"bad models: line in {profile} (want comma-separated provider/model[:thinking])")
    return entries


def pi_model_refs() -> set[str]:
    """`provider/model` refs in `pi --list-models`; empty when pi is unavailable."""
    try:
        proc = paths.run(["pi", "--list-models"], timeout=30)
    except Exception:
        return set()
    if proc.returncode != 0:
        return set()
    return {f"{parts[0]}/{parts[1]}" for parts in (line.split() for line in (proc.stdout or "").splitlines()) if len(parts) >= 2}


def role_model(role: str) -> str:
    """First `models:` entry pi's model list knows (spawn preflight)."""
    entries = role_models(role)
    for entry in entries:
        parse_model(entry)
    known = pi_model_refs()
    for entry in entries:
        if parse_model(entry)[0] in known:
            return entry
    raise paths.OrqError(f"no models: entry known to pi in {paths.AGENTS / f'{role}.md'} ({', '.join(entries)})")


THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def parse_model(model: str) -> tuple[str, str]:
    """Parse `provider/id[:level]` (legacy `provider/id#level`) -> (ref, level).

    No suffix means explicit `medium`. Rejects no-slash/empty/trailing-sep
    and unknown thinking levels.
    """
    raw = str(model or "").strip()
    bad = paths.OrqError(f"bad model {raw[:80]!r} (want provider/model[:thinking])")
    if not raw or any(c.isspace() for c in raw):
        raise bad
    if "#" in raw:
        base, _, level = raw.partition("#")
        if not level or ":" in base:
            raise bad
    elif ":" in raw.rpartition("/")[2]:
        base, _, level = raw.rpartition(":")
        if not level:
            raise bad
    else:
        base, level = raw, "medium"
    if level not in THINKING_LEVELS:
        raise bad
    provider, sep, model_id = base.partition("/")
    if (not sep or not provider or not model_id or ":" in provider or "#" in provider
            or ":" in model_id or "#" in model_id):
        raise bad
    return f"{provider}/{model_id}", level


def new_sid() -> str:
    return uuid.uuid4().hex


def pi_argv(role: str, name: str, pane_id: str, override: str | None, sid: str) -> list[str]:
    """The one pi `agent start` argv builder (spawn, fresh, dry-run).

    The profile extension (``-e profile.ts --profile <role>``) is the sole
    applier of the profile pin, prompt and tool list; Python passes only
    the tokens below. An explicit ``--model`` override is the exception:
    it is validated here and passed through, with ``--profile-keep-model``
    telling the extension to leave model/thinking alone.
    """
    tail = [
        "--name", name,
        "--session-id", sid, "--session-dir", str(paths.pi_sessions_dir()),
        "--skill", str(paths.SKILL / "SKILL.md"),
    ]
    if override is not None:
        model_ref, level = parse_model(override)
        tail += ["--model", model_ref, "--thinking", level]
    tail += [tok for p in paths.shipped_extensions() for tok in ("-e", str(p))]
    tail += ["--profile", role]
    if override is not None:
        tail.append("--profile-keep-model")
    return [
        "herdr", "agent", "start", name, "--kind", "pi", "--pane", str(pane_id),
        "--timeout", str(START_TIMEOUT_MS), "--",
        *tail,
    ]


def reset_agent(role: str, name: str, row: dict, *, keep_old: bool = False) -> str:
    """Reset the agent in `row` to a new session on its pane; return the new sid.

    Shared by `fresh`, spawn-when-exists and dispatch (non-persistent roles).
    The old transcript is deleted unless keep_old: the whole point of the
    reset is that the old context stops being paid for.
    """
    if row.get("agent_status") in ("working", "blocked"):
        raise paths.OrqError(f"refusing: {name} is {row.get('agent_status')}; reset it between briefs, not during one")
    role_model(role)  # bare preflight: fails before old-session deletion
    old_sid = registry.agent_sid(name, row)
    sid = new_sid()
    argv = pi_argv(role, name, row["pane_id"], None, sid)
    try:
        paths.herdr_json(*argv[1:])
    except Exception:
        try:
            paths.delete_session({"id": sid, "directory": row.get("cwd")})
        except Exception:
            print(f"warning: failed to delete new session {sid} after attach failure", file=sys.stderr)
        raise
    print(f"reset {name} -> new session, pane {row['pane_id']}")

    def _record_sid(registry_data):
        changed = False
        for record in registry_data.values():
            if isinstance(record, dict) and isinstance(record.get("agents"), dict) \
                    and name in record["agents"] and isinstance(record["agents"][name], dict):
                record["agents"][name]["sid"] = sid
                record["agents"][name]["prompted_sid"] = None
                changed = True
        return changed

    try:
        registry.registry_update(_record_sid)
    except paths.OrqError as error:
        print(f"warning: registry sid update failed for {name}: {error}", file=sys.stderr)

    if old_sid and old_sid != sid and not keep_old:
        if paths.delete_session({"id": old_sid, "directory": row.get("cwd")}):
            print(f"old session deleted: {old_sid}")
        else:
            print(f"old session kept (delete failed): {old_sid} (--keep-old to silence)")
    return sid


def check_spawn_ownership(caller_name: str | None, target_role: str, target_slug: str) -> None:
    """Subagent gate for `cmd_spawn`, pure in its arguments (see selftest matrix).

    A caller's profile `subagents:` line lists the roles it may spawn; None
    (an unnamed pane, like Angel's) is not refused. A named caller with no
    listed subagents spawns nothing. Non-angel callers may spawn only inside
    their own family, where family strips a trailing `-N` slice suffix, so
    `foreman-<slug>` may spawn `worker-<slug>-2` and vice versa.
    """
    if not caller_name:
        return
    caller = caller_name.split("-", 1)[0]
    if caller not in ("angel", *paths.ROLES):
        raise paths.OrqError(
            f"refusing: unknown caller role {caller!r} cannot spawn agents; "
            "report the need upward."
        )
    allowed = paths.subagents_of(caller)
    if target_role not in allowed:
        if not allowed:
            raise paths.OrqError(
                f"refusing: {caller} is a leaf role and cannot spawn agents. "
                "Only roles whose profile lists subagents spawn; report the need upward."
            )
        raise paths.OrqError(
            f"refusing: {caller} cannot spawn {target_role}; "
            f"its profile lists subagents: {', '.join(allowed)}"
        )
    if caller == "angel":
        return
    caller_slug = caller_name.split("-", 1)[1] if "-" in caller_name else ""

    def family_of(value: str) -> str:
        return re.sub(r"-\d+$", "", value)

    if family_of(caller_slug) != family_of(target_slug):
        raise paths.OrqError(
            f"refusing: {caller_name} (family {family_of(caller_slug)!r}) cannot spawn "
            f"{target_role}-{target_slug} (family {family_of(target_slug)!r}); "
            f"{caller} spawns only its own family"
        )


def ensure_watcher(pane: str) -> str:
    arg_pane = pane
    pane = paths.resolve_root(pane)
    lock_path = paths.TMP / "orq.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    started_pid: int | None = None
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pid = paths.read_pid(pane)
        if pid and paths.pid_alive(pid) and paths._pid_is_our_watcher(pid, pane):
            if pane == arg_pane:
                return f"watcher running (pid {pid})"
            return f"watcher running (pid {pid}) for root {pane}"
        workspace = (paths.read_tree_map(pane) or {}).get("workspace") or paths.self_ws()
        env = dict(os.environ)
        if workspace:
            env["HERDR_WORKSPACE_ID"] = workspace
        with paths.watcher_log_file(pane).open("a") as log_handle:
            paths.dead_file(pane).unlink(missing_ok=True)
            child = subprocess.Popen(
                [sys.executable, str(paths.ENTRY), "watch", "--pane", pane, "--workspace", workspace],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_handle,
                start_new_session=True,
                close_fds=True,
                env=env,
            )
        paths.pid_file(pane).write_text(str(child.pid))
        started_pid = child.pid
    # Survival sleep outside the flock: the lock is released (with-block exit)
    # before sleeping, so other ensure_watcher callers are not blocked on it.
    time.sleep(0.6)
    if pane == arg_pane:
        return f"watcher started (pid {started_pid})"
    return f"watcher started (pid {started_pid}) for root {pane}"


def start_failure_detail(pane_id: str) -> str:
    """Pane snapshot lines that explain a failed `herdr agent start`.

    Keeps the lines the pi CLI marks as `Error:`/`Hint:`; with none,
    falls back to the last 5 non-empty snapshot lines. Empty when the
    pane cannot be read.
    """
    try:
        proc = paths.run(["herdr", "pane", "read", str(pane_id), "--lines", "40"], timeout=15)
    except Exception:
        return ""
    lines = [line.strip() for line in f"{proc.stdout or ''}\n{proc.stderr or ''}".splitlines()]
    picked = [line for line in lines if line.startswith(("Error:", "Hint:"))]
    if not picked:
        picked = [line for line in lines if line][-5:]
    return "\n".join(picked).strip()[:1000]


def cmd_spawn(args) -> int:
    role, slug = args.role, args.slug
    if role not in paths.ROLES:
        raise paths.OrqError(f"role must be one of {', '.join(paths.ROLES)}")
    # Placement: here, before the dry-run return and any session creation,
    # so a dry-run validates --model "" too.
    if getattr(args, "model", None) == "":
        raise paths.OrqError('refusing: --model "" is empty; pass a provider/model or omit --model')
    registry.validate_slug(slug)
    if role == "foreman":
        try:
            record = registry.load_registry().get(slug)
        except paths.OrqError:
            record = None
        if record is None:
            raise paths.OrqError(
                f"refusing: no registry record for {slug}; create it first: "
                f"orq registry init {slug} --task \"<text>\""
            )
        if (
            isinstance(record, dict)
            and not record.get("scope")
            and not getattr(args, "no_scope", None)
            and not record.get("no_scope_reason")
        ):
            raise paths.OrqError(
                f"refusing: {slug} has no scope; add one to the record, "
                f"or pass --no-scope \"<reason>\""
            )
        if not isinstance(record, dict) and not getattr(args, "no_scope", None):
            raise paths.OrqError(
                f"refusing: {slug} has no scope; add one to the record, "
                f"or pass --no-scope \"<reason>\""
            )
    name = f"{role}-{slug}"
    persistent = paths.persistent_of(role)
    existing = next((row for row in paths.agent_rows() if row["name"] == name), None)
    if existing is not None:
        if persistent:
            print(f"exists: {name}")
            return 0
        if args.dry_run:
            print(f"would reset: {name} pane={existing.get('pane_id')}")
            return 0
        paths.require_pane()
        check_spawn_ownership(paths.caller_name(), role, slug)
        reset_agent(role, name, existing)
        print(ensure_watcher(paths.require_pane()))
        return 0
    model = getattr(args, "model", None) or role_model(role)
    workdir = Path(os.environ.get("HERDR_SPAWN_CWD") or os.getcwd()).resolve()

    if args.dry_run:
        print(f"workdir: {workdir}")
        print("pane:    herdr pane split --current --direction down --new-tab")
        print(f"agent:   {' '.join(pi_argv(role, name, '<pane_id>', getattr(args, 'model', None), new_sid()))} (no initial message)")
        return 0

    # Gate-first: pane + ownership before any session/pane creation; the
    # dry-run above stays pane-less on purpose.
    paths.require_pane()
    caller = paths.caller_name()
    check_spawn_ownership(caller, role, slug)

    _spawn_t0 = time.monotonic()
    parse_model(model)  # validate before any pane exists
    sid = new_sid()
    paths.log(f"spawn timing sid {name}: {time.monotonic() - _spawn_t0:.3f}s", paths.self_pane() or None)

    pane_id = None
    try:
        _split_t0 = time.monotonic()
        pane = paths.herdr_json("pane", "split", "--current", "--direction", "down", "--cwd", str(workdir), "--no-focus")
        pane_id = pane.get("result", {}).get("pane", {}).get("pane_id")
        moved = paths.herdr_json("pane", "move", pane_id, "--new-tab", "--label", name, "--no-focus")
        pane_id = moved.get("result", {}).get("move_result", {}).get("pane_id") or pane_id
        paths.write_pending_pane(pane_id, name)
        paths.log(f"spawn timing split-move {name}: {time.monotonic() - _split_t0:.3f}s", paths.self_pane() or None)

        _start_t0 = time.monotonic()
        started = None
        last = ""
        try:
            started = paths.run(
                pi_argv(role, name, pane_id, getattr(args, "model", None), sid),
                timeout=50,
            )
            last = (started.stderr or started.stdout).strip()
        except subprocess.TimeoutExpired as error:
            last = str(error)
        started_ok = False
        if started is not None and started.returncode == 0:
            try:
                started_ok = bool(json.loads(started.stdout).get("result", {}).get("agent"))
            except (json.JSONDecodeError, AttributeError):
                started_ok = False
        if not started_ok:
            detail = start_failure_detail(pane_id)
            reason = "\n".join(part for part in (detail, last.strip()[:300]) if part)[:1200]
            raise paths.OrqError(f"start failed: {reason}")
        paths.log(f"spawn timing start {name}: {time.monotonic() - _start_t0:.3f}s", paths.self_pane() or None)

        existing = paths.read_allow(paths.require_pane())
        if pane_id not in existing:
            with paths.list_file(paths.require_pane()).open("a") as handle:
                handle.write(f"{pane_id}\n")
        paths.record_tree_spawn(paths.require_pane(), pane_id, name, role, slug, paths.self_ws())
        paths.clear_pending_pane(pane_id)
        # The watcher drops a settle only when a record exists whose stage is
        # not live (`record is not None` in retired_family); spawn writes
        # stage=working so this family is explicitly live, not merely no-record.
        # A slice (`3dchart-2`) writes into its own full-slug record when one
        # exists, else into the stripped family record under the full name.
        def mutate(registry):
            family = slug if isinstance(registry.get(slug), dict) else re.sub(r"-\d+$", "", slug)
            record = registry.setdefault(family, {"task": "", "created": paths.iso()})
            record["stage"] = "working"
            record.setdefault("agents", {})[name] = {
                "role": role, "sid": sid, "prompted_sid": None, "parent": caller}
            if role == "foreman" and getattr(args, "no_scope", None):
                record["no_scope_reason"] = args.no_scope
                if slug != family and isinstance(registry.get(slug), dict):
                    registry[slug]["no_scope_reason"] = args.no_scope

        registry.registry_update(mutate)
    except Exception:
        try:
            # Clear the pending record only once the pane is really gone: a
            # failed close leaves it for a later prune to retry.
            if pane_id and paths.run(["herdr", "pane", "close", pane_id], timeout=30).returncode == 0:
                paths.clear_pending_pane(pane_id)
        except Exception:
            pass
        try:
            if sid:
                paths.delete_session({"id": sid, "directory": str(workdir)})
        except Exception:
            pass
        try:
            if pane_id:
                remaining = [p for p in paths.legacy_allow(paths.require_pane()) if p != pane_id]
                paths.list_file(paths.require_pane()).write_text("".join(f"{p}\n" for p in remaining))
                paths.remove_tree_panes([pane_id])
        except Exception:
            pass
        raise
    print(f"spawned {name} pane={pane_id}")
    print(ensure_watcher(paths.require_pane()))
    return 0
