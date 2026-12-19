"""Status and doctor.

Extracted from orq.py (batch B). Cross-module names are read via the
defining module (paths./registry./spawn.) at call time.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import lean, paths, registry, spawn

GLOBAL_EXTENSIONS = Path.home() / ".pi" / "agent" / "extensions"


def _shipped_links(root: Path) -> dict[Path, Path]:
    """Expected discovery link under root -> the shipped extension it supplies."""
    return {root / f"ordo-{ext.name}": ext for ext in paths.shipped_extensions()}


def _extension_link_ok(link: Path, shipped: Path) -> bool:
    """A symlink to `shipped` under an allowed skill dir, with a readable target."""
    if not link.is_symlink():
        return False
    try:
        resolved = link.resolve()
    except OSError:
        return False
    if not resolved.is_file():
        return False
    allowed = (paths.SKILL.resolve(),
               Path.home() / ".agents" / "skills" / "ordo-orchestration")
    return any(resolved == (base / "extensions" / shipped.name).resolve() for base in allowed)


def _extension_rule(root: Path) -> tuple[list[Path], list[Path]]:
    """(conflicting entries, missing expected links) under a plain-pi discovery dir.

    One rule: every shipped `extensions/<name>.ts` is supplied by a correct
    `ordo-<name>.ts` symlink. An entry that is not such a link conflicts when
    its name is `ordo-*`, it resolves into an ordo-orchestration extensions
    dir, or it shadows a shipped extension in any extensions dir.
    """
    expected = _shipped_links(root)
    correct = {link for link, shipped in expected.items() if _extension_link_ok(link, shipped)}
    missing = sorted(link for link in expected if link not in correct)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return [], missing
    shipped_names = {shipped.name for shipped in expected.values()}
    conflicts: list[Path] = []
    for entry in entries:
        if entry in correct:
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            resolved = entry
        if (entry.name.startswith("ordo-")
                or any(part.name == "extensions" and part.parent.name == "ordo-orchestration"
                       for part in (resolved, *resolved.parents))
                or (resolved.name in shipped_names
                    and any(part.name == "extensions" for part in resolved.parents))):
            conflicts.append(entry)
    return conflicts, missing


def _global_extension_conflicts(root: Path) -> list[Path]:
    """Entries under the global extensions dir that shadow what spawn loads."""
    return _extension_rule(root)[0]


def dead_letter_count(pane: str | None = None) -> int:
    """Rows across wake-dead.<pane>.jsonl files (one pane, or all panes)."""
    seen: set[Path] = set()
    total = 0
    if pane:
        candidates = [paths.TMP / f"wake-dead.{paths.pane_slug(pane)}.jsonl",
                      paths.LEGACY / f"wake-dead.{paths.pane_slug(pane)}.jsonl"]
    else:
        candidates = list(paths.TMP.glob("wake-dead.*.jsonl")) \
            + list(paths.LEGACY.glob("wake-dead.*.jsonl"))
    for path in candidates:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            continue
        seen.add(key)
        try:
            with path.open(errors="replace") as handle:
                total += sum(1 for line in handle if line.strip())
        except OSError:
            continue
    return total


def _cmd_status_slug(slug: str) -> int:
    registry.validate_slug(slug)
    reg = registry.load_registry()
    record = reg.get(slug) if isinstance(reg, dict) else None
    effective = slug
    if record is None and isinstance(reg, dict):
        denumbered = re.sub(r"-\d+$", "", slug)
        record = reg.get(denumbered)
        if record is not None:
            effective = denumbered
    if not isinstance(record, dict):
        raise paths.OrqError(f"unknown slug: {slug}")
    stage = record.get("stage")
    target = f"foreman-{effective}"
    row = None
    for cand in paths.agent_rows():
        if isinstance(cand, dict) and cand.get("name") == target:
            row = cand
            break
    pane_status = None
    if row is not None:
        pane_status = row.get("agent_status") or row.get("status") or "-"
    report_path = paths.input_file(paths.OUT, f"foreman-{effective}.md")
    report_exists = report_path.exists()
    token = ""
    _rep = lean.report_head(target)
    if _rep:
        for _line in _rep["head"].split("\n"):
            _m = re.match(r"status\s*:\s*(.*)", _line.lstrip(), re.I)
            if _m:
                _words = _m.group(1).split()
                token = _words[0].lower() if _words else ""
                break
    blocked = pane_status == "blocked" or token in ("blocked", "failed", "error")
    if (not blocked and pane_status in ("done", "idle")
            and (token in ("done", "shipped") or stage == "shipped")):
        verdict = "finished"
    elif row is not None:
        verdict = "not finished"
    else:
        verdict = "unknown"
    print(f"status for {slug}:")
    print(f"verdict: {verdict}")
    if row is not None:
        print(f"pane: {target} {pane_status} ({row.get('pane_id') or '-'}, {row.get('workspace_id') or '-'})")
    else:
        print(f"pane: {target} gone (-, -)")
    print(f"stage: {stage or '-'}")
    print(f"report: {report_path} ({'exists' if report_exists else 'missing'})")
    # Watcher resolution: tolerant glob over TMP+LEGACY, winner newest mention.
    def _mentions(payload, section):
        if section == "panes":
            panes = payload.get("panes") if isinstance(payload, dict) else None
            if isinstance(panes, dict):
                return any(isinstance(v, dict) and v.get("name") == target for v in panes.values())
            return False
        if section == "pending":
            pending = payload.get("pending") if isinstance(payload, dict) else None
            if isinstance(pending, list):
                return any((isinstance(e, dict) and e.get("name") == target) or e == target for e in pending)
            return False
        announced = payload.get("announced") if isinstance(payload, dict) else None
        if isinstance(announced, dict):
            return target in announced
        if isinstance(announced, list):
            return any((isinstance(e, (list, tuple)) and e and e[0] == target)
                       or (isinstance(e, dict) and e.get("name") == target) or e == target for e in announced)
        return False

    kept = []
    seen = set()
    candidates = []
    for root in (paths.TMP, paths.LEGACY):
        try:
            candidates.extend(root.glob("herdr-watch-state.*.json"))
        except OSError:
            continue
    for path in sorted(set(candidates), key=lambda p: str(p)):
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            continue
        seen.add(key)
        try:
            payload = json.loads(path.read_text(errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if not (_mentions(payload, "panes") or _mentions(payload, "pending") or _mentions(payload, "announced")):
            continue
        saved = payload.get("saved_wall")
        saved_num = saved if isinstance(saved, (int, float)) and not isinstance(saved, bool) else 0
        kept.append((path, payload, saved_num))
    if not kept:
        print("watcher-state: none found")
        print("pending: - (no watcher state)")
        print("outbox: - (no watcher state)")
        print("announced: - (no watcher state)")
        return 0
    kept.sort(key=lambda item: (-item[2], str(item[0])))
    path, payload, saved_num = kept[0]
    printable_saved = saved_num if isinstance(payload.get("saved_wall"), (int, float)) else None
    saved_disp = str(int(printable_saved)) if printable_saved is not None else "-"
    fresh = printable_saved is not None and (time.time() - printable_saved) <= paths.STATE_MAX_AGE_S
    print(f"watcher-state: {path} saved_wall={saved_disp} {'fresh' if fresh else 'stale'}")
    pending = payload.get("pending") if isinstance(payload.get("pending"), list) else []
    print(f"pending: {'yes' if _mentions(payload, 'pending') else 'no'} ({target} in persisted pending, {len(pending)} total)")
    matched_slug = path.name
    if matched_slug.startswith("herdr-watch-state.") and matched_slug.endswith(".json"):
        matched_slug = matched_slug[len("herdr-watch-state."):-len(".json")]
    inbox_path = paths.control_file(f"wake-inbox.{matched_slug}.md")
    count = 0
    in_outbox = False
    try:
        text = inbox_path.read_text(errors="replace")
    except OSError:
        text = ""
    lines = [line for line in text.splitlines() if line.strip()]
    if lines:
        entries = []
        structured_ok = True
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                structured_ok = False
                break
            if not isinstance(entry, dict) or not isinstance(entry.get("message"), str):
                structured_ok = False
                break
            entries.append(entry)
        if structured_ok:
            count = len(entries)
            for entry in entries:
                announced = entry.get("announced") if isinstance(entry.get("announced"), list) else []
                if any(isinstance(pair, (list, tuple)) and len(pair) == 2 and pair[0] == target for pair in announced):
                    in_outbox = True
                    break
        else:
            count = 1
            in_outbox = target in text
    print(f"outbox: {count} queued, {target} in outbox: {'yes' if in_outbox else 'no'}")
    print(f"announced: {'yes' if _mentions(payload, 'announced') else 'no'}")
    return 0


def cmd_status(_args) -> int:
    slug = getattr(_args, "slug", None)
    if slug is not None:
        return _cmd_status_slug(slug)
    pane = paths.self_pane()
    ws = paths.self_ws()
    print(f"pane {pane or '-'}  workspace {ws or '-'}")
    root = paths.resolve_root(pane) if pane else ""
    pid = paths.read_pid(root) if pane else None
    dead_line = paths.watcher_dead(root) if pane else None
    if dead_line:
        suffix = "" if root == pane else f" -> orq watch --restart --pane {root}"
        print(f"FAIL {dead_line}{suffix}")
    elif pid and paths.pid_alive(pid):
        if root == pane:
            print(f"watcher pid {pid} (running)")
        else:
            print(f"watcher pid {pid} (running) for root {root}")
    elif root == pane:
        print("watcher: not running  -> orq watch --restart")
    else:
        print(f"watcher: not running  -> orq watch --restart --pane {root}")

    # Single snapshot: fetch once unscoped, partition locally by workspace.
    all_rows = [row for row in paths.agent_rows() if isinstance(row, dict)]
    rows = [row for row in all_rows if not ws or row.get("workspace_id") == ws]
    others = [row for row in all_rows if ws and row.get("workspace_id") != ws]
    listed = set(paths.read_allow(root)) if pane else set()
    reg = registry.load_registry()
    if not isinstance(reg, dict):
        print(f"warning: registry is not an object ({type(reg).__name__}); treating as empty")
        reg = {}
    stages = {}
    skipped = 0
    for slug, record in reg.items():
        if not isinstance(record, dict):
            skipped += 1
            continue
        agents = record.get("agents")
        if not isinstance(agents, dict):
            continue
        for name in agents:
            stages[name] = record.get("stage")
    if skipped:
        print(f"warning: skipped {skipped} non-dict registry record(s)")
    print("\nfamily:")
    for row in sorted(rows, key=lambda item: item.get("name") or ""):
        name = row.get("name") or "-"
        pane_id = row.get("pane_id") or "-"
        mark = "*" if pane_id in listed else " "
        print(f" {mark} {name:<28} {str(row.get('agent_status')):<8} "
              f"{pane_id:<8} {stages.get(name) or '-'}")
    if not rows:
        print("  (none in this workspace)")
    if others:
        print(f"\nelsewhere ({len(others)} agent(s) in other workspaces):")
        for row in sorted(others, key=lambda item: item.get("name") or ""):
            print(f"   {(row.get('name') or '-'):<28} {str(row.get('agent_status')):<8} "
                  f"{(row.get('pane_id') or '-'):<8} {row.get('workspace_id')}")
        print("  sweep them with: orq prune")
    dead = listed - {row["pane_id"] for row in rows if row.get("pane_id")}
    if dead:
        print(f"\nstale watch entries: {len(dead)} (orq retire <slug>, or they are ignored)")
    print(f"dead-letter wakes: {dead_letter_count(pane or None)}")
    print(f"\nregistry: {len(reg)} record(s) in {paths.STATE}")
    return 0


def _shell_block_span(text: str) -> str | None:
    """The shared `1. **Shell reads.**` rule span in SKILL.md (up to the next
    numbered item), trailing newlines stripped (normalisation for the doctor
    hash check)."""
    match = re.search(r"^1\. \*\*Shell reads\.\*\*", text, re.MULTILINE)
    if not match:
        return None
    nxt = re.search(r"^2\. ", text[match.end():], re.MULTILINE)
    end = match.end() + nxt.start() if nxt else len(text)
    return text[match.start():end].rstrip("\n")


def _shell_block_state(root: Path) -> tuple[dict[str, str], list[str]]:
    """(sha256 of the shared shell rule, bad source names) over SKILL.md in
    root; a missing/unreadable shell rule counts bad."""
    hashes: dict[str, str] = {}
    try:
        span = _shell_block_span((root / "SKILL.md").read_text())
    except OSError:
        span = None
    if span is not None:
        hashes["SKILL"] = hashlib.sha256(span.encode()).hexdigest()
    return hashes, ([] if hashes else ["SKILL"])


def cmd_doctor(_args) -> int:
    checks: list[tuple[bool, str]] = []
    warnings: list[str] = []

    def check(ok: bool, label: str) -> None:
        checks.append((ok, label))
        print(f"{'OK  ' if ok else 'FAIL'} {label}")

    def warn(ok: bool, label: str) -> None:
        if ok:
            print(f"OK   {label}")
        else:
            warnings.append(label)
            print(f"WARN {label}")

    pane = paths.self_pane()
    ws = paths.self_ws()
    check(os.environ.get("HERDR_ENV") == "1", f"HERDR_ENV=1 (got {os.environ.get('HERDR_ENV') or 'unset'})")
    check(bool(pane), f"HERDR_PANE_ID set (got {pane or 'unset'})")
    check(bool(shutil.which("herdr")), "herdr on PATH")
    check(paths.ENTRY.exists() and paths.ENTRY.is_relative_to(paths.SKILL / "scripts"),
          f"entry is temp copy ({paths.ENTRY})")
    check(paths.SOCKET_PATH.exists(), f"socket {paths.SOCKET_PATH}")
    check(sys.version_info >= (3, 9), f"python {sys.version.split()[0]}")
    rtk = shutil.which("rtk")
    check(rtk is not None, f"rtk on PATH ({rtk or 'missing'})")
    pi = shutil.which("pi")
    check(pi is not None, f"pi on PATH ({pi or 'missing'})")
    if pi:
        try:
            proc = paths.run(["pi", "--version"], timeout=15)
            version = (proc.stdout or proc.stderr or "").strip().splitlines()
            check(proc.returncode == 0, f"pi version ({version[0] if version else 'unavailable'})")
        except Exception as error:
            check(False, f"pi version ({error})")
    DOCTOR_ROLES = (*paths.ROLES, "angel")
    for role in DOCTOR_ROLES:
        profile = paths.AGENTS / f"{role}.md"
        try:
            text = profile.read_text()
        except (OSError, UnicodeError) as error:
            check(False, f"{role}.md profile read ({error})")
            continue
        size = len(text.encode())
        check(size <= 4096, f"{role}.md size <= 4096 B ({size} B)")
        warn("Procedure:" in text, f"{role}.md Procedure: line")
    try:
        _skill_text = (paths.SKILL / "SKILL.md").read_text()
    except OSError as error:
        _skill_text = ""
        warn(False, f"SKILL.md readable ({error})")
    warn("rtk " in _skill_text, "shared SKILL.md carries the rtk rule")
    _fm = _skill_text.split("---", 2)
    _fm_ok = len(_fm) >= 3 and "\nname: " in _fm[1] and "\ndescription: " in _fm[1]
    for _line in (_fm[1].splitlines() if len(_fm) >= 3 else []):
        if _line.startswith("description: "):
            _val = _line[len("description: "):]
            if ": " in _val and _val[:1] not in ("'", '"'):
                _fm_ok = False
    check(_fm_ok, "SKILL.md frontmatter has name and description with YAML-safe values")

    _extension_conflicts, _extension_missing = _extension_rule(GLOBAL_EXTENSIONS)
    if _extension_conflicts:
        check(False, "conflicting global ordo extension(s): "
              + ", ".join(str(path) for path in _extension_conflicts)
              + " (remove them; only a symlink resolving to the installed or this skill's extension is allowed)")
    else:
        check(True, f"no conflicting global ordo extension under {GLOBAL_EXTENSIONS}")

    _shipped = paths.shipped_extensions()
    _ext_dir = paths.SKILL / "extensions"
    check(_ext_dir.is_dir() and bool(_shipped), f"extensions dir has shipped extensions ({len(_shipped)} under {_ext_dir})")
    if _extension_missing:
        check(False, "plain-pi discovery dir missing shipped extension(s): "
              + ", ".join(str(path) for path in _extension_missing)
              + " (run: python3 scripts/orq.py extensions --link)")
    else:
        check(True, f"plain-pi discovery dir supplies every shipped extension ({len(_shipped)}/{len(_shipped)} under {GLOBAL_EXTENSIONS})")

    for _ext in _shipped:
        check(_ext.is_file(), f"{_ext.name} extension readable ({_ext})")

    model_lists: dict[str, list[str]] = {}
    for role in DOCTOR_ROLES:
        check((paths.AGENTS / f"{role}.md").exists(), f"agent profile {role}.md readable ({paths.AGENTS / f'{role}.md'})")
        try:
            entries = spawn.role_models(role)
            for entry in entries:
                spawn.parse_model(entry)
            model_lists[role] = entries
            print(f"model {role}: {', '.join(entries)}")
        except paths.OrqError as error:
            check(False, f"{role}.md models line ({error})")
    bases = set()
    for entries in model_lists.values():
        for entry in entries:
            bases.add(spawn.parse_model(entry)[0])
    warn(len(bases) <= 1, "all role models identical" if len(bases) <= 1 else "role models differ: " + ", ".join(f"{r}={', '.join(model_lists[r])}" for r in DOCTOR_ROLES if r in model_lists))
    if pi and bases:
        known = spawn.pi_model_refs()
        for base in sorted(bases):
            check(base in known, f"pi --list-models has {base}")
    try:
        proc = paths.run(["herdr", "integration", "status"], timeout=30)
        row = next((line.strip() for line in (proc.stdout or "").splitlines() if line.strip().startswith("pi:")), "")
        if "not installed" in row:
            warn(False, f"herdr pi integration: {row} (expected not-installed)")
        elif row:
            warn(True, f"herdr pi integration: {row}")
        else:
            warn(False, "herdr pi integration: status unavailable")
    except Exception as error:
        warn(False, f"herdr pi integration: status unavailable ({error})")
    _shell_hashes, _shell_bad = _shell_block_state(paths.SKILL)
    warn(not _shell_bad, "shared shell rule present in SKILL.md"
         + (f": {', '.join(_shell_bad)} missing" if _shell_bad
            else f" ({next(iter(_shell_hashes.values()))[:8]})"))

    try:
        reg = registry.load_registry()
        check(True, f"registry parses ({len(reg)} records)")
        live = {row["name"] for row in paths.agent_rows(ws or None)}
        lingering = [
            slug for slug, record in reg.items()
            if paths.lingering(record, live)
        ]
        warn(not lingering, f"live records with no live agent: {', '.join(lingering) or 'none'}")
    except (paths.OrqError, subprocess.SubprocessError) as error:
        check(False, f"registry: {error}")

    if pane:
        root = paths.resolve_root(pane)
        pid = paths.read_pid(root)
        dead_line = paths.watcher_dead(root)
        if dead_line:
            watcher_label = dead_line if root == pane else f"{dead_line} -> orq watch --restart --pane {root}"
            watcher_ok = False
        else:
            watcher_ok = bool(pid and paths.pid_alive(pid))
            if root == pane:
                watcher_label = f"watcher pid for {pane} ({pid or 'none'}) -> orq watch --restart"
            else:
                watcher_label = (f"watcher pid for {pane} (root {root}) ({pid or 'none'}) "
                                 f"-> orq watch --restart --pane {root}")
        try:
            caller = paths.caller_role()
        except (paths.OrqError, subprocess.SubprocessError) as error:
            warn(False, f"caller role lookup ({error})")
            caller = None
        # None/unnamed counts as check-required (detached/angel pane): FAIL
        # like angel/foreman; a leaf caller only WARNs on a missing watcher.
        if caller is None or caller in ("angel", "foreman"):
            check(watcher_ok, watcher_label)
        else:
            warn(watcher_ok, watcher_label)
        allow = paths.read_allow(root)
        try:
            live_panes = {row["pane_id"] for row in paths.agent_rows()}
        except (paths.OrqError, subprocess.SubprocessError) as error:
            warn(False, f"watch list live panes ({error})")
        else:
            dead = [item for item in allow if item not in live_panes]
            warn(not dead, f"watch list has {len(dead)} dead pane(s) (harmless, pruned by retire)")
        try:
            subscribed = any(f"[{root}] subscribed to" in line for line in paths._tail_lines(paths.LOG, 200))
        except OSError:
            subscribed = False
        warn(subscribed, f"watcher log has a subscription for {root} ({paths.LOG})")
        _dead_n = dead_letter_count(root)
        warn(_dead_n == 0, f"dead-letter wakes for {root}: {_dead_n} (wake-dead.{paths.pane_slug(root)}.jsonl)")
    check(os.access(paths.TMP, os.W_OK), f"{paths.TMP} writable")

    failures = [label for ok, label in checks if not ok]
    print(f"\n{len(checks) - len(failures)}/{len(checks)} ok, {len(warnings)} warning(s)")
    return 1 if failures else 0


def cmd_extensions(args) -> int:
    """List, or with --link repair, the plain-pi discovery links for shipped extensions."""
    link = bool(getattr(args, "link", False))
    root = GLOBAL_EXTENSIONS
    expected = _shipped_links(root)
    refused: list[Path] = []
    if link:
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            print(f"FAIL {root} ({error})")
            return 1
        for path, shipped in sorted(expected.items()):
            target = shipped.resolve()
            if path.is_symlink():
                if path.resolve() == target:
                    continue
                path.unlink()
            elif path.exists():
                refused.append(path)
                continue
            path.symlink_to(target)
        for entry in sorted(root.glob("ordo-*.ts")):
            if entry not in expected and entry.is_symlink():
                entry.unlink()
    conflicts, missing = _extension_rule(root)
    for path in sorted(expected):
        if path in missing:
            print(f"MISS {path} (run: python3 scripts/orq.py extensions --link)")
        else:
            print(f"OK   {path} -> {path.resolve()}")
    for entry in conflicts:
        try:
            target = entry.resolve()
        except OSError:
            target = entry
        print(f"CONFLICT {entry} -> {target}")
    for path in refused:
        print(f"REFUSED {path} (not a symlink; left untouched)")
    return 0 if not conflicts and not missing else 1
