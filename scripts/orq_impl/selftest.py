"""Selftest: the rules, proved without a socket or a model turn.

Extracted from orq.py (batch C3). Checks patch their defining orq_impl
module directly (``paths.run = ...``, ``prune.cmd_prune = ...``) and read
shared names via the defining module at call time; capture/restore dicts
read module attrs. Entry preserved: ``orq watch --selftest`` via cli.py.
The watcher module is imported as ``watcher_mod``: the selftest's main
fixture local is named ``watcher``, so the plain name would shadow it.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import brief_dispatch, cli, land, lean, lifecycle, migrate_state, paths, prune, registry, reviewpack, spawn, status_doctor, verify, watcher as watcher_mod


def _cap(*pairs):
    """Capture (module, attr) originals for _uncap; captures stay valid after restore."""
    return [(mod, name, getattr(mod, name)) for mod, name in pairs]


def _uncap(saved):
    for mod, name, value in saved:
        setattr(mod, name, value)


def _set(pairs):
    """Apply (module, attr, value) stubs; return capture for _uncap (discard if an outer capture governs)."""
    saved, seen = [], set()
    for mod, name, value in pairs:
        if (id(mod), name) not in seen:
            seen.add((id(mod), name))
            saved.append((mod, name, getattr(mod, name)))
        setattr(mod, name, value)
    return saved


def _capout(fn):
    """Run fn() capturing stdout; return (result, stdout text)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        return fn(), buf.getvalue()


def _capboth(fn):
    """Run fn() capturing stdout+stderr; return (result, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        return fn(), out.getvalue(), err.getvalue()


def _fake_run(log, stdout="", stderr="", rc=0, effect=None):
    """paths.run fake: append list(cmd) to log (a list, or a callable returning one)."""
    def run(cmd, timeout=60, cwd=None):
        (log() if callable(log) else log).append(list(cmd))
        if effect is not None:
            effect(cmd)
        return subprocess.CompletedProcess(
            cmd, rc(cmd) if callable(rc) else rc,
            stdout=stdout(cmd) if callable(stdout) else stdout, stderr=stderr)
    return run


def _row(name, pane_id, sid, status="idle", ws=None):
    """Agent row; ws=None omits workspace_id (retire shape), else prune shape."""
    row = {"name": name}
    if ws is not None:
        row["workspace_id"] = ws
    row.update(pane_id=pane_id, agent_status=status,
               agent_session={"value": sid}, cwd=None)
    return row


def _pane(name, status="idle"):
    return {"name": name, "status": status, "named": True}


def _git_repo(repo, tracked):
    """Init a temp git repo with tracked {relpath: text} committed (secs 21/27)."""
    for args in (["init", "-q"], ["config", "user.email", "selftest@example.invalid"],
                 ["config", "user.name", "selftest"]):
        paths.run(["git", "-C", str(repo), *args], timeout=30)
    for rel, text in tracked.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    paths.run(["git", "-C", str(repo), "add", *tracked], timeout=30)
    paths.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], timeout=30)


def _doctor_stubs(role="worker"):
    """The doctor stubs shared by secs 29/36/37 (caller_role returns role).

    GLOBAL_EXTENSIONS is a hermetic discovery dir rebuilt from the current
    shipped glob: call this again after patching paths.SKILL.
    """
    ext_root = paths.TMP / "selftest-doctor-extensions"
    shutil.rmtree(ext_root, ignore_errors=True)
    ext_root.mkdir(parents=True, exist_ok=True)
    for ext in paths.shipped_extensions():
        (ext_root / f"ordo-{ext.name}").symlink_to(ext.resolve())
    return _set([
        (status_doctor, "GLOBAL_EXTENSIONS", ext_root),
        (paths, "caller_role", lambda: role), (paths, "self_pane", lambda: "w9:pSelf"),
        (paths, "self_ws", lambda: ""), (paths, "read_pid", lambda pane: None),
        (paths, "watcher_dead", lambda pane: None), (paths, "pid_alive", lambda pid: False),
        (paths, "agent_rows", lambda *a, **k: []), (registry, "load_registry", lambda: {}),
        (paths, "read_allow", lambda pane: []), (paths, "resolve_root", lambda pane: pane),
    ])


def selftest() -> int:
    """The rules, proved without a socket or a model turn.

    These are the contract: coalescing, the foreman hold, a stale report, the
    quiet net, the `-2` slice suffix, snapshot reconciliation, and one announce
    per report. Port them before changing the daemon.
    """
    # Isolate every fake from live Angel state: rebind the roots before any
    # construction-time read (meter seed, read_allow) or call-time derivation.
    _real_paths = _cap((paths, "TMP"), (paths, "LEGACY"), (paths, "OUT"), (paths, "LOG"),
                         (paths, "BRIEFS"), (paths, "REVIEWS"), (paths, "STATE"))
    _iso_tmp = Path(tempfile.mkdtemp(prefix="orq-selftest-"))
    paths.TMP = _iso_tmp
    paths.LEGACY = _iso_tmp / "legacy"
    paths.LEGACY.mkdir(parents=True, exist_ok=True)
    paths.OUT = _iso_tmp / "out"
    paths.OUT.mkdir(parents=True, exist_ok=True)
    paths.BRIEFS = _iso_tmp / "briefs"
    paths.BRIEFS.mkdir(parents=True, exist_ok=True)
    paths.REVIEWS = _iso_tmp / "review"
    paths.REVIEWS.mkdir(parents=True, exist_ok=True)
    paths.STATE = _iso_tmp / "tasks.json"
    for name in ("foreman-solo", "foreman-stall", "foreman-report", "foreman-stale",
                 "foreman-quiet", "foreman-busy", "foreman-sliced", "foreman-report2",
                 "worker-solo", "worker-a", "worker-b", "worker-c", "worker-d",
                 "worker-lean-shipped", "worker-lean-long", "worker-lean-gone",
                 "worker-lean-missing", "worker-lean-blocked",
                 "worker-lean-batch-a", "worker-lean-batch-b", "worker-lean-batch-c"):
        try:
            (paths.OUT / f"{name}.md").unlink()
        except OSError:
            pass

    # The auto-retire guard: age is the session's last touch, not the pane's birth.
    aged = {"s": {"updated": (time.time() - 2 * 3600) * 1000},
            "t": {"updated": time.time() * 1000}}
    assert prune.idle_hours([{"agent_session": {"value": "s"}}], aged) > 1.9
    assert prune.idle_hours([{"agent_session": {"value": "t"}}], aged) < 0.1
    assert prune.idle_hours([{}], {}) == float("inf")

    pane = "w9:selftest"  # fixed fake identity: never the caller's live pane
    paths.LOG = paths.TMP / "herdr-watch.selftest.log"  # keep fake events out of the real log
    def fake_watcher(label, seq_map=None, snap_panes=None, fresh=True, *, pane_id=None,
                     allow=None, proof_wait_s=None, meter=False, refresh="snap", fresh_inbox=True,
                     deliver="stub", coalesce=0.3, hold_max=0.3):
        # Snapshot panes are explicitly allowed: empty allow admits nobody.
        snap_panes = snap_panes or {}
        w = watcher_mod.Watcher(pane if pane_id is None else pane_id, "",
                                allow=list(snap_panes) if allow is None else allow)
        suffix = f"-{label}" if label else ""
        w.state_path = paths.TMP / f"herdr-watch-state.selftest{suffix}.json"
        if fresh:
            w.state_path.unlink(missing_ok=True)
        w.inbox_path = paths.TMP / f"wake-inbox.selftest{suffix}.md"
        if fresh_inbox:
            w.inbox_path.unlink(missing_ok=True)
        if coalesce is not None:
            w.coalesce = coalesce
        if hold_max is not None:
            w.hold_max = hold_max  # fixture scale: legacy coalesce timings (P2-1 tests set their own)
        if proof_wait_s is not None:
            w.proof_wait_s = proof_wait_s
        w.meter_path = paths.TMP / f"meter.selftest-{label}.jsonl"
        if meter or fresh:
            w.meter_path.unlink(missing_ok=True)
        box: list[str] = []
        w.test_recipients: list = []
        if deliver != "keep":  # "keep": leave Watcher.__init__'s real _deliver bound
            def stub_deliver(message, recipient=None):
                box.append(message)
                w.test_recipients.append(recipient)

            w.deliver = stub_deliver
        if seq_map is not None:
            w.read_seq = lambda name: seq_map.get(name)
        if refresh == "snap":
            def snap() -> None:
                w.panes = {pid: dict(entry) for pid, entry in snap_panes.items()}
            w.refresh = snap
        elif refresh == "none":
            w.refresh = lambda: None
        return w, box

    seqs: dict[str, int] = {}
    watcher, sent = fake_watcher("", seqs, {}, allow=[], refresh="none", fresh_inbox=False)
    # A retired family's settle is not news: the session can outlive its pane.
    assert watcher.retired_family("worker-zz", {"zz": {"stage": "abandoned"}})
    assert watcher.retired_family("worker-zz", {"zz": {"stage": "retired"}})
    assert not watcher.retired_family("worker-zz", {"zz": {"stage": "working"}})
    # `shipped` is the family ending by itself: its settle must be delivered.
    assert not watcher.retired_family("worker-zz", {"zz": {"stage": "shipped"}})
    assert not watcher.retired_family("worker-zz", {})
    # A numbered family attempt is its own record: the retired parent must not
    # swallow its settles (reviewer-stablepairs-2, 2026-12-05T12:13Z).
    assert not watcher.retired_family(
        "reviewer-zz-2", {"zz": {"stage": "retired"}, "zz-2": {"stage": "working"}})
    assert watcher.retired_family(
        "reviewer-zz-2", {"zz-2": {"stage": "retired"}})
    assert watcher.retired_family(
        "worker-zz-2", {"zz": {"stage": "retired"}})
    assert watcher.shipped_family(
        "foreman-zz-2", {"zz": {"stage": "retired"}, "zz-2": {"stage": "shipped"}})
    assert not watcher.shipped_family(
        "foreman-zz-2", {"zz": {"stage": "shipped"}, "zz-2": {"stage": "working"}})
    family: dict[str, str] = {}
    watcher.live_family = lambda slug: [
        {"name": name, "status": status} for name, status in family.items()
        if paths.child_re(slug).match(name)
    ]

    def seed(pane_id: str, name: str, status: str) -> None:
        watcher.panes[pane_id] = {"name": name, "status": status, "named": True}
        # Seeded panes are explicitly allowed: empty allow now admits nobody.
        if pane_id not in watcher.allow:
            watcher.allow.append(pane_id)

    def wait(seconds: float) -> None:
        time.sleep(seconds)
        watcher.run_timers()

    failures = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        print(f"{'PASS' if ok else 'FAIL'} {label}{f' - {detail}' if detail else ''}")
        if not ok:
            failures += 1

    # 1. single chain: nobody else working -> one prompt, immediately.
    seed("w9:p2", "worker-solo", "working")
    watcher.ingest("w9:p2", "idle")
    check("single settle sends at once", len(sent) == 1, f"{len(sent)} prompt(s)")

    # 2. two children: the first settle is held, both ship as one message.
    seed("w9:p3", "worker-a", "working")
    seed("w9:p4", "worker-a-2", "working")  # same-family slice: sibling hold is family-scoped
    watcher.ingest("w9:p3", "done")
    check("busy sibling buffers instead of sending", len(sent) == 1, f"{len(sent)} prompt(s) so far")
    watcher.ingest("w9:p4", "idle")
    wait(watcher.coalesce + 0.4)
    check("both settles ship as one", len(sent) == 2, f"{len(sent)} prompt(s) total")
    check("batch names both children",
          "worker-a" in (sent[1] if len(sent) > 1 else "") and "worker-a-2" in (sent[1] if len(sent) > 1 else ""),
          (sent[1] if len(sent) > 1 else "").split("\n")[0])

    # 3. a child that starts again drops its held settle.
    seed("w9:p5", "worker-c", "working")
    seed("w9:p6", "worker-c-2", "working")  # same-family slice (see sec2)
    watcher.ingest("w9:p5", "done")
    watcher.ingest("w9:p5", "working")
    wait(watcher.coalesce + 0.4)
    check("re-entry cancels the stale settle", len(sent) == 2, f"{len(sent)} prompt(s) total")

    # 4. a block never waits behind the window.
    before = len(sent)
    started = time.monotonic()
    watcher.ingest("w9:p6", "blocked")
    elapsed_ms = (time.monotonic() - started) * 1000
    check("block flushes immediately", len(sent) == before + 1 and elapsed_ms < 500,
          f"{elapsed_ms:.0f}ms, {len(sent) - before} prompt(s)")

    # 5. an event for a pane outside the family (unknown/unnamed) is not a wake.
    quiet = len(sent)
    watcher.ingest("w9:p99", "done")
    check("outside-family pane stays quiet", len(sent) == quiet, f"{len(sent) - quiet} prompt(s)")

    # reset the fake family to quiet: check 3 deliberately left a child mid-flight.
    watcher.ingest("w9:p5", "done")
    watcher.ingest("w9:p6", "idle")
    wait(watcher.coalesce + 0.4)

    # 6. a foreman's between-steps settle is not news.
    held = len(sent)
    seed("w9:p7", "foreman-idle", "working")
    watcher.ingest("w9:p7", "idle")
    check("foreman idle without a report stays quiet", len(sent) == held, f"{len(sent) - held} prompt(s)")

    # 7. a report written during this turn is exactly the wake we want.
    seed("w9:pB", "foreman-report", "working")
    watcher.ingest("w9:pB", "working")
    (paths.OUT / "foreman-report.md").write_text("# foreman-report\n\nfinished\n")
    watcher.ingest("w9:pB", "idle")
    check("foreman with a report wakes", len(sent) == held + 1, f"{len(sent) - held - 1} prompt(s)")
    (paths.OUT / "foreman-report.md").unlink(missing_ok=True)

    # 8. a report left over from the previous task is stale, not this task's result.
    stale = len(sent)
    seed("w9:pC", "foreman-stale", "working")
    (paths.OUT / "foreman-stale.md").write_text("# foreman-stale\n\nold task\n")
    watcher.ingest("w9:pC", "working")
    watcher.ingest("w9:pC", "done")
    check("a stale report is not this task's result", len(sent) == stale, f"{len(sent) - stale} prompt(s)")
    (paths.OUT / "foreman-stale.md").unlink(missing_ok=True)

    # 9. ...and a stale report does not silence the net either.
    watcher.quiet_ms = 0.25
    seed("w9:pD", "foreman-quiet", "working")
    (paths.OUT / "foreman-quiet.md").write_text("# foreman-quiet\n\nold task\n")
    watcher.ingest("w9:pD", "working")
    watcher.ingest("w9:pD", "done")
    before_quiet = len(sent)
    wait(0.8)
    check("a stale report does not silence the net",
          len(sent) == before_quiet + 1 and "quiet" in (sent[-1] if sent else ""),
          f"{len(sent) - before_quiet} prompt(s)")
    wait(0.4)
    check("the quiet wake fires its second at +QUIET and no third",
          len(sent) == before_quiet + 2 and "quiet" in (sent[-1] if sent else ""),
          f"{len(sent) - before_quiet} prompt(s)")
    wait(0.4)
    check("no third quiet wake this episode", len(sent) == before_quiet + 2, f"{len(sent) - before_quiet} prompt(s)")
    (paths.OUT / "foreman-quiet.md").unlink(missing_ok=True)

    # 10. a foreman whose own worker is still running is between steps, not dead.
    seed("w9:pE", "foreman-busy", "working")
    family["worker-busy"] = "working"
    watcher.ingest("w9:pE", "done")
    between = len(sent)
    wait(0.9)
    check("a working child keeps the foreman quiet", len(sent) == between, f"{len(sent) - between} prompt(s)")
    watcher.clear_stall("foreman-busy")
    family["worker-busy"] = "idle"

    # 11. a sliced child, in the foreman's pane list and never subscribed here,
    #     still counts as work: `-2` must not read as a dead chain.
    watcher.quiet_ms = 2.0
    seed("w9:pG", "foreman-sliced", "working")
    family["worker-sliced-2"] = "working"
    watcher.ingest("w9:pG", "done")
    sliced = len(sent)
    wait(0.9)
    check("an unsubscribed -2 child keeps the foreman quiet",
          len(sent) == sliced, f"{len(sent) - sliced} prompt(s)")

    # 12. ...and once it finishes the chain really is dead, so the net fires.
    watcher.quiet_ms = 0.25
    watcher.ingest("w9:pG", "working")
    family["worker-sliced-2"] = "idle"
    watcher.ingest("w9:pG", "done")
    before_dead = len(sent)
    wait(0.8)
    check("a finished -2 child lets the quiet wake fire",
          len(sent) == before_dead + 1 and "quiet" in (sent[-1] if sent else ""),
          f"{len(sent) - before_dead} prompt(s)")
    wait(0.4)
    check("a finished -2 child lets the second quiet wake fire once",
          len(sent) == before_dead + 2 and "quiet" in (sent[-1] if sent else ""),
          f"{len(sent) - before_dead} prompt(s)")
    wait(0.4)
    check("no third quiet wake for the finished -2 child",
          len(sent) == before_dead + 2, f"{len(sent) - before_dead} prompt(s)")

    # 13. a transition that never arrived as an event is caught by the tick.
    seed("w9:pR", "worker-rec", "working")
    real_refresh = watcher.refresh

    def missed_event() -> None:
        watcher.panes["w9:pR"] = {"name": "worker-rec", "status": "idle", "named": True}

    watcher.refresh = missed_event
    before_rec = len(sent)
    watcher.reconcile()
    watcher.refresh = real_refresh
    check("reconciliation wakes on a missed settle", len(sent) == before_rec + 1,
          f"{len(sent) - before_rec} prompt(s)")

    # 13b. _deliver's freshness refresh must not clobber the event baseline:
    # a working->done settle in the snapshot taken while another wake is being
    # delivered stays visible to reconcile (scout-t3vm, 2026-12-15 13:31Z).
    clob_seq = {"foreman-clob": 1}
    clob_w, _clob_box = fake_watcher("clob", clob_seq, {}, pane_id="w9:pClob",
                                     allow=["w9:pClob", "w9:pClobChild"],
                                     refresh="none", deliver="keep",
                                     coalesce=None, hold_max=None)
    clob_w.panes = {
        "w9:pClob": {"name": "foreman-clob", "status": "idle", "named": True},
        "w9:pClobChild": {"name": "worker-clob", "status": "working", "named": True},
    }
    clob_prompts: list = []
    clob_real_run = paths.run

    def clob_effect(cmd):
        clob_seq["foreman-clob"] += 1

    paths.run = _fake_run(clob_prompts,
                          stdout='{"result": {"agent": {"pane_id": "w9:pClob"}}}',
                          effect=clob_effect)

    def clob_snap() -> None:
        clob_w.panes["w9:pClobChild"]["status"] = "done"

    clob_w.refresh = clob_snap
    clob_msgs: list = []
    try:
        clob_result = clob_w._deliver("wake while child settles")
        clob_baseline_child = clob_w.panes["w9:pClobChild"]["status"]

        def clob_deliver(message, recipient=None):
            clob_msgs.append(message)
            return "delivered"

        clob_w.deliver = clob_deliver
        clob_w.reconcile()
    finally:
        paths.run = clob_real_run
    check("deliver refresh preserves event baseline; next reconcile catches settle",
          clob_result == "delivered" and clob_baseline_child == "working"
          and len(clob_msgs) == 1 and "worker-clob" in clob_msgs[0],
          f"result={clob_result} baseline={clob_baseline_child} msgs={len(clob_msgs)}")

    # 13c. a fresh unseen report still wakes when the working edge was missed
    # (baseline already done, e.g. duplicate done event or snapshot gap).
    (paths.OUT / "worker-missed.md").write_text("# worker-missed\n\nresult\n")
    seed("w9:pMiss", "worker-missed", "done")
    before_miss = len(sent)
    watcher.ingest("w9:pMiss", "done")
    check("missed working edge: fresh report on duplicate done wakes once",
          len(sent) == before_miss + 1 and "worker-missed" in sent[-1],
          f"{len(sent) - before_miss} prompt(s)")
    watcher.ingest("w9:pMiss", "done")
    check("missed working edge: already-announced report stays quiet",
          len(sent) == before_miss + 1, f"{len(sent) - before_miss} prompt(s)")
    (paths.OUT / "worker-missed.md").unlink(missing_ok=True)

    # 14. a report is announced once, not on every later step.
    seed("w9:pS", "foreman-report2", "working")
    watcher.ingest("w9:pS", "working")
    (paths.OUT / "foreman-report2.md").write_text("# foreman-report2\n\nfinished\n")
    watcher.ingest("w9:pS", "idle")
    first = len(sent)
    watcher.quiet_ms = 60.0
    watcher.ingest("w9:pS", "working")
    watcher.ingest("w9:pS", "idle")
    wait(0.3)
    check("an announced report is not announced twice", len(sent) == first, f"{len(sent) - first} prompt(s)")
    (paths.OUT / "foreman-report2.md").unlink(missing_ok=True)

    # 14b. P1-F2: BATCH_CAP is 1800 chars; a settle dropped by the cap is not
    # announced, so a later compose can still deliver it.
    cap_names = [f"worker-cap{i:02d}" for i in range(10)]
    for cap_name in cap_names:
        (paths.OUT / f"{cap_name}.md").write_text(f"{cap_name} " + "x" * 200 + "\n\nbody\n")
    cap_items = [{"name": cap_name, "status": "done"} for cap_name in cap_names]
    cap_msg, cap_announced = watcher.compose_batch(cap_items)
    cap_included = [n for n in cap_names if f"[herdr event] {n} " in cap_msg]
    cap_dropped = [n for n in cap_names if n not in cap_included]
    cap_chars = len(cap_msg)
    cap_retry_msg, cap_retry_announced = (
        watcher.compose_batch([{"name": cap_dropped[0], "status": "done"}])
        if cap_dropped else ("", []))
    cap_mtime = watcher.report_head(cap_dropped[0])["mtime"] if cap_dropped else None
    check("cap-dropped settle not in announced; BATCH_CAP chars not count",
          bool(cap_dropped) and len(cap_included) > 3 and cap_chars > 1200
          and cap_chars <= paths.BATCH_CAP
          and [n for n, _ in cap_announced] == cap_included
          and all(n not in dict(cap_announced) for n in cap_dropped)
          and cap_retry_announced == [(cap_dropped[0], cap_mtime)]
          and f"[herdr event] {cap_dropped[0]} " in cap_retry_msg,
          f"included={len(cap_included)} dropped={cap_dropped} chars={cap_chars} "
          f"announced={[n for n, _ in cap_announced]} retry_announced={cap_retry_announced}")
    for cap_name in cap_names:
        (paths.OUT / f"{cap_name}.md").unlink(missing_ok=True)

    # 14c. lean wake blocks: structured fields from a bounded report head,
    # never a first-20-lines body dump or pane tail.
    lean_names = ["worker-lean-shipped", "worker-lean-long", "worker-lean-gone",
                  "worker-lean-missing", "worker-lean-blocked",
                  "worker-lean-batch-a", "worker-lean-batch-b", "worker-lean-batch-c"]
    lean_hash = "0123456789abcdef0123456789abcdef01234567"
    (paths.OUT / "worker-lean-shipped.md").write_text(
        "status: shipped\n"
        "# Ship report\n"
        "| a | b |\n"
        "Shipped the lean wake renderer.\n"
        f"HEAD: {lean_hash}\n"
        "worktree: /tmp/opencode/leanwake-fixture\n"
        "SECRET_BODY_MARKER beyond the head\n")
    lean_shipped_msg, lean_shipped_announced = watcher.compose_wake("worker-lean-shipped", "done")
    check("lean shipped wake renders status+summary+head+worktree",
          lean_shipped_msg.startswith(
              f"[herdr event] worker-lean-shipped done - report {paths.OUT / 'worker-lean-shipped.md'} (")
          and "status: shipped" in lean_shipped_msg
          and "summary: Shipped the lean wake renderer." in lean_shipped_msg
          and f"head: {lean_hash}" in lean_shipped_msg
          and "worktree: /tmp/opencode/leanwake-fixture" in lean_shipped_msg
          and lean_shipped_announced == [("worker-lean-shipped",
                                          watcher.report_head("worker-lean-shipped")["mtime"])],
          lean_shipped_msg.split("\n")[0])
    check("lean wake leaks no table/heading/body dump",
          "| a | b |" not in lean_shipped_msg and "# Ship report" not in lean_shipped_msg
          and "SECRET_BODY_MARKER" not in lean_shipped_msg
          and "first 20 lines" not in lean_shipped_msg and "pane tail" not in lean_shipped_msg)
    (paths.OUT / "worker-lean-falsehead.md").write_text(
        "status: done\n"
        "Headline: cafe1234 is not a hash.\n"
        "committed cafe123 for review.\n"
        "HEAD: xyz1234567 is not a hash.\n")
    lean_false_msg, _ = watcher.compose_wake("worker-lean-falsehead", "done")
    (paths.OUT / "worker-lean-falsehead.md").unlink(missing_ok=True)
    (paths.OUT / "worker-lean-commithead.md").write_text(
        "status: done\n"
        f"commit {lean_hash}\n")
    lean_commit_msg, _ = watcher.compose_wake("worker-lean-commithead", "done")
    (paths.OUT / "worker-lean-commithead.md").unlink(missing_ok=True)
    check("head regex rejects headline/committed/xyz tokens, accepts HEAD/commit hashes",
          not any(line.startswith("head: ") for line in lean_false_msg.split("\n"))
          and f"head: {lean_hash}" in lean_shipped_msg
          and f"head: {lean_hash}" in lean_commit_msg,
          repr(lean_false_msg))
    (paths.OUT / "worker-lean-long.md").write_text("status: done\n" + "y" * 300 + "\n")
    lean_long_msg, _ = watcher.compose_wake("worker-lean-long", "done")
    lean_summary_line = next(
        (line for line in lean_long_msg.split("\n") if line.startswith("summary: ")), "")
    check("lean long summary truncated at 240 with ellipsis",
          lean_summary_line == "summary: " + "y" * 237 + "...",
          f"len={len(lean_summary_line) - len('summary: ')}")
    (paths.OUT / "worker-lean-gone.md").write_text("# worker-lean-gone\n\n| a | b |\n")
    lean_gone_msg, lean_gone_announced = watcher.compose_wake("worker-lean-gone", "gone")
    check("lean gone wake uses event-derived status, path-only fields",
          lean_gone_msg.split("\n") == [
              f"[herdr event] worker-lean-gone gone - report {paths.OUT / 'worker-lean-gone.md'} "
              f"({max(1, round(watcher.report_head('worker-lean-gone')['bytes'] / 1024))} KiB)",
              "status: gone"]
          and lean_gone_announced == [("worker-lean-gone",
                                       watcher.report_head("worker-lean-gone")["mtime"])],
          repr(lean_gone_msg))
    (paths.OUT / "worker-lean-missing.md").unlink(missing_ok=True)
    lean_missing_msg, lean_missing_announced = watcher.compose_wake("worker-lean-missing", "gone")
    check("lean missing-report wake renders without crashing, no invented fields",
          lean_missing_msg.split("\n") == [
              f"[herdr event] worker-lean-missing gone - report {paths.OUT / 'worker-lean-missing.md'}",
              "status: gone"]
          and not lean_missing_announced, repr(lean_missing_msg))
    (paths.OUT / "worker-lean-blocked.md").write_text(
        "status: blocked - waiting on the user\n"
        "Stopped at the credential step.\n"
        "blocker: API key not present in env\n")
    seed("w9:pLeanBlocked", "worker-lean-blocked", "working")
    lean_before = len(sent)
    lean_started = time.monotonic()
    watcher.ingest("w9:pLeanBlocked", "blocked")
    lean_blocked_msg = sent[-1] if len(sent) > lean_before else ""
    check("lean blocked wake renders blocker and stays immediate",
          len(sent) == lean_before + 1 and (time.monotonic() - lean_started) * 1000 < 500
          and "blocker: API key not present in env" in lean_blocked_msg
          and "status: blocked - waiting on the user" in lean_blocked_msg,
          f"{(time.monotonic() - lean_started) * 1000:.0f}ms")
    for lean_name in lean_names[5:]:
        (paths.OUT / f"{lean_name}.md").write_text("status: done\nBatch item rendered lean.\n")
    lean_batch_msg, lean_batch_announced = watcher.compose_batch(
        [{"name": lean_name, "status": "done"} for lean_name in lean_names[5:]])
    check("lean batch of 3 renders 3 blocks under BATCH_CAP, announced intact",
          lean_batch_msg.count("[herdr event]") == 3 and len(lean_batch_msg) <= paths.BATCH_CAP
          and lean_batch_msg.count("summary: Batch item rendered lean.") == 3
          and sorted(n for n, _ in lean_batch_announced) == lean_names[5:],
          f"blocks={lean_batch_msg.count('[herdr event]')} len={len(lean_batch_msg)}")
    (paths.OUT / "worker-lean-canon.md").write_text(
        "status: done\n"
        "summary: Explicit summary, prefix stripped.\n"
        f"head: {lean_hash}\n"
        "tree: abcdef1234567\n"
        "worktree: /tmp/opencode/lean-canon-fixture\n"
        "evidence: acceptance   passed 305 checks\n"
        "log: see /tmp/opencode/worker-lean-canon.log for output\n")
    lean_canon_msg, _ = watcher.compose_wake("worker-lean-canon", "done")
    lean_canon_lines = lean_canon_msg.split("\n")
    check("lean canonical header: explicit summary stripped, tree/evidence/log in order",
          "summary: Explicit summary, prefix stripped." in lean_canon_lines
          and "summary: summary:" not in lean_canon_msg
          and "tree: abcdef1234567" in lean_canon_lines
          and "evidence: acceptance passed 305 checks" in lean_canon_lines
          and "log: /tmp/opencode/worker-lean-canon.log" in lean_canon_lines
          and lean_canon_lines.index("summary: Explicit summary, prefix stripped.")
          < lean_canon_lines.index(f"head: {lean_hash}")
          < lean_canon_lines.index("tree: abcdef1234567")
          < lean_canon_lines.index("worktree: /tmp/opencode/lean-canon-fixture")
          < lean_canon_lines.index("evidence: acceptance passed 305 checks")
          < lean_canon_lines.index("log: /tmp/opencode/worker-lean-canon.log"),
          lean_canon_msg.replace("\n", " | "))
    (paths.OUT / "worker-lean-canon.md").unlink(missing_ok=True)
    for lean_name in lean_names:
        (paths.OUT / f"{lean_name}.md").unlink(missing_ok=True)

    # 15. a wake that cannot be delivered is kept, not dropped.
    watcher.inbox_path.unlink(missing_ok=True)
    watcher.deliver = watcher._deliver
    real_run = paths.run

    def broken_run(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=["herdr"], returncode=1, stdout="", stderr="agent_blocked")

    paths.run = broken_run
    watcher.pending = {"worker-a": {"name": "worker-a", "status": "done",
                                     "enq_wall": time.time(), "fire_wall": time.time(), "seq": None}}
    watcher.flush()
    paths.run = real_run
    kept = (watcher.inbox_path.exists() and "worker-a" in watcher.inbox_path.read_text()
            and bool(re.search(r"wake-id: [0-9a-f]{12}", watcher.inbox_path.read_text()))
            and bool(watcher.outbox)
            and bool(re.match(r"^wake-id: [0-9a-f]{12}$", watcher.outbox[0]["message"].split("\n")[0])))
    check("an undelivered wake lands in the inbox", kept, str(watcher.inbox_path))
    check("an undelivered wake stays queued for retry", len(watcher.outbox) == 1,
          f"{len(watcher.outbox)} queued")
    # 16. ...and it is actually re-sent once the pane can take a prompt, then
    # forgotten. This is the scout-exec-clmm hole: blocked pane, prompt
    # refused, wake in the inbox, silence forever.
    watcher.deliver = lambda message, recipient=None: sent.append(message)
    if watcher.outbox:
        watcher.outbox[0]["next"] = 0.0
    before_retry = len(sent)
    watcher.run_timers()
    check("a queued wake is delivered on retry",
          len(sent) == before_retry + 1 and "worker-a" in sent[-1]
          and bool(re.search(r"wake-id: [0-9a-f]{12}", sent[-1])),
          f"{len(sent) - before_retry} prompt(s)")
    check("a delivered retry leaves the outbox and the inbox",
          not watcher.outbox
          and not (watcher.inbox_path.exists() and "worker-a" in watcher.inbox_path.read_text()))
    watcher.inbox_path.unlink(missing_ok=True)

    # 17. a pane blocked before this watcher first ran is still announced:
    # no baseline, no transition, nothing to reconcile against.
    watcher.deliver = lambda message, recipient=None: sent.append(message)

    def refresh_preblocked() -> None:
        watcher.panes = {"w9:pZ": {"name": "foreman-preblocked", "status": "blocked",
                                   "named": True}}

    watcher.refresh = refresh_preblocked
    watcher.panes = {}
    before_pre = len(sent)
    watcher._announce_preexisting_blocked()
    check("a pre-existing block is announced at startup",
          len(sent) == before_pre + 1 and "foreman-preblocked" in sent[-1]
          and "blocked" in sent[-1], f"{len(sent) - before_pre} prompt(s)")
    watcher._announce_preexisting_blocked()
    check("a block already in the baseline is not re-announced",
          len(sent) == before_pre + 1, f"{len(sent) - before_pre} prompt(s)")

    # 17. own-pane absence is not death on the old 6-tick rule; only a grace
    # of healthy snapshots with no sign of the pane stops the watcher. The
    # own pane is absent from the allow-filtered set by construction (spawn
    # appends children, never self), so the old rule fired on healthy
    # watchers: foreman-stablepairs, 2026-12-05, scout settle missed.
    real_refresh2 = watcher.refresh
    watcher.refresh = lambda: None
    watcher.subscribed = watcher.watched_ids()
    watcher.own_seen_at = paths.now()
    watcher.pane_missing_grace = 600.0
    for _ in range(10):
        watcher.tick()
    check("own pane absent under the grace keeps the watcher alive", not watcher.stop)
    watcher.own_seen_at = paths.now() - watcher.pane_missing_grace - 1
    watcher.tick()
    check("own pane absent past the grace stops the watcher", watcher.stop)
    watcher.stop = False
    watcher.own_seen_at = paths.now()
    watcher.refresh = real_refresh2

    # 18. a restart reconciles a settle that landed while down instead of
    # re-baselining it away: the persisted working status is the edge.
    watcher.state_path.unlink(missing_ok=True)
    seed("w9:pZ", "worker-restart", "working")
    watcher._save_state()
    restarted, sent2 = fake_watcher("", None, {}, fresh=False, allow=[], refresh="keep", fresh_inbox=False)
    restarted._load_state()

    def landed() -> None:
        restarted.allow = ["w9:pZ"]  # explicitly allowed, not empty=all
        restarted.panes = {"w9:pZ": {"name": "worker-restart", "status": "idle", "named": True}}

    restarted.refresh = landed
    restarted.reconcile()
    check("restart announces a settle that landed while down",
          len(sent2) == 1 and "worker-restart" in sent2[0],
          f"{len(sent2)} prompt(s)")
    restarted.state_path.unlink(missing_ok=True)

    # 19. the loop survives tick failures: 2 injected failures do not kill it,
    # a success resets the consecutive-failure count, and 5 in a row write the
    # .dead marker and exit 3 instead of dying silently.
    loopy, _loopy_box = fake_watcher("loop", None, {}, pane_id="w9:loop", allow=[], refresh="none",
                                     coalesce=None, hold_max=None)
    loopy.deliver = lambda message, recipient=None: True
    sleeps: list[float] = []
    loopy._sleep = lambda seconds: sleeps.append(seconds)
    seen_fails: list[int] = []
    calls = {"count": 0}

    def flaky() -> None:
        calls["count"] += 1
        seen_fails.append(loopy.fails)
        if calls["count"] <= 2:
            raise RuntimeError("injected tick failure")
        loopy.stop = True

    loopy.tick = flaky
    rc = loopy.loop()
    check("watcher loop survives 2 injected tick failures", rc == 0 and seen_fails == [0, 1, 2],
          f"rc={rc} seen={seen_fails} sleeps={sleeps}")
    check("watcher loop fails reset on success", loopy.fails == 0, f"fails={loopy.fails}")

    def doomed() -> None:
        raise RuntimeError("injected fatal failure")

    paths.dead_file(loopy.pane).unlink(missing_ok=True)
    loopy.tick = doomed
    loopy.stop = False
    rc = loopy.loop()
    try:
        dead_text = paths.dead_file(loopy.pane).read_text()
    except OSError:
        dead_text = ""
    check("5 consecutive loop failures write .dead and exit 3",
          rc == 3 and "injected fatal failure" in dead_text,
          f"rc={rc} dead={dead_text.strip()!r} sleeps={sleeps}")
    paths.pid_file(loopy.pane).unlink(missing_ok=True)  # the watcher process is gone now
    dead_line = paths.watcher_dead(loopy.pane) or ""
    check("dead marker renders the watcher-dead line for status/doctor",
          dead_line.startswith("watcher dead since ") and "injected fatal failure" in dead_line,
          dead_line)
    paths.dead_file(loopy.pane).unlink(missing_ok=True)
    loopy.state_path.unlink(missing_ok=True)

    # 20. P0-3b: pending/stalls/flush persist as state v2 (wall clock) and a
    # restarted watcher fires restored pending exactly once, only if the child
    # is still settled at the seq stored at enqueue.
    rt_panes = {"w9:pA": {"name": "worker-rt", "status": "idle", "named": True},
                "w9:pB": {"name": "worker-rt-2", "status": "working", "named": True}}
    rt_seqs = {"worker-rt": 11, "worker-rt-2": 5, "foreman-rt": 7}
    src, _src_sent = fake_watcher("v2rt", rt_seqs, rt_panes)
    src.panes = {pid: dict(entry) for pid, entry in rt_panes.items()}
    src.quiet_ms = 600.0
    src.live_family = lambda slug: [{"name": "worker-rt", "status": "idle"}]
    src.enqueue("worker-rt", "idle")  # buffered behind the working sibling
    src.arm_stall("foreman-rt", round_=1, wakes=1)
    src.report_at_work["worker-rt"] = 123456789
    src._save_state()
    payload = json.loads(src.state_path.read_text())
    rt_entry = payload["pending"][0] if payload.get("pending") else {}
    rt_stall = payload.get("stalls", {}).get("foreman-rt", [])
    check("v2 round-trip (semantic): pending/flush_wall/stalls/family_at_hold/report_at_work",
          payload.get("v") == 2 and isinstance(payload.get("saved_wall"), (int, float))
          and rt_entry.get("name") == "worker-rt" and rt_entry.get("status") == "idle"
          and rt_entry.get("seq") == 11
          and isinstance(rt_entry.get("enq_wall"), (int, float))
          and isinstance(rt_entry.get("fire_wall"), (int, float))
          and abs(rt_entry["fire_wall"] - rt_entry["enq_wall"] - 0.3) < 2
          and isinstance(payload.get("flush_wall"), (int, float))
          and abs(payload["flush_wall"] - rt_entry["fire_wall"]) < 2
          and len(rt_stall) == 4 and rt_stall[1] == 1 and rt_stall[2] == 7 and rt_stall[3] == 1
          and time.time() - 5 < rt_stall[0] < time.time() + 605
          and payload.get("family_at_hold") == {"foreman-rt": {"worker-rt": 11}}
          and payload.get("report_at_work", {}).get("worker-rt") == 123456789,
          f"v={payload.get('v')} pending={payload.get('pending')} stalls={payload.get('stalls')}")

    (paths.OUT / "worker-rt.md").write_text("# worker-rt\n\nrestarted result\n")
    dst, dst_sent = fake_watcher("v2rt", rt_seqs, rt_panes, fresh=False)
    dst._load_state()
    dst.reconcile()
    time.sleep(0.6)
    dst.run_timers()
    dst.run_timers()
    dst2, dst2_sent = fake_watcher("v2rt", rt_seqs, rt_panes, fresh=False)
    dst2._load_state()
    dst2.reconcile()
    dst2.run_timers()
    check("restart fires-once: restored pending delivered exactly once, not duplicated",
          len(dst_sent) == 1 and "worker-rt" in dst_sent[0] and len(dst2_sent) == 0,
          f"first={len(dst_sent)} second={len(dst2_sent)}")
    (paths.OUT / "worker-rt.md").unlink(missing_ok=True)
    src.state_path.unlink(missing_ok=True)

    exp_now = time.time()
    (paths.OUT / "worker-exp.md").write_text("# worker-exp\n\nexpired result\n")
    exp_panes = {"w9:pX": {"name": "worker-exp", "status": "idle", "named": True},
                 "w9:pY": {"name": "worker-busyx", "status": "working", "named": True}}
    expw, exp_sent = fake_watcher("v2exp", {"worker-exp": 21}, exp_panes)
    expw.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": exp_now, "panes": exp_panes, "announced": {},
        "pending": [{"name": "worker-exp", "status": "idle", "enq_wall": exp_now - 20,
                     "fire_wall": exp_now - 10, "seq": 21}],
        "flush_wall": exp_now - 10, "stalls": {}, "family_at_hold": {}, "report_at_work": {}}))
    expw._load_state()
    expw.reconcile()
    expw.run_timers()
    expw.run_timers()
    check("expired-once: past fire_wall fires once on first tick",
          len(exp_sent) == 1 and "worker-exp" in exp_sent[0], f"{len(exp_sent)} prompt(s)")
    (paths.OUT / "worker-exp.md").unlink(missing_ok=True)
    expw.state_path.unlink(missing_ok=True)

    drop_now = time.time()
    drop_live = {"w9:pD1": {"name": "worker-drop", "status": "idle", "named": True},
                 "w9:pD2": {"name": "worker-wrk", "status": "working", "named": True},
                 "w9:pD3": {"name": "worker-busy3", "status": "working", "named": True}}
    drop_base = {pid: dict(entry) for pid, entry in drop_live.items()}
    drop_base["w9:pD2"]["status"] = "idle"
    dw, dw_sent = fake_watcher("v2drop", {"worker-drop": 32, "worker-wrk": 41}, drop_live)
    dw.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": drop_now, "panes": drop_base, "announced": {},
        "pending": [{"name": "worker-drop", "status": "idle", "enq_wall": drop_now - 5,
                     "fire_wall": drop_now - 1, "seq": 31},
                    {"name": "worker-wrk", "status": "idle", "enq_wall": drop_now - 5,
                     "fire_wall": drop_now - 1, "seq": 41}],
        "flush_wall": drop_now - 1, "stalls": {}, "family_at_hold": {}, "report_at_work": {}}))
    dw._load_state()
    dw.reconcile()
    dw.run_timers()
    check("working-dropped: seq mismatch / no longer settled at first refresh -> no fire",
          len(dw_sent) == 0 and not dw.pending, f"{len(dw_sent)} prompt(s), pending={list(dw.pending)}")
    dw.state_path.unlink(missing_ok=True)

    # B-2: restored pending whose child is in baseline panes but absent from
    # the present (subset) snapshot defers (kept in _restored_pending, not
    # fired, not dropped) and fires when the child reappears present+settled.
    # Refresh stub mimics _refresh merged/absent bookkeeping for the subset.
    sub_now = time.time()
    sub_base_b2 = {"w9:pSubB1": {"name": "worker-subb2", "status": "idle", "named": True},
                   "w9:pSubB2": {"name": "worker-stayb2", "status": "idle", "named": True}}
    (paths.OUT / "worker-subb2.md").write_text("# worker-subb2\n\nsubset result\n")
    subw_b2, sub_sent_b2 = fake_watcher("v2subb2", {"worker-subb2": 51}, sub_base_b2)
    sub_present = {"now": False}

    def sub_refresh_b2() -> None:
        subw_b2.panes = {pid: dict(entry) for pid, entry in sub_base_b2.items()}
        if sub_present["now"]:
            subw_b2.absent = {}
            subw_b2.last_snapshot_count = 2
        else:
            subw_b2.absent = {"w9:pSubB1": 1}
            subw_b2.last_snapshot_count = 1

    subw_b2.refresh = sub_refresh_b2
    subw_b2.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": sub_now, "panes": sub_base_b2, "announced": {},
        "pending": [{"name": "worker-subb2", "status": "idle", "enq_wall": sub_now - 5,
                     "fire_wall": sub_now - 1, "seq": 51}],
        "flush_wall": sub_now - 1, "stalls": {}, "family_at_hold": {}, "report_at_work": {}}))
    subw_b2._load_state()
    subw_b2.reconcile()
    subw_b2.run_timers()
    _b2_deferred = bool(subw_b2._restored_pending) and not subw_b2.pending and not sub_sent_b2
    sub_present["now"] = True
    subw_b2.reconcile()
    subw_b2.run_timers()
    subw_b2.run_timers()
    check("restored-pending subset-deferred then fires on reappear (B-2)",
          _b2_deferred and len(sub_sent_b2) == 1 and "worker-subb2" in sub_sent_b2[0]
          and not subw_b2._restored_pending,
          f"deferred={_b2_deferred} sent={len(sub_sent_b2)} restored={bool(subw_b2._restored_pending)}")
    (paths.OUT / "worker-subb2.md").unlink(missing_ok=True)
    subw_b2.state_path.unlink(missing_ok=True)

    # B-6: stored seq present but current seq unknown (read_seq None) defers;
    # fires only on a positive seq match.
    seq_now = time.time()
    seq_panes_b6 = {"w9:pSeqB6": {"name": "worker-seqb6", "status": "idle", "named": True}}
    seq_map_b6: dict = {}
    (paths.OUT / "worker-seqb6.md").write_text("# worker-seqb6\n\nseq result\n")
    seqw_b6, seq_sent_b6 = fake_watcher("v2seqb6", seq_map_b6, seq_panes_b6)
    seqw_b6.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": seq_now, "panes": seq_panes_b6, "announced": {},
        "pending": [{"name": "worker-seqb6", "status": "idle", "enq_wall": seq_now - 5,
                     "fire_wall": seq_now - 1, "seq": 61}],
        "flush_wall": seq_now - 1, "stalls": {}, "family_at_hold": {}, "report_at_work": {}}))
    seqw_b6._load_state()
    seqw_b6.reconcile()
    seqw_b6.run_timers()
    _b6_deferred = bool(seqw_b6._restored_pending) and not seqw_b6.pending and not seq_sent_b6
    seq_map_b6["worker-seqb6"] = 61
    seqw_b6.reconcile()
    seqw_b6.run_timers()
    seqw_b6.run_timers()
    check("restored seq-unknown deferred then fires on known match (B-6)",
          _b6_deferred and len(seq_sent_b6) == 1 and "worker-seqb6" in seq_sent_b6[0]
          and not seqw_b6._restored_pending,
          f"deferred={_b6_deferred} sent={len(seq_sent_b6)} restored={bool(seqw_b6._restored_pending)}")
    (paths.OUT / "worker-seqb6.md").unlink(missing_ok=True)
    seqw_b6.state_path.unlink(missing_ok=True)

    age_now = time.time()
    age_panes = {"w9:pAge": {"name": "worker-age", "status": "idle", "named": True}}
    aw, age_sent = fake_watcher("v2aged", {"worker-age": 1}, age_panes)
    aw.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": age_now - paths.STATE_MAX_AGE_S - 3600, "panes": age_panes,
        "announced": {"worker-age": 123},
        "pending": [{"name": "worker-age", "status": "idle", "enq_wall": age_now - 100,
                     "fire_wall": age_now - 90, "seq": 1}],
        "flush_wall": age_now - 90, "stalls": {"foreman-age": [age_now - 90, 2, 9, 2]},
        "family_at_hold": {"foreman-age": {"worker-age": 1}},
        "report_at_work": {"worker-age": 999}}))
    aw._load_state()
    aw.reconcile()
    aw.run_timers()
    check("aged-ignored: v2 keys older than STATE_MAX_AGE_S dropped, v1 panes/announced load",
          aw.announced == {"worker-age": 123}
          and any(entry["name"] == "worker-age" for entry in aw.panes.values())
          and not aw._restored_pending and not aw.pending and not aw.stalls
          and not aw.family_at_hold and not aw.report_at_work and aw.flush_at is None
          and len(age_sent) == 0, f"announced={aw.announced} sent={len(age_sent)}")
    aw.state_path.unlink(missing_ok=True)

    v1_panes = {"w9:pV1": {"name": "worker-v1", "status": "idle", "named": True}}
    vw, v1_sent = fake_watcher("v1", {}, v1_panes)
    vw.state_path.write_text(json.dumps({"panes": v1_panes, "announced": {"worker-v1": 456}}))
    vw._load_state()
    vw.reconcile()
    vw.run_timers()
    check("v1-empty: state without v2 keys loads as today",
          vw.announced == {"worker-v1": 456}
          and any(entry["name"] == "worker-v1" for entry in vw.panes.values())
          and not vw._restored_pending and not vw.pending and not vw.stalls and len(v1_sent) == 0,
          f"announced={vw.announced} sent={len(v1_sent)}")
    vw.state_path.unlink(missing_ok=True)

    # 20c. P1-F: outbox persists attempts/next_wall/announced; exponential
    # backoff (policy: 5s doubling, 60s cap) and skip-after-5 head policy.
    try:
        log_before = paths.LOG.read_text(errors="replace")
    except OSError:
        log_before = ""
    poison_calls: list[str] = []

    def picky_deliver(message: str, recipient=None) -> bool:
        poison_calls.append(message)
        return "poison" not in message

    pw, _pw_sent = fake_watcher("fpoison", {}, {})
    pw.deliver = picky_deliver
    # Oversize poison (>BATCH_CAP) is sent alone under the first-entry rule,
    # so the good entry behind it is not merged into its prompts.
    pw.outbox = [
        {"message": "poison wake worker-poison " + "x" * 1900, "announced": [("worker-poison", 111)],
         "attempts": 0, "next": paths.now(), "enq_wall": time.time()},
        {"message": "good wake worker-good", "announced": [("worker-good", 222)],
         "attempts": 0, "next": paths.now(), "enq_wall": time.time()},
    ]
    pw._save_outbox()
    delays: list[float] = []
    for _ in range(6):
        if not pw.outbox:
            break
        pw.outbox[0]["next"] = 0.0
        attempt_at = paths.now()
        pw.drain_outbox()
        if pw.outbox and "poison" in pw.outbox[0]["message"]:
            delays.append(pw.outbox[0]["next"] - attempt_at)
    poison_tried = sum(1 for call in poison_calls if "poison wake worker-poison" in call)
    good_tried = sum(1 for call in poison_calls if "good wake worker-good" in call)
    try:
        selftest_log = paths.LOG.read_text(errors="replace")[len(log_before):]
    except OSError:
        selftest_log = ""

    # Reload mid-outbox: a new Watcher over the same state+outbox files keeps
    # entries/attempts/announced, and the already-delivered settle (persisted
    # announced) is not re-announced.
    bsrc, _bsrc_sent = fake_watcher("freload", {}, {})
    bdst, bdst_sent = fake_watcher("freload", {}, {}, fresh=False)
    bsrc.announced = {"worker-done": 999}
    bsrc.outbox = [{"message": "queued wake worker-queued",
                    "announced": [("worker-queued", 555)], "attempts": 2, "next": paths.now() + 10}]
    bsrc._save_outbox()
    bsrc._save_state()
    bdst._load_state()
    bdst._load_outbox()
    reloaded = bdst.outbox[0] if bdst.outbox else {}
    remaining = reloaded.get("next", 0.0) - paths.now() if reloaded else -1
    done_path = paths.OUT / "worker-done.md"
    done_path.write_text("done result\n")
    os.utime(done_path, ns=(999, 999))
    no_duplicate = bdst.fresh_report("worker-done") is None
    done_path.unlink(missing_ok=True)
    if bdst.outbox:
        bdst.outbox[0]["next"] = 0.0
    bdst.drain_outbox()
    bdst.drain_outbox()
    _reload_msg = reloaded.get("message", "")
    _reload_lines = _reload_msg.split("\n")
    _reload_ok = (len(_reload_lines) == 2
                  and bool(re.match(r"^wake-id: [0-9a-f]{12}$", _reload_lines[0]))
                  and _reload_lines[1] == "queued wake worker-queued")
    _expected_sent = ["repeat of an earlier wake; ignore if handled\n" + _reload_msg]
    check("announced survives reload (no duplicate); backoff grows, skip-after-N",
          len(delays) == 4
          and all(abs(d - expected) < 1.5 for d, expected in zip(delays, (5.0, 10.0, 20.0, 40.0)))
          and all(later > earlier for earlier, later in zip(delays, delays[1:]))
          and poison_tried == paths.OUTBOX_MAX_ATTEMPTS and good_tried == 1
          and "outbox head skipped after 5 attempts" in selftest_log
          and "poison wake worker-poison" in selftest_log
          and pw.announced.get("worker-good") == 222
          and "worker-poison" not in pw.announced
          and not pw.outbox and not pw.inbox_path.exists()
          and bdst.announced.get("worker-done") == 999 and no_duplicate
          and _reload_ok
          and reloaded.get("announced") == [("worker-queued", 555)]
          and reloaded.get("attempts") == 2 and 5 < remaining <= 10.5
          and bdst_sent == _expected_sent
          and bdst.announced.get("worker-queued") == 555
          and not bdst.outbox and not bdst.inbox_path.exists(),
          f"delays={delays} poison={poison_tried} good={good_tried} "
          f"pw_announced={pw.announced} reloaded={reloaded} remaining={remaining:.2f} "
          f"bdst_announced={bdst.announced} sent={bdst_sent} no_dup={no_duplicate}")
    pw.state_path.unlink(missing_ok=True)
    pw.inbox_path.unlink(missing_ok=True)
    bdst.state_path.unlink(missing_ok=True)
    bdst.inbox_path.unlink(missing_ok=True)

    # Legacy markdown inbox (pre-structured format) loads as one entry.
    lw, _lw_sent = fake_watcher("flegacy", {}, {})
    lw.inbox_path.write_text("\n---\nlegacy wake worker-legacy\n---\nsecond legacy wake\n")
    lw._load_outbox()
    legacy = lw.outbox[0] if lw.outbox else {}
    check("legacy markdown inbox loads as one entry attempts=0 (whole-content choice)",
          len(lw.outbox) == 1 and legacy.get("attempts") == 0 and legacy.get("announced") == []
          and "legacy wake worker-legacy" in legacy.get("message", "")
          and "second legacy wake" in legacy.get("message", "")
          and legacy.get("next", 1e18) <= paths.now(),
          f"legacy={legacy}")
    lw.inbox_path.unlink(missing_ok=True)

    # 21. P0-4: bounded verify + shipped gate against a real temp git repo and a
    #     selftest STATE file (globals rebound, restored in finally), so this
    #     never touches the live registry even without ORQ_TMP.
    gate_repo = paths.TMP / "selftest-gate-repo"
    gate_state = paths.TMP / "tasks.selftest-gate.json"
    gate_real = _cap((paths, "STATE"), (paths, "refuse_leaf"))
    try:
        paths.STATE = gate_state
        paths.refuse_leaf = lambda *_a, **_k: None
        gate_state.unlink(missing_ok=True)
        shutil.rmtree(gate_repo, ignore_errors=True)
        gate_repo.mkdir(parents=True)
        _git_repo(gate_repo, {"f.txt": "x\n"})
        gate_head = registry.git_head(gate_repo)
        assert gate_head
        registry.save_registry({"gatefix": {"task": "gate selftest", "stage": "working", "worktree": str(gate_repo),
                                   "acceptance_cmd": "echo partial-out; sleep 30", "verify": {}}})

        def set_field(key, raw):
            registry.cmd_registry_set(argparse.Namespace(slug="gatefix", key=key, value=raw, force=False))

        def try_shipped():
            try:
                set_field("stage", '"shipped"')
                return None
            except paths.OrqError as error:
                return str(error)

        def verify_now(timeout=5):
            return verify.cmd_verify(argparse.Namespace(slug="gatefix", timeout=timeout))

        def vrec():
            return registry.load_registry()["gatefix"]["verify"]

        def edit_verify(**updates):
            def mut(data):
                data["gatefix"]["verify"].update(updates)
                data["gatefix"]["stage"] = "working"
            registry.registry_update(mut)

        _t0 = time.monotonic()
        rc = verify_now(timeout=1)
        elapsed = time.monotonic() - _t0
        vlog = (paths.OUT / "gatefix.verify.log").read_text() if (paths.OUT / "gatefix.verify.log").exists() else ""
        check("verify --timeout 1 on sleep kills group, exit 124, partial output, shipped refused",
              rc == 124 and elapsed <= 10 and vrec().get("timed_out") is True and vrec().get("timeout_s") == 1
              and vrec().get("exit") == 124 and "partial-out" in vlog and try_shipped() is not None,
              f"rc={rc} elapsed={elapsed:.1f} verify={vrec()}")
        set_field("acceptance_cmd", json.dumps("true"))
        rc = verify_now()
        check("verify true records head_pre==head==HEAD, not timed_out, clean",
              rc == 0 and vrec()["head_pre"] == gate_head and vrec()["head"] == gate_head
              and vrec()["timed_out"] is False and vrec()["dirty"] is False, f"verify={vrec()}")
        check("wakefixv3 verify record gains elapsed_s",
              isinstance(vrec().get("elapsed_s"), (int, float)) and vrec()["elapsed_s"] >= 0,
              f"verify={vrec()}")
        check("shipped allowed clean+same HEAD+cmd match",
              try_shipped() is None and registry.load_registry()["gatefix"]["stage"] == "shipped")
        set_field("stage", '"working"')
        (gate_repo / "dirty.txt").write_text("d\n")
        rc = verify_now()
        check("verify on dirty tree records dirty and shipped refused",
              rc == 0 and vrec()["dirty"] is True and try_shipped() is not None, f"verify={vrec()}")
        (gate_repo / "dirty.txt").unlink()
        rc = verify_now()
        (gate_repo / "dirty.txt").write_text("d\n")  # dirtied after verify, same HEAD
        check("shipped refused when tree dirtied after verify (gate-time recheck)",
              vrec()["dirty"] is False and try_shipped() is not None, f"verify={vrec()}")
        (gate_repo / "dirty.txt").unlink()
        set_field("acceptance_cmd", json.dumps("false"))
        check("shipped refused on acceptance_cmd mismatch after verify", try_shipped() is not None)
        set_field("acceptance_cmd", json.dumps("true"))

        def drop_legacy(data):
            v = data["gatefix"]["verify"]
            for _k in ("cmd", "head_pre", "timed_out", "timeout_s"):
                v.pop(_k, None)
            data["gatefix"]["stage"] = "working"
        registry.registry_update(drop_legacy)
        legacy_reason = try_shipped()
        check("shipped refused for legacy verify with no cmd (re-run message)",
              legacy_reason is not None and "re-run" in legacy_reason, legacy_reason or "")
        verify_now()

        def drop_gate_keys(*keys):
            def _mut(data):
                for _k in keys:
                    data["gatefix"]["verify"].pop(_k, None)
                data["gatefix"]["stage"] = "working"
            registry.registry_update(_mut)

        drop_gate_keys("head_pre", "timed_out")  # cmd/exit/head only: legacy shape
        _r_both = try_shipped()
        edit_verify(timed_out=False)  # head_pre still absent
        _r_nopre = try_shipped()
        edit_verify(head_pre=gate_head)  # both present, equal: ... then drop timed_out alone
        drop_gate_keys("timed_out")
        _r_notout = try_shipped()
        check("legacy-verify-refused: no head_pre and/or no timed_out -> re-run orq verify",
              _r_both is not None and "re-run" in _r_both and _r_nopre is not None
              and "re-run" in _r_nopre and _r_notout is not None and "re-run" in _r_notout,
              f"both={_r_both!r} nopre={_r_nopre!r} notout={_r_notout!r}")
        verify_now()
        # Single-fault: head_pre==head stays correct, only tree is wrong, so
        # this refusal pins the tree rule alone (head_pre!=head by itself is
        # superseded by tree equality for land records).
        edit_verify(tree="0" * 40)
        check("shipped refused when verify tree != current HEAD tree (single-fault, head_pre==head)",
              try_shipped() is not None)
        edit_verify(head_pre=gate_head, head="0" * 40)
        check("shipped refused when verify head != current HEAD", try_shipped() is not None)
        verify_now()
        edit_verify(timed_out=True, timeout_s=1)
        check("shipped refused when verify timed_out", try_shipped() is not None)
        verify_now()

        def set_timeout(raw):
            try:
                set_field("acceptance_timeout", raw)
                return None
            except paths.OrqError as error:
                return str(error)
        check("registry set rejects non-int/out-of-range acceptance_timeout",
              all(set_timeout(raw) is not None for raw in ('"600"', "3601", "0", "true", "2.5")))
        check("registry set accepts acceptance_timeout int in range",
              set_timeout("600") is None and registry.load_registry()["gatefix"]["acceptance_timeout"] == 600)
        rc = verify_now(timeout=None)
        check("verify uses record acceptance_timeout when no CLI --timeout",
              rc == 0 and vrec()["timeout_s"] == 600, f"verify={vrec()}")
        code = None
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.main(["verify", "gatefix", "--timeout", "3601"])
            except SystemExit as error:
                code = error.code
        check("verify --timeout invalid exits 2 via argparse (not OrqError 1)", code == 2, f"code={code}")
        check("shipped allowed for already-shipped transition test", try_shipped() is None)
        (gate_repo / "dirty.txt").write_text("d\n")
        check("already-shipped record is not re-gated", try_shipped() is None)
        (gate_repo / "dirty.txt").unlink(missing_ok=True)

        # P2-5: --reuse. Marker lives OUTSIDE gate_repo so appends do not dirty it.
        reuse_marker = paths.TMP / "selftest-reuse-marker.txt"
        reuse_marker.unlink(missing_ok=True)
        set_field("stage", '"working"')
        set_field("acceptance_cmd", json.dumps(f"echo run >> {reuse_marker}"))

        def marker_lines():
            return len(reuse_marker.read_text().splitlines()) if reuse_marker.exists() else 0

        def reuse_now(timeout=5, capture=False):
            if capture:
                return _capout(lambda: verify.cmd_verify(argparse.Namespace(slug="gatefix", timeout=timeout, reuse=True)))
            return verify.cmd_verify(argparse.Namespace(slug="gatefix", timeout=timeout, reuse=True)), ""

        _rc_run = verify_now()
        _n_after_run = marker_lines()
        _rc_reuse, _out_reuse = reuse_now(capture=True)
        _n_after_reuse = marker_lines()
        (gate_repo / "dirty.txt").write_text("d\n")
        _rc_dirty, _out_dirty = reuse_now(capture=True)
        _n_after_dirty = marker_lines()
        (gate_repo / "dirty.txt").unlink()
        _old_head = vrec().get("head")
        (gate_repo / "head2.txt").write_text("h2\n")
        paths.run(["git", "-C", str(gate_repo), "add", "head2.txt"], timeout=30)
        paths.run(["git", "-C", str(gate_repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "head2"], timeout=30)
        _new_head = registry.git_head(gate_repo)
        _rc_moved, _out_moved = reuse_now(capture=True)
        _n_after_moved = marker_lines()
        _sleep_cmd = f"echo slept >> {reuse_marker}; sleep 30"
        set_field("acceptance_cmd", json.dumps(_sleep_cmd))
        edit_verify(cmd=_sleep_cmd, exit=0, timed_out=False, head=_new_head, head_pre=_new_head,
                    tree=registry.git_tree(gate_repo))
        _rc_sleep, _out_sleep = reuse_now(timeout=1, capture=True)
        _n_after_sleep = marker_lines()
        check("reuse refused on dirty-now/head-moved; allowed only all-conditions-now",
              _rc_run == 0 and _n_after_run == 1 and _rc_reuse == 0 and _n_after_reuse == 1
              and "reuse" in _out_reuse
              and _rc_dirty == 0 and _n_after_dirty == 2 and "reuse refused:" in _out_dirty and "; running" in _out_dirty
              and _new_head != _old_head and _rc_moved == 0 and _n_after_moved == 3 and "reuse refused:" in _out_moved
              and _rc_sleep == 124 and _n_after_sleep == 4 and "reuse refused:" in _out_sleep,
              f"run={_rc_run}/{_n_after_run} reuse={_rc_reuse}/{_n_after_reuse} dirty={_rc_dirty}/{_n_after_dirty} "
              f"moved={_rc_moved}/{_n_after_moved} sleep={_rc_sleep}/{_n_after_sleep} outs={_out_dirty.strip()!r} {_out_moved.strip()!r} {_out_sleep.strip()!r}")
        reuse_marker.unlink(missing_ok=True)
        set_field("acceptance_cmd", json.dumps("true"))
        verify_now()

        # P2-6 stage enum: warn-on-write only (canonical list at ORCHESTRATION.md Task families).
        _stage_warn_text = _capboth(lambda: set_field("stage", json.dumps("dropped_unmeasurable")))[2]
        _stage_after = registry.load_registry()["gatefix"]["stage"]
        _legacy_data = registry.load_registry()
        _legacy_data["gatefix"]["stage"] = "second-pass (coverage)"
        registry.save_registry(_legacy_data)  # legacy on-disk record, bypasses write path
        _legacy_loaded = registry.load_registry()["gatefix"]["stage"]
        _get_text = _capout(lambda: registry.cmd_registry_get(argparse.Namespace(slug="gatefix", key="stage")))[1]
        check("legacy off-enum record still loads; off-enum write warns but succeeds",
              _stage_after == "dropped_unmeasurable" and "warning" in _stage_warn_text
              and "dropped_unmeasurable" in _stage_warn_text
              and _legacy_loaded == "second-pass (coverage)"
              and "second-pass" in _get_text,
              f"warn={_stage_warn_text.strip()!r} after={_stage_after!r} legacy={_legacy_loaded!r}")
        set_field("stage", '"working"')

        # P2-6 acceptance_cmd: empty/missing refused at shipped mutate, loads fine.
        def _empty_acc(data):
            data["gatefix"]["acceptance_cmd"] = ""
            data["gatefix"]["stage"] = "working"
        registry.registry_update(_empty_acc)
        _acc_loaded = registry.load_registry()["gatefix"].get("acceptance_cmd")
        _acc_get_text = _capout(lambda: registry.cmd_registry_get(argparse.Namespace(slug="gatefix", key="acceptance_cmd")))[1]
        _acc_reason = try_shipped()

        def _del_acc(data):
            data["gatefix"].pop("acceptance_cmd", None)
            data["gatefix"]["stage"] = "working"
        registry.registry_update(_del_acc)
        _acc_missing_reason = try_shipped()
        check("empty acceptance_cmd refused at mutate, loads fine",
              _acc_loaded == "" and '""' in _acc_get_text
              and _acc_reason is not None and "set acceptance_cmd" in _acc_reason and "re-run" in _acc_reason
              and _acc_missing_reason is not None and "set acceptance_cmd" in _acc_missing_reason
              and registry.load_registry()["gatefix"]["stage"] != "shipped",
              f"loaded={_acc_loaded!r} reason={_acc_reason!r} missing_reason={_acc_missing_reason!r}")
        set_field("acceptance_cmd", json.dumps("true"))
        verify_now()
        _suffixed_logs = sorted(paths.OUT.glob("gatefix.verify-*.log"))
        check("verify log pid+ts suffix copy written",
              bool(_suffixed_logs) and f"-{os.getpid()}-" in _suffixed_logs[-1].name
              and (paths.OUT / "gatefix.verify.log").exists(),
              f"suffixed={[p.name for p in _suffixed_logs]}")
        def _help_of(argv):
            _buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(_buf):
                    cli.main(argv)
            except SystemExit:
                pass
            return " ".join(_buf.getvalue().split())
        _vprint_rc, _vprint_out = _capout(lambda: verify.cmd_verify(
            argparse.Namespace(slug="gatefix", timeout=5)))
        _vreuse_rc, _vreuse_out = reuse_now(capture=True)
        _vhead, _vtree = vrec()["head"], vrec()["tree"]
        check("verify prints exit/head/tree/worktree labels on run and reuse paths",
              _vprint_rc == 0 and f"verify gatefix: exit 0 head {_vhead} tree {_vtree} worktree {gate_repo}" in _vprint_out
              and _vreuse_rc == 0 and f"verify gatefix: reuse exit 0 head {_vhead} tree {_vtree} worktree {gate_repo}" in _vreuse_out,
              f"run={_vprint_out.strip()!r} reuse={_vreuse_out.strip()!r}")
        _reg_help = _help_of(["registry", "set", "--help"])
        _verify_help = _help_of(["--help"])
        check("registry set --force help names last_force + verify-key refusal; verify help names shipping prints",
              "bypass the shipped gate, recorded as last_force; the verify key is still refused even with --force" in _reg_help
              and "run acceptance_cmd in the record (shipping) worktree; prints exit/head/tree/worktree" in _verify_help,
              f"reg={_reg_help!r} verify_help_tail={_verify_help[-200:]!r}")
    finally:
        _uncap(gate_real)
        gate_state.unlink(missing_ok=True)
        shutil.rmtree(gate_repo, ignore_errors=True)
        (paths.OUT / "gatefix.verify.log").unlink(missing_ok=True)
        for _suffixed_log in paths.OUT.glob("gatefix.verify-*.log"):
            _suffixed_log.unlink(missing_ok=True)

    # 21b. P2-6 lock fallback: writer raises; reader (load_registry, no lock)
    #      proceeds. Stub contention: registry.lock as a directory.
    lock_tmp = paths.TMP / "selftest-lock-tmp"
    _lock_real = _cap((paths, "TMP"), (paths, "STATE"))
    try:
        shutil.rmtree(lock_tmp, ignore_errors=True)
        lock_tmp.mkdir(parents=True)
        (lock_tmp / "registry.lock").mkdir()
        paths.TMP = lock_tmp
        paths.STATE = lock_tmp / "tasks.json"
        registry.save_registry({"lockfix": {"task": "lock selftest", "stage": "planning", "agents": {}}})
        _reader = registry.load_registry()
        _writer_err = None
        try:
            registry.registry_update(lambda data: data.__setitem__("lockfix2", {"stage": "planning"}))
        except paths.OrqError as error:
            _writer_err = str(error)
        check("writer-raise/reader-warn-yield",
              _writer_err is not None and "lock" in _writer_err
              and _reader.get("lockfix", {}).get("stage") == "planning"
              and "lockfix2" not in registry.load_registry(),
              f"writer={_writer_err!r} reader={_reader}")
    finally:
        _uncap(_lock_real)
        shutil.rmtree(lock_tmp, ignore_errors=True)

    def _slug_err(fn):
        try:
            fn()
        except paths.OrqError as error:
            return str(error)
        return None

    _get_slug_err = _slug_err(lambda: registry.cmd_registry_get(argparse.Namespace(slug="BAD SLUG!", key=None)))
    _set_slug_err = _slug_err(lambda: registry.cmd_registry_set(
        argparse.Namespace(slug="BAD SLUG!", key="stage", value='"working"', force=False)))
    check("invalid slug refused get+set",
          _get_slug_err is not None and "invalid slug" in _get_slug_err
          and _set_slug_err is not None and "invalid slug" in _set_slug_err,
          f"get={_get_slug_err!r} set={_set_slug_err!r} (OrqError -> main exit 1)")

    # 21c. P2-6 status: single snapshot + non-dict/missing-key records render.
    _status_real = _cap((paths, "self_pane"), (paths, "self_ws"), (paths, "agent_rows"), (registry, "load_registry"))
    try:
        _status_calls: list = []
        _fake_rows = [
            {"name": "worker-aaa1", "pane_id": "w1:p1", "workspace_id": "w1", "agent_status": "idle"},
            {"name": "foreman-bbb2", "pane_id": "w2:p2", "workspace_id": "w2", "agent_status": "working"},
            "junk-row",
            {"name": "scout-ccc3"},
        ]

        def _fake_agent_rows(ws_arg=None):
            _status_calls.append(ws_arg)
            return list(_fake_rows)

        paths.self_pane = lambda: ""
        paths.self_ws = lambda: "w1"
        paths.agent_rows = _fake_agent_rows
        registry.load_registry = lambda: {
            "aaa1": {"stage": "working", "agents": {"worker-aaa1": {"role": "worker"}}},
            "bbb2": {"stage": "planning", "agents": {"foreman-bbb2": {"role": "foreman"}}},
            "badstr": "not-a-dict",
            "badnum": 42,
            "missagents": {"stage": "legacy-x"},
            "emptyrec": {},
        }
        _status_rc, _status_out = _capout(lambda: status_doctor.cmd_status(argparse.Namespace()))
        check("mixed records render",
              _status_rc == 0 and len(_status_calls) == 1
              and "worker-aaa1" in _status_out and "working" in _status_out
              and "foreman-bbb2" in _status_out and "scout-ccc3" in _status_out
              and "skipped 2 non-dict" in _status_out,
              f"rc={_status_rc} calls={_status_calls} out={_status_out!r}")
    finally:
        _uncap(_status_real)

    # 22. P0-5: spawn ownership matrix (pure) + gate-first stubs. The pure
    #     checks take the caller name as an argument, so no pane lookup is
    #     involved; the stubbed checks rebind globals and restore them.
    def spawn_refusal(caller_name_arg, target_role, target_slug):
        try:
            spawn.check_spawn_ownership(caller_name_arg, target_role, target_slug)
        except paths.OrqError as error:
            return str(error)
        return None

    check("spawn ownership: None may spawn any role/family; angel only its profile subagents",
          spawn_refusal(None, "foreman", "ordofix") is None
          and spawn_refusal(None, "worker", "otherfam") is None
          and spawn_refusal("angel", "foreman", "ordofix") is None
          and spawn_refusal("angel", "planner", "otherfam") is None
          and spawn_refusal("angel", "researcher", "ordofix") is None
          and spawn_refusal("angel", "worker", "ordofix") is None
          and spawn_refusal("angel", "scout", "ordofix") is None
          and spawn_refusal("angel", "reviewer", "ordofix") is not None)
    check("spawn ownership: foreman same-family allow incl slug-2 slice both ways",
          spawn_refusal("foreman-ordofix", "worker", "ordofix") is None
          and spawn_refusal("foreman-ordofix", "worker", "ordofix-2") is None
          and spawn_refusal("foreman-ordofix-2", "scout", "ordofix") is None
          and spawn_refusal("foreman-ordofix-2", "reviewer", "ordofix-2") is None
          and spawn_refusal("foreman-ordofix", "planner", "ordofix") is None
          and spawn_refusal("foreman-ordofix", "researcher", "ordofix") is None)
    check("spawn ownership: foreman cross-family refused",
          spawn_refusal("foreman-ordofix", "worker", "otherfam") is not None
          and spawn_refusal("foreman-ordofix-2", "worker", "otherfam-2") is not None)
    check("spawn ownership: foreman spawning foreman refused",
          spawn_refusal("foreman-ordofix", "foreman", "ordofix") is not None)
    check("spawn ownership: worker/planner/reviewer/researcher may spawn scout same-family only",
          all(spawn_refusal(f"{role}-ordofix", "scout", "ordofix") is None
              and spawn_refusal(f"{role}-ordofix-2", "scout", "ordofix-2") is None
              and spawn_refusal(f"{role}-ordofix", "scout", "otherfam") is not None
              and spawn_refusal(f"{role}-ordofix", "worker", "ordofix") is not None
              for role in ("worker", "planner", "reviewer", "researcher")))
    check("spawn ownership: scout refused with leaf wording",
          spawn_refusal("scout-ordofix", "scout", "ordofix") is not None
          and "is a leaf role and cannot spawn agents" in
          (spawn_refusal("scout-ordofix", "scout", "ordofix") or ""))
    check("spawn ownership: unknown caller role refused",
          spawn_refusal("stranger-ordofix", "scout", "ordofix") is not None)
    check("spawn ownership: child_re covers leaf roles incl researcher, not foreman",
          paths.child_re("ordofix").match("researcher-ordofix") is not None
          and paths.child_re("ordofix").match("researcher-ordofix-2") is not None
          and paths.child_re("ordofix").match("foreman-ordofix") is None)

    spawn_real_globals = _cap((paths, "caller_name"), (paths, "caller_role"), (paths, "self_pane"),
                              (paths, "agent_rows"), (paths, "run"), (paths, "herdr_json"),
                              (paths, "require_pane"), (spawn, "role_model"), (spawn, "new_sid"))
    try:
        paths.self_pane = lambda: "w9:pOwn"
        paths.agent_rows = lambda *a, **k: [
            {"pane_id": "w9:pOwn", "name": "foreman-ordofix"},
            {"pane_id": "w9:pOther", "name": "worker-otherfam"}]
        check("caller_name returns full foreman-<slug>; caller_role contract unchanged",
              paths.caller_name() == "foreman-ordofix" and paths.caller_role() == "foreman")

        creates: list = []
        sid_calls: list = []

        def stub_sid():
            sid_calls.append(1)
            return "stub-sid"

        spawn.new_sid = stub_sid
        fake_run = _fake_run(creates)

        def fake_herdr(*a, **k):
            creates.append(a)
            return {"result": {}}

        paths.caller_name = lambda: "foreman-ordofix"
        paths.caller_role = lambda: "foreman"
        paths.agent_rows = lambda *a, **k: []
        paths.run = fake_run
        paths.herdr_json = fake_herdr
        paths.require_pane = lambda: "w9:pOwn"
        spawn.role_model = lambda role: "stub/role-model"  # isolate the ownership gate from the pi model preflight
        refused = None
        try:
            spawn.cmd_spawn(argparse.Namespace(role="worker", slug="otherfam", dry_run=False, no_scope=None))
        except paths.OrqError as error:
            refused = str(error)
        check("spawn gate-first: cross-family refusal makes zero create calls",
              refused is not None and creates == [] and sid_calls == [], f"refused={refused!r} creates={creates} sid_calls={sid_calls}")

        require_calls: list = []

        def counting_require_pane():
            require_calls.append(1)
            raise paths.OrqError("require_pane called")

        paths.require_pane = counting_require_pane
        spawn.role_model = lambda role: "stub/role-model"
        rc, out_text = _capout(lambda: spawn.cmd_spawn(argparse.Namespace(role="worker", slug="ordofix", dry_run=True, no_scope=None)))
        check("spawn gate-first: dry-run returns before require_pane (pane-less dry-run preserved)",
              rc == 0 and require_calls == [] and sid_calls == [1] and "--kind pi" in out_text and "--session-id stub-sid" in out_text,
              f"rc={rc} require_calls={len(require_calls)} sid_calls={sid_calls} out={out_text!r}")

        role_model_calls: list = []

        def stub_role_model(role):
            role_model_calls.append(role)
            return "stub/role-model"

        spawn.role_model = stub_role_model
        _ovr_rc, override_out = _capout(lambda: spawn.cmd_spawn(argparse.Namespace(role="worker", slug="ordofix", dry_run=True,
                                         no_scope=None, model="test/model-x")))
        override_calls = list(role_model_calls)
        role_model_calls.clear()
        _fb_rc, out_text2 = _capout(lambda: spawn.cmd_spawn(argparse.Namespace(role="worker", slug="ordofix", dry_run=True, no_scope=None)))
        check("spawn --model override wins over role file; absent falls back to role_model",
              "--model test/model-x --thinking medium" in override_out and "--kind pi" in override_out and override_calls == []
              and "--profile-keep-model" in override_out and "--profile worker" in override_out
              and "--profile worker" in out_text2 and "--model" not in out_text2 and role_model_calls == ["worker"],
              f"override={override_out!r} override_calls={override_calls} "
              f"fallback={out_text2!r} calls={role_model_calls}")
        empty_refused = None
        try:
            spawn.cmd_spawn(argparse.Namespace(role="worker", slug="ordofix", dry_run=True,
                                         no_scope=None, model=""))
        except paths.OrqError as error:
            empty_refused = str(error)
        check('spawn --model "" refused before dry-run return',
              empty_refused is not None and "--model" in empty_refused,
              f"refused={empty_refused!r}")
    finally:
        _uncap(spawn_real_globals)

    # 23. P0-6: idle_candidates scoping (unit) + cmd_prune recheck / failed-close
    #     / manual-scope / sweep-Namespace, all on stubbed globals restored in
    #     finally. TMP/LEGACY are rebound to an empty selftest dir so the prune
    #     pane-list rewrite can never touch a live watch file.
    _old_ms = (time.time() - 10 * 3600) * 1000
    cand_sessions = {"sid-alpha": {"updated": _old_ms}, "sid-beta": {"updated": _old_ms},
                     "sid-delta": {"updated": time.time() * 1000},
                     "sid-gamma": {"updated": _old_ms}}
    cand_rows = [_row("worker-alpha", "w9:pA1", "sid-alpha", ws="ws-a"),
                 _row("worker-beta", "w9:pB1", "sid-beta", ws="ws-b"),
                 _row("worker-delta", "w9:pD1", "sid-delta", ws="ws-a"),
                 _row("worker-gamma", "w9:pG1", "sid-gamma", "working", ws="ws-a")]
    scoped_orphans, scoped_untouched = prune.idle_candidates(cand_rows, "ws-a", cand_sessions, 2.0)
    global_orphans, _global_untouched = prune.idle_candidates(cand_rows, "", cand_sessions, 2.0)
    check("idle_candidates (new): ws scoped returns only that workspace's idle; '' global",
          set(scoped_orphans) == {"alpha"} and scoped_untouched == ["delta"]
          and set(global_orphans) == {"alpha", "beta"},
          f"scoped={sorted(scoped_orphans)} untouched={scoped_untouched} global={sorted(global_orphans)}")

    # C-lease (field-free): a live foreman owner row at any status, a held
    # registry stage, or a pending mention protects the family in untouched;
    # foreman-gone + working stage + stale is still an orphan.
    _lease_rows = [_row("foreman-leaseown", "w9:pLO", "sid-alpha", ws="ws-a"),
                   _row("worker-leaseown", "w9:pLW", "sid-alpha", ws="ws-a"),
                   _row("worker-revlease", "w9:pRL", "sid-alpha", ws="ws-a"),
                   _row("worker-planlease", "w9:pPL", "sid-alpha", ws="ws-a"),
                   _row("worker-pendlease", "w9:pPeL", "sid-alpha", ws="ws-a"),
                   _row("worker-worklease", "w9:pWL", "sid-alpha", ws="ws-a")]
    _lease_orphans, _lease_untouched = prune.idle_candidates(
        _lease_rows, "ws-a", cand_sessions, 2.0,
        stages={"revlease": "review", "planlease": "planning", "worklease": "working"},
        pending_slugs={"pendlease"})
    _lease_done_rows = [_row("foreman-doneown", "w9:pDO", "sid-alpha", "done", ws="ws-a"),
                        _row("worker-doneown", "w9:pDW", "sid-alpha", ws="ws-a")]
    _lease_done_orphans, _lease_done_untouched = prune.idle_candidates(
        _lease_done_rows, "ws-a", cand_sessions, 2.0)
    _lease_default_orphans, _lease_default_untouched = prune.idle_candidates(
        [_row("worker-revlease", "w9:pRL", "sid-alpha", ws="ws-a")], "ws-a", cand_sessions, 2.0)
    check("idle_candidates lease (new): live idle/done foreman + review/planning stage + pending protected; working+stale orphan; defaults unprotected",
          set(_lease_orphans) == {"worklease"}
          and set(_lease_untouched) == {"leaseown", "revlease", "planlease", "pendlease"}
          and set(_lease_done_orphans) == set() and _lease_done_untouched == ["doneown"]
          and set(_lease_default_orphans) == {"revlease"} and _lease_default_untouched == [],
          f"orphans={sorted(_lease_orphans)} untouched={sorted(_lease_untouched)} "
          f"done_untouched={_lease_done_untouched} default={sorted(_lease_default_orphans)}")

    # D3: one helper, two forms. Bare slug "worker-held" stays "worker-held"
    # (never strips a role word); agent names foreman-worker-held and
    # worker-worker-held-2 map to that family; distinct family "held"
    # (agent worker-held) is not conflated with it by stage or pending.
    _d3_rows = [_row("worker-worker-held-2", "w9:pD3a", "sid-alpha", ws="ws-a"),
                _row("worker-held", "w9:pD3b", "sid-alpha", ws="ws-a"),
                _row("foreman-worker-held", "w9:pD3c", "sid-alpha", ws="ws-a")]
    _d3_orphans, _d3_untouched = prune.idle_candidates(
        _d3_rows, "ws-a", cand_sessions, 2.0, stages={"worker-held": "review"})
    _d3p_orphans, _d3p_untouched = prune.idle_candidates(
        _d3_rows[:2], "ws-a", cand_sessions, 2.0, pending_slugs={"worker-held"})
    check("idle_candidates slug forms (D3): bare worker-held stays worker-held; foreman-/worker- agents map there; distinct held not conflated",
          prune._bare_slug("worker-held") == "worker-held"
          and prune._bare_slug("worker-held-2") == "worker-held"
          and prune._family_slug("foreman-worker-held") == "worker-held"
          and prune._family_slug("worker-worker-held-2") == "worker-held"
          and prune._family_slug("worker-held") == "held"
          and set(_d3_orphans) == {"held"} and _d3_untouched == ["worker-held"]
          and set(_d3p_orphans) == {"held"} and _d3p_untouched == ["worker-held"],
          f"stage_orphans={sorted(_d3_orphans)} stage_untouched={_d3_untouched} "
          f"pending_orphans={sorted(_d3p_orphans)} pending_untouched={_d3p_untouched}")

    prune_real = _cap((paths, "refuse_leaf"), (prune, "live_session_ids"), (prune, "session_roots"),
                      (prune, "list_sessions"), (paths, "herdr_json"), (registry, "load_registry"),
                      (registry, "registry_update"), (paths, "agent_rows"), (paths, "self_pane"),
                      (paths, "self_ws"), (paths, "run"), (paths, "delete_session"),
                      (paths, "remove_tree_panes"), (paths, "stop_watcher"), (paths, "pane_rows"),
                      (paths, "TMP"), (paths, "LEGACY"))
    prune_tmp = paths.TMP / "selftest-prune-tmp"
    prune_state: dict = {}

    def prune_rows(ws=None):
        prune_state["calls"] = prune_state.get("calls", 0) + 1
        rows = prune_state["snapshot"] if prune_state["calls"] <= 2 else prune_state["recheck"]
        return [dict(r) for r in rows if not ws or r.get("workspace_id") == ws]

    prune_run = _fake_run(lambda: prune_state["close"], rc=lambda cmd: prune_state["close_rc"].get(cmd[-1], 0))

    def prune_delete(session):
        prune_state["delete"].append(session.get("id"))
        return True

    def prune_snapshot_agents(*_a, **_k):
        rows = prune_state.get("snapshot", []) + prune_state.get("recheck", [])
        return {"result": {"snapshot": {"agents": [{"pane_id": r["pane_id"]} for r in rows]}}}

    def prune_pane_rows(ws=None):
        prune_state["pane_calls"] = prune_state.get("pane_calls", 0) + 1
        if prune_state["pane_error"] and prune_state["pane_calls"] > 1:
            raise paths.OrqError("pane list stub failed")
        rows = prune_state["panes"] if prune_state["pane_calls"] <= 1 else prune_state["pane_recheck"]
        return [dict(r) for r in rows if not ws or r.get("workspace_id") == ws]

    def prune_setup(snapshot, recheck, close_rc=None, ws_value="ws-a", panes=None, pane_recheck=None):
        prune_state.clear()
        prune_state.update(snapshot=snapshot, recheck=recheck, close_rc=close_rc or {},
                           close=[], delete=[], calls=0, ws=ws_value,
                           panes=list(panes or []),
                           pane_recheck=list(panes or []) if pane_recheck is None else list(pane_recheck),
                           pane_calls=0, pane_error=False)
        prune_tmp.mkdir(parents=True, exist_ok=True)
        for _stale in prune_tmp.glob("herdr-pending-pane.*.json"):
            _stale.unlink()
        _set([(paths, "refuse_leaf", lambda *_a, **_k: None), (prune, "live_session_ids", lambda: set()),
              (prune, "session_roots", lambda: []), (prune, "list_sessions", lambda *_a, **_k: []),
              (paths, "herdr_json", prune_snapshot_agents), (registry, "load_registry", lambda: {}),
              (registry, "registry_update", lambda _mut: []), (paths, "agent_rows", prune_rows),
              (paths, "pane_rows", prune_pane_rows),
              (paths, "self_pane", lambda: "w9:pSelf"), (paths, "self_ws", lambda: prune_state["ws"]),
              (paths, "run", prune_run), (paths, "delete_session", prune_delete),
              (paths, "remove_tree_panes", lambda ids: []), (paths, "stop_watcher", lambda pane: None),
              (paths, "TMP", prune_tmp), (paths, "LEGACY", prune_tmp)])

    try:
        prune_setup(
            [_row("worker-flipa", "w9:pA", "sid-flipa", ws="ws-a"),
             _row("worker-flipb", "w9:pB", "sid-flipb", ws="ws-a")],
            [_row("worker-flipa", "w9:pA", "sid-flipa", "working", ws="ws-a"),
             _row("worker-flipb", "w9:pB", "sid-flipb", "blocked", ws="ws-a")])
        rc_a, text_a = _capout(lambda: prune.cmd_prune(argparse.Namespace(apply=True, close_orphans=True, older_than=24.0,
                                                idle_hours=2.0, all_workspaces=True)))
        check("prune recheck (new): re-fetched working/blocked -> no pane close, logged, no session swept",
              rc_a == 0 and prune_state["close"] == [] and prune_state["delete"] == []
              and "skip close worker-flipa: now working" in text_a
              and "skip close worker-flipb: now blocked" in text_a,
              f"close={prune_state['close']} delete={prune_state['delete']}")

        prune_setup(
            [_row("worker-failc", "w9:pC", "sid-failc", ws="ws-a"),
             _row("worker-okc", "w9:pD", "sid-okc", ws="ws-a")],
            [_row("worker-failc", "w9:pC", "sid-failc", ws="ws-a"),
             _row("worker-okc", "w9:pD", "sid-okc", ws="ws-a")],
            close_rc={"w9:pC": 1, "w9:pD": 0})
        rc_b, _text_b = _capout(lambda: prune.cmd_prune(argparse.Namespace(apply=True, close_orphans=True, older_than=24.0,
                                                idle_hours=2.0, all_workspaces=True)))
        closed_panes = [cmd[-1] for cmd in prune_state["close"]]
        check("prune failed close (new): rc!=0 session not collected/deleted; rc==0 control is",
              rc_b == 0 and closed_panes == ["w9:pC", "w9:pD"]
              and prune_state["delete"] == ["sid-okc"],
              f"closed={closed_panes} deleted={prune_state['delete']}")

        # B-4: retire_plan appended only when >=1 row for the slug closed rc0.
        # registry_update stub runs real apply_plan on a fake registry, which
        # is the downstream consumption of retire_plan (cmd_prune apply_plan).
        _b4_reg_skip = {"flipa": {"stage": "working"}, "flipb": {"stage": "working"}}
        _b4_calls_skip: list = []
        prune_setup(
            [_row("worker-flipa", "w9:pA", "sid-flipa", ws="ws-a"),
             _row("worker-flipb", "w9:pB", "sid-flipb", ws="ws-a")],
            [_row("worker-flipa", "w9:pA", "sid-flipa", "working", ws="ws-a"),
             _row("worker-flipb", "w9:pB", "sid-flipb", "blocked", ws="ws-a")])

        def _b4_update_skip(mut):
            _b4_calls_skip.append(mut)
            return mut(_b4_reg_skip)

        registry.registry_update = _b4_update_skip
        _capout(lambda: prune.cmd_prune(argparse.Namespace(apply=True, close_orphans=True, older_than=24.0,
                                         idle_hours=2.0, all_workspaces=True)))
        _b4_skip_ok = not _b4_calls_skip and all(
            rec["stage"] == "working" for rec in _b4_reg_skip.values())
        _b4_reg = {"failc": {"stage": "working"}, "okc": {"stage": "working"}}
        prune_setup(
            [_row("worker-failc", "w9:pC", "sid-failc", ws="ws-a"),
             _row("worker-okc", "w9:pD", "sid-okc", ws="ws-a")],
            [_row("worker-failc", "w9:pC", "sid-failc", ws="ws-a"),
             _row("worker-okc", "w9:pD", "sid-okc", ws="ws-a")],
            close_rc={"w9:pC": 1, "w9:pD": 0})
        registry.registry_update = lambda mut: mut(_b4_reg)
        _capout(lambda: prune.cmd_prune(argparse.Namespace(apply=True, close_orphans=True, older_than=24.0,
                                         idle_hours=2.0, all_workspaces=True)))
        check("prune retire_plan gated (B-4): all-skipped no append; failed no append; one rc0 appends",
              _b4_skip_ok and _b4_reg["okc"]["stage"] == "retired"
              and _b4_reg["failc"]["stage"] == "working",
              f"skip_ok={_b4_skip_ok} calls_skip={len(_b4_calls_skip)} reg={_b4_reg}")

        prune_setup([_row("worker-alpha", "w9:pA1", "sid-alpha", ws="ws-a"),
                     _row("worker-beta", "w9:pB1", "sid-beta", ws="ws-b")], [], ws_value="ws-a")
        rc_c, text_c = _capout(lambda: prune.cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                                idle_hours=2.0, all_workspaces=False)))
        check("manual prune default (new): self_ws() scopes candidates to caller's workspace",
              rc_c == 0 and "worker-alpha" in text_c and "worker-beta" not in text_c,
              text_c.splitlines()[2] if len(text_c.splitlines()) > 2 else "")

        prune_setup([], [], ws_value="")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc_refuse = prune.cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                                     idle_hours=2.0, all_workspaces=False))
            rc_all = prune.cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                                  idle_hours=2.0, all_workspaces=True))
        check("manual prune undeterminable ws (new): no flag refuses exit 2; --all-workspaces bypasses",
              rc_refuse == 2 and "--all-workspaces" in err.getvalue() and rc_all == 0
              and prune_state["calls"] == 2,
              f"refuse={rc_refuse} all={rc_all} agent_rows_calls={prune_state['calls']} err={err.getvalue().strip()}")

        captured: list = []
        real_prune = prune.cmd_prune

        def capturing_prune(ns):
            captured.append(ns)
            return 0

        prune.cmd_prune = capturing_prune
        try:
            prune.sweep_idle()
            prune.sweep_idle("ws-a")
        finally:
            prune.cmd_prune = real_prune
        check("sweep_idle Namespace (new, real sweep_idle + captured cmd_prune): sets workspace+all_workspaces, ''=global",
              len(captured) == 2 and captured[0].workspace == "" and captured[0].all_workspaces is True
              and captured[1].workspace == "ws-a" and captured[1].all_workspaces is False,
              f"{[(c.workspace, c.all_workspaces) for c in captured]}")

        # C-lease through cmd_prune (dry-run): stage=review with the foreman
        # gone is untouched (not orphan, not ghost); a pending watcher
        # mention protects its ghost; foreman-gone + working + stale (no
        # sessions stubbed) is still orphan and ghost. A corrupt state file
        # beside the valid one is ignored.
        prune_setup(
            [_row("worker-revfall", "w9:pR", "sid-gone", ws="ws-a"),
             _row("worker-workfall", "w9:pW", "sid-gone", ws="ws-a")],
            [], ws_value="ws-a")
        registry.load_registry = lambda: {
            "revfall": {"stage": "review", "agents": {}},
            "workfall": {"stage": "working", "agents": {}},
            "pendghost": {"stage": "working", "agents": {}},
            "workghost": {"stage": "working", "agents": {}},
        }
        prune_tmp.mkdir(parents=True, exist_ok=True)
        (prune_tmp / "herdr-watch-state.fake1.json").write_text(json.dumps(
            {"pending": [{"name": "worker-pendghost"}]}))
        (prune_tmp / "herdr-watch-state.bad.json").write_text("{not json")
        rc_lease, text_lease = _capout(lambda: prune.cmd_prune(
            argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                               idle_hours=2.0, all_workspaces=True)))
        _lease_lines = text_lease.splitlines()
        _untouched_line = next((l for l in _lease_lines if l.startswith("families leased")), "")
        _ghost_line = next((l for l in _lease_lines if l.startswith("registry ghosts")), "")
        check("cmd_prune lease (new): dry-run lists review-stage protected untouched, pending-mention protected ghost; working+stale still orphan/ghost",
              rc_lease == 0 and "revfall" in _untouched_line and "workfall" not in _untouched_line
              and "worker-revfall" not in text_lease and "worker-workfall" in text_lease
              and "workghost" in _ghost_line and "workfall" in _ghost_line
              and "revfall" not in _ghost_line and "pendghost" not in _ghost_line,
              f"untouched={_untouched_line!r} ghosts={_ghost_line!r}")

        # 23b. Agentless orphan panes: pure predicate unit table, then
        # cmd_prune dry-run/apply/recheck/pending/scope on stubbed pane rows.
        def _prow(pid, ws="ws-a", **kw):
            row = {"pane_id": pid, "workspace_id": ws, "agent_status": "unknown",
                   "focused": False, "cwd": "", "tokens": None}
            row.update(kw)
            return row

        _wt = str(Path.home() / ".worktrees")
        _unit_panes = [
            _prow("w9:uPend", tokens={"tree": "Angel ws-a"}),
            _prow("w9:uLabel", tokens={"tree": "worker-websearch"}),
            _prow("w9:uCwd", cwd=f"{_wt}/websearch"),
            _prow("w9:uDel", cwd=f"{_wt}/arbexec (deleted)"),
            _prow("w9:uFocus", focused=True, cwd=f"{_wt}/x"),
            _prow("w9:uAgent", agent="pi", cwd=f"{_wt}/x"),
            _prow("w9:uStatus", agent_status="working", cwd=f"{_wt}/x"),
            _prow("w9:uRoot", tokens={"tree": "Angel ws-a"}),
            _prow("w9:uListed", tokens={"tree": "Angel ws-a"}),
            _prow("w9:uLive", tokens={"tree": "Angel ws-a"}),
            _prow("w9:uSelf", tokens={"tree": "Angel ws-a"}),
            _prow("w9:uOther", ws="ws-b", tokens={"tree": "worker-otherfam"}),
            _prow("w9:uPlain", cwd="/tmp/elsewhere"),
            _prow("w9:uBoth", tokens={"tree": "worker-bothfam"}),
        ]
        _unit_kw = dict(live_agent_panes={"w9:uLive"}, listed={"w9:uListed"},
                        roots={"w9:uRoot"}, self_pane="w9:uSelf",
                        pending={"w9:uPend": {"pane_id": "w9:uPend", "ts": 0},
                                 "w9:uBoth": {"pane_id": "w9:uBoth", "ts": 0}},
                        worktree_roots={_wt})
        _unit = [(p["pane_id"], r) for p, r in prune.agentless_orphans(_unit_panes, ws="ws-a", **_unit_kw)]
        _unit_all = [(p["pane_id"], r) for p, r in prune.agentless_orphans(_unit_panes, ws="", **_unit_kw)]
        check("agentless_orphans (new): pending/label/cwd accepted (deleted cwd stripped), focused/agent/live/root/listed/self/wrong-ws/plain rejected, ws='' global, reason order",
              _unit == [("w9:uBoth", "pending"), ("w9:uCwd", "cwd"), ("w9:uDel", "cwd"),
                        ("w9:uLabel", "label"), ("w9:uPend", "pending")]
              and _unit_all == [("w9:uBoth", "pending"), ("w9:uCwd", "cwd"), ("w9:uDel", "cwd"),
                               ("w9:uLabel", "label"), ("w9:uOther", "label"), ("w9:uPend", "pending")],
              f"scoped={_unit} global={_unit_all}")

        _ap = _prow("w9:gOrph", tokens={"tree": "worker-orphanpane"})
        prune_setup([], [], panes=[_ap])
        rc_od, text_od = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=False, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        check("cmd_prune orphan panes (new): dry-run lists header/row/footer, zero close calls",
              rc_od == 0 and "orphan panes (unlisted, agentless): 1" in text_od
              and "  - w9:gOrph  label  worker-orphanpane  cwd=" in text_od
              and "  --apply --close-orphans closes them" in text_od
              and prune_state["close"] == [],
              f"close={prune_state['close']} out={text_od.strip().splitlines()[-4:]}")

        prune_setup([], [], panes=[_ap])
        _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=True, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        check("cmd_prune orphan panes (new): --apply without --close-orphans closes nothing",
              prune_state["close"] == [], f"close={prune_state['close']}")

        prune_setup([], [], panes=[_ap])
        _pend = paths.write_pending_pane("w9:gOrph", "worker-orphanpane")
        _pend_data = json.loads(_pend.read_text())
        _pend_data["ts"] = time.time() - 1000
        _pend.write_text(json.dumps(_pend_data))
        rc_oc, text_oc = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=True, close_orphans=True, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        check("cmd_prune orphan panes (new): apply --close-orphans closes once, clears pending on rc0, counts closed",
              rc_oc == 0 and prune_state["close"] == [["herdr", "pane", "close", "w9:gOrph"]]
              and not _pend.exists() and "closed 1 orphan pane(s)" in text_oc,
              f"close={prune_state['close']} pending={_pend.exists()}")

        _skip_ok, _skip_detail = True, []
        for _want, _fresh, _err in [
                ("now focused", [_prow("w9:gSkip", focused=True)], False),
                ("now agent", [_prow("w9:gSkip", agent="pi")], False),
                ("now agent", [_prow("w9:gSkip", agent_status="working")], False),
                ("gone", [], False),
                ("recheck failed", [], True)]:
            prune_setup([], [], panes=[_prow("w9:gSkip", tokens={"tree": "worker-skipfam"})],
                        pane_recheck=_fresh)
            prune_state["pane_error"] = _err
            _rc, _txt = _capout(lambda: prune.cmd_prune(argparse.Namespace(
                apply=True, close_orphans=True, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
            _ok = f"skip close w9:gSkip: {_want}" in _txt and prune_state["close"] == []
            _skip_ok = _skip_ok and _ok
            _skip_detail.append((_want, _ok))
        check("cmd_prune orphan panes (new): re-fetch focused/agent/working/gone/error each skips the close",
              _skip_ok, f"{_skip_detail}")

        prune_setup([], [], panes=[_prow("w9:gFail", tokens={"tree": "worker-failfam"})],
                    close_rc={"w9:gFail": 1})
        _pf = paths.write_pending_pane("w9:gFail")
        _pf_data = json.loads(_pf.read_text())
        _pf_data["ts"] = time.time() - 1000
        _pf.write_text(json.dumps(_pf_data))
        _rc_fc, _txt_fc = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=True, close_orphans=True, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        check("cmd_prune orphan panes (new): failed close rc1 keeps pending, closed stays 0",
              _pf.exists() and "closed 0 orphan pane(s)" in _txt_fc,
              f"pending={_pf.exists()} tail={_txt_fc.strip().splitlines()[-1:]}")

        prune_setup([], [], panes=[])
        _pa = paths.write_pending_pane("w9:gAbsent")
        _pa_data = json.loads(_pa.read_text())
        _pa_data["ts"] = time.time() - 1000
        _pa.write_text(json.dumps(_pa_data))
        _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=False, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        _pa_dry = _pa.exists()
        _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=True, close_orphans=True, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        check("cmd_prune orphan panes (new): pending for an absent pane removed on apply only",
              _pa_dry and not _pa.exists(), f"dry_kept={_pa_dry} after_apply={_pa.exists()}")

        prune_setup([], [], panes=[])
        _pbad = prune_tmp / "herdr-pending-pane.w9-badid.json"
        _pbad.write_text(json.dumps({"pane_id": 123, "ts": 0}))
        _pgood = paths.write_pending_pane("w9:gAbsent2")
        _pgood_data = json.loads(_pgood.read_text())
        _pgood_data["ts"] = time.time() - 1000
        _pgood.write_text(json.dumps(_pgood_data))
        _rc_bad, _txt_bad = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=True, close_orphans=True, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        check("cmd_prune orphan panes (new): non-string pending pane_id skipped, sweep still clears the good absent record",
              _rc_bad == 0 and _pbad.exists() and not _pgood.exists()
              and paths.pending_pane_rows() == [],
              f"rc={_rc_bad} bad_kept={_pbad.exists()} good_cleared={not _pgood.exists()}")

        prune_setup([], [], panes=[_prow("w9:gFresh")])
        _pfresh = paths.write_pending_pane("w9:gFresh", "worker-fresh")
        _rc_fr, _txt_fr = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=False, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        _pfresh_data = json.loads(_pfresh.read_text())
        _pfresh_data["ts"] = time.time() - 1000
        _pfresh.write_text(json.dumps(_pfresh_data))
        _rc_fr2, _txt_fr2 = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=False, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        check("cmd_prune orphan panes (new): fresh pending (within grace) is never a candidate, stale is",
              "orphan panes (unlisted, agentless): 0" in _txt_fr
              and "orphan panes (unlisted, agentless): 1" in _txt_fr2
              and "  - w9:gFresh  pending  worker-fresh" in _txt_fr2 and _pfresh.exists(),
              f"fresh={_txt_fr.strip().splitlines()[-2:]} stale={_txt_fr2.strip().splitlines()[-2:]}")

        _ws_panes = [_prow("w9:gA", ws="ws-a", tokens={"tree": "worker-wsafam"}),
                     _prow("w9:gB", ws="ws-b", tokens={"tree": "worker-wsbfam"})]
        prune_setup([], [], panes=_ws_panes, ws_value="ws-a")
        _rc_s, _txt_s = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=False, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=False)))
        prune_setup([], [], panes=_ws_panes, ws_value="ws-a")
        _rc_g, _txt_g = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=False, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        check("cmd_prune orphan panes (new): workspace scope filters the list, --all-workspaces is global",
              "w9:gA" in _txt_s and "w9:gB" not in _txt_s
              and "w9:gA" in _txt_g and "w9:gB" in _txt_g,
              f"scoped={_txt_s.strip().splitlines()[-4:]} global={_txt_g.strip().splitlines()[-4:]}")
    finally:
        _uncap(prune_real)
        shutil.rmtree(prune_tmp, ignore_errors=True)

    # 24. P1-7: dispatch snapshot/transition + scoped poll + isinstance guard.
    dispatch_real = _cap((paths, "caller_role"), (paths, "self_pane"), (paths, "self_ws"),
                         (paths, "agent_rows"), (registry, "load_registry"), (paths, "run"),
                         (paths, "BRIEFS"), (time, "sleep"))
    dbriefs = paths.TMP / "selftest-dispatch-briefs"
    dstate: dict = {}

    def d_rows(ws=None):
        dstate["ws_calls"].append(ws)
        if dstate.get("bad"):
            return ["not-a-row"]  # type: ignore[return-value]
        rows = [
            {"name": "worker-ordofix", "workspace_id": "ws-a",
             "pane_id": "w9:pT", "agent_status": dstate["status"]},
            {"name": "worker-ordofix", "workspace_id": "ws-b",
             "pane_id": "w9:pOther", "agent_status": "working"},
        ]
        return [dict(r) for r in rows if not ws or r.get("workspace_id") == ws]

    d_run = _fake_run(lambda: dstate["prompts"], stdout="{}",
                      effect=lambda cmd: dstate.__setitem__("status", "working") if dstate.get("flip") else None)

    def d_setup(status, flip=False, bad=False):
        dstate.clear()
        dstate.update(status=status, flip=flip, bad=bad, prompts=[], ws_calls=[])

    try:
        dbriefs.mkdir(parents=True, exist_ok=True)
        (dbriefs / "worker-ordofix.md").write_text("brief\n")
        _set([(paths, "caller_role", lambda: None), (paths, "self_pane", lambda: "w9:pSelf"),
              (paths, "self_ws", lambda: "ws-a"), (paths, "agent_rows", d_rows),
              (registry, "load_registry", lambda: {"ordofix": {"stage": "working"}}),
              (paths, "run", d_run), (paths, "BRIEFS", dbriefs), (time, "sleep", lambda *_a, **_k: None)])
        dns = argparse.Namespace(role="worker", slug="ordofix")

        d_setup("working")
        rc4, out_text = _capout(lambda: brief_dispatch.cmd_dispatch(dns))
        check("dispatch already-working never returns 0; exit3 semantics match SKILL.md "
              "(already-working -> exit 4, no prompt, scoped poll)",
              rc4 == 4 and dstate["prompts"] == [] and "already working" in out_text
              and dstate["ws_calls"] and all(c == "ws-a" for c in dstate["ws_calls"]),
              f"rc={rc4} prompts={len(dstate['prompts'])} ws={dstate['ws_calls']}")

        d_setup("idle", flip=True)
        rc0, _out0 = _capout(lambda: brief_dispatch.cmd_dispatch(dns))
        check("dispatch transition idle->working returns 0 once, polls scoped to self_ws",
              rc0 == 0 and len(dstate["prompts"]) == 1
              and dstate["ws_calls"] and all(c == "ws-a" for c in dstate["ws_calls"]),
              f"rc={rc0} prompts={len(dstate['prompts'])} ws={dstate['ws_calls']}")

        d_setup("idle", flip=False)
        rc3, out_text3 = _capout(lambda: brief_dispatch.cmd_dispatch(dns))
        check("dispatch prompt-delivered-not-yet-working returns 3, do not resubmit",
              rc3 == 3 and len(dstate["prompts"]) == 1
              and "delivered, not yet working" in out_text3
              and all(c == "ws-a" for c in dstate["ws_calls"]),
              f"rc={rc3} prompts={len(dstate['prompts'])} ws_calls={len(dstate['ws_calls'])}")

        d_setup("idle", bad=True)
        rc_bad, _o_bad, err_text = _capboth(lambda: cli.main(["dispatch", "worker", "ordofix"]))
        check("dispatch non-dict agent row -> clean OrqError exit 1 via main, no AttributeError",
              rc_bad == 1 and "non-object row" in err_text
              and "AttributeError" not in err_text and dstate["prompts"] == [],
              f"rc={rc_bad} err={err_text.strip()}")
    finally:
        _uncap(dispatch_real)
        shutil.rmtree(dbriefs, ignore_errors=True)

    # 25. P1-8: brief slug/empty exits pre-write, meter caller-only, tmp+replace
    #     overwrite with report-only rotation.
    brief_real = _cap((paths, "caller_role"), (paths, "BRIEFS"), (paths, "OUT"),
                      (brief_dispatch, "meter"), (sys, "stdin"))
    bbriefs = paths.TMP / "selftest-briefs-p18"
    bout = paths.TMP / "selftest-out-p18"
    bname = "worker-ordofix"
    bbrief = bbriefs / f"{bname}.md"
    breport = bout / f"{bname}.md"
    bprev = bout / f"{bname}.prev.md"
    metered: list = []

    def b_setup(body_text):
        bbriefs.mkdir(parents=True, exist_ok=True)
        bout.mkdir(parents=True, exist_ok=True)
        bbrief.write_text("OLD BRIEF\n")
        breport.write_text("OLD REPORT\n")
        bprev.unlink(missing_ok=True)
        metered.clear()
        sys.stdin = io.StringIO(body_text)

    try:
        _meter_real = brief_dispatch.meter
        _set([(paths, "caller_role", lambda: None), (paths, "BRIEFS", bbriefs), (paths, "OUT", bout),
              (brief_dispatch, "meter", lambda body, role: metered.append(body))])

        vsec = (
            "\n## Verifiable check\n"
            "```bash\n"
            "python3 -c \"import sys; sys.exit(0)\"\n"
            "# exit 0; stdout: ok\n"
            "# red-before-fix: same command exits 1 before the fix\n"
            "```\n"
        )

        b_setup("  \n\t\n")
        rc_empty, out_text = _capout(lambda: cli.main(["brief", "worker", "ordofix"]))
        check("empty brief exit2 pre-write; rewrite rotates report only (empty case: no write, no rotate)",
              rc_empty == 2 and bbrief.read_text() == "OLD BRIEF\n"
              and breport.read_text() == "OLD REPORT\n" and not bprev.exists()
              and metered == [] and list(bbriefs.glob("*.tmp")) == [],
              f"rc={rc_empty} metered={metered} out={out_text.strip()!r}")

        caller_body = "CallerBodyMarker fact orq.py:123 `quoted` measured\n" + vsec
        b_setup(caller_body)
        rc_ok, stdout_text = _capout(lambda: cli.main(["brief", "worker", "ordofix"]))
        brief_text = bbrief.read_text() if bbrief.exists() else ""
        check("rewrite rotates report only; brief overwritten via tmp+replace, meter sees caller only, injection trimmed",
              rc_ok == 0 and bprev.read_text() == "OLD REPORT\n" and not breport.exists()
              and brief_text.startswith(caller_body) and "OLD BRIEF" not in brief_text
              and "## Report" in brief_text and str(breport) in brief_text
              and "worker-ordofix.progress.md" in brief_text
              and "Every shell command starts with `rtk`" not in brief_text
              and not hasattr(brief_dispatch, "SHELL_RULE")
              and all(k in brief_text for k in ("status:", "summary:", "tree:", "worktree:", "blocker:", "evidence:", "log:"))
              and "<report-stem>.log beside the report" in brief_text
              and list(bbriefs.glob("*.prev.md")) == [] and list(bbriefs.glob("*.tmp")) == []
              and metered == [caller_body],
              f"rc={rc_ok} prev={list(bbriefs.glob('*.prev.md'))} metered={metered!r}")
        check("brief stdout is 3-part (brief path, report path, dispatch line), body never on stdout",
              f"brief:  {bbrief}" in stdout_text and f"report: {breport}" in stdout_text
              and "dispatch:" in stdout_text and "orq dispatch worker ordofix" in stdout_text
              and "CallerBodyMarker" not in stdout_text,
              stdout_text.replace("\n", " | "))

        before_files = sorted(p.name for p in bbriefs.iterdir())
        b_setup("some body\n")
        bbrief.write_text("OLD BRIEF\n")
        breport.write_text("OLD REPORT\n")
        metered.clear()
        rc_slug, _o_slug, err_text = _capboth(lambda: cli.main(["brief", "worker", "BAD!!"]))
        check("brief invalid slug exit2 before any write",
              rc_slug == 2 and "invalid slug" in err_text and metered == []
              and bbrief.read_text() == "OLD BRIEF\n" and breport.read_text() == "OLD REPORT\n"
              and sorted(p.name for p in bbriefs.iterdir()) == before_files,
              f"rc={rc_slug} err={err_text.strip()}")
        meter_outs = []
        for _mrole in ("planner", "worker", "foreman", "scout", "reviewer", "researcher", "angel"):
            _mr, _mt = _capout(lambda r=_mrole: _meter_real("facts a.py:1 b.py:2 c.py:3 measured", r))
            meter_outs.append((_mrole, "meter:" in _mt))
        check("meter is planner/worker only; foreman and other roles silent",
              meter_outs == [("planner", True), ("worker", True), ("foreman", False),
                             ("scout", False), ("reviewer", False), ("researcher", False),
                             ("angel", False)],
              repr(meter_outs))

        # strict: planner/worker briefs with 0 refs refuse before any write or rotate.
        for _srole in ("worker", "planner"):
            _sbrief = bbriefs / f"{_srole}-ordofix.md"
            _sreport = bout / f"{_srole}-ordofix.md"
            _sprev = bout / f"{_srole}-ordofix.prev.md"
            _sreport.parent.mkdir(parents=True, exist_ok=True)
            _sbrief.write_text("OLD BRIEF\n")
            _sreport.write_text("OLD REPORT\n")
            _sprev.unlink(missing_ok=True)
            metered.clear()
            sys.stdin = io.StringIO("no refs here\n")
            _src, _sout = _capout(lambda r=_srole: cli.main(["brief", r, "ordofix", "--strict"]))
            check(f"strict brief ({_srole}) with 0 refs exits 2 pre-write; no rotate, no meter",
                  _src == 2 and "rescout first" in _sout
                  and _sbrief.read_text() == "OLD BRIEF\n"
                  and _sreport.read_text() == "OLD REPORT\n" and not _sprev.exists()
                  and metered == [] and list(bbriefs.glob("*.tmp")) == [],
                  f"rc={_src} out={_sout.strip()!r} metered={metered}")
        b_setup("facts a.py:1 b.py:2 c.py:3 measured\n" + vsec)
        _rc_refs, _out_refs = _capout(lambda: cli.main(["brief", "worker", "ordofix", "--strict"]))
        check("strict brief with refs proceeds: brief overwritten, report rotated",
              _rc_refs == 0 and bbrief.read_text().startswith("facts a.py:1 b.py:2 c.py:3 measured\n")
              and bprev.read_text() == "OLD REPORT\n" and not breport.exists()
              and len(metered) == 1,
              f"rc={_rc_refs} metered={metered}")
        for _xrole in ("foreman", "scout"):
            _xbrief = bbriefs / f"{_xrole}-ordofix.md"
            _xreport = bout / f"{_xrole}-ordofix.md"
            _xbrief.write_text("OLD BRIEF\n")
            _xreport.write_text("OLD REPORT\n")
            sys.stdin = io.StringIO("no refs here\n")
            _xrc, _xout = _capout(lambda r=_xrole: cli.main(["brief", r, "ordofix", "--strict"]))
            check(f"strict brief ({_xrole}) with 0 refs is exempt and written",
                  _xrc == 0 and _xbrief.read_text().startswith("no refs here\n"),
                  f"rc={_xrc} out={_xout.strip()!r}")
        b_setup("no refs here\n" + vsec)
        _nrc, _nout = _capout(lambda: cli.main(["brief", "worker", "ordofix"]))
        check("non-strict 0-refs worker brief still written",
              _nrc == 0 and bbrief.read_text().startswith("no refs here\n"),
              f"rc={_nrc}")

        # worker Verifiable check gate: refuse pre-write, accept with section or --no-check.
        b_setup("no check here\n")
        rc_nocheck, out_nocheck = _capout(lambda: cli.main(["brief", "worker", "ordofix"]))
        check("worker brief without Verifiable check refused exit2 pre-write; no rotate, no meter, no tmp",
              rc_nocheck == 2 and "Verifiable check" in out_nocheck
              and "nothing written or rotated" in out_nocheck
              and bbrief.read_text() == "OLD BRIEF\n"
              and breport.read_text() == "OLD REPORT\n" and not bprev.exists()
              and metered == [] and list(bbriefs.glob("*.tmp")) == [],
              f"rc={rc_nocheck} out={out_nocheck.strip()!r} metered={metered}")

        ok_body = "facts a.py:1 measured\n" + vsec
        b_setup(ok_body)
        rc_check, out_check = _capout(lambda: cli.main(["brief", "worker", "ordofix"]))
        vtext = bbrief.read_text() if bbrief.exists() else ""
        check("worker brief with Verifiable check heading and fenced block accepted; written, report rotated, metered",
              rc_check == 0 and vtext.startswith(ok_body)
              and "## Verifiable check" in vtext
              and bprev.read_text() == "OLD REPORT\n" and not breport.exists()
              and metered == [ok_body],
              f"rc={rc_check} out={out_check.strip()!r} metered={len(metered)}")

        b_setup("no check here\n")
        rc_skip, out_skip = _capout(lambda: cli.main(
            ["brief", "worker", "ordofix", "--no-check", "docs-only slice: no runnable check"]))
        check("worker brief without check accepted with non-empty --no-check reason",
              rc_skip == 0 and bbrief.read_text().startswith("no check here\n")
              and bprev.read_text() == "OLD REPORT\n" and not breport.exists()
              and len(metered) == 1,
              f"rc={rc_skip} out={out_skip.strip()!r} metered={len(metered)}")

        b_setup("no check here\n")
        rc_blank, out_blank = _capout(lambda: cli.main(["brief", "worker", "ordofix", "--no-check", ""]))
        check("worker brief --no-check empty reason refused exit2 pre-write; no rotate, no meter",
              rc_blank == 2 and "non-empty" in out_blank
              and bbrief.read_text() == "OLD BRIEF\n" and breport.read_text() == "OLD REPORT\n"
              and not bprev.exists() and metered == [] and list(bbriefs.glob("*.tmp")) == [],
              f"rc={rc_blank} out={out_blank.strip()!r}")

        for _nrole in ("planner", "reviewer", "scout", "researcher", "foreman"):
            _nb = bbriefs / f"{_nrole}-ordofix.md"
            _nr = bout / f"{_nrole}-ordofix.md"
            _np = bout / f"{_nrole}-ordofix.prev.md"
            _nb.write_text("OLD BRIEF\n")
            _nr.write_text("OLD REPORT\n")
            _np.unlink(missing_ok=True)
            sys.stdin = io.StringIO("no refs here, no Verifiable check\n")
            _nrc, _nout = _capout(lambda r=_nrole: cli.main(["brief", r, "ordofix"]))
            check(f"non-worker brief ({_nrole}) 0 refs without check unchanged non-strict: written, report rotated",
                  _nrc == 0 and _nb.read_text().startswith("no refs here, no Verifiable check\n")
                  and _np.read_text() == "OLD REPORT\n" and not _nr.exists(),
                  f"rc={_nrc} out={_nout.strip()!r}")
    finally:
        _uncap(brief_real)
        shutil.rmtree(bbriefs, ignore_errors=True)
        shutil.rmtree(bout, ignore_errors=True)

    # 26. P1-9: registry-write failure inside spawn's cleanup try -> cleanup,
    #     OrqError exit 1 via main, no "spawned" print; success control.
    spawn9_real = _cap((paths, "caller_role"), (paths, "caller_name"), (paths, "agent_rows"),
                       (spawn, "role_model"), (spawn, "new_sid"), (paths, "require_pane"), (paths, "run"),
                       (paths, "herdr_json"), (paths, "delete_session"), (registry, "registry_update"),
                       (spawn, "ensure_watcher"), (paths, "TMP"), (paths, "LEGACY"), (paths, "self_ws"))
    s_tmp = paths.TMP / "selftest-spawn-p19-tmp"
    sstate: dict = {}

    def s_sid():
        sstate["sid"].append(1)
        return "stub-sid"

    _s_fake_run = _fake_run(
        lambda: sstate["run"],
        rc=lambda cmd: 1 if cmd[:3] == ["herdr", "pane", "close"] and sstate.get("close_fail") else 0,
        stdout=lambda cmd: (
            '{"result": {"agent": {"name": "x"}}}' if cmd[:3] == ["herdr", "agent", "start"] and sstate.get("agent_ok", True)
            else "Error: Failed to load extension /home/u/.pi/agent/extensions/ordo-profile.ts\nHint: remove it\n" if cmd[:3] == ["herdr", "pane", "read"]
            else "{}"))

    def s_run(cmd, timeout=60, cwd=None):
        if cmd[:3] == ["herdr", "agent", "start"]:
            sstate["pending_at_start"].append(paths.pending_pane_file("w9:pNew").exists())
            if sstate.get("start_exit"):
                sstate["run"].append(list(cmd))
                raise SystemExit(3)
            if sstate.get("start_timeout"):
                sstate["run"].append(list(cmd))
                raise subprocess.TimeoutExpired(cmd, timeout)
        return _s_fake_run(cmd, timeout=timeout, cwd=cwd)

    def s_herdr(*a, **_k):
        sstate["herdr"].append(a)
        if a[:2] == ("pane", "split"):
            return {"result": {"pane": {"pane_id": "w9:pNew"}}}
        return {"result": {"move_result": {"pane_id": "w9:pNew"}}}

    def s_registry_fail(_mutate):
        sstate["registry_calls"] += 1
        raise paths.OrqError("registry unwritable: stubbed")

    def s_registry_ok(mutate):
        sstate["registry_calls"] += 1
        data: dict = sstate.get("registry_seed") or {}
        mutate(data)
        sstate["registry_data"] = data

    def s_setup(ok):
        shutil.rmtree(s_tmp, ignore_errors=True)
        s_tmp.mkdir(parents=True, exist_ok=True)
        sstate.clear()
        sstate.update(run=[], herdr=[], deleted=[], watched=[], sid=[], agent_ok=True, start_timeout=False,
                      start_exit=False, close_fail=False, pending_at_start=[], registry_calls=0, registry_data=None)
        registry.registry_update = s_registry_ok if ok else s_registry_fail

    try:
        _set([(paths, "caller_role", lambda: None), (paths, "caller_name", lambda: None),
              (paths, "agent_rows", lambda *a, **k: []), (spawn, "role_model", lambda role: "stub/model-x"),
              (spawn, "new_sid", s_sid),
              (paths, "require_pane", lambda: "w9:pOwn"), (paths, "run", s_run),
              (paths, "herdr_json", s_herdr),
              (paths, "delete_session", lambda session: sstate["deleted"].append(session) or True),
              (spawn, "ensure_watcher", lambda pane: sstate["watched"].append(pane) or "watcher stub"),
              (paths, "self_ws", lambda: "ws-spawn"),
              (paths, "TMP", s_tmp), (paths, "LEGACY", s_tmp)])

        s_setup(ok=False)
        rc_fail, out_text, err_text = _capboth(lambda: cli.main(["spawn", "worker", "ordofix"]))
        closed = [c for c in sstate["run"] if c[:3] == ["herdr", "pane", "close"]]
        allow_left = paths.read_allow("w9:pOwn")
        check("registry-write failure -> cleanup + exit1, no spawned-on-failure print",
              rc_fail == 1 and "spawned" not in out_text
              and "spawned" not in err_text
              and "registry unwritable: stubbed" in err_text
              and closed == [["herdr", "pane", "close", "w9:pNew"]]
              and [d.get("id") for d in sstate["deleted"]] == ["stub-sid"]
              and allow_left == ["w9:pOwn"] and paths.legacy_allow("w9:pOwn") == []
              and sstate["watched"] == []
              and sstate["registry_calls"] == 1,
              f"rc={rc_fail} out={out_text!r} err={err_text.strip()!r} "
              f"closed={closed} deleted={sstate['deleted']} allow={allow_left}")

        s_setup(ok=True)
        paths.list_file("w9:pSibling").write_text("w9:pStay\n")
        rc_spawn_ok, out_text = _capout(lambda: cli.main(["spawn", "worker", "ordofix"]))
        reg = (sstate["registry_data"] or {}).get("ordofix", {})
        check("spawn success control: registry-ok prints spawned, watcher ensured, pane allowed",
              rc_spawn_ok == 0 and "spawned worker-ordofix pane=w9:pNew" in out_text
              and sstate["watched"] == ["w9:pOwn"]
              and paths.read_allow("w9:pOwn") == ["w9:pOwn", "w9:pNew"]
              and paths.legacy_allow("w9:pOwn") == ["w9:pNew"]
              and (paths.read_tree_map("w9:pOwn") or {}).get("workspace") == "ws-spawn"
              and paths.read_allow("w9:pSibling") == ["w9:pStay"]
              and reg.get("stage") == "working"
              and reg.get("agents", {}).get("worker-ordofix", {}).get("role") == "worker"
              and reg.get("agents", {}).get("worker-ordofix", {}).get("sid") == "stub-sid"
              and reg.get("agents", {}).get("worker-ordofix", {}).get("prompted_sid", "missing") is None
              and "parent" in reg.get("agents", {}).get("worker-ordofix", {})
              and reg.get("agents", {}).get("worker-ordofix", {}).get("parent") is None,
              f"rc={rc_spawn_ok} out={out_text.strip()!r} reg={reg}")
        _start_cmds = [c for c in sstate["run"] if c[:3] == ["herdr", "agent", "start"]]
        check("cleanstart: fresh spawn generates sid once, pi argv with no initial message",
              sstate.get("sid") == [1]
              and len(_start_cmds) == 1
              and _start_cmds[0][_start_cmds[0].index("--kind") + 1] == "pi"
              and [_start_cmds[0][i + 1] for i, tok in enumerate(_start_cmds[0]) if tok == "-e"] == [str(p) for p in paths.shipped_extensions()]
              and _start_cmds[0][_start_cmds[0].index("--profile") + 1] == "worker"
              and _start_cmds[0][_start_cmds[0].index("--session-id") + 1] == "stub-sid"
              and "--model" not in _start_cmds[0] and "--thinking" not in _start_cmds[0]
              and "--tools" not in _start_cmds[0] and "--exclude-tools" not in _start_cmds[0]
              and "--append-system-prompt" not in _start_cmds[0]
              and not any("opencode" in tok or tok == "serve" for c in sstate["run"] for tok in c),
              f"sid={sstate.get('sid')} start={_start_cmds}")

        _caller_calls: list[int] = []
        paths.caller_name = lambda: _caller_calls.append(1) or "foreman-ordofix"
        try:
            s_setup(ok=True)
            rc_parent, _out_parent = _capout(lambda: cli.main(["spawn", "worker", "ordofix"]))
        finally:
            paths.caller_name = lambda: None
        _parent_entry = ((sstate["registry_data"] or {}).get("ordofix", {})
                         .get("agents", {}).get("worker-ordofix", {}))
        check("spawn parent: named caller stored, resolved once, other fields intact",
              rc_parent == 0 and _parent_entry.get("parent") == "foreman-ordofix"
              and _parent_entry.get("role") == "worker"
              and _parent_entry.get("sid") == "stub-sid"
              and _parent_entry.get("prompted_sid", "missing") is None
              and len(_caller_calls) == 1,
              f"rc={rc_parent} calls={len(_caller_calls)} entry={_parent_entry}")

        s_setup(ok=True)
        sstate["registry_seed"] = {
            "extload": {"task": "base", "stage": "working", "agents": {}},
            "extload-2": {"task": "part", "stage": "planning", "agents": {}},
        }
        rc_full, _out_full = _capout(lambda: cli.main(["spawn", "worker", "extload-2"]))
        _full_data = sstate["registry_data"] or {}
        _full_agents = _full_data.get("extload-2", {}).get("agents", {})
        check("spawn fullslug: seeded full-slug record wins, stage working, family untouched",
              rc_full == 0
              and _full_agents.get("worker-extload-2", {}).get("role") == "worker"
              and _full_agents.get("worker-extload-2", {}).get("sid") == "stub-sid"
              and _full_data.get("extload-2", {}).get("stage") == "working"
              and "worker-extload-2" not in _full_data.get("extload", {}).get("agents", {}),
              f"rc={rc_full} data={_full_data}")

        s_setup(ok=True)
        sstate["registry_seed"] = {"basefix": {"task": "base", "stage": "working", "agents": {}}}
        rc_fam, _out_fam = _capout(lambda: cli.main(["spawn", "worker", "basefix-2"]))
        _fam_data = sstate["registry_data"] or {}
        check("spawn slice: absent full-slug record falls back to family record",
              rc_fam == 0 and "basefix-2" not in _fam_data
              and "worker-basefix-2" in _fam_data.get("basefix", {}).get("agents", {})
              and _fam_data.get("basefix", {}).get("stage") == "working",
              f"rc={rc_fam} data={_fam_data}")

        # D6: timing logs on the spawn success path (paths.log capture).
        _timing_log: list[str] = []
        _real_timing_log = paths.log
        paths.log = lambda line, pane=None: _timing_log.append(line)
        try:
            s_setup(ok=True)
            rc_timing, out_timing = _capout(lambda: cli.main(["spawn", "worker", "ordofix"]))
        finally:
            paths.log = _real_timing_log
        _timing_lines = [line for line in _timing_log if line.startswith("spawn timing ")]
        check("spawn timing (D6): sid/split-move/start lines logged on success",
              rc_timing == 0 and "spawned worker-ordofix" in out_timing
              and [line.split()[2] for line in _timing_lines] == ["sid", "split-move", "start"]
              and all(line.split(": ", 1)[-1].endswith("s") for line in _timing_lines),
              f"rc={rc_timing} timing={_timing_lines}")

        s_setup(ok=True)
        sstate["agent_ok"] = False
        paths.list_file("w9:pOwn").write_text("w9:pNew\n")
        rc_attach, out_text, err_text = _capboth(lambda: cli.main(["spawn", "worker", "ordofix"]))
        closed_attach = [c for c in sstate["run"] if c[:3] == ["herdr", "pane", "close"]]
        attach_starts = [c for c in sstate["run"] if c[:3] == ["herdr", "agent", "start"]]
        attach_reads = [c for c in sstate["run"] if c[:3] == ["herdr", "pane", "read"]]
        check("cleanstart: attach failure deletes sid, closes pane, prunes allow",
              rc_attach == 1 and "start failed" in err_text
              and "Error: Failed to load extension" in err_text
              and len(attach_starts) == 1
              and len(attach_reads) == 1
              and attach_reads[0][-2:] == ["--lines", "40"]
              and closed_attach == [["herdr", "pane", "close", "w9:pNew"]]
              and [d.get("id") for d in sstate["deleted"]] == ["stub-sid"]
              and paths.read_allow("w9:pOwn") == []
              and sstate.get("sid") == [1],
              f"rc={rc_attach} err={err_text.strip()!r} starts={len(attach_starts)} reads={attach_reads} closed={closed_attach} deleted={sstate['deleted']} sid={sstate.get('sid')}")

        s_setup(ok=True)
        sstate["start_timeout"] = True
        paths.list_file("w9:pOwn").write_text("w9:pNew\n")
        rc_timeout, out_text, err_text = _capboth(lambda: cli.main(["spawn", "worker", "ordofix"]))
        closed_timeout = [c for c in sstate["run"] if c[:3] == ["herdr", "pane", "close"]]
        timeout_starts = [c for c in sstate["run"] if c[:3] == ["herdr", "agent", "start"]]
        timeout_reads = [c for c in sstate["run"] if c[:3] == ["herdr", "pane", "read"]]
        check("cleanstart: start timeout exits 1 with pane detail, one attempt, cleanup",
              rc_timeout == 1 and "start failed" in err_text
              and "Error: Failed to load extension" in err_text
              and len(timeout_starts) == 1
              and len(timeout_reads) == 1
              and timeout_reads[0][-2:] == ["--lines", "40"]
              and closed_timeout == [["herdr", "pane", "close", "w9:pNew"]]
              and [d.get("id") for d in sstate["deleted"]] == ["stub-sid"]
              and paths.read_allow("w9:pOwn") == []
              and sstate.get("sid") == [1],
              f"rc={rc_timeout} err={err_text.strip()!r} starts={len(timeout_starts)} reads={timeout_reads} closed={closed_timeout} deleted={sstate['deleted']} sid={sstate.get('sid')}")

        # Pending-pane record: written after the final pane id and before the
        # agent start; cleared once the spawn owns or closes the pane.
        check("spawn pending pane: cleared after start-timeout cleanup (close rc0)",
              rc_timeout == 1 and sstate["pending_at_start"] == [True]
              and not paths.pending_pane_file("w9:pNew").exists(),
              f"at_start={sstate['pending_at_start']} pending={paths.pending_pane_file('w9:pNew').exists()}")

        s_setup(ok=True)
        rc_ps, _out_ps = _capout(lambda: cli.main(["spawn", "worker", "ordofix"]))
        check("spawn pending pane: present during agent start, cleared after success",
              rc_ps == 0 and sstate["pending_at_start"] == [True]
              and not paths.pending_pane_file("w9:pNew").exists(),
              f"rc={rc_ps} at_start={sstate['pending_at_start']} pending={paths.pending_pane_file('w9:pNew').exists()}")

        s_setup(ok=True)
        sstate["agent_ok"] = False
        rc_pf, _out_pf, _err_pf = _capboth(lambda: cli.main(["spawn", "worker", "ordofix"]))
        check("spawn pending pane: cleared after failed start whose cleanup close is rc0",
              rc_pf == 1 and sstate["pending_at_start"] == [True]
              and not paths.pending_pane_file("w9:pNew").exists(),
              f"rc={rc_pf} at_start={sstate['pending_at_start']} pending={paths.pending_pane_file('w9:pNew').exists()}")

        s_setup(ok=True)
        sstate["agent_ok"] = False
        sstate["close_fail"] = True
        rc_pk, _out_pk, _err_pk = _capboth(lambda: cli.main(["spawn", "worker", "ordofix"]))
        check("spawn pending pane: kept when the cleanup close fails (a later prune retries)",
              rc_pk == 1 and paths.pending_pane_file("w9:pNew").exists(),
              f"rc={rc_pk} pending={paths.pending_pane_file('w9:pNew').exists()}")

        s_setup(ok=True)
        sstate["start_exit"] = True
        _exit_raised = False
        try:
            _capout(lambda: cli.main(["spawn", "worker", "ordofix"]))
        except SystemExit:
            _exit_raised = True
        check("spawn pending pane: BaseException on agent start bypasses cleanup, file kept",
              _exit_raised and sstate["pending_at_start"] == [True]
              and paths.pending_pane_file("w9:pNew").exists(),
              f"raised={_exit_raised} at_start={sstate['pending_at_start']} pending={paths.pending_pane_file('w9:pNew').exists()}")

        s_setup(ok=True)
        paths.agent_rows = lambda *a, **k: [{"name": "worker-ordofix"}]
        rc_exists, out_text = _capout(lambda: cli.main(["spawn", "worker", "ordofix"]))
        check("cleanstart: exists path returns 0 with zero sid/run calls",
              rc_exists == 0 and "exists: worker-ordofix" in out_text
              and sstate.get("sid") == [] and sstate["run"] == [],
              f"rc={rc_exists} out={out_text.strip()!r} sid={sstate.get('sid')} run={sstate['run']}")

        spawn_src = Path(spawn.__file__).read_text()
        check("cleanstart: spawn.py source has no ack literal and no serve mint",
              "Acknowledge and wait" not in spawn_src and '"--kind", "pi"' in spawn_src
              and "serve" not in spawn_src and "create_session" not in spawn_src
              and "--append-system-prompt" not in spawn_src and "--tools" not in spawn_src)
    finally:
        _uncap(spawn9_real)
        shutil.rmtree(s_tmp, ignore_errors=True)

    # 26b. pi-unit: model parse, argv builder, prompt strip, session scan,
    #      tier-1 mapping, tier-2 seq, delete_session, isolation guard.
    def _argv_val(cmd, flag):
        return cmd[cmd.index(flag) + 1] if flag in cmd else None

    def _argv_all(cmd, flag):
        return [cmd[i + 1] for i, tok in enumerate(cmd) if tok == flag and i + 1 < len(cmd)]

    _pi_bad = []
    for _bad_model in ("badmodel", "prov/mod#", "prov/mod:", "prov/mod:bogus", "/modx", "prov/", "", "prov/mod:max:extra"):
        try:
            spawn.parse_model(_bad_model)
            _pi_bad.append(_bad_model)
        except paths.OrqError:
            pass
    check("pi-unit: parse_model colon/legacy/plain levels; malformed refused",
          spawn.parse_model("prov/modx") == ("prov/modx", "medium")
          and spawn.parse_model("prov/modx:high") == ("prov/modx", "high")
          and spawn.parse_model("prov/modx#max") == ("prov/modx", "max")
          and spawn.parse_model("opencode-go/muse-ember-1.1-free#max") == ("opencode-go/muse-ember-1.1-free", "max")
          and _pi_bad == [],
          f"bad_accepted={_pi_bad}")

    # M1: accept-list / shape (spawn parser)
    _pm_dir = Path(tempfile.mkdtemp(prefix="orq-selftest-models-", dir=paths.TMP))
    (_pm_dir / "worker.md").write_text("---\nmodels: prov/one:low, prov/two:max\n---\n")
    (_pm_dir / "bad.md").write_text("---\nmodels: prov/one, prov/two:\n---\n")
    (_pm_dir / "empty.md").write_text("---\nmodels:\n---\n")
    _pm_saved = _set([(paths, "AGENTS", _pm_dir)])
    try:
        _pm_list_ok = spawn.role_models("worker") == ["prov/one:low", "prov/two:max"]
        _pm_bad_refused = False
        try:
            for _pm_e in spawn.role_models("bad"):
                spawn.parse_model(_pm_e)
        except paths.OrqError:
            _pm_bad_refused = True
        _pm_empty_refused = False
        try:
            spawn.role_models("empty")
        except paths.OrqError:
            _pm_empty_refused = True
        check("models list (new): ordered list accepted; empty/malformed entries refused",
              _pm_list_ok and _pm_bad_refused and _pm_empty_refused,
              f"list={_pm_list_ok} bad={_pm_bad_refused} empty={_pm_empty_refused}")
    finally:
        _uncap(_pm_saved)
        shutil.rmtree(_pm_dir, ignore_errors=True)

    # M2: spawn preflight fallback order and no-known-entry notice
    _pm_rows = {"rows": ["opencode-go subq-savant-1.4-free 4.2M"]}

    def _pm_run(cmd, timeout=60, cwd=None):
        if cmd[:2] == ["pi", "--list-models"]:
            return subprocess.CompletedProcess(cmd, 0, "provider model context\n" + "\n".join(_pm_rows["rows"]) + "\n", "")
        raise AssertionError(f"unexpected run {cmd}")

    _pm_run_saved = _set([(paths, "run", _pm_run)])
    try:
        _pm_second = spawn.role_model("worker")
        _pm_rows["rows"] = ["opencode-go deepseek-v4.1-flash 1.0M", "opencode-go subq-savant-1.4-free 4.2M"]
        _pm_first = spawn.role_model("worker")
        check("spawn preflight models (new): first pi-known list entry wins; earlier unknown skipped",
              _pm_first == "opencode-go/deepseek-v4.1-flash"
              and _pm_second == "opencode-go/subq-savant-1.4-free:max",
              f"first={_pm_first!r} second={_pm_second!r}")
        _pm_rows["rows"] = ["opencode-go other-model 1M"]
        _pm_all_err = None
        try:
            spawn.role_model("worker")
        except paths.OrqError as error:
            _pm_all_err = str(error)
        check("spawn preflight models (new): none known -> OrqError names the full list",
              _pm_all_err is not None
              and "opencode-go/deepseek-v4.1-flash" in _pm_all_err
              and "opencode-go/subq-savant-1.4-free:max" in _pm_all_err,
              f"err={_pm_all_err!r}")
    finally:
        _uncap(_pm_run_saved)

    _argv_w = spawn.pi_argv("worker", "worker-piunit", "w9:pPi", "prov/modx:high", "sid-piunit")
    _argv_f = spawn.pi_argv("foreman", "foreman-piunit", "w9:pPi", "prov/modx", "sid-piunit")
    _argv_n = spawn.pi_argv("worker", "worker-piunit", "w9:pPi", None, "sid-piunit")
    check("pi-unit: pi argv profile extension, split model+thinking on override, no message",
          _argv_w[:3] == ["herdr", "agent", "start"]
          and _argv_val(_argv_w, "--kind") == "pi"
          and _argv_val(_argv_w, "--pane") == "w9:pPi"
          and _argv_val(_argv_w, "--model") == "prov/modx"
          and _argv_val(_argv_w, "--thinking") == "high"
          and _argv_val(_argv_w, "--name") == "worker-piunit"
          and _argv_val(_argv_w, "--session-id") == "sid-piunit"
          and _argv_val(_argv_w, "--session-dir") == str(paths.TMP / "pi-sessions")
          and _argv_val(_argv_w, "--skill") == str(paths.SKILL / "SKILL.md")
          and _argv_val(_argv_w, "-e") == str(paths.shipped_extensions()[0])
          and _argv_all(_argv_w, "-e") == [str(p) for p in paths.shipped_extensions()]
          and _argv_all(_argv_f, "-e") == [str(p) for p in paths.shipped_extensions()]
          and _argv_val(_argv_w, "--profile") == "worker"
          and "--profile-keep-model" in _argv_w
          and "--append-system-prompt" not in _argv_w and "--tools" not in _argv_w
          and "--exclude-tools" not in _argv_w
          and _argv_val(_argv_f, "--profile") == "foreman"
          and _argv_val(_argv_f, "--thinking") == "medium"
          and "--profile-keep-model" in _argv_f
          and _argv_val(_argv_n, "--profile") == "worker"
          and "--model" not in _argv_n and "--thinking" not in _argv_n
          and "--profile-keep-model" not in _argv_n
          and "--append-system-prompt" not in _argv_n and "--tools" not in _argv_n
          and "--exclude-tools" not in _argv_n,
          f"worker={_argv_w} foreman={_argv_f} plain={_argv_n}")

    _role_parsed = {r: [spawn.parse_model(e) for e in spawn.role_models(r)] for r in (*paths.ROLES, "angel")}
    check("pi-unit: real role pins parse (R2 per-role id+thinking)",
          all(entries and all(ref.partition("/")[0] and ref.partition("/")[2]
              and lvl in spawn.THINKING_LEVELS for ref, lvl in entries)
              for entries in _role_parsed.values()),
          f"parsed={_role_parsed}")

    _sess_dir = paths.pi_sessions_dir()
    _sess_dir.mkdir(parents=True, exist_ok=True)
    _sid1, _sid2 = "a" * 32, "b" * 32
    _sess1 = _sess_dir / f"2026-01-01_{_sid1}.jsonl"
    _sess1.write_text(json.dumps({"id": _sid1, "cwd": "/tmp/piunit-cwd", "name": "worker-piunit",
                                  "timestamp": "2026-01-01T00:00:00Z"}) + "\n{}\n")
    _sess2 = _sess_dir / "other.jsonl"
    _sess2.write_text(json.dumps({"id": _sid2, "cwd": "/tmp/piunit-cwd2"}) + "\n")
    _sess2_size0 = _sess2.stat().st_size
    (_sess_dir / "junk.txt").write_text("no sid here\n")
    _listed = {s["id"]: s for s in prune.list_sessions(_sess_dir)}
    check("pi-unit: list_sessions scans pi-sessions (id/dir/title), unparseable skipped",
          set(_listed) == {_sid1, _sid2}
          and _listed[_sid1].get("directory") == "/tmp/piunit-cwd"
          and _listed[_sid1].get("title") == "worker-piunit"
          and _listed[_sid2].get("directory") == "/tmp/piunit-cwd2"
          and _listed[_sid1].get("created", 0) > 0,
          f"listed={sorted(_listed)}")

    _seqw, _seqbox = fake_watcher("piunit", None, {"w9:pSeq": _pane("worker-piunit", "working")})
    _seq_sids = {"worker-piunit": _sid2, "worker-missing": "f" * 32}

    def _seq_herdr(*a, **k):
        _nm = a[2] if len(a) > 2 else ""
        _v = _seq_sids.get(_nm)
        agent = {"name": _nm, "agent_session": {"value": _v}} if _v else {"name": _nm}
        return {"result": {"agent": agent}}

    _seq_saved = _set([(paths, "herdr_json", _seq_herdr)])
    try:
        _seq0 = _seqw._state_seq("worker-piunit")
        with _sess2.open("a") as _fh:
            _fh.write("x" * 10)
        _seq1 = _seqw._state_seq("worker-piunit")
        _seq_missing = _seqw._state_seq("worker-missing")
        _seq_unknown = _seqw._state_seq("worker-nope")
    finally:
        _uncap(_seq_saved)
    check("pi-unit: tier-2 seq = pi session file size for sid (0 absent, None unknown sid)",
          _seq0 == _sess2_size0 and _seq1 == _sess2_size0 + 10
          and _seq_missing == 0 and _seq_unknown is None,
          f"seq0={_seq0} seq1={_seq1} missing={_seq_missing} unknown={_seq_unknown}")

    def _seq_herdr2(*a, **k):
        _nm = a[2] if len(a) > 2 else ""
        agent = {"name": _nm}
        if _nm in _seq_sids:
            agent["agent_session"] = {"value": _seq_sids[_nm]}
        if _nm == "worker-strseq":
            agent["agent_session"] = {"value": _sid2}
            agent["state_change_seq"] = "9999"
        elif _nm == "worker-boolseq":
            agent["agent_session"] = {"value": _sid2}
            agent["state_change_seq"] = True
        elif _nm == "worker-piunit":
            agent["state_change_seq"] = 1763
        elif _nm == "worker-nope":
            agent["state_change_seq"] = 1762
        return {"result": {"agent": agent}}

    _seq2_saved = _set([(paths, "herdr_json", _seq_herdr2)])
    try:
        _hseq = _seqw._state_seq("worker-piunit")
        _hseq_nosid = _seqw._state_seq("worker-nope")
        _hseq_str = _seqw._state_seq("worker-strseq")
        _hseq_bool = _seqw._state_seq("worker-boolseq")
    finally:
        _uncap(_seq2_saved)
    check("pi-unit: tier-2 seq prefers herdr state_change_seq int, falls back to file size",
          _hseq == 1763 and _hseq_nosid == 1762
          and _hseq_str == _sess2_size0 + 10 and _hseq_bool == _sess2_size0 + 10,
          f"hseq={_hseq} nosid={_hseq_nosid} str={_hseq_str} bool={_hseq_bool}")

    _tierw, _tierbox = fake_watcher("pitier", None, {"w9:pT1": _pane("worker-t1", "working"),
                                                     "w9:pT2": _pane("worker-t2", "idle")})
    _tier_rows = [{"pane_id": "w9:pT1", "name": "worker-t1", "agent_status": "starting",
                   "workspace_id": "", "terminal_title": ""},
                  {"pane_id": "w9:pT2", "name": "worker-t2", "agent_status": "working",
                   "workspace_id": "", "terminal_title": ""}]
    _tier_saved = _set([(paths, "snapshot_agents", lambda: list(_tier_rows))])
    try:
        _tierw._refresh()
    finally:
        _uncap(_tier_saved)
    check("pi-unit: tier-1 verbatim {working,idle,done,blocked}, other backend -> unknown",
          _tierw.panes["w9:pT1"]["status"] == "unknown"
          and _tierw.panes["w9:pT2"]["status"] == "working"
          and paths.tier1_status("done") == "done" and paths.tier1_status("blocked") == "blocked"
          and paths.tier1_status(None) == "unknown",
          f"panes={ {k: v.get('status') for k, v in _tierw.panes.items()} }")

    _ingw, _ingbox = fake_watcher("piingest", None,
                                  {"w9:pIng": _pane("worker-ingest", "working")},
                                  allow=["w9:pIng"], refresh="none", deliver="keep")
    _ingw.panes = {"w9:pIng": _pane("worker-ingest", "working")}
    _ing_logs: list[str] = []
    _ing_saved = _set([(paths, "log", lambda line, pane=None: _ing_logs.append(line))])
    try:
        _ingw.ingest("w9:pIng", "starting", from_snapshot=True)
    finally:
        _uncap(_ing_saved)
    check("pi-unit: ingest maps non-tier1 'starting' to unknown + log",
          _ingw.panes["w9:pIng"]["status"] == "unknown"
          and sum(1 for _l in _ing_logs if "starting" in _l and "-> unknown" in _l) == 1,
          f"status={_ingw.panes['w9:pIng'].get('status')} logs={_ing_logs}")

    _unkw, _unkbox = fake_watcher("piunknown", {"foreman-unk": 10}, {},
                                  pane_id="w9:pOwnU", allow=["w9:pOwnU"],
                                  proof_wait_s=0.3, refresh="none", deliver="keep",
                                  coalesce=None, hold_max=None)
    _unkw.panes = {"w9:pOwnU": _pane("foreman-unk", "unknown")}
    _unk_prompts: list = []
    _unk_real_run = paths.run
    paths.run = _fake_run(_unk_prompts, stdout='{"result": {"agent": {"pane_id": "w9:pOwnU"}}}')
    try:
        _unk_result = _unkw._deliver("wake unknown")
        check("pi-unit: delivery defers (busy, no prompt) when own status is unknown",
              _unk_result == "busy" and _unk_prompts == [],
              f"result={_unk_result} prompts={_unk_prompts}")
        _unkw.panes["w9:pOwnU"]["status"] = "idle"
        _unk_calls = {"n": 0}

        def _unk_refresh():
            _unk_calls["n"] += 1
            if _unk_calls["n"] > 1:
                _unkw.panes["w9:pOwnU"]["status"] = "unknown"

        _unkw.refresh = _unk_refresh
        _unk_before = len(_unk_prompts)
        _unk_turn = _unkw._deliver("wake goes unknown")
        check("pi-unit: turn_observed False when status goes unknown",
              _unk_turn == "failed" and len(_unk_prompts) == _unk_before + 1 and _unk_calls["n"] > 1,
              f"result={_unk_turn} prompts={len(_unk_prompts) - _unk_before} refreshes={_unk_calls['n']}")
    finally:
        paths.run = _unk_real_run

    _sid3 = "c" * 32
    _sess3 = _sess_dir / f"2026-01-02_{_sid3}.jsonl"
    _sess3.write_text(json.dumps({"id": _sid3, "cwd": "/tmp/piunit-cwd3"}) + "\nretire worker-fake99 (prompt example)\n")
    _listed3 = {s["id"]: s for s in prune.list_sessions(_sess_dir)}
    _regmap_saved = _set([(registry, "load_registry",
                           lambda: {"piunit": {"agents": {"worker-regmap": {"sid": _sid3}}}})])
    try:
        _listed3_reg = {s["id"]: s for s in prune.list_sessions(_sess_dir)}
    finally:
        _uncap(_regmap_saved)
    _title_plain = _listed3.get(_sid3, {}).get("title")
    _title_reg = _listed3_reg.get(_sid3, {}).get("title")
    _sess3.unlink(missing_ok=True)
    check("pi-unit: prune title header/registry only, body token ignored",
          _title_plain == "" and _title_reg == "worker-regmap",
          f"plain={_title_plain!r} reg={_title_reg!r}")

    check("pi-unit: sid match exact token only, malformed/short -> no match",
          paths.pi_session_file("a" * 8) is None
          and paths.pi_session_file(_sid1 + "x") is None
          and paths.delete_session({"id": "a" * 8}) is False and _sess1.exists()
          and paths.delete_session({"id": ""}) is False,
          f"short={paths.pi_session_file('a' * 8)} sess1={_sess1.exists()}")

    check("pi-unit: delete_session unlinks by filename/first-line, missing = success",
          paths.delete_session({"id": _sid1}) and not _sess1.exists()
          and paths.delete_session({"id": "f" * 32}) is True
          and paths.delete_session({"id": _sid2}) and not _sess2.exists()
          and paths.delete_session({"id": _sid2}) is True,
          f"sess1={_sess1.exists()} sess2={_sess2.exists()}")

    _iso_scripts = Path(__file__).resolve().parent.parent
    _iso_code = "from orq_impl import paths; print(paths.TMP)"
    _default_base = str(Path.home() / ".local/state/ordo")
    _live_dir = Path.home() / ".local" / "state" / "angel"
    _live_env = dict(os.environ, ORDO_PI_TMP=str(_live_dir))
    _live_proc = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                                env=_live_env, capture_output=True, text=True)
    _clean_env = dict(os.environ)
    for _k in ("ORDO_PI_TMP", "ORQ_TMP", "HERDR_WORKSPACE_ID", "HERDR_PANE_ID"):
        _clean_env.pop(_k, None)
    _leak_env = dict(_clean_env, ORQ_TMP=str(_live_dir))
    _leak_proc = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                                env=_leak_env, capture_output=True, text=True)
    check("pi-unit: ORDO_PI_TMP=live refused at import; ORQ_TMP ignored; unscoped default",
          _live_proc.returncode != 0 and "refusing ORDO_PI_TMP" in (_live_proc.stderr + _live_proc.stdout)
          and _leak_proc.returncode == 0
          and _leak_proc.stdout.strip() == _default_base + "/trees/unscoped",
          f"live_rc={_live_proc.returncode} leak={_leak_proc.stdout.strip()!r} leak_rc={_leak_proc.returncode}")

    _ws_env = dict(_clean_env, HERDR_WORKSPACE_ID="w6")
    _ws_proc = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                              env=_ws_env, capture_output=True, text=True)
    _pane_env = dict(_clean_env, HERDR_PANE_ID="w7:pK1")
    _pane_proc = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                                env=_pane_env, capture_output=True, text=True)
    check("pi-unit: per-tree state root derives workspace, pane-prefix fallback, distinct trees",
          _ws_proc.returncode == 0
          and _ws_proc.stdout.strip() == _default_base + "/trees/w6"
          and _pane_proc.returncode == 0
          and _pane_proc.stdout.strip() == _default_base + "/trees/w7",
          f"ws={_ws_proc.stdout.strip()!r} pane={_pane_proc.stdout.strip()!r}")

    _desc_env = dict(_clean_env, ORDO_PI_TMP=str(_live_dir / "out"))
    _desc_proc = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                                env=_desc_env, capture_output=True, text=True)
    _rel_env = dict(_clean_env, ORDO_PI_TMP="relative-tmp/pi")
    _rel_proc = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                               env=_rel_env, capture_output=True, text=True)
    _unset_proc = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                                 env=_clean_env, capture_output=True, text=True)
    check("pi-unit: ORDO_PI_TMP descendant/relative refused; unset isolated default",
          _desc_proc.returncode != 0 and "refusing ORDO_PI_TMP" in (_desc_proc.stderr + _desc_proc.stdout)
          and _rel_proc.returncode != 0 and "refusing ORDO_PI_TMP" in (_rel_proc.stderr + _rel_proc.stdout)
          and _unset_proc.returncode == 0
          and _unset_proc.stdout.strip() == _default_base + "/trees/unscoped",
          f"desc_rc={_desc_proc.returncode} rel_rc={_rel_proc.returncode} unset={_unset_proc.stdout.strip()!r}")

    _ordo_proc = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                                env=dict(_clean_env, ORDO_PI_TMP=str(Path.home() / ".local/state/ordo/trees/w1")),
                                capture_output=True, text=True)
    check("pi-unit: ORDO_PI_TMP inside persistent ordo base refused",
          _ordo_proc.returncode != 0
          and "refusing ORDO_PI_TMP" in (_ordo_proc.stderr + _ordo_proc.stdout),
          f"ordo_rc={_ordo_proc.returncode} err={(_ordo_proc.stderr + _ordo_proc.stdout).strip()!r}")

    _exact_root = Path(tempfile.mkdtemp(prefix="orq-exact-", dir=str(paths.TMP)))
    _exact_w6 = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                               env=dict(_clean_env, ORDO_PI_TMP=str(_exact_root), HERDR_WORKSPACE_ID="w6"),
                               capture_output=True, text=True)
    _exact_w7 = subprocess.run([sys.executable, "-c", _iso_code], cwd=str(_iso_scripts),
                               env=dict(_clean_env, ORDO_PI_TMP=str(_exact_root), HERDR_WORKSPACE_ID="w7"),
                               capture_output=True, text=True)
    check("pi-unit: valid ORDO_PI_TMP is the exact root, wins over workspace key",
          _exact_w6.returncode == 0 and _exact_w6.stdout.strip() == str(_exact_root)
          and _exact_w7.returncode == 0 and _exact_w7.stdout.strip() == str(_exact_root),
          f"w6={_exact_w6.stdout.strip()!r} w7={_exact_w7.stdout.strip()!r}")

    check("pi-unit: tree key sanitizes and falls back (workspace -> pane prefix -> unscoped)",
          paths._tree_key({"HERDR_WORKSPACE_ID": "w9", "HERDR_PANE_ID": "w1:p1"}) == "w9"
          and paths._tree_key({"HERDR_PANE_ID": "w7:pK1"}) == "w7"
          and paths._tree_key({}) == "unscoped"
          and paths._tree_key({"HERDR_WORKSPACE_ID": "../bad ws"}) == "bad_ws",
          f"tree_keys={[paths._tree_key(e) for e in ({'HERDR_WORKSPACE_ID': 'w9'}, {'HERDR_PANE_ID': 'w7:pK1'}, {}, {'HERDR_WORKSPACE_ID': '../bad ws'})]}")

    # Flat legacy root -> per-tree roots split (records, artifacts, sessions, control files).
    _mig = Path(tempfile.mkdtemp(prefix="orq-mig-", dir=str(paths.TMP)))
    for _d in ("briefs", "out", "review", "pi-sessions"):
        (_mig / _d).mkdir(parents=True, exist_ok=True)
    (_mig / "herdr-watch-tree.w6-p1.json").write_text(json.dumps({
        "root": "w6:p1", "workspace": "w6",
        "panes": {"w6:p1": {"name": "", "parent": None, "role": "", "slug": ""},
                  "w6:pK1": {"name": "foreman-alpha", "parent": "w6:p1", "role": "foreman", "slug": "alpha"}}}))
    (_mig / "herdr-watch-tree.w7-p1.json").write_text(json.dumps({
        "root": "w7:p1", "workspace": "w7",
        "panes": {"w7:p1": {"name": "", "parent": None, "role": "", "slug": ""},
                  "w7:p96": {"name": "foreman-beta", "parent": "w7:p1", "role": "foreman", "slug": "beta"}}}))
    _msid_a, _msid_b = "c" * 32, "d" * 32
    (_mig / "tasks.json").write_text(json.dumps({
        "alpha": {"task": "a", "stage": "working", "agents": {
            "foreman-alpha": {"role": "foreman", "pane": "w6:pK1"},
            "worker-alpha-2": {"role": "worker", "sid": _msid_a}}},
        "beta": {"task": "b", "stage": "working", "agents": {
            "foreman-beta": {"role": "foreman", "sid": _msid_b}}}}))
    (_mig / "briefs" / "worker-alpha-2.md").write_text("write out/audit-x.md and report.\n")
    (_mig / "briefs" / "foreman-beta.md").write_text("beta brief\n")
    (_mig / "out" / "foreman-alpha.md").write_text("alpha report\n")
    (_mig / "out" / "foreman-beta.md").write_text("beta report\n")
    (_mig / "out" / "audit-x.md").write_text("alpha unnamed artifact\n")
    (_mig / "review" / "alpha.md").write_text("alpha pack\n")
    (_mig / "review" / "beta.md").write_text("beta pack\n")
    (_mig / "pi-sessions" / f"2026-01-01_{_msid_a}.jsonl").write_text(
        json.dumps({"type": "session", "id": _msid_a, "cwd": "/wt/alpha"}) + "\n"
        + json.dumps({"type": "session_info", "name": "worker-alpha-2"}) + "\n")
    (_mig / "pi-sessions" / f"2026-01-01_{_msid_b}.jsonl").write_text(
        json.dumps({"type": "session", "id": _msid_b, "cwd": "/wt/beta"}) + "\n"
        + json.dumps({"type": "session_info", "name": "foreman-beta"}) + "\n")
    (_mig / "herdr-watch-state.w6-p1.json").write_text("{\"v\": 2}\n")
    (_mig / "herdr-watch.w7-p1.pid").write_text("999999\n")
    (_mig / "wake-inbox.w6-pK1.md").write_text("wake\n")
    (_mig / "herdr-watch.log").write_text("legacy log line\n")
    _mig_res = migrate_state.migrate_legacy(_mig)
    _mig_w6 = _mig / "trees" / "w6"
    _mig_w7 = _mig / "trees" / "w7"
    _w6_recs = json.loads((_mig_w6 / "tasks.json").read_text()) if (_mig_w6 / "tasks.json").exists() else {}
    _w7_recs = json.loads((_mig_w7 / "tasks.json").read_text()) if (_mig_w7 / "tasks.json").exists() else {}
    _mig_flat_left = sorted(p.name for p in _mig.iterdir()
                            if p.name not in ("trees", ".migrate.lock"))
    check("migrate-state: splits flat root into per-tree dirs (records/artifacts/sessions/control)",
          set(_w6_recs) == {"alpha"} and set(_w7_recs) == {"beta"}
          and (_mig_w6 / "out" / "audit-x.md").exists()
          and (_mig_w6 / "out" / "foreman-alpha.md").exists()
          and (_mig_w6 / "briefs" / "worker-alpha-2.md").exists()
          and (_mig_w6 / "review" / "alpha.md").exists()
          and (_mig_w6 / "pi-sessions" / f"2026-01-01_{_msid_a}.jsonl").exists()
          and (_mig_w6 / "herdr-watch-state.w6-p1.json").exists()
          and (_mig_w6 / "wake-inbox.w6-pK1.md").exists()
          and (_mig_w7 / "out" / "foreman-beta.md").exists()
          and (_mig_w7 / "review" / "beta.md").exists()
          and (_mig_w7 / "pi-sessions" / f"2026-01-01_{_msid_b}.jsonl").exists()
          and (_mig_w7 / "herdr-watch.w7-p1.pid").exists()
          and (_mig_w6 / "herdr-watch.log").exists()
          and _mig_flat_left == [],
          f"res={_mig_res} flat_left={_mig_flat_left} w6={_w6_recs.keys()} w7={_w7_recs.keys()}")
    _mig_res2 = migrate_state.migrate_legacy(_mig)
    check("migrate-state: re-run is a no-op on a migrated root",
          not _mig_res2.get("trees") and (_mig_w6 / "tasks.json").exists(),
          f"res2={_mig_res2}")

    # Flat legacy root merging into an already-split tree: trees/w7 already has
    # a partial record, artifacts, a reviewer session and its own watcher log.
    _mig2 = Path(tempfile.mkdtemp(prefix="orq-mig-split-", dir=str(paths.TMP)))
    for _d in ("briefs", "out", "pi-sessions"):
        (_mig2 / _d).mkdir(parents=True, exist_ok=True)
    _tree_w7 = _mig2 / "trees" / "w7"
    for _d in ("briefs", "out", "review", "pi-sessions"):
        (_tree_w7 / _d).mkdir(parents=True, exist_ok=True)
    _rev_sid, _foreman_sid = "e" * 32, "f" * 32
    (_mig2 / "herdr-watch-tree.w7-p1.json").write_text(json.dumps({
        "root": "w7:p1", "workspace": "w7",
        "panes": {"w7:p1": {"name": "", "parent": None, "role": "", "slug": ""}}}))
    (_tree_w7 / "tasks.json").write_text(json.dumps({
        "treecount": {"task": "", "stage": "retired", "retired": "2026-02-02T00:00:00Z",
                      "verify": {"exit": 0, "tree": "abc"},
                      "created": "2026-02-02T00:00:00Z", "acceptance_cmd": "pytest -q",
                      "agents": {"reviewer-treecount": {"role": "reviewer", "sid": _rev_sid},
                                 "foreman-treecount": {"role": "foreman", "pane": "w7:p9", "sid": _foreman_sid}}},
        "preonly": {"task": "existing only", "stage": "done"}}))
    (_tree_w7 / "briefs" / "reviewer-treecount.md").write_text("existing reviewer brief\n")
    (_tree_w7 / "out" / "reviewer-treecount.md").write_text("existing reviewer report\n")
    (_tree_w7 / "review" / "reviewer-treecount.md").write_text("existing reviewer pack\n")
    (_tree_w7 / "pi-sessions" / f"2026-01-01_{_rev_sid}.jsonl").write_text(
        json.dumps({"type": "session", "id": _rev_sid, "cwd": "/wt/w7"}) + "\n"
        + json.dumps({"type": "session_info", "name": "reviewer-treecount"}) + "\n")
    (_tree_w7 / "herdr-watch.log").write_text("new watcher line\n")
    (_mig2 / "tasks.json").write_text(json.dumps({
        "treecount": {"task": "count trees", "scope": "w7", "stage": "working",
                      "created": "2026-01-01T00:00:00Z", "outcome": "landed",
                      "agents": {"foreman-treecount": {"role": "foreman", "pane": "w7:p2"},
                                 "worker-treecount": {"role": "worker", "sid": "a" * 32}}},
        "escape": {"task": "escape", "agents": {
            "escape-agent": {"role": "worker", "pane": "../../zzescape:p1"}}}}))
    (_mig2 / "briefs" / "treecount.md").write_text("legacy treecount brief\n")
    (_mig2 / "briefs" / "foreman-treecount.md").write_text("legacy foreman brief\n")
    (_mig2 / "briefs" / "reviewer-treecount.md").write_text("legacy reviewer brief\n")
    (_mig2 / "out" / "treecount.md").write_text("legacy treecount report\n")
    (_mig2 / "out" / "foreman-treecount.md").write_text("legacy foreman report\n")
    (_mig2 / "out" / "zz-mystery.md").write_text("unmatched artifact\n")
    _ghost_session = "2026-01-01_" + "9" * 32 + ".jsonl"
    (_mig2 / "pi-sessions" / _ghost_session).write_text(
        json.dumps({"type": "session", "id": "9" * 32, "cwd": "/wt/nowhere"}) + "\n"
        + json.dumps({"type": "session_info", "name": "ghost-unknown"}) + "\n")
    (_mig2 / "pi-sessions" / f"2026-01-01_{_foreman_sid}.jsonl").write_text(
        json.dumps({"type": "session", "id": _foreman_sid, "cwd": "/wt/treecount"}) + "\n"
        + json.dumps({"type": "session_info", "name": "foreman-treecount"}) + "\n")
    (_mig2 / "herdr-watch.log").write_text("legacy shared log\n")
    _mig2_res = migrate_state.migrate_legacy(_mig2)
    _w7_merged = json.loads((_tree_w7 / "tasks.json").read_text())
    _w7_tc = _w7_merged.get("treecount", {})
    _w7_agents = _w7_tc.get("agents", {})
    _mig2_flat_left = sorted(p.name for p in _mig2.iterdir()
                             if p.name not in ("trees", ".migrate.lock"))
    check("migrate-state: merge into pre-existing tree record (existing non-empty wins, legacy kept when empty, agents union)",
          _w7_tc.get("task") == "count trees" and _w7_tc.get("scope") == "w7"
          and _w7_tc.get("stage") == "retired"
          and _w7_tc.get("retired") == "2026-02-02T00:00:00Z"
          and _w7_tc.get("verify") == {"exit": 0, "tree": "abc"}
          and _w7_tc.get("created") == "2026-02-02T00:00:00Z"
          and _w7_tc.get("outcome") == "landed"
          and _w7_tc.get("acceptance_cmd") == "pytest -q"
          and set(_w7_agents) == {"foreman-treecount", "worker-treecount", "reviewer-treecount"}
          and _w7_agents["reviewer-treecount"].get("sid") == _rev_sid
          and _w7_agents["reviewer-treecount"].get("role") == "reviewer"
          and _w7_agents["foreman-treecount"].get("pane") == "w7:p9"
          and _w7_agents["foreman-treecount"].get("role") == "foreman"
          and _w7_agents["foreman-treecount"].get("sid") == _foreman_sid
          and _w7_agents["worker-treecount"].get("sid") == "a" * 32
          and "preonly" in _w7_merged,
          f"res={_mig2_res} tc={_w7_tc}")
    check("migrate-state: pre-existing tree artifacts/session kept, legacy conflict .dup, watcher log split",
          (_tree_w7 / "briefs" / "reviewer-treecount.md").read_text() == "existing reviewer brief\n"
          and (_tree_w7 / "briefs" / "reviewer-treecount.dup.md").read_text() == "legacy reviewer brief\n"
          and (_tree_w7 / "out" / "reviewer-treecount.md").read_text() == "existing reviewer report\n"
          and (_tree_w7 / "review" / "reviewer-treecount.md").read_text() == "existing reviewer pack\n"
          and (_tree_w7 / "pi-sessions" / f"2026-01-01_{_rev_sid}.jsonl").exists()
          and (_tree_w7 / "herdr-watch.log").read_text() == "new watcher line\n"
          and (_tree_w7 / "herdr-watch.log.legacy").read_text() == "legacy shared log\n"
          and (_tree_w7 / "briefs" / "treecount.md").exists()
          and (_tree_w7 / "out" / "treecount.md").exists()
          and _mig2_flat_left == [],
          f"flat_left={_mig2_flat_left}")
    _mig2_unassigned = _mig2 / "trees" / "unassigned"
    _mig2_un_recs = (json.loads((_mig2_unassigned / "tasks.json").read_text())
                     if (_mig2_unassigned / "tasks.json").exists() else {})
    _mig2_un_files = (sorted(p.name for p in _mig2_unassigned.rglob("*") if p.is_file())
                      if _mig2_unassigned.exists() else [])
    check("migrate-state: pre-existing tree record attributes legacy slug/artifacts/session (trimmed tree map)",
          (_tree_w7 / "briefs" / "foreman-treecount.md").exists()
          and (_tree_w7 / "out" / "foreman-treecount.md").exists()
          and (_tree_w7 / "pi-sessions" / f"2026-01-01_{_foreman_sid}.jsonl").exists()
          and "treecount" not in _mig2_un_recs
          and not any(n.startswith("foreman-treecount") for n in _mig2_un_files),
          f"un_recs={sorted(_mig2_un_recs)} un_files={_mig2_un_files}")
    check("migrate-state: unmatched artifact/session land in unassigned; hostile pane stays under trees",
          (_mig2_unassigned / "out" / "zz-mystery.md").exists()
          and (_mig2_unassigned / "pi-sessions" / _ghost_session).exists()
          and not (_mig2_unassigned / "tasks.json").exists()
          and not (_tree_w7 / "out" / "zz-mystery.md").exists()
          and not (_tree_w7 / "pi-sessions" / _ghost_session).exists()
          and (_mig2 / "trees" / "zzescape" / "tasks.json").exists()
          and not (_mig2.parent / "zzescape").exists()
          and "/" not in migrate_state._pane_ws("../../zzescape:p1")
          and "/" not in migrate_state._pane_slug_ws("../zzescape"),
          f"un_files={_mig2_un_files} zzescape={(_mig2 / 'trees' / 'zzescape').exists()}")

    fresh_deleted: list = []

    def _fresh_boom(*a, **k):
        raise paths.OrqError("attach boom")

    fresh_real = _cap((paths, "refuse_leaf"), (paths, "agent_rows"), (paths, "herdr_json"),
                      (paths, "delete_session"), (spawn, "role_model"), (spawn, "new_sid"))
    try:
        paths.refuse_leaf = lambda *a, **k: None
        paths.agent_rows = lambda *a, **k: [{"name": "worker-ordofix", "pane_id": "w9:pFresh",
                                             "agent_status": "idle", "agent_session": {"value": "old-sid"}, "cwd": None}]
        paths.herdr_json = _fresh_boom
        paths.delete_session = lambda s: fresh_deleted.append(s) or True
        spawn.role_model = lambda role: "prov/modx"
        spawn.new_sid = lambda: "new-sid"
        fresh_err = None
        try:
            lifecycle.cmd_fresh(argparse.Namespace(role="worker", slug="ordofix", keep_old=False))
        except paths.OrqError as error:
            fresh_err = str(error)
        check("cleanstart: fresh attach failure deletes new sid only, old untouched",
              fresh_err == "attach boom" and [d.get("id") for d in fresh_deleted] == ["new-sid"],
              f"err={fresh_err!r} deleted={fresh_deleted}")
        fresh_calls: list = []
        fresh_deleted.clear()
        _fresh_reg: dict = {"ordofix": {"agents": {"worker-ordofix": {"role": "worker", "parent": "planner-ordofix"}}}}

        def _fresh_ok(*a, **k):
            fresh_calls.append(a)
            return {"result": {"agent": {"name": "worker-ordofix"}}}

        _fresh_saved = _set([
            (paths, "herdr_json", _fresh_ok),
            (paths, "require_pane", lambda: "w9:pOwn"),
            (spawn, "ensure_watcher", lambda pane: "watcher stub"),
            (registry, "registry_update", lambda mutate: mutate(_fresh_reg)),
        ])
        try:
            _fresh_rc, _fresh_out = _capout(
                lambda: lifecycle.cmd_fresh(argparse.Namespace(role="worker", slug="ordofix", keep_old=False)))
        finally:
            _uncap(_fresh_saved)
        _fresh_argv = fresh_calls[0] if fresh_calls else ()
        check("cleanstart: fresh reuses pi argv same pane, records new sid, deletes old",
              _fresh_rc == 0 and "reset worker-ordofix -> new session, pane w9:pFresh" in _fresh_out
              and _fresh_argv[:5] == ("agent", "start", "worker-ordofix", "--kind", "pi")
              and _argv_val(list(_fresh_argv), "--pane") == "w9:pFresh"
              and _argv_val(list(_fresh_argv), "--session-id") == "new-sid"
              and _argv_val(list(_fresh_argv), "--profile") == "worker"
              and "--model" not in _fresh_argv and "--thinking" not in _fresh_argv
              and "old session deleted: old-sid" in _fresh_out
              and [d.get("id") for d in fresh_deleted] == ["old-sid"]
              and _fresh_reg["ordofix"]["agents"]["worker-ordofix"].get("sid") == "new-sid"
              and "prompted_sid" in _fresh_reg["ordofix"]["agents"]["worker-ordofix"]
              and _fresh_reg["ordofix"]["agents"]["worker-ordofix"].get("prompted_sid") is None
              and _fresh_reg["ordofix"]["agents"]["worker-ordofix"].get("parent") == "planner-ordofix",
              f"rc={_fresh_rc} argv={_fresh_argv} out={_fresh_out.strip()!r} reg={_fresh_reg}")
    finally:
        _uncap(fresh_real)

    # 27. P1-10: reviewpack untracked contents (real temp git repo fixture):
    #     text <=50KiB full, binary (NUL in first cap+1 bytes read) skipped,
    #     >50KiB truncated with total size, excluded roots in neither stat
    #     nor untracked, invalid slug refused before work.
    pack_repo = paths.TMP / "selftest-reviewpack-repo"
    pack_out = paths.TMP / "selftest-reviewpack-out"
    real_reviews = paths.REVIEWS
    try:
        shutil.rmtree(pack_repo, ignore_errors=True)
        shutil.rmtree(pack_out, ignore_errors=True)
        pack_repo.mkdir(parents=True)
        _git_repo(pack_repo, {"f.txt": "before\n", "target/tracked.txt": "tracked before\n"})
        (pack_repo / "f.txt").write_text("before\nafter\n")
        (pack_repo / "target" / "tracked.txt").write_text("tracked after\n")
        (pack_repo / "new.txt").write_text("hello new file\n")
        (pack_repo / "bin.dat").write_bytes(b"\x00\x01binary-secret")
        (pack_repo / "big.txt").write_text("y" * (50 * 1024 + 100))
        (pack_repo / "target" / "excluded.txt").write_text("excluded-secret\n")
        paths.REVIEWS = pack_out
        rc_pack, _pack_out = _capout(lambda: reviewpack.cmd_reviewpack(argparse.Namespace(repo=str(pack_repo), slug="ordofix", rev="HEAD")))
        pack_text = (pack_out / "ordofix.md").read_text()
        check("reviewpack (new): untracked text present, binary skipped, >50KiB truncated marker",
              rc_pack == 0 and "hello new file" in pack_text
              and "### new.txt" in pack_text
              and "binary file skipped" in pack_text and "binary-secret" not in pack_text
              and "\x00" not in pack_text
              and f"... [truncated: showing first {50 * 1024} of {50 * 1024 + 100} bytes]" in pack_text
              and "y" * (50 * 1024 + 1) not in pack_text,
              f"rc={rc_pack}")
        check("reviewpack (new): excluded roots agree across stat/untracked/diff sections",
              "excluded.txt" not in pack_text and "excluded-secret" not in pack_text
              and "target/tracked.txt" not in pack_text and "tracked after" not in pack_text,
              "target paths leaked into pack")
        pack_slug_err = None
        try:
            reviewpack.cmd_reviewpack(argparse.Namespace(repo=str(pack_repo), slug="BAD SLUG!", rev="HEAD"))
        except paths.OrqError as error:
            pack_slug_err = str(error)
        check("reviewpack (new): invalid slug refused by validate_slug before work",
              pack_slug_err is not None and "invalid slug" in pack_slug_err,
              pack_slug_err or "")
    finally:
        paths.REVIEWS = real_reviews
        shutil.rmtree(pack_repo, ignore_errors=True)
        shutil.rmtree(pack_out, ignore_errors=True)

    # 28. P1-11: retire collects pane-close failures -> listing + exit 1
    #     (0 only when all close), failed-close session kept via still_live,
    #     busy/blocked refusal intact first; fresh refuses blocked too.
    #     All closes are stubbed `run` calls: zero real pane operations.
    retire_real = _cap((paths, "refuse_leaf"), (paths, "agent_rows"), (paths, "self_pane"),
                       (paths, "self_ws"), (paths, "list_file"), (paths, "run"),
                       (lifecycle, "live_session_ids"), (paths, "delete_session"),
                       (paths, "stop_watcher"),
                       (registry, "registry_update"), (spawn, "role_model"))
    retire_tmp = paths.TMP / "selftest-retire-tmp"
    allow_path = retire_tmp / "allow.txt"
    rstate: dict = {}

    retire_run = _fake_run(lambda: rstate["close"], rc=lambda cmd: rstate["close_rc"].get(cmd[-1], 0), stderr="stub close boom")

    def retire_setup(rows, close_rc=None, live=()):
        rstate.clear()
        rstate.update(rows=rows, close_rc=close_rc or {}, close=[], delete=[], live=set(live), stop=[])
        retire_tmp.mkdir(parents=True, exist_ok=True)
        allow_path.write_text("".join(f"{r['pane_id']}\n" for r in rows))

    def retire_registry(mutate):
        return mutate({})

    try:
        _set([(paths, "refuse_leaf", lambda *_a, **_k: None),
              (paths, "agent_rows", lambda ws=None: [dict(r) for r in rstate["rows"]]),
              (paths, "self_pane", lambda: "w9:pSelf"), (paths, "self_ws", lambda: "ws-a"),
              (paths, "list_file", lambda pane: allow_path), (paths, "run", retire_run),
              (lifecycle, "live_session_ids", lambda: set(rstate["live"])),
              (paths, "delete_session", lambda s: rstate["delete"].append(s.get("id")) or True),
              (paths, "stop_watcher", lambda pane: rstate["stop"].append(pane) or None),
              (registry, "registry_update", retire_registry), (spawn, "role_model", lambda role: "stub-model")])
        retire_args = argparse.Namespace(target="ordofix", force=False, keep_sessions=False)
        retire_setup([_row("worker-ordofix", "w9:pBad", "sid-bad"),
                      _row("worker-ordofix-2", "w9:pOk", "sid-ok")],
                     close_rc={"w9:pBad": 3}, live={"sid-bad"})
        rc_retire, retire_text = _capout(lambda: lifecycle.cmd_retire(retire_args))
        fresh_err = None
        retire_setup([_row("worker-ordofix", "w9:pBad", "sid-bad", "blocked")])
        rstate["close"] = []
        try:
            lifecycle.cmd_fresh(argparse.Namespace(role="worker", slug="ordofix", keep_old=False))
        except paths.OrqError as error:
            fresh_err = str(error)
        check("retire exit1 on failed close; fresh refuses blocked",
              rc_retire == 1 and [c[-1] for c in rstate["close"]] == []
              and "failed to close:" in retire_text
              and "worker-ordofix w9:pBad rc=3 stub close boom" in retire_text
              and "closed worker-ordofix-2 (w9:pOk)" in retire_text
              and fresh_err is not None and "blocked" in fresh_err,
              f"rc={rc_retire} fresh={fresh_err!r} text={retire_text!r}")
        # Re-run the failed-close scenario to inspect session deletion: the
        # still-live failed pane's session is skipped, the closed one deleted.
        retire_setup([_row("worker-ordofix", "w9:pBad", "sid-bad"),
                      _row("worker-ordofix-2", "w9:pOk", "sid-ok")],
                     close_rc={"w9:pBad": 3}, live={"sid-bad"})
        rc_retire2, _t2 = _capout(lambda: lifecycle.cmd_retire(retire_args))
        check("retire failed close (new): all targets attempted, still-live session kept, closed session deleted",
              rc_retire2 == 1 and [c[-1] for c in rstate["close"]] == ["w9:pBad", "w9:pOk"]
              and rstate["delete"] == ["sid-ok"],
              f"close={rstate['close']} delete={rstate['delete']}")
        # B-3: failed pane stays in allow, record not marked retired.
        _b3_reg = {"ordofix": {"stage": "working"}}
        registry.registry_update = lambda mutate: mutate(_b3_reg)
        retire_setup([_row("worker-ordofix", "w9:pBad", "sid-bad"),
                      _row("worker-ordofix-2", "w9:pOk", "sid-ok")],
                     close_rc={"w9:pBad": 3}, live={"sid-bad"})
        rc_b3, _b3_text = _capout(lambda: lifecycle.cmd_retire(retire_args))
        registry.registry_update = retire_registry
        _b3_allow = allow_path.read_text().splitlines()
        check("retire failed-close keeps allow+unretired (stubbed closes) (B-3)",
              rc_b3 == 1 and "w9:pBad" in _b3_allow and "w9:pOk" not in _b3_allow
              and _b3_reg["ordofix"]["stage"] == "working"
              and "failed to close:" in _b3_text and "-> retired" not in _b3_text,
              f"rc={rc_b3} allow={_b3_allow} reg={_b3_reg} out={_b3_text!r}")
        retire_setup([_row("worker-ordofix", "w9:pBad", "sid-bad"),
                      _row("worker-ordofix-2", "w9:pOk", "sid-ok")],
                     close_rc={"w9:pBad": 3}, live={"sid-bad"})
        paths.write_tree_map("w9:pSelf", {"root": "w9:pSelf", "workspace": "ws-a", "panes": {
            "w9:pSelf": {"name": "", "parent": None, "role": "", "slug": ""},
            "w9:pBad": {"name": "worker-ordofix", "parent": "w9:pSelf", "role": "worker", "slug": "ordofix"},
            "w9:pOk": {"name": "worker-ordofix-2", "parent": "w9:pSelf", "role": "worker", "slug": "ordofix"}}})
        rc_tree28, _tree28_text = _capout(lambda: lifecycle.cmd_retire(retire_args))
        _t47_28panes = sorted((paths.read_tree_map("w9:pSelf") or {}).get("panes", {}))
        check("retire tree (B-3 mirror): closed entry gone, failed+root entries kept, no root stop",
              rc_tree28 == 1 and _t47_28panes == ["w9:pBad", "w9:pSelf"]
              and rstate.get("stop") == [],
              f"rc={rc_tree28} panes={_t47_28panes} stop={rstate.get('stop')}")
        paths.tree_map_file("w9:pSelf").unlink(missing_ok=True)
        retire_setup([_row("worker-ordofix", "w9:pOk", "sid-ok")], live=set())
        rc_retire_ok, out_text = _capout(lambda: lifecycle.cmd_retire(retire_args))
        check("retire all-close-ok control (new): exit 0, no failed listing",
              rc_retire_ok == 0 and "failed to close:" not in out_text
              and rstate["delete"] == ["sid-ok"],
              f"rc={rc_retire_ok} out={out_text!r}")
        retire_setup([_row("worker-ordofix", "w9:pBlocked", "sid-x", "blocked")])
        rc_retire_busy, out_text = _capout(lambda: lifecycle.cmd_retire(retire_args))
        check("retire busy/blocked refusal intact first (new): exit 1, zero closes attempted",
              rc_retire_busy == 1 and rstate["close"] == []
              and "still working or blocked" in out_text,
              f"rc={rc_retire_busy} close={rstate['close']}")
        _retire_help = _help_of(["retire", "--help"])
        check("retire --force help names busy bypass only, writes no registry last_force",
              "close panes even while working/blocked; bypasses the busy refusal only (writes no registry last_force)" in _retire_help,
              f"retire_help={_retire_help!r}")
    finally:
        _uncap(retire_real)
        shutil.rmtree(retire_tmp, ignore_errors=True)

    # 29. P1-12: doctor role-aware watcher check (leaf WARN / foreman+None
    #     FAIL on the same missing-pid fixture; fail counts differ by one)
    #     and per-profile OSError -> FAIL line, doctor completes (stubbed
    #     caller_role/read_pid/agent_rows/AGENTS, restored in finally).
    doctor_real = _cap((paths, "caller_role"), (paths, "self_pane"), (paths, "self_ws"),
                       (paths, "read_pid"), (paths, "watcher_dead"), (paths, "pid_alive"),
                       (paths, "agent_rows"), (registry, "load_registry"), (paths, "read_allow"),
                       (paths, "resolve_root"), (paths, "AGENTS"))
    dstate2: dict = {}

    def doctor_run_among(role_value):
        paths.caller_role = lambda: role_value
        rc, text = _capout(lambda: status_doctor.cmd_doctor(None))
        match = re.search(r"\n(\d+)/(\d+) ok, (\d+) warning", text)
        ok_n, total_n = (int(match.group(1)), int(match.group(2))) if match else (-1, -1)
        return rc, text, total_n - ok_n

    try:
        _doctor_stubs(None)
        _rc_leaf, leaf_text, leaf_fails = doctor_run_among("worker")
        _rc_fore, fore_text, fore_fails = doctor_run_among("foreman")
        _rc_none, none_text, none_fails = doctor_run_among(None)
        check("doctor role-aware (new): leaf WARN vs foreman FAIL on missing watcher pid; None counts check-required FAIL",
              "WARN watcher pid for w9:pSelf (none)" in leaf_text
              and "FAIL watcher pid for w9:pSelf (none)" in fore_text
              and "FAIL watcher pid for w9:pSelf (none)" in none_text
              and fore_fails == leaf_fails + 1 and none_fails == fore_fails,
              f"leaf_fails={leaf_fails} fore_fails={fore_fails} none_fails={none_fails}")
        ext_tmp = Path(tempfile.mkdtemp(prefix="orq-selftest-ext-", dir=paths.TMP))
        ext_clean = ext_tmp / "clean"
        ext_clean.mkdir()
        (ext_clean / "herdr-agent-state.ts").write_text("// unrelated\n")
        for _shipped_ext in paths.shipped_extensions():
            (ext_clean / f"ordo-{_shipped_ext.name}").symlink_to(_shipped_ext.resolve())
        ext_partial = ext_tmp / "partial"
        ext_partial.mkdir()
        (ext_partial / "ordo-profile.ts").symlink_to((paths.SKILL / "extensions" / "profile.ts").resolve())
        ext_name_conflict = ext_tmp / "ordo-profile.ts"
        ext_name_conflict.write_text("// stale global copy\n")
        ext_web_conflict = ext_tmp / "ordo-web-search.ts"
        ext_web_conflict.write_text("// stale web-search copy\n")
        ext_other_profile = ext_tmp / "other" / "extensions" / "profile.ts"
        ext_other_profile.parent.mkdir(parents=True)
        ext_other_profile.write_text("// another checkout's profile\n")
        ext_shadow_conflict = ext_tmp / "custom-name.ts"
        ext_shadow_conflict.symlink_to(ext_other_profile)
        ext_resolved_target = ext_tmp / "nested" / "ordo-orchestration" / "extensions" / "custom.ts"
        ext_resolved_target.parent.mkdir(parents=True)
        ext_resolved_target.write_text("// ordo copy\n")
        ext_resolved_conflict = ext_tmp / "ordo-copy.ts"
        ext_resolved_conflict.symlink_to(ext_resolved_target)
        ext_dir_conflict = ext_tmp / "ordo-extensions-dir.ts"
        ext_dir_conflict.symlink_to(ext_resolved_target.parent)
        ext_real = _cap((status_doctor, "GLOBAL_EXTENSIONS"),)
        try:
            _doctor_stubs("worker")
            status_doctor.GLOBAL_EXTENSIONS = ext_clean
            ext_clean_text = _capout(lambda: status_doctor.cmd_doctor(None))[1]
            clean_conflicts, clean_missing = status_doctor._extension_rule(ext_clean)
            status_doctor.GLOBAL_EXTENSIONS = ext_tmp
            ext_dirty_text = _capout(lambda: status_doctor.cmd_doctor(None))[1]
            status_doctor.GLOBAL_EXTENSIONS = ext_partial
            ext_partial_text = _capout(lambda: status_doctor.cmd_doctor(None))[1]
        finally:
            _uncap(ext_real)
            shutil.rmtree(ext_tmp, ignore_errors=True)
        _n_ext = len(paths.shipped_extensions())
        check("doctor global extensions (new): clean dir with a correct link per shipped extension OK; conflicts and missing links FAIL naming each path, one check line",
              f"OK   no conflicting global ordo extension under {ext_clean}" in ext_clean_text
              and f"OK   plain-pi discovery dir supplies every shipped extension ({_n_ext}/{_n_ext} under {ext_clean})" in ext_clean_text
              and clean_conflicts == [] and clean_missing == []
              and "FAIL conflicting global ordo extension(s):" in ext_dirty_text
              and str(ext_name_conflict) in ext_dirty_text
              and str(ext_web_conflict) in ext_dirty_text
              and str(ext_shadow_conflict) in ext_dirty_text
              and str(ext_resolved_conflict) in ext_dirty_text
              and str(ext_dir_conflict) in ext_dirty_text
              and "remove" in ext_dirty_text
              and "FAIL plain-pi discovery dir missing shipped extension(s):" in ext_partial_text
              and str(ext_partial / "ordo-question.ts") in ext_partial_text
              and str(ext_partial / "ordo-web-search.ts") in ext_partial_text
              and len([l for l in ext_clean_text.splitlines() if "global ordo extension" in l]) == 1
              and len([l for l in ext_dirty_text.splitlines() if "global ordo extension" in l]) == 1
              and status_doctor._global_extension_conflicts(ext_tmp / "missing") == [],
              f"clean={[l for l in ext_clean_text.splitlines() if 'global ordo' in l or 'plain-pi' in l]} "
              f"dirty={[l for l in ext_dirty_text.splitlines() if 'global ordo' in l]} "
              f"partial={[l for l in ext_partial_text.splitlines() if 'plain-pi' in l]}")
        d2_tmp = Path(tempfile.mkdtemp(prefix="orq-selftest-ext-d2-", dir=paths.TMP))
        try:
            d2_skill = d2_tmp / "skill"
            (d2_skill / "extensions").mkdir(parents=True)
            (d2_skill / "extensions" / "profile.ts").symlink_to(d2_skill / "extensions" / "gone.ts")
            d2_root = d2_tmp / "root"
            d2_root.mkdir()
            d2_entry = d2_root / "ordo-profile.ts"
            d2_entry.symlink_to(d2_skill / "extensions" / "profile.ts")
            d2_real = _set([(paths, "SKILL", d2_skill)])
            try:
                d2_conflicts = status_doctor._global_extension_conflicts(d2_root)
            finally:
                _uncap(d2_real)
            check("doctor global extensions (new): dangling canonical symlink is not exempt",
                  d2_conflicts == [d2_entry], f"conflicts={d2_conflicts}")
        finally:
            shutil.rmtree(d2_tmp, ignore_errors=True)
        temp_skill = Path(tempfile.mkdtemp(prefix="orq-selftest-ext-skill-", dir=paths.TMP))
        (temp_skill / "extensions").mkdir()
        for _name in ("profile", "question", "web-search", "extra"):
            (temp_skill / "extensions" / f"{_name}.ts").write_text(f"// {_name}\n")
        skill_real = _cap((paths, "SKILL"),)
        try:
            paths.SKILL = temp_skill
            _shipped = [p.name for p in paths.shipped_extensions()]
            _argv_ext = spawn.pi_argv("worker", "worker-ext", "w9:pExt", None, "sid-ext")
            _ext_rule = status_doctor._extension_rule(temp_skill / "no-links")
            check("extensions glob (new): extensions/extra.ts joins shipped list, spawn -e and the doctor rule with no code edit",
                  _shipped == ["extra.ts", "profile.ts", "question.ts", "web-search.ts"]
                  and [_argv_ext[i + 1] for i, tok in enumerate(_argv_ext) if tok == "-e"] == [str(p) for p in paths.shipped_extensions()]
                  and _ext_rule == ([], [temp_skill / "no-links" / f"ordo-{name}" for name in _shipped]),
                  f"shipped={_shipped} rule={_ext_rule}")
        finally:
            _uncap(skill_real)
            shutil.rmtree(temp_skill, ignore_errors=True)
        link_root = Path(tempfile.mkdtemp(prefix="orq-selftest-ext-link-", dir=paths.TMP))
        link_real = _cap((status_doctor, "GLOBAL_EXTENSIONS"),)
        try:
            status_doctor.GLOBAL_EXTENSIONS = link_root
            _link_args = argparse.Namespace(link=True)
            _link_rc1, _ = _capout(lambda: status_doctor.cmd_extensions(_link_args))
            _expected = [link_root / f"ordo-{p.name}" for p in paths.shipped_extensions()]
            _created = all(link.is_symlink() and link.resolve() == p.resolve()
                           for link, p in zip(_expected, paths.shipped_extensions()))
            _link_rc2, _ = _capout(lambda: status_doctor.cmd_extensions(_link_args))
            _wrong = _expected[0]
            _wrong.unlink()
            _wrong.symlink_to(link_root / "nowhere.ts")
            _link_rc3, _ = _capout(lambda: status_doctor.cmd_extensions(_link_args))
            _replaced = _wrong.is_symlink() and _wrong.resolve() == paths.shipped_extensions()[0].resolve()
            _stale = link_root / "ordo-removed.ts"
            _stale.symlink_to(link_root / "gone.ts")
            _unrelated = link_root / "herdr-agent-state.ts"
            _unrelated.write_text("// keep\n")
            _link_rc4, _ = _capout(lambda: status_doctor.cmd_extensions(_link_args))
            _regular = _expected[1]
            _regular.unlink()
            _regular.write_text("// mine\n")
            _link_rc5, _link_text5 = _capout(lambda: status_doctor.cmd_extensions(_link_args))
            check("extensions --link (new): creates all links, idempotent, replaces a wrong link, removes stale ordo-*, refuses a regular file",
                  _link_rc1 == 0 and _created and _link_rc2 == 0
                  and _link_rc3 == 0 and _replaced
                  and _link_rc4 == 0 and not _stale.is_symlink()
                  and _unrelated.read_text() == "// keep\n"
                  and _link_rc5 == 1 and _regular.read_text() == "// mine\n"
                  and str(_regular) in _link_text5,
                  f"rc={_link_rc1}/{_link_rc2}/{_link_rc3}/{_link_rc4}/{_link_rc5}")
        finally:
            _uncap(link_real)
            shutil.rmtree(link_root, ignore_errors=True)
        agents_copy = Path(tempfile.mkdtemp(prefix="orq-selftest-doctor-copy-", dir=paths.TMP))
        shutil.copytree(paths.AGENTS, agents_copy, dirs_exist_ok=True)
        copy_real = _set([(paths, "AGENTS", agents_copy)])
        try:
            _doctor_stubs("worker")
            worker_md = agents_copy / "worker.md"
            worker_original = worker_md.read_text()
            worker_md.write_text(worker_original + " " * (4096 - len(worker_original.encode())))
            rc_size, size_text = _capout(lambda: status_doctor.cmd_doctor(None))
            worker_md.write_text(worker_original + " " * (4097 - len(worker_original.encode())))
            rc_big, big_text = _capout(lambda: status_doctor.cmd_doctor(None))
            worker_md.write_text(worker_original)
            check("doctor profile size (new): 4096 B OK, 4097 B FAIL, doctor still completes",
                  rc_size == 0 and "OK   worker.md size <= 4096 B (4096 B)" in size_text
                  and "FAIL worker.md size <= 4096 B (4097 B)" in big_text
                  and isinstance(rc_big, int),
                  f"rc={rc_size}/{rc_big}")
            planner_md = agents_copy / "planner.md"
            planner_original = planner_md.read_text()
            planner_md.write_text("\n".join(line for line in planner_original.splitlines()
                                             if not line.startswith("Procedure:")) + "\n")
            _, proc_text = _capout(lambda: status_doctor.cmd_doctor(None))
            planner_md.write_text(planner_original)
            _, real_proc_text = _capout(lambda: status_doctor.cmd_doctor(None))
            check("doctor profile Procedure (new): missing line WARNs, real copy OKs",
                  "WARN planner.md Procedure: line" in proc_text
                  and "OK   planner.md Procedure: line" in real_proc_text,
                  f"warn={'WARN planner.md Procedure: line' in proc_text} "
                  f"ok={'OK   planner.md Procedure: line' in real_proc_text}")
            _doc_known = {"opencode-go/deepseek-v4.1-flash", "opencode-go/subq-savant-1.4-free"}
            _doc_known_saved = _set([(spawn, "pi_model_refs", lambda: set(_doc_known))])
            try:
                rc_list, list_text = _capout(lambda: status_doctor.cmd_doctor(None))
            finally:
                _uncap(_doc_known_saved)
            check("doctor models list (new): accepts ordered models: pins and checks every listed base",
                  rc_list == 0
                  and "model scout: opencode-go/subq-savant-1.4-free:low, opencode-go/deepseek-v4.1-flash:low" in list_text
                  and "OK   pi --list-models has opencode-go/deepseek-v4.1-flash" in list_text
                  and "OK   pi --list-models has opencode-go/subq-savant-1.4-free" in list_text,
                  f"rc={rc_list}")
            scout_md = agents_copy / "scout.md"
            scout_original = scout_md.read_text()
            scout_md.write_text(scout_original.replace("opencode-go/deepseek-v4.1-flash:low", "badmodel", 1))
            rc_badlist, badlist_text = _capout(lambda: status_doctor.cmd_doctor(None))
            scout_md.write_text(scout_original.replace("models:", "model:", 1))
            rc_oldkey, oldkey_text = _capout(lambda: status_doctor.cmd_doctor(None))
            scout_md.write_text(scout_original)
            check("doctor models list (new): malformed entry and old model: key FAIL scout.md models line",
                  rc_badlist == 1 and "FAIL scout.md models line" in badlist_text
                  and rc_oldkey == 1 and "FAIL scout.md models line" in oldkey_text,
                  f"rc={rc_badlist}/{rc_oldkey}")
            worker_md.write_bytes(b"---\nmodels: x/y\n---\n\xff\xfe\n")
            enc_stub = _set([(spawn, "role_models", lambda role: ["stub/model-x"])])
            try:
                rc_badenc, badenc_text = _capout(lambda: status_doctor.cmd_doctor(None))
            finally:
                _uncap(enc_stub)
            worker_md.write_text(worker_original)
            check("doctor profile read (new): non-UTF-8 profile FAILs and doctor completes",
                  "FAIL worker.md profile read" in badenc_text and isinstance(rc_badenc, int),
                  f"rc={rc_badenc}")
        finally:
            _uncap(copy_real)
            shutil.rmtree(agents_copy, ignore_errors=True)
        agents_tmp = paths.TMP / "selftest-doctor-agents"
        shutil.rmtree(agents_tmp, ignore_errors=True)
        agents_tmp.mkdir(parents=True)
        for _role in (*paths.ROLES, "angel"):
            if _role != "worker":
                (agents_tmp / f"{_role}.md").write_text("rtk rule\nmodels: stub/model-x\n")
        paths.AGENTS = agents_tmp
        paths.caller_role = lambda: "foreman"
        rc_doc, doc_text = _capout(lambda: status_doctor.cmd_doctor(None))
        check("doctor profile OSError (new): FAIL line for unreadable profile, no traceback, models check still runs",
              "FAIL worker.md profile read" in doc_text
              and "all role models identical" in doc_text
              and "model scout:" in doc_text
              and isinstance(rc_doc, int),
              f"rc={rc_doc}")
    finally:
        _uncap(doctor_real)
        shutil.rmtree(paths.TMP / "selftest-doctor-agents", ignore_errors=True)

    # P1-13: per-settle meter.jsonl. One row per flush (pending cleared first);
    # no token/step field exists in herdr rows, so rows carry state_change_seq.
    meter_path = paths.meter_file()

    def meter_rows() -> list[dict]:
        # Settle rows only: delivery-kind rows share the meter file (wakefixv3).
        try:
            return [row for row in (json.loads(line) for line in meter_path.read_text().splitlines() if line.strip())
                    if isinstance(row, dict) and row.get("kind") != "delivery"]
        except (OSError, json.JSONDecodeError):
            return []

    watcher.meter_path = meter_path
    watcher.panes = {}
    seqs["worker-meter"] = 4242
    seed("w9:p70", "worker-meter", "working")
    before_rows, before_sent = len(meter_rows()), len(sent)
    watcher.ingest("w9:p70", "idle")
    rows = meter_rows()
    last = rows[-1] if rows else {}
    check("meter.jsonl (new): settle appends exactly one parseable row (ts/name/status/seq)",
          len(rows) == before_rows + 1 and len(sent) == before_sent + 1
          and last.get("name") == "worker-meter" and last.get("status") == "idle"
          and last.get("seq") == 4242 and isinstance(last.get("ts"), (int, float)),
          f"rows {before_rows}->{len(rows)} last={last}")
    watcher.ingest("w9:p70", "idle")  # same status: quiet, never re-enqueued
    watcher.flush()  # pending already cleared by the first flush
    check("meter.jsonl (new): duplicate settle/flush at same seq appends no second row",
          len(meter_rows()) == before_rows + 1, f"rows={len(meter_rows())} (want {before_rows + 1})")
    meter_dir = paths.TMP / "meter.selftest-dir"
    meter_dir.mkdir(exist_ok=True)
    watcher.meter_path = meter_dir
    seqs["worker-meter2"] = 777
    seed("w9:p71", "worker-meter2", "working")
    before_sent = len(sent)
    try:
        log_before = paths.LOG.read_text(errors="replace")
    except OSError:
        log_before = ""
    watcher.ingest("w9:p71", "idle")
    try:
        log_after = paths.LOG.read_text(errors="replace")
    except OSError:
        log_after = ""
    watcher.meter_path = meter_path
    meter_dir.rmdir()
    check("meter.jsonl (new): append failure WARNs and never blocks settle delivery",
          len(sent) == before_sent + 1
          and "meter append failed for worker-meter2" in log_after[len(log_before):],
          f"sent {before_sent}->{len(sent)}")

    # 30. P1-3: second quiet wake once at +QUIET on a frozen seq (wakes =
    # delivered count persisted in stalls, <=2), suppressed on seq move
    # or a working child. Each subcase is its own fake watcher/state.
    def stall_case(label, name, child, child_status):
        (paths.OUT / f"{name}.md").unlink(missing_ok=True)
        case_seqs = {name: 5, child: 3}
        case_family = {child: child_status}
        case_panes = {"w9:pStall": {"name": name, "status": "done", "named": True},
                      "w9:pStallC": {"name": child, "status": child_status, "named": True}}
        w, box = fake_watcher(label, case_seqs, case_panes, meter=True)
        w.quiet_ms = 0.2
        w.panes = {pid: dict(entry) for pid, entry in case_panes.items()}
        w.live_family = lambda slug: [{"name": n, "status": s} for n, s in case_family.items()
                                      if paths.child_re(slug).match(n)]
        w.arm_stall(name)
        return w, box, case_seqs, case_family

    def stall_wait(w, secs):
        time.sleep(secs)
        w.run_timers()

    sw, sw_sent, _sw_seqs, _sw_family = stall_case(
        "stall2", "foreman-stall2", "worker-stall2", "idle")
    stall_wait(sw, 0.3)  # first wake; second armed at +QUIET with wakes=1
    stall_first = len(sw_sent)
    stall_payload = json.loads(sw.state_path.read_text()) if sw.state_path.exists() else {}
    stall_timer = stall_payload.get("stalls", {}).get("foreman-stall2", [])
    stall_wait(sw, 0.1)  # second not due yet
    stall_before_second = len(sw_sent)
    stall_wait(sw, 0.25)  # +QUIET from the first wake: second fires
    stall_wait(sw, 0.3)  # no third wake, ever, this episode
    check("second wake once at +QUIET on frozen seq, wakes<=2",
          stall_first == 1 and stall_before_second == 1 and len(sw_sent) == 2
          and "quiet" in sw_sent[-1] and len(stall_timer) == 4
          and stall_timer[2] == 5 and stall_timer[3] == 1
          and "foreman-stall2" not in sw.stalls,
          f"first={stall_first} before_second={stall_before_second} "
          f"total={len(sw_sent)} timer={stall_timer} stalls={list(sw.stalls)}")
    sw.state_path.unlink(missing_ok=True)
    sw.meter_path.unlink(missing_ok=True)

    mw, mw_sent, mw_seqs, _mw_family = stall_case(
        "stall2move", "foreman-stallmove", "worker-stallmove", "idle")
    stall_wait(mw, 0.3)  # first wake
    mw_seqs["foreman-stallmove"] = 6  # seq moved while the second was armed
    stall_wait(mw, 0.3)
    stall_wait(mw, 0.3)
    check("second wake suppressed when seq moved: no second wake",
          len(mw_sent) == 1 and "foreman-stallmove" not in mw.stalls,
          f"{len(mw_sent)} prompt(s) stalls={list(mw.stalls)}")
    mw.state_path.unlink(missing_ok=True)
    mw.meter_path.unlink(missing_ok=True)

    bw, bw_sent, _bw_seqs, bw_family = stall_case(
        "stall2busy", "foreman-stallbusy", "worker-stallbusy", "idle")
    stall_wait(bw, 0.3)  # first wake while the child was idle
    bw_family["worker-stallbusy"] = "working"
    stall_wait(bw, 0.3)
    stall_wait(bw, 0.3)
    check("second wake suppressed while child working: no fire",
          len(bw_sent) == 1 and "foreman-stallbusy" not in bw.stalls,
          f"{len(bw_sent)} prompt(s) stalls={list(bw.stalls)}")
    bw.state_path.unlink(missing_ok=True)
    bw.meter_path.unlink(missing_ok=True)

    # 31. P1-G (+B-5 identity): watch --restart death poll, via fake
    # pid_alive/kill/ensure seams plus an injected _pid_is_our_watcher stub
    # (the seam for B-5; no real /proc read, no real watcher signalled) on
    # the real pid file under the drill TMP: dies on SIGTERM -> no SIGKILL
    # and unlink; survives SIGTERM -> exactly one SIGKILL, then death and
    # unlink; never dies -> no unlink and no second start; foreign pid ->
    # no signal at all, stale pid file unlinked, fresh start ensured.
    restart_real = _cap((paths, "refuse_leaf"), (paths, "read_pid"), (paths, "pid_alive"),
                        (spawn, "ensure_watcher"), (paths, "_pid_is_our_watcher"),
                        (os, "kill"), (time, "sleep"))
    _pid_real = paths._pid_is_our_watcher
    restart_pane = "w9:pRestart"
    restart_pid_path = paths.pid_file(restart_pane)

    def run_restart(mode):
        rstate = {"alive": True, "signals": [], "ensure": []}

        def fake_kill(pid, sig):
            rstate["signals"].append(sig)
            if sig == signal.SIGKILL and mode != "never":
                rstate["alive"] = False
            elif sig == signal.SIGTERM and mode == "dies":
                rstate["alive"] = False

        _set([(paths, "refuse_leaf", lambda *_a, **_k: None), (paths, "read_pid", lambda pane: 424242),
              (paths, "pid_alive", lambda pid: rstate["alive"]),
              (paths, "_pid_is_our_watcher", lambda pid, pane: mode != "foreign"),
              (spawn, "ensure_watcher", lambda pane: rstate["ensure"].append(pane) or "watcher started (pid 999)"),
              (os, "kill", fake_kill), (time, "sleep", lambda *_a, **_k: None)])
        restart_pid_path.parent.mkdir(parents=True, exist_ok=True)
        restart_pid_path.write_text("424242")
        rc, out_text = _capout(lambda: watcher_mod.cmd_watch(argparse.Namespace(
                selftest=False, stop=False, restart=True, pane=restart_pane)))
        return rc, out_text, rstate, restart_pid_path.exists()

    try:
        rc_a, _out_a, st_a, exists_a = run_restart("dies")
        rc_b, _out_b, st_b, exists_b = run_restart("survives")
        rc_c, out_c, st_c, exists_c = run_restart("never")
        check("restart waits death, SIGKILL once, unlink only when dead",
              rc_a == 0 and st_a["signals"] == [signal.SIGTERM]
              and not exists_a and st_a["ensure"] == [restart_pane]
              and rc_b == 0 and st_b["signals"] == [signal.SIGTERM, signal.SIGKILL]
              and not exists_b and st_b["ensure"] == [restart_pane]
              and rc_c == 0 and st_c["signals"] == [signal.SIGTERM, signal.SIGKILL]
              and exists_c and st_c["ensure"] == [] and "still alive" in out_c,
              f"dies rc={rc_a} sig={st_a['signals']} exists={exists_a} ensure={st_a['ensure']}; "
              f"survives rc={rc_b} sig={st_b['signals']} exists={exists_b} ensure={st_b['ensure']}; "
              f"never rc={rc_c} sig={st_c['signals']} exists={exists_c} ensure={st_c['ensure']}")
        rc_f, _out_f, st_f, exists_f = run_restart("foreign")
        check("restart foreign-pid not signalled (injected pid-identity stub) (B-5)",
              rc_f == 0 and st_f["signals"] == [] and not exists_f
              and st_f["ensure"] == [restart_pane],
              f"foreign rc={rc_f} sig={st_f['signals']} exists={exists_f} ensure={st_f['ensure']}")
        check("_pid_is_our_watcher (real /proc): own selftest pid is not a watcher for a fake pane",
              _pid_real(os.getpid(), restart_pane) is False,
              "self pid has no watch token for restart_pane")
    finally:
        _uncap(restart_real)
        restart_pid_path.unlink(missing_ok=True)

    # 31b. B-7 identity: watch --stop, via fake pid_alive/kill seams plus an
    # injected _pid_is_our_watcher stub (mirroring B-5 above; no real /proc
    # read, no real watcher signalled) on the real pid file under the drill
    # TMP: foreign pid -> no signal, stale pid file unlinked; verified
    # watcher -> existing SIGTERM stop signalling, pid file unlinked.
    stop_real = _cap((paths, "refuse_leaf"), (paths, "read_pid"), (paths, "pid_alive"),
                     (paths, "_pid_is_our_watcher"), (os, "kill"), (time, "sleep"))
    stop_pane = "w9:pStop"
    stop_pid_path = paths.pid_file(stop_pane)
    stop_pid = 424243

    def run_stop(mode):
        sstate = {"alive": True, "signals": []}

        def fake_kill(pid, sig):
            sstate["signals"].append(sig)
            if sig == signal.SIGTERM:
                sstate["alive"] = False

        _set([(paths, "refuse_leaf", lambda *_a, **_k: None), (paths, "read_pid", lambda pane: stop_pid),
              (paths, "pid_alive", lambda pid: sstate["alive"]),
              (paths, "_pid_is_our_watcher", lambda pid, pane: mode != "foreign"),
              (os, "kill", fake_kill), (time, "sleep", lambda *_a, **_k: None)])
        stop_pid_path.parent.mkdir(parents=True, exist_ok=True)
        stop_pid_path.write_text(str(stop_pid))
        rc, out_text = _capout(lambda: watcher_mod.cmd_watch(argparse.Namespace(
                selftest=False, stop=True, restart=False, pane=stop_pane)))
        return rc, out_text, sstate, stop_pid_path.exists()

    try:
        rc_f, out_f, st_f, exists_f = run_stop("foreign")
        rc_v, out_v, st_v, exists_v = run_stop("verified")
        check("watch --stop identity: foreign pid not signalled, verified watcher signalled",
              rc_f == 0 and st_f["signals"] == [] and not exists_f
              and "not our watcher" in out_f
              and rc_v == 0 and st_v["signals"] == [signal.SIGTERM]
              and not exists_v and f"stopped watcher {stop_pid}" in out_v,
              f"foreign rc={rc_f} sig={st_f['signals']} exists={exists_f} out={out_f.strip()!r}; "
              f"verified rc={rc_v} sig={st_v['signals']} exists={exists_v} out={out_v.strip()!r}")
    finally:
        _uncap(stop_real)
        stop_pid_path.unlink(missing_ok=True)

    # 32. P1-GONE: exactly one GONE wake (status gone, via enqueue/flush/
    # meter) when a pane drops out after ABSENT_TICKS retention; the
    # persisted once-marker blocks repeats, clears on reappear so a
    # second disappearance wakes again, and subset/empty snapshots
    # never fire. Refresh stubs mimic _refresh's absent bookkeeping.
    (paths.OUT / "worker-gone.md").unlink(missing_ok=True)
    gw, gw_sent = fake_watcher("gone1", {"worker-gone": 9, "worker-stay": 4}, {}, meter=True)
    gone_target, gone_filler = "w9:pGone", "w9:pStay"
    gone_entry = {"name": "worker-gone", "status": "idle", "named": True}
    stay_entry = {"name": "worker-stay", "status": "idle", "named": True}

    def gw_snap(panes):
        def _snap():
            gw.panes = {pid: dict(entry) for pid, entry in panes.items()}
        return _snap

    gw.panes = {gone_target: dict(gone_entry), gone_filler: dict(stay_entry)}
    gw.absent = {gone_target: paths.ABSENT_TICKS + 1}
    gw.refresh = gw_snap({gone_filler: stay_entry})
    gw.reconcile()  # retention expired: the one GONE fires
    gone_first_sent = len(gw_sent)
    gone_payload_first = json.loads(gw.state_path.read_text()) if gw.state_path.exists() else {}
    gw.panes = {gone_target: dict(gone_entry), gone_filler: dict(stay_entry)}
    gw.refresh = gw_snap({gone_filler: stay_entry})
    gw.reconcile()  # baseline re-lists it absent: marker blocks a repeat
    gone_repeat_sent = len(gw_sent)
    gw2, _gw2_sent = fake_watcher("gone1", {"worker-gone": 9}, {}, fresh=False)
    gw2._load_state()
    gw_loaded_gone = dict(gw2.gone)
    gw.absent.pop(gone_target, None)
    gw.refresh = gw_snap({gone_target: gone_entry, gone_filler: stay_entry})
    gw.reconcile()  # reappears in the snapshot: marker clears, no wake
    gone_reappear_sent = len(gw_sent)
    gone_payload_cleared = json.loads(gw.state_path.read_text()) if gw.state_path.exists() else {}
    gw.absent[gone_target] = paths.ABSENT_TICKS + 1
    gw.refresh = gw_snap({gone_filler: stay_entry})
    gw.reconcile()  # second disappearance: second (and only) GONE again
    try:
        gone_meter = [json.loads(line) for line in gw.meter_path.read_text().splitlines() if line.strip()]
    except OSError:
        gone_meter = []
    check("exactly one GONE per disappearance",
          gone_first_sent == 1 and gone_repeat_sent == 1 and gone_reappear_sent == 1
          and len(gw_sent) == 2
          and all("[herdr event] worker-gone gone - report" in message
                  and "status: gone" in message for message in gw_sent)
          and gone_payload_first.get("gone") == {"worker-gone": gone_target}
          and gw_loaded_gone == {"worker-gone": gone_target}
          and gone_payload_cleared.get("gone") == {}
          and gw.gone == {"worker-gone": gone_target}
          and [row.get("status") for row in gone_meter if row.get("name") == "worker-gone"] == ["gone", "gone"],
          f"first={gone_first_sent} repeat={gone_repeat_sent} reappear={gone_reappear_sent} "
          f"total={len(gw_sent)} payload={gone_payload_first.get('gone')} loaded={gw_loaded_gone} "
          f"cleared={gone_payload_cleared.get('gone')} meter={gone_meter}")
    gw.state_path.unlink(missing_ok=True)
    gw.meter_path.unlink(missing_ok=True)

    subw, sub_sent = fake_watcher("gone-sub", {"worker-sub": 1, "worker-stay2": 2}, {}, meter=True)
    sub_target, sub_filler = "w9:pSub", "w9:pStay2"
    sub_entry = {"name": "worker-sub", "status": "idle", "named": True}
    sub_stay = {"name": "worker-stay2", "status": "idle", "named": True}
    subw.panes = {sub_target: dict(sub_entry), sub_filler: dict(sub_stay)}
    subw.absent = {sub_target: 1}

    def sub_snap():
        subw.panes = {sub_filler: dict(sub_stay)}

    subw.refresh = sub_snap
    subw.reconcile()  # subset snapshot, first absent tick: no GONE
    sub_subset_sent = len(sub_sent)
    subw.panes = {sub_target: dict(sub_entry), sub_filler: dict(sub_stay)}

    def empty_snap():
        subw.panes = {}
        subw.last_snapshot_count = 0

    subw.refresh = empty_snap
    subw.reconcile()  # empty snapshot: defensive keep-baseline, no GONE
    check("subset/empty snapshot no GONE: retention not expired, empty baseline kept",
          sub_subset_sent == 0 and len(sub_sent) == 0 and not subw.gone
          and set(subw.panes) == {sub_target, sub_filler},
          f"subset={sub_subset_sent} sent={len(sub_sent)} gone={subw.gone} panes={sorted(subw.panes)}")
    subw.state_path.unlink(missing_ok=True)
    subw.meter_path.unlink(missing_ok=True)

    # 33. P2-1 adaptive hold: no-sibling immediate (existing kept);
    #     sibling-working held to the wall-clock cap (fire_wall=enq+cap),
    #     early flush on sibling clear (run_timers tick check), blocked and
    #     GONE bypass, cap=0 kill-switch = coalesce only, and the >=10-sample
    #     p75 clamp seeded from a fake meter tail (policy numbers: default
    #     cap 120s, env HERDR_WATCH_HOLD_MAX_MS).
    def hold_case(label, coalesce, hold_max, panes):
        w, box = fake_watcher(label, {}, panes, meter=True)
        w.coalesce = coalesce
        w.hold_max = hold_max
        w.panes = {pid: dict(entry) for pid, entry in panes.items()}
        w.hold_samples = []
        return w, box

    def hold_cleanup(w, names=()):
        w.state_path.unlink(missing_ok=True)
        w.meter_path.unlink(missing_ok=True)
        for _name in names:
            (paths.OUT / f"{_name}.md").unlink(missing_ok=True)

    def hold_pane(name, status="working"):
        return {"name": name, "status": status, "named": True}

    # no-sibling: immediate even with a long hold cap.
    (paths.OUT / "worker-holdns.md").write_text("# worker-holdns\n\nns result\n")
    hnsw, hns_sent = hold_case("holdns", 0.05, 10.0, {"w9:pHN": hold_pane("worker-holdns")})
    hnsw.ingest("w9:pHN", "idle")
    hns_ok = len(hns_sent) == 1 and "worker-holdns" in hns_sent[0]
    hold_cleanup(hnsw, ("worker-holdns",))

    # sibling working: held past coalesce, flushed at cap.
    (paths.OUT / "worker-holda.md").write_text("# worker-holda\n\nhold result\n")
    hw, h_sent = hold_case("holdcap", 0.05, 0.6,
                           {"w9:pHA": hold_pane("worker-holda"),
                            "w9:pHB": hold_pane("worker-holda-2")})  # same-family slice: hold is family-scoped
    hw.ingest("w9:pHA", "idle")
    h_entry = hw.pending.get("worker-holda", {})
    h_gap = (h_entry.get("fire_wall", 0) - h_entry.get("enq_wall", 0)) \
        if isinstance(h_entry.get("fire_wall"), (int, float)) else -1
    h_immediate = len(h_sent)
    time.sleep(0.25)  # > coalesce (0.05s), < cap (0.6s): sibling still working
    hw.run_timers()
    h_at_coalesce = len(h_sent)
    time.sleep(0.5)  # past cap expiry
    hw.run_timers()
    h_at_cap = len(h_sent)
    check("no-sibling=immediate (existing kept); sibling=held-to-cap",
          hns_ok and h_immediate == 0 and h_at_cap == 1 and "worker-holda" in h_sent[0]
          and abs(h_gap - 0.6) < 0.2,
          f"no_sibling_sent={len(hns_sent) if hns_ok else 0} fire_gap={h_gap:.2f} "
          f"immediate={h_immediate} at_coalesce={h_at_coalesce} at_cap={h_at_cap}")
    check("sibling not flushed at coalesce while sibling works, flushed at cap",
          h_at_coalesce == 0 and h_at_cap == 1,
          f"at_coalesce={h_at_coalesce} at_cap={h_at_cap} coalesce=0.05 cap=0.6")
    hold_cleanup(hw, ("worker-holda",))

    # early flush: sibling pane leaves "working" without its own settle wake.
    (paths.OUT / "worker-holde.md").write_text("# worker-holde\n\nearly result\n")
    hew, he_sent = hold_case("holdearly", 0.05, 10.0,
                             {"w9:pHE": hold_pane("worker-holde"),
                              "w9:pHF": hold_pane("worker-holde-2")})  # same-family slice
    hew.ingest("w9:pHE", "idle")
    he_held = len(he_sent)
    hew.panes["w9:pHF"]["status"] = "idle"  # tick snapshot: sibling no longer working
    hew.run_timers()
    check("sibling clears -> early flush",
          he_held == 0 and len(he_sent) == 1 and "worker-holde" in he_sent[0],
          f"held={he_held} after_clear={len(he_sent)} cap=10")
    hold_cleanup(hew, ("worker-holde",))

    # blocked and GONE bypass a long hold while a sibling works.
    (paths.OUT / "worker-holdg.md").write_text("# worker-holdg\n\ngone result\n")
    hgw, hg_sent = hold_case("holdgone", 0.05, 10.0,
                             {"w9:pHG": hold_pane("worker-holdg"),
                              "w9:pHH": hold_pane("worker-holdh")})
    hgw.ingest("w9:pHG", "blocked")
    hg_blocked = len(hg_sent)
    hgw.panes["w9:pHG"]["status"] = "working"
    hgw.enqueue("worker-holdg", "gone")  # reconcile's GONE seam (same call)
    hg_gone = len(hg_sent)
    check("blocked bypass; gone bypass",
          hg_blocked == 1 and hg_gone == 2 and "blocked" in hg_sent[0]
          and "gone" in hg_sent[-1],
          f"blocked={hg_blocked} gone_total={hg_gone} cap=10")
    hold_cleanup(hgw, ("worker-holdg",))

    # kill-switch: cap=0 sibling path is coalesce-only; no-sibling immediate.
    (paths.OUT / "worker-holdk.md").write_text("# worker-holdk\n\nkill result\n")
    (paths.OUT / "worker-holdk-2.md").write_text("# worker-holdk-2\n\nkill2 result\n")
    hkw, hk_sent = hold_case("holdkill", 0.3, 0.0,
                             {"w9:pHK": hold_pane("worker-holdk"),
                              "w9:pHL": hold_pane("worker-holdk-2")})  # same-family slice
    hkw.ingest("w9:pHK", "idle")
    hk_entry = hkw.pending.get("worker-holdk", {})
    hk_gap = (hk_entry.get("fire_wall", 0) - hk_entry.get("enq_wall", 0)) \
        if isinstance(hk_entry.get("fire_wall"), (int, float)) else -1
    hk_immediate = len(hk_sent)
    time.sleep(0.15)  # < coalesce, sibling still working
    hkw.run_timers()
    hk_before = len(hk_sent)
    time.sleep(0.35)  # > coalesce: coalesce flush, not a 120s(policy) hold
    hkw.run_timers()
    hk_at_coalesce = len(hk_sent)
    hkw.ingest("w9:pHL", "idle")  # now no sibling working: immediate
    hk_nosibling = len(hk_sent)
    check("cap0 kill-switch = coalesce flush; no-sibling stays immediate",
          hk_immediate == 0 and hk_before == 0 and hk_at_coalesce == 1
          and hk_nosibling == 2 and abs(hk_gap - 0.3) < 0.2,
          f"fire_gap={hk_gap:.2f} immediate={hk_immediate} before={hk_before} "
          f"at_coalesce={hk_at_coalesce} nosibling_total={hk_nosibling}")
    hold_cleanup(hkw, ("worker-holdk", "worker-holdk-2"))

    # p75 clamp: >=10 seeded meter gaps of 0.1s clamp a 2.0s cap to 0.1s.
    fake_meter = paths.TMP / "meter.selftest-holdp75-seed.jsonl"
    fake_meter.write_text("".join(
        json.dumps({"ts": 1000.0 + i * 10 + 0.1, "name": "worker-holdp",
                    "status": "idle", "seq": i, "enq_wall": 1000.0 + i * 10}) + "\n"
        for i in range(12)))
    (paths.OUT / "worker-holdp.md").write_text("# worker-holdp\n\np75 result\n")
    hpw, hp_sent = hold_case("holdp75", 0.05, 2.0,
                             {"w9:pHP": hold_pane("worker-holdp"),
                              "w9:pHQ": hold_pane("worker-holdp-2")})  # same-family slice
    hpw.meter_path = fake_meter
    hpw._seed_hold_samples()
    hp_n = len(hpw.hold_samples)
    hp_p75 = hpw._p75(hpw.hold_samples) if hpw.hold_samples else -1
    hp_eff = hpw._effective_hold()
    hpw.meter_path = paths.TMP / "meter.selftest-holdp75.jsonl"
    hpw.meter_path.unlink(missing_ok=True)  # seeded samples stay in-memory
    hpw.ingest("w9:pHP", "idle")
    hp_entry = hpw.pending.get("worker-holdp", {})
    hp_gap = (hp_entry.get("fire_wall", 0) - hp_entry.get("enq_wall", 0)) \
        if isinstance(hp_entry.get("fire_wall"), (int, float)) else -1
    time.sleep(0.25)  # > clamped 0.1s cap, << 2.0s policy cap; sibling working
    hpw.run_timers()
    check("p75 clamp < default when >=10 seeded samples (fake meter file under drill TMP)",
          hp_n == 12 and abs(hp_p75 - 0.1) < 1e-9 and abs(hp_eff - 0.1) < 1e-9
          and abs(hp_gap - 0.1) < 0.05 and len(hp_sent) == 1,
          f"seeded={hp_n} p75={hp_p75} effective={hp_eff} fire_gap={hp_gap:.3f} "
          f"policy_cap=2.0 coalesce=0.05 sent={len(hp_sent)}")
    hold_cleanup(hpw, ("worker-holdp",))
    fake_meter.unlink(missing_ok=True)

    _hold_env_old = os.environ.get("HERDR_WATCH_HOLD_MAX_MS")
    try:
        def _env_hold(raw):
            if raw is None:
                os.environ.pop("HERDR_WATCH_HOLD_MAX_MS", None)
            else:
                os.environ["HERDR_WATCH_HOLD_MAX_MS"] = raw
            return paths._hold_max_s()
        _env_ok = (_env_hold("120000") == 120.0 and _env_hold("0") == 0.0
                   and _env_hold("45000") == 45.0 and _env_hold(None) == 120.0
                   and _env_hold("bogus") == 120.0 and _env_hold("-5") == 120.0
                   and _env_hold("1.5") == 120.0)
        _hold_finite_ok = (_env_hold("nan") == 120.0 and _env_hold("+inf") == 120.0
                           and _env_hold("1e400") == 120.0)
    finally:
        if _hold_env_old is None:
            os.environ.pop("HERDR_WATCH_HOLD_MAX_MS", None)
        else:
            os.environ["HERDR_WATCH_HOLD_MAX_MS"] = _hold_env_old
    check("HERDR_WATCH_HOLD_MAX_MS env: 0/valid honored, invalid/negative -> 120s policy default",
          _env_ok, "120000->120 0->0 45000->45 unset/bogus/-5/1.5->120")
    check("_hold_max_s nan/+inf/1e400 -> default 120s, import safe",
          _hold_finite_ok, "nan/+inf/1e400->120")

    # 34. P2-6 log rotation (>10MB policy, single .1, failure swallowed) and
    #     save/load failure WARN logging (no crash, defaults stand).
    _real_log34 = paths.LOG
    rot_log = paths.TMP / "herdr-watch.selftest-rotate.log"
    rot_log.write_bytes(b"ROTATE-MARKER\n" + b"x" * paths.LOG_ROTATE_BYTES)
    Path(str(rot_log) + ".1").write_text("old backup\n")
    paths.LOG = rot_log
    try:
        paths.log("after-rotate-marker", "w9:pSelf")
    finally:
        paths.LOG = _real_log34
    rot_backup = Path(str(rot_log) + ".1")
    rot_backup_head = rot_backup.read_bytes()[:32] if rot_backup.exists() else b""
    rot_fresh = rot_log.read_text(errors="replace") if rot_log.exists() else ""
    rot_ok = (rot_backup.exists() and rot_backup.stat().st_size > paths.LOG_ROTATE_BYTES
              and rot_backup_head.startswith(b"ROTATE-MARKER")
              and "after-rotate-marker" in rot_fresh and "ROTATE-MARKER" not in rot_fresh
              and rot_log.stat().st_size < paths.LOG_ROTATE_BYTES)
    rot_log.unlink(missing_ok=True)
    rot_backup.unlink(missing_ok=True)
    # Rotation failure (.1 is a directory): dropped silently, append lands.
    rot2_log = paths.TMP / "herdr-watch.selftest-rotate2.log"
    rot2_log.write_bytes(b"ROTATE2-MARKER\n" + b"y" * paths.LOG_ROTATE_BYTES)
    Path(str(rot2_log) + ".1").mkdir(exist_ok=True)
    paths.LOG = rot2_log
    rot2_raised = None
    try:
        paths.log("after-rotate2-marker", "w9:pSelf")
    except Exception as error:  # noqa: BLE001 - asserted below
        rot2_raised = error
    finally:
        paths.LOG = _real_log34
    rot2_ok = (rot2_raised is None and rot2_log.exists()
               and "after-rotate2-marker" in rot2_log.read_text(errors="replace"))
    rot2_log.unlink(missing_ok=True)
    Path(str(rot2_log) + ".1").rmdir()

    sfw, _sfw_sent = fake_watcher("savefail", {}, {})
    sf_blocker = paths.TMP / "selftest-savefail-blocker"
    sf_blocker.write_text("not a directory\n")
    sfw.state_path = sf_blocker / "state.json"
    try:
        _log_before34 = paths.LOG.read_text(errors="replace")
    except OSError:
        _log_before34 = ""
    sf_raised = None
    try:
        sfw._save_state()
    except Exception as error:  # noqa: BLE001 - asserted below
        sf_raised = error
    try:
        _log_after34 = paths.LOG.read_text(errors="replace")
    except OSError:
        _log_after34 = ""
    sf_ok = sf_raised is None and "WARN state save failed" in _log_after34[len(_log_before34):]
    sf_blocker.unlink(missing_ok=True)

    lfw, _lfw_sent = fake_watcher("loadfail", {}, {})
    lfw.state_path.write_text("not json{{")
    try:
        _log_before34b = paths.LOG.read_text(errors="replace")
    except OSError:
        _log_before34b = ""
    lf_raised = None
    try:
        lfw._load_state()
    except Exception as error:  # noqa: BLE001 - asserted below
        lf_raised = error
    try:
        _log_after34b = paths.LOG.read_text(errors="replace")
    except OSError:
        _log_after34b = ""
    lf_ok = (lf_raised is None and lfw.panes == {} and lfw.announced == {}
             and "WARN state load failed" in _log_after34b[len(_log_before34b):])
    lfw.state_path.unlink(missing_ok=True)
    check(">10MB rotates once; save/load failure logged not swallowed",
          rot_ok and rot2_ok and sf_ok and lf_ok,
          f"rotate_ok={rot_ok} rotate_fail_swallowed={rot2_ok} "
          f"save_logged={sf_ok} ({sf_raised!r}) load_logged={lf_ok} ({lf_raised!r}) "
          f"limit={paths.LOG_ROTATE_BYTES}")

    # 35. P2-6 ensure_watcher: survival sleep(0.6) outside the flock (stub
    #     lock/sleep order recording; sleep probes lock-free with LOCK_NB),
    #     and the /proc cmdline survival check (_pid_is_our_watcher) present.
    ensure_real_globals = _cap((paths, "TMP"), (paths, "read_pid"), (paths, "pid_alive"),
                               (paths, "_pid_is_our_watcher"), (paths, "watcher_log_file"),
                               (paths, "dead_file"), (paths, "pid_file"), (paths, "self_ws"),
                               (paths, "resolve_root"), (paths, "read_tree_map"),
                               (fcntl, "flock"), (subprocess, "Popen"), (time, "sleep"))
    ensure_real_flock = next(v for _m, _n, v in ensure_real_globals if _n == "flock")
    ensure_tmp = paths.TMP / "selftest-ensure-tmp"
    shutil.rmtree(ensure_tmp, ignore_errors=True)
    ensure_tmp.mkdir(parents=True, exist_ok=True)
    ensure_events: list = []
    ensure_free: dict = {}

    def _ensure_flock(fd, op):
        ensure_events.append(("flock", op))
        return ensure_real_flock(fd, op)

    class _FakeChild:
        pid = 999001

    def _ensure_popen(cmd, **_kw):
        ensure_events.append(("spawn", list(cmd)))
        return _FakeChild()

    def _ensure_sleep(seconds):
        ensure_events.append(("sleep", seconds))
        try:
            with (ensure_tmp / "orq.lock").open("a") as probe:
                try:
                    ensure_real_flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    ensure_free["free"] = True
                    ensure_real_flock(probe, fcntl.LOCK_UN)
                except BlockingIOError:
                    ensure_free["free"] = False
        except OSError:
            ensure_free["free"] = False

    ensure_result = ensure_pid_text = ""
    try:
        _set([(paths, "TMP", ensure_tmp), (paths, "read_pid", lambda pane: None),
              (paths, "pid_alive", lambda pid: False), (paths, "_pid_is_our_watcher", lambda pid, pane: False),
              (paths, "watcher_log_file", lambda pane: ensure_tmp / "watcher.log"),
              (paths, "dead_file", lambda pane: ensure_tmp / "watcher.dead"),
              (paths, "pid_file", lambda pane: ensure_tmp / "watcher.pid"),
              (paths, "self_ws", lambda: "ws-test"),
              (paths, "resolve_root", lambda pane: pane), (paths, "read_tree_map", lambda root: None),
              (fcntl, "flock", _ensure_flock),
              (subprocess, "Popen", _ensure_popen), (time, "sleep", _ensure_sleep)])
        ensure_result = spawn.ensure_watcher("w9:pEnsure")
        ensure_pid_text = (ensure_tmp / "watcher.pid").read_text() \
            if (ensure_tmp / "watcher.pid").exists() else ""
    finally:
        _uncap(ensure_real_globals)
        shutil.rmtree(ensure_tmp, ignore_errors=True)
    _ev_kinds = [kind for kind, _detail in ensure_events]
    _impl_dir = Path(__file__).resolve().parent
    _src35 = (_impl_dir / "spawn.py").read_text()
    _ensure_seg = _src35[_src35.index("def ensure_watcher"):_src35.index("def cmd_spawn")]
    _src35p = (_impl_dir / "paths.py").read_text()
    _survive_ok = ("_pid_is_our_watcher(pid, pane)" in _ensure_seg
                   and "/proc/" in _src35p[_src35p.index("def _pid_is_our_watcher"):
                                           _src35p.index("def watcher_dead")])
    check("ensure_watcher sleep(0.6) outside flock (stub lock/sleep order recording)",
          ensure_result == "watcher started (pid 999001)" and ensure_pid_text == "999001"
          and _ev_kinds == ["flock", "spawn", "sleep"] and ensure_free.get("free") is True
          and _survive_ok,
          f"result={ensure_result!r} events={_ev_kinds} lock_free_during_sleep={ensure_free} "
          f"cmdline_survival_present={_survive_ok}")

    # 36. P2-6 doctor bounded tail: _tail_lines helper exact on a >200-line
    #     fixture, doctor subscription semantics over the last 200 only
    #     (in -> OK, absent/early-only/missing -> WARN), no LOG.read_text in doctor.
    tail_fixture = paths.TMP / "herdr-watch.selftest-tail.log"
    def _tail_fixture(marker_line):
        lines = []
        for i in range(1, 501):
            lines.append("[w9:pSelf] subscribed to w9:p2" if i == marker_line else f"line {i}")
        tail_fixture.write_text("\n".join(lines) + "\n")
    _tail_fixture(450)
    tail_lines = paths._tail_lines(tail_fixture, 200)
    tail_helper_ok = (len(tail_lines) == 200 and tail_lines[0] == "line 301"
                      and tail_lines[-1] == "line 500"
                      and any("[w9:pSelf] subscribed to" in line for line in tail_lines)
                      and paths._tail_lines(tail_fixture, 0) == [])
    _src36 = (Path(__file__).resolve().parent / "status_doctor.py").read_text()
    _doctor_seg = _src36[_src36.index("def cmd_doctor"):]
    tail_grep_ok = "LOG.read_text" not in _doctor_seg and "paths._tail_lines(paths.LOG" in _doctor_seg

    tail_real = _cap((paths, "caller_role"), (paths, "self_pane"), (paths, "self_ws"),
                     (paths, "read_pid"), (paths, "watcher_dead"), (paths, "pid_alive"),
                     (paths, "agent_rows"), (registry, "load_registry"), (paths, "read_allow"),
                     (paths, "resolve_root"), (paths, "LOG"))
    try:
        _doctor_stubs("worker")
        paths.LOG = tail_fixture
        _doctor_tail_run = lambda: _capout(lambda: status_doctor.cmd_doctor(None))[1]
        _tail_fixture(450)  # in last 200
        tail_doc_in = _doctor_tail_run()
        _tail_fixture(10)  # subscription only before the last 200
        tail_doc_early = _doctor_tail_run()
        paths.LOG = paths.TMP / "herdr-watch.selftest-tail-missing.log"
        tail_doc_missing = _doctor_tail_run()
    finally:
        _uncap(tail_real)
        tail_fixture.unlink(missing_ok=True)
    _tail_label = "watcher log has a subscription for w9:pSelf"
    check("doctor-tail: bounded last-200 (in-last200 detected; absent/OSError warned; helper exact)",
          tail_helper_ok and tail_grep_ok
          and f"OK   {_tail_label}" in tail_doc_in
          and f"WARN {_tail_label}" in tail_doc_early
          and f"WARN {_tail_label}" in tail_doc_missing,
          f"helper_first={tail_lines[0] if tail_lines else None!r} helper_n={len(tail_lines)} "
          f"grep_no_full_read={tail_grep_ok} in_ok={f'OK   {_tail_label}' in tail_doc_in} "
          f"early_warn={f'WARN {_tail_label}' in tail_doc_early} "
          f"missing_warn={f'WARN {_tail_label}' in tail_doc_missing}")

    # 37. P2-3 doctor shared-shell-rule hash WARN (never FAIL): real SKILL.md
    #     -> OK; a mutated temp copy -> WARN naming it. Helper-level plus full
    #     doctor runs under stubbed pane/registry globals.
    shell_real_hashes, shell_real_bad = status_doctor._shell_block_state(paths.SKILL)
    shell_tmp = paths.TMP / "selftest-shell-skill"
    shutil.rmtree(shell_tmp, ignore_errors=True)
    shell_tmp.mkdir(parents=True, exist_ok=True)
    _skill_text = (paths.SKILL / "SKILL.md").read_text()
    _sh_start = _skill_text.index("1. **Shell reads.**")
    _sh_nxt = _skill_text.find("\n2. ", _sh_start)
    _sh_end = _sh_nxt if _sh_nxt >= 0 else len(_skill_text)
    (shell_tmp / "SKILL.md").write_text(_skill_text[:_sh_start] + _skill_text[_sh_end + 1:])
    shell_mut_hashes, shell_mut_bad = status_doctor._shell_block_state(shell_tmp)

    shell_real_globals = _cap((paths, "caller_role"), (paths, "self_pane"), (paths, "self_ws"),
                              (paths, "read_pid"), (paths, "watcher_dead"), (paths, "pid_alive"),
                              (paths, "agent_rows"), (registry, "load_registry"), (paths, "read_allow"),
                              (paths, "resolve_root"))
    shell_skill_real = paths.SKILL
    try:
        _doctor_stubs("worker")
        def _doctor_shell_run(skill_root):
            paths.SKILL = skill_root
            return _capout(lambda: status_doctor.cmd_doctor(None))[1]
        shell_doc_real = _doctor_shell_run(shell_skill_real)
        shell_doc_mut = _doctor_shell_run(shell_tmp)
    finally:
        _uncap(shell_real_globals)
        paths.SKILL = shell_skill_real
        shutil.rmtree(shell_tmp, ignore_errors=True)
    check("doctor shared shell rule: real SKILL.md -> OK; missing-rule copy -> WARN names it",
          len(shell_real_hashes) == 1 and shell_real_bad == []
          and shell_mut_hashes == {} and shell_mut_bad == ["SKILL"]
          and "OK   shared shell rule present in SKILL.md" in shell_doc_real
          and "WARN shared shell rule present in SKILL.md: SKILL missing" in shell_doc_mut
          and "FAIL shared shell" not in shell_doc_real + shell_doc_mut,
          f"real_bad={shell_real_bad} mut_bad={shell_mut_bad} "
          f"real_hash={next(iter(shell_real_hashes.values()), '')[:8]} "
          f"doc_real_ok={'OK   shared shell rule present in SKILL.md' in shell_doc_real} "
          f"doc_mut_warn={'WARN shared shell rule present in SKILL.md: SKILL missing' in shell_doc_mut}")

    # 38. P2-6 prune-dedupe evidence: manual cmd_prune capture vs the
    #     sweep_idle Namespace capture (S6 pattern, section 23 stubs reused)
    #     run through real cmd_prune, on the same fake 2-workspace rows.
    def _orphans38(text):
        slugs = set()
        in_orph = False
        for line in text.splitlines():
            if line.startswith("orphan families"):
                in_orph = True
                continue
            if in_orph:
                if line.startswith("  --apply"):
                    break
                if line.startswith("  ") and line.strip():
                    slugs.add(line.strip().split()[0])
                elif line.strip():
                    break
        return slugs

    rows38 = [_row("worker-alpha", "w9:pA1", "sid-alpha", ws="ws-a"),
              _row("worker-beta", "w9:pB1", "sid-beta", ws="ws-b"),
              _row("worker-gamma", "w9:pG1", "sid-gamma", "working", ws="ws-a")]
    try:
        prune_setup(rows38, rows38, ws_value="ws-a")
        manual_scoped38 = _orphans38(_capout(lambda: prune.cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                         idle_hours=2.0, all_workspaces=False)))[1])
        prune_setup(rows38, rows38, ws_value="ws-a")
        manual_global38 = _orphans38(_capout(lambda: prune.cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                         idle_hours=2.0, all_workspaces=True)))[1])

        captured38: list = []

        def _capturing38(ns):
            captured38.append(ns)
            return 0

        _prune38_saved = _set([(prune, "cmd_prune", _capturing38)])
        try:
            prune.sweep_idle("ws-a")
            prune.sweep_idle("")
        finally:
            _uncap(_prune38_saved)
        prune_setup(rows38, rows38, ws_value="ws-a")
        sweep_scoped38 = _orphans38(_capout(lambda: prune.cmd_prune(captured38[0]))[1])
        prune_setup(rows38, rows38, ws_value="ws-a")
        sweep_global38 = _orphans38(_capout(lambda: prune.cmd_prune(captured38[1]))[1])
        dedupe_ok38 = (manual_scoped38 == sweep_scoped38 == {"alpha"}
                       and manual_global38 == sweep_global38 == {"alpha", "beta"}
                       and [(c.workspace, c.all_workspaces) for c in captured38]
                       == [("ws-a", False), ("", True)])
    finally:
        _uncap(prune_real)
        shutil.rmtree(prune_tmp, ignore_errors=True)
    check("prune dedupe evidence: manual capture == sweep_idle-Namespace capture orphans on same fake 2-ws rows",
          dedupe_ok38,
          f"manual_scoped={sorted(manual_scoped38)} sweep_scoped={sorted(sweep_scoped38)} "
          f"manual_global={sorted(manual_global38)} sweep_global={sorted(sweep_global38)} "
          f"captured={[(c.workspace, c.all_workspaces) for c in captured38]}")

    # 39. wakefix D1: two-watcher scoping. Empty allow admits/subscribes to
    # nobody but self; a non-empty allow is unchanged. (Spawn appends only
    # to the spawner's list: see the extended spawn check in section 26.)
    wf_agents = [
        {"pane_id": "w9:wfA", "name": "foreman-wfa", "agent_status": "idle", "workspace_id": "w9"},
        {"pane_id": "w9:wfA1", "name": "worker-wfa", "agent_status": "working", "workspace_id": "w9"},
        {"pane_id": "w9:sib1", "name": "worker-sib", "agent_status": "working", "workspace_id": "w9"},
        {"pane_id": "w9:wfB", "name": "foreman-wfb", "agent_status": "idle", "workspace_id": "w9"},
        {"pane_id": "w9:wfB1", "name": "worker-wfb", "agent_status": "working", "workspace_id": "w9"},
    ]
    wf_real_herdr = paths.herdr_json
    paths.herdr_json = lambda *a, **k: {"result": {"snapshot": {"agents": wf_agents}}}
    try:
        wf_a = watcher_mod.Watcher("w9:wfA", "w9", allow=["w9:wfA1"])
        wf_a.state_path = paths.TMP / "herdr-watch-state.selftest-wakefix-a.json"
        wf_a.inbox_path = paths.TMP / "wake-inbox.selftest-wakefix-a.md"
        wf_a.inbox_path.unlink(missing_ok=True)
        wf_a.meter_path = paths.TMP / "meter.selftest-wakefix-a.jsonl"
        wf_a.meter_path.unlink(missing_ok=True)
        wf_a.refresh()
        check("wakefix D1: non-empty allow admits only listed child + self",
              sorted(wf_a.panes) == ["w9:wfA", "w9:wfA1"] and wf_a.watched_ids() == ["w9:wfA1"],
              f"panes={sorted(wf_a.panes)} watched={wf_a.watched_ids()}")
        wf_b = watcher_mod.Watcher("w9:wfB", "w9", allow=[])
        wf_b.state_path = paths.TMP / "herdr-watch-state.selftest-wakefix-b.json"
        wf_b.inbox_path = paths.TMP / "wake-inbox.selftest-wakefix-b.md"
        wf_b.inbox_path.unlink(missing_ok=True)
        wf_b.meter_path = paths.TMP / "meter.selftest-wakefix-b.jsonl"
        wf_b.meter_path.unlink(missing_ok=True)
        wf_b.refresh()
        check("wakefix D1: empty allow admits/subscribes to no sibling panes",
              sorted(wf_b.panes) == ["w9:wfB"] and wf_b.watched_ids() == [],
              f"panes={sorted(wf_b.panes)} watched={wf_b.watched_ids()}")
        wf_b.panes["w9:sib1"] = {"name": "worker-sib", "status": "working", "named": True}
        check("wakefix D1: watched_ids re-checks allow (stale sibling not subscribed)",
              wf_b.watched_ids() == [], f"watched={wf_b.watched_ids()}")
        # D1 tick-level: tick reloads allow from the list file, reconcile ->
        # _refresh drops disallowed retained panes from self.panes itself
        # (merged excludes them), so settle/GONE consumers never see them.
        wf_subs: list = []

        def wf_stub_subscribe(wref):
            def _go():
                wf_subs.append((wref.pane, wref.watched_ids()))
                wref.subscribed = wref.watched_ids()
            return _go

        paths.list_file("w9:wfA").parent.mkdir(parents=True, exist_ok=True)
        paths.list_file("w9:wfA").write_text("w9:wfA1\n")
        paths.list_file("w9:wfB").write_text("")
        wf_a.subscribe = wf_stub_subscribe(wf_a)
        wf_b.subscribe = wf_stub_subscribe(wf_b)
        wf_b.subscribed = ["w9:sib1"]
        wf_a.tick()
        wf_b.tick()
        check("wakefix D1: tick two-watcher panes clean (sibling dropped, listed child kept)",
              sorted(wf_a.panes) == ["w9:wfA", "w9:wfA1"]
              and wf_a.watched_ids() == ["w9:wfA1"] and wf_a.subscribed == ["w9:wfA1"]
              and sorted(wf_b.panes) == ["w9:wfB"] and wf_b.watched_ids() == []
              and wf_b.subscribed == [] and ("w9:wfB", []) in wf_subs,
              f"a_panes={sorted(wf_a.panes)} a_sub={wf_a.subscribed} "
              f"b_panes={sorted(wf_b.panes)} b_sub={wf_b.subscribed} subs={wf_subs}")
        # D2 integration: watcher constructed from its list file alone (no
        # hand-set allow); empty file admits self only. Then the spawn
        # append (cmd_spawn :859-860 shape) is picked up by the live
        # watcher's next tick reload with no hand-set allow.
        paths.list_file("w9:wfB").write_text("")
        wf_live = watcher_mod.Watcher("w9:wfB", "w9")
        wf_live.state_path = paths.TMP / "herdr-watch-state.selftest-wakefix-live.json"
        wf_live.inbox_path = paths.TMP / "wake-inbox.selftest-wakefix-live.md"
        wf_live.inbox_path.unlink(missing_ok=True)
        wf_live.meter_path = paths.TMP / "meter.selftest-wakefix-live.jsonl"
        wf_live.meter_path.unlink(missing_ok=True)
        wf_live.refresh()
        check("wakefix D2: watcher from empty list file admits self only (no hand-set allow)",
              wf_live.allow == [] and sorted(wf_live.panes) == ["w9:wfB"]
              and wf_live.watched_ids() == [],
              f"allow={wf_live.allow} panes={sorted(wf_live.panes)} watched={wf_live.watched_ids()}")
        wf_live.subscribe = wf_stub_subscribe(wf_live)
        with paths.list_file("w9:wfB").open("a") as wf_handle:
            wf_handle.write("w9:wfB1\n")
        wf_live.tick()
        check("wakefix D2: spawn append -> live watcher tick admits child (no hand-set allow)",
              wf_live.allow == ["w9:wfB1"] and "w9:wfB1" in wf_live.panes
              and wf_live.watched_ids() == ["w9:wfB1"] and wf_live.subscribed == ["w9:wfB1"],
              f"allow={wf_live.allow} panes={sorted(wf_live.panes)} sub={wf_live.subscribed}")
        paths.list_file("w9:wfA").unlink(missing_ok=True)
        paths.list_file("w9:wfB").unlink(missing_ok=True)
    finally:
        paths.herdr_json = wf_real_herdr

    # 39b. wakefix D2: announced only after a proved delivery. A working own
    # pane defers unannounced to the outbox; idle + seq proof announces once;
    # status transition also proves; error envelope / no proof do not.
    wf_seq = {"foreman-wfd": 10}
    wf_d, _wf_box = fake_watcher("wakefix-d", wf_seq, {}, pane_id="w9:wfD", allow=["w9:wfD1"],
                                  proof_wait_s=0.3, meter=True, refresh="none", deliver="keep",
                                  coalesce=None, hold_max=None)
    wf_d.panes = {"w9:wfD": _pane("foreman-wfd", "working"), "w9:wfD1": _pane("worker-wfd")}
    wf_prompts: list = []
    wf_mode = {"kind": "ok"}

    wf_run = _fake_run(wf_prompts,
                       stdout=lambda cmd: '{"error": {"message": "agent_blocked"}}' if wf_mode["kind"] == "error" else '{"result": {"agent": {"pane_id": "w9:wfD"}}}',
                       effect=lambda cmd: wf_seq.__setitem__("foreman-wfd", wf_seq.get("foreman-wfd", 10) + 1) if wf_mode["kind"] == "seq" else None)

    wf_real_run = paths.run
    paths.run = wf_run
    (paths.OUT / "worker-wfd.md").write_text("status: done\nDid the wakefix delivery work.\n")
    wf_d.enqueue("worker-wfd", "done")  # buffered: own pane working
    wf_d.flush()  # hold-expiry attempt while own pane still working
    check("wakefix D2: busy target stays unannounced + queued, no prompt sent",
          not wf_prompts and "worker-wfd" not in wf_d.announced and len(wf_d.outbox) == 1,
          f"prompts={len(wf_prompts)} outbox={len(wf_d.outbox)} announced={wf_d.announced}")
    wf_mode["kind"] = "seq"
    wf_d.panes["w9:wfD"]["status"] = "idle"
    if wf_d.outbox:
        wf_d.outbox[0]["next"] = 0.0
    wf_d.drain_outbox()
    check("wakefix D2: idle delivery with seq proof announces exactly once",
          len(wf_prompts) == 1 and not wf_d.outbox
          and wf_d.announced.get("worker-wfd") == wf_d.report_head("worker-wfd")["mtime"],
          f"prompts={len(wf_prompts)} announced={wf_d.announced}")
    wf_mode["kind"] = "ok"
    wf_calls = {"n": 0}

    def wf_status_refresh():
        wf_calls["n"] += 1  # call 1 = _deliver entry refresh (keep idle); polls flip
        if wf_calls["n"] > 1:
            wf_d.panes["w9:wfD"]["status"] = "working"

    wf_d.refresh = wf_status_refresh
    wf_d.panes["w9:wfD"]["status"] = "idle"
    wf_before = len(wf_prompts)
    wf_status_ok = wf_d._deliver("wake status proof")
    check("wakefix D2: clean prompt with status-transition proof delivers",
          wf_status_ok == "delivered" and len(wf_prompts) == wf_before + 1,
          f"ok={wf_status_ok} prompts={len(wf_prompts) - wf_before}")
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"]["status"] = "idle"
    wf_mode["kind"] = "error"
    wf_before = len(wf_prompts)
    wf_error_ok = wf_d._deliver("wake error")
    check("wakefix D2: prompt error-envelope fails (existing 2-attempt policy)",
          wf_error_ok == "failed" and len(wf_prompts) == wf_before + 2,
          f"ok={wf_error_ok} prompts={len(wf_prompts) - wf_before}")
    wf_mode["kind"] = "ok"
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"]["status"] = "idle"
    wf_before = len(wf_prompts)
    wf_unproven_ok = wf_d._deliver("wake unproven")
    check("wakefix D2: clean prompt without turn proof is not delivered, one prompt",
          wf_unproven_ok == "failed" and len(wf_prompts) == wf_before + 1,
          f"ok={wf_unproven_ok} prompts={len(wf_prompts) - wf_before}")
    # B2: cached snapshot says idle, but the _deliver entry refresh flips
    # own to working -> no prompt, False, flush queues it unannounced.
    (paths.OUT / "worker-wfd.md").write_text("status: done\nDid the wakefix delivery work.\n")
    wf_d.announced.pop("worker-wfd", None)
    wf_d.outbox.clear()
    wf_mode["kind"] = "ok"
    wf_d.panes = {"w9:wfD": _pane("foreman-wfd"), "w9:wfD1": _pane("worker-wfd")}
    wf_d.refresh = lambda: wf_d.panes["w9:wfD"].update(status="working")
    wf_before = len(wf_prompts)
    wf_d.enqueue("worker-wfd", "done")
    check("wakefix B2: stale-idle snapshot, entry refresh working -> no prompt, queued unannounced",
          len(wf_prompts) == wf_before and len(wf_d.outbox) == 1
          and "worker-wfd" not in wf_d.announced,
          f"prompts={len(wf_prompts) - wf_before} outbox={len(wf_d.outbox)} announced={wf_d.announced}")
    # B1: own pane absent/unknown at _deliver; refresh stub flips it to
    # working (the clean-envelope stub is installed but must not be called)
    # -> False, zero prompts, zero announced, outbox entry retained.
    wf_d.announced.pop("worker-wfd", None)
    wf_d.outbox.clear()
    wf_mode["kind"] = "ok"
    wf_d.panes.pop("w9:wfD", None)

    def wf_absent_refresh():
        wf_d.panes["w9:wfD"] = {"name": "foreman-wfd", "status": "working", "named": True}

    wf_d.refresh = wf_absent_refresh
    wf_before = len(wf_prompts)
    wf_d.enqueue("worker-wfd", "done")
    check("wakefix B1: absent own pane, refresh flips working -> False, no prompt, retained unannounced",
          len(wf_prompts) == wf_before and len(wf_d.outbox) == 1
          and "worker-wfd" not in wf_d.announced,
          f"prompts={len(wf_prompts) - wf_before} outbox={len(wf_d.outbox)} announced={wf_d.announced}")
    # D6: direct _deliver while working (clean envelope installed) -> False, 0 prompts.
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"] = {"name": "foreman-wfd", "status": "working", "named": True}
    wf_mode["kind"] = "ok"
    wf_before = len(wf_prompts)
    wf_direct_ok = wf_d._deliver("wake direct busy")
    check("wakefix D6: direct _deliver while working -> busy, zero prompts",
          wf_direct_ok == "busy" and len(wf_prompts) == wf_before,
          f"ok={wf_direct_ok} prompts={len(wf_prompts) - wf_before}")
    # D3: blocked settle flushes at once (enqueue bypass), but _deliver=False
    # on own-working must queue unannounced (flush outbox path), then a later
    # idle drain announces exactly once.
    (paths.OUT / "worker-wfd.md").write_text("status: done\nDid the wakefix delivery work.\n")
    wf_d.announced.pop("worker-wfd", None)
    wf_d.outbox.clear()
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"] = {"name": "foreman-wfd", "status": "working", "named": True}
    wf_mode["kind"] = "ok"
    wf_before = len(wf_prompts)
    wf_d.enqueue("worker-wfd", "blocked")
    wf_blocked_queued = (len(wf_prompts) == wf_before and len(wf_d.outbox) == 1
                         and "worker-wfd" not in wf_d.announced)
    wf_d.panes["w9:wfD"]["status"] = "idle"
    wf_mode["kind"] = "seq"
    if wf_d.outbox:
        wf_d.outbox[0]["next"] = 0.0
    wf_before = len(wf_prompts)
    wf_d.drain_outbox()
    check("wakefix D3: blocked settle while own working queued unannounced, idle drain announces once",
          wf_blocked_queued and len(wf_prompts) == wf_before + 1 and not wf_d.outbox
          and wf_d.announced.get("worker-wfd") == wf_d.report_head("worker-wfd")["mtime"],
          f"queued={wf_blocked_queued} prompts={len(wf_prompts) - wf_before} announced={wf_d.announced}")
    # D4 (merged): two due entries join one prompt; an unproven False counts
    # both entries ([1,1]) in a single proof poll, order preserved.
    wf_d.announced.pop("worker-wfd", None)
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"] = {"name": "foreman-wfd", "status": "idle", "named": True}
    wf_mode["kind"] = "ok"
    wf_d.outbox = [{"message": "wake drain first", "announced": [], "attempts": 0, "next": 0.0,
                    "enq_wall": time.time()},
                   {"message": "wake drain second", "announced": [], "attempts": 0, "next": 0.0,
                    "enq_wall": time.time()}]
    wf_before = len(wf_prompts)
    wf_d.drain_outbox()
    _d4_prompt = wf_prompts[-1][-1] if len(wf_prompts) > wf_before else ""
    check("wakefix D4: merged drain sends one prompt, both due entries counted [1,1]",
          len(wf_prompts) == wf_before + 1 and len(wf_d.outbox) == 2
          and wf_d.outbox[0]["attempts"] == 1 and wf_d.outbox[1]["attempts"] == 1
          and 0 <= _d4_prompt.find("wake drain first") < _d4_prompt.find("wake drain second"),
          f"prompts={len(wf_prompts) - wf_before} prompt={_d4_prompt!r} "
          f"outbox={[(e['attempts']) for e in wf_d.outbox]}")
    wf_d.outbox.clear()
    paths.run = wf_real_run
    (paths.OUT / "worker-wfd.md").unlink(missing_ok=True)
    wf_d.state_path.unlink(missing_ok=True)
    wf_d.inbox_path.unlink(missing_ok=True)
    wf_d.meter_path.unlink(missing_ok=True)

    # 39c. wakefix D3: verdict-first report never invents status:blocked;
    # HEAD at line 14 (past the old windows) is found in the bounded head.
    wf_hash = "abcdef0123456789abcdef0123456789abcdef01"
    wf_lines = (["verdict: blocked - apply 1 score correction before overall"]
                + [f"detail line {index}" for index in range(2, 14)]
                + [f"HEAD: {wf_hash}", "worktree: /tmp/opencode/wakefix-fixture"])
    (paths.OUT / "worker-wf-verdict.md").write_text("\n".join(wf_lines) + "\n")
    wf_verdict_msg, _wf_verdict_announced = wf_d.compose_wake("worker-wf-verdict", "done")
    check("wakefix D3: verdict-first keeps event status + verdict summary, finds late head/worktree",
          "status: blocked" not in wf_verdict_msg.split("\n")
          and "status: done" in wf_verdict_msg.split("\n")
          and "summary: verdict: blocked - apply 1 score correction before overall" in wf_verdict_msg.split("\n")
          and f"head: {wf_hash}" in wf_verdict_msg
          and "worktree: /tmp/opencode/wakefix-fixture" in wf_verdict_msg,
          wf_verdict_msg.replace("\n", " | "))
    (paths.OUT / "worker-wf-verdict.md").unlink(missing_ok=True)
    (paths.OUT / "worker-wf-missing.md").unlink(missing_ok=True)
    # D5: genuine status line 1 wins (first-match parser); a quoted
    # status:/commit/worktree mid-line at line 20 must not become fields,
    # and no genuine HEAD line exists to be found.
    wf_q_hash = "cafebabe1234567"
    wf_q_lines = (["status: done", "Genuine summary line."]
                  + [f"detail line {index}" for index in range(3, 20)]
                  + [f"quoted review: commit {wf_q_hash} worktree: /tmp/quoted-fixture status: blocked"])
    (paths.OUT / "worker-wf-quoted.md").write_text("\n".join(wf_q_lines) + "\n")
    wf_q_msg, _wf_q_announced = wf_d.compose_wake("worker-wf-quoted", "done")
    check("wakefix D5: quoted status/commit in body ignored, no quoted head/worktree/detail",
          "status: done" in wf_q_msg and "status: blocked" not in wf_q_msg
          and "summary: Genuine summary line." in wf_q_msg
          and wf_q_hash not in wf_q_msg and "/tmp/quoted-fixture" not in wf_q_msg
          and "head:" not in wf_q_msg and "worktree:" not in wf_q_msg
          and "detail line 3" not in wf_q_msg,
          wf_q_msg.replace("\n", " | "))
    (paths.OUT / "worker-wf-quoted.md").unlink(missing_ok=True)
    wf_missing_msg, wf_missing_announced = wf_d.compose_wake("worker-wf-missing", "done")
    check("wakefix D3: missing report still safe (status only, nothing announced)",
          wf_missing_msg.split("\n") == [
              f"[herdr event] worker-wf-missing done - report {paths.OUT / 'worker-wf-missing.md'}",
              "status: done"]
          and not wf_missing_announced, repr(wf_missing_msg))
    (paths.OUT / "worker-wf-newmeta.md").write_text(
        "status: done\n"
        "tree: abcdef1234567\n"
        "evidence: meta evidence line\n"
        "log: /tmp/opencode/worker-wf-newmeta.log\n"
        "Genuine summary after new metadata.\n")
    wf_newmeta_msg, _wf_newmeta_announced = wf_d.compose_wake("worker-wf-newmeta", "done")
    check("wakefix D3: fallback summary skips tree/evidence/log metadata, fields extracted",
          "summary: Genuine summary after new metadata." in wf_newmeta_msg.split("\n")
          and "tree: abcdef1234567" in wf_newmeta_msg.split("\n")
          and "evidence: meta evidence line" in wf_newmeta_msg.split("\n")
          and "log: /tmp/opencode/worker-wf-newmeta.log" in wf_newmeta_msg.split("\n"),
          wf_newmeta_msg.replace("\n", " | "))
    (paths.OUT / "worker-wf-newmeta.md").unlink(missing_ok=True)

    # 40. orqmod lean hardening (a-e): verdict-first, metadata summary skip,
    # worktree token retry/cap, blocker none/fallback, oversize first block.
    (paths.OUT / "worker-orqmod-lean-a.md").write_text(
        "Verdict line shipped after correction.\n"
        "status: blocked - later status must not win\n")
    _lean_a_msg, _ = watcher.compose_wake("worker-orqmod-lean-a", "done")
    check("orqmod lean: a verdict-first summary keeps event status over later status line",
          "status: done" in _lean_a_msg.split("\n")
          and "status: blocked" not in _lean_a_msg.split("\n")
          and "summary: Verdict line shipped after correction." in _lean_a_msg.split("\n"),
          _lean_a_msg.replace("\n", " | "))
    (paths.OUT / "worker-orqmod-lean-a.md").unlink(missing_ok=True)

    (paths.OUT / "worker-orqmod-lean-reg.md").write_text(
        "status: shipped\nSummary text here.\n")
    _lean_reg_msg, _ = watcher.compose_wake("worker-orqmod-lean-reg", "idle")
    check("orqmod lean: status-first report keeps status-line value (regression)",
          "status: shipped" in _lean_reg_msg
          and "summary: Summary text here." in _lean_reg_msg,
          _lean_reg_msg.replace("\n", " | "))
    (paths.OUT / "worker-orqmod-lean-reg.md").unlink(missing_ok=True)

    _lean_b_hash = "0123456789abcdef0123456789abcdef01234567"
    (paths.OUT / "worker-orqmod-lean-b.md").write_text(
        "status: done\n"
        f"head: {_lean_b_hash}\n"
        "tree: 1234567abcdef\n"
        "worktree: /tmp/opencode/orqmod-b-fixture\n"
        "blocker: none\n"
        "evidence: b evidence value\n"
        "log: /tmp/opencode/orqmod-b.log\n"
        "Genuine summary after metadata.\n")
    _lean_b_msg, _ = watcher.compose_wake("worker-orqmod-lean-b", "done")
    check("orqmod lean: b summary picker skips metadata lines, fields still extracted",
          "summary: Genuine summary after metadata." in _lean_b_msg
          and f"head: {_lean_b_hash}" in _lean_b_msg
          and "tree: 1234567abcdef" in _lean_b_msg
          and "worktree: /tmp/opencode/orqmod-b-fixture" in _lean_b_msg
          and "evidence: b evidence value" in _lean_b_msg
          and "log: /tmp/opencode/orqmod-b.log" in _lean_b_msg,
          _lean_b_msg.replace("\n", " | "))
    (paths.OUT / "worker-orqmod-lean-b.md").unlink(missing_ok=True)

    (paths.OUT / "worker-orqmod-lean-s.md").write_text(
        "summary: Explicit first summary.\n"
        "status: blocked - later status must not win\n"
        "tree: abcdef1234567\n"
        "evidence: s evidence\n"
        "log: /tmp/opencode/orqmod-s.log\n")
    _lean_s_msg, _ = watcher.compose_wake("worker-orqmod-lean-s", "done")
    check("orqmod lean: explicit summary verdict-first keeps event status, prefix stripped",
          "status: done" in _lean_s_msg.split("\n")
          and "status: blocked" not in _lean_s_msg.split("\n")
          and "summary: Explicit first summary." in _lean_s_msg.split("\n")
          and "summary: summary:" not in _lean_s_msg
          and "tree: abcdef1234567" in _lean_s_msg.split("\n")
          and "evidence: s evidence" in _lean_s_msg.split("\n")
          and "log: /tmp/opencode/orqmod-s.log" in _lean_s_msg.split("\n"),
          _lean_s_msg.replace("\n", " | "))
    (paths.OUT / "worker-orqmod-lean-s.md").unlink(missing_ok=True)

    (paths.OUT / "worker-orqmod-lean-c.md").write_text(
        "status: done\n"
        "Summary c.\n"
        "worktree: detached /tmp/opencode/orqmod-c-fixture\n")
    _lean_c_msg, _ = watcher.compose_wake("worker-orqmod-lean-c", "done")
    check("orqmod lean: c worktree retries past first token without /",
          "worktree: /tmp/opencode/orqmod-c-fixture" in _lean_c_msg
          and "worktree: detached" not in _lean_c_msg,
          _lean_c_msg.replace("\n", " | "))
    (paths.OUT / "worker-orqmod-lean-c.md").unlink(missing_ok=True)

    _lean_c_long = "/tmp/" + "x" * 200
    (paths.OUT / "worker-orqmod-lean-c-cap.md").write_text(
        "status: done\n"
        "Summary c cap.\n"
        f"worktree: {_lean_c_long}\n")
    _lean_c_cap_msg, _ = watcher.compose_wake("worker-orqmod-lean-c-cap", "done")
    _lean_c_cap_line = next(
        (line for line in _lean_c_cap_msg.split("\n") if line.startswith("worktree: ")), "")
    check("orqmod lean: c worktree capped at 120 chars",
          _lean_c_cap_line == "worktree: " + _lean_c_long[:120],
          f"len={len(_lean_c_cap_line) - len('worktree: ')}")
    (paths.OUT / "worker-orqmod-lean-c-cap.md").unlink(missing_ok=True)

    (paths.OUT / "worker-orqmod-lean-d-none.md").write_text(
        "status: blocked - waiting on the user\n"
        "Stopped at the step.\n"
        "blocker: None\n")
    _lean_d_msg, _ = watcher.compose_wake("worker-orqmod-lean-d-none", "blocked")
    check("orqmod lean: d blocker none suppressed entirely, no fallback",
          not any(line.startswith("blocker:") for line in _lean_d_msg.split("\n"))
          and "status: blocked - waiting on the user" in _lean_d_msg,
          _lean_d_msg.replace("\n", " | "))
    (paths.OUT / "worker-orqmod-lean-d-none.md").unlink(missing_ok=True)

    _lean_d_remainder = "r" * 100
    (paths.OUT / "worker-orqmod-lean-d-fallback.md").write_text(
        f"status: blocked - {_lean_d_remainder}\n"
        "Stopped at the step.\n")
    _lean_df_msg, _ = watcher.compose_wake("worker-orqmod-lean-d-fallback", "blocked")
    check("orqmod lean: d blocker fallback uses untruncated status remainder",
          f"blocker: {_lean_d_remainder}" in _lean_df_msg,
          _lean_df_msg.replace("\n", " | ")[:200])
    (paths.OUT / "worker-orqmod-lean-d-fallback.md").unlink(missing_ok=True)

    _lean_e_real_head = lean.report_head
    _lean_e_path = Path("/tmp") / ("x" * 2000 + ".md")

    def _lean_e_fake_head(name):
        return {"path": _lean_e_path, "bytes": 2048, "mtime": 424242,
                "head": "status: done\nOversize summary.\n"}

    lean.report_head = _lean_e_fake_head
    try:
        _lean_e_msg, _lean_e_announced = watcher.compose_batch(
            [{"name": "worker-orqmod-lean-e", "status": "done"}])
    finally:
        lean.report_head = _lean_e_real_head
    check("orqmod lean: e oversize first batch block truncated to BATCH_CAP, announced",
          0 < len(_lean_e_msg) <= paths.BATCH_CAP
          and _lean_e_msg.startswith("[herdr event] worker-orqmod-lean-e done")
          and _lean_e_announced == [("worker-orqmod-lean-e", 424242)],
          f"len={len(_lean_e_msg)} announced={_lean_e_announced}")

    (paths.OUT / "worker-orqmod-lean-long-token.md").write_text(
        "Long-token verdict line.\nstatus: done\n")
    _lean_lt_msg, _ = watcher.compose_wake("worker-orqmod-lean-long-token", "z" * 100)
    _lean_lt_line = next(
        (line for line in _lean_lt_msg.split("\n") if line.startswith("status: ")), "")
    check("orqmod lean: verdict-first >80-char event token truncated to 80 in status",
          _lean_lt_line == "status: " + "z" * 80,
          f"len={len(_lean_lt_line) - len('status: ')}")
    (paths.OUT / "worker-orqmod-lean-long-token.md").unlink(missing_ok=True)

    # 41. orqmod watcher hardening: subscribed_ids pure scoping + delivery
    # defer-refresh-exception (entry refresh raises -> False, zero prompts,
    # flush retains unannounced; refresh recovers -> drain delivers).
    check("orqmod watcher: subscribed_ids empty allow -> [] (self excluded)",
          watcher_mod.subscribed_ids({"w9:own": {"named": True}, "w9:kid": {"named": True}},
                         [], "w9:own") == [],
          "empty allow must never widen to workspace-all")
    check("orqmod watcher: subscribed_ids own-list allow -> only listed named children",
          watcher_mod.subscribed_ids({"w9:own": {"named": True}, "w9:kid1": {"named": True},
                          "w9:kid2": {"named": True}, "w9:kid3": {"named": False}},
                         ["w9:kid1", "w9:kid3", "w9:own"], "w9:own") == ["w9:kid1"],
          "unlisted kid2 and unnamed kid3 and self excluded")
    check("orqmod watcher: subscribed_ids sibling-family panes not in allow excluded",
          watcher_mod.subscribed_ids({"w9:own": {"named": True}, "w9:ownkid": {"named": True},
                          "w9:sib1": {"named": True}, "w9:sib2": {"named": True}},
                         ["w9:ownkid"], "w9:own") == ["w9:ownkid"],
          "sibling panes present in panes but not in allow excluded")
    _w41_allow = ["w9:kid2", "w9:kid1"]
    _w41_allow_copy = list(_w41_allow)
    _w41_panes = {"w9:own": {"named": True}, "w9:kid1": {"named": True},
                  "w9:kid2": {"named": True}}
    _w41_result = watcher_mod.subscribed_ids(_w41_panes, _w41_allow, "w9:own")
    check("orqmod watcher: subscribed_ids does not mutate allow list object",
          _w41_result == ["w9:kid1", "w9:kid2"] and _w41_allow == _w41_allow_copy
          and _w41_allow is not _w41_allow_copy,
          f"result={_w41_result} allow_after={_w41_allow}")

    w41_seq = {"foreman-w41": 10}
    w41, _w41_box = fake_watcher("orqmod41", w41_seq, {}, pane_id="w9:wf41", allow=["w9:wf41kid"],
                                  proof_wait_s=0.3, meter=True, refresh="keep", deliver="keep",
                                  coalesce=None, hold_max=None)
    w41.panes = {"w9:wf41": _pane("foreman-w41"), "w9:wf41kid": _pane("worker-w41")}
    w41_prompts: list = []

    w41_run = _fake_run(w41_prompts, stdout='{"result": {"agent": {"pane_id": "w9:wf41"}}}',
                        effect=lambda cmd: w41_seq.__setitem__("foreman-w41", w41_seq.get("foreman-w41", 10) + 1))

    def w41_broken_refresh():
        raise paths.OrqError("boom-refresh41")

    w41_real_run = paths.run
    paths.run = w41_run
    (paths.OUT / "worker-w41.md").write_text("status: done\nDid the orqmod watcher delivery work.\n")
    try:
        w41.refresh = w41_broken_refresh
        w41_direct = w41._deliver("wake refreshfail direct")
        check("orqmod watcher: entry refresh raises -> _deliver busy, zero prompts",
              w41_direct == "busy" and not w41_prompts,
              f"direct={w41_direct} prompts={len(w41_prompts)}")
        w41.enqueue("worker-w41", "done")  # flushes at once: no sibling working
        check("orqmod watcher: refresh-failed flush retains 1 unannounced in outbox",
              not w41_prompts and len(w41.outbox) == 1 and w41.announced == {},
              f"prompts={len(w41_prompts)} outbox={len(w41.outbox)} announced={w41.announced}")
        w41.refresh = lambda: None
        if w41.outbox:
            w41.outbox[0]["next"] = 0.0
        w41.drain_outbox()
        check("orqmod watcher: refresh recovers -> drain delivers and announces (retain-not-poison)",
              len(w41_prompts) == 1 and not w41.outbox
              and w41.announced.get("worker-w41") == w41.report_head("worker-w41")["mtime"],
              f"prompts={len(w41_prompts)} outbox={len(w41.outbox)} announced={w41.announced}")
        # Upstream pack52b shape: entry refresh succeeds but leaves own pane
        # absent (cached idle gone) -> defer-unknown, retained unannounced.
        w41.announced.pop("worker-w41", None)
        w41.panes = {"w9:wf41": _pane("foreman-w41"), "w9:wf41kid": _pane("worker-w41")}

        def w41_absent_refresh():
            w41.panes.pop("w9:wf41", None)

        w41.refresh = w41_absent_refresh
        w41_before_absent = len(w41_prompts)
        w41_absent_direct = w41._deliver("wake absent-after-refresh direct")
        w41.enqueue("worker-w41", "done")
        check("orqmod watcher: entry refresh leaves own absent -> _deliver busy, zero prompts, flush retains unannounced",
              w41_absent_direct == "busy" and len(w41_prompts) == w41_before_absent
              and len(w41.outbox) == 1 and "worker-w41" not in w41.announced,
              f"direct={w41_absent_direct} prompts={len(w41_prompts) - w41_before_absent} outbox={len(w41.outbox)} announced={w41.announced}")
        w41.outbox.clear()
        w41.panes = {"w9:wf41": _pane("foreman-w41"), "w9:wf41kid": _pane("worker-w41")}

        def w41_runtime_refresh():
            raise RuntimeError("boom-runtime41")

        w41.refresh = w41_runtime_refresh
        w41.announced.pop("worker-w41", None)
        w41_before_rt = len(w41_prompts)
        w41_runtime_direct = w41._deliver("wake runtime refreshfail direct")
        w41.enqueue("worker-w41", "done")
        check("orqmod watcher: entry refresh raising RuntimeError -> _deliver busy, zero prompts, flush retains unannounced",
              w41_runtime_direct == "busy" and len(w41_prompts) == w41_before_rt
              and len(w41.outbox) == 1 and "worker-w41" not in w41.announced,
              f"direct={w41_runtime_direct} prompts={len(w41_prompts) - w41_before_rt} outbox={len(w41.outbox)} announced={w41.announced}")
    finally:
        paths.run = w41_real_run
        w41.state_path.unlink(missing_ok=True)
        w41.inbox_path.unlink(missing_ok=True)
        w41.meter_path.unlink(missing_ok=True)
        (paths.OUT / "worker-w41.md").unlink(missing_ok=True)

    # 42. R4 _envnum: invalid env (abc on all six knobs, nan on TICK) falls
    #     back to defaults with a stderr warning naming each knob; import
    #     must not crash. Subprocess because constants are import-time.
    _r4_knobs = ("ORQ_TICK_S", "ORQ_SWEEP_S", "HERDR_WATCH_COALESCE_MS",
                 "HERDR_WATCH_QUIET_MS", "HERDR_WATCH_PANE_MISSING_S", "HERDR_WATCH_HOLD_MAX_MS")
    _r4_scripts = Path(__file__).resolve().parent.parent
    _r4_tmp = paths.TMP / "r4-envnum-drill"
    _r4_tmp.mkdir(parents=True, exist_ok=True)
    _r4_code = ("from orq_impl import paths; "
                "print(repr((paths.TICK, paths.SWEEP, paths.COALESCE, paths.QUIET, "
                "paths.PANE_MISSING_GRACE, paths.HOLD_MAX)))")
    _r4_env = dict(os.environ, ORDO_PI_TMP=str(_r4_tmp))
    for _r4_name in _r4_knobs:
        _r4_env[_r4_name] = "abc"
    _r4_proc = subprocess.run([sys.executable, "-c", _r4_code], cwd=str(_r4_scripts),
                              env=_r4_env, capture_output=True, text=True)
    _r4_env_nan = dict(_r4_env)
    for _r4_name in _r4_knobs:
        _r4_env_nan.pop(_r4_name, None)
    _r4_env_nan["ORQ_TICK_S"] = "nan"
    _r4_proc_nan = subprocess.run([sys.executable, "-c", "from orq_impl import paths; print(repr(paths.TICK))"],
                                  cwd=str(_r4_scripts), env=_r4_env_nan, capture_output=True, text=True)
    check("R4 _envnum: invalid abc/nan env falls back to defaults with stderr warnings (subprocess import)",
          _r4_proc.returncode == 0
          and _r4_proc.stdout.strip() == "(10.0, 1800.0, 3.0, 1200.0, 600.0, 120.0)"
          and all(_r4_name in _r4_proc.stderr for _r4_name in _r4_knobs)
          and _r4_proc_nan.returncode == 0
          and _r4_proc_nan.stdout.strip() == "10.0"
          and "ORQ_TICK_S" in _r4_proc_nan.stderr,
          f"rc={_r4_proc.returncode} out={_r4_proc.stdout.strip()!r} "
          f"knobs_named={all(_n in _r4_proc.stderr for _n in _r4_knobs)} "
          f"nan_rc={_r4_proc_nan.returncode} nan_out={_r4_proc_nan.stdout.strip()!r} "
          f"nan_warn={'ORQ_TICK_S' in _r4_proc_nan.stderr}")

    # 43. R5 cmd_watch LOG tail: bounded _tail_lines, no whole-file
    #     LOG.read_text in the cmd_watch segment (source guard, sec36 idiom;
    #     the restart branch needs a live watcher pid/socket to invoke).
    _src43 = (Path(__file__).resolve().parent / "watcher.py").read_text()
    _watcher_seg = _src43[_src43.index("def cmd_watch"):]
    _tail43_missing_path = paths.TMP / "r5-selftest-missing-tail.log"
    _tail43_missing_path.unlink(missing_ok=True)
    _tail43_missing = False
    try:
        paths._tail_lines(_tail43_missing_path, 4)
    except OSError:
        _tail43_missing = True
    check("R5 cmd_watch LOG tail: bounded _tail_lines(paths.LOG, 4), no LOG.read_text in cmd_watch segment",
          "LOG.read_text" not in _watcher_seg and "paths._tail_lines(paths.LOG, 4)" in _watcher_seg
          and _tail43_missing,
          f"has_tail={'paths._tail_lines(paths.LOG, 4)' in _watcher_seg} "
          f"has_read_text={'LOG.read_text' in _watcher_seg} missing_raises_oserror={_tail43_missing}")

    # 44. R7 load_registry: non-dict top-level JSON refuses with OrqError
    #     naming STATE (never {}), and registry_update propagates before
    #     mutate/save so the file bytes survive exactly.
    _r7_state = paths.TMP / "r7-selftest-tasks.json"
    _r7_saved = _cap((paths, "STATE"))
    _r7_results = []
    try:
        paths.STATE = _r7_state
        for _r7_payload in ('[{"a":1}]', '"hello"', '42', 'null'):
            _r7_state.write_text(_r7_payload)
            try:
                registry.load_registry()
                _r7_results.append((_r7_payload, "no-raise", ""))
            except paths.OrqError as _r7_exc:
                _r7_results.append((_r7_payload, "OrqError", str(_r7_exc)))
            except Exception as _r7_exc:
                _r7_results.append((_r7_payload, type(_r7_exc).__name__, str(_r7_exc)))
    finally:
        _uncap(_r7_saved)
        _r7_state.unlink(missing_ok=True)
    check("R7 load_registry: non-dict top-level raises OrqError naming STATE (list/str/int/null)",
          len(_r7_results) == 4
          and all(_kind == "OrqError" and str(_r7_state) in _msg for _p, _kind, _msg in _r7_results),
          f"results={_r7_results!r}")
    _r7_calls = []
    def _r7_mutate(_data):
        _r7_calls.append(_data)
        return True
    _r7_payload_b = '[{"a":1}]'
    _r7_saved_b = _cap((paths, "STATE"))
    _r7_update_exc = ""
    _r7_after = None
    try:
        paths.STATE = _r7_state
        _r7_state.write_text(_r7_payload_b)
        try:
            registry.registry_update(_r7_mutate)
        except paths.OrqError as _r7_exc_b:
            _r7_update_exc = str(_r7_exc_b)
        except Exception as _r7_exc_b:
            _r7_update_exc = f"{type(_r7_exc_b).__name__}: {_r7_exc_b}"
        _r7_after = _r7_state.read_text()
    finally:
        _uncap(_r7_saved_b)
        _r7_state.unlink(missing_ok=True)
    check("R7 registry_update on non-dict: OrqError before mutate, file bytes unchanged (no erase)",
          not _r7_calls and _r7_after == _r7_payload_b and str(_r7_state) in _r7_update_exc,
          f"mutate_calls={len(_r7_calls)} after={_r7_after!r} exc={_r7_update_exc!r}")

    # 45. wakefixv3 repros (added before fixes; each fails at base d329f38):
    # busy tri-state/ceiling, poison dead-letter, batch overflow, family
    # hold scope, rollback flags, meter/delivery instrumentation.
    def wf3_dead_rows(pane_id):
        path = paths.TMP / f"wake-dead.{paths.pane_slug(pane_id)}.jsonl"
        try:
            return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        except (OSError, ValueError):
            return []

    def wf3_unlink_dead(pane_id):
        for _root in (paths.TMP, paths.LEGACY):
            (_root / f"wake-dead.{paths.pane_slug(pane_id)}.jsonl").unlink(missing_ok=True)

    def wf3_env(name, value):
        old = os.environ.get(name)
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
        return old

    def wf3_restore_env(name, old):
        if old is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = old

    # busy: own pane working; drain past old 5-attempt drop, entry kept
    # uncounted; then idle -> delivered exactly once.
    wf3_seq = {"foreman-wf3busy": 10}
    wf3w, _wf3_box = fake_watcher("wf3busy", wf3_seq, {}, pane_id="w9:wf3busy",
                                  allow=["w9:wf3b1"], proof_wait_s=0.3, meter=True,
                                  refresh="none", deliver="keep", coalesce=None, hold_max=None)
    wf3w.panes = {"w9:wf3busy": _pane("foreman-wf3busy", "working"),
                  "w9:wf3b1": _pane("worker-wf3busy")}
    wf3_prompts: list = []
    wf3_mode = {"seq": False}
    wf3_real_run = paths.run
    paths.run = _fake_run(wf3_prompts, stdout='{"result": {"agent": {"pane_id": "w9:wf3busy"}}}',
                          effect=lambda cmd: wf3_seq.__setitem__("foreman-wf3busy", 11)
                          if wf3_mode["seq"] else None)
    try:
        wf3_direct = wf3w._deliver("wake busy direct")
        wf3w.outbox = [{"message": "wake busy worker-wf3busy",
                        "announced": [("worker-wf3busy", 111)], "attempts": 0,
                        "next": 0.0, "enq_wall": time.time()}]
        for _ in range(8):
            if wf3w.outbox:
                wf3w.outbox[0]["next"] = 0.0
            wf3w.drain_outbox()
        wf3_kept = (len(wf3w.outbox) == 1 and wf3w.outbox[0].get("attempts") == 0
                    and wf3w.outbox[0].get("next", 0) > paths.now())
        check("wakefixv3 busy: _deliver tri-state busy, drain keeps entry uncounted past old cap",
              wf3_direct == "busy" and wf3_kept and not wf3_prompts,
              f"direct={wf3_direct!r} outbox={wf3w.outbox} prompts={len(wf3_prompts)}")
        wf3w.panes["w9:wf3busy"]["status"] = "idle"
        wf3_mode["seq"] = True
        if wf3w.outbox:
            wf3w.outbox[0]["next"] = 0.0
        wf3w.drain_outbox()
        check("wakefixv3 busy: idle then delivered exactly once",
              len(wf3_prompts) == 1 and not wf3w.outbox
              and wf3w.announced.get("worker-wf3busy") == 111,
              f"prompts={len(wf3_prompts)} outbox={len(wf3w.outbox)} announced={wf3w.announced}")
    finally:
        paths.run = wf3_real_run
    wf3w.state_path.unlink(missing_ok=True)
    wf3w.inbox_path.unlink(missing_ok=True)
    wf3w.meter_path.unlink(missing_ok=True)

    # busy has no age ceiling: first-enqueued >30min ago + still busy stays queued.
    wf3_unlink_dead("w9:wf3ceil")
    wf3c, _ = fake_watcher("wf3ceil", {"foreman-wf3ceil": 5}, {}, pane_id="w9:wf3ceil",
                           allow=["w9:wf3c1"], proof_wait_s=0.3, meter=True,
                           refresh="none", deliver="keep", coalesce=None, hold_max=None)
    wf3c.panes = {"w9:wf3ceil": _pane("foreman-wf3ceil", "working"),
                  "w9:wf3c1": _pane("worker-wf3ceil")}
    wf3c.outbox = [{"message": "wake ceil worker-wf3ceil",
                    "announced": [("worker-wf3ceil", 222)], "attempts": 0,
                    "next": 0.0, "enq_wall": time.time() - 1801}]
    paths.run = _fake_run([], stdout='{"result": {}}')
    try:
        wf3c.drain_outbox()
    finally:
        paths.run = wf3_real_run
    wf3_dead = wf3_dead_rows("w9:wf3ceil")
    wf3_count = getattr(status_doctor, "dead_letter_count", lambda pane: -1)("w9:wf3ceil")
    check("wakefixv3 busy no ceiling: >30min busy stays queued uncounted, no dead row, count 0",
          wf3_dead == [] and len(wf3c.outbox) == 1 and wf3c.outbox[0].get("attempts") == 0
          and wf3c.outbox[0].get("next", 0) > paths.now() and wf3_count == 0,
          f"dead={wf3_dead} outbox={len(wf3c.outbox)} count={wf3_count}")
    wf3c.state_path.unlink(missing_ok=True)
    wf3c.inbox_path.unlink(missing_ok=True)
    wf3c.meter_path.unlink(missing_ok=True)
    wf3_unlink_dead("w9:wf3ceil")

    # poison cap: real failures reach OUTBOX_MAX_ATTEMPTS -> dead-letter row.
    wf3_unlink_dead("w9:wf3poison")
    wf3p, _ = fake_watcher("wf3poison", {}, {}, pane_id="w9:wf3poison", meter=True)
    wf3p_calls: list[str] = []

    def wf3_fail(message, recipient=None):
        wf3p_calls.append(message)
        return False

    wf3p.deliver = wf3_fail
    wf3p.outbox = [{"message": "poison wake worker-wf3poison",
                    "announced": [("worker-wf3poison", 333)], "attempts": 0,
                    "next": 0.0, "enq_wall": time.time()}]
    for _ in range(6):
        if not wf3p.outbox:
            break
        wf3p.outbox[0]["next"] = 0.0
        wf3p.drain_outbox()
    wf3_pdead = wf3_dead_rows("w9:wf3poison")
    check("wakefixv3 poison cap: max attempts dead-letters a row (not log-only)",
          len(wf3_pdead) == 1 and "poison wake" in str(wf3_pdead[0].get("message"))
          and bool(re.match(r"^wake-id: [0-9a-f]{12}$",
                            str(wf3_pdead[0].get("message", "")).split("\n")[0]))
          and not wf3p.outbox and len(wf3p_calls) == paths.OUTBOX_MAX_ATTEMPTS,
          f"dead={wf3_pdead} calls={len(wf3p_calls)} outbox={len(wf3p.outbox)}")
    wf3p.state_path.unlink(missing_ok=True)
    wf3p.inbox_path.unlink(missing_ok=True)
    wf3p.meter_path.unlink(missing_ok=True)
    wf3_unlink_dead("w9:wf3poison")

    # rollback flag: ORQ_OUTBOX_BUSY_COUNTS=1 makes busy count again.
    wf3_unlink_dead("w9:wf3flag")
    _wf3_old_busy = wf3_env("ORQ_OUTBOX_BUSY_COUNTS", "1")
    wf3f, _ = fake_watcher("wf3flag", {"foreman-wf3flag": 5}, {}, pane_id="w9:wf3flag",
                           allow=["w9:wf3f1"], proof_wait_s=0.3, meter=True,
                           refresh="none", deliver="keep", coalesce=None, hold_max=None)
    wf3f.panes = {"w9:wf3flag": _pane("foreman-wf3flag", "working"),
                  "w9:wf3f1": _pane("worker-wf3flag")}
    wf3f.outbox = [{"message": "wake flag worker-wf3flag",
                    "announced": [("worker-wf3flag", 444)], "attempts": 0,
                    "next": 0.0, "enq_wall": time.time()}]
    paths.run = _fake_run([], stdout='{"result": {}}')
    try:
        for _ in range(6):
            if not wf3f.outbox:
                break
            wf3f.outbox[0]["next"] = 0.0
            wf3f.drain_outbox()
    finally:
        paths.run = wf3_real_run
        wf3_restore_env("ORQ_OUTBOX_BUSY_COUNTS", _wf3_old_busy)
    wf3_fdead = wf3_dead_rows("w9:wf3flag")
    check("wakefixv3 ORQ_OUTBOX_BUSY_COUNTS=1: busy counts again to cap dead-letter",
          not wf3f.outbox and len(wf3_fdead) == 1,
          f"outbox={len(wf3f.outbox)} dead={wf3_fdead}")
    wf3f.state_path.unlink(missing_ok=True)
    wf3f.inbox_path.unlink(missing_ok=True)
    wf3f.meter_path.unlink(missing_ok=True)
    wf3_unlink_dead("w9:wf3flag")

    # batch overflow: six large settles all announce across flush+follow-up,
    # each metered exactly once.
    wf3b, wf3b_sent = fake_watcher("wf3batch", {}, {}, pane_id="w9:wf3batch", meter=True)
    wf3b_names = [f"worker-wf3batch{i}" for i in range(6)]
    for wf3_name in wf3b_names:
        (paths.OUT / f"{wf3_name}.md").write_text("status: done\n" + "z" * 300 + "\n")
    wf3b.pending = {name: {"name": name, "status": "done", "enq_wall": time.time(),
                           "fire_wall": time.time(), "seq": None} for name in wf3b_names}
    wf3b.flush()
    for _ in range(6):
        if not wf3b.pending:
            break
        wf3b.run_timers()
        if wf3b.pending:
            wf3b.flush()
    wf3b_joined = "\n\n".join(wf3b_sent)
    try:
        wf3b_rows = [json.loads(line) for line in wf3b.meter_path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        wf3b_rows = []
    wf3b_counts = {name: sum(1 for row in wf3b_rows
                             if row.get("kind") != "delivery" and row.get("name") == name)
                   for name in wf3b_names}
    check("wakefixv3 batch overflow: six settles all announce, each metered once",
          all(wf3b_joined.count(f"[herdr event] {name} ") == 1 for name in wf3b_names)
          and all(count == 1 for count in wf3b_counts.values()),
          f"sent={len(wf3b_sent)} counts={wf3b_counts} pending={list(wf3b.pending)}")
    for wf3_name in wf3b_names:
        (paths.OUT / f"{wf3_name}.md").unlink(missing_ok=True)
    wf3b.state_path.unlink(missing_ok=True)
    wf3b.inbox_path.unlink(missing_ok=True)
    wf3b.meter_path.unlink(missing_ok=True)

    # hold scope: cross-slug working does not hold a foreman settle;
    # same-family worker still holds then clears; ORQ_HOLD_SCOPE=all holds.
    def wf3_hold_watcher(label, panes):
        w, box = fake_watcher(label, {}, {}, pane_id="w9:wf3hold", meter=True,
                              coalesce=0.05, hold_max=10.0)
        w.panes = {pid: dict(entry) for pid, entry in panes.items()}
        return w, box

    wf3h_cross, wf3h_cross_sent = wf3_hold_watcher(
        "wf3holdcross", {"w9:h1": _pane("foreman-wf3hold", "done"),
                         "w9:h2": _pane("worker-otherzz", "working")})
    wf3h_cross.enqueue("foreman-wf3hold", "done")
    wf3h_cross_sent_n = len(wf3h_cross_sent)
    wf3h_same, wf3h_same_sent = wf3_hold_watcher(
        "wf3holdsame", {"w9:h1": _pane("foreman-wf3hold", "done"),
                        "w9:h2": _pane("worker-wf3hold", "working")})
    wf3h_same.enqueue("foreman-wf3hold", "done")
    wf3h_held_n = len(wf3h_same_sent)
    wf3h_same.panes["w9:h2"]["status"] = "idle"
    wf3h_same.run_timers()
    wf3h_cleared_n = len(wf3h_same_sent)
    _wf3_old_scope = wf3_env("ORQ_HOLD_SCOPE", "all")
    try:
        wf3h_all, wf3h_all_sent = wf3_hold_watcher(
            "wf3holdall", {"w9:h1": _pane("foreman-wf3hold", "done"),
                           "w9:h2": _pane("worker-otherzz", "working")})
        wf3h_all.enqueue("foreman-wf3hold", "done")
        wf3h_all_n = len(wf3h_all_sent)
    finally:
        wf3_restore_env("ORQ_HOLD_SCOPE", _wf3_old_scope)
    check("wakefixv3 hold scope: cross-slug flushes at once, same-family holds then clears, all-scope holds",
          wf3h_cross_sent_n == 1 and wf3h_held_n == 0 and wf3h_cleared_n == 1 and wf3h_all_n == 0,
          f"cross={wf3h_cross_sent_n} held={wf3h_held_n} cleared={wf3h_cleared_n} all={wf3h_all_n}")
    for wf3hw in (wf3h_cross, wf3h_same, wf3h_all):
        wf3hw.state_path.unlink(missing_ok=True)
        wf3hw.inbox_path.unlink(missing_ok=True)
        wf3hw.meter_path.unlink(missing_ok=True)

    # instrumentation: meter row fields, delivery row, seed skips delivery.
    wf3m, wf3m_sent = fake_watcher("wf3meter", {}, {}, pane_id="w9:wf3meter", meter=True)
    (paths.OUT / "worker-wf3meter.md").write_text("status: done\nmeter result\n")
    (paths.OUT / "worker-wf3meter2.md").write_text("status: blocked\nblocked result\n")
    wf3m.pending = {"worker-wf3meter": {"name": "worker-wf3meter", "status": "done",
                                        "enq_wall": time.time(), "fire_wall": time.time(), "seq": None}}
    wf3m.flush()
    wf3m.enqueue("worker-wf3meter2", "blocked")
    try:
        wf3m_rows = [json.loads(line) for line in wf3m.meter_path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        wf3m_rows = []
    wf3m_row = next((r for r in wf3m_rows if r.get("name") == "worker-wf3meter"), {})
    wf3m_row2 = next((r for r in wf3m_rows if r.get("name") == "worker-wf3meter2"), {})
    wf3m_drows = [r for r in wf3m_rows if r.get("kind") == "delivery"]
    wf3m_mtime = wf3m.report_head("worker-wf3meter")["mtime"]
    wf3m_mtime2 = wf3m.report_head("worker-wf3meter2")["mtime"]
    check("wakefixv3 meter row carries batch_size/flush_reason/report_mtime",
          wf3m_row.get("batch_size") == 1 and wf3m_row.get("flush_reason") == "immediate"
          and wf3m_row.get("report_mtime") == wf3m_mtime
          and wf3m_row2.get("flush_reason") == "blocked"
          and wf3m_row2.get("report_mtime") == wf3m_mtime2,
          f"row={wf3m_row} row2={wf3m_row2}")
    check("wakefixv3 delivery row: kind/outcome/attempts, no enq_wall",
          bool(wf3m_drows) and all(r.get("outcome") in ("delivered", "busy", "failed")
                                   and isinstance(r.get("attempts"), int)
                                   and "enq_wall" not in r for r in wf3m_drows),
          f"delivery={wf3m_drows}")
    wf3m_seed = paths.TMP / "meter.selftest-wf3seed.jsonl"
    wf3m_seed.write_text(
        json.dumps({"ts": 100.0, "name": "worker-wf3meter", "status": "done",
                    "seq": 1, "enq_wall": 90.0}) + "\n"
        + json.dumps({"ts": 150.0, "kind": "delivery", "outcome": "delivered",
                      "attempts": 1, "enq_wall": 0.0}) + "\n"
        + json.dumps({"ts": 200.0, "name": "worker-wf3meter", "status": "done",
                      "seq": 2, "enq_wall": 190.0}) + "\n")
    wf3m.meter_path = wf3m_seed
    wf3m._seed_hold_samples()
    check("wakefixv3 seed skips delivery rows (no polluted gap)",
          wf3m.hold_samples == [10.0, 10.0], f"samples={wf3m.hold_samples}")
    wf3m_seed.unlink(missing_ok=True)
    (paths.OUT / "worker-wf3meter.md").unlink(missing_ok=True)
    (paths.OUT / "worker-wf3meter2.md").unlink(missing_ok=True)
    wf3m.state_path.unlink(missing_ok=True)
    wf3m.inbox_path.unlink(missing_ok=True)

    # Review round 2 repros: B1 restart-overflow metered flag, D1 mixed-family
    # immediate gate, D3 meter-loop report_head guard, D4 dead-letter
    # malformed announced, D7 status/doctor dead-letter surfacing.
    # B1: overflow leftovers are saved metered; a fresh watcher loads the
    # state and flushes the follow-up; each settle metered exactly once.
    wf3r_names = [f"worker-wf3restart{i}" for i in range(6)]
    for wf3r_name in wf3r_names:
        (paths.OUT / f"{wf3r_name}.md").write_text("status: done\n" + "z" * 300 + "\n")
    wf3ra, _wf3ra_sent = fake_watcher("wf3restart", {}, {}, pane_id="w9:wf3restart", meter=True)
    wf3ra.pending = {name: {"name": name, "status": "done", "enq_wall": time.time(),
                            "fire_wall": time.time(), "seq": None} for name in wf3r_names}
    wf3ra.flush()
    wf3r_left = sorted(wf3ra.pending)
    wf3rb, _wf3rb_sent = fake_watcher("wf3restart2", {}, {}, pane_id="w9:wf3restart2", meter=True)
    wf3rb.state_path = wf3ra.state_path
    wf3rb.meter_path = wf3ra.meter_path
    wf3rb._load_state()
    wf3rb.last_snapshot_count = 1
    wf3rb.panes = {f"w9:r{i}": _pane(name, "idle") for i, name in enumerate(wf3r_left)}
    wf3rb._validate_restored_pending()
    for _ in range(6):
        if not wf3rb.pending:
            break
        wf3rb.run_timers()
        if wf3rb.pending:
            wf3rb.flush()
    try:
        wf3r_rows = [json.loads(line) for line in wf3ra.meter_path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        wf3r_rows = []
    wf3r_counts = {name: sum(1 for row in wf3r_rows
                             if row.get("kind") != "delivery" and row.get("name") == name)
                   for name in wf3r_names}
    check("B1 restart overflow: leftovers restored after restart metered exactly once each",
          bool(wf3r_left) and all(count == 1 for count in wf3r_counts.values())
          and not wf3rb.pending,
          f"leftovers={wf3r_left} counts={wf3r_counts} pending={list(wf3rb.pending)}")
    for wf3r_name in wf3r_names:
        (paths.OUT / f"{wf3r_name}.md").unlink(missing_ok=True)
    wf3ra.state_path.unlink(missing_ok=True)
    wf3ra.inbox_path.unlink(missing_ok=True)
    wf3rb.inbox_path.unlink(missing_ok=True)
    wf3ra.meter_path.unlink(missing_ok=True)

    # D1: family A held by same-family work; a cross-family settle arriving
    # must not release A's held settle early; both announce when A clears.
    wf3rd, wf3rd_sent = fake_watcher("wf3mixfam", {}, {}, pane_id="w9:wf3mixfam", meter=True,
                                     coalesce=0.05, hold_max=10.0)
    wf3rd.panes = {"w9:m1": _pane("worker-wf3mix", "idle"),
                   "w9:m2": _pane("worker-wf3mix-2", "working"),
                   "w9:m3": _pane("worker-wf3other", "idle")}
    wf3rd.enqueue("worker-wf3mix", "done")
    wf3rd.enqueue("worker-wf3other", "done")
    wf3r_early = len(wf3rd_sent)
    wf3rd.panes["w9:m2"]["status"] = "idle"
    wf3rd.run_timers()
    wf3r_joined = "\n\n".join(wf3rd_sent)
    check("D1 mixed-family gate: cross-family settle does not release held family early; both announce on clear",
          wf3r_early == 0 and len(wf3rd_sent) == 1
          and "[herdr event] worker-wf3mix " in wf3r_joined
          and "[herdr event] worker-wf3other " in wf3r_joined,
          f"early={wf3r_early} sent={len(wf3rd_sent)} pending={list(wf3rd.pending)}")
    wf3rd.state_path.unlink(missing_ok=True)
    wf3rd.inbox_path.unlink(missing_ok=True)
    wf3rd.meter_path.unlink(missing_ok=True)

    # D3: report_head raising in the meter loop (after pending is cleared)
    # must not abort the flush; the settle still delivers, row mtime None.
    wf3re, wf3re_sent = fake_watcher("wf3meterhead", {}, {}, pane_id="w9:wf3meterhead", meter=True)
    wf3re.pending = {"worker-wf3meterhead": {"name": "worker-wf3meterhead", "status": "done",
                                             "enq_wall": time.time(), "fire_wall": time.time(), "seq": None}}

    def wf3r_boom(_name):
        raise OSError("report_head boom (stubbed)")

    wf3re.report_head = wf3r_boom
    wf3r_exc = ""
    try:
        wf3re.flush()
    except Exception as wf3r_error:  # asserted below, not swallowed
        wf3r_exc = f"{type(wf3r_error).__name__}: {wf3r_error}"
    try:
        wf3re_rows = [json.loads(line) for line in wf3re.meter_path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        wf3re_rows = []
    wf3r_row = next((r for r in wf3re_rows if r.get("name") == "worker-wf3meterhead"), {})
    check("D3 meter loop: report_head OSError after pending clear does not abort flush",
          not wf3r_exc and len(wf3re_sent) == 1 and not wf3re.pending
          and wf3r_row.get("report_mtime") is None,
          f"exc={wf3r_exc!r} sent={len(wf3re_sent)} pending={list(wf3re.pending)} row={wf3r_row}")
    wf3re.state_path.unlink(missing_ok=True)
    wf3re.inbox_path.unlink(missing_ok=True)
    wf3re.meter_path.unlink(missing_ok=True)

    # D4: malformed announced pairs in a dead-letter item are skipped and
    # _dead_letter never raises (drain_outbox already popped the head).
    wf3r_dead_pane = "w9:wf3deadfmt"
    wf3_unlink_dead(wf3r_dead_pane)
    wf3rf, _wf3rf_sent = fake_watcher("wf3deadfmt", {}, {}, pane_id=wf3r_dead_pane, meter=True)
    wf3r_exc = ""
    try:
        wf3rf._dead_letter({"message": "fmt wake", "attempts": 2, "enq_wall": 123.0,
                            "announced": [["ok-name", 111], ["bad"], "junk", 42,
                                          ["x", "not-a-number"], ("tup-name", 222), None,
                                          ["ok2", 333.5]]}, "test")
        wf3rf._dead_letter({"message": "fmt wake 2", "announced": None}, "test")
        wf3rf._dead_letter({"message": "fmt wake 3", "announced": "junkstring"}, "test")
    except Exception as wf3r_error:  # asserted below, not swallowed
        wf3r_exc = f"{type(wf3r_error).__name__}: {wf3r_error}"
    wf3r_dead = wf3_dead_rows(wf3r_dead_pane)
    check("D4 dead-letter: malformed announced pairs skipped, never raises out of _dead_letter",
          not wf3r_exc and len(wf3r_dead) == 3
          and wf3r_dead[0].get("announced") == [["ok-name", 111], ["tup-name", 222], ["ok2", 333.5]]
          and wf3r_dead[1].get("announced") == [] and wf3r_dead[2].get("announced") == [],
          f"exc={wf3r_exc!r} dead={wf3r_dead}")
    wf3rf.state_path.unlink(missing_ok=True)
    wf3rf.inbox_path.unlink(missing_ok=True)
    wf3rf.meter_path.unlink(missing_ok=True)
    wf3_unlink_dead(wf3r_dead_pane)

    # D7: seeded wake-dead file surfaces through cmd_status and cmd_doctor
    # (blank lines are not counted).
    wf3r_stat_pane = "w9:pSelf"
    wf3_unlink_dead(wf3r_stat_pane)
    wf3r_dead_path = paths.TMP / f"wake-dead.{paths.pane_slug(wf3r_stat_pane)}.jsonl"
    wf3r_dead_path.parent.mkdir(parents=True, exist_ok=True)
    wf3r_dead_path.write_text('{"ts": 1}\n\n{"ts": 2}\n')
    wf3r_stat_saved = _doctor_stubs("worker")
    try:
        wf3r_status_rc, wf3r_status_out = _capout(lambda: status_doctor.cmd_status(argparse.Namespace()))
        _wf3r_doctor_rc, wf3r_doctor_out = _capout(lambda: status_doctor.cmd_doctor(None))
    finally:
        _uncap(wf3r_stat_saved)
        wf3_unlink_dead(wf3r_stat_pane)
    check("D7 status/doctor surface seeded dead-letter count (blank lines not counted)",
          wf3r_status_rc == 0 and "dead-letter wakes: 2" in wf3r_status_out
          and f"WARN dead-letter wakes for {wf3r_stat_pane}: 2" in wf3r_doctor_out,
          f"status_rc={wf3r_status_rc} doctor_tail={wf3r_doctor_out.strip().splitlines()[-3:] if wf3r_doctor_out.strip() else []}")

    # 38. land: green-ref serial landing against real temp git repos. Retire is
    #     an injected stub (or a patched lifecycle.cmd_retire for the CLI case);
    #     no live pane is ever closed. STATE/refuse_leaf rebind like sec 21.
    land_state = paths.TMP / "tasks.land.json"
    land_real = _cap((paths, "STATE"), (paths, "refuse_leaf"), (paths, "agent_rows"))
    try:
        paths.STATE = land_state
        paths.refuse_leaf = lambda *_a, **_k: None
        paths.agent_rows = lambda *a, **k: []  # default busy seam stays hermetic; B1 test injects busy_fn
        land_state.unlink(missing_ok=True)

        def _land_git(repo, *args):
            return paths.run(["git", "-C", str(repo), *args], timeout=30)

        def _land_head(repo, ref="HEAD"):
            return _land_git(repo, "rev-parse", ref).stdout.strip()

        def _land_make(name, slug, acceptance, *, conflict=False, advance_main=False):
            repo = paths.TMP / name
            shutil.rmtree(repo, ignore_errors=True)
            repo.mkdir(parents=True)
            _git_repo(repo, {"f.txt": "base\n"})
            branch = _land_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
            _land_git(repo, "checkout", "-q", "-b", "feature")
            if conflict:
                (repo / "f.txt").write_text("feature line\n")
            else:
                (repo / "feature.txt").write_text("feature\n")
            _land_git(repo, "add", "-A")
            _land_git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "feature")
            feat = _land_head(repo)
            _land_git(repo, "checkout", "-q", branch)
            if advance_main:
                if conflict:
                    (repo / "f.txt").write_text("main line\n")
                else:
                    (repo / "main.txt").write_text("main advance\n")
                _land_git(repo, "add", "-A")
                _land_git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "main advance")

            def mut(data, repo=repo, slug=slug, acceptance=acceptance):
                data[slug] = {"task": "land selftest", "stage": "working",
                              "worktree": str(repo), "acceptance_cmd": acceptance}
            registry.registry_update(mut)
            assert feat and feat != _land_head(repo) or advance_main
            return repo, feat

        def _land_set_green(repo):
            _land_git(repo, "update-ref", "refs/ordo/green", "HEAD")

        def _land_green(repo):
            proc = _land_git(repo, "rev-parse", "--verify", "-q", "refs/ordo/green^{commit}")
            return proc.stdout.strip() if proc.returncode == 0 else None

        def _land_retire_stub(calls, rc=0, stage_at=None):
            def stub(slug):
                calls.append(slug)
                if stage_at is not None:
                    stage_at.append(registry.load_registry()[slug].get("stage"))
                return rc
            return stub

        def _land_refuse(fn):
            try:
                fn()
                return None
            except paths.OrqError as error:
                return str(error)

        def _land_worktrees(repo):
            return len([line for line in _land_git(repo, "worktree", "list", "--porcelain")
                        .stdout.splitlines() if line.startswith("worktree ")])

        # Green path.
        repo, feat = _land_make("land-green-repo", "landfix", "test -f feature.txt")
        _land_set_green(repo)
        old_green = _land_green(repo)
        calls, stages = [], []
        rc, out = _capout(lambda: land.land_slug(
            "landfix", feat, retire_fn=_land_retire_stub(calls, 0, stages)))
        new_head = _land_head(repo)
        rec = registry.load_registry()["landfix"]
        vrec_land = rec.get("verify") or {}
        logline = _land_git(repo, "log", "-1", "--format=%B").stdout
        check("land: green path ref==new HEAD, trailer, verify.tree/head_pre, shipped-then-retire once",
              rc == 0 and _land_green(repo) == new_head and new_head != old_green
              and "Orq-Slug: landfix" in logline and f"Orq-Source-Commit: {feat}" in logline
              and vrec_land.get("tree") == registry.git_tree(repo)
              and vrec_land.get("head") == new_head and vrec_land.get("head_pre") == old_green
              and vrec_land.get("dirty") is False and vrec_land.get("timed_out") is False
              and rec.get("stage") == "shipped" and calls == ["landfix"] and stages == ["shipped"],
              f"rc={rc} green={_land_green(repo)} head={new_head} verify={vrec_land} calls={calls} stages={stages} out={out.strip()!r}")
        check("land: green print names tree/candidate_tree/shipping",
              f"tree {vrec_land.get('tree')} candidate_tree {vrec_land.get('tree')} shipping {repo}" in out
              and "green" in out and "staged shipped" in out,
              f"out={out.strip()!r}")
        check("land: candidate worktree removed after green", _land_worktrees(repo) == 1,
              f"worktrees={_land_worktrees(repo)}")

        # Red attribution: acceptance fails in candidate, shipping untouched.
        repo, feat = _land_make("land-red-repo", "landredx", "echo oops-red-tail; false")
        _land_set_green(repo)
        before_head, before_green = _land_head(repo), _land_green(repo)
        before_stage = registry.load_registry()["landredx"].get("stage")
        before_bytes = land_state.read_bytes()
        calls = []
        rc, out = _capout(lambda: land.land_slug(
            "landredx", feat, retire_fn=_land_retire_stub(calls)))
        check("land: red acceptance names slug+tail, shipping HEAD/ref/stage bytes untouched, retire 0",
              rc == 1 and "landredx" in out and "oops-red-tail" in out and "RED" in out
              and _land_head(repo) == before_head and _land_green(repo) == before_green
              and registry.load_registry()["landredx"].get("stage") == before_stage
              and land_state.read_bytes() == before_bytes and calls == []
              and _land_worktrees(repo) == 1,
              f"rc={rc} calls={calls} out={out.strip()!r}")

        # Moved-tip refusal.
        repo, feat = _land_make("land-move-repo", "landmove", "true")
        _land_set_green(repo)
        (repo / "moved.txt").write_text("moved\n")
        _land_git(repo, "add", "moved.txt")
        _land_git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "moved")
        before_head, before_green = _land_head(repo), _land_green(repo)
        calls = []
        reason = _land_refuse(lambda: land.land_slug("landmove", feat, retire_fn=_land_retire_stub(calls)))
        check("land: moved-tip refusal (HEAD != green) before any change",
              reason is not None and "moved tip" in reason and calls == []
              and _land_head(repo) == before_head and _land_green(repo) == before_green
              and registry.load_registry()["landmove"].get("stage") == "working",
              f"reason={reason!r} calls={calls}")

        # Dirty-tree refusal.
        repo, feat = _land_make("land-dirty-repo", "landdirty", "true")
        _land_set_green(repo)
        before_head, before_green = _land_head(repo), _land_green(repo)
        (repo / "dirty.txt").write_text("d\n")
        calls = []
        reason = _land_refuse(lambda: land.land_slug("landdirty", feat, retire_fn=_land_retire_stub(calls)))
        (repo / "dirty.txt").unlink(missing_ok=True)
        check("land: dirty shipping tree refusal before any change",
              reason is not None and "dirty" in reason and calls == []
              and _land_head(repo) == before_head and _land_green(repo) == before_green
              and registry.load_registry()["landdirty"].get("stage") == "working",
              f"reason={reason!r} calls={calls}")

        # Merge-conflict red.
        repo, feat = _land_make("land-conflict-repo", "landconflict", "true",
                                conflict=True, advance_main=True)
        _land_set_green(repo)
        before_head, before_green = _land_head(repo), _land_green(repo)
        calls = []
        rc, out = _capout(lambda: land.land_slug(
            "landconflict", feat, retire_fn=_land_retire_stub(calls)))
        check("land: merge-conflict red names slug, shipping untouched, retire 0, candidate removed",
              rc == 1 and "landconflict" in out and "RED" in out
              and _land_head(repo) == before_head and _land_green(repo) == before_green
              and registry.load_registry()["landconflict"].get("stage") == "working"
              and calls == [] and _land_worktrees(repo) == 1,
              f"rc={rc} calls={calls} out={out.strip()!r}")

        # Tree-mismatch stop via the merge_fn seam (land._default_merge wrapper).
        repo, feat = _land_make("land-tamper-repo", "landtamper", "true")
        _land_set_green(repo)
        old_green = _land_green(repo)
        real_merge = land._default_merge

        def tamper_merge(tree, commit_sha, message):
            proc = real_merge(tree, commit_sha, message)
            if proc.returncode == 0 and Path(tree).resolve() == repo.resolve():
                (repo / "tamper.txt").write_text("tamper\n")
                _land_git(repo, "add", "tamper.txt")
                _land_git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "tamper")
            return proc

        calls = []
        rc, out = _capout(lambda: land.land_slug(
            "landtamper", feat, retire_fn=_land_retire_stub(calls), merge_fn=tamper_merge))
        trec = registry.load_registry()["landtamper"]
        check("land: tree-mismatch stop leaves ref/stage/retire untouched (HEAD moved by design)",
              rc == 1 and "TREE MISMATCH" in out and calls == []
              and _land_green(repo) == old_green and trec.get("stage") == "working"
              and "verify" not in trec and _land_head(repo) != old_green,
              f"rc={rc} calls={calls} out={out.strip()!r}")

        # B1: blocked/working family refused before candidate creation (busy_fn seam).
        repo, feat = _land_make("land-block-repo", "landblock", "true")
        _land_set_green(repo)
        before_head, before_green = _land_head(repo), _land_green(repo)
        busy_calls, merge_calls, calls = [], [], []

        def busy_stub(slug):
            busy_calls.append(slug)
            return ["worker-landblock"]

        def counting_merge(tree, commit_sha, message):
            merge_calls.append(str(tree))
            return land._default_merge(tree, commit_sha, message)

        reason = _land_refuse(lambda: land.land_slug(
            "landblock", feat, retire_fn=_land_retire_stub(calls),
            merge_fn=counting_merge, busy_fn=busy_stub))
        check("land B1: blocked family refused before any change (candidate never created, retire 0)",
              reason is not None and "working/blocked" in reason and "worker-landblock" in reason
              and busy_calls == ["landblock"] and merge_calls == [] and calls == []
              and _land_head(repo) == before_head and _land_green(repo) == before_green
              and registry.load_registry()["landblock"].get("stage") == "working"
              and _land_worktrees(repo) == 1,
              f"reason={reason!r} busy={busy_calls} merges={merge_calls} calls={calls}")

        # B1/D1: retire raising becomes loud PARTIAL return 1, never an escaping error.
        repo, feat = _land_make("land-raise-repo", "landraise", "true")
        _land_set_green(repo)
        calls = []

        def raising_retire(slug):
            calls.append(slug)
            raise paths.OrqError("boom retire")

        rc, out = _capout(lambda: land.land_slug(
            "landraise", feat, retire_fn=raising_retire))
        check("land B1/D1: retire exception becomes PARTIAL return 1 (landed+green, stage shipped)",
              rc == 1 and "PARTIAL" in out and "boom retire" in out and calls == ["landraise"]
              and _land_green(repo) == _land_head(repo)
              and registry.load_registry()["landraise"].get("stage") == "shipped",
              f"rc={rc} calls={calls} out={out.strip()!r}")

        # D1: post-shipping-merge failure (write_verify_record) is loud PARTIAL, rc 1.
        repo, feat = _land_make("land-post-repo", "landpost", "true")
        _land_set_green(repo)
        old_green = _land_green(repo)
        calls = []

        def boom_write(slug, **fields):
            raise paths.OrqError("boom write verify")

        saved_write = _set([(verify, "write_verify_record", boom_write)])
        try:
            rc, out = _capout(lambda: land.land_slug(
                "landpost", feat, retire_fn=_land_retire_stub(calls)))
        finally:
            _uncap(saved_write)
        check("land D1: post-merge write failure is PARTIAL naming new HEAD+ref state, return 1",
              rc == 1 and "PARTIAL" in out and _land_head(repo) in out
              and "refs/ordo/green" in out and "manual recovery" in out and calls == []
              and _land_green(repo) == _land_head(repo) and _land_head(repo) != old_green
              and registry.load_registry()["landpost"].get("stage") == "working",
              f"rc={rc} calls={calls} out={out.strip()!r}")

        # D4: shipping-merge failure message names the MERGING state (merge_fn seam fails shipping only).
        repo, feat = _land_make("land-mergefail-repo", "landmergefail", "true")
        _land_set_green(repo)
        before_head, before_green = _land_head(repo), _land_green(repo)
        calls = []
        real_merge_d4 = land._default_merge

        def flaky_merge(tree, commit_sha, message):
            if Path(tree).resolve() == repo.resolve():
                return subprocess.CompletedProcess([], 1, "fake shipping conflict\n", "")
            return real_merge_d4(tree, commit_sha, message)

        rc, out = _capout(lambda: land.land_slug(
            "landmergefail", feat, retire_fn=_land_retire_stub(calls), merge_fn=flaky_merge))
        check("land D4: shipping merge failed message names MERGING + git merge --abort",
              rc == 1 and "MERGING" in out and "git merge --abort" in out and calls == []
              and _land_head(repo) == before_head and _land_green(repo) == before_green
              and registry.load_registry()["landmergefail"].get("stage") == "working",
              f"rc={rc} calls={calls} out={out.strip()!r}")

        # Forged-verify hardening.
        repo, feat = _land_make("land-forge-repo", "landforge", "true")
        f_head, f_tree = _land_head(repo), registry.git_tree(repo)

        def _forge_try_ship():
            try:
                registry.cmd_registry_set(argparse.Namespace(
                    slug="landforge", key="stage", value='"shipped"', force=False))
                return None
            except paths.OrqError as error:
                return str(error)

        def _forge_set(verify_rec):
            def mut(data):
                data["landforge"]["verify"] = verify_rec
                data["landforge"]["stage"] = "working"
            registry.registry_update(mut)

        base_verify = {"cmd": "true", "exit": 0, "timed_out": False, "timeout_s": 600,
                       "head": f_head, "head_pre": f_head, "dirty": False,
                       "sha256": "x", "elapsed_s": 0.1, "ts": paths.iso()}
        reason = _land_refuse(lambda: registry.cmd_registry_set(argparse.Namespace(
            slug="landforge", key="verify", value=json.dumps({"exit": 0}), force=True)))
        check("land: forged-verify (a) registry set verify refused even with --force",
              reason is not None and "verify" in reason
              and registry.load_registry()["landforge"].get("stage") == "working"
              and "verify" not in registry.load_registry()["landforge"],
              f"reason={reason!r}")
        _forge_set(dict(base_verify))  # no tree: hand-written legacy-shaped record
        reason_b = _forge_try_ship()
        check("land: forged-verify (b) missing tree -> shipped gate refused",
              reason_b is not None and "tree" in reason_b, f"reason={reason_b!r}")
        _forge_set({**base_verify, "tree": "0" * 40})
        reason_c = _forge_try_ship()
        check("land: forged-verify (c) tree mismatch -> shipped gate refused",
              reason_c is not None and "tree" in reason_c, f"reason={reason_c!r}")
        _forge_set({**base_verify, "tree": f_tree, "head_pre": "1" * 40})
        reason_d = _forge_try_ship()
        check("land: shipped gate tree equality supersedes head_pre!=head (land record shape)",
              reason_d is None and registry.load_registry()["landforge"].get("stage") == "shipped",
              f"reason={reason_d!r}")

        # init-green: success, exists/dirty/acceptance-fail refusals, CLI shape.
        repo, feat = _land_make("land-init-repo", "landinit", "true")
        rc, out = _capout(lambda: land.init_green("landinit"))
        check("land: init-green success sets ref to shipping HEAD",
              rc == 0 and _land_green(repo) == _land_head(repo), f"rc={rc} out={out.strip()!r}")
        reason = _land_refuse(lambda: land.init_green("landinit"))
        check("land: init-green refuses when ref exists",
              reason is not None and "already exists" in reason
              and _land_green(repo) == _land_head(repo), f"reason={reason!r}")
        repo2, _feat2 = _land_make("land-initcli-repo", "landinit2", "true")
        rc, out = _capout(lambda: cli.main(["land", "--init-green", "landinit2"]))
        check("land: CLI orq land --init-green <slug> sets ref",
              rc == 0 and _land_green(repo2) == _land_head(repo2) and "landinit2" in out,
              f"rc={rc} out={out.strip()!r}")
        repo3, _feat3 = _land_make("land-initdirty-repo", "landinitd", "true")
        (repo3 / "dirty.txt").write_text("d\n")
        reason = _land_refuse(lambda: land.init_green("landinitd"))
        (repo3 / "dirty.txt").unlink(missing_ok=True)
        check("land: init-green refuses when shipping dirty (ref unset)",
              reason is not None and "dirty" in reason and _land_green(repo3) is None,
              f"reason={reason!r}")
        repo4, _feat4 = _land_make("land-initfail-repo", "landinit3", "echo init-nope; false")
        reason = _land_refuse(lambda: land.init_green("landinit3"))
        check("land: init-green refuses when acceptance at HEAD fails (ref unset, tail in refusal)",
              reason is not None and "init-nope" in reason and _land_green(repo4) is None,
              f"reason={reason!r}")
        repo5, _feat5 = _land_make("land-initsdirty-repo", "landinit9", "echo x > dirtied.txt")
        reason = _land_refuse(lambda: land.init_green("landinit9"))
        check("land D3: init-green rechecks clean after acceptance dirties shipping (ref unset)",
              reason is not None and "dirty after" in reason and _land_green(repo5) is None,
              f"reason={reason!r}")
        reason = _land_refuse(lambda: land.cmd_land(argparse.Namespace(
            slug="landinit", commit="HEAD", init_green=True)))
        check("land D6: cmd_land refuses --init-green together with --commit",
              reason is not None and "--init-green" in reason and "--commit" in reason
              and "cannot be combined" in reason, f"reason={reason!r}")

        # Lock-held refusal.
        repo, feat = _land_make("land-lock-repo", "landlock", "true")
        _land_set_green(repo)
        before_head, before_green = _land_head(repo), _land_green(repo)
        lock_handle = (repo / ".git" / "ordo-land.lock").open("a")
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        calls = []
        try:
            reason = _land_refuse(lambda: land.land_slug(
                "landlock", feat, retire_fn=_land_retire_stub(calls)))
        finally:
            lock_handle.close()
        check("land: lock-held refusal before any change",
              reason is not None and "lock held" in reason and calls == []
              and _land_head(repo) == before_head and _land_green(repo) == before_green,
              f"reason={reason!r} calls={calls}")

        # Retire-failed partial.
        repo, feat = _land_make("land-part-repo", "landpart", "true")
        _land_set_green(repo)
        calls = []
        rc, out = _capout(lambda: land.land_slug(
            "landpart", feat, retire_fn=_land_retire_stub(calls, rc=1)))
        check("land: green+retire-failed is PARTIAL exit 1 (ref moved, stage shipped)",
              rc == 1 and "PARTIAL" in out and calls == ["landpart"]
              and _land_green(repo) == _land_head(repo)
              and registry.load_registry()["landpart"].get("stage") == "shipped",
              f"rc={rc} out={out.strip()!r}")

        # CLI land green path with patched lifecycle.cmd_retire.
        repo, feat = _land_make("land-cli-repo", "landcli", "test -f feature.txt")
        _land_set_green(repo)
        cli_calls = []

        def fake_retire(args):
            cli_calls.append((args.target, args.force, args.keep_sessions))
            return 0

        saved_retire = _set([(lifecycle, "cmd_retire", fake_retire)])
        try:
            rc, out = _capout(lambda: cli.main(["land", "landcli", "--commit", feat]))
        finally:
            _uncap(saved_retire)
        check("land: CLI orq land <slug> --commit <ref> green, retire called target/force/keep",
              rc == 0 and cli_calls == [("landcli", False, False)]
              and _land_green(repo) == _land_head(repo)
              and registry.load_registry()["landcli"].get("stage") == "shipped",
              f"rc={rc} calls={cli_calls} out={out.strip()!r}")
    finally:
        _uncap(land_real)

    # 46. wakemerge: merged drain, text-carried wake-id, status <slug>.
    def s46_rows(path):
        try:
            return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        except (OSError, ValueError):
            return []

    def s46_delivery(w):
        return [row for row in s46_rows(w.meter_path) if row.get("kind") == "delivery"]

    def s46_dead(pane_id):
        return s46_rows(paths.TMP / f"wake-dead.{paths.pane_slug(pane_id)}.jsonl")

    def s46_clean(w, pane_id=None):
        w.state_path.unlink(missing_ok=True)
        w.inbox_path.unlink(missing_ok=True)
        w.meter_path.unlink(missing_ok=True)
        if pane_id:
            (paths.TMP / f"wake-dead.{paths.pane_slug(pane_id)}.jsonl").unlink(missing_ok=True)

    def s46_entry(message, announced=None, attempts=0, nxt=0.0, enq=None):
        return {"message": message, "announced": announced or [], "attempts": attempts,
                "next": nxt, "enq_wall": time.time() if enq is None else enq}

    # (a) merged delivered.
    s46a_pane = "w9:s46a"
    s46a, s46a_box = fake_watcher("s46a", {}, {}, pane_id=s46a_pane, meter=True)
    s46a.outbox = [s46_entry("alpha wake one", [("worker-alpha", 111)]),
                   s46_entry("beta wake two", [("worker-beta", 222)])]
    s46a.drain_outbox()
    s46a_del = s46_delivery(s46a)
    check("wakemerge 46a merged delivered: one prompt in order, announced union, one meter row attempts=1",
          len(s46a_box) == 1
          and 0 <= s46a_box[0].find("alpha wake one") < s46a_box[0].find("beta wake two")
          and "repeat of an earlier wake" not in s46a_box[0]
          and s46a.announced.get("worker-alpha") == 111 and s46a.announced.get("worker-beta") == 222
          and not s46a.outbox and len(s46a_del) == 1 and s46a_del[0].get("attempts") == 1
          and s46a_del[0].get("outcome") == "delivered",
          f"prompts={len(s46a_box)} announced={s46a.announced} meter={s46a_del}")
    s46_clean(s46a, s46a_pane)

    # (b) cap: joined length decides; first entry always in, even oversize.
    s46b_pane = "w9:s46b"
    s46b, _s46b_box0 = fake_watcher("s46b", {}, {}, pane_id=s46b_pane, meter=True)
    s46b_box: list = []
    s46b_snap: list = []

    def s46b_deliver(message, recipient=None):
        s46b_box.append(message)
        s46b_snap.append([(e["message"], e.get("attempts")) for e in s46b.outbox])
        return True

    s46b.deliver = s46b_deliver
    s46b.outbox = [s46_entry("A" * 1000, [("worker-capone", 1)]),
                   s46_entry("B" * 1000, [("worker-captwo", 2)])]
    s46b.drain_outbox()
    s46bo, s46bo_box = fake_watcher("s46bo", {}, {}, pane_id="w9:s46bo", meter=True)
    s46bo.outbox = [s46_entry("C" * 1900, [("worker-oversize", 3)])]
    s46bo.drain_outbox()
    check("wakemerge 46b cap: 1000+1000 sends first alone (second untouched at first call), 1900 alone",
          len(s46b_box) == 2 and "A" * 1000 in s46b_box[0] and "B" * 1000 not in s46b_box[0]
          and "B" * 1000 in s46b_box[1]
          and bool(s46b_snap) and len(s46b_snap[0]) == 1 and s46b_snap[0][0][1] == 0
          and "B" * 1000 in s46b_snap[0][0][0]
          and len(s46bo_box) == 1 and "C" * 1900 in s46bo_box[0] and not s46bo.outbox,
          f"prompts={len(s46b_box)},{len(s46bo_box)} snap_attempts="
          f"{s46b_snap[0][0][1] if s46b_snap else None}")
    s46_clean(s46b, s46b_pane)
    s46_clean(s46bo, "w9:s46bo")

    # (c) non-due stops collection.
    s46c_pane = "w9:s46c"
    s46c, s46c_box = fake_watcher("s46c", {}, {}, pane_id=s46c_pane, meter=True)
    s46c.outbox = [s46_entry("nonduestop first", [("worker-ns1", 1)]),
                   s46_entry("nonduestop middle", [("worker-ns2", 2)], nxt=paths.now() + 60),
                   s46_entry("nonduestop third", [("worker-ns3", 3)])]
    s46c.drain_outbox()
    check("wakemerge 46c non-due stops collection: only first sent, rest untouched in order",
          len(s46c_box) == 1 and "nonduestop first" in s46c_box[0]
          and "nonduestop middle" not in s46c_box[0] and "nonduestop third" not in s46c_box[0]
          and len(s46c.outbox) == 2
          and "nonduestop middle" in s46c.outbox[0]["message"]
          and "nonduestop third" in s46c.outbox[1]["message"]
          and [e.get("attempts") for e in s46c.outbox] == [0, 0],
          f"prompts={len(s46c_box)} remaining={[e['message'][:40] for e in s46c.outbox]}")
    s46_clean(s46c, s46c_pane)

    # (d) merged failed: [0,4] -> [1, dead at 5], one meter row attempts=5.
    s46d_pane = "w9:s46d"
    s46d, _s46d0 = fake_watcher("s46d", {}, {}, pane_id=s46d_pane, meter=True)
    s46d_box: list = []

    def s46d_deliver(message, recipient=None):
        s46d_box.append(message)
        return False

    s46d.deliver = s46d_deliver
    s46d.outbox = [s46_entry("failed first wake", [("worker-failone", 1)], attempts=0),
                   s46_entry("failed second wake", [("worker-failtwo", 2)], attempts=4)]
    s46d.drain_outbox()
    s46d_del = s46_delivery(s46d)
    s46d_dead = s46_dead(s46d_pane)
    s46d_delay = s46d.outbox[0]["next"] - paths.now() if s46d.outbox else -1
    check("wakemerge 46d merged failed [0,4]: second dead-letters attempts=5, first survivor, meter attempts=5",
          len(s46d_box) == 1
          and 0 <= s46d_box[0].find("failed first wake") < s46d_box[0].find("failed second wake")
          and len(s46d.outbox) == 1 and s46d.outbox[0].get("attempts") == 1
          and 3.5 < s46d_delay < 6.5
          and len(s46d_dead) == 1 and s46d_dead[0].get("attempts") == 5
          and s46d_dead[0].get("reason") == "max-attempts"
          and "failed second wake" in str(s46d_dead[0].get("message"))
          and len(s46d_del) == 1 and s46d_del[0].get("attempts") == 5
          and s46d_del[0].get("outcome") == "failed",
          f"box={len(s46d_box)} outbox={[(e.get('attempts')) for e in s46d.outbox]} "
          f"delay={s46d_delay:.2f} dead={s46d_dead} meter={s46d_del}")
    s46_clean(s46d, s46d_pane)

    # (e) merged busy, uncounted then counted via env flag.
    s46e_pane = "w9:s46e"
    s46e, _s46e0 = fake_watcher("s46e", {}, {}, pane_id=s46e_pane, meter=True)
    s46e_box: list = []

    def s46e_deliver(message, recipient=None):
        s46e_box.append(message)
        return "busy"

    s46e.deliver = s46e_deliver
    s46e.outbox = [s46_entry("busyunc first", [("worker-bu1", 1)], attempts=0),
                   s46_entry("busyunc second", [("worker-bu2", 2)], attempts=2)]
    s46e.drain_outbox()
    s46e_del = s46_delivery(s46e)
    s46e_delays = [e["next"] - paths.now() for e in s46e.outbox]
    check("wakemerge 46e merged busy uncounted [0,2]: attempts unchanged, nexts +5/+10, meter attempts=2",
          len(s46e_box) == 1 and "busyunc first" in s46e_box[0] and "busyunc second" in s46e_box[0]
          and [e.get("attempts") for e in s46e.outbox] == [0, 2]
          and len(s46e_delays) == 2 and 3.5 < s46e_delays[0] < 6.5 and 8 < s46e_delays[1] < 12
          and len(s46e_del) == 1 and s46e_del[0].get("attempts") == 2
          and s46e_del[0].get("outcome") == "busy",
          f"attempts={[e.get('attempts') for e in s46e.outbox]} delays={s46e_delays} meter={s46e_del}")
    s46_clean(s46e, s46e_pane)
    s46e2_pane = "w9:s46e2"
    s46e2, _s46e20 = fake_watcher("s46e2", {}, {}, pane_id=s46e2_pane, meter=True)
    s46e2.deliver = s46e_deliver
    s46e2.outbox = [s46_entry("busycnt first", [("worker-bc1", 1)], attempts=0),
                    s46_entry("busycnt second", [("worker-bc2", 2)], attempts=2)]
    _s46_old_busy = os.environ.get("ORQ_OUTBOX_BUSY_COUNTS")
    os.environ["ORQ_OUTBOX_BUSY_COUNTS"] = "1"
    try:
        s46e2.drain_outbox()
    finally:
        if _s46_old_busy is None:
            os.environ.pop("ORQ_OUTBOX_BUSY_COUNTS", None)
        else:
            os.environ["ORQ_OUTBOX_BUSY_COUNTS"] = _s46_old_busy
    s46e2_del = s46_delivery(s46e2)
    check("wakemerge 46e merged busy counted (ORQ_OUTBOX_BUSY_COUNTS=1) [0,2] -> [1,3], meter attempts=3",
          [e.get("attempts") for e in s46e2.outbox] == [1, 3]
          and len(s46e2_del) == 1 and s46e2_del[0].get("attempts") == 3
          and s46e2_del[0].get("outcome") == "busy",
          f"attempts={[e.get('attempts') for e in s46e2.outbox]} meter={s46e2_del}")
    s46_clean(s46e2, s46e2_pane)

    # (f) busy-age inside a merged busy set: no age ceiling, both survive.
    s46f_pane = "w9:s46f"
    s46f, _s46f0 = fake_watcher("s46f", {}, {}, pane_id=s46f_pane, meter=True)
    s46f_box: list = []

    def s46f_busy(message, recipient=None):
        s46f_box.append(message)
        return "busy"

    s46f.deliver = s46f_busy
    s46f.outbox = [s46_entry("busyage young", [("worker-young", 1)], attempts=0),
                   s46_entry("busyage old", [("worker-old", 2)], attempts=1, enq=time.time() - 1801)]
    s46f.drain_outbox()
    s46f_dead = s46_dead(s46f_pane)
    check("wakemerge 46f busy age in merged set: old entry survives with young, no busy-age dead row",
          len(s46f_box) == 1 and "busyage young" in s46f_box[0] and "busyage old" in s46f_box[0]
          and len(s46f.outbox) == 2 and "busyage young" in s46f.outbox[0]["message"]
          and "busyage old" in s46f.outbox[1]["message"]
          and [e.get("attempts") for e in s46f.outbox] == [0, 1]
          and s46f_dead == [],
          f"outbox={[e['message'][:40] for e in s46f.outbox]} dead={s46f_dead}")
    s46_clean(s46f, s46f_pane)
    s46f2_pane = "w9:s46f2"
    s46f2, _s46f20 = fake_watcher("s46f2", {}, {}, pane_id=s46f2_pane, meter=True)
    s46f2_box: list = []
    s46f2_calls = {"n": 0}

    def s46f2_deliver(message, recipient=None):
        s46f2_box.append(message)
        s46f2_calls["n"] += 1
        return "busy" if s46f2_calls["n"] == 1 else True

    s46f2.deliver = s46f2_deliver
    # Cap separates the third entry from the old pair's prompt (800+800 fit,
    # +300 would exceed BATCH_CAP), so it is collected on the continue pass.
    s46f2.outbox = [s46_entry("busyall oldone " + "x" * 800, [("worker-bo1", 1)], enq=time.time() - 1801),
                    s46_entry("busyall oldtwo " + "x" * 800, [("worker-bo2", 2)], enq=time.time() - 1801),
                    s46_entry("busyall third " + "y" * 300, [("worker-bthird", 9)])]
    s46f2.drain_outbox()
    s46f2_first = (len(s46f2_box), len(s46f2.outbox), [e.get("attempts") for e in s46f2.outbox])
    for entry in s46f2.outbox:
        entry["next"] = 0.0
    s46f2.drain_outbox()
    s46f2_dead = s46_dead(s46f2_pane)
    check("wakemerge 46f2 all-old busy pair survives first busy drain, delivers on next non-busy drain (cap splits third)",
          s46f2_first == (1, 3, [0, 0, 0])
          and len(s46f2_box) == 3
          and "busyall third" not in s46f2_box[0] and "busyall third" in s46f2_box[2]
          and s46f2.announced.get("worker-bo1") == 1 and s46f2.announced.get("worker-bo2") == 2
          and s46f2.announced.get("worker-bthird") == 9
          and not s46f2.outbox and s46f2_dead == [],
          f"first={s46f2_first} prompts={len(s46f2_box)} dead={len(s46f2_dead)} announced={s46f2.announced}")
    s46_clean(s46f2, s46f2_pane)

    # (g) wake-id stability, formula pin, retry segment.
    s46g_pane = "w9:s46g"
    s46g, _s46g0 = fake_watcher("s46g", {}, {}, pane_id=s46g_pane, meter=True)
    s46g_box: list = []

    def s46g_fail(message, recipient=None):
        # Failed (not busy): keeps a counted survivor and the literal pin below.
        s46g_box.append(message)
        return False

    s46g.deliver = s46g_fail
    s46g.outbox = [s46_entry("stable wake body", [("worker-stable", 777)], attempts=0, enq=1700000000.25)]
    s46g.drain_outbox()
    s46g_msg = s46g.outbox[0]["message"] if s46g.outbox else ""
    s46g_expected = ("wake-id: " + hashlib.sha1(
        f"worker-stable|{1700000000.25:.6f}|stable wake body".encode()).hexdigest()[:12])
    s46g._save_outbox()
    s46g2, s46g2_box = fake_watcher("s46g", {}, {}, pane_id=s46g_pane, fresh=False, fresh_inbox=False)
    s46g2._load_outbox()
    s46g_msg2 = s46g2.outbox[0]["message"] if s46g2.outbox else ""
    check("wakemerge 46g wake-id: formula pin, stable across save/load, attempts=0 prompt has no repeat",
          s46g_msg.split("\n") == [s46g_expected, "stable wake body"]
          and bool(re.match(r"^wake-id: [0-9a-f]{12}$", s46g_expected))
          and s46g_msg2 == s46g_msg
          and s46g_box == [s46g_msg] and "repeat of an earlier wake" not in (s46g_box[0] if s46g_box else ""),
          f"msg={s46g_msg!r} reloaded={s46g_msg2!r} prompt={s46g_box}")
    if s46g2.outbox:
        s46g2.outbox[0]["attempts"] = 1
        s46g2.outbox[0]["next"] = 0.0
    s46g2.drain_outbox()
    check("wakemerge 46g retry segment is repeat line + same wake-id + body",
          s46g2_box == ["repeat of an earlier wake; ignore if handled\n" + s46g_msg],
          f"sent={s46g2_box}")
    s46_clean(s46g2, s46g_pane)

    # (h) flush direct / failing carries the wake-id line.
    s46h, s46h_box = fake_watcher("s46h", {}, {}, pane_id="w9:s46h", meter=True)
    s46h.pending = {"worker-s46flush": {"name": "worker-s46flush", "status": "done",
                                        "enq_wall": 1700000001.0, "fire_wall": 1700000001.0, "seq": None}}
    s46h.flush()
    s46hf, _s46hf0 = fake_watcher("s46hf", {}, {}, pane_id="w9:s46hf", meter=True)
    s46hf_box: list = []

    def s46hf_deliver(message, recipient=None):
        s46hf_box.append(message)
        return False

    s46hf.deliver = s46hf_deliver
    s46hf.pending = {"worker-s46flushfail": {"name": "worker-s46flushfail", "status": "done",
                                             "enq_wall": 1700000001.0, "fire_wall": 1700000001.0, "seq": None}}
    s46hf.flush()
    s46hf_inbox = s46hf.inbox_path.read_text(errors="replace") if s46hf.inbox_path.exists() else ""
    s46hf_line = s46hf_box[0].split("\n")[0] if s46hf_box else ""
    check("wakemerge 46h flush: direct prompt line1 wake-id no repeat; failing flush same id in inbox",
          len(s46h_box) == 1
          and bool(re.match(r"^wake-id: [0-9a-f]{12}$", s46h_box[0].split("\n")[0]))
          and "repeat of an earlier wake" not in s46h_box[0]
          and len(s46hf_box) == 1 and bool(re.match(r"^wake-id: [0-9a-f]{12}$", s46hf_line))
          and bool(s46hf.outbox) and s46hf.outbox[0]["message"].split("\n")[0] == s46hf_line
          and s46hf_line in s46hf_inbox and "worker-s46flushfail" in s46hf_inbox,
          f"direct={s46h_box[:1]} failing_line={s46hf_line!r} inbox_head={s46hf_inbox[:120]!r}")
    s46_clean(s46h, "w9:s46h")
    s46_clean(s46hf, "w9:s46hf")

    # (i) legacy markdown inbox gains a stable id on load.
    s46i, _s46i0 = fake_watcher("s46legacy", {}, {}, pane_id="w9:s46i", meter=True)
    s46i.inbox_path.write_text("\n---\nlegacy stable wake\n")
    s46i._load_outbox()
    s46i_msg = s46i.outbox[0]["message"] if s46i.outbox else ""
    s46i_attempts = s46i.outbox[0].get("attempts") if s46i.outbox else None
    s46i2, s46i2_box = fake_watcher("s46legacy", {}, {}, pane_id="w9:s46i", fresh=False, fresh_inbox=False)
    s46i2._load_outbox()
    s46i_msg2 = s46i2.outbox[0]["message"] if s46i2.outbox else ""
    if s46i2.outbox:
        s46i2.outbox[0]["next"] = 0.0
    s46i2.drain_outbox()
    s46i_lines = s46i_msg.split("\n")
    check("wakemerge 46i legacy load: id assigned, identical after reload, drain prompt carries it with no repeat",
          s46i_attempts == 0 and s46i_msg2 == s46i_msg and len(s46i_lines) == 2
          and bool(re.match(r"^wake-id: [0-9a-f]{12}$", s46i_lines[0])) and s46i_lines[1] == "legacy stable wake"
          and s46i2_box == [s46i_msg],
          f"msg={s46i_msg!r} reloaded={s46i_msg2!r} sent={s46i2_box}")
    s46_clean(s46i2, "w9:s46i")

    # (mig) legacy per-foreman inbox migration (finding 6 / C-migration):
    # isolated roots rebound so the glob sees only this block's files and
    # pre-existing fixtures are neither migrated nor disturbed.
    _mig_root = _iso_tmp / "mig46"
    _mig_root.mkdir(parents=True, exist_ok=True)
    (_mig_root / "legacy").mkdir(parents=True, exist_ok=True)
    _mig_saved = _set([(paths, "TMP", _mig_root), (paths, "LEGACY", _mig_root / "legacy")])
    try:
        def s46mig_reset():
            for _mig_r in (paths.TMP, paths.LEGACY):
                for _mig_p in _mig_r.glob("wake-inbox.*.md"):
                    if _mig_p.is_dir():
                        shutil.rmtree(_mig_p, ignore_errors=True)
                    else:
                        _mig_p.unlink(missing_ok=True)

        def s46mig_watcher(label):
            _mig_w, _mig_box = fake_watcher(label, {}, {}, pane_id="w9:migroot", meter=True)
            _mig_w._load_outbox()
            return _mig_w

        # (mig1) structured legacy file: fields kept, recipient derived when
        # absent, wake-ids stamped, file unlinked after the root save.
        s46mig_reset()
        _mig1_w = s46mig_watcher("mig1")
        _mig1_file = paths.LEGACY / "wake-inbox.w9-foremanmig.md"
        _mig1_file.write_text("\n".join([
            json.dumps({"message": "mig structured wake one",
                        "announced": [["worker-migone", 111]], "attempts": 2,
                        "next_wall": time.time() - 5, "enq_wall": 1700000000.5,
                        "recipient": "w9:foremanmig"}),
            json.dumps({"message": "mig structured wake two", "announced": [],
                        "attempts": 0, "next_wall": time.time() + 3600,
                        "enq_wall": 1700000001.5}),
        ]) + "\n")
        _mig1_w._migrate_legacy_inboxes()
        _mig1_rows = []
        try:
            _mig1_rows = [json.loads(ln) for ln in _mig1_w.inbox_path.read_text().splitlines() if ln.strip()]
        except OSError:
            _mig1_rows = []
        _mig1_first = _mig1_w.outbox[0] if _mig1_w.outbox else {}
        _mig1_second = _mig1_w.outbox[1] if len(_mig1_w.outbox) > 1 else {}
        check("wakemerge 46mig structured: attempts/announced/enq/recipient kept, derived recipient, stamped, unlinked after save",
              len(_mig1_w.outbox) == 2
              and _mig1_first.get("recipient") == "w9:foremanmig"
              and _mig1_first.get("attempts") == 2
              and _mig1_first.get("announced") == [("worker-migone", 111)]
              and _mig1_first.get("enq_wall") == 1700000000.5
              and _mig1_first.get("next", 1e18) <= paths.now() + 1
              and _mig1_second.get("recipient") == "w9:foremanmig"
              and _mig1_second.get("enq_wall") == 1700000001.5
              and _mig1_second.get("next", 0.0) > paths.now() + 3000
              and all(bool(re.match(r"^wake-id: [0-9a-f]{12}$",
                                    e.get("message", "").split("\n")[0])) for e in _mig1_w.outbox)
              and not _mig1_file.exists() and len(_mig1_rows) == 2
              and [r.get("recipient") for r in _mig1_rows] == ["w9:foremanmig", "w9:foremanmig"],
              f"outbox={_mig1_w.outbox} rows={_mig1_rows} file_exists={_mig1_file.exists()}")
        _mig1_w._migrate_legacy_inboxes()
        check("wakemerge 46mig structured re-run adds zero (file already unlinked)",
              len(_mig1_w.outbox) == 2, f"outbox_len={len(_mig1_w.outbox)}")

        # (mig2) legacy markdown file: one entry, --- stripped, enq = mtime.
        s46mig_reset()
        _mig2_w = s46mig_watcher("mig2")
        _mig2_file = paths.TMP / "wake-inbox.w9-legmig.md"
        _mig2_file.write_text("\n---\nlegacy mig wake one\n---\nlegacy mig second line\n")
        os.utime(_mig2_file, ns=(1700000002000000000, 1700000002000000000))
        _mig2_w._migrate_legacy_inboxes()
        _mig2_e = _mig2_w.outbox[0] if _mig2_w.outbox else {}
        check("wakemerge 46mig legacy-markdown: one entry attempts=0, recipient from filename, enq_wall=file mtime",
              len(_mig2_w.outbox) == 1 and _mig2_e.get("attempts") == 0
              and _mig2_e.get("announced") == [] and _mig2_e.get("recipient") == "w9:legmig"
              and _mig2_e.get("enq_wall") == 1700000002.0
              and _mig2_e.get("next", 1e18) <= paths.now()
              and _mig2_e.get("message", "").split("\n", 1)[-1]
              == "legacy mig wake one\n---\nlegacy mig second line"
              and not _mig2_file.exists() and _mig2_w.inbox_path.exists(),
              f"outbox={_mig2_w.outbox} file_exists={_mig2_file.exists()}")

        # (mig3) shadow root: the other root's file for the root pane slug
        # migrates with recipient = root pane via filename derivation.
        s46mig_reset()
        _mig3_w = s46mig_watcher("mig3")
        _mig3_w.inbox_path = paths.TMP / "wake-inbox.w9-migroot.md"
        _mig3_file = paths.LEGACY / "wake-inbox.w9-migroot.md"
        _mig3_file.write_text(json.dumps(
            {"message": "mig shadow root wake", "announced": [["worker-migsh", 7]],
             "attempts": 3, "next_wall": time.time() - 5, "enq_wall": 1700000003.5}) + "\n")
        _mig3_w._migrate_legacy_inboxes()
        _mig3_e = _mig3_w.outbox[0] if _mig3_w.outbox else {}
        check("wakemerge 46mig shadow-root: recipient=root pane by filename, attempts kept, shadow unlinked, root file persisted",
              len(_mig3_w.outbox) == 1 and _mig3_e.get("recipient") == "w9:migroot"
              and _mig3_e.get("attempts") == 3 and "mig shadow root wake" in _mig3_e.get("message", "")
              and not _mig3_file.exists() and _mig3_w.inbox_path.exists()
              and "mig shadow root wake" in _mig3_w.inbox_path.read_text(errors="replace"),
              f"outbox={_mig3_w.outbox} shadow_exists={_mig3_file.exists()}")

        # (mig4) empty + separator-only files: parse to zero entries,
        # unlinked, nothing saved. Separator-only ("---\n" / "\n---\n\n")
        # must not become a spurious "---" wake (D1).
        s46mig_reset()
        _mig4_w = s46mig_watcher("mig4")
        _mig4_a = paths.LEGACY / "wake-inbox.w9-emptymig.md"
        _mig4_b = paths.TMP / "wake-inbox.w9-blankmig.md"
        _mig4_c = paths.LEGACY / "wake-inbox.w9-sepmig.md"
        _mig4_d = paths.TMP / "wake-inbox.w9-sep2mig.md"
        _mig4_a.write_text("")
        _mig4_b.write_text("\n\n")
        _mig4_c.write_text("---\n")
        _mig4_d.write_text("\n---\n\n")
        _mig4_w._migrate_legacy_inboxes()
        check("wakemerge 46mig empty+separator-only: zero entries, files unlinked, no root inbox written, empty save returns True",
              not _mig4_w.outbox and not _mig4_a.exists() and not _mig4_b.exists()
              and not _mig4_c.exists() and not _mig4_d.exists()
              and not _mig4_w.inbox_path.exists() and _mig4_w._save_outbox() is True,
              f"outbox={_mig4_w.outbox} a={_mig4_a.exists()} b={_mig4_b.exists()} "
              f"c={_mig4_c.exists()} d={_mig4_d.exists()}")

        # (mig5) unreadable file (a directory where a file is expected):
        # kept + logged, and migration continues with the readable file.
        s46mig_reset()
        _mig5_w = s46mig_watcher("mig5")
        _mig5_bad = paths.TMP / "wake-inbox.w9-badmig.md"
        _mig5_bad.mkdir()
        _mig5_good = paths.LEGACY / "wake-inbox.w9-goodmig.md"
        _mig5_good.write_text(json.dumps(
            {"message": "mig readable despite unreadable sibling", "announced": [],
             "attempts": 0, "enq_wall": 1700000004.5, "recipient": "w9:goodmig"}) + "\n")
        _mig5_log_before = ""
        try:
            _mig5_log_before = paths.LOG.read_text(errors="replace")
        except OSError:
            _mig5_log_before = ""
        _mig5_w._migrate_legacy_inboxes()
        try:
            _mig5_log = paths.LOG.read_text(errors="replace")[len(_mig5_log_before):]
        except OSError:
            _mig5_log = ""
        check("wakemerge 46mig unreadable-kept: bad entry stays + logged, readable sibling still migrates",
              _mig5_bad.is_dir() and not _mig5_good.exists()
              and len(_mig5_w.outbox) == 1
              and "mig readable despite unreadable sibling" in _mig5_w.outbox[0].get("message", "")
              and "legacy inbox unreadable, kept" in _mig5_log,
              f"bad_is_dir={_mig5_bad.is_dir()} outbox={_mig5_w.outbox} log={_mig5_log.strip()[:200]!r}")
        s46mig_reset()

        # (mig6) crash window: root save done, unlink skipped. Reconstruct
        # that state (recreate the legacy file with identical bytes+mtime)
        # and prove re-migration adds zero with the identical wake-id,
        # because the legacy enq_wall comes from the file mtime.
        s46mig_reset()
        _mig6_w = s46mig_watcher("mig6")
        _mig6_file = paths.LEGACY / "wake-inbox.w9-crashmig.md"
        _mig6_file.write_text("\n---\nmig crash window wake\n")
        os.utime(_mig6_file, ns=(1700000010000000000, 1700000010000000000))
        _mig6_w._migrate_legacy_inboxes()
        _mig6_msg1 = _mig6_w.outbox[0].get("message", "") if _mig6_w.outbox else ""
        _mig6_expected_id = "wake-id: " + hashlib.sha1(
            "|1700000010.000000|mig crash window wake".encode()).hexdigest()[:12]
        _mig6_file.write_text("\n---\nmig crash window wake\n")
        os.utime(_mig6_file, ns=(1700000010000000000, 1700000010000000000))
        _mig6_w2, _mig6_box2 = fake_watcher("mig6", {}, {}, pane_id="w9:migroot",
                                            fresh=False, fresh_inbox=False, meter=True)
        _mig6_w2._load_outbox()
        _mig6_w2._migrate_legacy_inboxes()
        check("wakemerge 46mig crash-window re-run: dedupe adds zero, identical wake-id via mtime enq_wall, legacy unlinked",
              len(_mig6_w2.outbox) == 1
              and _mig6_w2.outbox[0].get("message", "") == _mig6_msg1
              and _mig6_msg1.split("\n")[0] == _mig6_expected_id
              and _mig6_w2.outbox[0].get("enq_wall") == 1700000010.0
              and _mig6_w2.outbox[0].get("recipient") == "w9:crashmig"
              and not _mig6_file.exists(),
              f"first={_mig6_msg1!r} second={_mig6_w2.outbox} file_exists={_mig6_file.exists()}")

        # (mig7) save gate: a failed root save keeps the legacy file; once
        # the save succeeds the re-run dedupes in memory and unlinks it.
        s46mig_reset()
        _mig7_w = s46mig_watcher("mig7")
        _mig7_file = paths.LEGACY / "wake-inbox.w9-savemig.md"
        _mig7_file.write_text(json.dumps(
            {"message": "mig save-gate wake", "announced": [], "attempts": 1,
             "enq_wall": 1700000005.5, "recipient": "w9:savemig"}) + "\n")
        _mig7_w._save_outbox = lambda: False
        _mig7_w._migrate_legacy_inboxes()
        _mig7_kept = _mig7_file.exists() and len(_mig7_w.outbox) == 1 and not _mig7_w.inbox_path.exists()
        del _mig7_w.__dict__["_save_outbox"]
        _mig7_saved = _mig7_w._save_outbox()
        _mig7_w._migrate_legacy_inboxes()
        check("wakemerge 46mig save-failed kept: legacy stays when _save_outbox is False; successful save returns True, re-run unlinks",
              _mig7_kept and _mig7_saved is True and len(_mig7_w.outbox) == 1
              and not _mig7_file.exists() and _mig7_w.inbox_path.exists(),
              f"kept={_mig7_kept} saved={_mig7_saved} outbox={_mig7_w.outbox} file_exists={_mig7_file.exists()}")

        # (mig8/B1) structured legacy entry lacking enq_wall: falls back to
        # the file mtime (legacy_enq_wall), not time.time(), so the wake-id
        # is the deterministic mtime pin and the crash-window re-migration
        # (identical bytes+mtime recreated after the save) dedupes to zero.
        s46mig_reset()
        _mig8_w = s46mig_watcher("mig8")
        _mig8_file = paths.LEGACY / "wake-inbox.w9-structcrash.md"
        _mig8_bytes = json.dumps(
            {"message": "mig struct no-enq wake", "announced": [], "attempts": 0}) + "\n"
        _mig8_file.write_text(_mig8_bytes)
        os.utime(_mig8_file, ns=(1700000011000000000, 1700000011000000000))
        _mig8_w._migrate_legacy_inboxes()
        _mig8_msg1 = _mig8_w.outbox[0].get("message", "") if _mig8_w.outbox else ""
        _mig8_expected_id = "wake-id: " + hashlib.sha1(
            "|1700000011.000000|mig struct no-enq wake".encode()).hexdigest()[:12]
        _mig8_file.write_text(_mig8_bytes)
        os.utime(_mig8_file, ns=(1700000011000000000, 1700000011000000000))
        _mig8_w2, _mig8_box2 = fake_watcher("mig8", {}, {}, pane_id="w9:migroot",
                                            fresh=False, fresh_inbox=False, meter=True)
        _mig8_w2._load_outbox()
        _mig8_w2._migrate_legacy_inboxes()
        check("wakemerge 46mig structured-no-enq crash-window: enq_wall=file mtime, wake-id is the mtime sha1 pin, re-run adds zero",
              len(_mig8_w2.outbox) == 1
              and _mig8_w2.outbox[0].get("message", "") == _mig8_msg1
              and _mig8_msg1.split("\n")[0] == _mig8_expected_id
              and _mig8_w2.outbox[0].get("enq_wall") == 1700000011.0
              and _mig8_w2.outbox[0].get("recipient") == "w9:structcrash"
              and not _mig8_file.exists(),
              f"first={_mig8_msg1!r} second={_mig8_w2.outbox} file_exists={_mig8_file.exists()}")

        # (migloop/D6) loop-start integration (sec19 loop() idiom): a legacy
        # wake-inbox present before loop() is folded into the root inbox by
        # the loop-start load->migrate ordering, with the filename-derived
        # recipient, and unlinked. next_wall far future keeps drain_outbox
        # (run_timers) from delivering it during the bounded iteration.
        s46mig_reset()
        _migloop_w = s46mig_watcher("migloop")
        _migloop_file = paths.LEGACY / "wake-inbox.w9-loopmig.md"
        _migloop_file.write_text(json.dumps(
            {"message": "mig loop-start wake", "announced": [], "attempts": 0,
             "next_wall": time.time() + 3600, "enq_wall": 1700000012.5}) + "\n")
        _migloop_ticks: list[int] = []

        def _migloop_tick() -> None:
            _migloop_ticks.append(1)
            _migloop_w.stop = True

        _migloop_w.tick = _migloop_tick
        _migloop_w._sleep = lambda seconds: None
        _migloop_rc = _migloop_w.loop()
        _migloop_e = _migloop_w.outbox[0] if _migloop_w.outbox else {}
        _migloop_rows = []
        try:
            _migloop_rows = [json.loads(ln) for ln in _migloop_w.inbox_path.read_text().splitlines() if ln.strip()]
        except OSError:
            _migloop_rows = []
        check("wakemerge 46mig loop-start: legacy file folded into root inbox at loop start with correct recipient, unlinked",
              _migloop_rc == 0 and len(_migloop_ticks) >= 1
              and len(_migloop_w.outbox) == 1
              and _migloop_e.get("recipient") == "w9:loopmig"
              and "mig loop-start wake" in _migloop_e.get("message", "")
              and not _migloop_file.exists() and len(_migloop_rows) == 1
              and _migloop_rows[0].get("recipient") == "w9:loopmig",
              f"rc={_migloop_rc} ticks={len(_migloop_ticks)} outbox={_migloop_w.outbox} "
              f"rows={_migloop_rows} file_exists={_migloop_file.exists()}")

        # (mig9/D4) identical legacy-markdown bytes as root inbox and
        # LEGACY shadow, equal file mtimes: root load stamps enq=time.time()
        # while the shadow candidate stamps enq=<file mtime>, so stamped
        # dedupe misses; unstamped-body dedupe for legacy-markdown
        # candidates keeps the count at 1 and the shadow still unlinks.
        s46mig_reset()
        _migd4eq_w = s46mig_watcher("mig9")
        _migd4eq_w.inbox_path = paths.TMP / "wake-inbox.w9-migroot.md"
        _migd4eq_bytes = "\n---\nmig d4 shadow wake\n"
        _migd4eq_w.inbox_path.write_text(_migd4eq_bytes)
        os.utime(_migd4eq_w.inbox_path, ns=(1700000020000000000, 1700000020000000000))
        _migd4eq_shadow = paths.LEGACY / "wake-inbox.w9-migroot.md"
        _migd4eq_shadow.write_text(_migd4eq_bytes)
        os.utime(_migd4eq_shadow, ns=(1700000020000000000, 1700000020000000000))
        _migd4eq_w._load_outbox()
        _migd4eq_w._migrate_legacy_inboxes()
        _migd4eq_rows = []
        try:
            _migd4eq_rows = [json.loads(ln) for ln in _migd4eq_w.inbox_path.read_text().splitlines() if ln.strip()]
        except OSError:
            _migd4eq_rows = []
        check("wakemerge 46mig d4-shadow-equal-mtimes: identical markdown root+shadow dedupes to count=1 for recipient, shadow unlinked, no legacy flag persisted",
              len([e for e in _migd4eq_w.outbox if e.get("recipient") == "w9:migroot"]) == 1
              and len(_migd4eq_w.outbox) == 1
              and not _migd4eq_shadow.exists() and _migd4eq_w.inbox_path.exists()
              and all("_legacy_markdown" not in r for r in _migd4eq_rows) and len(_migd4eq_rows) == 1,
              f"outbox={_migd4eq_w.outbox} rows={_migd4eq_rows} shadow_exists={_migd4eq_shadow.exists()}")

        # (mig10/D4) same identical markdown bytes, shadow mtime differs
        # (+3600s): body dedupe still keeps the count at 1.
        s46mig_reset()
        _migd4diff_w = s46mig_watcher("mig10")
        _migd4diff_w.inbox_path = paths.TMP / "wake-inbox.w9-migroot.md"
        _migd4diff_bytes = "\n---\nmig d4 shadow wake\n"
        _migd4diff_w.inbox_path.write_text(_migd4diff_bytes)
        os.utime(_migd4diff_w.inbox_path, ns=(1700000020000000000, 1700000020000000000))
        _migd4diff_shadow = paths.LEGACY / "wake-inbox.w9-migroot.md"
        _migd4diff_shadow.write_text(_migd4diff_bytes)
        os.utime(_migd4diff_shadow, ns=(1700003620000000000, 1700003620000000000))
        _migd4diff_w._load_outbox()
        _migd4diff_w._migrate_legacy_inboxes()
        check("wakemerge 46mig d4-shadow-differing-mtimes: identical markdown root+shadow (+3600s shadow mtime) dedupes to count=1 for recipient, shadow unlinked",
              len([e for e in _migd4diff_w.outbox if e.get("recipient") == "w9:migroot"]) == 1
              and len(_migd4diff_w.outbox) == 1
              and not _migd4diff_shadow.exists() and _migd4diff_w.inbox_path.exists(),
              f"outbox={_migd4diff_w.outbox} shadow_exists={_migd4diff_shadow.exists()}")

        # (mig11/D4 guard) a structured legacy entry with the same body
        # text as an existing entry but a distinct enq_wall is a legit
        # repeat: body dedupe applies only to legacy-markdown candidates,
        # so this one is appended (count increases by one).
        s46mig_reset()
        _migd4st_w = s46mig_watcher("mig11")
        _migd4st_w.inbox_path = paths.TMP / "wake-inbox.w9-migroot.md"
        _migd4st_w.inbox_path.write_text("\n---\nmig d4 structured guard wake\n")
        os.utime(_migd4st_w.inbox_path, ns=(1700000020000000000, 1700000020000000000))
        _migd4st_shadow = paths.LEGACY / "wake-inbox.w9-migroot.md"
        _migd4st_shadow.write_text(json.dumps(
            {"message": "mig d4 structured guard wake", "announced": [], "attempts": 0,
             "enq_wall": 1700000030.5, "recipient": "w9:migroot"}) + "\n")
        _migd4st_w._load_outbox()
        _migd4st_w._migrate_legacy_inboxes()
        check("wakemerge 46mig d4-structured-guard: structured repeat with distinct enq_wall is not body-deduped, appended count=2, shadow unlinked",
              len([e for e in _migd4st_w.outbox if e.get("recipient") == "w9:migroot"]) == 2
              and len(_migd4st_w.outbox) == 2
              and any(e.get("enq_wall") == 1700000030.5 for e in _migd4st_w.outbox)
              and not _migd4st_shadow.exists(),
              f"outbox={_migd4st_w.outbox} shadow_exists={_migd4st_shadow.exists()}")
    finally:
        _uncap(_mig_saved)
        shutil.rmtree(_mig_root, ignore_errors=True)

    # (j)-(l) status <slug>: verdict table, queue seed/read-only, unknown/invalid.
    s46st = {"rows": [], "reg": {}}

    def s46_status_call(slug, stage, pane_status, has_report, report_status="done"):
        s46st["rows"] = ([] if pane_status is None else [
            {"name": f"foreman-{slug}", "pane_id": "w9:s46p", "workspace_id": "w9",
             "agent_status": pane_status}])
        s46st["reg"] = {slug: {"stage": stage, "agents": {f"foreman-{slug}": {}}}}
        report_path = paths.OUT / f"foreman-{slug}.md"
        report_path.unlink(missing_ok=True)
        (paths.LEGACY / "out" / f"foreman-{slug}.md").unlink(missing_ok=True)
        if has_report:
            report_path.write_text(f"status: {report_status}\nqueued-case report\n")
        try:
            return _capout(lambda: status_doctor.cmd_status(argparse.Namespace(slug=slug)))
        finally:
            report_path.unlink(missing_ok=True)

    s46st_saved = _set([
        (paths, "agent_rows", lambda *a, **k: list(s46st["rows"])),
        (registry, "load_registry", lambda: dict(s46st["reg"])),
    ])
    try:
        for _s46_slug, _s46_stage, _s46_pstatus, _s46_report, _s46_expected in (
                ("s46aa1", "working", None, True, "unknown"),
                ("s46bb2", "review", "idle", False, "not finished"),
                ("s46cc3", "shipped", "working", False, "not finished"),
                ("s46dd4", "working", "idle", False, "not finished"),
                ("s46ee5", "shipped", None, False, "unknown"),
                ("s46ff6", "working", "done", True, "finished"),
                ("s46gg7", "shipped", "idle", False, "finished"),
                ("s46jj0", "working", "working", True, "not finished")):
            _s46_rc, _s46_out = s46_status_call(_s46_slug, _s46_stage, _s46_pstatus, _s46_report)
            check(f"wakemerge 46j status verdict {_s46_slug} -> {_s46_expected}",
                  _s46_rc == 0 and f"status for {_s46_slug}:" in _s46_out
                  and f"verdict: {_s46_expected}" in _s46_out and f"stage: {_s46_stage}" in _s46_out,
                  f"out={_s46_out!r}")
        _s46_rc_b, _s46_out_b = s46_status_call("s46hh8", "shipped", "idle", True, "blocked - waiting")
        _s46_rc_p, _s46_out_p = s46_status_call("s46ii9", "shipped", "blocked", True, "done")
        _s46_rc_e, _s46_out_e = s46_status_call("s46kk1", "shipped", "idle", True, "error - boom")
        check("wakemerge 46j status verdict blocked overrides shipped/done (token and pane)",
              _s46_rc_b == 0 and "verdict: not finished" in _s46_out_b
              and _s46_rc_p == 0 and "verdict: not finished" in _s46_out_p
              and _s46_rc_e == 0 and "verdict: not finished" in _s46_out_e,
              f"blocked_token={_s46_out_b!r} pane_blocked={_s46_out_p!r} error_token={_s46_out_e!r}")
        # (k) queue seed: fresh, then stale; both read-only.
        s46q_slug = "s46queue"
        s46q_target = f"foreman-{s46q_slug}"
        s46q_state = paths.TMP / "herdr-watch-state.w9-angelx.json"
        s46q_inbox = paths.TMP / "wake-inbox.w9-angelx.md"
        (paths.LEGACY / s46q_state.name).unlink(missing_ok=True)
        (paths.LEGACY / s46q_inbox.name).unlink(missing_ok=True)

        def s46q_write(saved_wall):
            payload = {"saved_wall": saved_wall,
                       "panes": {"w9:q1": {"name": s46q_target, "status": "idle", "named": True},
                                 "w9:q2": {"name": "worker-other", "status": "working", "named": True}},
                       "pending": [{"name": s46q_target, "status": "idle"},
                                   {"name": "worker-other", "status": "done"}],
                       "announced": {s46q_target: 123}}
            s46q_state.write_text(json.dumps(payload))
            s46q_inbox.write_text(json.dumps({
                "message": "queued wake for status test", "announced": [[s46q_target, 123]],
                "attempts": 1, "next_wall": time.time(), "enq_wall": time.time()}) + "\n")

        def s46q_snapshot():
            return ((s46q_state.read_bytes(), s46q_state.stat().st_mtime_ns),
                    (s46q_inbox.read_bytes(), s46q_inbox.stat().st_mtime_ns))

        s46st["rows"] = []
        s46st["reg"] = {s46q_slug: {"stage": "working", "agents": {s46q_target: {}}}}
        s46q_write(time.time())
        _s46q_before = s46q_snapshot()
        _s46q_rc, _s46q_out = _capout(
            lambda: status_doctor.cmd_status(argparse.Namespace(slug=s46q_slug)))
        _s46q_after = s46q_snapshot()
        _s46q_line = next((ln for ln in _s46q_out.splitlines() if ln.startswith("watcher-state:")), "")
        check("wakemerge 46k status queue: pending yes (2 total), outbox 1 in=yes, announced yes, fresh, read-only",
              _s46q_rc == 0 and str(s46q_state) in _s46q_line and "fresh" in _s46q_line
              and f"pending: yes ({s46q_target} in persisted pending, 2 total)" in _s46q_out
              and f"outbox: 1 queued, {s46q_target} in outbox: yes" in _s46q_out
              and "announced: yes" in _s46q_out and _s46q_after == _s46q_before,
              f"out={_s46q_out!r} unchanged={_s46q_after == _s46q_before}")
        s46q_write(time.time() - 7 * 3600)
        _s46q_before2 = s46q_snapshot()
        _s46q_rc2, _s46q_out2 = _capout(
            lambda: status_doctor.cmd_status(argparse.Namespace(slug=s46q_slug)))
        _s46q_after2 = s46q_snapshot()
        _s46q_line2 = next((ln for ln in _s46q_out2.splitlines() if ln.startswith("watcher-state:")), "")
        check("wakemerge 46k status queue stale variant: saved_wall 7h old flagged stale, still read-only",
              _s46q_rc2 == 0 and "stale" in _s46q_line2 and _s46q_after2 == _s46q_before2,
              f"line={_s46q_line2!r} unchanged={_s46q_after2 == _s46q_before2}")
        s46q_state.unlink(missing_ok=True)
        s46q_inbox.unlink(missing_ok=True)
        # (j) none-found watcher block: the four dash lines.
        s46st["rows"] = []
        s46st["reg"] = {"s46none1": {"stage": "working", "agents": {"foreman-s46none1": {}}}}
        _s46n_rc, _s46n_out = _capout(
            lambda: status_doctor.cmd_status(argparse.Namespace(slug="s46none1")))
        _s46n_lines = _s46n_out.splitlines()
        check("wakemerge 46j none-found watcher block prints the 4 dash lines",
              _s46n_rc == 0
              and "watcher-state: none found" in _s46n_lines
              and "pending: - (no watcher state)" in _s46n_lines
              and "outbox: - (no watcher state)" in _s46n_lines
              and "announced: - (no watcher state)" in _s46n_lines,
              f"out={_s46n_out!r}")
        # (k) malformed watcher candidate skipped in favour of the next valid winner.
        s46m_slug = "s46mal1"
        s46m_target = f"foreman-{s46m_slug}"
        s46m_bad = paths.TMP / "herdr-watch-state.w9-s46bad.json"
        s46m_state = paths.TMP / "herdr-watch-state.w9-s46mal.json"
        s46m_inbox = paths.TMP / "wake-inbox.w9-s46mal.md"
        for _s46m_path in (s46m_bad, s46m_state, s46m_inbox):
            _s46m_path.unlink(missing_ok=True)
            (paths.LEGACY / _s46m_path.name).unlink(missing_ok=True)
        s46m_bad.write_text("{not json\n")
        s46m_state.write_text(json.dumps({
            "saved_wall": time.time(),
            "panes": {"w9:m1": {"name": s46m_target, "status": "idle", "named": True}},
            "pending": [{"name": s46m_target, "status": "idle"},
                        {"name": "worker-other", "status": "done"}],
            "announced": {s46m_target: 321}}))
        s46m_inbox.write_text(json.dumps({
            "message": "queued wake for malformed-skip test", "announced": [[s46m_target, 321]],
            "attempts": 1, "next_wall": time.time(), "enq_wall": time.time()}) + "\n")
        s46st["rows"] = []
        s46st["reg"] = {s46m_slug: {"stage": "working", "agents": {s46m_target: {}}}}
        _s46m_rc, _s46m_out = _capout(
            lambda: status_doctor.cmd_status(argparse.Namespace(slug=s46m_slug)))
        _s46m_line = next((ln for ln in _s46m_out.splitlines() if ln.startswith("watcher-state:")), "")
        check("wakemerge 46k malformed watcher candidate skipped for next valid winner",
              _s46m_rc == 0 and str(s46m_state) in _s46m_line and "fresh" in _s46m_line
              and str(s46m_bad) not in _s46m_out
              and f"pending: yes ({s46m_target} in persisted pending, 2 total)" in _s46m_out
              and f"outbox: 1 queued, {s46m_target} in outbox: yes" in _s46m_out
              and "announced: yes" in _s46m_out,
              f"line={_s46m_line!r} out={_s46m_out!r}")
        for _s46m_path in (s46m_bad, s46m_state, s46m_inbox):
            _s46m_path.unlink(missing_ok=True)
        # (j) de-numbered slug: pane/report/stage all describe the effective (base) task.
        s46d_slug = "s46den1-2"
        s46d_effective = "s46den1"
        for _s46d_name in (s46d_effective, s46d_slug):
            (paths.OUT / f"foreman-{_s46d_name}.md").unlink(missing_ok=True)
            (paths.LEGACY / "out" / f"foreman-{_s46d_name}.md").unlink(missing_ok=True)
        s46st["rows"] = [
            {"name": f"foreman-{s46d_effective}", "pane_id": "w9:s46den", "workspace_id": "w9",
             "agent_status": "idle"},
            {"name": f"foreman-{s46d_slug}", "pane_id": "w9:s46den2", "workspace_id": "w9",
             "agent_status": "working"},
        ]
        s46st["reg"] = {s46d_effective: {"stage": "review",
                                         "agents": {f"foreman-{s46d_effective}": {}}}}
        _s46d_rc, _s46d_out = _capout(
            lambda: status_doctor.cmd_status(argparse.Namespace(slug=s46d_slug)))
        check("wakemerge 46j de-numbered slug: effective slug for pane/report/stage (base task)",
              _s46d_rc == 0 and f"status for {s46d_slug}:" in _s46d_out
              and "verdict: not finished" in _s46d_out
              and f"pane: foreman-{s46d_effective} idle" in _s46d_out
              and "stage: review" in _s46d_out
              and f"foreman-{s46d_effective}.md (missing)" in _s46d_out
              and f"foreman-{s46d_slug}" not in _s46d_out,
              f"out={_s46d_out!r}")
        # (l) unknown / invalid slug raise OrqError, print no block.
        s46st["rows"] = []
        s46st["reg"] = {}

        def s46_try_status(slug):
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    status_doctor.cmd_status(argparse.Namespace(slug=slug))
                return buf.getvalue(), None
            except paths.OrqError as error:
                return buf.getvalue(), str(error)

        _s46_out_u, _s46_err_u = s46_try_status("zzunknown")
        _s46_out_i, _s46_err_i = s46_try_status("BAD SLUG!")
        check("wakemerge 46l status unknown/invalid slug: OrqError, no block printed",
              _s46_out_u == "" and _s46_err_u == "unknown slug: zzunknown"
              and _s46_out_i == "" and _s46_err_i is not None and "invalid slug" in _s46_err_i,
              f"unknown_out={_s46_out_u!r} err={_s46_err_u!r} invalid_out={_s46_out_i!r} err={_s46_err_i!r}")
    finally:
        _uncap(s46st_saved)

    # 48. treeroute: one root watcher routes each settle to its tree parent
    # (leaf -> foreman, foreman -> root), preserving wake rules per recipient.
    tr_root = "w9:troot"
    tr_fa = "w9:tfa"
    tr_fb = "w9:tfb"
    tr_a1 = "w9:ta1"
    tr_a2 = "w9:ta2"
    tr_b1 = "w9:tb1"
    tr_b3 = "w9:tb3"
    tr_u1 = "w9:tu1"

    def tr_entry(name, status):
        return {"name": name, "status": status, "named": True}

    def tr_map_data(unknown=False, root=None, extra=None):
        tr_panes = {
            tr_root: {"name": "angel-root", "parent": None, "role": "root", "slug": "troot"},
            tr_fa: {"name": "foreman-tra", "parent": tr_root, "role": "foreman", "slug": "tra"},
            tr_fb: {"name": "foreman-trb", "parent": tr_root, "role": "foreman", "slug": "trb"},
            tr_a1: {"name": "worker-tra", "parent": tr_fa, "role": "worker", "slug": "tra"},
            tr_a2: {"name": "worker-tra-2", "parent": tr_fa, "role": "worker", "slug": "tra"},
            tr_b1: {"name": "worker-trb", "parent": tr_fb, "role": "worker", "slug": "trb"},
        }
        if unknown:
            tr_panes[tr_u1] = {"name": "worker-tru", "parent": "w9:tunknown",
                               "role": "worker", "slug": "tru"}
        tr_panes.update(extra or {})
        return {"root": root or tr_root, "workspace": "", "panes": tr_panes}

    def tr_write_map(w, data):
        tr_path = w._tree_map_path()
        tr_path.parent.mkdir(parents=True, exist_ok=True)
        tr_path.write_text(json.dumps(data))

    def tr_clear_map(w):
        w._tree_map_path().unlink(missing_ok=True)
        paths.control_file(
            f"herdr-watch-tree.{paths.pane_slug(tr_root)}.json").unlink(missing_ok=True)

    def tr_watcher(label, panes, data=None, seq_map=None):
        tr_seqs = {} if seq_map is None else seq_map
        w, box = fake_watcher(label, tr_seqs, {}, pane_id=tr_root, allow=list(panes),
                              meter=True, refresh="none", coalesce=0.05, hold_max=10.0)
        w.panes = {pid: dict(entry) for pid, entry in panes.items()}
        w.hold_samples = []
        if data is None:
            tr_clear_map(w)
        else:
            tr_write_map(w, data)
        w.reload_tree()
        return w, box

    def tr_recording_deliver(w, box, result=None):
        def deliver(message, recipient=None):
            box.append(message)
            w.test_recipients.append(recipient)
            return result

        w.deliver = deliver
        return deliver

    tr_snap = {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_fb: tr_entry("foreman-trb", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b1: tr_entry("worker-trb", "working"),
    }
    tr_tw, _tr_tbox = fake_watcher("trtick", {}, tr_snap, pane_id=tr_root, meter=True,
                                   refresh="snap", coalesce=0.05, hold_max=10.0)
    tr_write_map(tr_tw, tr_map_data())
    tr_subs: list = []

    def tr_subscribe():
        tr_subs.append(list(tr_tw.watched_ids()))
        tr_tw.subscribed = tr_tw.watched_ids()

    tr_tw.subscribe = tr_subscribe
    tr_tw.tick()
    tr_expected = sorted([tr_fa, tr_fb, tr_a1, tr_a2, tr_b1])
    check("treeroute tick admits map panes",
          tr_tw.tree is not None and tr_tw.allow == sorted(tr_map_data()["panes"])
          and tr_tw.watched_ids() == tr_expected and tr_subs == [tr_expected],
          f"allow={tr_tw.allow} watched={tr_tw.watched_ids()} subs={tr_subs}")

    tr_lw, tr_lbox = tr_watcher("trleaf", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "idle"),
    }, tr_map_data())
    tr_lw.ingest(tr_a1, "idle")
    check("treeroute leaf settle prompts foreman not root",
          tr_lw.test_recipients == [tr_fa] and len(tr_lbox) == 1
          and "[herdr event] worker-tra " in tr_lbox[0],
          f"recipients={tr_lw.test_recipients} box={len(tr_lbox)}")

    (paths.OUT / "foreman-tra.md").write_text("# foreman-tra\n\nfinished\n")
    tr_f_ok = False
    try:
        tr_fw, tr_fbox = tr_watcher("trforeman", {
            tr_root: tr_entry("angel-root", "idle"),
            tr_fa: tr_entry("foreman-tra", "working"),
            tr_a1: tr_entry("worker-tra", "idle"),
        }, tr_map_data())
        tr_fw.ingest(tr_fa, "idle")
        tr_f_ok = (tr_fw.test_recipients == [tr_root] and len(tr_fbox) == 1
                   and "foreman-tra" in (tr_fbox[0] if tr_fbox else ""))
    finally:
        (paths.OUT / "foreman-tra.md").unlink(missing_ok=True)
    check("treeroute foreman settle prompts root", tr_f_ok,
          f"recipients={tr_fw.test_recipients} box={len(tr_fbox)}")

    tr_uw, tr_ubox = tr_watcher("trunknown", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_u1: tr_entry("worker-tru", "working"),
    }, tr_map_data(unknown=True))
    try:
        tr_log_before = paths.LOG.read_text(errors="replace")
    except OSError:
        tr_log_before = ""
    tr_uw.ingest(tr_u1, "idle")
    tr_uw.panes[tr_u1]["status"] = "working"
    tr_uw.ingest(tr_u1, "idle")
    try:
        tr_log_after = paths.LOG.read_text(errors="replace")
    except OSError:
        tr_log_after = ""
    tr_log_segment = tr_log_after[len(tr_log_before):]
    check("treeroute unknown parent falls back to root",
          tr_uw.test_recipients == [tr_root, tr_root]
          and tr_log_segment.count("not in tree map") == 1
          and len(tr_ubox) == 2 and "worker-tru" in tr_ubox[0],
          f"recipients={tr_uw.test_recipients} "
          f"log_count={tr_log_segment.count('not in tree map')} box={len(tr_ubox)}")

    tr_nw, tr_nbox = tr_watcher("trnomap", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "idle"),
    }, data=None)
    tr_nw.ingest(tr_a1, "idle")
    check("treeroute no map keeps legacy direct-children routing",
          tr_nw.tree is None and tr_nw.test_recipients == [tr_root]
          and len(tr_nbox) == 1 and "worker-tra" in tr_nbox[0],
          f"tree={tr_nw.tree} recipients={tr_nw.test_recipients} box={len(tr_nbox)}")

    tr_bw, tr_bw_box = tr_watcher("trbatch", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_fb: tr_entry("foreman-trb", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b1: tr_entry("worker-trb", "working"),
    }, tr_map_data())
    tr_bw.ingest(tr_a1, "idle")
    tr_b_after_a = (list(tr_bw.test_recipients), len(tr_bw_box), sorted(tr_bw.pending))
    tr_bw.ingest(tr_b1, "idle")
    tr_b_after_b = (list(tr_bw.test_recipients), len(tr_bw_box), sorted(tr_bw.pending),
                    "worker-trb" in (tr_bw_box[0] if tr_bw_box else ""),
                    "worker-tra" in (tr_bw_box[0] if tr_bw_box else ""))
    tr_bw.panes[tr_a2]["status"] = "idle"
    tr_bw.run_timers()
    check("treeroute per-recipient batch isolation",
          tr_b_after_a == ([], 0, ["worker-tra"])
          and tr_b_after_b[0] == [tr_fb] and tr_b_after_b[1] == 1
          and tr_b_after_b[2] == ["worker-tra"] and tr_b_after_b[3]
          and not tr_b_after_b[4]
          and tr_bw.test_recipients == [tr_fb, tr_fa] and len(tr_bw_box) == 2
          and "worker-tra" in tr_bw_box[1] and "worker-trb" not in tr_bw_box[1]
          and not tr_bw.pending,
          f"after_a={tr_b_after_a} after_b={tr_b_after_b} "
          f"recipients={tr_bw.test_recipients} pending={list(tr_bw.pending)}")

    tr_sw, tr_sbox = tr_watcher("trsibling", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "working"),
        tr_fb: tr_entry("foreman-trb", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_b3: tr_entry("worker-tra-3", "working"),
    }, tr_map_data(extra={tr_b3: {"name": "worker-tra-3", "parent": tr_fb,
                                  "role": "worker", "slug": "tra"}}))
    tr_sw.ingest(tr_a1, "idle")
    check("treeroute sibling hold scoped by recipient",
          tr_sw.test_recipients == [tr_fa] and len(tr_sbox) == 1 and not tr_sw.pending
          and "[herdr event] worker-tra " in tr_sbox[0]
          and "worker-tra-3" not in tr_sbox[0],
          f"recipients={tr_sw.test_recipients} box={len(tr_sbox)} pending={list(tr_sw.pending)}")

    tr_gw, tr_gbox = tr_watcher("trblocked", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_fb: tr_entry("foreman-trb", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b1: tr_entry("worker-trb", "working"),
    }, tr_map_data())
    tr_gw.ingest(tr_a1, "idle")
    tr_g_after_a = (list(tr_gw.test_recipients), sorted(tr_gw.pending))
    tr_gw.ingest(tr_b1, "blocked")
    check("treeroute blocked bypasses hold per recipient",
          tr_g_after_a == ([], ["worker-tra"])
          and tr_gw.test_recipients == [tr_fb] and len(tr_gbox) == 1
          and "worker-trb" in tr_gbox[0] and "blocked" in tr_gbox[0]
          and sorted(tr_gw.pending) == ["worker-tra"],
          f"after_a={tr_g_after_a} recipients={tr_gw.test_recipients} "
          f"pending={list(tr_gw.pending)}")

    tr_ow, tr_obox = tr_watcher("troutbox", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "idle"),
    }, tr_map_data())
    tr_recording_deliver(tr_ow, tr_obox, result=False)
    tr_ow.ingest(tr_a1, "idle")
    tr_o_recipient = tr_ow.outbox[0].get("recipient") if tr_ow.outbox else None
    try:
        tr_o_rows = [json.loads(line) for line in
                     tr_ow.inbox_path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        tr_o_rows = []
    tr_o_file = tr_o_rows[0].get("recipient") if tr_o_rows else None
    tr_ow.outbox = []
    tr_ow._load_outbox()
    tr_o_loaded = tr_ow.outbox[0].get("recipient") if tr_ow.outbox else None
    check("treeroute per-recipient outbox isolation",
          tr_o_recipient == tr_fa and tr_o_file == tr_fa and tr_o_loaded == tr_fa
          and tr_ow.test_recipients == [tr_fa],
          f"outbox={tr_o_recipient} file={tr_o_file} loaded={tr_o_loaded} "
          f"recipients={tr_ow.test_recipients}")

    tr_mw, tr_mbox = tr_watcher("trmerged", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_fb: tr_entry("foreman-trb", "idle"),
    }, tr_map_data())
    tr_mw.outbox = [
        {"message": "treemer Aone worker-tra", "announced": [("worker-tra", 111)],
         "attempts": 0, "next": 0.0, "enq_wall": time.time(), "recipient": tr_fa},
        {"message": "treemer Bone worker-trb", "announced": [("worker-trb", 222)],
         "attempts": 0, "next": 0.0, "enq_wall": time.time(), "recipient": tr_fb},
        {"message": "treemer Atwo worker-tra-2", "announced": [("worker-tra-2", 333)],
         "attempts": 0, "next": 0.0, "enq_wall": time.time(), "recipient": tr_fa},
    ]
    tr_mw.drain_outbox()
    check("treeroute merged drain stays per recipient",
          tr_mw.test_recipients == [tr_fa, tr_fb] and len(tr_mbox) == 2
          and "treemer Aone" in tr_mbox[0] and "treemer Atwo" in tr_mbox[0]
          and "treemer Bone" not in tr_mbox[0]
          and "treemer Bone" in tr_mbox[1] and "treemer Aone" not in tr_mbox[1]
          and "treemer Atwo" not in tr_mbox[1] and not tr_mw.outbox
          and tr_mw.announced.get("worker-tra") == 111
          and tr_mw.announced.get("worker-tra-2") == 333
          and tr_mw.announced.get("worker-trb") == 222,
          f"recipients={tr_mw.test_recipients} box={tr_mbox} announced={tr_mw.announced}")

    (paths.OUT / "foreman-tra.md").unlink(missing_ok=True)
    tr_qseqs = {"foreman-tra": 5, "worker-tra": 3}
    tr_qw, tr_qbox = tr_watcher("trquiet", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_a1: tr_entry("worker-tra", "idle"),
    }, tr_map_data(), seq_map=tr_qseqs)
    tr_qw.quiet_ms = 0.2
    tr_qw.live_family = lambda slug: ([{"name": "worker-tra", "status": "idle"}]
                                     if slug == "tra" else [])
    tr_qw.arm_stall("foreman-tra")
    tr_qw.handle_stall("foreman-tra")
    check("treeroute quiet stall wakes parent",
          tr_qw.test_recipients == [tr_root] and len(tr_qbox) == 1
          and "quiet" in tr_qbox[0] and "foreman-tra" in tr_qbox[0],
          f"recipients={tr_qw.test_recipients} box={tr_qbox}")

    tr_rw, tr_rbox = tr_watcher("trroot", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
    }, tr_map_data())
    tr_rw.ingest(tr_root, "idle")
    tr_rw.enqueue("angel-root", "idle", tr_root)
    check("treeroute root settle silent",
          not tr_rbox and not tr_rw.test_recipients and not tr_rw.pending,
          f"box={len(tr_rbox)} recipients={tr_rw.test_recipients} pending={list(tr_rw.pending)}")

    tr_xw, tr_xbox = tr_watcher("trmismatch", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "idle"),
    }, data=None)
    tr_write_map(tr_xw, tr_map_data(root="w9:otherroot"))
    tr_list_path = paths.list_file(tr_root)
    tr_list_path.parent.mkdir(parents=True, exist_ok=True)
    tr_list_path.write_text(tr_a1 + "\n")
    tr_x_ok = False
    tr_x_tree = "unset"
    tr_x_allow = None
    try:
        tr_xw.reload_tree()
        tr_x_tree = tr_xw.tree
        tr_x_allow = list(tr_xw.allow)
        tr_xw.ingest(tr_a1, "idle")
        tr_x_ok = (tr_x_tree is None and tr_x_allow == [tr_a1]
                   and tr_xw.test_recipients == [tr_root] and len(tr_xbox) == 1)
    finally:
        tr_list_path.unlink(missing_ok=True)
        tr_clear_map(tr_xw)
    check("treeroute map root mismatch ignored", tr_x_ok,
          f"tree={tr_x_tree} allow={tr_x_allow} recipients={tr_xw.test_recipients}")

    tr_badw, _tr_badbox = tr_watcher("trgarbage", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
    }, tr_map_data())
    tr_bad_tree = tr_badw.tree
    tr_bad_allow = list(tr_badw.allow)
    try:
        tr_bad_log_before = paths.LOG.read_text(errors="replace")
    except OSError:
        tr_bad_log_before = ""
    tr_bad_ok = False
    tr_bad_count = -1
    try:
        tr_badw._tree_map_path().write_text("{not json")
        tr_badw.reload_tree()
        tr_bad_mid_ok = (tr_badw.tree == tr_bad_tree and tr_badw.allow == tr_bad_allow)
        tr_badw.reload_tree()  # second garbage tick: no repeat invalid-map log
        try:
            tr_bad_log_after = paths.LOG.read_text(errors="replace")
        except OSError:
            tr_bad_log_after = ""
        tr_bad_count = tr_bad_log_after[len(tr_bad_log_before):].count("tree map invalid")
        tr_bad_ok = (tr_bad_mid_ok and tr_badw.tree == tr_bad_tree
                     and tr_badw.allow == tr_bad_allow and tr_bad_count == 1)
    finally:
        tr_clear_map(tr_badw)
    check("treeroute garbage map keeps last good tree and logs once", tr_bad_ok,
          f"invalid_logs={tr_bad_count} tree_ok={tr_badw.tree == tr_bad_tree} "
          f"allow={tr_badw.allow}")

    tr_cw, _tr_cbox = tr_watcher("trctrlfile", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_fb: tr_entry("foreman-trb", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b1: tr_entry("worker-trb", "working"),
    }, data=None)
    tr_ctrl_name = f"herdr-watch-tree.{paths.pane_slug(tr_root)}.json"
    # pid_file sits in LEGACY, so the primary (pid-dir) candidate is the
    # LEGACY copy while control_file(map) resolves to the TMP copy: the two
    # candidate dirs differ, and only the control_file copy will exist.
    tr_dummy_pid = paths.LEGACY / f"herdr-watch.{paths.pane_slug(tr_root)}.pid"
    tr_dummy_pid.parent.mkdir(parents=True, exist_ok=True)
    tr_dummy_pid.write_text("1\n")
    tr_ctrl_path = paths.control_file(tr_ctrl_name)
    tr_pid_path = paths.pid_file(tr_root).parent / tr_ctrl_name
    tr_ctrl_ok = False
    tr_ctrl_pid_absent = False
    try:
        tr_pid_path.unlink(missing_ok=True)  # primary pid-dir path absent
        tr_ctrl_path.parent.mkdir(parents=True, exist_ok=True)
        tr_ctrl_path.write_text(json.dumps(tr_map_data()))
        tr_cw.reload_tree()
        tr_ctrl_pid_absent = not tr_pid_path.exists()
        tr_ctrl_ok = (tr_pid_path != tr_ctrl_path and tr_ctrl_pid_absent
                      and tr_cw.tree is not None
                      and tr_cw.allow == sorted(tr_map_data()["panes"])
                      and tr_cw.watched_ids() == tr_expected)
    finally:
        tr_ctrl_path.unlink(missing_ok=True)
        tr_pid_path.unlink(missing_ok=True)
        tr_dummy_pid.unlink(missing_ok=True)
    check("treeroute control-file map admitted when pid-dir absent", tr_ctrl_ok,
          f"allow={tr_cw.allow} watched={tr_cw.watched_ids()} tree={tr_cw.tree is not None} "
          f"pid_absent={tr_ctrl_pid_absent}")

    tr_dw, tr_dbox = tr_watcher("trdead", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
    }, tr_map_data())
    tr_recording_deliver(tr_dw, tr_dbox, result=False)
    tr_dead_root_path = tr_dw._dead_letter_path(tr_root)
    tr_dead_a_path = tr_dw._dead_letter_path(tr_fa)
    tr_dead_root_path.unlink(missing_ok=True)
    tr_dead_a_path.unlink(missing_ok=True)
    tr_dw.outbox = [{"message": "treedead wake worker-tra",
                     "announced": [("worker-tra", 111)],
                     "attempts": paths.OUTBOX_MAX_ATTEMPTS - 1, "next": 0.0,
                     "enq_wall": time.time(), "recipient": tr_fa}]
    tr_dw.drain_outbox()
    tr_dead_a_exists = tr_dead_a_path.exists()
    tr_dead_root_exists = tr_dead_root_path.exists()
    tr_dead_rows: list = []
    if tr_dead_a_exists:
        try:
            tr_dead_rows = [json.loads(line) for line in
                            tr_dead_a_path.read_text().splitlines() if line.strip()]
        except (OSError, ValueError):
            tr_dead_rows = []
    tr_dead_ok = (tr_dead_a_exists and len(tr_dead_rows) == 1
                  and tr_dead_rows[0].get("recipient") == tr_fa
                  and "treedead wake" in str(tr_dead_rows[0].get("message"))
                  and not tr_dead_root_exists and not tr_dw.outbox
                  and tr_dw.test_recipients == [tr_fa])
    tr_dead_a_path.unlink(missing_ok=True)
    check("treeroute dead letter keyed by recipient", tr_dead_ok,
          f"a_exists={tr_dead_a_exists} rows={tr_dead_rows} "
          f"root_exists={tr_dead_root_exists} recipients={tr_dw.test_recipients}")

    # Plain `watch` from a non-root pane: ensure the root watcher only,
    # never construct a second Watcher; from the root pane: unchanged.
    tr_ps_root = "w9:tpsroot"
    tr_ps_fa = "w9:tpsfa"
    paths.write_tree_map(tr_ps_root, {"root": tr_ps_root, "workspace": "", "panes": {
        tr_ps_root: {"name": "angel-root", "parent": None, "role": "root", "slug": "tpsroot"},
        tr_ps_fa: {"name": "foreman-tps", "parent": tr_ps_root, "role": "foreman", "slug": "tps"}}})
    tr_ps_calls = {"ensure": [], "watcher": [], "loop": []}

    class _TrPsWatcher:
        def __init__(self, pane, ws=""):
            tr_ps_calls["watcher"].append(pane)

        def loop(self):
            tr_ps_calls["loop"].append(True)
            return 0

    def tr_ps_args(pane_arg):
        return argparse.Namespace(selftest=False, stop=False, restart=False, print_wake=None,
                                  print_wake_status=None, wake_status=None,
                                  pane=pane_arg, workspace="")

    tr_ps_real = _cap((paths, "refuse_leaf"), (spawn, "ensure_watcher"), (watcher_mod, "Watcher"))
    tr_ps_nonroot_ok = False
    tr_ps_nonroot_detail = "not run"
    tr_ps_root_ok = False
    tr_ps_root_detail = "not run"
    try:
        _set([(paths, "refuse_leaf", lambda *_a, **_k: None),
              (spawn, "ensure_watcher", lambda pane: tr_ps_calls["ensure"].append(pane) or "watcher running (pid 999) for root w9:tpsroot"),
              (watcher_mod, "Watcher", _TrPsWatcher)])
        tr_ps_rc, tr_ps_out = _capout(lambda: watcher_mod.cmd_watch(tr_ps_args(tr_ps_fa)))
        tr_ps_nonroot_ok = (tr_ps_rc == 0 and tr_ps_calls["ensure"] == [tr_ps_fa]
                            and not tr_ps_calls["watcher"] and not tr_ps_calls["loop"]
                            and tr_ps_fa in tr_ps_out and tr_ps_root in tr_ps_out
                            and "no second watcher" in tr_ps_out)
        tr_ps_nonroot_detail = (f"rc={tr_ps_rc} ensure={tr_ps_calls['ensure']} "
                                f"watcher={tr_ps_calls['watcher']} loop={tr_ps_calls['loop']} out={tr_ps_out.strip()!r}")
        tr_ps_root_rc, _tr_ps_root_out = _capout(lambda: watcher_mod.cmd_watch(tr_ps_args(tr_ps_root)))
        tr_ps_root_ok = (tr_ps_root_rc == 0 and tr_ps_calls["ensure"] == [tr_ps_fa]
                         and tr_ps_calls["watcher"] == [tr_ps_root] and tr_ps_calls["loop"] == [True])
        tr_ps_root_detail = (f"rc={tr_ps_root_rc} ensure={tr_ps_calls['ensure']} "
                             f"watcher={tr_ps_calls['watcher']} loop={tr_ps_calls['loop']}")
    finally:
        _uncap(tr_ps_real)
        paths.tree_map_file(tr_ps_root).unlink(missing_ok=True)
    check("treeroute plain watch from non-root pane ensures root watcher, starts no second Watcher",
          tr_ps_nonroot_ok, tr_ps_nonroot_detail)
    check("treeroute plain watch from root pane starts Watcher, no ensure",
          tr_ps_root_ok, tr_ps_root_detail)
    # 47. treelife: tree map contract (paths), ensure/cli/doctor/prune root
    #     semantics. Iso TMP only; stubs only, never a real watcher/signal.
    def _t47_entry(parent=None, name=""):
        return {"name": name, "parent": parent, "role": "", "slug": ""}

    def _t47_write(root, panes, declared=None, workspace="ws47"):
        paths.write_tree_map(root, {"root": root if declared is None else declared,
                                    "workspace": workspace, "panes": panes})

    # (a) resolve_root: no-map, grandchild chain, longest-chain tiebreak,
    #     broken parent -> declared, cycle terminates, corrupt ignored.
    _t47_write("w9:t47root", {"w9:t47root": _t47_entry(None),
                              "w9:t47mid": _t47_entry("w9:t47root"),
                              "w9:t47leaf": _t47_entry("w9:t47mid")})
    _t47_write("w9:t47short", {"w9:t47short": _t47_entry(None),
                               "w9:t47multi": _t47_entry("w9:t47short")})
    _t47_write("w9:t47long", {"w9:t47long": _t47_entry(None),
                              "w9:t47lmid": _t47_entry("w9:t47long"),
                              "w9:t47multi": _t47_entry("w9:t47lmid")})
    _t47_write("w9:t47oroot", {"w9:t47oroot": _t47_entry(None),
                               "w9:t47orphan": _t47_entry("w9:t47missing")})
    _t47_write("w9:t47cya", {"w9:t47cya": _t47_entry("w9:t47cyb"),
                             "w9:t47cyb": _t47_entry("w9:t47cya")})
    _t47_corrupt = paths.tree_map_file("w9:t47croot")
    _t47_corrupt.parent.mkdir(parents=True, exist_ok=True)
    _t47_corrupt.write_text("{not json")
    check("treelife 47a resolve_root: no-map/grandchild/longest-chain/broken->declared/cycle/corrupt",
          paths.resolve_root("") == ""
          and paths.resolve_root("w9:t47none") == "w9:t47none"
          and paths.resolve_root("w9:t47leaf") == "w9:t47root"
          and paths.resolve_root("w9:t47multi") == "w9:t47long"
          and paths.resolve_root("w9:t47orphan") == "w9:t47oroot"
          and paths.resolve_root("w9:t47cya") == "w9:t47cyb"
          and paths.read_tree_map_file(_t47_corrupt) is None
          and paths.resolve_root("w9:t47c-specific") == "w9:t47c-specific",
          f"leaf={paths.resolve_root('w9:t47leaf')!r} multi={paths.resolve_root('w9:t47multi')!r} "
          f"orphan={paths.resolve_root('w9:t47orphan')!r} cycle={paths.resolve_root('w9:t47cya')!r}")

    # (b) read_allow: root-with-map root-first; non-root arg legacy verbatim;
    #     missing legacy []; corrupt map -> legacy.
    _t47_write("w9:t47rootb", {"w9:t47rootb": _t47_entry(None),
                               "w9:t47achild": _t47_entry("w9:t47rootb"),
                               "w9:t47zchild": _t47_entry("w9:t47rootb")})
    paths.list_file("w9:t47leafb").write_text("\n w9:t47x \n\nw9:t47y\n")
    _t47_corrupt.parent.mkdir(parents=True, exist_ok=True)
    paths.list_file("w9:t47croot").write_text("w9:t47leg\n")
    _t47_write("w9:t47emptyroot", {})
    paths.list_file("w9:t47emptyroot").write_text("w9:t47legempty\n")
    _t47_write("w9:t47strroot", {"w9:t47strroot": "oops",
                                 "w9:t47strkid": _t47_entry("w9:t47strroot")})
    paths.list_file("w9:t47strroot").write_text("w9:t47legstr\n")
    check("treelife 47b read_allow: root-first keys; non-root legacy verbatim; corrupt->legacy; empty/str panes->legacy",
          paths.read_allow("w9:t47rootb") == ["w9:t47rootb", "w9:t47achild", "w9:t47zchild"]
          and paths.read_allow("w9:t47leafb") == ["w9:t47x", "w9:t47y"]
          and paths.legacy_allow("w9:t47leafb") == ["w9:t47x", "w9:t47y"]
          and paths.read_allow("w9:t47missingpane") == []
          and paths.read_allow("w9:t47croot") == ["w9:t47leg"]
          and paths.read_allow("w9:t47emptyroot") == ["w9:t47legempty"]
          and paths.read_allow("w9:t47strroot") == ["w9:t47legstr"],
          f"root={paths.read_allow('w9:t47rootb')} leaf={paths.read_allow('w9:t47leafb')} "
          f"corrupt={paths.read_allow('w9:t47croot')} empty={paths.read_allow('w9:t47emptyroot')} "
          f"str={paths.read_allow('w9:t47strroot')}")

    # (c) record_tree_spawn: root-created exact schema; non-root spawner
    #     writes only the root map; existing workspace preserved.
    _t47_croot_ret = paths.record_tree_spawn("w9:t47sroot", "w9:t47schild", "worker-t47",
                                             "worker", "t47slug", "ws-tree47")
    _t47_cdata = paths.read_tree_map("w9:t47sroot")
    _t47_croot2_ret = paths.record_tree_spawn("w9:t47schild", "w9:t47sgrand", "worker-t47g",
                                              "reviewer", "t47gslug", "ws-other47")
    _t47_cdata2 = paths.read_tree_map("w9:t47sroot")
    _t47_write("w9:t47wroot", {"w9:t47wroot": _t47_entry(None)}, workspace="")
    paths.record_tree_spawn("w9:t47wroot", "w9:t47wchild", "worker-t47w", "worker", "t47wslug", "ws-fill47")
    _t47_wdata = paths.read_tree_map("w9:t47wroot")
    check("treelife 47c record_tree_spawn: root schema, non-root->root map only, workspace preserved/filled",
          _t47_croot_ret == "w9:t47sroot"
          and _t47_cdata == {"root": "w9:t47sroot", "workspace": "ws-tree47", "panes": {
              "w9:t47sroot": {"name": "", "parent": None, "role": "", "slug": ""},
              "w9:t47schild": {"name": "worker-t47", "parent": "w9:t47sroot",
                               "role": "worker", "slug": "t47slug"}}}
          and _t47_croot2_ret == "w9:t47sroot"
          and _t47_cdata2 is not None and _t47_cdata2.get("workspace") == "ws-tree47"
          and (_t47_cdata2 or {}).get("panes", {}).get("w9:t47sgrand") == {
              "name": "worker-t47g", "parent": "w9:t47schild", "role": "reviewer", "slug": "t47gslug"}
          and not paths.tree_map_file("w9:t47schild").exists()
          and (_t47_wdata or {}).get("workspace") == "ws-fill47",
          f"data={_t47_cdata} data2={_t47_cdata2} w={_t47_wdata}")

    # (d) remove_tree_panes: non-root rewrite, root deletion, absent no-op,
    #     corrupt untouched.
    _t47_write("w9:t47droot", {"w9:t47droot": _t47_entry(None),
                               "w9:t47dc1": _t47_entry("w9:t47droot"),
                               "w9:t47dc2": _t47_entry("w9:t47droot")})
    _t47_dfile = paths.tree_map_file("w9:t47droot")
    _t47_r1 = paths.remove_tree_panes(["w9:t47dc1"])
    _t47_after = paths.read_tree_map_file(_t47_dfile)
    _t47_r2 = paths.remove_tree_panes(["w9:t47absent"])
    _t47_r3 = paths.remove_tree_panes(["w9:t47droot"])
    _t47_write("w9:t47dkeep", {"w9:t47dkeep": _t47_entry(None),
                               "w9:t47dkid": _t47_entry("w9:t47dkeep")})
    _t47_keep_before = paths.tree_map_file("w9:t47dkeep").read_text()
    _t47_r4 = paths.remove_tree_panes(["w9:t47absent2"])
    _t47_corrupt_bytes = _t47_corrupt.read_bytes()
    _t47_r5 = paths.remove_tree_panes(["w9:t47dcorruptpane"])
    _t47_write("w9:t47dnoroot", {"w9:t47dnkid": _t47_entry("w9:t47dnoroot"),
                                 "w9:t47dnkid2": _t47_entry("w9:t47dnoroot")})
    _t47_r6 = paths.remove_tree_panes(["w9:t47dnkid"])
    _t47_noroot_after = paths.read_tree_map_file(paths.tree_map_file("w9:t47dnoroot"))
    _t47_write("w9:t47dabsroot", {"w9:t47dabs1": _t47_entry("w9:t47dabsroot"),
                                 "w9:t47dabs2": _t47_entry("w9:t47dabsroot")})
    _t47_r7 = paths.remove_tree_panes(["w9:t47dabsroot"])
    _t47_write("w9:t47dsingle", {"w9:t47dsinglekid": _t47_entry("w9:t47dsingle")})
    _t47_r8 = paths.remove_tree_panes(["w9:t47dsinglekid"])
    check("treelife 47d remove_tree_panes: rewrite/root-deletes/absent-noop/corrupt-untouched/no-root-entry-child-only/absent-root-delete/empty-remaining-unlink",
          _t47_r1 == [] and _t47_after is not None
          and sorted(_t47_after["panes"]) == ["w9:t47dc2", "w9:t47droot"]
          and _t47_r2 == [] and _t47_r3 == ["w9:t47droot"] and not _t47_dfile.exists()
          and _t47_r4 == [] and paths.tree_map_file("w9:t47dkeep").read_text() == _t47_keep_before
          and _t47_r5 == [] and _t47_corrupt.read_bytes() == _t47_corrupt_bytes
          and _t47_r6 == [] and _t47_noroot_after is not None
          and sorted(_t47_noroot_after["panes"]) == ["w9:t47dnkid2"]
          and _t47_r7 == ["w9:t47dabsroot"] and not paths.tree_map_file("w9:t47dabsroot").exists()
          and _t47_r8 == [] and not paths.tree_map_file("w9:t47dsingle").exists(),
          f"r1={_t47_r1} after={_t47_after} r3={_t47_r3} r5={_t47_r5} r6={_t47_r6} noroot={_t47_noroot_after} r7={_t47_r7} r8={_t47_r8}")

    # (e) ensure_watcher non-root: resolve->root, every pid/log/dead call
    #     keyed root, Popen --pane root + tree workspace, suffix strings.
    _t47e_real = _cap((paths, "TMP"), (paths, "read_pid"), (paths, "pid_alive"),
                      (paths, "_pid_is_our_watcher"), (paths, "watcher_log_file"),
                      (paths, "dead_file"), (paths, "pid_file"), (paths, "self_ws"),
                      (paths, "resolve_root"), (paths, "read_tree_map"),
                      (fcntl, "flock"), (subprocess, "Popen"), (time, "sleep"))
    _t47e_real_flock = next(v for _m, _n, v in _t47e_real if _n == "flock")
    _t47e_tmp = paths.TMP / "selftest-t47e-tmp"
    shutil.rmtree(_t47e_tmp, ignore_errors=True)
    _t47e_tmp.mkdir(parents=True, exist_ok=True)
    _t47e_rec: dict = {"resolve": [], "read_pid": [], "log": [], "dead": [], "pidfile": [],
                       "tree": [], "popen": [], "sleep": [], "our_check": []}
    _t47e_state = {"pid": None, "alive": False, "our": False}

    def _t47e_flock(fd, op):
        return _t47e_real_flock(fd, op)

    class _T47eChild:
        pid = 999002

    def _t47e_popen(cmd, **_kw):
        _t47e_rec["popen"].append(list(cmd))
        return _T47eChild()

    def _t47e_sleep(seconds):
        _t47e_rec["sleep"].append(seconds)

    try:
        _set([(paths, "TMP", _t47e_tmp),
              (paths, "resolve_root", lambda pane: _t47e_rec["resolve"].append(pane) or "w9:t47eroot"),
              (paths, "read_pid", lambda pane: _t47e_rec["read_pid"].append(pane) or _t47e_state["pid"]),
              (paths, "pid_alive", lambda pid: _t47e_state["alive"]),
              (paths, "_pid_is_our_watcher", lambda pid, pane: _t47e_rec["our_check"].append((pid, pane)) or _t47e_state["our"]),
              (paths, "watcher_log_file", lambda pane: _t47e_rec["log"].append(pane) or (_t47e_tmp / "watcher.log")),
              (paths, "dead_file", lambda pane: _t47e_rec["dead"].append(pane) or (_t47e_tmp / "watcher.dead")),
              (paths, "pid_file", lambda pane: _t47e_rec["pidfile"].append(pane) or (_t47e_tmp / "watcher.pid")),
              (paths, "self_ws", lambda: "ws-caller47"),
              (paths, "read_tree_map", lambda root: _t47e_rec["tree"].append(root) or {
                  "root": root, "workspace": "ws-tree47e", "panes": {}}),
              (fcntl, "flock", _t47e_flock), (subprocess, "Popen", _t47e_popen),
              (time, "sleep", _t47e_sleep)])
        _t47e_started = spawn.ensure_watcher("w9:t47eleaf")
        _t47e_cmd = _t47e_rec["popen"][0] if _t47e_rec["popen"] else []
        _t47e_started_rec = {k: list(v) for k, v in _t47e_rec.items()}
        for _k in _t47e_rec:
            _t47e_rec[_k] = []
        _t47e_state.update(pid=999002, alive=True, our=True)
        _t47e_running = spawn.ensure_watcher("w9:t47eleaf")
    finally:
        _uncap(_t47e_real)
        shutil.rmtree(_t47e_tmp, ignore_errors=True)
    check("treelife 47e ensure non-root: root-keyed calls, tree workspace, started/running suffix",
          _t47e_started == "watcher started (pid 999002) for root w9:t47eroot"
          and _t47e_started_rec["resolve"] == ["w9:t47eleaf"]
          and _t47e_started_rec["read_pid"] == ["w9:t47eroot"]
          and _t47e_started_rec["log"] == ["w9:t47eroot"]
          and _t47e_started_rec["dead"] == ["w9:t47eroot"]
          and _t47e_started_rec["pidfile"] == ["w9:t47eroot"]
          and _t47e_started_rec["tree"] == ["w9:t47eroot"]
          and "--pane" in _t47e_cmd and _t47e_cmd[_t47e_cmd.index("--pane") + 1] == "w9:t47eroot"
          and "--workspace" in _t47e_cmd and _t47e_cmd[_t47e_cmd.index("--workspace") + 1] == "ws-tree47e"
          and _t47e_running == "watcher running (pid 999002) for root w9:t47eroot"
          and _t47e_rec["popen"] == []
          and _t47e_rec["our_check"] == [(999002, "w9:t47eroot")],
          f"started={_t47e_started!r} cmd={_t47e_cmd} rec={_t47e_started_rec} running={_t47e_running!r}")

    # (f) cli watch intercept: non-root restart ensures root once via cli
    #     (cmd_watch never called); root restart falls through; non-root
    #     stop (incl. both flags) refuses with rc1 and no ensure.
    _t47f_real = _cap((paths, "refuse_leaf"), (paths, "resolve_root"), (paths, "_tail_lines"),
                      (paths, "self_pane"), (spawn, "ensure_watcher"), (watcher_mod, "cmd_watch"))
    _t47f_rec: dict = {"refuse": [], "ensure": [], "cmd": [], "tail": []}
    _t47f_env = {"pane": ""}
    _t47f_rootmap = {"w9:t47fleaf": "w9:t47froot", "w9:t47froot": "w9:t47froot"}

    def _t47f_tail(path, count=200):
        _t47f_rec["tail"].append((path, count))
        return ["tail-line-1", "tail-line-2"]

    def _t47f_reset():
        for _k in _t47f_rec:
            _t47f_rec[_k] = []

    try:
        _set([(paths, "refuse_leaf", lambda action: _t47f_rec["refuse"].append(action) or None),
              (paths, "resolve_root", lambda pane: _t47f_rootmap.get(pane, pane)),
              (paths, "self_pane", lambda: _t47f_env["pane"]),
              (paths, "_tail_lines", _t47f_tail),
              (spawn, "ensure_watcher", lambda pane: _t47f_rec["ensure"].append(pane)
               or "watcher started (pid 999004) for root w9:t47froot"),
              (watcher_mod, "cmd_watch", lambda args: _t47f_rec["cmd"].append(args) or 0)])
        _t47f_reset()
        _f1_rc, _f1_out = _capout(lambda: cli.main(["watch", "--restart", "--pane", "w9:t47fleaf"]))
        _f1 = (_f1_rc == 0 and _t47f_rec["ensure"] == ["w9:t47fleaf"] and _t47f_rec["cmd"] == []
               and "watcher started (pid 999004) for root w9:t47froot" in _f1_out
               and "tail-line-1" in _f1_out and "tail-line-2" in _f1_out
               and _t47f_rec["tail"] and _t47f_rec["tail"][0][1] == 4
               and _t47f_rec["refuse"] == ["run the watcher"])
        _t47f_reset()
        _f2_rc, _f2_out = _capout(lambda: cli.main(["watch", "--restart", "--pane", "w9:t47froot"]))
        _f2 = (_f2_rc == 0 and len(_t47f_rec["cmd"]) == 1 and _t47f_rec["ensure"] == []
               and _t47f_rec["refuse"] == ["run the watcher"])
        _t47f_reset()
        _f3_rc, _f3_out = _capout(lambda: cli.main(["watch", "--stop", "--pane", "w9:t47fleaf"]))
        _f3_text = "watch --stop from non-root w9:t47fleaf does not stop the tree watcher for root w9:t47froot"
        _f3 = (_f3_rc == 1 and _f3_out.strip() == _f3_text
               and _t47f_rec["ensure"] == [] and _t47f_rec["cmd"] == [])
        _t47f_reset()
        _f4_rc, _f4_out = _capout(lambda: cli.main(
            ["watch", "--stop", "--restart", "--pane", "w9:t47fleaf"]))
        _f4 = (_f4_rc == 1 and _f4_out.strip() == _f3_text
               and _t47f_rec["ensure"] == [] and _t47f_rec["cmd"] == [])
        _t47f_reset()
        _t47f_env["pane"] = "w9:t47fleaf"
        _f5_rc, _f5_out = _capout(lambda: cli.main(["watch", "--stop", "--pane", "w9:t47froot"]))
        _f5 = (_f5_rc == 1 and _f5_out.strip() == _f3_text
               and _t47f_rec["ensure"] == [] and _t47f_rec["cmd"] == [])
        _t47f_env["pane"] = ""
    finally:
        _uncap(_t47f_real)
    check("treelife 47f cli intercept: non-root restart ensure+tail rc0; root falls through; non-root stop rc1; env-leaf stop --pane root rc1",
          _f1 and _f2 and _f3 and _f4 and _f5,
          f"f1={_f1} f2={_f2} f3={_f3} f4={_f4} f5={_f5} out1={_f1_out!r} out3={_f3_out!r} out5={_f5_out!r}")

    # (g) doctor/status non-root: root resolved once, pid/dead/allow keyed
    #     root, foreman FAIL / worker WARN exact Q7 label, status restart hint.
    _t47g_rec: dict = {"resolve": [], "read_pid": [], "dead": [], "allow": []}
    _t47g_state = {"pid": None, "dead": None, "alive": False}
    _t47g_label = ("watcher pid for w9:pSelf (root w9:t47groot) (none) "
                   "-> orq watch --restart --pane w9:t47groot")
    _t47g_dead_line = "watcher dead since 2026-01-01T00:00:00Z: boom"
    _t47g_dead_label = f"{_t47g_dead_line} -> orq watch --restart --pane w9:t47groot"
    _t47g_saved = _doctor_stubs("foreman")
    try:
        _t47g_saved2 = _set([
            (paths, "resolve_root", lambda pane: _t47g_rec["resolve"].append(pane) or "w9:t47groot"),
            (paths, "read_pid", lambda pane: _t47g_rec["read_pid"].append(pane) or _t47g_state["pid"]),
            (paths, "watcher_dead", lambda pane: _t47g_rec["dead"].append(pane) or _t47g_state["dead"]),
            (paths, "pid_alive", lambda pid: _t47g_state["alive"]),
            (paths, "read_allow", lambda pane: _t47g_rec["allow"].append(pane) or []),
        ])
        try:
            _t47g_fore_rc, _t47g_fore = _capout(lambda: status_doctor.cmd_doctor(None))
            paths.caller_role = lambda: "worker"
            _t47g_leaf_rc, _t47g_leaf = _capout(lambda: status_doctor.cmd_doctor(None))
            paths.caller_role = lambda: "foreman"
            _t47g_status_rc, _t47g_status = _capout(
                lambda: status_doctor.cmd_status(argparse.Namespace(slug=None)))
            _t47g_state["dead"] = _t47g_dead_line
            _t47g_dead_fore_rc, _t47g_dead_fore = _capout(lambda: status_doctor.cmd_doctor(None))
            _t47g_dead_status_rc, _t47g_dead_status = _capout(
                lambda: status_doctor.cmd_status(argparse.Namespace(slug=None)))
            _t47g_state.update(dead=None, pid=999007, alive=True)
            _t47g_run_status_rc, _t47g_run_status = _capout(
                lambda: status_doctor.cmd_status(argparse.Namespace(slug=None)))
        finally:
            _uncap(_t47g_saved2)
    finally:
        _uncap(_t47g_saved)
    check("treelife 47g doctor/status non-root: root-keyed pid/dead/allow, FAIL/WARN label, status hint, dead+running suffixes",
          f"FAIL {_t47g_label}" in _t47g_fore and f"WARN {_t47g_label}" in _t47g_leaf
          and "watcher: not running  -> orq watch --restart --pane w9:t47groot" in _t47g_status
          and f"FAIL {_t47g_dead_label}" in _t47g_dead_fore
          and f"FAIL {_t47g_dead_label}" in _t47g_dead_status
          and "watcher pid 999007 (running) for root w9:t47groot" in _t47g_run_status
          and _t47g_rec["resolve"] and all(p == "w9:pSelf" for p in _t47g_rec["resolve"])
          and _t47g_rec["read_pid"] and all(p == "w9:t47groot" for p in _t47g_rec["read_pid"])
          and _t47g_rec["dead"] and all(p == "w9:t47groot" for p in _t47g_rec["dead"])
          and _t47g_rec["allow"] and all(p == "w9:t47groot" for p in _t47g_rec["allow"]),
          f"resolve={_t47g_rec['resolve']} pid={_t47g_rec['read_pid']} dead={_t47g_rec['dead']} "
          f"allow={_t47g_rec['allow']} dead_fore={_t47g_dead_fore.strip().splitlines()[-2:] if _t47g_dead_fore.strip() else []} "
          f"run_status={_t47g_run_status.strip().splitlines()[:3] if _t47g_run_status.strip() else []}")

    # (h) prune tree pass: dead entries removed, dead-root map deleted +
    #     stop once, self-root kept though not live; dry-run counts only.
    _t47h_real = _cap((paths, "refuse_leaf"), (prune, "live_session_ids"), (prune, "session_roots"),
                      (prune, "list_sessions"), (paths, "agent_rows"), (paths, "self_pane"),
                      (paths, "self_ws"), (paths, "snapshot_agents"), (paths, "delete_session"),
                      (registry, "load_registry"), (registry, "registry_update"),
                      (paths, "stop_watcher"), (paths, "pane_rows"), (paths, "TMP"), (paths, "LEGACY"))
    _t47h_tmp = paths.TMP / "selftest-t47h-tmp"
    shutil.rmtree(_t47h_tmp, ignore_errors=True)
    _t47h_tmp.mkdir(parents=True, exist_ok=True)
    _t47h_live = {"w9:t47hrootA", "w9:t47hgood"}
    _t47h_stop: list = []

    def _t47h_write(root, panes):
        paths.write_tree_map(root, {"root": root, "workspace": "ws47h", "panes": panes})

    try:
        _set([(paths, "refuse_leaf", lambda *_a, **_k: None),
              (prune, "live_session_ids", lambda: set()), (prune, "session_roots", lambda: []),
              (prune, "list_sessions", lambda *_a, **_k: []),
              (paths, "agent_rows", lambda *a, **_k: []),
              (paths, "self_pane", lambda: "w9:t47hself"), (paths, "self_ws", lambda: ""),
              (paths, "snapshot_agents", lambda: [
                  {"pane_id": p} for p in sorted(_t47h_live)]),
              (paths, "delete_session", lambda s: True),
              (registry, "load_registry", lambda: {}),
              (registry, "registry_update", lambda _mut: []),
              (paths, "stop_watcher", lambda pane: _t47h_stop.append(pane) or None),
              (paths, "pane_rows", lambda *a, **_k: []),
              (paths, "TMP", _t47h_tmp), (paths, "LEGACY", _t47h_tmp)])
        _t47h_write("w9:t47hrootA", {"w9:t47hrootA": _t47_entry(None),
                                     "w9:t47hgood": _t47_entry("w9:t47hrootA"),
                                     "w9:t47hdead1": _t47_entry("w9:t47hrootA")})
        _t47h_write("w9:t47hrootB", {"w9:t47hrootB": _t47_entry(None),
                                     "w9:t47hkid1": _t47_entry("w9:t47hrootB"),
                                     "w9:t47hkid2": _t47_entry("w9:t47hrootB")})
        _t47h_write("w9:t47hself", {"w9:t47hself": _t47_entry(None),
                                    "w9:t47hdeadkid": _t47_entry("w9:t47hself")})
        _t47h_write("w9:t47hrootC", {"w9:t47hkid3": _t47_entry("w9:t47hrootC"),
                                     "w9:t47hkid4": _t47_entry("w9:t47hrootC")})
        _t47h_dry_rc, _t47h_dry = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=False, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        _t47h_dry_ok = (_t47h_dry_rc == 0 and "watch-list entries for dead panes: 7" in _t47h_dry
                        and sorted((paths.read_tree_map("w9:t47hrootA") or {}).get("panes", {}))
                        == ["w9:t47hdead1", "w9:t47hgood", "w9:t47hrootA"]
                        and paths.tree_map_file("w9:t47hrootB").exists()
                        and paths.tree_map_file("w9:t47hrootC").exists()
                        and _t47h_stop == [])
        _t47h_apply_rc, _t47h_apply = _capout(lambda: prune.cmd_prune(argparse.Namespace(
            apply=True, close_orphans=False, older_than=1.0, idle_hours=2.0, all_workspaces=True)))
        _t47h_a = paths.read_tree_map("w9:t47hrootA")
        _t47h_c = paths.read_tree_map("w9:t47hself")
        _t47h_apply_ok = (_t47h_apply_rc == 0 and "pruned 7 pane id(s)" in _t47h_apply
                          and sorted((_t47h_a or {}).get("panes", {})) == ["w9:t47hgood", "w9:t47hrootA"]
                          and not paths.tree_map_file("w9:t47hrootB").exists()
                          and not paths.tree_map_file("w9:t47hrootC").exists()
                          and sorted((_t47h_c or {}).get("panes", {})) == ["w9:t47hself"]
                          and _t47h_stop == ["w9:t47hrootB", "w9:t47hrootC"])
        _t47h_dry_n = re.search(r"watch-list entries for dead panes: (\d+)", _t47h_dry)
        _t47h_apply_n = re.search(r"pruned (\d+) pane id", _t47h_apply)
        _t47h_counts_match = bool(_t47h_dry_n and _t47h_apply_n
                                  and _t47h_dry_n.group(1) == _t47h_apply_n.group(1) == "7")
    finally:
        _uncap(_t47h_real)
        shutil.rmtree(_t47h_tmp, ignore_errors=True)
    check("treelife 47h prune tree: dry counts only; apply removes dead, deletes dead-root+stop incl absent-root-entry, keeps self-root; dry==apply count",
          _t47h_dry_ok and _t47h_apply_ok and _t47h_counts_match,
          f"dry_ok={_t47h_dry_ok} dry_tail={_t47h_dry.strip().splitlines()[-3:] if _t47h_dry.strip() else []} "
          f"apply_ok={_t47h_apply_ok} stop={_t47h_stop} apply_tail={_t47h_apply.strip().splitlines()[-3:] if _t47h_apply.strip() else []}")

    # (i) stop_watcher: no pid -> None (returns before unlink, file kept);
    #     foreign/dead/kill-raises -> None+unlink; alive-after-SIGTERM -> None,
    #     file kept; verified -> [(pid, SIGTERM)], flips dead, unlink, returns pid.
    _t47_stop_real = _cap((paths, "read_pid"), (paths, "pid_alive"),
                          (paths, "_pid_is_our_watcher"), (os, "kill"), (time, "sleep"))
    _t47_stop = {"pid": None, "alive": False, "our": False, "sig": [],
                 "raise_lookup": False, "stay_alive": False}

    def _t47_kill(pid, sig):
        _t47_stop["sig"].append((pid, sig))
        if _t47_stop["raise_lookup"]:
            raise ProcessLookupError(pid)
        if sig == signal.SIGTERM and not _t47_stop["stay_alive"]:
            _t47_stop["alive"] = False

    _t47_pid_path = paths.pid_file("w9:t47stop")

    def _t47_seed(pid_value):
        _t47_pid_path.parent.mkdir(parents=True, exist_ok=True)
        _t47_pid_path.write_text(str(pid_value))
        _t47_stop["sig"] = []

    try:
        _set([(paths, "read_pid", lambda pane: _t47_stop["pid"]),
              (paths, "pid_alive", lambda pid: _t47_stop["alive"]),
              (paths, "_pid_is_our_watcher", lambda pid, pane: _t47_stop["our"]),
              (os, "kill", _t47_kill), (time, "sleep", lambda *_a, **_k: None)])
        _t47_seed(424240)
        _t47_stop.update(pid=None, alive=False, our=False, raise_lookup=False, stay_alive=False)
        _i_nopid = paths.stop_watcher("w9:t47stop")
        _i_nopid_sig = list(_t47_stop["sig"])
        _i_nopid_kept = _t47_pid_path.exists()
        _t47_seed(424242)
        _t47_stop.update(pid=424242, alive=True, our=False, raise_lookup=False, stay_alive=False)
        _i_foreign = paths.stop_watcher("w9:t47stop")
        _i_foreign_sig = list(_t47_stop["sig"])
        _i_foreign_gone = not _t47_pid_path.exists()
        _t47_seed(424243)
        _t47_stop.update(pid=424243, alive=False, our=True, raise_lookup=False, stay_alive=False)
        _i_dead = paths.stop_watcher("w9:t47stop")
        _i_dead_sig = list(_t47_stop["sig"])
        _i_dead_gone = not _t47_pid_path.exists()
        _t47_seed(424245)
        _t47_stop.update(pid=424245, alive=True, our=True, raise_lookup=True, stay_alive=False)
        _i_lookup = paths.stop_watcher("w9:t47stop")
        _i_lookup_sig = list(_t47_stop["sig"])
        _i_lookup_gone = not _t47_pid_path.exists()
        _t47_seed(424246)
        _t47_stop.update(pid=424246, alive=True, our=True, raise_lookup=False, stay_alive=True)
        _i_stay = paths.stop_watcher("w9:t47stop")
        _i_stay_sig = list(_t47_stop["sig"])
        _i_stay_kept = _t47_pid_path.exists()
        _t47_seed(424244)
        _t47_stop.update(pid=424244, alive=True, our=True, raise_lookup=False, stay_alive=False)
        _i_ok = paths.stop_watcher("w9:t47stop")
        _i_ok_sig = list(_t47_stop["sig"])
        _i_ok_gone = not _t47_pid_path.exists()
    finally:
        _uncap(_t47_stop_real)
    check("treelife 47i stop_watcher: nopid None kept; foreign/dead/lookup None+unlink; stay-alive None kept; verified SIGTERM+pid",
          _i_nopid is None and _i_nopid_sig == [] and _i_nopid_kept
          and _i_foreign is None and _i_foreign_sig == [] and _i_foreign_gone
          and _i_dead is None and _i_dead_sig == [] and _i_dead_gone
          and _i_lookup is None and _i_lookup_sig == [(424245, signal.SIGTERM)] and _i_lookup_gone
          and _i_stay is None and _i_stay_sig == [(424246, signal.SIGTERM)] and _i_stay_kept
          and _i_ok == 424244 and _i_ok_sig == [(424244, signal.SIGTERM)] and _i_ok_gone,
          f"foreign={_i_foreign}/{_i_foreign_sig} dead={_i_dead}/{_i_dead_sig} "
          f"lookup={_i_lookup}/{_i_lookup_sig} stay={_i_stay}/{_i_stay_sig} ok={_i_ok}/{_i_ok_sig}")
    _t47_pid_path.unlink(missing_ok=True)

    # (j) C-tree: write_tree_map is atomic (sibling .{pid}.tmp replaced, none
    #     left) and round-trips; tree_map_lock is a real TMP flock: a second
    #     LOCK_NB probe blocks while held, succeeds after release (finally
    #     in the contextmanager closes the fd).
    _t47j_root = "w9:t47jroot"
    _t47j_data = {"root": _t47j_root, "workspace": "ws47j",
                  "panes": {_t47j_root: _t47_entry(None)}}
    paths.write_tree_map(_t47j_root, _t47j_data)
    _t47j_path = paths.tree_map_file(_t47j_root)
    _t47j_leftovers = [p.name for p in _t47j_path.parent.iterdir()
                       if p.name.startswith(f".{_t47j_path.name}.") and p.name.endswith(".tmp")]
    _t47k_root = "w9:t47kroot"
    _t47k_lock_path = paths.TMP / f"herdr-watch-tree.{paths.pane_slug(_t47k_root)}.lock"
    _t47k_blocked = False
    _t47k_after = False
    with paths.tree_map_lock(_t47k_root):
        _t47k_probe = _t47k_lock_path.open("a")
        try:
            try:
                fcntl.flock(_t47k_probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                _t47k_blocked = True
        finally:
            _t47k_probe.close()
    _t47k_probe2 = _t47k_lock_path.open("a")
    try:
        try:
            fcntl.flock(_t47k_probe2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _t47k_after = True
        except OSError:
            _t47k_after = False
    finally:
        _t47k_probe2.close()
    check("treelife 47j tree lock+atomic: write leaves no .tmp sibling and round-trips; lock held blocks LOCK_NB probe, release allows",
          paths.read_tree_map(_t47j_root) == _t47j_data and _t47j_leftovers == []
          and _t47k_blocked and _t47k_after
          and _t47k_lock_path.parent == paths.TMP,
          f"leftovers={_t47j_leftovers} blocked={_t47k_blocked} after={_t47k_after} lock={_t47k_lock_path}")

    # 49. chainwake: registration-at-dispatch chains in the tree map; the
    # watcher stamps pending by chain.recipient (here a non-root foreman
    # under the root watcher, proving both dispatch levels), completes on
    # the predetermined member set with no time cap: completion flushes
    # merged, blocked/gone flushes the arrived subset, and metered
    # overflow leftovers follow up on the next tick.
    # HERDR_WATCH_CHAIN_CAP_MS bounds only the join window; 0 stops new
    # registration (legacy for new settles; in-flight chains hold until
    # complete or blocked/gone).
    def cw_data(chains, extra=None):
        _d = tr_map_data(extra=extra)
        _d["chains"] = chains
        return _d

    def cw_rec(recipient, members, cap_s=100.0):
        _now = time.time()
        return {"recipient": recipient, "members": list(members),
                "created_wall": _now - 1, "cap_wall": _now + cap_s}

    def cw_report(name, body="ok result\n"):
        (paths.OUT / f"{name}.md").write_text(f"# {name}\n\n{body}")

    def cw_extra(pid, name, parent, slug="cw"):
        return {pid: {"name": name, "parent": parent, "role": "worker", "slug": slug}}

    def cw_panes(extra_panes):
        _p = {tr_root: tr_entry("angel-root", "idle"),
              tr_fa: tr_entry("foreman-tra", "idle"),
              tr_fb: tr_entry("foreman-trb", "idle")}
        _p.update(extra_panes)
        return _p

    # fan-out: two settles, one merged wake, none early.
    cw_report("worker-tra")
    cw_report("worker-tra-2")
    cw_w, cw_box = tr_watcher("cwfan", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}),
        cw_data({"cwfan1": cw_rec(tr_fa, [tr_a1, tr_a2])}))
    cw_w.ingest(tr_a1, "idle")
    cw_n1 = len(cw_box)
    cw_w.ingest(tr_a2, "idle")
    check("chainwake fan-out: two settles one wake, none early",
          cw_n1 == 0 and len(cw_box) == 1 and cw_w.test_recipients == [tr_fa]
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 " in cw_box[0] and not cw_w.pending,
          f"after_first={cw_n1} box={len(cw_box)} recipients={cw_w.test_recipients}")

    # sole dependent: chain of one completes despite an unrelated working
    # same-family non-member under the same recipient.
    cw_extra_a3 = cw_extra(tr_b3, "worker-tra-3", tr_fa, slug="tra")
    cw_w, cw_box = tr_watcher("cwsole", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_b3: tr_entry("worker-tra-3", "working")}),
        cw_data({"cwsole1": cw_rec(tr_fa, [tr_a1])}, extra=cw_extra_a3))
    cw_w.ingest(tr_a1, "idle")
    check("chainwake sole dependent completes alone despite unrelated working",
          len(cw_box) == 1 and cw_w.test_recipients == [tr_fa]
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-3 " not in cw_box[0] and not cw_w.pending,
          f"box={len(cw_box)} recipients={cw_w.test_recipients}")

    # blocked flushes only its own chain; another chain's held settle in the
    # same recipient bucket stays pending untouched.
    cw_tc1, cw_tc2 = "w9:tcw1", "w9:tcw2"
    cw_report("worker-tcw1")
    cw_extra_tc = {**cw_extra(cw_tc1, "worker-tcw1", tr_fa, slug="tcw"),
                   **cw_extra(cw_tc2, "worker-tcw2", tr_fa, slug="tcw")}
    cw_w, cw_box = tr_watcher("cwblocked", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        cw_tc1: tr_entry("worker-tcw1", "working"),
        cw_tc2: tr_entry("worker-tcw2", "working")}),
        cw_data({"cwblk1": cw_rec(tr_fa, [tr_a1, tr_a2]),
                 "cwblk2": cw_rec(tr_fa, [cw_tc1, cw_tc2])}, extra=cw_extra_tc))
    cw_w.ingest(tr_a1, "idle")
    cw_w.ingest(cw_tc1, "idle")
    cw_pre = (len(cw_box), sorted(cw_w.pending))
    cw_w.ingest(tr_a2, "blocked")
    check("chainwake blocked flushes chain at once, other pending untouched",
          cw_pre == (0, ["worker-tcw1", "worker-tra"]) and len(cw_box) == 1
          and cw_w.test_recipients == [tr_fa]
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 " in cw_box[0]
          and "worker-tcw1" not in cw_box[0]
          and sorted(cw_w.pending) == ["worker-tcw1"],
          f"pre={cw_pre} box={len(cw_box)} pending={list(cw_w.pending)}")

    # gone flushes the whole arrived chain at once.
    cw_w, cw_box = tr_watcher("cwgone", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}),
        cw_data({"cwgone1": cw_rec(tr_fa, [tr_a1, tr_a2])}))
    cw_w.ingest(tr_a1, "idle")
    cw_pre = len(cw_box)
    cw_w.enqueue("worker-tra-2", "gone", tr_a2)
    check("chainwake gone flushes chain at once",
          cw_pre == 0 and len(cw_box) == 1 and cw_w.test_recipients == [tr_fa]
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 gone" in cw_box[0] and not cw_w.pending,
          f"pre={cw_pre} box={len(cw_box)}")

    # blocked past the join window: held past cap (no time flush), a
    # blocked member flushes the arrived subset at once, and the
    # residual completes on the last member.
    cw_report("worker-tra-3")
    cw_w, cw_box = tr_watcher("cwholdblk", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b3: tr_entry("worker-tra-3", "working")}),
        cw_data({"cwholdblk1": cw_rec(tr_fa, [tr_a1, tr_a2, tr_b3], cap_s=0.3)},
                extra=cw_extra_a3))
    cw_w.ingest(tr_a1, "idle")
    time.sleep(0.45)
    cw_w.run_timers()
    cw_held = (len(cw_box), sorted(cw_w.pending))
    cw_w.ingest(tr_a2, "blocked")
    cw_mid = len(cw_box)
    cw_w.ingest(tr_b3, "idle")
    cw_joined = "\n\n".join(cw_box)
    check("chainhold blocked past cap flushes arrived subset at once, residual completes",
          cw_held == (0, ["worker-tra"]) and cw_mid == 1 and len(cw_box) == 2
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 blocked" in cw_box[0]
          and "worker-tra-3" not in cw_box[0]
          and "[herdr event] worker-tra-3 " in cw_box[1]
          and all(cw_joined.count(f"[herdr event] {n} ") == 1
                  for n in ("worker-tra", "worker-tra-2", "worker-tra-3"))
          and not cw_w.pending,
          f"held={cw_held} mid={cw_mid} box={len(cw_box)}")

    # late settle past the join window: no time flush of the arrived
    # subset; held until the last member, then one merged wake.
    cw_w, cw_box = tr_watcher("cwcap", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}),
        cw_data({"cwcap1": cw_rec(tr_fa, [tr_a1, tr_a2], cap_s=0.3)}))
    cw_w.ingest(tr_a1, "idle")
    cw_pre = len(cw_box)
    time.sleep(0.45)
    cw_w.run_timers()
    cw_held = (len(cw_box), sorted(cw_w.pending), cw_w.flush_at)
    cw_w.ingest(tr_a2, "idle")
    cw_joined = "\n\n".join(cw_box)
    check("chainhold late settle past cap held, one merged wake at last member",
          cw_pre == 0 and cw_held == (0, ["worker-tra"], None) and len(cw_box) == 1
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 " in cw_box[0]
          and cw_joined.count("[herdr event] worker-tra ") == 1
          and cw_joined.count("[herdr event] worker-tra-2 ") == 1
          and not cw_w.pending,
          f"held={cw_held} box={len(cw_box)}")

    # treeless tick past the join window: the held chain is retained
    # (no prune, no flush) and completes when the tree returns.
    cw_w, cw_box = tr_watcher("cwtreeless", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}),
        cw_data({"cwtreeless1": cw_rec(tr_fa, [tr_a1, tr_a2], cap_s=0.3)}))
    cw_w.ingest(tr_a1, "idle")
    time.sleep(0.45)
    cw_w.run_timers()
    cw_tl_held = (len(cw_box), sorted(cw_w.pending))
    cw_w.tree = None
    cw_w.run_timers()
    cw_tl_retained = (len(cw_box), sorted(cw_w.pending))
    cw_w.reload_tree()
    cw_w.ingest(tr_a2, "idle")
    check("chainhold treeless tick past cap retains held chain",
          cw_tl_held == (0, ["worker-tra"]) and cw_tl_retained == (0, ["worker-tra"])
          and len(cw_box) == 1
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 " in cw_box[0] and not cw_w.pending,
          f"held={cw_tl_held} retained={cw_tl_retained} box={len(cw_box)}")

    # past-cap restart: the held entry stays held across save/load.
    # The saved state is rewritten to the pre-fix shape (fire_wall and
    # flush_wall = past cap_wall) so restore-clearing is what holds it.
    cw_caprst_rec = cw_rec(tr_fa, [tr_a1, tr_a2], cap_s=0.3)
    cw_src, cw_src_box = tr_watcher("cwcaprst", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}),
        cw_data({"cwcaprst1": cw_caprst_rec}))
    cw_src.ingest(tr_a1, "idle")
    time.sleep(0.45)
    cw_src.run_timers()
    cw_caprst_src = (len(cw_src_box), sorted(cw_src.pending))
    cw_payload = json.loads(cw_src.state_path.read_text())
    cw_saved_chain = next((e.get("chain") for e in cw_payload.get("pending", [])
                           if e.get("name") == "worker-tra"), None)
    for _e in cw_payload.get("pending", []):
        if _e.get("name") == "worker-tra":
            _e["fire_wall"] = time.time() - 10
    cw_payload["flush_wall"] = time.time() - 10
    cw_src.state_path.write_text(json.dumps(cw_payload))
    cw_dst, cw_dst_box = fake_watcher("cwcaprst", {}, {}, pane_id=tr_root, fresh=False,
                                      allow=[tr_root, tr_fa, tr_a1, tr_a2], meter=True,
                                      refresh="none", coalesce=0.05, hold_max=10.0)
    tr_write_map(cw_dst, cw_data({"cwcaprst1": cw_caprst_rec}))
    cw_dst.reload_tree()
    cw_dst._load_state()
    cw_dst.panes = {tr_root: tr_entry("angel-root", "idle"),
                    tr_fa: tr_entry("foreman-tra", "idle"),
                    tr_a1: tr_entry("worker-tra", "idle"),
                    tr_a2: tr_entry("worker-tra-2", "working")}
    cw_dst.reconcile()
    cw_restored = sorted(cw_dst.pending)
    cw_restored_wall = (cw_dst.pending.get("worker-tra") or {}).get("fire_wall")
    cw_restored_flush = cw_dst.flush_at
    cw_dst.run_timers()
    cw_after_timers = len(cw_dst_box)
    cw_dst.ingest(tr_a2, "idle")
    cw_caprst_joined = "\n\n".join([*cw_src_box, *cw_dst_box])
    check("chainhold restart with past-cap entry stays held, completes once",
          cw_caprst_src == (0, ["worker-tra"]) and cw_saved_chain == "cwcaprst1"
          and cw_restored == ["worker-tra"] and cw_restored_wall is None
          and cw_restored_flush is None and cw_after_timers == 0
          and len(cw_dst_box) == 1 and cw_dst.test_recipients == [tr_fa]
          and "[herdr event] worker-tra " in cw_dst_box[0]
          and "[herdr event] worker-tra-2 " in cw_dst_box[0]
          and cw_caprst_joined.count("[herdr event] worker-tra ") == 1
          and cw_caprst_joined.count("[herdr event] worker-tra-2 ") == 1
          and not cw_dst.pending,
          f"src={cw_caprst_src} saved_chain={cw_saved_chain} restored={cw_restored} "
          f"wall={cw_restored_wall} flush_at={cw_restored_flush} box={len(cw_dst_box)}")

    # residual after a blocked flush: flushed accounting lets the last
    # working member complete the residual promptly, with no re-ship.
    cw_w, cw_box = tr_watcher("cwresid", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b3: tr_entry("worker-tra-3", "working")}),
        cw_data({"cwres1": cw_rec(tr_fa, [tr_a1, tr_a2, tr_b3])}, extra=cw_extra_a3))
    cw_report("worker-tra-3")
    cw_w.ingest(tr_a1, "idle")
    cw_w.ingest(tr_a2, "blocked")
    cw_mid = (len(cw_box), sorted(cw_w.chain_flushed.get("cwres1") or []))
    cw_w.ingest(tr_b3, "idle")
    cw_joined = "\n\n".join(cw_box)
    check("chainwake residual after blocked flush completes promptly",
          cw_mid == (1, sorted([tr_a1, tr_a2])) and len(cw_box) == 2
          and "[herdr event] worker-tra-3 " in cw_box[1]
          and "worker-tra-2" not in cw_box[1]
          and all(cw_joined.count(f"[herdr event] {n} ") == 1
                  for n in ("worker-tra", "worker-tra-2", "worker-tra-3"))
          and not cw_w.pending,
          f"mid={cw_mid} box={len(cw_box)}")

    # restart: a held stamped pending round-trips (chain stamp preserved)
    # and the remaining member's settle completes it exactly once.
    cw_rst_rec = cw_rec(tr_fa, [tr_a1, tr_a2])
    cw_src, cw_src_box = tr_watcher("cwrestart", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}),
        cw_data({"cwrst1": cw_rst_rec}))
    cw_src.ingest(tr_a1, "idle")
    cw_payload = json.loads(cw_src.state_path.read_text())
    cw_saved_chain = next((e.get("chain") for e in cw_payload.get("pending", [])
                           if e.get("name") == "worker-tra"), None)
    cw_dst, cw_dst_box = fake_watcher("cwrestart", {}, {}, pane_id=tr_root, fresh=False,
                                      allow=[tr_root, tr_fa, tr_a1, tr_a2], meter=True,
                                      refresh="none", coalesce=0.05, hold_max=10.0)
    tr_write_map(cw_dst, cw_data({"cwrst1": cw_rst_rec}))
    cw_dst.reload_tree()
    cw_dst._load_state()
    cw_dst.panes = {tr_root: tr_entry("angel-root", "idle"),
                    tr_fa: tr_entry("foreman-tra", "idle"),
                    tr_a1: tr_entry("worker-tra", "idle"),
                    tr_a2: tr_entry("worker-tra-2", "working")}
    cw_dst.reconcile()
    cw_restored = sorted(cw_dst.pending)
    cw_dst.ingest(tr_a2, "idle")
    check("chainwake restart completes held chain once",
          cw_saved_chain == "cwrst1" and cw_restored == ["worker-tra"]
          and not cw_src_box and len(cw_dst_box) == 1
          and cw_dst.test_recipients == [tr_fa]
          and "[herdr event] worker-tra " in cw_dst_box[0]
          and "[herdr event] worker-tra-2 " in cw_dst_box[0] and not cw_dst.pending,
          f"saved={cw_saved_chain} restored={cw_restored} box={len(cw_dst_box)}")

    # oversize fan-out (>MAX_PENDING unchained cap) completes and restores.
    cw_big_pids = [f"w9:cwbig{i}" for i in range(8)]
    cw_big_names = [f"worker-cwbig{i}" for i in range(8)]
    cw_big_extra = {}
    cw_big_panes = {}
    for _pid, _nm in zip(cw_big_pids, cw_big_names):
        cw_big_extra.update(cw_extra(_pid, _nm, tr_fa, slug="cwbig"))
        cw_big_panes[_pid] = tr_entry(_nm, "working")
        cw_report(_nm)
    cw_big_panes.update({tr_root: tr_entry("angel-root", "idle"),
                         tr_fa: tr_entry("foreman-tra", "idle")})
    cw_big_rec = cw_rec(tr_fa, cw_big_pids)
    cw_src, cw_src_box = tr_watcher("cwbig", cw_big_panes,
                                    cw_data({"cwbig1": cw_big_rec}, extra=cw_big_extra))
    for _pid in cw_big_pids[:7]:
        cw_src.ingest(_pid, "idle")
    cw_pre = (len(cw_src_box), len(cw_src.pending))
    cw_dst, cw_dst_box = fake_watcher("cwbig", {}, {}, pane_id=tr_root, fresh=False,
                                      allow=[tr_root, tr_fa, *cw_big_pids], meter=True,
                                      refresh="none", coalesce=0.05, hold_max=10.0)
    tr_write_map(cw_dst, cw_data({"cwbig1": cw_big_rec}, extra=cw_big_extra))
    cw_dst.reload_tree()
    cw_dst._load_state()
    cw_dst.panes = {tr_root: tr_entry("angel-root", "idle"),
                    tr_fa: tr_entry("foreman-tra", "idle")}
    for _pid, _nm in zip(cw_big_pids, cw_big_names):
        cw_dst.panes[_pid] = tr_entry(_nm, "working" if _pid == cw_big_pids[-1] else "idle")
    cw_dst.reconcile()
    cw_restored_n = len(cw_dst.pending)
    cw_dst.ingest(cw_big_pids[-1], "idle")
    check("chainwake oversize fan-out beyond MAX_PENDING completes and restores",
          cw_pre == (0, 7) and cw_restored_n == 7 and len(cw_dst_box) == 1
          and cw_dst.test_recipients == [tr_fa]
          and all(f"[herdr event] {_nm} " in cw_dst_box[0] for _nm in cw_big_names)
          and not cw_dst.pending,
          f"pre={cw_pre} restored={cw_restored_n} box={len(cw_dst_box)}")

    # quiet: a quiet settle (no pane_id) stamps by name, is held past the
    # join window while the chain is incomplete (no time deadline), and
    # completes with the other member as one wake.
    cw_w, cw_box = tr_watcher("cwquiet", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_fa: tr_entry("foreman-tra", "idle"),
        tr_fb: tr_entry("foreman-trb", "idle")},
        cw_data({"cwquiet1": cw_rec(tr_root, [tr_fa, tr_fb], cap_s=0.6)}),
        seq_map={"foreman-tra": 5})
    cw_w.live_family = lambda slug: ([{"name": "worker-tra", "status": "idle"}]
                                     if slug == "tra" else [])
    cw_w.arm_stall("foreman-tra")
    cw_w.handle_stall("foreman-tra")
    cw_q_entry = cw_w.pending.get("foreman-tra", {})
    cw_q_held = (len(cw_box), cw_q_entry.get("chain"), cw_q_entry.get("fire_wall"))
    time.sleep(0.75)
    cw_w.run_timers()
    cw_q_after = (len(cw_box), sorted(cw_w.pending))
    # tr_fb settles working->idle with a fresh report so ingest speaks.
    cw_report("foreman-trb")
    cw_w.panes[tr_fb] = tr_entry("foreman-trb", "working")
    cw_w.ingest(tr_fb, "idle")
    check("chainhold quiet held past join window, completes at last member",
          cw_q_held == (0, "cwquiet1", None)
          and cw_q_after == (0, ["foreman-tra"])
          and len(cw_box) == 1 and cw_w.test_recipients == [tr_root]
          and "quiet" in cw_box[0] and "foreman-tra" in cw_box[0]
          and "[herdr event] foreman-trb " in cw_box[0] and not cw_w.pending,
          f"held={cw_q_held} after={cw_q_after} box={len(cw_box)} recipients={cw_w.test_recipients}")

    # working-again: the popped member no longer counts; its re-settle
    # re-stamps and the chain completes when the last member settles.
    cw_w, cw_box = tr_watcher("cwagain", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b3: tr_entry("worker-tra-3", "working")}),
        cw_data({"cwagain1": cw_rec(tr_fa, [tr_a1, tr_a2, tr_b3])}, extra=cw_extra_a3))
    cw_w.ingest(tr_a1, "idle")
    cw_w.ingest(tr_a2, "idle")
    cw_w.ingest(tr_a1, "working")
    cw_dropped = (len(cw_box), sorted(cw_w.pending))
    cw_w.ingest(tr_a1, "idle")
    cw_resettled = (len(cw_box), sorted(cw_w.pending))
    cw_w.ingest(tr_b3, "idle")
    check("chainwake member working-again drops held settle, re-settle completes",
          cw_dropped == (0, ["worker-tra-2"])
          and cw_resettled == (0, ["worker-tra", "worker-tra-2"])
          and len(cw_box) == 1
          and all(f"[herdr event] {_n} " in cw_box[0]
                  for _n in ("worker-tra", "worker-tra-2", "worker-tra-3"))
          and not cw_w.pending,
          f"dropped={cw_dropped} resettled={cw_resettled} box={len(cw_box)}")

    # BATCH_CAP overflow inside a completed chain: leftovers follow up with
    # their chain stamp+metered kept; each settle announced/metered once.
    cw_ov_pids = [f"w9:cwov{i}" for i in range(6)]
    cw_ov_names = [f"worker-cwov{i}" for i in range(6)]
    cw_ov_extra: dict = {}
    cw_ov_panes = {tr_root: tr_entry("angel-root", "idle"),
                   tr_fa: tr_entry("foreman-tra", "idle")}
    for _pid, _nm in zip(cw_ov_pids, cw_ov_names):
        cw_ov_extra.update(cw_extra(_pid, _nm, tr_fa, slug="cwov"))
        cw_ov_panes[_pid] = tr_entry(_nm, "working")
        cw_report(_nm, "z" * 300 + "\n")
    cw_w, cw_box = tr_watcher("cwovf", cw_ov_panes,
                              cw_data({"cwov1": cw_rec(tr_fa, cw_ov_pids)}, extra=cw_ov_extra))
    for _pid in cw_ov_pids:
        cw_w.ingest(_pid, "idle")
    for _ in range(6):
        if not cw_w.pending:
            break
        cw_w.run_timers()
    cw_joined = "\n\n".join(cw_box)
    try:
        cw_rows = [json.loads(line) for line in cw_w.meter_path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        cw_rows = []
    cw_counts = {nm: sum(1 for row in cw_rows
                         if row.get("kind") != "delivery" and row.get("name") == nm)
                 for nm in cw_ov_names}
    check("chainwake BATCH_CAP overflow follow-up announced once, metered once",
          len(cw_box) >= 2 and not cw_w.pending
          and all(cw_joined.count(f"[herdr event] {nm} ") == 1 for nm in cw_ov_names)
          and all(count == 1 for count in cw_counts.values()),
          f"box={len(cw_box)} counts={cw_counts} pending={list(cw_w.pending)}")

    # hold-scope=all: chain rules supersede it for registered members; an
    # unregistered settle under the same scope still holds as before.
    _cw_old_scope = os.environ.get("ORQ_HOLD_SCOPE")
    try:
        os.environ["ORQ_HOLD_SCOPE"] = "all"
        cw_w, cw_box = tr_watcher("cwscopechain", cw_panes({
            tr_a1: tr_entry("worker-tra", "working"),
            tr_a2: tr_entry("worker-tra-2", "working")}),
            cw_data({"cwscope1": cw_rec(tr_fa, [tr_a1])}))
        cw_w.ingest(tr_a1, "idle")
        cw_chain_n = len(cw_box)
        # Different-family working sibling (worker-trb) under the same
        # recipient: the parent gate passes, so only ORQ_HOLD_SCOPE=all
        # (not the same-family hold) can hold this unregistered settle.
        cw_u, cw_ubox = tr_watcher("cwscopeunreg", cw_panes({
            tr_a1: tr_entry("worker-tra", "working"),
            tr_b1: tr_entry("worker-trb", "working")}),
            tr_map_data(extra=cw_extra(tr_b1, "worker-trb", tr_fa, slug="trb")))
        cw_u.ingest(tr_a1, "idle")
        cw_unreg_n = len(cw_ubox)
    finally:
        if _cw_old_scope is None:
            os.environ.pop("ORQ_HOLD_SCOPE", None)
        else:
            os.environ["ORQ_HOLD_SCOPE"] = _cw_old_scope
    check("chainwake hold-scope=all: chain supersedes, unregistered unchanged",
          cw_chain_n == 1 and cw_unreg_n == 0 and sorted(cw_u.pending) == ["worker-tra"],
          f"chain={cw_chain_n} unregistered={cw_unreg_n} pending={list(cw_u.pending)}")

    # -N slices are distinct pane_id members; a non-member -3 settle neither
    # stamps nor completes the chain and stays pending untouched.
    cw_w, cw_box = tr_watcher("cwslice", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b3: tr_entry("worker-tra-3", "working")}),
        cw_data({"cwslice1": cw_rec(tr_fa, [tr_a1, tr_a2])}, extra=cw_extra_a3))
    cw_w.ingest(tr_a1, "idle")
    cw_w.ingest(tr_b3, "idle")
    cw_pre = (len(cw_box), sorted(cw_w.pending))
    cw_w.ingest(tr_a2, "idle")
    check("chainwake -N slices are distinct members; non-member does not complete",
          cw_pre == (0, ["worker-tra", "worker-tra-3"]) and len(cw_box) == 1
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 " in cw_box[0]
          and "[herdr event] worker-tra-3 " not in cw_box[0]
          and sorted(cw_w.pending) == ["worker-tra-3"],
          f"pre={cw_pre} box={len(cw_box)} pending={list(cw_w.pending)}")

    # retire: remove_tree_panes scrubs the member from the chain record, so
    # the remaining member completes alone.
    cw_w, cw_box = tr_watcher("cwretire", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}),
        cw_data({"cwret1": cw_rec(tr_fa, [tr_a1, tr_a2])}))
    paths.remove_tree_panes([tr_a2])
    cw_scrubbed = ((paths.read_tree_map(tr_root) or {}).get("chains") or {}).get("cwret1", {}).get("members")
    cw_w.reload_tree()
    cw_w.ingest(tr_a1, "idle")
    check("chainwake retire scrubs member via remove_tree_panes; rest complete",
          cw_scrubbed == [tr_a1] and len(cw_box) == 1
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 " not in cw_box[0] and not cw_w.pending,
          f"scrubbed={cw_scrubbed} box={len(cw_box)}")

    # malformed chain (unhashable list/dict members): the scrub must not
    # raise, str members are scrubbed, non-str members are kept, and a
    # chain emptied by the scrub is deleted.
    cw_mal_rec = cw_rec(tr_fa, [tr_a1])
    cw_mal_rec["members"] = [tr_a1, ["bad"], {"x": 1}]
    cw_w, cw_box = tr_watcher("cwmalformed", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}),
        cw_data({"cwmal1": cw_mal_rec,
                 "cwmal2": cw_rec(tr_fa, [tr_a2])}))
    cw_mal_err = None
    try:
        paths.remove_tree_panes([tr_a1, tr_a2])
    except Exception as _cw_mal_exc:  # noqa: BLE001 - asserted below, not swallowed
        cw_mal_err = _cw_mal_exc
    cw_mal_chains = (paths.read_tree_map(tr_root) or {}).get("chains") or {}
    cw_mal_members = (cw_mal_chains.get("cwmal1") or {}).get("members")
    check("chainwake scrub survives unhashable chain members, emptied chain deleted",
          cw_mal_err is None and cw_mal_members == [["bad"], {"x": 1}]
          and "cwmal2" not in cw_mal_chains,
          f"err={cw_mal_err!r} members={cw_mal_members} chains={sorted(cw_mal_chains)}")

    # registration: a burst joins the live chain (cap not extended), a
    # dispatch with nobody from the chain working starts a new chain, an
    # expired chain is never joined but its record is retained,
    # wrong-parent registers nothing, and HERDR_WATCH_CHAIN_CAP_MS=0
    # stops new registration.
    cw_reg_path = paths.tree_map_file(tr_root)
    cw_reg_path.parent.mkdir(parents=True, exist_ok=True)
    cw_reg_path.write_text(json.dumps(tr_map_data(extra=cw_extra_a3)))
    cw_cid1 = paths.register_chain_dispatch(tr_fa, tr_a1, working={tr_a1})
    cw_cap1 = ((paths.read_tree_map(tr_root) or {}).get("chains") or {}).get(cw_cid1 or "", {}).get("cap_wall")
    cw_cid1b = paths.register_chain_dispatch(tr_fa, tr_a2, working={tr_a1, tr_a2})
    cw_map2 = paths.read_tree_map(tr_root) or {}
    cw_cid2 = paths.register_chain_dispatch(tr_fa, tr_b3, working={tr_b3})
    cw_map2b = paths.read_tree_map(tr_root) or {}
    _now = time.time()
    for _cid in (cw_cid1, cw_cid2):
        if _cid and _cid in (cw_map2b.get("chains") or {}):
            cw_map2b["chains"][_cid]["cap_wall"] = _now - 10
    cw_reg_path.write_text(json.dumps(cw_map2b))
    time.sleep(0.002)  # >1ms: a regenerated cid must not reuse cid2's ms after GC
    cw_cid3 = paths.register_chain_dispatch(tr_fa, tr_a1, working={tr_a1, tr_a2})
    cw_map3 = paths.read_tree_map(tr_root) or {}
    cw_chains3 = cw_map3.get("chains") or {}
    cw_wrong = paths.register_chain_dispatch(tr_fa, tr_b1, working={tr_b1})
    _cw_old_cap = os.environ.get("HERDR_WATCH_CHAIN_CAP_MS")
    try:
        def _cw_env_cap(raw):
            if raw is None:
                os.environ.pop("HERDR_WATCH_CHAIN_CAP_MS", None)
            else:
                os.environ["HERDR_WATCH_CHAIN_CAP_MS"] = raw
            return paths._chain_cap_s()
        cw_env_ok = (_cw_env_cap("120000") == 120.0 and _cw_env_cap("0") == 0.0
                     and _cw_env_cap("45000") == 45.0 and _cw_env_cap(None) == 120.0
                     and _cw_env_cap("bogus") == 120.0 and _cw_env_cap("-5") == 120.0
                     and _cw_env_cap("1.5") == 120.0 and _cw_env_cap("nan") == 120.0)
        os.environ["HERDR_WATCH_CHAIN_CAP_MS"] = "0"
        cw_kill = paths.register_chain_dispatch(tr_fa, tr_a2, working={tr_a1, tr_a2})
        cw_kill_map = paths.read_tree_map(tr_root) or {}
    finally:
        if _cw_old_cap is None:
            os.environ.pop("HERDR_WATCH_CHAIN_CAP_MS", None)
        else:
            os.environ["HERDR_WATCH_CHAIN_CAP_MS"] = _cw_old_cap
    check("chainwake registration joins burst, new chain after settle/expired",
          cw_cid1b == cw_cid1 and cw_cid1 is not None
          and ((cw_map2.get("chains") or {}).get(cw_cid1 or "", {}).get("members") == [tr_a1, tr_a2])
          and ((cw_map2.get("chains") or {}).get(cw_cid1 or "", {}).get("cap_wall") == cw_cap1)
          and cw_cid2 is not None and cw_cid2 != cw_cid1
          and ((cw_map2b.get("chains") or {}).get(cw_cid2 or "", {}).get("members") == [tr_b3])
          and cw_cid3 is not None and cw_cid3 not in (cw_cid1, cw_cid2)
          and (cw_chains3.get(cw_cid3 or "", {}).get("members") == [tr_a1])
          and (cw_chains3.get(cw_cid1 or "", {}).get("members") == [tr_a2]
               and cw_chains3.get(cw_cid1 or "", {}).get("cap_wall") == _now - 10
               and cw_chains3.get(cw_cid2 or "", {}).get("members") == [tr_b3]
               and cw_chains3.get(cw_cid2 or "", {}).get("cap_wall") == _now - 10)
          and cw_wrong is None and cw_kill is None
          and (cw_kill_map.get("chains") or {}) == cw_chains3 and cw_env_ok,
          f"cid1={cw_cid1} cid2={cw_cid2} cid3={cw_cid3} kill={cw_kill} env_ok={cw_env_ok}")

    # registration after expiry must not GC a held chain's record: a
    # same-recipient registration past cap_wall leaves the expired
    # record in place and the held chain completes at its last member.
    # The registration map is restored afterwards for the cases below.
    cw_gc_saved_map = cw_reg_path.read_text()
    cw_w, cw_box = tr_watcher("cwholdgc", cw_panes({
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working"),
        tr_b3: tr_entry("worker-tra-3", "working")}),
        cw_data({"cwholdgc1": cw_rec(tr_fa, [tr_a1, tr_a2], cap_s=0.3)},
                extra=cw_extra_a3))
    cw_w.ingest(tr_a1, "idle")
    time.sleep(0.45)
    cw_w.run_timers()
    cw_gc_held = (len(cw_box), sorted(cw_w.pending))
    cw_gc_new = paths.register_chain_dispatch(tr_fa, tr_b3, working={tr_b3})
    cw_gc_rec = ((paths.read_tree_map(tr_root) or {}).get("chains") or {}).get("cwholdgc1") or {}
    cw_w.reload_tree()
    cw_w.ingest(tr_a2, "idle")
    cw_gc_done = (len(cw_box), sorted(cw_w.pending))
    cw_reg_path.write_text(cw_gc_saved_map)
    check("chainhold registration after expiry does not GC held chain record",
          cw_gc_held == (0, ["worker-tra"]) and cw_gc_new is not None
          and cw_gc_new != "cwholdgc1"
          and cw_gc_rec.get("members") == [tr_a1, tr_a2]
          and cw_gc_done == (1, []) and cw_w.test_recipients == [tr_fa]
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 " in cw_box[0],
          f"held={cw_gc_held} new={cw_gc_new} members={cw_gc_rec.get('members')} done={cw_gc_done}")

    # derived working set: working=None (the cmd_dispatch path) reads the
    # stubbed snapshot_agents rows, filters agent_status == "working", and
    # joins only on a derived-working member.
    _cw_real_snapshot = paths.snapshot_agents
    _cw_snap_rows: list = [{"pane_id": tr_a1, "agent_status": "working"},
                           {"pane_id": tr_b3, "agent_status": "idle"},
                           {"pane_id": 123, "agent_status": "working"},
                           "not-a-row"]
    try:
        paths.snapshot_agents = lambda: list(_cw_snap_rows)
        cw_derived_join = paths.register_chain_dispatch(tr_fa, tr_a2)
        _cw_snap_rows = [{"pane_id": tr_a1, "agent_status": "idle"}]
        cw_derived_new = paths.register_chain_dispatch(tr_fa, tr_b3)
    finally:
        paths.snapshot_agents = _cw_real_snapshot
    cw_derived_chains = (paths.read_tree_map(tr_root) or {}).get("chains") or {}
    check("chainwake registration derives working set from snapshot_agents",
          cw_derived_join == cw_cid3
          and (cw_derived_chains.get(cw_cid3 or "", {}).get("members") == [tr_a1, tr_a2])
          and cw_derived_new is not None and cw_derived_new not in (cw_cid1, cw_cid2, cw_cid3)
          and (cw_derived_chains.get(cw_derived_new or "", {}).get("members") == [tr_b3]),
          f"join={cw_derived_join} want={cw_cid3} new={cw_derived_new}")

    # C-tree locked RMW (D5): spy on paths.tree_map_lock -- the spy sets an
    # Event before delegating to the real lock, so the proof that
    # register_chain_dispatch actually takes the lock is deterministic (not
    # join(timeout) timing): while main holds the lock, event fired + thread
    # alive + no cid; then release and it succeeds re-reading under the lock.
    import threading as _threading47
    cw_lock_result: dict = {}

    def _cw_lock_run():
        try:
            cw_lock_result["cid"] = paths.register_chain_dispatch(tr_fa, tr_a1, working={tr_a1})
        except Exception as _cw_lock_exc:  # noqa: BLE001 - asserted below, not swallowed
            cw_lock_result["err"] = _cw_lock_exc

    _cw_real_lock = paths.tree_map_lock
    cw_lock_attempted = _threading47.Event()

    def _cw_spy_lock(root):
        cw_lock_attempted.set()
        return _cw_real_lock(root)

    cw_lock_thread = None
    cw_lock_waited = False
    try:
        with _cw_real_lock(tr_root):
            paths.tree_map_lock = _cw_spy_lock
            cw_lock_thread = _threading47.Thread(target=_cw_lock_run, daemon=True)
            cw_lock_thread.start()
            cw_lock_attempted.wait(timeout=5)
            cw_lock_waited = (cw_lock_attempted.is_set()
                              and cw_lock_thread.is_alive()
                              and "cid" not in cw_lock_result)
    finally:
        paths.tree_map_lock = _cw_real_lock
    if cw_lock_thread is not None:
        cw_lock_thread.join(timeout=5)
    cw_lock_chains = (paths.read_tree_map(tr_root) or {}).get("chains") or {}
    check("chainwake registration waits on pre-held tree lock then succeeds (C-tree)",
          cw_lock_waited and cw_lock_thread is not None and not cw_lock_thread.is_alive()
          and cw_lock_result.get("cid") is not None and "err" not in cw_lock_result
          and any(rec.get("members") == [tr_a1] for rec in cw_lock_chains.values()
                  if isinstance(rec, dict)),
          f"waited={cw_lock_waited} attempted={cw_lock_attempted.is_set()} "
          f"alive={cw_lock_thread.is_alive() if cw_lock_thread is not None else None} "
          f"result={cw_lock_result!r}")

    # legacy: no tree map at all keeps today's sibling hold exactly.
    cw_w, cw_box = tr_watcher("cwlegacy", {
        tr_root: tr_entry("angel-root", "idle"),
        tr_a1: tr_entry("worker-tra", "working"),
        tr_a2: tr_entry("worker-tra-2", "working")}, data=None)
    cw_w.ingest(tr_a1, "idle")
    cw_pre = len(cw_box)
    cw_w.ingest(tr_a2, "idle")
    check("chainwake legacy no-tree sibling hold unchanged",
          cw_w.tree is None and cw_pre == 0 and len(cw_box) == 1
          and "[herdr event] worker-tra " in cw_box[0]
          and "[herdr event] worker-tra-2 " in cw_box[0] and not cw_w.pending,
          f"pre={cw_pre} box={len(cw_box)}")

    for _cw_name in ("worker-tra", "worker-tra-2", "worker-tra-3", "worker-tcw1",
                     *cw_big_names, *cw_ov_names):
        (paths.OUT / f"{_cw_name}.md").unlink(missing_ok=True)
    tr_clear_map(cw_w)

    # 50. wakequeue: retired-family queues are dropped, busy never ages out.
    wq_reg = {
        "profilemode": {"stage": "working"},
        "roleprof": {"stage": "retired"},
        "websearch": {"stage": "retired"},
        "livefam": {"stage": "working"},
    }
    wq_report = paths.OUT / "foreman-profilemode.md"
    wq_saved_reg = _set([(registry, "load_registry", lambda: wq_reg)])
    wq_cleanups: list = []

    def wq_rows(file_path):
        try:
            return [json.loads(line) for line in file_path.read_text().splitlines() if line.strip()]
        except (OSError, ValueError):
            return []

    def wq_dead(pane_id):
        return wq_rows(paths.TMP / f"wake-dead.{paths.pane_slug(pane_id)}.jsonl")

    def wq_log_mark():
        try:
            return paths.LOG.read_text(errors="replace")
        except OSError:
            return ""

    def wq_log_since(before):
        after = wq_log_mark()
        return after[len(before):] if after.startswith(before) else after

    def wq_track(w, pane_id):
        wq_cleanups.append((w, pane_id))
        return w

    def wq_entry(name, status="done"):
        return {"name": name, "status": status, "enq_wall": time.time(),
                "fire_wall": time.time(), "seq": None}

    def wq_holder(w, box, outcome="busy"):
        holder = {"outcome": outcome, "calls": [], "box": box}

        def deliver(message, recipient=None):
            holder["calls"].append(message)
            if holder["outcome"] is True:
                holder["box"].append(message)
            return holder["outcome"]

        w.deliver = deliver
        return holder

    try:
        # (A) profilemode: a busy flush queues; retiring the family drops it.
        wq_report.write_text("# foreman-profilemode\n\nstatus: done\n")
        wq_mtime = wq_report.stat().st_mtime_ns
        wq_a_pane = "w9:wqa"
        wqa, wqa_box = fake_watcher("wqa", {}, {}, pane_id=wq_a_pane, meter=True,
                                   refresh="none", coalesce=None, hold_max=None)
        wq_track(wqa, wq_a_pane)
        wq_a = wq_holder(wqa, wqa_box)
        wqa.pending = {"foreman-profilemode": wq_entry("foreman-profilemode")}
        wqa.flush()
        wq_a_out = wqa.outbox[0] if wqa.outbox else {}
        wq_a_ann = [(n, int(m)) for n, m in wq_a_out.get("announced", [])]
        check("sim profilemode: busy flush queues wake with wake-id, no prompt",
              len(wqa.outbox) == 1 and len(wq_a["calls"]) == 1 and not wqa_box
              and str(wq_a_out.get("message", "")).startswith("wake-id: ")
              and wq_a_out.get("attempts") == 0
              and ("foreman-profilemode", wq_mtime) in wq_a_ann,
              f"outbox={len(wqa.outbox)} calls={len(wq_a['calls'])} box={len(wqa_box)}")

        wq_reg["profilemode"]["stage"] = "retired"
        wq_log_before = wq_log_mark()
        wqa.drain_outbox()
        check("sim profilemode: queued wake for retired family dropped at drain, never prompted, outbox+inbox cleared, log line",
              not wqa.outbox and not wqa.inbox_path.exists()
              and len(wq_a["calls"]) == 1 and not wqa_box
              and "foreman-profilemode" not in wqa.announced
              and "stale queued wake dropped (family retired): foreman-profilemode"
              in wq_log_since(wq_log_before)
              and wq_dead(wq_a_pane) == [],
              f"outbox={len(wqa.outbox)} calls={len(wq_a['calls'])} announced={wqa.announced}")

        wq_reg["profilemode"]["stage"] = "working"
        wq_a["outcome"] = True
        wqa.pending = {"foreman-profilemode": wq_entry("foreman-profilemode")}
        wqa.flush()
        check("sim profilemode: live-family queued wake still delivers once and announces (healthy path)",
              len(wqa_box) == 1 and "foreman-profilemode" in wqa_box[0]
              and wqa.announced.get("foreman-profilemode") == wq_mtime
              and not wqa.outbox and wq_dead(wq_a_pane) == [],
              f"box={len(wqa_box)} announced={wqa.announced}")

        # (B) busy-age: a 3h-old busy entry has no ceiling, survives retries,
        # then delivers once the recipient idles.
        wq_b_pane = "w9:wqb"
        wqb, wqb_box = fake_watcher("wqb", {}, {}, pane_id=wq_b_pane, meter=True,
                                   refresh="none", coalesce=None, hold_max=None)
        wq_track(wqb, wq_b_pane)
        wq_b = wq_holder(wqb, wqb_box)
        wqb.outbox = [{"message": "wake old busy", "announced": [("foreman-docs", 1)],
                       "attempts": 0, "next": 0.0, "enq_wall": time.time() - 3 * 3600}]
        for _ in range(3):
            wqb.outbox[0]["next"] = 0.0
            wqb.drain_outbox()
        check("sim busy-age: 3h-old busy wake survives 3 retries, attempts 0, no dead-letter row",
              len(wqb.outbox) == 1 and wqb.outbox[0].get("attempts") == 0
              and wqb.outbox[0].get("next", 0) > paths.now()
              and wq_dead(wq_b_pane) == [],
              f"outbox={len(wqb.outbox)} attempts={[e.get('attempts') for e in wqb.outbox]} "
              f"dead={len(wq_dead(wq_b_pane))}")
        wq_b["outcome"] = True
        wqb.outbox[0]["next"] = 0.0
        wqb.drain_outbox()
        check("sim busy-age: retained wake delivers once when recipient idles, no dead-letter row",
              len(wqb_box) == 1 and not wqb.outbox and wq_dead(wq_b_pane) == [],
              f"box={len(wqb_box)} outbox={len(wqb.outbox)}")

        # (C) purge pending at flush time and again at the timers pass.
        wq_c_pane = "w9:wqc"
        wqc, wqc_box = fake_watcher("wqc", {}, {}, pane_id=wq_c_pane, meter=True,
                                   refresh="none", coalesce=None, hold_max=None)
        wq_track(wqc, wq_c_pane)
        wqc.pending = {"foreman-roleprof": wq_entry("foreman-roleprof"),
                       "worker-livefam": wq_entry("worker-livefam")}
        wq_log_before = wq_log_mark()
        wqc.flush()
        wq_c_log = wq_log_since(wq_log_before)
        wqc.pending = {"foreman-websearch": wq_entry("foreman-websearch")}
        wq_log_before = wq_log_mark()
        wqc.run_timers()
        wq_c_log2 = wq_log_since(wq_log_before)
        check("sim purge pending: flush-time retired pending dropped and logged, live wake delivered",
              len(wqc_box) == 1 and "worker-livefam" in wqc_box[0]
              and "foreman-roleprof" not in wqc_box[0]
              and "stale pending dropped (family retired): foreman-roleprof" in wq_c_log
              and not wqc.pending
              and "stale pending dropped (family retired): foreman-websearch" in wq_c_log2,
              f"box={len(wqc_box)} pending={list(wqc.pending)} log={wq_c_log[-160:]!r}")

        # (D) restored pending: retired dropped before the defer/valid split.
        wq_d_pane = "w9:wqd"
        wqd, _wqd_box = fake_watcher("wqd", {"worker-livefam": 7}, {}, pane_id=wq_d_pane,
                                    meter=True, refresh="none", coalesce=None, hold_max=None)
        wq_track(wqd, wq_d_pane)
        wqd.panes = {wq_d_pane: _pane("angel-wq", "idle"),
                     "w9:wqd1": _pane("worker-livefam", "idle")}
        wqd.last_snapshot_count = 2
        wqd._restored_pending = [
            {"name": "foreman-roleprof", "status": "done", "enq_wall": time.time() - 10,
             "fire_wall": time.time(), "seq": None, "recipient": None, "metered": False},
            {"name": "worker-livefam", "status": "done", "enq_wall": time.time() - 5,
             "fire_wall": time.time(), "seq": 7, "recipient": None, "metered": False},
        ]
        wqd._restored_flush_wall = None
        wq_log_before = wq_log_mark()
        wqd._validate_restored_pending()
        wq_d_state = json.loads(wqd.state_path.read_text()) if wqd.state_path.exists() else {}
        wq_d_pending = sorted(e.get("name") for e in wq_d_state.get("pending", []) if isinstance(e, dict))
        check("sim purge restored: retired restored pending dropped not deferred, live kept, saved state clean",
              wq_d_pending == ["worker-livefam"] and wqd._restored_pending == []
              and "worker-livefam" in wqd.pending and "foreman-roleprof" not in wqd.pending
              and "stale pending dropped (family retired): foreman-roleprof"
              in wq_log_since(wq_log_before),
              f"saved_pending={wq_d_pending} restored={wqd._restored_pending} pending={list(wqd.pending)}")

        # (E) outbox reload: stale-only dropped, mixed and no-name kept.
        wq_e_pane = "w9:wqe"
        wqe, wqe_box = fake_watcher("wqe", {}, {}, pane_id=wq_e_pane, meter=True,
                                   refresh="none", coalesce=None, hold_max=None)
        wq_track(wqe, wq_e_pane)
        wq_e_entries = [
            {"message": "[herdr event] foreman-roleprof done",
             "announced": [["foreman-roleprof", 1]], "attempts": 0,
             "next_wall": 0, "enq_wall": time.time(), "recipient": wq_e_pane},
            {"message": "[herdr event] foreman-roleprof done\n[herdr event] worker-livefam idle",
             "announced": [["foreman-roleprof", 2], ["worker-livefam", 3]], "attempts": 0,
             "next_wall": 0, "enq_wall": time.time(), "recipient": wq_e_pane},
            {"message": "legacy wake with no names", "announced": [], "attempts": 0,
             "next_wall": 0, "enq_wall": time.time(), "recipient": wq_e_pane},
        ]
        wqe.inbox_path.write_text("\n".join(json.dumps(e) for e in wq_e_entries) + "\n")
        wq_log_before = wq_log_mark()
        wqe._load_outbox()
        wqe.drain_outbox()
        check("sim purge outbox reload: stale entry dropped, mixed retired+live kept, no-name entry kept",
              len(wqe_box) == 1 and "worker-livefam" in wqe_box[0]
              and "legacy wake with no names" in wqe_box[0]
              and wqe.announced.get("foreman-roleprof") == 2
              and wqe.announced.get("worker-livefam") == 3
              and not wqe.outbox and not wqe.inbox_path.exists()
              and "stale queued wake dropped (family retired): foreman-roleprof"
              in wq_log_since(wq_log_before),
              f"box={len(wqe_box)} announced={wqe.announced} outbox={len(wqe.outbox)}")

        # (F) chain accounting: a retired member dropped at any of the three
        # stale sites counts as flushed, so the live residual still completes
        # (a mixed chain whose tree record lists both members).
        def wq_chain_tree(w, retired_pid, live_pid, cid):
            w.tree = {
                "root": w.pane,
                "workspace": "",
                "panes": {
                    w.pane: {"name": "angel-wq", "parent": None, "role": "root", "slug": "wq"},
                    retired_pid: {"name": "foreman-roleprof", "parent": w.pane,
                                  "role": "foreman", "slug": "roleprof"},
                    live_pid: {"name": "worker-livefam", "parent": w.pane,
                               "role": "worker", "slug": "livefam"},
                },
                "chains": {cid: {"recipient": w.pane, "members": [retired_pid, live_pid],
                                 "created_wall": time.time() - 1,
                                 "cap_wall": time.time() + 100}},
            }

        wq_chain_results = []
        for wq_site in ("flush", "purge", "restore"):
            wq_c_pane = f"w9:wq{wq_site}"
            wq_c, wq_c_box = fake_watcher(f"wq{wq_site}",
                                          {"foreman-roleprof": 1, "worker-livefam": 2}, {},
                                          pane_id=wq_c_pane, meter=True, refresh="none",
                                          coalesce=None, hold_max=None)
            wq_track(wq_c, wq_c_pane)
            wq_retired_pid, wq_live_pid = f"{wq_c_pane}r", f"{wq_c_pane}l"
            wq_cid = f"wqcid-{wq_site}"
            wq_chain_tree(wq_c, wq_retired_pid, wq_live_pid, wq_cid)
            wq_retired = {"name": "foreman-roleprof", "status": "done",
                          "enq_wall": time.time(), "fire_wall": None, "seq": None,
                          "chain": wq_cid, "recipient": wq_c.pane}
            if wq_site == "flush":
                wq_c.pending = {"foreman-roleprof": dict(wq_retired)}
                wq_c.flush("cap", wq_c.pane, chain=wq_cid)
            else:
                wq_c._restored_pending = [dict(wq_retired)]
                if wq_site == "purge":
                    wq_c._purge_stale_pending()
                else:
                    wq_c._validate_restored_pending()
            wq_recorded = list(wq_c.chain_flushed.get(wq_cid) or [])
            wq_c.enqueue("worker-livefam", "done", wq_live_pid)
            wq_chain_results.append((wq_site, wq_retired_pid, wq_recorded, len(wq_c_box)))
        check("sim wakequeue chain: retired member pid recorded at flush/purge/restore drop, live residual completes and flushes",
              all(recorded == [retired] and box == 1
                  for _site, retired, recorded, box in wq_chain_results),
              f"results={wq_chain_results}")
    finally:
        _uncap(wq_saved_reg)
        wq_report.unlink(missing_ok=True)
        for _wq_w, _wq_pid in wq_cleanups:
            _wq_w.state_path.unlink(missing_ok=True)
            _wq_w.inbox_path.unlink(missing_ok=True)
            _wq_w.meter_path.unlink(missing_ok=True)
            (paths.TMP / f"wake-dead.{paths.pane_slug(_wq_pid)}.jsonl").unlink(missing_ok=True)

    # 51. persist: strict `persistent:` profile field, registry prompted_sid marker
    #     and the shared reset helper (fresh / spawn-exists / dispatch).
    persist_expected = {"foreman": True, "worker": True, "angel": False, "planner": False,
                        "researcher": False, "reviewer": False, "scout": False}
    persist_got, persist_errs = {}, {}
    for role in persist_expected:
        try:
            persist_got[role] = paths.persistent_of(role)
        except paths.OrqError as error:
            persist_errs[role] = str(error)
    check("persist (a): real profiles map persistent true for foreman/worker, false for the other five",
          persist_got == persist_expected and not persist_errs,
          f"got={persist_got} errs={persist_errs}")

    persist_dir = paths.TMP / "selftest-persist-agents"
    persist_real_agents = _cap((paths, "AGENTS"))
    try:
        persist_dir.mkdir(parents=True, exist_ok=True)
        (persist_dir / "good.md").write_text("---\nmodels: p/m\npersistent: true\n---\n")
        (persist_dir / "noline.md").write_text("---\nmodels: p/m\n---\n")
        (persist_dir / "bad.md").write_text("---\npersistent: maybe\n---\n")
        paths.AGENTS = persist_dir

        def persist_error(role):
            try:
                paths.persistent_of(role)
                return ""
            except paths.OrqError as error:
                return str(error)

        persist_missing_file = persist_error("ghost")
        persist_missing_line = persist_error("noline")
        persist_bad = persist_error("bad")
        persist_good = paths.persistent_of("good")
    finally:
        _uncap(persist_real_agents)
    check("persist (a): missing file/line and bad value raise, true parses",
          persist_good is True
          and "no role profile for ghost" in persist_missing_file
          and "no persistent: line in" in persist_missing_line
          and "bad persistent: 'maybe'" in persist_bad and "want true or false" in persist_bad,
          f"missing_file={persist_missing_file!r} missing_line={persist_missing_line!r} bad={persist_bad!r}")

    p_briefs = paths.TMP / "selftest-persist-briefs"
    p_briefs.mkdir(parents=True, exist_ok=True)
    for p_role in ("planner", "worker"):
        (p_briefs / f"{p_role}-pordofix.md").write_text("brief\n")
    pstate: dict = {}

    def p_setup(rows, reg, prompt_rc=0, flip=True):
        pstate.clear()
        pstate.update(rows=[dict(r) for r in rows], reg=reg, starts=[], deleted=[],
                      sids=[], run=[], prompt_rc=prompt_rc, flip=flip)

    def p_effect(cmd):
        if cmd[:3] == ["herdr", "agent", "prompt"] and pstate["flip"]:
            for row in pstate["rows"]:
                row["agent_status"] = "working"

    def p_herdr(*a, **k):
        pstate["starts"].append(list(a))
        if "--session-id" in a:
            for row in pstate["rows"]:
                row["agent_session"] = {"value": a[list(a).index("--session-id") + 1]}
        return {"result": {"agent": {"name": "stub"}}}

    def p_sid():
        sid = f"new-sid-{len(pstate['sids']) + 1}"
        pstate["sids"].append(sid)
        return sid

    def p_delete(session):
        pstate["deleted"].append(session.get("id"))
        return True

    def p_registry_update(mutate):
        return mutate(pstate["reg"])

    def p_prompts():
        return [c for c in pstate["run"] if c[:3] == ["herdr", "agent", "prompt"]]

    p_run = _fake_run(lambda: pstate["run"], stdout="{}", stderr="prompt boom",
                      rc=lambda cmd: pstate["prompt_rc"] if cmd[:3] == ["herdr", "agent", "prompt"] else 0,
                      effect=p_effect)
    persist_real = _cap((paths, "BRIEFS"), (paths, "caller_role"), (paths, "self_ws"),
                        (paths, "self_pane"), (paths, "agent_rows"), (paths, "run"),
                        (paths, "herdr_json"), (paths, "delete_session"), (paths, "require_pane"),
                        (paths, "caller_name"), (paths, "register_chain_dispatch"),
                        (registry, "load_registry"), (registry, "registry_update"),
                        (spawn, "new_sid"), (spawn, "ensure_watcher"), (spawn, "role_model"), (time, "sleep"))
    try:
        _set([(paths, "BRIEFS", p_briefs), (paths, "caller_role", lambda: None),
              (paths, "caller_name", lambda: None), (paths, "self_ws", lambda: ""),
              (paths, "self_pane", lambda: "w9:pSelf"),
              (paths, "agent_rows", lambda *a, **k: [dict(r) for r in pstate["rows"]]),
              (paths, "run", p_run), (paths, "herdr_json", p_herdr),
              (paths, "delete_session", p_delete), (paths, "require_pane", lambda: "w9:pOwn"),
              (paths, "register_chain_dispatch", lambda *a, **k: None),
              (registry, "load_registry", lambda: pstate["reg"]),
              (registry, "registry_update", p_registry_update),
              (spawn, "new_sid", p_sid), (spawn, "ensure_watcher", lambda pane: "watcher stub"),
              (spawn, "role_model", lambda role: "stub/role-model"),
              (time, "sleep", lambda *_a, **_k: None)])

        # (b) first prompt on a fresh marker: no reset, one prompt, marker set.
        p_setup([_row("planner-pordofix", "w9:pP", "sid-old")],
                {"pordofix": {"stage": "working", "agents": {"planner-pordofix": {
                    "role": "planner", "sid": "sid-old", "prompted_sid": None}}}})
        pb_rc, _pb_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        pb_entry = pstate["reg"]["pordofix"]["agents"]["planner-pordofix"]
        check("persist (b): marker None -> no reset start, one prompt, marker becomes sid",
              pb_rc == 0 and pstate["starts"] == [] and len(p_prompts()) == 1
              and pb_entry.get("prompted_sid") == "sid-old",
              f"rc={pb_rc} starts={pstate['starts']} prompts={len(p_prompts())} entry={pb_entry}")

        # (c) reuse of an already-prompted sid: reset, then prompt, then new marker.
        p_setup([_row("planner-pordofix", "w9:pP", "sid-old")],
                {"pordofix": {"stage": "working", "agents": {"planner-pordofix": {
                    "role": "planner", "sid": "sid-old", "prompted_sid": "sid-old",
                    "parent": "foreman-pordofix"}}}})
        pc_rc, pc_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        pc_start = pstate["starts"][0] if pstate["starts"] else []
        pc_entry = pstate["reg"]["pordofix"]["agents"]["planner-pordofix"]
        check("persist (c): reuse resets same pane/new sid, deletes old, then prompts, marks new sid",
              pc_rc == 0 and len(pstate["starts"]) == 1 and len(p_prompts()) == 1
              and pc_start[pc_start.index("--pane") + 1] == "w9:pP"
              and pc_start[pc_start.index("--session-id") + 1] == "new-sid-1"
              and pc_start[pc_start.index("--profile") + 1] == "planner"
              and pstate["deleted"] == ["sid-old"]
              and pc_entry.get("sid") == "new-sid-1" and pc_entry.get("prompted_sid") == "new-sid-1"
              and pc_entry.get("parent") == "foreman-pordofix"
              and "reset planner-pordofix -> new session, pane w9:pP" in pc_out,
              f"rc={pc_rc} start={pc_start} prompts={len(p_prompts())} deleted={pstate['deleted']} entry={pc_entry}")

        # (d) prompt failure after a reset: marker stays None, retry does not reset again.
        p_setup([_row("planner-pordofix", "w9:pP", "sid-old")],
                {"pordofix": {"stage": "working", "agents": {"planner-pordofix": {
                    "role": "planner", "sid": "sid-old", "prompted_sid": "sid-old"}}}},
                prompt_rc=1, flip=False)
        pd_fail_rc, _pd_fail_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        pd_after_fail = dict(pstate["reg"]["pordofix"]["agents"]["planner-pordofix"])
        pstate["prompt_rc"], pstate["flip"] = 0, True
        pd_retry_rc, _pd_retry_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        pd_entry = pstate["reg"]["pordofix"]["agents"]["planner-pordofix"]
        check("persist (d): prompt failure after reset leaves marker None; retry sends no second start",
              pd_fail_rc == 1 and pd_after_fail.get("prompted_sid") is None
              and pd_retry_rc == 0 and len(pstate["starts"]) == 1 and len(p_prompts()) == 2
              and pd_entry.get("prompted_sid") == "new-sid-1",
              f"rc1={pd_fail_rc} after_fail={pd_after_fail} rc2={pd_retry_rc} "
              f"starts={len(pstate['starts'])} entry={pd_entry}")

        # (e) spawn-exists reset then dispatch: exactly one start across both.
        p_setup([_row("planner-pordofix", "w9:pP", "sid-old")],
                {"pordofix": {"stage": "working", "agents": {"planner-pordofix": {
                    "role": "planner", "sid": "sid-old", "prompted_sid": "sid-old",
                    "parent": "foreman-pordofix"}}}})
        pe_rc, pe_out = _capout(lambda: spawn.cmd_spawn(argparse.Namespace(
            role="planner", slug="pordofix", dry_run=False, no_scope=None, model=None)))
        pe_entry = dict(pstate["reg"]["pordofix"]["agents"]["planner-pordofix"])
        pe_disp_rc, _pe_disp_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        check("persist (e): spawn-exists reset then dispatch does not reset twice (one start total)",
              pe_rc == 0 and "watcher stub" in pe_out
              and pe_entry.get("prompted_sid") is None
              and pe_entry.get("parent") == "foreman-pordofix"
              and pstate["reg"]["pordofix"]["agents"]["planner-pordofix"].get("parent") == "foreman-pordofix"
              and pe_disp_rc == 0 and len(pstate["starts"]) == 1 and len(p_prompts()) == 1,
              f"rc={pe_rc} rc2={pe_disp_rc} starts={len(pstate['starts'])} "
              f"prompts={len(p_prompts())} entry={pe_entry}")

        # (f) spawn-exists dry-run: would reset line, zero start/sid/run.
        p_setup([_row("planner-pordofix", "w9:pP", "sid-old")], {})
        pf_rc, pf_out = _capout(lambda: spawn.cmd_spawn(argparse.Namespace(
            role="planner", slug="pordofix", dry_run=True, no_scope=None, model=None)))
        check("persist (f): spawn-exists dry-run prints would reset, zero start/sid/run",
              pf_rc == 0 and "would reset: planner-pordofix pane=w9:pP" in pf_out
              and pstate["starts"] == [] and pstate["sids"] == [] and pstate["run"] == [],
              f"rc={pf_rc} out={pf_out!r} starts={pstate['starts']} sids={pstate['sids']} run={pstate['run']}")

        # (g) persistent worker: dispatch never resets, spawn-exists prints exists.
        p_setup([_row("worker-pordofix", "w9:pW", "sid-w")],
                {"pordofix": {"stage": "working", "agents": {"worker-pordofix": {
                    "role": "worker", "sid": "sid-w", "prompted_sid": "sid-w"}}}})
        pg_rc, _pg_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="worker", slug="pordofix")))
        pg_entry = pstate["reg"]["pordofix"]["agents"]["worker-pordofix"]
        pg_spawn_rc, pg_spawn_out = _capout(lambda: spawn.cmd_spawn(argparse.Namespace(
            role="worker", slug="pordofix", dry_run=False, no_scope=None, model=None)))
        check("persist (g): persistent worker dispatch sends zero reset starts; spawn-exists prints exists unchanged",
              pg_rc == 0 and pstate["starts"] == [] and len(p_prompts()) == 1
              and pg_entry.get("prompted_sid") == "sid-w"
              and pg_spawn_rc == 0 and "exists: worker-pordofix" in pg_spawn_out
              and pstate["starts"] == [] and pstate["sids"] == [],
              f"rc={pg_rc} entry={pg_entry} rc2={pg_spawn_rc} out2={pg_spawn_out.strip()!r}")

        # (h) working keeps exit 4; blocked non-persistent refuses with exit 1.
        p_setup([_row("planner-pordofix", "w9:pP", "sid-old", "working")], {"pordofix": {"stage": "working"}})
        ph_rc, _ph_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        p_setup([_row("planner-pordofix", "w9:pP", "sid-old", "blocked")], {"pordofix": {"stage": "working"}})
        ph_blocked_rc, ph_blocked_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        check("persist (h): working still exits 4; blocked non-persistent refuses exit 1, no prompt/start",
              ph_rc == 4 and ph_blocked_rc == 1
              and "refusing: planner-pordofix is blocked; reset it between briefs, not during one" in ph_blocked_out
              and p_prompts() == [] and pstate["starts"] == [],
              f"rc={ph_rc} rc_blocked={ph_blocked_rc} out={ph_blocked_out.strip()!r}")

        # (i) D3: the marker write is warning-only. The reset's registry write
        #     succeeds, the prompted_sid write raises: the delivered prompt still
        #     returns 0 and a retry does not reset a second time.
        p_setup([_row("planner-pordofix", "w9:pP", "sid-old")],
                {"pordofix": {"stage": "working", "agents": {"planner-pordofix": {
                    "role": "planner", "sid": "sid-old", "prompted_sid": "sid-old"}}}})
        p_reg_calls = {"n": 0}

        def p_marker_fails(mutate):
            p_reg_calls["n"] += 1
            if p_reg_calls["n"] >= 2:
                raise paths.OrqError("stubbed marker write boom")
            return mutate(pstate["reg"])

        _marker_saved = _set([(registry, "registry_update", p_marker_fails)])
        try:
            pi_rc, _pi_out, pi_err = _capboth(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        finally:
            _uncap(_marker_saved)
        pi_prompts_first = len(p_prompts())
        pi_entry_after = dict(pstate["reg"]["pordofix"]["agents"]["planner-pordofix"])
        pstate["rows"][0]["agent_status"] = "idle"
        pi_retry_rc, _pi_retry_out = _capout(lambda: brief_dispatch.cmd_dispatch(argparse.Namespace(role="planner", slug="pordofix")))
        check("persist (i): failed marker write warns only: rc 0, one prompt, marker unset, retry starts no second reset",
              pi_rc == 0 and pi_prompts_first == 1
              and pi_entry_after.get("prompted_sid") is None
              and "warning: registry prompted_sid update failed for planner-pordofix: stubbed marker write boom" in pi_err
              and pi_retry_rc == 0 and len(p_prompts()) == 2
              and len(pstate["starts"]) == 1,
              f"rc={pi_rc} prompts_first={pi_prompts_first} err={pi_err.strip()!r} "
              f"entry={pi_entry_after} retry_rc={pi_retry_rc} starts={len(pstate['starts'])}")
    finally:
        _uncap(persist_real)
        shutil.rmtree(p_briefs, ignore_errors=True)
        shutil.rmtree(persist_dir, ignore_errors=True)

    _uncap(_real_paths)
    shutil.rmtree(_iso_tmp, ignore_errors=True)
    print("all checks passed" if failures == 0 else f"{failures} check(s) failed")
    return 0 if failures == 0 else 1
