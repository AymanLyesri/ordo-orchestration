import { describe, expect, test } from "bun:test";
import { spawn as realSpawn } from "node:child_process";
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import sttExtension, {
	appendTranscript,
	chooseCommitCut,
	COMMIT_CHUNKS,
	COMMIT_TAIL_CHUNKS,
	DOUBLE_MS,
	FINAL_TIMEOUT_MS,
	makeWav,
	nextEscState,
	pcmRms,
	renderSttWidget,
	resolveSttPaths,
	transcribeWav,
} from "../extensions/stt.ts";

class FakeCustomEditor {
	superCalls: string[] = [];
	autocomplete = false;
	text = "";
	constructor(public tui: any, public theme: any, public keybindings: any) {}
	handleInput(data: string) {
		this.superCalls.push(data);
	}
	isShowingAutocomplete() {
		return this.autocomplete;
	}
	getText() {
		return this.text;
	}
	setText(t: string) {
		this.text = t;
	}
}

type HarnessOpts = {
	mode?: string;
	env?: Record<string, string | undefined>;
	now?: () => number;
	spawn?: any;
	text?: string;
};

function makeHarness(opts: HarnessOpts = {}) {
	const handlers: Record<string, Function> = {};
	const pi: any = {
		on: (name: string, fn: Function) => {
			handlers[name] = fn;
		},
	};
	let editorFactory: any;
	let editor: FakeCustomEditor | undefined;
	const statuses: Record<string, string | undefined> = {};
	const statusHistory: Array<[string, string | undefined]> = [];
	const widgets = new Map<string, any>();
	let widgetOptions: any;
	let editorText = opts.text ?? "";
	const tui = {
		renders: 0,
		requestRender() {
			this.renders++;
		},
	};
	const ctx: any = {
		mode: opts.mode ?? "tui",
		ui: {
			setEditorComponent: (f: any) => {
				editorFactory = f;
			},
			getEditorComponent: () => editorFactory,
			setStatus: (k: string, v: string | undefined) => {
				statuses[k] = v;
				statusHistory.push([k, v]);
			},
			setWidget: (k: string, f: any, o?: any) => {
				if (f === undefined) {
					widgets.delete(k);
					widgetOptions = undefined;
				} else {
					widgetOptions = o;
					widgets.set(k, typeof f === "function" ? f(tui, {}) : f);
				}
			},
			getEditorText: () => editorText,
			setEditorText: (t: string) => {
				editorText = t;
			},
		},
	};
	let simNow = 0;
	let nextTimerId = 1;
	const timers: Array<{ id: number; fn: () => void; at: number; cleared: boolean; fired: boolean }> = [];
	const setTimer = (fn: () => void, ms: number) => {
		const timer = { id: nextTimerId++, fn, at: simNow + ms, cleared: false, fired: false };
		timers.push(timer);
		return timer;
	};
	const clearTimer = (timer: any) => {
		if (timer) timer.cleared = true;
	};
	const advanceTimers = (ms: number) => {
		simNow += ms;
		for (;;) {
			const due = timers
				.filter((t) => !t.cleared && !t.fired && t.at <= simNow)
				.sort((a, b) => a.at - b.at || a.id - b.id)[0];
			if (!due) break;
			due.fired = true;
			due.fn();
		}
	};
	sttExtension(pi, {
		CustomEditor: FakeCustomEditor,
		env: opts.env ?? { PATH: "" },
		now: opts.now,
		spawn: opts.spawn,
		setTimer,
		clearTimer,
	});
	const start = async () => {
		await handlers.session_start({}, ctx);
		if (editorFactory) editor = editorFactory(tui, {}, {});
		return editor;
	};
	const shutdown = () => handlers.session_shutdown?.({}, ctx);
	const renderWidget = () => widgets.get("ordo-stt")?.render?.(80) ?? [];
	return {
		handlers,
		ctx,
		start,
		shutdown,
		editor: () => editor!,
		tui,
		statuses,
		statusHistory,
		advanceTimers,
		widgets,
		widgetOptions: () => widgetOptions,
		renderWidget,
		editorText: () => editorText,
	};
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function waitFor(predicate: () => boolean, label: string, timeoutMs = 4000) {
	const deadline = Date.now() + timeoutMs;
	while (!predicate()) {
		if (Date.now() > deadline) throw new Error(`timed out waiting for ${label}`);
		await sleep(10);
	}
}

const alive = (pid: number): boolean => {
	try {
		process.kill(pid, 0);
		return true;
	} catch {
		return false;
	}
};

function makeTempScripts() {
	const dir = mkdtempSync(join(tmpdir(), "stt-test-"));
	const write = (name: string, body: string) => {
		const p = join(dir, name);
		writeFileSync(p, body);
		chmodSync(p, 0o755);
		return p;
	};
	const capture = write(
		"fake-parec",
		`#!/usr/bin/env python3
import struct, sys, time, signal
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
sys.stdout.buffer.write(struct.pack("<2880h", *([2000] * 2880)))
sys.stdout.buffer.flush()
while True:
    time.sleep(0.1)
`,
	);
	const captureEmpty = write(
		"fake-parec-empty",
		`#!/usr/bin/env python3
import sys, time, signal
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.1)
`,
	);
	const whisperOk = write("fake-whisper-ok", `#!/bin/sh\necho "hello"\necho "world"\n`);
	const whisperFail = write("fake-whisper-fail", `#!/bin/sh\necho "model load failed" >&2\nexit 3\n`);
	const whisperEmpty = write("fake-whisper-empty", `#!/bin/sh\nexit 0\n`);
	const whisperSlow = write("fake-whisper-slow", `#!/bin/sh\nexec sleep 5\n`);
	const whisperDelayed = write(
		"fake-whisper-delayed",
		`#!/bin/sh\nsleep 0.25\necho "delayed words"\n`,
	);
	const marker = join(dir, "stream.marker");
	const captureStream = write(
		"fake-parec-stream",
		`#!/usr/bin/env python3
import os, struct, sys, time, signal
MARKER = ${JSON.stringify(marker)}
def term(*a):
    try:
        open(MARKER, "w").close()
    except Exception:
        pass
    sys.exit(0)
signal.signal(signal.SIGTERM, term)
chunk = struct.pack("<1600h", *([2000] * 1600))
while True:
    sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()
    time.sleep(0.1)
`,
	);
	const captureBurst = write(
		"fake-parec-burst",
		`#!/usr/bin/env python3
import struct, sys, time, signal
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
sys.stdout.buffer.write(struct.pack("<1600h", *([2000] * 1600)) * 50)
sys.stdout.buffer.flush()
while True:
    time.sleep(0.1)
`,
	);
	const regrowTrigger = join(dir, "regrow.trigger");
	const captureRegrow = write(
		"fake-parec-regrow",
		`#!/usr/bin/env python3
import os, struct, sys, time, signal
TRIGGER = ${JSON.stringify(regrowTrigger)}
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
chunk = struct.pack("<1600h", *([2000] * 1600))
out = sys.stdout.buffer
for _ in range(50):
    out.write(chunk)
    out.flush()
while not os.path.exists(TRIGGER):
    time.sleep(0.05)
for _ in range(40):
    out.write(chunk)
    out.flush()
while True:
    time.sleep(0.1)
`,
	);
	const whisperMarker = write(
		"fake-whisper-marker",
		`#!/bin/sh
if [ -f ${JSON.stringify(marker)} ]; then
  echo "clean final words"
else
  echo "rough words"
fi
`,
	);
	const whisperChunks = write(
		"fake-whisper-chunks",
		`#!/bin/sh
bytes=$(wc -c < "$4")
echo "w$(( (bytes - 44) / 3200 ))"
`,
	);
	const whisperSized = write(
		"fake-whisper-sized",
		`#!/bin/sh
bytes=$(wc -c < "$4")
echo "part$(( (bytes - 44) / 3200 ))"
`,
	);
	const whisperMarkerDelayed = write(
		"fake-whisper-marker-delayed",
		`#!/bin/sh
if [ -f ${JSON.stringify(marker)} ]; then
  sleep 0.25
  echo "clean final words"
else
  echo "rough words"
fi
`,
	);
	const whisperFailOnMarker = write(
		"fake-whisper-fail-marker",
		`#!/bin/sh
if [ -f ${JSON.stringify(marker)} ]; then
  echo "final doomed" >&2
  exit 4
else
  echo "rough words"
fi
`,
	);
	const model = join(dir, "fake-model.bin");
	writeFileSync(model, "model");
	const cleanup = () => rmSync(dir, { recursive: true, force: true });
	return {
		dir,
		write,
		capture,
		captureEmpty,
		whisperOk,
		whisperFail,
		whisperEmpty,
		whisperSlow,
		whisperDelayed,
		captureStream,
		captureBurst,
		captureRegrow,
		regrowTrigger,
		whisperMarker,
		whisperChunks,
		whisperSized,
		whisperMarkerDelayed,
		whisperFailOnMarker,
		model,
		cleanup,
	};
}

describe("escape state machine", () => {
	test("single Esc forwards, second within 350ms starts, 351ms forwards twice", () => {
		const r1 = nextEscState({ mode: "idle", lastEscAt: 0, suppressUntil: 0 }, "escape", 1000);
		expect(r1.action).toBe("forward");
		expect(r1.state.lastEscAt).toBe(1000);
		const r2 = nextEscState(r1.state, "escape", 1000 + DOUBLE_MS);
		expect(r2.action).toBe("start");
		expect(r2.state.mode).toBe("recording");
		const r3 = nextEscState(r1.state, "escape", 1000 + DOUBLE_MS + 1);
		expect(r3.action).toBe("forward");
		expect(r3.state.lastEscAt).toBe(1351);
	});

	test("recording consumes stop and sets suppress window; transcribing/trailing ignore", () => {
		const stop = nextEscState({ mode: "recording", lastEscAt: 0, suppressUntil: 0 }, "escape", 5000);
		expect(stop.action).toBe("stop");
		expect(stop.state.mode).toBe("transcribing");
		expect(stop.state.suppressUntil).toBe(5000 + DOUBLE_MS);
		const during = nextEscState(stop.state, "escape", 5100);
		expect(during.action).toBe("ignore");
		expect(during.state).toEqual(stop.state);
		const trailing = nextEscState({ mode: "result", lastEscAt: 0, suppressUntil: 5350 }, "escape", 5200);
		expect(trailing.action).toBe("ignore");
		const after = nextEscState({ mode: "idle", lastEscAt: 0, suppressUntil: 5350 }, "escape", 5400);
		expect(after.action).toBe("forward");
	});

	test("result/error behave like idle for the next Esc", () => {
		const r = nextEscState({ mode: "error", lastEscAt: 0, suppressUntil: 0 }, "escape", 100);
		expect(r.action).toBe("forward");
		expect(r.state.lastEscAt).toBe(100);
		const r2 = nextEscState(r.state, "escape", 200);
		expect(r2.action).toBe("start");
	});
});

describe("audio and text helpers", () => {
	test("pcmRms computes clamped little-endian int16 RMS", () => {
		expect(pcmRms(Buffer.alloc(0))).toBe(0);
		expect(pcmRms(Buffer.from([1]))).toBe(0);
		expect(pcmRms(Buffer.alloc(8))).toBe(0);
		const half = Buffer.alloc(4);
		half.writeInt16LE(16384, 0);
		half.writeInt16LE(-16384, 2);
		expect(pcmRms(half)).toBeCloseTo(0.5, 3);
		const full = Buffer.alloc(4);
		full.writeInt16LE(-32768, 0);
		full.writeInt16LE(-32768, 2);
		expect(pcmRms(full)).toBe(1);
	});

	test("makeWav writes a 44-byte RIFF/WAVE header and copies PCM", () => {
		const pcm = Buffer.from([1, 2, 3, 4]);
		const wav = makeWav(pcm, 16000);
		expect(wav.length).toBe(48);
		expect(wav.toString("ascii", 0, 4)).toBe("RIFF");
		expect(wav.readUInt32LE(4)).toBe(40);
		expect(wav.toString("ascii", 8, 12)).toBe("WAVE");
		expect(wav.toString("ascii", 12, 16)).toBe("fmt ");
		expect(wav.readUInt32LE(16)).toBe(16);
		expect(wav.readUInt16LE(20)).toBe(1);
		expect(wav.readUInt16LE(22)).toBe(1);
		expect(wav.readUInt32LE(24)).toBe(16000);
		expect(wav.readUInt32LE(28)).toBe(32000);
		expect(wav.readUInt16LE(32)).toBe(2);
		expect(wav.readUInt16LE(34)).toBe(16);
		expect(wav.toString("ascii", 36, 40)).toBe("data");
		expect(wav.readUInt32LE(40)).toBe(4);
		expect([...wav.subarray(44)]).toEqual([1, 2, 3, 4]);
	});

	test("appendTranscript handles empty, spaced, and whitespace-tail existing text", () => {
		expect(appendTranscript("", "hello")).toBe("hello");
		expect(appendTranscript("hello", "world")).toBe("hello world");
		expect(appendTranscript("hello ", "world")).toBe("hello world");
		expect(appendTranscript("hello\n", "world")).toBe("hello\nworld");
		expect(appendTranscript("hello", "")).toBe("hello");
	});

	test("resolveSttPaths defaults and env overrides", () => {
		const defaults = resolveSttPaths({});
		expect(defaults.bin.endsWith("/.local/share/ordo-stt/bin/whisper-cli")).toBe(true);
		expect(defaults.model.endsWith("/.local/share/ordo-stt/models/ggml-base.en.bin")).toBe(true);
		expect(defaults.capture).toBe("parec");
		const over = resolveSttPaths({
			ORDO_STT_BIN: "/x/bin",
			ORDO_STT_MODEL: "/x/model.bin",
			ORDO_STT_CAPTURE_BIN: "/x/cap",
		});
		expect(over).toEqual({ bin: "/x/bin", model: "/x/model.bin", capture: "/x/cap" });
	});
});

describe("widget render", () => {
	test("recording header and 24 bar glyphs", () => {
		const rec = renderSttWidget({ mode: "recording", levels: [0, 0.25, 0.5, 0.75, 1], seconds: 3 });
		expect(rec[0]).toBe("● REC 0:03  Esc to stop");
		expect(rec[1].length).toBe(24);
		expect(rec[1]).toContain(" ▂▅▇█");
		expect(rec[1].trim()).toBe("▂▅▇█");
		expect(renderSttWidget({ mode: "recording", levels: [], seconds: 65 })[0]).toBe(
			"● REC 1:05  Esc to stop",
		);
	});

	test("transcribing, result, error, idle", () => {
		expect(renderSttWidget({ mode: "transcribing" })).toEqual(["… transcribing"]);
		expect(renderSttWidget({ mode: "result", preview: "hi there" })).toEqual([
			"✓ inserted 8 chars: hi there",
		]);
		const longPreview = "word ".repeat(20).trim();
		expect(renderSttWidget({ mode: "result", preview: longPreview })).toEqual([
			`✓ inserted ${longPreview.length} chars: ${longPreview}`,
		]);
		expect(renderSttWidget({ mode: "error", message: "boom" })).toEqual(["✗ stt: boom"]);
		expect(renderSttWidget({ mode: "idle" })).toEqual([]);
	});
});

describe("transcribeWav", () => {
	test("missing binary, model, or audio rejects with stt errors", async () => {
		const t = makeTempScripts();
		try {
			const wav = join(t.dir, "a.wav");
			writeFileSync(wav, makeWav(Buffer.alloc(4)));
			await expect(transcribeWav(wav, { bin: join(t.dir, "nope"), model: t.model })).rejects.toThrow(
				"stt: missing whisper-cli",
			);
			await expect(transcribeWav(wav, { bin: t.whisperOk, model: join(t.dir, "nope") })).rejects.toThrow(
				"stt: missing model",
			);
			await expect(transcribeWav(join(t.dir, "nope.wav"), { bin: t.whisperOk, model: t.model })).rejects.toThrow(
				"stt: missing audio file",
			);
		} finally {
			t.cleanup();
		}
	});

	test("joins stdout lines with single space", async () => {
		const t = makeTempScripts();
		try {
			const wav = join(t.dir, "a.wav");
			writeFileSync(wav, makeWav(Buffer.alloc(4)));
			const text = await transcribeWav(wav, { bin: t.whisperOk, model: t.model });
			expect(text).toBe("hello world");
		} finally {
			t.cleanup();
		}
	});

	test("nonzero exit, empty output, and timeout reject cleanly", async () => {
		const t = makeTempScripts();
		try {
			const wav = join(t.dir, "a.wav");
			writeFileSync(wav, makeWav(Buffer.alloc(4)));
			await expect(transcribeWav(wav, { bin: t.whisperFail, model: t.model })).rejects.toThrow(
				"stt: whisper-cli exited 3: model load failed",
			);
			await expect(transcribeWav(wav, { bin: t.whisperEmpty, model: t.model })).rejects.toThrow(
				"stt: no speech detected",
			);
			await expect(
				transcribeWav(wav, { bin: t.whisperSlow, model: t.model, timeoutMs: 100 }),
			).rejects.toThrow("stt: whisper-cli timed out");
		} finally {
			t.cleanup();
		}
	});

	test("timeout kills the whisper child process", async () => {
		const t = makeTempScripts();
		try {
			const wav = join(t.dir, "a.wav");
			writeFileSync(wav, makeWav(Buffer.alloc(4)));
			let pid = 0;
			const trackingSpawn = (...args: any[]) => {
				const child = (realSpawn as any)(...args);
				pid = child.pid;
				return child;
			};
			await expect(
				transcribeWav(wav, { bin: t.whisperSlow, model: t.model, timeoutMs: 100 }, trackingSpawn),
			).rejects.toThrow("stt: whisper-cli timed out");
			expect(pid).toBeGreaterThan(0);
			await waitFor(() => !alive(pid), "timed-out whisper child dead", 2000);
			expect(alive(pid)).toBe(false);
		} finally {
			t.cleanup();
		}
	});
});

describe("extension wiring", () => {
	test("non-tui session ignores registration", async () => {
		const h = makeHarness({ mode: "rpc" });
		await h.start();
		expect(h.editor()).toBeUndefined();
		expect(h.statuses["ordo-stt"]).toBeUndefined();
		expect(h.widgets.size).toBe(0);
	});

	test("tui session registers custom editor, status, and widget; non-Esc passes through", async () => {
		const t = makeTempScripts();
		try {
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			});
			const ed = await h.start();
			expect(ed).toBeDefined();
			expect(ed instanceof FakeCustomEditor).toBe(true);
			ed.handleInput("x");
			expect(ed.superCalls).toEqual(["x"]);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			h.shutdown();
		} finally {
			t.cleanup();
		}
	});

	test("autocomplete showing passes Esc straight through without arming", async () => {
		const t = makeTempScripts();
		try {
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			});
			const ed = await h.start();
			ed.autocomplete = true;
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual(["\x1b"]);
			expect(h.widgets.size).toBe(0);
			ed.autocomplete = false;
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual(["\x1b"]);
			h.advanceTimers(DOUBLE_MS);
			expect(ed.superCalls).toEqual(["\x1b", "\x1b"]);
			expect(h.widgets.size).toBe(0);
			h.shutdown();
		} finally {
			t.cleanup();
		}
	});

	test("autocomplete showing passes Kitty Esc straight through without arming", async () => {
		const t = makeTempScripts();
		try {
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			});
			const ed = await h.start();
			ed.autocomplete = true;
			ed.handleInput("\x1b[27u");
			ed.handleInput("\x1b[27;3u");
			expect(ed.superCalls).toEqual(["\x1b[27u", "\x1b[27;3u"]);
			expect(h.widgets.size).toBe(0);
			ed.autocomplete = false;
			ed.handleInput("\x1b[27u");
			expect(ed.superCalls).toEqual(["\x1b[27u", "\x1b[27;3u"]);
			h.advanceTimers(DOUBLE_MS);
			expect(ed.superCalls).toEqual(["\x1b[27u", "\x1b[27;3u", "\x1b[27u"]);
			expect(h.widgets.size).toBe(0);
			h.shutdown();
		} finally {
			t.cleanup();
		}
	});

	test("double-Esc starts recording, shows REC widget, Esc stops and inserts transcript", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual([]);
			clock += 200;
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual([]);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.widgetOptions()).toEqual({ placement: "belowEditor" });
			expect(h.renderWidget()[0]).toContain("● REC 0:00  Esc to stop");
			expect(h.tui.renders).toBeGreaterThan(0);
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			clock += 1000;
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.renderWidget()).toEqual(["✓ inserted 11 chars: hello world"]);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.editorText()).toBe("prefix hello world");
			expect(h.editorText()).not.toContain("submit");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("Kitty double-Esc starts recording, Kitty Esc stops and inserts transcript", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b[27u");
			expect(ed.superCalls).toEqual([]);
			clock += 200;
			ed.handleInput("\x1b[27u");
			expect(ed.superCalls).toEqual([]);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.widgetOptions()).toEqual({ placement: "belowEditor" });
			expect(h.renderWidget()[0]).toContain("● REC 0:00  Esc to stop");
			expect(h.tui.renders).toBeGreaterThan(0);
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			clock += 1000;
			ed.handleInput("\x1b[27u");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.renderWidget()).toEqual(["✓ inserted 11 chars: hello world"]);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.editorText()).toBe("prefix hello world");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("Kitty modifier and release Esc forms forward without arming or starting", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b[27;3u");
			ed.handleInput("\x1b[27;3u");
			ed.handleInput("\x1b[27;1:3u");
			ed.handleInput("\x1b[27;1:3u");
			expect(ed.superCalls).toEqual(["\x1b[27;3u", "\x1b[27;3u", "\x1b[27;1:3u", "\x1b[27;1:3u"]);
			expect(h.widgets.size).toBe(0);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			ed.handleInput("\x1b[27u");
			expect(ed.superCalls).toEqual(["\x1b[27;3u", "\x1b[27;3u", "\x1b[27;1:3u", "\x1b[27;1:3u"]);
			expect(h.widgets.size).toBe(0);
			ed.handleInput("\x1b[27u");
			expect(ed.superCalls).toEqual(["\x1b[27;3u", "\x1b[27;3u", "\x1b[27;1:3u", "\x1b[27;1:3u"]);
			expect(h.widgets.size).toBe(1);
			expect(h.renderWidget()[0]).toContain("● REC");
			expect(h.statuses["ordo-stt"]).toBeUndefined();
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("351ms gap forwards both Escs; trailing Esc in suppress window ignored", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.capture,
				ORDO_STT_BIN: t.whisperDelayed,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual([]);
			clock += 351;
			h.advanceTimers(351);
			expect(ed.superCalls).toEqual(["\x1b"]);
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual(["\x1b"]);
			h.advanceTimers(DOUBLE_MS);
			expect(ed.superCalls).toEqual(["\x1b", "\x1b"]);
			expect(h.widgets.size).toBe(0);
			// second Esc within 350ms of the previous arms then starts? no: previous was forwarded
			clock += 100;
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual(["\x1b", "\x1b"]);
			expect(h.renderWidget()[0]).toContain("● REC");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			clock += 100;
			ed.handleInput("\x1b");
			// now transcribing (suppressUntil = clock + 350), Esc ignored
			const callsBefore = ed.superCalls.length;
			clock += 100;
			ed.handleInput("\x1b");
			expect(ed.superCalls.length).toBe(callsBefore);
			expect(h.renderWidget()).toEqual(["… transcribing"]);
			await waitFor(() => h.editorText() === "delayed words", "delayed transcript");
			expect(h.editorText()).toBe("delayed words");
			// result mode but still inside the 350ms suppress window (clock frozen at stop+100)
			ed.handleInput("\x1b");
			expect(ed.superCalls.length).toBe(callsBefore);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("missing capture, whisper-cli, and model produce error state", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		try {
			const captureCase = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: join(t.dir, "missing-parec"),
					ORDO_STT_BIN: t.whisperOk,
					ORDO_STT_MODEL: t.model,
				},
				now: () => clock,
			});
			const e1 = await captureCase.start();
			e1.handleInput("\x1b");
			e1.handleInput("\x1b");
			expect(captureCase.statuses["ordo-stt"]).toBeUndefined();
			expect(captureCase.renderWidget()).toEqual([
				`✗ stt: capture command not found: ${join(t.dir, "missing-parec")}`,
			]);
			captureCase.shutdown();

			const binCase = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: t.capture,
					ORDO_STT_BIN: join(t.dir, "missing-whisper"),
					ORDO_STT_MODEL: t.model,
				},
				now: () => clock,
			});
			const e2 = await binCase.start();
			e2.handleInput("\x1b");
			e2.handleInput("\x1b");
			expect(binCase.statuses["ordo-stt"]).toBeUndefined();
			expect(binCase.renderWidget()).toEqual([
				`✗ stt: missing whisper-cli at ${join(t.dir, "missing-whisper")}`,
			]);
			binCase.shutdown();

			const modelCase = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: t.capture,
					ORDO_STT_BIN: t.whisperOk,
					ORDO_STT_MODEL: join(t.dir, "missing-model.bin"),
				},
				now: () => clock,
			});
			const e3 = await modelCase.start();
			e3.handleInput("\x1b");
			e3.handleInput("\x1b");
			expect(modelCase.statuses["ordo-stt"]).toBeUndefined();
			expect(modelCase.renderWidget()).toEqual([
				`✗ stt: missing model at ${join(t.dir, "missing-model.bin")}`,
			]);
			modelCase.shutdown();
		} finally {
			t.cleanup();
		}
	});

	test("empty capture gives no audio captured and never calls whisper", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureEmpty,
				ORDO_STT_BIN: t.whisperOk,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			ed.handleInput("\x1b");
			expect(h.renderWidget()[0]).toContain("● REC");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✗"), "error state");
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.renderWidget()).toEqual(["✗ stt: no audio captured"]);
			expect(h.editorText()).toBe("");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("failing whisper script surfaces error state", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.capture,
				ORDO_STT_BIN: t.whisperFail,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✗"), "error state");
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.renderWidget()).toEqual(["✗ stt: whisper-cli exited 3: model load failed"]);
			expect(h.editorText()).toBe("");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("shutdown kills capture child", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		let spawned: any;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
			spawn: (...args: any[]) => {
				const child = (realSpawn as any)(...args);
				spawned = child;
				return child;
			},
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			ed.handleInput("\x1b");
			expect(spawned).toBeDefined();
			const pid = spawned.pid;
			h.shutdown();
			await waitFor(() => !alive(pid), "capture child dead", 2000);
			expect(alive(pid)).toBe(false);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("shutdown kills a live transcribe child", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		let whisperChild: any;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.capture,
				ORDO_STT_BIN: t.whisperSlow,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			spawn: (...args: any[]) => {
				const child = (realSpawn as any)(...args);
				if (args[0] === t.whisperSlow) whisperChild = child;
				return child;
			},
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			ed.handleInput("\x1b");
			await waitFor(() => whisperChild?.pid !== undefined, "transcribe child spawned");
			const pid = whisperChild.pid;
			h.shutdown();
			await waitFor(() => !alive(pid), "transcribe child dead", 2000);
			expect(alive(pid)).toBe(false);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("capture buffers 3200-byte windows and keeps full PCM in the WAV", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const seenWav = join(t.dir, "seen.wav");
		const fragmented = t.write(
			"fake-parec-fragmented",
			`#!/usr/bin/env python3
import struct, sys, time, signal
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
data = (
    struct.pack("<1600h", *([16384] * 1600))
    + struct.pack("<1600h", *([8192] * 1600))
    + struct.pack("<1600h", *([-32768] * 1600))
    + struct.pack("<200h", *([1000] * 200))
)
out = sys.stdout.buffer
for i in range(0, len(data), 1000):
    out.write(data[i:i+1000])
    out.flush()
    time.sleep(0.01)
while True:
    time.sleep(0.1)
`,
		);
		const inspector = t.write(
			"fake-whisper-inspect",
			`#!/bin/sh
while [ $# -gt 0 ]; do
  if [ "$1" = "-f" ]; then cp "$2" '${seenWav}'; fi
  shift
done
echo "ok"
`,
		);
		const window = (sample: number, bytes: number) => {
			const b = Buffer.alloc(bytes);
			for (let i = 0; i + 1 < bytes; i += 2) b.writeInt16LE(sample, i);
			return b;
		};
		const expectedPcm = Buffer.concat([
			window(16384, 3200),
			window(8192, 3200),
			window(-32768, 3200),
			window(1000, 400),
		]);
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: fragmented,
				ORDO_STT_BIN: inspector,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length === 3, "three 3200-byte windows");
			expect(h.renderWidget()[1].trim()).toBe("▅▂█");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.editorText()).toBe("ok");
			const seen = readFileSync(seenWav);
			expect(seen.length).toBe(44 + expectedPcm.length);
			expect(seen.toString("ascii", 0, 4)).toBe("RIFF");
			expect(seen.subarray(44).equals(expectedPcm)).toBe(true);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("recording shows live partial in editor before Esc and refines without duplication", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperMarker,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => h.editorText().includes("rough words"), "live partial in editor");
			expect(h.renderWidget()[0]).toContain("● REC");
			expect(h.renderWidget()[2]).toContain("rough words");
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.editorText()).toBe("prefix rough words");
			expect(h.editorText().split("rough words").length - 1).toBe(1);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("single Esc runs final pass and replaces live text with clean words", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperMarker,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => h.editorText().includes("rough words"), "live partial in editor");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.editorText()).toBe("prefix clean final words");
			expect(h.editorText()).not.toContain("rough");
			expect(h.statuses["ordo-stt"]).toBeUndefined();
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("stt indicator renders only in below-editor widget, never setStatus", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			expect(h.renderWidget()[0]).toContain("● REC");
			expect(h.widgetOptions()).toEqual({ placement: "belowEditor" });
			expect(h.widgets.size).toBe(1);
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			clock += 100;
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.statusHistory.filter(([, v]) => v !== undefined)).toEqual([]);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("user typing during recording is not clobbered", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperMarker,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => h.editorText().includes("rough words"), "first live partial");
			h.ctx.ui.setEditorText("my own text");
			await waitFor(() => h.editorText() !== "my own text", "next partial after typing");
			expect(h.editorText().startsWith("my own text")).toBe(true);
			expect(h.editorText()).toBe("my own text rough words");
			expect(h.editorText()).not.toContain("prefix");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("long pending commits at the quietest chunk and leaves a smaller remainder", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureBurst,
				ORDO_STT_BIN: t.whisperChunks,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(
				() => h.editorText() === `prefix w${COMMIT_CHUNKS} w${COMMIT_TAIL_CHUNKS}`,
				"commit then remainder",
			);
			expect(chooseCommitCut(Array(COMMIT_CHUNKS + COMMIT_TAIL_CHUNKS).fill(0.5))).toBe(COMMIT_CHUNKS);
			expect(chooseCommitCut(Array(COMMIT_CHUNKS + COMMIT_TAIL_CHUNKS - 1).fill(0.5))).toBeNull();
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("chooseCommitCut picks the quietest 100ms boundary in the 4-5s window", () => {
		const n = COMMIT_CHUNKS + COMMIT_TAIL_CHUNKS;
		const rms = Array(n).fill(0.5);
		rms[COMMIT_CHUNKS + 5] = 0.01;
		rms[COMMIT_CHUNKS + 7] = 0;
		expect(chooseCommitCut(rms)).toBe(COMMIT_CHUNKS + 7);
		const tie = Array(n).fill(0.5);
		tie[COMMIT_CHUNKS + 3] = 0.1;
		tie[COMMIT_CHUNKS + 6] = 0.1;
		expect(chooseCommitCut(tie)).toBe(COMMIT_CHUNKS + 3);
		expect(chooseCommitCut(Array(n - 1).fill(0.5))).toBeNull();
	});

	test("double-Esc while generating starts recording and forwards neither Esc", async () => {
		const t = makeTempScripts();
		try {
			{
				let clock = 1000;
				const h = makeHarness({
					env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
					now: () => clock,
				});
				const ed = await h.start();
				try {
					ed.handleInput("\x1b");
					expect(ed.superCalls).toEqual([]);
					clock += 200;
					ed.handleInput("\x1b");
					expect(ed.superCalls).toEqual([]);
					expect(h.renderWidget()[0].startsWith("● REC")).toBe(true);
					h.advanceTimers(DOUBLE_MS + 100);
					expect(ed.superCalls).toEqual([]);
					expect(h.renderWidget()[0].startsWith("● REC")).toBe(true);
				} finally {
					h.shutdown();
				}
			}
			{
				let clock = 1000;
				const h = makeHarness({
					env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
					now: () => clock,
				});
				const ed = await h.start();
				try {
					ed.handleInput("\x1b");
					clock += 200;
					ed.handleInput("\x1b");
					await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
					ed.handleInput("\x1b");
					await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
					const before = [...ed.superCalls];
					expect(before).toEqual([]);
					clock += DOUBLE_MS + 1;
					ed.handleInput("\x1b");
					expect(ed.superCalls).toEqual(before);
					clock += 100;
					ed.handleInput("\x1b");
					expect(ed.superCalls).toEqual(before);
					expect(h.renderWidget()[0].startsWith("● REC")).toBe(true);
					h.advanceTimers(DOUBLE_MS + 100);
					expect(ed.superCalls).toEqual(before);
					expect(h.renderWidget()[0].startsWith("● REC")).toBe(true);
				} finally {
					h.shutdown();
				}
			}
			{
				let clock = 1000;
				const h = makeHarness({
					env: {
						PATH: "",
						ORDO_STT_CAPTURE_BIN: t.captureEmpty,
						ORDO_STT_BIN: t.whisperOk,
						ORDO_STT_MODEL: t.model,
					},
					now: () => clock,
				});
				const ed = await h.start();
				try {
					ed.handleInput("\x1b");
					clock += 200;
					ed.handleInput("\x1b");
					ed.handleInput("\x1b");
					await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✗"), "error state");
					const before = [...ed.superCalls];
					expect(before).toEqual([]);
					clock += DOUBLE_MS + 1;
					ed.handleInput("\x1b");
					expect(ed.superCalls).toEqual(before);
					clock += 100;
					ed.handleInput("\x1b");
					expect(ed.superCalls).toEqual(before);
					expect(h.renderWidget()[0].startsWith("● REC")).toBe(true);
				} finally {
					h.shutdown();
				}
			}
		} finally {
			t.cleanup();
		}
	});

	test("single Esc still pauses generation once after the hold window", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual([]);
			h.advanceTimers(DOUBLE_MS - 1);
			expect(ed.superCalls).toEqual([]);
			expect(h.widgets.size).toBe(0);
			h.advanceTimers(1);
			expect(ed.superCalls).toEqual(["\x1b"]);
			h.advanceTimers(DOUBLE_MS * 2);
			expect(ed.superCalls).toEqual(["\x1b"]);
			expect(h.widgets.size).toBe(0);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("non-Esc key while Esc held flushes Esc first then the key, no recording", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			expect(ed.superCalls).toEqual([]);
			ed.handleInput("x");
			expect(ed.superCalls).toEqual(["\x1b", "x"]);
			h.advanceTimers(DOUBLE_MS * 2);
			expect(ed.superCalls).toEqual(["\x1b", "x"]);
			expect(h.widgets.size).toBe(0);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("final pass failure after a partial retains live text and preserves typed suffix", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperFailOnMarker,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => h.editorText().includes("rough words"), "live partial");
			h.ctx.ui.setEditorText(h.editorText() + "!");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.renderWidget()).toEqual(["✓ inserted 11 chars: rough words"]);
			expect(h.editorText()).toBe("prefix rough words!");
			expect(h.editorText().split("rough words").length - 1).toBe(1);
			expect(h.editorText().split("!").length - 1).toBe(1);
			expect(h.statuses["ordo-stt"]).toBeUndefined();
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("final pass failure with no partial or committed text surfaces error state", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperFail, ORDO_STT_MODEL: t.model },
			now: () => clock,
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✗"), "error state");
			expect(h.renderWidget()).toEqual(["✗ stt: whisper-cli exited 3: model load failed"]);
			expect(h.editorText()).toBe("");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("slow final pass is bounded by FINAL_TIMEOUT_MS", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperSlow, ORDO_STT_MODEL: t.model },
			now: () => clock,
		});
		const realSetTimeout = globalThis.setTimeout;
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			// Scale only the final-pass timeout down so the bound is proven without a 15 s wait.
			globalThis.setTimeout = ((fn: (...a: any[]) => void, ms?: number, ...args: any[]) =>
				realSetTimeout(fn, ms === FINAL_TIMEOUT_MS ? 40 : ms, ...args)) as any;
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✗"), "error state");
			globalThis.setTimeout = realSetTimeout;
			expect(h.renderWidget()).toEqual([`✗ stt: whisper-cli timed out after ${FINAL_TIMEOUT_MS} ms`]);
		} finally {
			globalThis.setTimeout = realSetTimeout;
			h.shutdown();
			t.cleanup();
		}
	});

	test("live partial refines across consecutive passes with one copy", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperSized,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => /^prefix part\d+$/.test(h.editorText()), "first partial");
			const first = h.editorText();
			await waitFor(() => h.editorText() !== first && /^prefix part\d+$/.test(h.editorText()), "refined partial");
			const second = h.editorText();
			expect(second.split("part").length - 1).toBe(1);
			expect(h.renderWidget()[2]).toBe(second.slice("prefix ".length));
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("typing after a displayed partial preserves suffix without duplication", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperSized,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => /^prefix part\d+$/.test(h.editorText()), "first partial");
			const shown = h.editorText();
			h.ctx.ui.setEditorText(shown + "!");
			await waitFor(() => h.editorText() !== shown + "!" && /^prefix part\d+!$/.test(h.editorText()), "refined partial with suffix");
			const refined = h.editorText();
			expect(refined.split("part").length - 1).toBe(1);
			expect(refined.split("!").length - 1).toBe(1);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("typing during the final pass preserves suffix without duplication", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperMarkerDelayed,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => h.editorText().includes("rough words"), "live partial");
			ed.handleInput("\x1b");
			h.ctx.ui.setEditorText(h.editorText() + "!");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.editorText()).toBe("prefix clean final words!");
			expect(h.editorText()).not.toContain("rough");
			expect(h.editorText().split("!").length - 1).toBe(1);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("middle edit of base survives next partial and final with one transcript copy", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperSized,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => /^prefix part\d+$/.test(h.editorText()), "first partial");
			const edited = h.editorText().replace("prefix", "preXfix");
			h.ctx.ui.setEditorText(edited);
			await waitFor(
				() => h.editorText() !== edited && /^preXfix part\d+$/.test(h.editorText()),
				"partial after base edit",
			);
			expect(h.editorText().split("part").length - 1).toBe(1);
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(/^preXfix part\d+$/.test(h.editorText())).toBe(true);
			expect(h.editorText().split("part").length - 1).toBe(1);
			expect(h.editorText()).not.toContain("prefix");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("backspacing a typed suffix keeps it deleted across next partial and final", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperSized,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => /^prefix part\d+$/.test(h.editorText()), "first partial");
			const shown = h.editorText();
			h.ctx.ui.setEditorText(shown + "!");
			await waitFor(
				() => h.editorText() !== shown + "!" && /^prefix part\d+!$/.test(h.editorText()),
				"refined partial with suffix",
			);
			const withSuffix = h.editorText();
			const backspaced = withSuffix.slice(0, -1);
			h.ctx.ui.setEditorText(backspaced);
			await waitFor(
				() => h.editorText() !== backspaced && /^prefix part\d+$/.test(h.editorText()),
				"partial after suffix backspace",
			);
			expect(h.editorText()).not.toContain("!");
			expect(h.editorText().split("part").length - 1).toBe(1);
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(/^prefix part\d+$/.test(h.editorText())).toBe(true);
			expect(h.editorText()).not.toContain("!");
			expect(h.editorText().split("part").length - 1).toBe(1);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("editing or backspacing into a displayed partial is replaced without duplication", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperSized,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => /^prefix part\d+$/.test(h.editorText()), "first partial");
			const original = h.editorText();
			const midEdit = original.replace("part", "parX");
			h.ctx.ui.setEditorText(midEdit);
			await waitFor(
				() => h.editorText() !== midEdit && /^prefix part\d+$/.test(h.editorText()),
				"partial after mid-transcript edit",
			);
			expect(h.editorText()).not.toContain("parX");
			expect(h.editorText().split("part").length - 1).toBe(1);
			const cut = h.editorText().slice(0, -1);
			h.ctx.ui.setEditorText(cut);
			await waitFor(
				() => h.editorText() !== cut && /^prefix part\d+$/.test(h.editorText()),
				"partial after transcript backspace",
			);
			expect(h.editorText().split("part").length - 1).toBe(1);
			expect(h.editorText()).not.toContain("parX");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("commit reset retries a remainder regrown to the attempted commit length", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureRegrow,
				ORDO_STT_BIN: t.whisperChunks,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => h.editorText() === `prefix w${COMMIT_CHUNKS}`, "first commit");
			writeFileSync(t.regrowTrigger, "go");
			await waitFor(
				() => h.editorText() === `prefix w${COMMIT_CHUNKS} w${COMMIT_CHUNKS} w${COMMIT_TAIL_CHUNKS}`,
				"regrown commit then remainder",
			);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("combined base edit and suffix edit between ticks keeps both with one transcript copy", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperSized,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => /^prefix part\d+$/.test(h.editorText()), "first partial");
			const combined = h.editorText().replace("prefix", "preXfix") + "!";
			h.ctx.ui.setEditorText(combined);
			await waitFor(
				() => h.editorText() !== combined && /^preXfix part\d+!$/.test(h.editorText()),
				"partial after combined base and suffix edit",
			);
			expect(h.editorText().split("part").length - 1).toBe(1);
			expect(h.editorText().split("!").length - 1).toBe(1);
			expect(h.editorText()).not.toContain("prefix");
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(/^preXfix part\d+!$/.test(h.editorText())).toBe(true);
			expect(h.editorText().split("part").length - 1).toBe(1);
			expect(h.editorText().split("!").length - 1).toBe(1);
			expect(h.editorText()).not.toContain("prefix");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("combined transcript edit and suffix change preserves suffix after tick and final", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperSized,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => /^prefix part\d+$/.test(h.editorText()), "first partial");
			const shown = h.editorText();
			h.ctx.ui.setEditorText(shown + "!");
			await waitFor(
				() => h.editorText() !== shown + "!" && /^prefix part\d+!$/.test(h.editorText()),
				"partial with suffix",
			);
			const combined = h.editorText().replace("part", "parX") + "?";
			h.ctx.ui.setEditorText(combined);
			await waitFor(
				() => h.editorText() !== combined && /^prefix part\d+!\?$/.test(h.editorText()),
				"partial after combined transcript and suffix edit",
			);
			expect(h.editorText()).not.toContain("parX");
			expect(h.editorText().split("part").length - 1).toBe(1);
			expect(h.editorText().endsWith("!?")).toBe(true);
			ed.handleInput("\x1b");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(/^prefix part\d+!\?$/.test(h.editorText())).toBe(true);
			expect(h.editorText()).not.toContain("parX");
			expect(h.editorText().split("part").length - 1).toBe(1);
			expect(h.editorText().endsWith("!?")).toBe(true);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("combined base and suffix edit during the final pass keeps both with one transcript copy", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperMarkerDelayed,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix",
		});
		try {
			const ed = await h.start();
			ed.handleInput("\x1b");
			clock += 200;
			ed.handleInput("\x1b");
			await waitFor(() => h.editorText().includes("rough words"), "live partial");
			ed.handleInput("\x1b");
			h.ctx.ui.setEditorText(h.editorText().replace("prefix", "preXfix") + "!");
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.editorText()).toBe("preXfix clean final words!");
			expect(h.editorText()).not.toContain("rough");
			expect(h.editorText()).not.toContain("prefix");
			expect(h.editorText().split("!").length - 1).toBe(1);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});
});
