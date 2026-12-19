# Ordo

Ordo is a Herdr orchestration procedure for coding agents. Angel orchestrates;
a foreman runs one task family with planner, worker, reviewer and scout panes
under it. Children are real Herdr panes with registry records, not in-session
subagents.

## One family

```mermaid
graph TD
    A[Angel] --> F["foreman-<slug>"]
    F --> P[planner]
    F --> W2["worker (slice -2)"]
    F --> W3["worker (slice -3)"]
    F --> R[reviewer]
    F --> S[scout]
    P -.-> S
    W2 -.-> S
    W3 -.-> S
    R -.-> S
```

An Angel tree can hold several families at once. Workers are parallel slices
of one task, each with its own brief; the scout does read-only research for
any of them.

## Quick start

Run from the repo root.

```sh
# spawn a foreman for one task family in its own tab
# (a foreman needs a scope, or --no-scope "<reason>")
python3 scripts/orq.py spawn foreman my-task --no-scope "single-slice task"

# read or update the family's registry record (locked)
python3 scripts/orq.py registry get my-task

# write a brief file and print the dispatch line (body on stdin)
python3 scripts/orq.py brief foreman my-task < brief.md

# prompt the live agent, and prove it started
python3 scripts/orq.py dispatch foreman my-task

# ensure this tree's event watcher is running (daemon)
python3 scripts/orq.py watch --restart

# run acceptance in the record's worktree (pre-land); prints exit/head/tree/worktree
python3 scripts/orq.py verify my-task

# land a commit on green (verified, staged, retired), or init green
python3 scripts/orq.py land my-task --commit <ref>
```

## STT install and paths

Install whisper.cpp locally (then transcription is offline):

```sh
mkdir -p ~/.local/share/ordo-stt/{bin,models,src}
git clone --depth 1 https://github.com/ggml-org/whisper.cpp ~/.local/share/ordo-stt/src/whisper.cpp
cmake -S ~/.local/share/ordo-stt/src/whisper.cpp -B ~/.local/share/ordo-stt/src/whisper.cpp/build -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF
cmake --build ~/.local/share/ordo-stt/src/whisper.cpp/build --target whisper-cli -j8
install -m755 ~/.local/share/ordo-stt/src/whisper.cpp/build/bin/whisper-cli ~/.local/share/ordo-stt/bin/whisper-cli
curl -fL --retry 3 -o ~/.local/share/ordo-stt/models/ggml-base.en.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin
```

Defaults: `ORDO_STT_BIN` -> `~/.local/share/ordo-stt/bin/whisper-cli`,
`ORDO_STT_MODEL` -> `~/.local/share/ordo-stt/models/ggml-base.en.bin`,
`ORDO_STT_CAPTURE_BIN` -> `parec`.

Double-Esc (within 350 ms) starts recording; single Esc stops and transcribes locally with
`whisper-cli`, then appends the transcript to the editor for review (no auto-submit). The
status/widget show `● REC` + live bars and `… transcribing`; on success the status shows
`✓ stt inserted` and the widget shows `✓ inserted <n> chars: <text>`, while errors show
`✗ stt: <message>` in both. Set `"doubleEscapeAction": "none"` in Pi settings so Pi's own
double-Esc action does not swallow the gesture.

## Where to read more

- `SKILL.md` - core procedure for every role.
- `ORCHESTRATION.md` - the orchestrator half (Angel and foreman).
- `agents/` - role profiles, one `.md` per role.
