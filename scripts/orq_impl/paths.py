"""Path constants and plumbing shared by every orq_impl module.

Extracted from orq.py (batch A); bottom of the DAG: imports no orq_impl module.
__file__ here is scripts/orq_impl/paths.py, so SKILL is parents[2] and ENTRY
(parents[1] / "orq.py") is the resolved shim the watcher daemon re-execs.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parents[2]
AGENTS = SKILL / "agents"


def shipped_extensions() -> list[Path]:
    """Every shipped extension, sorted: the one list spawn, doctor and the link command iterate."""
    return sorted((SKILL / "extensions").glob("*.ts"))


ENTRY = Path(__file__).resolve().parents[1] / "orq.py"  # resolved shim path
# Pi copy isolation: state root is ORDO_PI_TMP when set (exact root, never
# the live ORQ_TMP), else a per-tree directory under BASE/trees/<tree>. BASE
# defaults to persistent ~/.local/state/ordo. The tree key is the herdr
# workspace (falling back to the pane id prefix, then 'unscoped'), so every
# Angel tree owns its own tasks.json, briefs, out, sessions, watcher files
# and locks without any manual configuration. An explicit ORDO_PI_TMP still
# means one exact root (hermetic tests/overrides). An explicit absolute value
# resolving to (or inside) the live Angel state dir or the default ordo state
# dir, or a relative value, is refused at import instead of writing there.
def _tree_key(env=None) -> str:
    env = os.environ if env is None else env
    ws = (env.get("HERDR_WORKSPACE_ID") or "").strip()
    if not ws:
        pane = (env.get("HERDR_PANE_ID") or "").strip()
        if ":" in pane:
            ws = pane.split(":", 1)[0]
    key = re.sub(r"[^A-Za-z0-9._-]+", "_", ws).strip("._-")
    return key or "unscoped"


_RAW_TMP = os.environ.get("ORDO_PI_TMP")
if _RAW_TMP:
    TMP = Path(_RAW_TMP).expanduser()
    BASE = TMP
    LEGACY = TMP
else:
    BASE = Path.home() / ".local/state/ordo"
    TMP = BASE / "trees" / _tree_key()
    LEGACY = BASE
if _RAW_TMP and not TMP.is_absolute():
    raise SystemExit(
        "orq: refusing ORDO_PI_TMP relative path (must be absolute); "
        "unset ORDO_PI_TMP or point it at an isolated temp root")
if _RAW_TMP and any(TMP.resolve().is_relative_to((Path.home() / d).resolve())
                     for d in (".local/state/angel", ".local/state/ordo")):
    raise SystemExit(
        "orq: refusing ORDO_PI_TMP pointing at the persistent ordo/Angel state dir; "
        "unset ORDO_PI_TMP or point it at an isolated temp root")
LOG = TMP / "herdr-watch.log"
OUT = TMP / "out"
BRIEFS = TMP / "briefs"
REVIEWS = TMP / "review"
STATE = TMP / "tasks.json"
SOCKET_PATH = Path(os.environ.get("HERDR_SOCKET_PATH") or Path.home() / ".config/herdr/herdr.sock")
ROLES = ("foreman", "planner", "worker", "reviewer", "scout", "researcher")
# The family is two levels: Angel -> foreman -> {planner, worker, reviewer, scout, researcher}.
# What a role may spawn comes from the `subagents:` line in agents/<role>.md;
# `orq spawn` refuses anything else. The agent name carries the role.
SPAWNERS = ("angel", "foreman")
LEAF_ROLES = ("planner", "worker", "reviewer", "scout", "researcher")
SLUG_RE = re.compile(r"^[a-z0-9]{4,16}(v\d+)?(-\d+)?$")

# Tier-1 status contract: only these backend statuses pass through verbatim;
# anything else becomes internal "unknown" (never a faked "working").
TIER1_STATUSES = frozenset({"working", "idle", "done", "blocked"})


def tier1_status(status) -> str:
    return status if status in TIER1_STATUSES else "unknown"

def _envnum(name: str, default: float) -> float:
    raw = os.environ.get(name, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float("nan")
    if not math.isfinite(value):
        print(f"orq: warning: invalid {name}={raw!r}; using default {float(default)} (env units)", file=sys.stderr)
        return float(default)
    return value


def _hold_max_s() -> float:
    # policy: sibling-working settle hold cap, default 120s; env
    # HERDR_WATCH_HOLD_MAX_MS int ms >=0 (0 = kill-switch: coalesce only);
    # invalid/negative -> default, via the _envnum idiom.
    try:
        ms = _envnum("HERDR_WATCH_HOLD_MAX_MS", 120000)
    except ValueError:
        return 120.0
    if not math.isfinite(ms) or ms < 0 or ms != int(ms):
        return 120.0
    return ms / 1000


def _chain_cap_s() -> float:
    # policy: chain join window, default 120s; env
    # HERDR_WATCH_CHAIN_CAP_MS int ms >=0 (0 stops new chain registration,
    # legacy sibling hold for new settles; in-flight chains finish by
    # completion, no flush cap); invalid/negative -> default, via _hold_max_s idiom.
    try:
        ms = _envnum("HERDR_WATCH_CHAIN_CAP_MS", 120000)
    except ValueError:
        return 120.0
    if not math.isfinite(ms) or ms < 0 or ms != int(ms):
        return 120.0
    return ms / 1000


HOLD_MAX = _hold_max_s()
COALESCE = _envnum("HERDR_WATCH_COALESCE_MS", 3000) / 1000
QUIET = _envnum("HERDR_WATCH_QUIET_MS", 1200000) / 1000
QUIET_ROUNDS = 4
MAX_PENDING = 6
STATE_MAX_AGE_S = 6 * 3600  # policy: v2 persisted keys older than this are ignored on load
LOG_ROTATE_BYTES = 10 * 1024 * 1024  # policy: rotate LOG past 10MB to a single .1 backup
BATCH_CAP = 1800
OUTBOX_BACKOFF_BASE_S = 5.0  # policy: first outbox retry delay, doubles per failed attempt
OUTBOX_BACKOFF_CAP_S = 60.0  # policy: outbox retry delay cap
OUTBOX_MAX_ATTEMPTS = 5  # policy: dead-letter the outbox head after this many failed deliveries
OUTBOX_BUSY_DEAD_AGE_S = 30 * 60  # policy: a busy outbox entry older than this dead-letters


def busy_counts() -> bool:
    # Rollback (wakefixv3): ORQ_OUTBOX_BUSY_COUNTS=1 restores counting busy
    # deferrals as attempts. Read dynamically so tests can toggle it.
    return os.environ.get("ORQ_OUTBOX_BUSY_COUNTS") == "1"


def hold_scope_all() -> bool:
    # Rollback (wakefixv3): ORQ_HOLD_SCOPE=all restores the all-pane hold.
    return os.environ.get("ORQ_HOLD_SCOPE") == "all"
TICK = _envnum("ORQ_TICK_S", 10.0)
# Own-pane absence in a snapshot is not death: snapshots arrive as subsets
# (2026-12-05 10:57Z and 11:00Z dropped whole panes and both watchers in the
# workspace exited on it). Only a long run of healthy snapshots with no sign
# of the own pane means the pane really was retired under us.
PANE_MISSING_GRACE = _envnum("HERDR_WATCH_PANE_MISSING_S", 600)
ABSENT_TICKS = 60  # healthy ticks a missing pane is retained in the baseline
SWEEP = _envnum("ORQ_SWEEP_S", 1800.0)  # how often the watcher looks for families nobody is using
IDLE = 2.0      # hours untouched before such a family is retired
HOLD = "hold"


class OrqError(RuntimeError):
    pass


# --- plumbing ---------------------------------------------------------------


def now() -> float:
    return time.monotonic()


def log(line: str, pane: str | None = None) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        try:
            if LOG.stat().st_size > LOG_ROTATE_BYTES:  # policy: >10MB, single .1
                LOG.replace(Path(str(LOG) + ".1"))
        except OSError:
            pass  # rotation failure dropped silently; append below unaffected
        with LOG.open("a") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.000Z [{pane or '-'}] {line}\n")
    except OSError:
        pass


def _tail_lines(path: Path, count: int = 200) -> list[str]:
    """Last `count` lines via seek-end block reads; never a full-file read
    unless the file itself is within the final block(s). OSError propagates."""
    if count <= 0:
        return []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        pos = handle.tell()
        data = b""
        while pos > 0 and data.count(b"\n") <= count:
            step = min(65536, pos)
            pos -= step
            handle.seek(pos)
            data = handle.read(step) + data
    return data.decode(errors="replace").splitlines()[-count:]


def run(cmd: list[str], timeout: float = 60, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, cwd=str(cwd) if cwd else None
    )


def herdr_json(*args: str, timeout: float = 60) -> dict:
    proc = run(["herdr", *args], timeout=timeout)
    if proc.returncode != 0:
        raise OrqError(f"herdr {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise OrqError(f"herdr {' '.join(args)}: not JSON ({error})") from error


def snapshot_agents() -> list:
    return herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])


def lingering(record, live) -> bool:
    return (
        record.get("stage") in ("planning", "working", "review")
        and not any(name in live for name in (record.get("agents") or {}))
    )


def atomic_write(tmp: Path, target: Path, text: str) -> None:
    tmp.write_text(text)
    tmp.replace(target)


def self_pane() -> str:
    return os.environ.get("HERDR_PANE_ID", "")


def self_ws() -> str:
    return os.environ.get("HERDR_WORKSPACE_ID", "")


def require_pane() -> str:
    pane = self_pane()
    if not pane:
        raise OrqError("HERDR_PANE_ID unset: run this from the orchestrator's pane, not a detached shell")
    return pane


def agent_rows(ws: str | None = None) -> list[dict]:
    agents = herdr_json("agent", "list").get("result", {}).get("agents", [])
    rows = []
    for agent in agents:
        if not agent.get("name"):
            continue
        if ws and agent.get("workspace_id") != ws:
            continue
        rows.append(agent)
    return rows


def pane_rows(ws: str | None = None) -> list[dict]:
    panes = herdr_json("pane", "list").get("result", {}).get("panes", [])
    rows = []
    for pane in panes:
        if not isinstance(pane, dict) or not isinstance(pane.get("pane_id"), str) or not pane["pane_id"]:
            continue
        if ws and pane.get("workspace_id") != ws:
            continue
        rows.append(pane)
    return rows


def caller_name() -> str | None:
    """This pane's full agent name (e.g. `foreman-<slug>`), or None when unnamed.

    New alongside `caller_role()`: the role alone discards the slug, and the
    spawn ownership gate needs the family the caller belongs to. Same pane
    lookup idiom as `caller_role()`; None is not refused (see there).
    """
    pane = self_pane()
    if not pane:
        return None
    for row in agent_rows():
        if row.get("pane_id") == pane:
            return row.get("name") or None
    return None


def caller_role() -> str | None:
    """The role in this pane's agent name, or None when it carries none.

    `orq spawn` names every agent `<role>-<slug>`, so the prefix before the
    first dash is the role. The orchestrator's own pane has no agent name and
    a hand-started one may be named anything: None is not refused, because a
    guard that cannot see the caller is not a reason to block it.
    """
    name = caller_name()
    if not name:
        return None
    return name.split("-", 1)[0] or None


def subagents_of(role: str) -> tuple[str, ...]:
    """Roles `<role>` may spawn, from the `subagents:` line in agents/<role>.md.

    A missing line/file or `none` means the role spawns nothing.
    """
    try:
        text = (AGENTS / f"{role}.md").read_text()
    except OSError:
        return ()
    found = re.search(r"^subagents:\s*(.+)$", text, re.MULTILINE)
    if not found:
        return ()
    raw = found.group(1).strip()
    if raw.lower() in ("", "none", "-"):
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def persistent_of(role: str) -> bool:
    """Whether `<role>` keeps its thread, from the `persistent:` line in agents/<role>.md.

    Strict on purpose: a missing line/file or a typo is an error, never a
    silent reset/persist choice.
    """
    path = AGENTS / f"{role}.md"
    try:
        text = path.read_text()
    except OSError as error:
        raise OrqError(f"no role profile for {role}: {error}") from error
    found = re.search(r"^persistent:\s*(.+)$", text, re.MULTILINE)
    if not found:
        raise OrqError(f"no persistent: line in {path}")
    raw = found.group(1).strip()
    if raw == "true":
        return True
    if raw == "false":
        return False
    raise OrqError(f"bad persistent: {raw!r} in {path} (want true or false)")


def caller_may_manage(caller: str | None, caller_name: str | None, target_name: str) -> bool:
    """Whether `caller` may brief/dispatch `target_name`.

    Angel and unnamed panes manage any name. Any other role manages its own
    name and `<role>-<slug>` for a role in its profile `subagents:` line,
    inside its own family (a trailing slice `-N` ignored).
    """
    if caller is None or caller == "angel":
        return True
    if caller not in ROLES:
        return False
    if caller_name and target_name == caller_name:
        return True
    role = target_name.split("-", 1)[0]
    if role not in subagents_of(caller):
        return False

    def family_of(value: str) -> str:
        return re.sub(r"-\d+$", "", value)

    c_slug = caller_name.split("-", 1)[1] if caller_name and "-" in caller_name else ""
    t_slug = target_name.split("-", 1)[1] if "-" in target_name else ""
    return family_of(c_slug) == family_of(t_slug)


def refuse_leaf(action: str) -> None:
    """The mutators are not for leaves: a leaf has no family to manage."""
    caller = caller_role()
    if caller in LEAF_ROLES:
        raise OrqError(
            f"refusing: {caller} is a leaf role and cannot {action}. "
            f"Only {' and '.join(SPAWNERS)} manage agents; report the need upward."
        )
    if caller is not None and caller not in ("angel", "foreman"):
        raise OrqError(
            f"refusing: unknown caller role {caller!r} cannot {action}. "
            f"Only {' and '.join(SPAWNERS)} manage agents; report the need upward."
        )


def pane_slug(pane: str) -> str:
    return pane.replace(":", "-")


def pane_from_slug(slug: str) -> str:
    # Inverse of pane_slug for the first dash only (declared_root precedent):
    # "w9-foreman-x" -> "w9:foreman-x".
    return slug.replace("-", ":", 1)


def control_file(name: str) -> Path:
    """A per-pane control file: the legacy one while it exists, else the new root.

    The watcher running now holds the old paths in memory until it restarts, so
    reads and writes stay on the legacy file it knows. Nothing migrates it away:
    `watch --restart` only unlinks the pid file, as it always did.
    """
    legacy = LEGACY / name
    return legacy if legacy.exists() else TMP / name


def input_file(root: Path, name: str) -> Path:
    """A file written under the new root, read from the legacy copy if absent."""
    path = root / name
    legacy = LEGACY / root.name / name
    return legacy if not path.exists() and legacy.exists() else path


def list_file(pane: str) -> Path:
    return control_file(f"herdr-watch-panes.{pane_slug(pane)}")


# A pending-pane record is written by spawn once its pane exists and removed
# when the spawn owns the pane (success) or closes it. The grace exceeds
# spawn's own start timeout (50 s run, 30 s herdr), so an active spawn is
# never raced; a killed spawn leaves the file for prune to retry later.
PENDING_GRACE = 120.0


def pending_pane_file(pane: str) -> Path:
    return TMP / f"herdr-pending-pane.{pane_slug(pane)}.json"


def write_pending_pane(pane: str, name: str = "") -> Path:
    path = pending_pane_file(pane)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    atomic_write(tmp, path, json.dumps({"pane_id": pane, "name": name, "ts": time.time()}))
    return path


def clear_pending_pane(pane: str) -> None:
    pending_pane_file(pane).unlink(missing_ok=True)


def pending_pane_rows() -> list[dict]:
    rows = []
    for path in sorted(TMP.glob("herdr-pending-pane.*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        # A string id is required: a hand-corrupted file must not crash
        # pane_slug (called when prune clears an absent pane's record).
        pane_id = data.get("pane_id")
        if not isinstance(pane_id, str) or not pane_id:
            continue
        rows.append(data)
    return rows


def pid_file(pane: str) -> Path:
    return control_file(f"herdr-watch.{pane_slug(pane)}.pid")


def inbox_file(pane: str) -> Path:
    return control_file(f"wake-inbox.{pane_slug(pane)}.md")


def state_file(pane: str) -> Path:
    return control_file(f"herdr-watch-state.{pane_slug(pane)}.json")


def watcher_log_file(pane: str) -> Path:
    return control_file(f"herdr-watch.{pane_slug(pane)}.log")


def dead_file(pane: str) -> Path:
    return control_file(f"watch-{pane_slug(pane)}.dead")


def meter_file() -> Path:
    return control_file("meter.jsonl")


def tree_map_file(root: str) -> Path:
    return control_file(f"herdr-watch-tree.{pane_slug(root)}.json")


def tree_map_files() -> list[Path]:
    return sorted({*TMP.glob("herdr-watch-tree.*.json"), *LEGACY.glob("herdr-watch-tree.*.json")})


def read_tree_map_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if "root" in data and not isinstance(data["root"], str):
        return None
    if "workspace" in data and not isinstance(data["workspace"], str):
        return None
    panes = data.get("panes")
    if not isinstance(panes, dict) or not panes:
        return None
    for entry in panes.values():
        if not isinstance(entry, dict):
            return None
        parent = entry.get("parent")
        if parent is not None and not isinstance(parent, str):
            return None
    return data


def read_tree_map(root: str) -> dict | None:
    if root == "":
        return None
    return read_tree_map_file(tree_map_file(root))


def write_tree_map(root: str, data: dict) -> None:
    path = tree_map_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    atomic_write(tmp, path, json.dumps(data, sort_keys=True))


@contextlib.contextmanager
def tree_map_lock(root: str):
    # Mirrors registry_lock (registry.py:52-68): writer path only, lock
    # failure raises OrqError, never proceeds unlocked. Lock file always
    # under TMP (canonical), never LEGACY, even for a legacy map file.
    # Callers never hold the registry lock while taking this lock.
    lock_path = TMP / f"herdr-watch-tree.{pane_slug(root)}.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = lock_path.open("a")
    except OSError as error:
        raise OrqError(f"tree map lock unavailable ({lock_path}: {error})") from error
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as error:
            raise OrqError(f"tree map lock unavailable ({lock_path}: {error})") from error
        yield


def declared_root(data: dict, path: Path) -> str:
    root = data.get("root") or path.stem.removeprefix("herdr-watch-tree.").replace("-", ":", 1)
    return root if isinstance(root, str) else str(root)


def resolve_root(pane: str) -> str:
    if pane == "":
        return ""
    candidates = []
    for path in tree_map_files():
        data = read_tree_map_file(path)
        if data is None or pane not in data["panes"]:
            continue
        panes = data["panes"]
        declared = data.get("root") or ""
        if not isinstance(declared, str):
            declared = str(declared)
        visited = {pane}
        depth = 0
        current = pane
        while True:
            entry = panes.get(current)
            parent = entry.get("parent") if isinstance(entry, dict) else None
            if not isinstance(parent, str) or not parent or parent == current or parent in visited or parent not in panes:
                break
            visited.add(parent)
            depth += 1
            current = parent
        walked_top = current
        reaches = bool(declared) and declared in visited
        candidates.append((reaches, depth, walked_top, declared))
    if not candidates:
        return pane
    candidates.sort(key=lambda c: (not c[0], -c[1], c[2]))
    reaches, _depth, walked_top, declared = candidates[0]
    if reaches:
        return walked_top
    return declared if declared else walked_top


def record_tree_spawn(spawner: str, pane_id: str, name: str, role: str, slug: str, workspace: str) -> str:
    root = resolve_root(spawner)
    with tree_map_lock(root):
        data = read_tree_map(root)
        if data is None:
            data = {"root": root, "workspace": workspace,
                    "panes": {root: {"name": "", "parent": None, "role": "", "slug": ""}}}
        elif not data.get("workspace"):
            data["workspace"] = workspace
        data["panes"][pane_id] = {"name": name, "parent": spawner, "role": role, "slug": slug}
        write_tree_map(root, data)
        return root


def register_chain_dispatch(recipient: str, pane_id: str, *,
                            working: set[str] | None = None) -> str | None:
    """Freeze this dispatch into the recipient's current chain (tree map).

    Returns the chain id, or None (legacy fallback) when the cap kill-switch
    is 0, there is no valid tree map, or pane_id is not recipient's child.
    A dispatch joins an unexpired chain of this recipient iff >=1 member is
    in the proven working set; else it starts a new chain. Joining never
    extends cap_wall. Never raises on a malformed chains entry: it is skipped.
    """
    if not recipient or not pane_id or recipient == pane_id:
        return None
    cap = _chain_cap_s()
    if cap <= 0:
        return None
    root = resolve_root(recipient)
    # Unlocked pre-check (re-validated under the lock below): no map or a
    # non-child pane returns None without deriving the working set.
    _pre = read_tree_map(root)
    _pre_panes = _pre.get("panes") if isinstance(_pre, dict) else None
    _pre_entry = _pre_panes.get(pane_id) if isinstance(_pre_panes, dict) else None
    if not isinstance(_pre_entry, dict) or _pre_entry.get("parent") != recipient:
        return None
    if working is None:
        # Best-effort derive from the same live rows watchstate uses
        # (pane_id / agent_status); failure => empty => create, never join.
        # Derived BEFORE the tree lock so a slow snapshot never holds it.
        try:
            working = {row.get("pane_id") for row in snapshot_agents()
                       if isinstance(row, dict) and row.get("agent_status") == "working"
                       and isinstance(row.get("pane_id"), str)}
        except Exception:
            working = set()
    with tree_map_lock(root):
        data = read_tree_map(root)
        if data is None:
            return None
        panes = data.get("panes")
        entry = panes.get(pane_id) if isinstance(panes, dict) else None
        if not isinstance(entry, dict) or entry.get("parent") != recipient:
            return None
        now = time.time()
        raw_chains = data.get("chains")
        chains = raw_chains if isinstance(raw_chains, dict) else {}

        def _valid(rec):
            return (isinstance(rec, dict) and isinstance(rec.get("recipient"), str)
                    and isinstance(rec.get("members"), list)
                    and all(isinstance(m, str) for m in rec["members"])
                    and isinstance(rec.get("cap_wall"), (int, float))
                    and not isinstance(rec.get("cap_wall"), bool))

        # Detach this pane from any existing chain of this recipient (a pane is
        # in at most one chain per recipient); drop now-empty chains.
        for cid in list(chains):
            rec = chains[cid]
            if _valid(rec) and rec["recipient"] == recipient and pane_id in rec["members"]:
                rec["members"] = [m for m in rec["members"] if m != pane_id]
                if not rec["members"]:
                    del chains[cid]
        join_id = None
        join_created = None
        for cid, rec in chains.items():
            if not _valid(rec) or rec["recipient"] != recipient or rec["cap_wall"] <= now:
                continue
            if any(m in working for m in rec["members"]):
                created = rec.get("created_wall")
                created = created if isinstance(created, (int, float)) else 0.0
                if join_id is None or created < join_created:
                    join_id, join_created = cid, created
        if join_id is not None:
            chains[join_id]["members"].append(pane_id)
            data["chains"] = chains
            write_tree_map(root, data)
            return join_id
        base = f"{pane_slug(recipient)}-{int(now * 1000)}"
        cid = base
        suffix = 2
        while cid in chains:
            cid = f"{base}-{suffix}"
            suffix += 1
        chains[cid] = {"recipient": recipient, "members": [pane_id],
                       "created_wall": now, "cap_wall": now + cap}
        data["chains"] = chains
        write_tree_map(root, data)
        return cid


def remove_tree_panes(pane_ids: list[str]) -> list[str]:
    wanted = set(pane_ids)
    removed: list[str] = []
    for path in tree_map_files():
        data = read_tree_map_file(path)
        if data is None:
            continue
        # Per-file lock keyed by the declared root; the read that keys it is
        # only a hint, so re-read under the lock before modify/write/unlink.
        with tree_map_lock(declared_root(data, path)):
            data = read_tree_map_file(path)
            if data is None:
                continue
            panes = data["panes"]
            root_id = declared_root(data, path)
            hits = wanted & set(panes)
            raw_chains = data.get("chains") if isinstance(data.get("chains"), dict) else {}
            chain_hits = any(isinstance(rec, dict) and isinstance(rec.get("members"), list)
                             and wanted & {m for m in rec["members"] if isinstance(m, str)}
                             for rec in raw_chains.values())
            if not hits and root_id not in wanted and not chain_hits:
                continue
            remaining = {pid: entry for pid, entry in panes.items() if pid not in hits}
            if root_id in wanted:
                path.unlink(missing_ok=True)
                removed.append(root_id)
            elif not remaining:
                path.unlink(missing_ok=True)
            else:
                data["panes"] = remaining
                if isinstance(data.get("chains"), dict):
                    chains = {}
                    for cid, rec in data["chains"].items():
                        if isinstance(rec, dict) and isinstance(rec.get("members"), list):
                            members = [m for m in rec["members"]
                                       if not isinstance(m, str) or m not in wanted]
                            if members:
                                rec = dict(rec)
                                rec["members"] = members
                                chains[cid] = rec
                        else:
                            chains[cid] = rec
                    data["chains"] = chains
                tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                atomic_write(tmp, path, json.dumps(data, sort_keys=True))
    return sorted(removed)


def legacy_allow(pane: str) -> list[str]:
    try:
        lines = list_file(pane).read_text().splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip()]


def read_allow(pane: str) -> list[str]:
    data = read_tree_map(pane)
    if data is not None:
        declared = data.get("root")
        if declared and declared != pane:
            return legacy_allow(pane)
        ids = list(data["panes"].keys())
        root_id = data.get("root") or pane
        # write_tree_map sorts keys, so pin the root first explicitly (brief Q3).
        front = root_id if root_id in ids else (pane if pane in ids else None)
        if front is not None:
            ids.remove(front)
            ids.insert(0, front)
        return ids
    return legacy_allow(pane)


def child_re(slug: str) -> re.Pattern:
    return re.compile(rf"^(?:{'|'.join(LEAF_ROLES)})-{re.escape(slug)}(-\d+)?$")


def iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_pid(pane: str) -> int | None:
    try:
        return int(pid_file(pane).read_text().strip())
    except (OSError, ValueError):
        return None


def _pid_is_our_watcher(pid: int, pane: str) -> bool:
    """True only if /proc/<pid>/cmdline shows a watch invocation for pane.
    Unreadable /proc (dead, permission) is treated as not-ours: B-5."""
    try:
        parts = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    argv = [part.decode(errors="replace") for part in parts if part]
    return "watch" in argv and pane in argv


def watcher_dead(pane: str) -> str | None:
    # shortcut: display-only pid-alive check (a recycled pid reads as alive
    # here); the signalling paths verify _pid_is_our_watcher before acting.
    pid = read_pid(pane)
    if pid and pid_alive(pid):
        return None
    try:
        text = dead_file(pane).read_text().splitlines()[0]
    except (OSError, IndexError):
        return None
    wall, _, error = text.partition(" ")
    return f"watcher dead since {wall or 'unknown'}: {error or 'unknown error'}"


def stop_watcher(pane: str) -> int | None:
    pid = read_pid(pane)
    if not pid:
        return None
    if not pid_alive(pid) or not _pid_is_our_watcher(pid, pane):
        pid_file(pane).unlink(missing_ok=True)
        return None
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pid_file(pane).unlink(missing_ok=True)
        return None
    for _ in range(20):
        if not pid_alive(pid):
            break
        time.sleep(0.1)
    if pid_alive(pid):
        return None
    pid_file(pane).unlink(missing_ok=True)
    return pid


def pi_sessions_dir() -> Path:
    return TMP / "pi-sessions"


def pi_prompts_dir() -> Path:
    return TMP / "prompts"


# Same sid shapes prune accepts (prune._SID_RE): dashed uuid or uuid4hex.
_SID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32}")


def _valid_sid(sid) -> bool:
    return isinstance(sid, str) and bool(_SID_RE.fullmatch(sid))


def _filename_sid(path: Path) -> str:
    name = path.name[: -len(".jsonl")] if path.name.endswith(".jsonl") else path.name
    return name.rsplit("_", 1)[-1]


def _first_line_id(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            first = handle.readline(65536).decode(errors="replace").strip()
        data = json.loads(first) if first else None
    except (OSError, ValueError):
        return None
    return data.get("id") if isinstance(data, dict) and isinstance(data.get("id"), str) else None


def pi_session_files() -> list[Path]:
    root = pi_sessions_dir()
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def pi_session_file(sid: str | None) -> Path | None:
    """Session file for exact sid token: filename last segment, then first-line id."""
    if not _valid_sid(sid):
        return None
    files = pi_session_files()
    for path in files:
        if _filename_sid(path) == sid:
            return path
    for path in files:
        if _first_line_id(path) == sid:
            return path
    return None


def pi_session_size(sid: str | None) -> int:
    path = pi_session_file(sid)
    if path is None:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def delete_session(session: dict) -> bool:
    """Unlink pi-session file(s) matching the exact sid token; missing = success."""
    sid = session.get("id") if isinstance(session, dict) else None
    if not _valid_sid(sid):
        return False
    root_matches = [p for p in pi_session_files()
                    if _filename_sid(p) == sid or _first_line_id(p) == sid]
    ok = True
    for path in root_matches:
        try:
            path.unlink()
        except OSError:
            ok = False
    return ok
