import { describe, expect, test } from "bun:test";
import { spawn as realSpawn } from "node:child_process";
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import sttExtension, {
	appendTranscript,
	BAR_ATTACK,
	BAR_COUNT,
	BAR_DECAY,
	FINAL_TIMEOUT_MS,
	isCtrlSpaceKey,
	makeWav,
	PARTIAL_TIMEOUT_MS,
	PARTIAL_TICK_MS,
	pcmRms,
	renderSttWidget,
	resolveSttPaths,
	rmsToBarLevel,
	smoothBarLevels,
	transcribeWav,
	VISUAL_TICK_MS,
} from "../extensions/stt.ts";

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
	let inputHandler: ((data: string) => any) | null = null;
	let listenerCount = 0;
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
			onTerminalInput: (h: (data: string) => any) => {
				inputHandler = h;
				listenerCount++;
				return () => {
					if (inputHandler === h) inputHandler = null;
					listenerCount = Math.max(0, listenerCount - 1);
				};
			},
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
		env: { PATH: "", ORDO_STT_SERVER_BIN: "/nonexistent/whisper-server", ...(opts.env ?? {}) },
		now: opts.now,
		spawn: opts.spawn,
		setTimer,
		clearTimer,
	});
	const start = async () => {
		await handlers.session_start({}, ctx);
	};
	const shutdown = () => handlers.session_shutdown?.({}, ctx);
	const input = (data: string) => (inputHandler ? inputHandler(data) : undefined);
	const listeners = () => listenerCount;
	const renderWidget = () => widgets.get("ordo-stt")?.render?.(80) ?? [];
	return {
		handlers,
		ctx,
		start,
		shutdown,
		input,
		listeners,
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
		whisperMarker,
		whisperSized,
		whisperMarkerDelayed,
		whisperFailOnMarker,
		model,
		cleanup,
	};
}

function makeFakeSttServer(
	t: ReturnType<typeof makeTempScripts>,
	name: string,
	opts: { exitTrigger: string; fail500Trigger: string; bindTrigger?: string; hangTrigger?: string },
): string {
	return t.write(
		name,
		`#!/usr/bin/env python3
import json, os, socket, sys, threading, time
sock_path = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--host" and i + 1 < len(args):
        sock_path = args[i + 1]
if not sock_path:
    sys.exit(2)
EXIT_TRIGGER = ${JSON.stringify(opts.exitTrigger)}
FAIL500_TRIGGER = ${JSON.stringify(opts.fail500Trigger)}
BIND_TRIGGER = ${JSON.stringify(opts.bindTrigger ?? "")}
HANG_TRIGGER = ${JSON.stringify(opts.hangTrigger ?? "")}
if BIND_TRIGGER:
    while not os.path.exists(BIND_TRIGGER):
        time.sleep(0.05)
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
srv.listen(8)
srv.settimeout(0.05)
def handle(conn):
    try:
        conn.settimeout(1.0)
        data = b""
        while b"\\r\\n\\r\\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
        if not data:
            conn.close()
            return
        head, _, rest = data.partition(b"\\r\\n\\r\\n")
        length = 0
        for line in head.split(b"\\r\\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1].strip())
        body = rest
        while len(body) < length:
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk
        if HANG_TRIGGER and os.path.exists(HANG_TRIGGER):
            try:
                open(HANG_TRIGGER + ".hit", "w").close()
            except Exception:
                pass
            while not os.path.exists(EXIT_TRIGGER):
                time.sleep(0.05)
            os._exit(1)
        if os.path.exists(FAIL500_TRIGGER):
            try:
                os.remove(FAIL500_TRIGGER)
            except Exception:
                pass
            payload = b"boom"
            conn.sendall(b"HTTP/1.1 500 Internal Server Error\\r\\nContent-Type: text/plain\\r\\nContent-Length: " + str(len(payload)).encode() + b"\\r\\nConnection: close\\r\\n\\r\\n" + payload)
        else:
            payload = json.dumps({"text": "server words\\n"}).encode()
            conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\nContent-Length: " + str(len(payload)).encode() + b"\\r\\nConnection: close\\r\\n\\r\\n" + payload)
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
while True:
    if os.path.exists(EXIT_TRIGGER):
        os._exit(1)
    try:
        conn, _ = srv.accept()
    except socket.timeout:
        continue
    threading.Thread(target=handle, args=(conn,), daemon=True).start()
`,
	);
}

describe("ctrl+space key detection", () => {
	test("accepts legacy, Kitty CSI-u, and modifyOtherKeys forms", () => {
		expect(isCtrlSpaceKey("\x00")).toBe(true);
		expect(isCtrlSpaceKey("\x1b[32;5u")).toBe(true);
		expect(isCtrlSpaceKey("\x1b[32;5:1u")).toBe(true);
		expect(isCtrlSpaceKey("\x1b[32:32;5u")).toBe(true);
		expect(isCtrlSpaceKey("\x1b[32:32:32;5:1u")).toBe(true);
		expect(isCtrlSpaceKey("\x1b[27;5;32~")).toBe(true);
	});

	test("rejects Esc, plain space, and other modifiers", () => {
		expect(isCtrlSpaceKey("\x1b")).toBe(false);
		expect(isCtrlSpaceKey(" ")).toBe(false);
		expect(isCtrlSpaceKey("\x1b[32;2u")).toBe(false);
		expect(isCtrlSpaceKey("\x1b[32;6u")).toBe(false);
	});

	test("rejects Kitty repeat and release events", () => {
		expect(isCtrlSpaceKey("\x1b[32;5:2u")).toBe(false);
		expect(isCtrlSpaceKey("\x1b[32;5:3u")).toBe(false);
	});

	test("rejects malformed Kitty ctrl+space forms", () => {
		expect(isCtrlSpaceKey("\x1b[32:;5u")).toBe(false);
	});
});

describe("visualizer helpers", () => {
	test("rmsToBarLevel maps silence to 0, speech mid-range, full scale to 1, monotonic", () => {
		expect(rmsToBarLevel(0)).toBe(0);
		expect(rmsToBarLevel(0.02)).toBeGreaterThan(0.4);
		expect(rmsToBarLevel(0.12)).toBeGreaterThan(0.7);
		expect(rmsToBarLevel(1)).toBe(1);
		expect(rmsToBarLevel(0.05)).toBeGreaterThan(rmsToBarLevel(0.01));
		expect(rmsToBarLevel(0.5)).toBeGreaterThan(rmsToBarLevel(0.2));
		expect(rmsToBarLevel(2)).toBe(1);
	});

	test("smoothBarLevels attacks toward target, decays toward 0, deterministic, BAR_COUNT length", () => {
		expect(VISUAL_TICK_MS).toBe(50);
		expect(BAR_ATTACK).toBe(0.6);
		expect(BAR_DECAY).toBe(0.22);
		const up = smoothBarLevels(Array(BAR_COUNT).fill(0), [1]);
		expect(up.length).toBe(BAR_COUNT);
		expect(up[0]).toBeCloseTo(0.6, 5);
		expect(up[1]).toBe(0);
		const down = smoothBarLevels([1], []);
		expect(down.length).toBe(BAR_COUNT);
		expect(down[0]).toBeCloseTo(0.78, 5);
		expect(smoothBarLevels(up, [1])).toEqual(smoothBarLevels(up, [1]));
		expect(smoothBarLevels(up, [1])[0]).toBeGreaterThan(up[0]);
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

	test("partial cadence is warm-server speed", async () => {
		const t = makeTempScripts();
		const sock = join(t.dir, "cadence.sock");
		const delayMs = 1500;
		const cliMarker = join(t.dir, "slow-cli.spawned");
		const slowCli = t.write("fake-slow-cli", `#!/bin/sh\nprintf x > ${JSON.stringify(cliMarker)}\nexec sleep 10\n`);
		const requestTimes: number[] = [];
		const sockets = new Set<any>();
		const server = createServer((req, res) => {
			sockets.add(req.socket);
			req.socket.on("close", () => sockets.delete(req.socket));
			req.resume();
			req.on("end", () => {
				const index = requestTimes.length;
				requestTimes.push(Date.now());
				if (index === 0) {
					setTimeout(() => {
						res.writeHead(200, { "Content-Type": "application/json" });
						res.end(JSON.stringify({ text: "warm words\n" }));
					}, delayMs);
				}
			});
		});
		await new Promise<void>((r) => server.listen(sock, r));
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: slowCli,
				ORDO_STT_MODEL: t.model,
				ORDO_STT_SERVER_SOCKET: sock,
			},
			now: () => 1000,
			text: "prefix",
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => requestTimes.length >= 1, "first delayed server request", 5000);
			await waitFor(() => h.editorText().includes("warm words"), "delayed server partial within budget", 8000);
			const elapsed = Date.now() - requestTimes[0];
			expect(elapsed).toBeGreaterThanOrEqual(delayMs - 100);
			expect(elapsed).toBeLessThan(PARTIAL_TIMEOUT_MS);
			expect(h.editorText()).toBe("prefix warm words");
			await waitFor(() => requestTimes.length >= 2, "second partial request", 4000);
			await waitFor(() => requestTimes.length >= 3, "third partial after timeout", 9000);
			const timeoutGap = requestTimes[2] - requestTimes[1];
			expect(timeoutGap).toBeGreaterThanOrEqual(PARTIAL_TIMEOUT_MS - 500);
			expect(timeoutGap).toBeLessThan(PARTIAL_TIMEOUT_MS + 3000);
			expect(existsSync(cliMarker)).toBe(false);
			expect(h.editorText()).toBe("prefix warm words");
			expect(h.renderWidget()[0]).toContain("● REC");
		} finally {
			h.shutdown();
			for (const s of sockets) {
				try {
					s.destroy();
				} catch {}
			}
			await new Promise<void>((r) => server.close(() => r()));
			t.cleanup();
		}
	}, 30000);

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
		expect(over.bin).toBe("/x/bin");
		expect(over.model).toBe("/x/model.bin");
		expect(over.capture).toBe("/x/cap");
	});

	test("resolveSttPaths resolves whisper-server", () => {
		const defaults = resolveSttPaths({});
		expect(defaults.serverBin.endsWith("/.local/share/ordo-stt/bin/whisper-server")).toBe(true);
		expect(defaults.serverSocket).toBe("");
		const over = resolveSttPaths({
			ORDO_STT_SERVER_BIN: "/x/whisper-server",
			ORDO_STT_SERVER_SOCKET: "/x/stt.sock",
		});
		expect(over.serverBin).toBe("/x/whisper-server");
		expect(over.serverSocket).toBe("/x/stt.sock");
	});
});

describe("widget render", () => {
	test("recording header and 24 bar glyphs", () => {
		const rec = renderSttWidget({ mode: "recording", levels: [0, 0.25, 0.5, 0.75, 1], seconds: 3 });
		expect(rec[0]).toBe("● REC 0:03  ctrl+space stop · Esc cancel");
		expect(rec[1].length).toBe(24);
		expect(rec[1]).toContain(" ▂▅▇█");
		expect(rec[1].trim()).toBe("▂▅▇█");
		expect(renderSttWidget({ mode: "recording", levels: [], seconds: 65 })[0]).toBe(
			"● REC 1:05  ctrl+space stop · Esc cancel",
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
	test("non-tui session ignores registration and registers no input listener", async () => {
		const h = makeHarness({ mode: "rpc" });
		await h.start();
		expect(h.listeners()).toBe(0);
		expect(h.input("\x00")).toBeUndefined();
		expect(h.statuses["ordo-stt"]).toBeUndefined();
		expect(h.widgets.size).toBe(0);
	});

	test("tui session registers one global input listener; unrelated keys pass through; shutdown unsubscribes", async () => {
		const t = makeTempScripts();
		try {
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			});
			await h.start();
			expect(h.listeners()).toBe(1);
			expect(h.input("x")).toBeUndefined();
			expect(h.input("\x1b[27;3u")).toBeUndefined();
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.widgets.size).toBe(0);
			h.shutdown();
			expect(h.listeners()).toBe(0);
			expect(h.input("\x00")).toBeUndefined();
		} finally {
			t.cleanup();
		}
	});

	test("ctrl+space starts recording with no editor focused, shows REC widget, ctrl+space stops and inserts transcript", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
			text: "prefix",
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			expect(h.statuses["ordo-stt"]).toBeUndefined();
			expect(h.widgetOptions()).toEqual({ placement: "belowEditor" });
			expect(h.renderWidget()[0]).toContain("● REC 0:00  ctrl+space stop · Esc cancel");
			expect(h.tui.renders).toBeGreaterThan(0);
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			clock += 1000;
			expect(h.input("\x00")).toEqual({ consume: true });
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

	test("Kitty ctrl+space starts recording, Kitty ctrl+space stops and inserts transcript", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
			text: "prefix",
		});
		try {
			await h.start();
			expect(h.input("\x1b[32;5u")).toEqual({ consume: true });
			expect(h.widgetOptions()).toEqual({ placement: "belowEditor" });
			expect(h.renderWidget()[0]).toContain("● REC 0:00  ctrl+space stop · Esc cancel");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			clock += 1000;
			expect(h.input("\x1b[32;5:1u")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.renderWidget()).toEqual(["✓ inserted 11 chars: hello world"]);
			expect(h.editorText()).toBe("prefix hello world");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("Kitty ctrl+space release does not stop recording; later press+release stops and inserts", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
			text: "prefix",
		});
		try {
			await h.start();
			expect(h.input("\x1b[32;5:3u")).toEqual({ consume: true });
			expect(h.widgets.size).toBe(0);
			expect(h.editorText()).toBe("prefix");
			expect(h.input("\x1b[32;5u")).toEqual({ consume: true });
			expect(h.renderWidget()[0]).toContain("● REC 0:00  ctrl+space stop · Esc cancel");
			expect(h.input("\x1b[32;5:3u")).toEqual({ consume: true });
			expect(h.renderWidget()[0]).toContain("● REC 0:00  ctrl+space stop · Esc cancel");
			expect(h.editorText()).toBe("prefix");
			expect(h.input("\x1b[32;5:2u")).toEqual({ consume: true });
			expect(h.renderWidget()[0]).toContain("● REC 0:00  ctrl+space stop · Esc cancel");
			expect(h.editorText()).toBe("prefix");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			clock += 1000;
			expect(h.input("\x1b[32;5u")).toEqual({ consume: true });
			expect(h.input("\x1b[32;5:3u")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.renderWidget()).toEqual(["✓ inserted 11 chars: hello world"]);
			expect(h.editorText()).toBe("prefix hello world");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("modifyOtherKeys ctrl+space starts and stops recording", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
		});
		try {
			await h.start();
			expect(h.input("\x1b[27;5;32~")).toEqual({ consume: true });
			expect(h.renderWidget()[0]).toContain("● REC");
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			expect(h.input("\x1b[27;5;32~")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.editorText()).toBe("hello world");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("double-Esc no longer starts recording; both unconsumed and no widget", async () => {
		const t = makeTempScripts();
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => 1000,
		});
		try {
			await h.start();
			expect(h.input("\x1b")).toBeUndefined();
			expect(h.input("\x1b")).toBeUndefined();
			expect(h.input("\x1b[27u")).toBeUndefined();
			expect(h.input("\x1b[27u")).toBeUndefined();
			expect(h.widgets.size).toBe(0);
			expect(h.renderWidget()).toEqual([]);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("Esc while recording cancels: consumed, widget gone, restores base+suffix, no whisper", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		let whisperSpawns = 0;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperMarker,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			text: "prefix ",
			spawn: (...args: any[]) => {
				if (args[0] === t.whisperMarker) whisperSpawns++;
				return (realSpawn as any)(...args);
			},
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText().includes("rough words"), "live partial");
			expect(whisperSpawns).toBeGreaterThan(0);
			h.ctx.ui.setEditorText(h.editorText() + "!");
			expect(h.editorText()).toBe("prefix rough words!");
			const spawnsBeforeCancel = whisperSpawns;
			expect(h.input("\x1b")).toEqual({ consume: true });
			expect(h.editorText()).toBe("prefix !");
			expect(h.widgets.size).toBe(0);
			expect(h.renderWidget()).toEqual([]);
			await sleep(100);
			expect(h.editorText()).toBe("prefix !");
			expect(whisperSpawns).toBe(spawnsBeforeCancel);
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("Esc is not consumed in idle, result, error, or transcribing modes", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		try {
			const idle = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
				now: () => clock,
			});
			await idle.start();
			expect(idle.input("\x1b")).toBeUndefined();
			expect(idle.input("\x1b[27u")).toBeUndefined();
			expect(idle.widgets.size).toBe(0);
			idle.shutdown();

			const h = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: t.capture,
					ORDO_STT_BIN: t.whisperDelayed,
					ORDO_STT_MODEL: t.model,
				},
				now: () => clock,
			});
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			expect(h.input("\x00")).toEqual({ consume: true });
			expect(h.renderWidget()).toEqual(["… transcribing"]);
			expect(h.input("\x1b")).toBeUndefined();
			expect(h.input("\x1b[27u")).toBeUndefined();
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.input("\x1b")).toBeUndefined();
			expect(h.input("\x1b[27u")).toBeUndefined();
			h.shutdown();

			const err = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: join(t.dir, "missing-parec"),
					ORDO_STT_BIN: t.whisperOk,
					ORDO_STT_MODEL: t.model,
				},
				now: () => clock,
			});
			await err.start();
			expect(err.input("\x00")).toEqual({ consume: true });
			expect(err.renderWidget()[0]).toContain("✗ stt:");
			expect(err.input("\x1b")).toBeUndefined();
			err.shutdown();
		} finally {
			t.cleanup();
		}
	});

	test("ctrl+space while transcribing is consumed and ignored", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		let captureSpawns = 0;
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.capture,
				ORDO_STT_BIN: t.whisperDelayed,
				ORDO_STT_MODEL: t.model,
			},
			now: () => clock,
			spawn: (...args: any[]) => {
				if (args[0] === t.capture) captureSpawns++;
				return (realSpawn as any)(...args);
			},
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			expect(h.input("\x00")).toEqual({ consume: true });
			expect(h.renderWidget()).toEqual(["… transcribing"]);
			const before = captureSpawns;
			expect(h.input("\x00")).toEqual({ consume: true });
			expect(captureSpawns).toBe(before);
			expect(h.renderWidget()).toEqual(["… transcribing"]);
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.editorText()).toBe("delayed words");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("ctrl+space starts a new recording from result and error states", async () => {
		const t = makeTempScripts();
		let clock = 1000;
		const h = makeHarness({
			env: { PATH: "", ORDO_STT_CAPTURE_BIN: t.capture, ORDO_STT_BIN: t.whisperOk, ORDO_STT_MODEL: t.model },
			now: () => clock,
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.input("\x00")).toEqual({ consume: true });
			expect(h.renderWidget()[0]).toContain("● REC");
			expect(h.input("\x1b")).toEqual({ consume: true });
			expect(h.renderWidget()).toEqual([]);

			const err = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: join(t.dir, "missing-parec"),
					ORDO_STT_BIN: t.whisperOk,
					ORDO_STT_MODEL: t.model,
				},
				now: () => clock,
			});
			await err.start();
			expect(err.input("\x00")).toEqual({ consume: true });
			expect(err.renderWidget()[0]).toContain("✗ stt:");
			expect(err.input("\x00")).toEqual({ consume: true });
			expect(err.renderWidget()[0]).toContain("✗ stt:");
			err.shutdown();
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
			await captureCase.start();
			expect(captureCase.input("\x00")).toEqual({ consume: true });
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
			await binCase.start();
			expect(binCase.input("\x00")).toEqual({ consume: true });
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
			await modelCase.start();
			expect(modelCase.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			expect(h.renderWidget()[0]).toContain("● REC");
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => {
				const bars = (h.renderWidget()[1] ?? "").trim();
				return bars.length === 3 && new Set(bars).size > 1;
			}, "three non-flat 3200-byte window bars");
			expect(h.input("\x00")).toEqual({ consume: true });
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

	test("recording shows live partial in editor before stop and refines without duplication", async () => {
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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

	test("ctrl+space stop runs final pass and replaces live text with clean words", async () => {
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText().includes("rough words"), "live partial in editor");
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			expect(h.renderWidget()[0]).toContain("● REC");
			expect(h.widgetOptions()).toEqual({ placement: "belowEditor" });
			expect(h.widgets.size).toBe(1);
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			clock += 100;
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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

	test("server-backed partial updates editor", async () => {
		const t = makeTempScripts();
		const sock = join(t.dir, "server.sock");
		let requests = 0;
		const server = createServer((req, res) => {
			req.resume();
			req.on("end", () => {
				requests++;
				res.writeHead(200, { "Content-Type": "application/json" });
				res.end(JSON.stringify({ text: "server words\n" }));
			});
		});
		await new Promise<void>((r) => server.listen(sock, r));
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: join(t.dir, "missing-whisper"),
				ORDO_STT_MODEL: t.model,
				ORDO_STT_SERVER_SOCKET: sock,
			},
			now: () => 1000,
			text: "prefix",
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText().includes("server words"), "server partial in editor");
			expect(h.editorText()).toBe("prefix server words");
			expect(h.renderWidget()[0]).toContain("● REC");
			expect(requests).toBeGreaterThan(0);
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(h.editorText()).toBe("prefix server words");
			expect(h.statuses["ordo-stt"]).toBeUndefined();
		} finally {
			h.shutdown();
			await new Promise<void>((r) => server.close(() => r()));
			t.cleanup();
		}
	});

	test("server 500 or unavailable falls back to cli live text", async () => {
		const t = makeTempScripts();
		const failSock = join(t.dir, "fail.sock");
		const failServer = createServer((req, res) => {
			req.resume();
			req.on("end", () => {
				res.writeHead(500);
				res.end("boom");
			});
		});
		await new Promise<void>((r) => failServer.listen(failSock, r));
		try {
			for (const sock of [failSock, join(t.dir, "missing.sock")]) {
				rmSync(join(t.dir, "stream.marker"), { force: true });
				const h = makeHarness({
					env: {
						PATH: "",
						ORDO_STT_CAPTURE_BIN: t.captureStream,
						ORDO_STT_BIN: t.whisperMarker,
						ORDO_STT_MODEL: t.model,
						ORDO_STT_SERVER_SOCKET: sock,
					},
					now: () => 1000,
					text: "prefix",
				});
				try {
					await h.start();
					expect(h.input("\x00")).toEqual({ consume: true });
					await waitFor(() => h.editorText().includes("rough words"), "cli fallback partial");
					expect(h.editorText()).toBe("prefix rough words");
					expect(h.renderWidget()[0]).toContain("● REC");
					expect(h.input("\x00")).toEqual({ consume: true });
					await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "cli fallback result");
					expect(h.editorText()).toBe("prefix clean final words");
					expect(h.statuses["ordo-stt"]).toBeUndefined();
				} finally {
					h.shutdown();
				}
			}
		} finally {
			await new Promise<void>((r) => failServer.close(() => r()));
			t.cleanup();
		}
	});

	test("partial server requests cap audio_ctx while final keeps full context", async () => {
		const t = makeTempScripts();
		const sock = join(t.dir, "ctx.sock");
		const bodies: string[] = [];
		const server = createServer((req, res) => {
			const chunks: Buffer[] = [];
			req.on("data", (c: Buffer) => chunks.push(c));
			req.on("end", () => {
				bodies.push(Buffer.concat(chunks).toString("latin1"));
				res.writeHead(200, { "Content-Type": "application/json" });
				res.end(JSON.stringify({ text: "server words\n" }));
			});
		});
		await new Promise<void>((r) => server.listen(sock, r));
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: join(t.dir, "missing-whisper"),
				ORDO_STT_MODEL: t.model,
				ORDO_STT_SERVER_SOCKET: sock,
			},
			now: () => 1000,
			text: "prefix",
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => bodies.length >= 1, "partial server request");
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			expect(bodies.length).toBeGreaterThanOrEqual(2);
			for (const body of bodies.slice(0, -1)) {
				expect(body).toContain('name="audio_ctx"');
				expect(body).toMatch(/name="audio_ctx"\r\n\r\n512\r\n/);
			}
			expect(bodies[bodies.length - 1]).not.toContain('name="audio_ctx"');
		} finally {
			h.shutdown();
			await new Promise<void>((r) => server.close(() => r()));
			t.cleanup();
		}
	});

	test("cli partial pass caps audio_ctx while final cli pass keeps full context", async () => {
		const t = makeTempScripts();
		const logPath = join(t.dir, "argv.log");
		const logger = t.write(
			"fake-whisper-log",
			`#!/bin/sh\nprintf '%s\\n' "$*" >> ${JSON.stringify(logPath)}\necho "cli words"\n`,
		);
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: logger,
				ORDO_STT_MODEL: t.model,
			},
			now: () => 1000,
			text: "prefix",
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText().includes("cli words"), "cli partial in editor");
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result state");
			const invocations = readFileSync(logPath, "utf8").trim().split("\n").filter(Boolean);
			expect(invocations.length).toBeGreaterThanOrEqual(2);
			for (const line of invocations.slice(0, -1)) expect(line).toContain("-ac 512");
			expect(invocations[invocations.length - 1]).not.toContain("-ac");
		} finally {
			h.shutdown();
			t.cleanup();
		}
	});

	test("server no speech response does not disable server", async () => {
		const t = makeTempScripts();
		const sock = join(t.dir, "empty-speech.sock");
		let requests = 0;
		let cliSpawns = 0;
		const server = createServer((req, res) => {
			req.resume();
			req.on("end", () => {
				requests++;
				res.writeHead(200, { "Content-Type": "application/json" });
				res.end(JSON.stringify({ text: requests <= 3 ? "" : "server alive\n" }));
			});
		});
		await new Promise<void>((r) => server.listen(sock, r));
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: t.captureStream,
				ORDO_STT_BIN: t.whisperMarker,
				ORDO_STT_MODEL: t.model,
				ORDO_STT_SERVER_SOCKET: sock,
			},
			now: () => 1000,
			text: "prefix",
			spawn: (...args: any[]) => {
				if (args[0] === t.whisperMarker) cliSpawns++;
				return (realSpawn as any)(...args);
			},
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText().includes("server alive"), "server alive after empty 200s", 8000);
			expect(requests).toBeGreaterThanOrEqual(4);
			expect(cliSpawns).toBe(0);
			expect(h.editorText()).toBe("prefix server alive");
			expect(h.renderWidget()[0]).toContain("● REC");
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "no-speech result state");
			expect(h.editorText()).toBe("prefix server alive");
			expect(h.statuses["ordo-stt"]).toBeUndefined();
		} finally {
			h.shutdown();
			await new Promise<void>((r) => server.close(() => r()));
			t.cleanup();
		}
	}, 15000);

	test("starts recording cold: cli partial while server starts", async () => {
		const t = makeTempScripts();
		const bindTrigger = join(t.dir, "bind.trigger");
		const exitTrigger = join(t.dir, "exit.trigger");
		const failTrigger = join(t.dir, "fail.trigger");
		const server = makeFakeSttServer(t, "fake-server-cold", {
			bindTrigger,
			exitTrigger,
			fail500Trigger: failTrigger,
		});
		let spawned = 0;
		let child: any;
		let shutdown: (() => void) | undefined;
		try {
			const h = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: t.captureStream,
					ORDO_STT_BIN: t.whisperMarker,
					ORDO_STT_MODEL: t.model,
					ORDO_STT_SERVER_BIN: server,
				},
				now: () => 1000,
				text: "prefix",
				spawn: (...args: any[]) => {
					if (args[0] === server) spawned++;
					const c = (realSpawn as any)(...args);
					if (args[0] === server) child = c;
					return c;
				},
			});
			shutdown = () => h.shutdown();
			await h.start();
			expect(spawned).toBe(0);
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => spawned === 1, "cold server spawned");
			await waitFor(() => h.editorText().includes("rough words"), "cli partial during delayed start", 5000);
			expect(h.editorText()).toBe("prefix rough words");
			writeFileSync(bindTrigger, "bind");
			await waitFor(() => h.editorText().includes("server words"), "server partial after readiness", 5000);
			expect(h.editorText()).toBe("prefix server words");
		} finally {
			try {
				shutdown?.();
			} catch {}
			if (typeof child?.pid === "number") {
				try {
					await waitFor(() => !alive(child.pid), "cold server child dead", 2000);
				} catch {}
			}
			t.cleanup();
		}
	}, 20000);

	test("server lifecycle spawns lazily, falls back, stops on failure and cleans up", async () => {
		const t = makeTempScripts();
		let shutdownA: (() => void) | undefined;
		let shutdownB: (() => void) | undefined;
		let childA: any;
		let childB: any;
		const spawnedPids = new Set<number>();
		try {
			const bindA = join(t.dir, "bindA.trigger");
			const exitA = join(t.dir, "exitA.trigger");
			const failA = join(t.dir, "failA.trigger");
			const hangA = join(t.dir, "hangA.trigger");
			const serverA = makeFakeSttServer(t, "fake-server-a", {
				bindTrigger: bindA,
				exitTrigger: exitA,
				fail500Trigger: failA,
				hangTrigger: hangA,
			});
			let spawnsA = 0;
			let sockA = "";
			const hA = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: t.captureStream,
					ORDO_STT_BIN: t.whisperMarker,
					ORDO_STT_MODEL: t.model,
					ORDO_STT_SERVER_BIN: serverA,
				},
				now: () => 1000,
				text: "prefix",
				spawn: (...args: any[]) => {
					if (args[0] === serverA) {
						spawnsA++;
						const argv: string[] = args[1];
						sockA = argv[argv.indexOf("--host") + 1];
					}
					const child = (realSpawn as any)(...args);
					if (args[0] === serverA) childA = child;
					if ((args[0] === serverA || args[0] === t.captureStream) && typeof child.pid === "number") {
						spawnedPids.add(child.pid);
					}
					return child;
				},
			});
			shutdownA = () => hA.shutdown();
			await hA.start();
			expect(spawnsA).toBe(0);
			expect(hA.input("\x00")).toEqual({ consume: true });
			await waitFor(() => spawnsA === 1, "lazy server spawn on first recording");
			await waitFor(() => (hA.renderWidget()[1] ?? "").trim().length > 0, "capture levels before stop");
			expect(hA.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (hA.renderWidget()[0] ?? "").startsWith("✓ inserted"), "cli final while server starts", 4000);
			expect(hA.editorText()).toBe("prefix clean final words");
			rmSync(join(t.dir, "stream.marker"), { force: true });
			hA.ctx.ui.setEditorText("prefix");
			writeFileSync(bindA, "bind");
			await waitFor(() => existsSync(sockA), "server socket bound inside private dir", 4000);
			expect(hA.input("\x00")).toEqual({ consume: true });
			await waitFor(() => hA.editorText().includes("server words"), "server partial after readiness", 5000);
			expect(hA.editorText()).toBe("prefix server words");
			expect(spawnsA).toBe(1);
			const dirA = dirname(sockA);
			expect(existsSync(dirA)).toBe(true);
			expect(statSync(dirA).mode & 0o777).toBe(0o700);
			writeFileSync(hangA, "hang");
			await waitFor(() => existsSync(hangA + ".hit"), "server hung mid-response", 4000);
			const exitAt = Date.now();
			writeFileSync(exitA, "exit");
			await waitFor(() => !alive(childA.pid), "server child exited mid-response", 3000);
			await waitFor(() => !existsSync(dirA), "private socket dir removed after exit", 3000);
			await waitFor(() => hA.editorText().includes("rough words"), "cli fallback after mid-response exit", 3000);
			expect(hA.editorText()).toBe("prefix rough words");
			expect(Date.now() - exitAt).toBeLessThan(2500);
			expect(hA.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (hA.renderWidget()[0] ?? "").startsWith("✓ inserted"), "cli result after exit", 4000);
			expect(hA.editorText()).toBe("prefix clean final words");
			hA.shutdown();

			const exitB = join(t.dir, "exitB.trigger");
			const failB = join(t.dir, "failB.trigger");
			const hangB = join(t.dir, "hangB.trigger");
			const serverB = makeFakeSttServer(t, "fake-server-b", {
				exitTrigger: exitB,
				fail500Trigger: failB,
				hangTrigger: hangB,
			});
			let spawnsB = 0;
			let sockB = "";
			const hB = makeHarness({
				env: {
					PATH: "",
					ORDO_STT_CAPTURE_BIN: t.captureStream,
					ORDO_STT_BIN: t.whisperMarker,
					ORDO_STT_MODEL: t.model,
					ORDO_STT_SERVER_BIN: serverB,
				},
				now: () => 1000,
				text: "prefix",
				spawn: (...args: any[]) => {
					if (args[0] === serverB) {
						spawnsB++;
						const argv: string[] = args[1];
						sockB = argv[argv.indexOf("--host") + 1];
					}
					const child = (realSpawn as any)(...args);
					if (args[0] === serverB) childB = child;
					if ((args[0] === serverB || args[0] === t.captureStream) && typeof child.pid === "number") {
						spawnedPids.add(child.pid);
					}
					return child;
				},
			});
			shutdownB = () => hB.shutdown();
			rmSync(join(t.dir, "stream.marker"), { force: true });
			await hB.start();
			expect(spawnsB).toBe(0);
			expect(hB.input("\x00")).toEqual({ consume: true });
			await waitFor(() => hB.editorText().includes("server words"), "first managed server partial", 5000);
			expect(spawnsB).toBe(1);
			const dirB = dirname(sockB);
			expect(existsSync(dirB)).toBe(true);
			expect(statSync(dirB).mode & 0o777).toBe(0o700);
			writeFileSync(hangB, "hang");
			await waitFor(() => existsSync(hangB + ".hit"), "server hung request for timeout", 4000);
			rmSync(hangB, { force: true });
			writeFileSync(failB, "fail");
			await waitFor(() => !alive(childB.pid), "server child killed after timeout and 500 failures", 12000);
			await waitFor(() => !existsSync(dirB), "private dir removed after timeout and 500 failures", 3000);
			await waitFor(() => hB.editorText().includes("rough words"), "cli fallback after timeout and 500 failures", 5000);
			expect(hB.editorText()).toBe("prefix rough words");
			expect(hB.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (hB.renderWidget()[0] ?? "").startsWith("✓ inserted"), "result after max failures", 4000);
			expect(hB.editorText()).toBe("prefix clean final words");
			rmSync(failB, { force: true });
			rmSync(join(t.dir, "stream.marker"), { force: true });
			hB.ctx.ui.setEditorText("prefix");
			expect(hB.input("\x00")).toEqual({ consume: true });
			await waitFor(() => spawnsB === 2, "server retried on a later recording", 5000);
			await waitFor(() => hB.editorText().includes("server words"), "server partial after retry", 5000);
			const dirB2 = dirname(sockB);
			expect(dirB2).not.toBe(dirB);
			expect(existsSync(dirB2)).toBe(true);
			expect(statSync(dirB2).mode & 0o777).toBe(0o700);
			const pidB2 = childB.pid;
			hB.shutdown();
			await waitFor(() => !alive(pidB2), "shutdown kills live server child", 3000);
			await waitFor(() => !existsSync(dirB2), "shutdown removes private socket dir", 3000);
		} finally {
			try {
				shutdownA?.();
			} catch {}
			try {
				shutdownB?.();
			} catch {}
			try {
				await waitFor(() => [...spawnedPids].every((pid) => !alive(pid)), "cleanup children dead", 3000);
			} catch {}
			t.cleanup();
		}
	}, 25000);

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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText().includes("rough words"), "live partial");
			h.ctx.ui.setEditorText(h.editorText() + "!");
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => (h.renderWidget()[1] ?? "").trim().length > 0, "capture levels");
			// Scale only the final-pass timeout down so the bound is proven without a 15 s wait.
			globalThis.setTimeout = ((fn: (...a: any[]) => void, ms?: number, ...args: any[]) =>
				realSetTimeout(fn, ms === FINAL_TIMEOUT_MS ? 40 : ms, ...args)) as any;
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText().includes("rough words"), "live partial");
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => /^prefix part\d+$/.test(h.editorText()), "first partial");
			const edited = h.editorText().replace("prefix", "preXfix");
			h.ctx.ui.setEditorText(edited);
			await waitFor(
				() => h.editorText() !== edited && /^preXfix part\d+$/.test(h.editorText()),
				"partial after base edit",
			);
			expect(h.editorText().split("part").length - 1).toBe(1);
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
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
			expect(h.input("\x00")).toEqual({ consume: true });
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
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText().includes("rough words"), "live partial");
			expect(h.input("\x00")).toEqual({ consume: true });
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

function writeProbeWhisper(
	t: ReturnType<typeof makeTempScripts>,
	name: string,
	logPath: string,
	decide: string,
) {
	return t.write(
		name,
		`#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
ctx = "-ac" in args
wav = args[args.index("-f") + 1]
chunks = (os.path.getsize(wav) - 44) // 3200
with open(${JSON.stringify(logPath)}, "a") as f:
    f.write(json.dumps({"ctx": ctx, "chunks": chunks}) + "\\n")
${decide}
`,
	);
}

function writePatternCapture(
	t: ReturnType<typeof makeTempScripts>,
	name: string,
	before: Array<["speech" | "quiet" | "silence", number]>,
	after?: { trigger: string; parts: Array<["speech" | "quiet" | "silence", number]> },
	markers?: { before?: string; after?: string },
) {
	const lines = [
		"#!/usr/bin/env python3",
		"import os, struct, sys, time, signal",
		"signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))",
		'speech = struct.pack("<1600h", *([2000] * 1600))',
		'quiet = struct.pack("<1600h", *([400] * 1600))',
		'silence = b"\\x00" * 3200',
		"out = sys.stdout.buffer",
		"def emit(kind, n):",
		"    for _ in range(n):",
		"        out.write(speech if kind == 'speech' else quiet if kind == 'quiet' else silence)",
		"        out.flush()",
	];
	for (const [kind, n] of before) lines.push(`emit(${JSON.stringify(kind)}, ${n})`);
	if (markers?.before) lines.push(`open(${JSON.stringify(markers.before)}, "w").close()`);
	if (after) {
		lines.push(`TRIGGER = ${JSON.stringify(after.trigger)}`);
		lines.push("while not os.path.exists(TRIGGER): time.sleep(0.05)");
		for (const [kind, n] of after.parts) lines.push(`emit(${JSON.stringify(kind)}, ${n})`);
		if (markers?.after) lines.push(`open(${JSON.stringify(markers.after)}, "w").close()`);
	}
	lines.push("while True: time.sleep(0.1)");
	return t.write(name, lines.join("\n") + "\n");
}

const readProbeLog = (logPath: string): Array<{ ctx: boolean; chunks: number }> =>
	existsSync(logPath)
		? readFileSync(logPath, "utf8")
				.trim()
				.split("\n")
				.filter(Boolean)
				.map((line) => JSON.parse(line))
		: [];

function stubIntervals() {
	const originalSetInterval = globalThis.setInterval;
	const originalClearInterval = globalThis.clearInterval;
	let partial: (() => void) | null = null;
	let nextId = 1;
	globalThis.setInterval = ((fn: (...args: any[]) => void, ms?: number, ...args: any[]) => {
		if (ms === PARTIAL_TICK_MS) partial = () => fn(...args);
		return nextId++ as any;
	}) as typeof setInterval;
	globalThis.clearInterval = (() => {}) as typeof clearInterval;
	return {
		tickPartial() {
			partial?.();
		},
		restore() {
			globalThis.setInterval = originalSetInterval;
			globalThis.clearInterval = originalClearInterval;
		},
	};
}

describe("sentence-level full-context STT commits", () => {
	test("partial re-transcribes whole phrase and replaces earlier live words", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "phrase.log");
			const capture = writePatternCapture(t, "fake-parec-phrase", [["speech", 35]]);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-phrase",
				logPath,
				'print("wrong early" if chunks <= 25 else "corrected phrase")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix corrected phrase", "whole phrase corrected");
				expect(h.editorText()).toBe("prefix corrected phrase");
				expect(h.editorText()).not.toContain("wrong early");
				const reqs = readProbeLog(logPath);
				expect(reqs.some((r) => r.ctx && r.chunks === 35)).toBe(true);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("sentence pause commits with full-context pass and locks corrected sentence", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "pause.log");
			const trigger = join(t.dir, "pause.trigger");
			const capture = writePatternCapture(t, "fake-parec-pause", [["speech", 8], ["silence", 5]], {
				trigger,
				parts: [["speech", 4]],
			});
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-pause",
				logPath,
				'print("hello world." if not ctx else "hello wrld")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => {
					const reqs = readProbeLog(logPath);
					return reqs.some((r) => !r.ctx && r.chunks === 8) && h.editorText() === "prefix hello world.";
				}, "full-context 8-chunk sentence commit");
				expect(h.editorText()).toBe("prefix hello world.");
				expect(h.editorText()).not.toContain("wrld");
				expect(h.editorText().split("hello world.").length - 1).toBe(1);
				const before = readProbeLog(logPath);
				expect(before.some((r) => !r.ctx && r.chunks !== 8)).toBe(false);
				const beforeCount = before.length;
				writeFileSync(trigger, "go");
				await waitFor(() => {
					const reqs = readProbeLog(logPath);
					return reqs.slice(beforeCount).some((r) => r.ctx && r.chunks === 4);
				}, "fast partial covers only new chunks");
				await waitFor(() => h.editorText() === "prefix hello world. hello wrld", "new phrase live text");
				const fresh = readProbeLog(logPath).slice(beforeCount);
				expect(fresh.length).toBeGreaterThanOrEqual(1);
				for (const r of fresh) {
					expect(r.ctx).toBe(true);
					expect(r.chunks).toBe(4);
				}
				expect(h.editorText().split("hello world.").length - 1).toBe(1);
				expect(h.editorText().split("hello wrld").length - 1).toBe(1);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("terminal punctuation commits sentence with full-context pass", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "punct.log");
			const capture = writePatternCapture(t, "fake-parec-punct", [["speech", 8], ["silence", 3]]);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-punct",
				logPath,
				'print("Hello there." if not ctx else "hello there!")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix Hello there.", "punctuated sentence committed");
				expect(h.editorText()).toBe("prefix Hello there.");
				const reqs = readProbeLog(logPath);
				expect(reqs.some((r) => !r.ctx && r.chunks === 8)).toBe(true);
				expect(reqs.filter((r) => r.ctx)).toEqual([]);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("long pending without pause uses full context for partial passes", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "long.log");
			const capture = writePatternCapture(t, "fake-parec-long", [["speech", 110]]);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-long",
				logPath,
				'print("long sentence words" if not ctx else "truncated")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix long sentence words", "long phrase full-context partial");
				expect(h.editorText()).toBe("prefix long sentence words");
				const reqs = readProbeLog(logPath);
				expect(reqs.some((r) => !r.ctx && r.chunks >= 110)).toBe(true);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("final pass covers all uncommitted audio with full context", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "final.log");
			const capture = writePatternCapture(t, "fake-parec-final", [["speech", 30]]);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-final",
				logPath,
				'print("final clean phrase" if not ctx else "unfinished phrase")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix unfinished phrase", "live partial before stop");
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "final result");
				expect(h.editorText()).toBe("prefix final clean phrase");
				expect(h.editorText()).not.toContain("unfinished");
				const reqs = readProbeLog(logPath);
				expect(reqs.length).toBeGreaterThanOrEqual(2);
				const last = reqs[reqs.length - 1];
				expect(last.ctx).toBe(false);
				expect(last.chunks).toBe(30);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("two sentences separated by pauses commit one at a time", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "two.log");
			const trigger = join(t.dir, "two.trigger");
			const capture = writePatternCapture(
				t,
				"fake-parec-two",
				[["speech", 4], ["silence", 3]],
				{ trigger, parts: [["speech", 6], ["silence", 3]] },
			);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-two",
				logPath,
				'print(("first sentence." if chunks == 4 else "second sentence.") if not ctx else "fast phrase")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix first sentence.", "first paused sentence committed");
				writeFileSync(trigger, "go");
				await waitFor(
					() => h.editorText() === "prefix first sentence. second sentence.",
					"two separately committed sentences",
				);
				expect(h.editorText()).toBe("prefix first sentence. second sentence.");
				expect(h.editorText()).not.toContain("fast phrase");
				expect(h.editorText().split("first sentence.").length - 1).toBe(1);
				expect(h.editorText().split("second sentence.").length - 1).toBe(1);
				const full = readProbeLog(logPath).filter((r) => !r.ctx);
				expect(full.map((r) => r.chunks)).toEqual([4, 6]);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("short silence below sentence pause stays in one live phrase", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "short-pause.log");
			const capture = writePatternCapture(t, "fake-parec-short", [
				["speech", 4],
				["silence", 2],
				["speech", 4],
			]);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-short",
				logPath,
				'print("committed too early" if not ctx else "still one phrase")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix still one phrase", "short pause stays live");
				await sleep(300);
				expect(readProbeLog(logPath).some((r) => !r.ctx)).toBe(false);
				expect(h.editorText()).toBe("prefix still one phrase");
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("terminal punctuation without a pause does not commit mid-phrase", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "punct-nopause.log");
			const capture = writePatternCapture(t, "fake-parec-punct-nopause", [["speech", 8]]);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-punct-nopause",
				logPath,
				'print("Hello there." if not ctx else "hello there.")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix hello there.", "live punctuation partial without commit");
				expect(h.editorText()).toBe("prefix hello there.");
				expect(readProbeLog(logPath).some((r) => !r.ctx)).toBe(false);
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(
					() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"),
					"final result after punctuation-only speech",
				);
				expect(h.editorText()).toBe("prefix Hello there.");
				const reqs = readProbeLog(logPath);
				expect(reqs.some((r) => r.ctx && r.chunks === 8)).toBe(true);
				const last = reqs[reqs.length - 1];
				expect(last.ctx).toBe(false);
				expect(last.chunks).toBe(8);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("sentence commit then continue and stop keeps committed text and final covers remainder", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "commit-continue.log");
			const trigger = join(t.dir, "commit-continue.trigger");
			const capture = writePatternCapture(t, "fake-parec-commit-continue", [["speech", 4], ["silence", 3]], {
				trigger,
				parts: [["speech", 6]],
			});
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-commit-continue",
				logPath,
				'print(("hello world." if chunks == 4 else "final tail") if not ctx else "hello wrld")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix hello world.", "pause sentence commit");
				const afterCommit = readProbeLog(logPath).length;
				writeFileSync(trigger, "go");
				await waitFor(() => h.editorText() === "prefix hello world. hello wrld", "live text after continue");
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"), "final result");
				expect(h.editorText()).toBe("prefix hello world. final tail");
				expect(h.editorText().split("hello world.").length - 1).toBe(1);
				expect(h.editorText()).not.toContain("hello wrld");
				const reqs = readProbeLog(logPath);
				const fresh = reqs.slice(afterCommit);
				expect(fresh.length).toBeGreaterThanOrEqual(2);
				for (const r of fresh) expect(r.chunks).toBe(6);
				const last = reqs[reqs.length - 1];
				expect(last.ctx).toBe(false);
				expect(last.chunks).toBe(6);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("long pending full-context partial uses full-context timeout", async () => {
		const t = makeTempScripts();
		const sock = join(t.dir, "long-full.sock");
		const bodies: string[] = [];
		const sockets = new Set<any>();
		const server = createServer((req, res) => {
			sockets.add(req.socket);
			req.socket.on("close", () => sockets.delete(req.socket));
			const chunks: Buffer[] = [];
			req.on("data", (c: Buffer) => chunks.push(c));
			req.on("end", () => {
				bodies.push(Buffer.concat(chunks).toString("latin1"));
				setTimeout(() => {
					res.writeHead(200, { "Content-Type": "application/json" });
					res.end(JSON.stringify({ text: "long full context phrase\n" }));
				}, 2600);
			});
		});
		await new Promise<void>((r) => server.listen(sock, r));
		const cliLog = join(t.dir, "fallback-cli.log");
		const fallbackCli = t.write(
			"fake-whisper-fallback-log",
			`#!/bin/sh\nprintf '%s\\n' "$*" >> ${JSON.stringify(cliLog)}\necho "cli fallback"\n`,
		);
		const capture = writePatternCapture(t, "fake-parec-long-full", [["speech", 110]]);
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: capture,
				ORDO_STT_BIN: fallbackCli,
				ORDO_STT_MODEL: t.model,
				ORDO_STT_SERVER_SOCKET: sock,
			},
			now: () => 1000,
			text: "prefix",
		});
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(
				() => h.editorText() === "prefix long full context phrase",
				"full-context partial past PARTIAL_TIMEOUT_MS",
				6000,
			);
			expect(bodies.length).toBeGreaterThanOrEqual(1);
			expect(bodies[0]).not.toContain('name="audio_ctx"');
			expect(existsSync(cliLog)).toBe(false);
			expect(h.editorText()).toBe("prefix long full context phrase");
		} finally {
			h.shutdown();
			for (const s of sockets) {
				try {
					s.destroy();
				} catch {}
			}
			await new Promise<void>((r) => server.close(() => r()));
			t.cleanup();
		}
	}, 15000);

	test("quiet audio inside a detected pause stays in the sentence span", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "quiet-pause.log");
			const capture = writePatternCapture(t, "fake-parec-quiet", [["speech", 4], ["quiet", 3]]);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-quiet",
				logPath,
				'print(("quiet kept." if chunks == 7 else "wrong span") if not ctx else "quiet words")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix quiet kept.", "quiet pause audio kept in full pass");
				expect(h.editorText()).toBe("prefix quiet kept.");
				const full = readProbeLog(logPath).filter((r) => !r.ctx);
				expect(full.map((r) => r.chunks)).toEqual([7]);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("quiet onset before speech stays in sentence span", async () => {
		const t = makeTempScripts();
		try {
			const logPath = join(t.dir, "quiet-onset.log");
			const capture = writePatternCapture(t, "fake-parec-quiet-onset", [["quiet", 3], ["speech", 4], ["silence", 3]]);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-quiet-onset",
				logPath,
				'print(("quiet onset kept." if chunks == 7 else "dropped onset") if not ctx else "quiet onset words")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => h.editorText() === "prefix quiet onset kept.", "quiet onset kept in sentence span");
				expect(h.editorText()).toBe("prefix quiet onset kept.");
				const full = readProbeLog(logPath).filter((r) => !r.ctx);
				expect(full.map((r) => r.chunks)).toEqual([7]);
			} finally {
				h.shutdown();
			}
		} finally {
			t.cleanup();
		}
	}, 15000);

	test("failed full-context partial retries and falls back to cli", async () => {
		const t = makeTempScripts();
		const sock = join(t.dir, "retry-full.sock");
		const bodies: Buffer[] = [];
		const sockets = new Set<any>();
		const server = createServer((req, res) => {
			sockets.add(req.socket);
			req.socket.on("close", () => sockets.delete(req.socket));
			const parts: Buffer[] = [];
			req.on("data", (c: Buffer) => parts.push(c));
			req.on("end", () => {
				bodies.push(Buffer.concat(parts));
				res.writeHead(500);
				res.end("boom");
			});
		});
		await new Promise<void>((r) => server.listen(sock, r));
		const trigger = join(t.dir, "retry.trigger");
		const cliCount = join(t.dir, "cli-count");
		const fallbackCli = t.write(
			"fake-whisper-fallback-failfirst",
			`#!/bin/sh
if [ ! -f ${JSON.stringify(cliCount)} ]; then
  : > ${JSON.stringify(cliCount)}
  echo "cli failed" >&2
  exit 3
fi
bytes=$(wc -c < "$4")
chunks=$(( (bytes - 44) / 3200 ))
if [ "$chunks" -le 110 ]; then
  echo "cli fallback words"
else
  echo "second cli phrase"
fi
`,
		);
		const capture = writePatternCapture(t, "fake-parec-retry", [["speech", 110]], {
			trigger,
			parts: [["speech", 4]],
		});
		const h = makeHarness({
			env: {
				PATH: "",
				ORDO_STT_CAPTURE_BIN: capture,
				ORDO_STT_BIN: fallbackCli,
				ORDO_STT_MODEL: t.model,
				ORDO_STT_SERVER_SOCKET: sock,
			},
			now: () => 1000,
			text: "prefix",
		});
		const wavChunks = (body: Buffer) => {
			const riff = body.indexOf(Buffer.from("RIFF"));
			return body.readUInt32LE(riff + 40) / 3200;
		};
		try {
			await h.start();
			expect(h.input("\x00")).toEqual({ consume: true });
			await waitFor(() => h.editorText() === "prefix cli fallback words", "cli fallback text", 5000);
			expect(bodies.length).toBeGreaterThanOrEqual(2);
			for (const body of bodies) expect(wavChunks(body)).toBe(110);
			expect(h.editorText().split("cli fallback words").length - 1).toBe(1);
			writeFileSync(trigger, "go");
			await waitFor(() => h.editorText() === "prefix second cli phrase", "new partial after server disabled");
			expect(bodies.length).toBe(2);
			expect(h.editorText()).not.toContain("cli fallback words");
			expect(h.editorText().split("second cli phrase").length - 1).toBe(1);
		} finally {
			h.shutdown();
			for (const s of sockets) {
				try {
					s.destroy();
				} catch {}
			}
			await new Promise<void>((r) => server.close(() => r()));
			t.cleanup();
		}
	}, 15000);

	test("pause-ready tick skips fast partial", async () => {
		const t = makeTempScripts();
		const ticks = stubIntervals();
		try {
			const logPath = join(t.dir, "skip-fast.log");
			const ready = join(t.dir, "skip-fast.ready");
			const capture = writePatternCapture(
				t,
				"fake-parec-skip-fast",
				[["speech", 8], ["silence", 5]],
				undefined,
				{ before: ready },
			);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-skip-fast",
				logPath,
				'print("Hello world." if not ctx else "wrong partial")',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => existsSync(ready), "capture chunks queued");
				await sleep(50);
				ticks.tickPartial();
				await waitFor(
					() => h.editorText() === "prefix Hello world." && readProbeLog(logPath).length >= 1,
					"sentence commit without fast partial",
				);
				const reqs = readProbeLog(logPath);
				expect(reqs.filter((r) => r.ctx)).toEqual([]);
				expect(reqs.filter((r) => !r.ctx).map((r) => r.chunks)).toEqual([8]);
				expect(h.editorText()).toBe("prefix Hello world.");
				expect(h.editorText()).not.toContain("wrong partial");
			} finally {
				h.shutdown();
			}
		} finally {
			ticks.restore();
			t.cleanup();
		}
	}, 15000);

	test("queued sentences batch into one full-context pass", async () => {
		const t = makeTempScripts();
		const ticks = stubIntervals();
		try {
			const logPath = join(t.dir, "batch.log");
			const ready = join(t.dir, "batch.ready");
			const capture = writePatternCapture(
				t,
				"fake-parec-batch",
				[["speech", 4], ["silence", 4], ["speech", 6], ["silence", 4]],
				undefined,
				{ before: ready },
			);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-batch",
				logPath,
				'print("first sentence. second sentence." if (not ctx and chunks == 14) else ("wrong full pass" if not ctx else "wrong partial"))',
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => existsSync(ready), "capture chunks queued");
				await sleep(50);
				ticks.tickPartial();
				await waitFor(
					() => h.editorText() === "prefix first sentence. second sentence." && readProbeLog(logPath).length >= 1,
					"batched queued sentence commit",
				);
				const reqs = readProbeLog(logPath);
				expect(reqs.filter((r) => !r.ctx).map((r) => r.chunks)).toEqual([14]);
				expect(reqs.filter((r) => r.ctx)).toEqual([]);
				expect(h.editorText()).toBe("prefix first sentence. second sentence.");
				expect(h.editorText().split("first sentence.").length - 1).toBe(1);
				expect(h.editorText().split("second sentence.").length - 1).toBe(1);
				const beforeStop = readProbeLog(logPath).length;
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(
					() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"),
					"result after batched commit stop",
				);
				expect(h.editorText()).toBe("prefix first sentence. second sentence.");
				expect(h.editorText().split("first sentence.").length - 1).toBe(1);
				expect(h.editorText().split("second sentence.").length - 1).toBe(1);
				const later = readProbeLog(logPath).slice(beforeStop);
				expect(later.some((r) => r.chunks === 18)).toBe(false);
				expect(readProbeLog(logPath).some((r) => r.chunks === 18)).toBe(false);
			} finally {
				h.shutdown();
			}
		} finally {
			ticks.restore();
			t.cleanup();
		}
	}, 15000);

	test("catch-up commits without a timer tick", async () => {
		const t = makeTempScripts();
		const ticks = stubIntervals();
		try {
			const logPath = join(t.dir, "catchup.log");
			const trigger = join(t.dir, "catchup.trigger");
			const ready = join(t.dir, "catchup.ready");
			const capture = writePatternCapture(
				t,
				"fake-parec-catchup",
				[["speech", 8], ["silence", 4]],
				{ trigger, parts: [["speech", 6], ["silence", 4]] },
				{ before: ready },
			);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-catchup",
				logPath,
				`import time
if not ctx and chunks == 8:
    open(${JSON.stringify(trigger)}, "w").close()
    time.sleep(0.3)
    print("first sentence.")
elif not ctx and chunks == 6:
    print("second sentence.")
else:
    print("wrong partial" if ctx else "wrong full pass")`,
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => existsSync(ready), "capture chunks queued");
				await sleep(50);
				ticks.tickPartial();
				await waitFor(
					() => h.editorText() === "prefix first sentence. second sentence.",
					"catch-up second sentence without another tick",
					2000,
				);
				const reqs = readProbeLog(logPath);
				expect(reqs.filter((r) => r.ctx)).toEqual([]);
				expect(reqs.filter((r) => !r.ctx).map((r) => r.chunks)).toEqual([8, 6]);
				expect(h.editorText()).toBe("prefix first sentence. second sentence.");
			} finally {
				h.shutdown();
			}
		} finally {
			ticks.restore();
			t.cleanup();
		}
	}, 15000);

	test("batched consume keeps final pass to uncommitted audio", async () => {
		const t = makeTempScripts();
		const ticks = stubIntervals();
		try {
			const logPath = join(t.dir, "batch-final.log");
			const trigger = join(t.dir, "batch-final.trigger");
			const readyBefore = join(t.dir, "batch-final.before.ready");
			const readyAfter = join(t.dir, "batch-final.after.ready");
			const capture = writePatternCapture(
				t,
				"fake-parec-batch-final",
				[["speech", 4], ["silence", 4], ["speech", 6], ["silence", 4]],
				{ trigger, parts: [["speech", 5]] },
				{ before: readyBefore, after: readyAfter },
			);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-batch-final",
				logPath,
				`if not ctx and chunks == 14:
    print("first sentence. second sentence.")
elif ctx and chunks == 5:
    print("third live")
elif not ctx and chunks == 5:
    print("final third.")
else:
    print("wrong partial" if ctx else "wrong full pass")`,
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => existsSync(readyBefore), "capture chunks queued");
				await sleep(50);
				ticks.tickPartial();
				await waitFor(
					() => h.editorText() === "prefix first sentence. second sentence.",
					"batched queued pair",
				);
				const afterBatch = readProbeLog(logPath);
				expect(afterBatch.filter((r) => !r.ctx).map((r) => r.chunks)).toEqual([14]);
				expect(afterBatch.filter((r) => r.ctx)).toEqual([]);
				writeFileSync(trigger, "go");
				await waitFor(() => existsSync(readyAfter), "triggered chunks emitted");
				await sleep(100);
				ticks.tickPartial();
				await waitFor(
					() =>
						h.editorText().includes("third live") &&
						readProbeLog(logPath).some((r) => r.ctx && r.chunks === 5),
					"idle partial on 5 uncommitted chunks",
				);
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(
					() => (h.renderWidget()[0] ?? "").startsWith("✓ inserted"),
					"final result",
				);
				expect(h.editorText()).toBe("prefix first sentence. second sentence. final third.");
				for (const sentence of ["first sentence.", "second sentence.", "final third."]) {
					expect(h.editorText().split(sentence).length - 1).toBe(1);
				}
				const reqs = readProbeLog(logPath);
				expect(reqs.some((r) => r.chunks === 18)).toBe(false);
				expect(reqs.filter((r) => r.ctx).map((r) => r.chunks)).toEqual([5]);
				expect(reqs.filter((r) => !r.ctx).map((r) => r.chunks)).toEqual([14, 5]);
			} finally {
				h.shutdown();
			}
		} finally {
			ticks.restore();
			t.cleanup();
		}
	}, 15000);

	test("catch-up partials uncommitted audio without another tick", async () => {
		const t = makeTempScripts();
		const ticks = stubIntervals();
		try {
			const logPath = join(t.dir, "catchup-partial.log");
			const trigger = join(t.dir, "catchup-partial.trigger");
			const ready = join(t.dir, "catchup-partial.ready");
			const capture = writePatternCapture(
				t,
				"fake-parec-catchup-partial",
				[["speech", 8], ["silence", 4]],
				{ trigger, parts: [["speech", 5]] },
				{ before: ready },
			);
			const whisper = writeProbeWhisper(
				t,
				"fake-whisper-catchup-partial",
				logPath,
				`import time
if not ctx and chunks == 8:
    open(${JSON.stringify(trigger)}, "w").close()
    time.sleep(0.3)
    print("first sentence.")
elif ctx and chunks == 5:
    print("live tail")
else:
    print("wrong partial" if ctx else "wrong full pass")`,
			);
			const h = makeHarness({
				env: { PATH: "", ORDO_STT_CAPTURE_BIN: capture, ORDO_STT_BIN: whisper, ORDO_STT_MODEL: t.model },
				now: () => 1000,
				text: "prefix",
			});
			try {
				await h.start();
				expect(h.input("\x00")).toEqual({ consume: true });
				await waitFor(() => existsSync(ready), "capture chunks queued");
				await sleep(50);
				ticks.tickPartial();
				await waitFor(
					() => h.editorText() === "prefix first sentence. live tail",
					"catch-up partial without another tick",
					2000,
				);
				expect(h.editorText()).toBe("prefix first sentence. live tail");
				expect(h.editorText().split("first sentence.").length - 1).toBe(1);
				expect(h.editorText().split("live tail").length - 1).toBe(1);
				expect(readProbeLog(logPath)).toEqual([
					{ ctx: false, chunks: 8 },
					{ ctx: true, chunks: 5 },
				]);
			} finally {
				h.shutdown();
			}
		} finally {
			ticks.restore();
			t.cleanup();
		}
	}, 15000);
});
