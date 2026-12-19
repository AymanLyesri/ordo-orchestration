// Local structural types only (no pi package imports at top level).
// Offline speech-to-text (STT): double-Esc starts capture, single Esc stops, a live bar
// visualizer + state indicator render below the editor, whisper.cpp transcribes locally,
// and the transcript is appended to the prompt editor for review (no auto-submit).
//
// Local paths (env overrides):
//   ORDO_STT_BIN          ~/.local/share/ordo-stt/bin/whisper-cli
//   ORDO_STT_MODEL        ~/.local/share/ordo-stt/models/ggml-base.en.bin
//   ORDO_STT_CAPTURE_BIN  parec (looked up on PATH)
// Install reference:
//   git clone --depth 1 https://github.com/ggml-org/whisper.cpp ~/.local/share/ordo-stt/src/whisper.cpp
//   cmake -S ~/.local/share/ordo-stt/src/whisper.cpp -B ~/.local/share/ordo-stt/src/whisper.cpp/build -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF
//   cmake --build ~/.local/share/ordo-stt/src/whisper.cpp/build --target whisper-cli -j8
//   install -m755 ~/.local/share/ordo-stt/src/whisper.cpp/build/bin/whisper-cli ~/.local/share/ordo-stt/bin/whisper-cli
//   curl -fL -o ~/.local/share/ordo-stt/models/ggml-base.en.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin
import { spawn as nodeSpawn } from "node:child_process";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";

export const DOUBLE_MS = 350;
export type SttState = "idle" | "recording" | "transcribing" | "result" | "error";
export type SttEscState = { mode: SttState; lastEscAt: number; suppressUntil: number };
export type SttEscAction = "forward" | "start" | "stop" | "ignore";

export const BAR_GLYPHS = " ▁▂▃▄▅▆▇█";
export const BAR_COUNT = 24;

function isEscapeKey(data: string): boolean {
	if (data === "\x1b") return true;
	// Kitty CSI-u unmodified Esc press: \x1b[27u, optionally with ;1 press flag and :1 event type.
	return /^\x1b\[27(?:;1(?::1)?)?u$/.test(data);
}

export function nextEscState(
	state: SttEscState,
	_key: "escape",
	now: number,
): { action: SttEscAction; state: SttEscState } {
	if (state.mode === "transcribing") return { action: "ignore", state };
	if (state.suppressUntil > 0 && now <= state.suppressUntil) return { action: "ignore", state };
	if (state.mode === "recording") {
		return {
			action: "stop",
			state: { mode: "transcribing", lastEscAt: 0, suppressUntil: now + DOUBLE_MS },
		};
	}
	if (state.lastEscAt > 0 && now >= state.lastEscAt && now - state.lastEscAt <= DOUBLE_MS) {
		return {
			action: "start",
			state: { mode: "recording", lastEscAt: 0, suppressUntil: state.suppressUntil },
		};
	}
	return { action: "forward", state: { ...state, lastEscAt: now } };
}

export function pcmRms(buf: Buffer): number {
	const samples = Math.floor(buf.length / 2);
	if (samples < 1) return 0;
	let sum = 0;
	for (let i = 0; i < samples; i++) {
		const s = buf.readInt16LE(i * 2);
		sum += s * s;
	}
	const rms = Math.sqrt(sum / samples) / 32768;
	return Math.min(1, Math.max(0, rms));
}

export function makeWav(pcm: Buffer, rate = 16000): Buffer {
	const out = Buffer.alloc(44 + pcm.length);
	out.write("RIFF", 0, "ascii");
	out.writeUInt32LE(36 + pcm.length, 4);
	out.write("WAVE", 8, "ascii");
	out.write("fmt ", 12, "ascii");
	out.writeUInt32LE(16, 16);
	out.writeUInt16LE(1, 20); // PCM
	out.writeUInt16LE(1, 22); // mono
	out.writeUInt32LE(rate, 24);
	out.writeUInt32LE(rate * 2, 28);
	out.writeUInt16LE(2, 32);
	out.writeUInt16LE(16, 34);
	out.write("data", 36, "ascii");
	out.writeUInt32LE(pcm.length, 40);
	pcm.copy(out, 44);
	return out;
}

export function appendTranscript(existing: string, transcript: string): string {
	if (!transcript) return existing;
	if (!existing) return transcript;
	return /\s$/.test(existing) ? existing + transcript : existing + " " + transcript;
}

export type SttWidgetView = {
	mode: SttState;
	levels?: number[];
	seconds?: number;
	message?: string;
	preview?: string;
};

function formatClock(seconds: number): string {
	const s = Math.max(0, Math.floor(seconds));
	const m = Math.floor(s / 60);
	const ss = s % 60;
	return `${m}:${ss < 10 ? "0" : ""}${ss}`;
}

export function renderSttWidget(view: SttWidgetView): string[] {
	switch (view.mode) {
		case "recording": {
			const levels = view.levels ?? [];
			const bars: string[] = [];
			for (let i = 0; i < BAR_COUNT; i++) {
				const lv = i < BAR_COUNT - levels.length ? 0 : levels[i - (BAR_COUNT - levels.length)];
				// round(lv*9) maps 0/.25/.5/.75/1 to 0,2,5,7,8 (" ▂▅▇█").
				const idx = Math.min(8, Math.max(0, Math.round(lv * BAR_GLYPHS.length)));
				bars.push(BAR_GLYPHS[idx]);
			}
			return [`● REC ${formatClock(view.seconds ?? 0)}  Esc to stop`, bars.join("")];
		}
		case "transcribing":
			return ["… transcribing"];
		case "result": {
			const text = view.preview ?? "";
			return [`✓ inserted ${text.length} chars: ${text}`];
		}
		case "error":
			return [`✗ stt: ${view.message ?? ""}`];
		default:
			return [];
	}
}

export function resolveSttPaths(env: Record<string, string | undefined> = process.env): {
	bin: string;
	model: string;
	capture: string;
} {
	const base = join(homedir(), ".local/share/ordo-stt");
	return {
		bin: env.ORDO_STT_BIN || join(base, "bin/whisper-cli"),
		model: env.ORDO_STT_MODEL || join(base, "models/ggml-base.en.bin"),
		capture: env.ORDO_STT_CAPTURE_BIN || "parec",
	};
}

function findOnPath(cmd: string, env: Record<string, string | undefined>): string | null {
	if (cmd.includes("/")) return existsSync(cmd) ? cmd : null;
	const dirs = (env.PATH ?? process.env.PATH ?? "").split(":").filter(Boolean);
	for (const dir of dirs) {
		const p = join(dir, cmd);
		if (existsSync(p)) return p;
	}
	return null;
}

function stripStt(err: unknown): string {
	const msg = err instanceof Error ? err.message : String(err);
	return msg.replace(/^stt:\s*/, "");
}

type SpawnFn = typeof nodeSpawn;

export function transcribeWav(
	wavPath: string,
	opts: { bin?: string; model?: string; timeoutMs?: number } = {},
	spawnImpl: SpawnFn = nodeSpawn,
): Promise<string> {
	const paths = resolveSttPaths();
	const bin = opts.bin ?? paths.bin;
	const model = opts.model ?? paths.model;
	const timeoutMs = opts.timeoutMs ?? 60000;
	if (!existsSync(bin)) return Promise.reject(new Error(`stt: missing whisper-cli at ${bin}`));
	if (!existsSync(model)) return Promise.reject(new Error(`stt: missing model at ${model}`));
	if (!existsSync(wavPath)) return Promise.reject(new Error(`stt: missing audio file at ${wavPath}`));

	return new Promise((resolve, reject) => {
		let settled = false;
		let stdout = "";
		let stderr = "";
		let killTimer: ReturnType<typeof setTimeout> | undefined;
		const child = spawnImpl(bin, ["-m", model, "-f", wavPath, "-l", "en", "-nt"], {
			stdio: ["ignore", "pipe", "pipe"],
		});
		const finish = (fn: () => void) => {
			if (settled) return;
			settled = true;
			clearTimeout(timeout);
			fn();
		};
		const hardKill = () => {
			try {
				child.kill("SIGKILL");
			} catch {}
		};
		const clearKillTimer = () => {
			clearTimeout(killTimer);
			killTimer = undefined;
		};
		const timeout = setTimeout(() => {
			try {
				child.kill("SIGTERM");
			} catch {}
			killTimer = setTimeout(hardKill, 500);
			(killTimer as any)?.unref?.();
			finish(() => reject(new Error(`stt: whisper-cli timed out after ${timeoutMs} ms`)));
		}, timeoutMs);
		child.stdout?.on("data", (d: Buffer) => (stdout += d.toString()));
		child.stderr?.on("data", (d: Buffer) => (stderr += d.toString()));
		child.on("error", (err: Error) => {
			clearKillTimer();
			finish(() => reject(new Error(`stt: cannot run whisper-cli at ${bin}: ${err.message}`)));
		});
		child.on("close", (code: number | null) => {
			clearKillTimer();
			if (settled) return;
			if (code !== 0) {
				const first = (stderr.split(/\r?\n/).map((l) => l.trim()).find(Boolean) ?? "").slice(0, 200);
				finish(() => reject(new Error(`stt: whisper-cli exited ${code}: ${first}`)));
				return;
			}
			const text = stdout
				.trim()
				.split(/\r?\n/)
				.map((l) => l.trim())
				.filter(Boolean)
				.join(" ");
			if (!text) {
				finish(() => reject(new Error("stt: no speech detected")));
				return;
			}
			finish(() => resolve(text));
		});
	});
}

type CaptureHandle = {
	stop: () => Promise<Buffer>;
	kill: () => void;
	child: any;
};

function startCaptureProcess(
	bin: string,
	onChunk: (buf: Buffer) => void,
	spawnImpl: SpawnFn,
	onError: (err: Error) => void,
): CaptureHandle {
	const chunks: Buffer[] = [];
	let closed = false;
	let resolvePcm!: (b: Buffer) => void;
	let killTimer: ReturnType<typeof setTimeout> | undefined;
	const done = new Promise<Buffer>((res) => (resolvePcm = res));
	const CHUNK_BYTES = 3200;
	const child = spawnImpl(
		bin,
		["--format=s16le", "--rate=16000", "--channels=1", "--raw", "--latency-msec=50"],
		{ stdio: ["ignore", "pipe", "pipe"] },
	);
	let pending = Buffer.alloc(0);
	child.stdout?.on("data", (d: Buffer) => {
		chunks.push(d);
		pending = pending.length > 0 ? Buffer.concat([pending, d]) : d;
		while (pending.length >= CHUNK_BYTES) {
			onChunk(pending.subarray(0, CHUNK_BYTES));
			pending = pending.subarray(CHUNK_BYTES);
		}
	});
	child.stderr?.on("data", () => {});
	child.on("error", (err: Error) => {
		if (!closed) {
			closed = true;
			clearTimeout(killTimer);
			resolvePcm(Buffer.concat(chunks));
			onError(err);
		}
	});
	child.on("close", () => {
		if (closed) return;
		closed = true;
		clearTimeout(killTimer);
		resolvePcm(Buffer.concat(chunks));
	});
	return {
		child,
		stop() {
			if (closed) return done;
			try {
				child.kill("SIGTERM");
			} catch {}
			killTimer = setTimeout(() => {
				try {
					child.kill("SIGKILL");
				} catch {}
			}, 500);
			return done;
		},
		kill() {
			clearTimeout(killTimer);
			killTimer = undefined;
			try {
				child.kill("SIGKILL");
			} catch {}
		},
	};
}

export type SttDeps = {
	CustomEditor?: any;
	env?: Record<string, string | undefined>;
	now?: () => number;
	spawn?: SpawnFn;
};

export default function sttExtension(pi: any, deps: SttDeps = {}): void {
	const env = deps.env ?? process.env;
	const now = deps.now ?? (() => Date.now());
	const spawnImpl = deps.spawn ?? nodeSpawn;

	let ctx: any;

	let escState: SttEscState = { mode: "idle", lastEscAt: 0, suppressUntil: 0 };
	let errorMessage = "";
	let resultPreview = "";
	let levels: number[] = [];
	let startedAt = 0;
	let tickTimer: ReturnType<typeof setInterval> | undefined;
	let capture: CaptureHandle | null = null;
	let captureRunning = false;
	let transcribeChild: any = null;
	let tuiRef: any = null;
	let widgetInstalled = false;
	let disposed = false;

	const view = (): SttWidgetView => {
		const seconds = escState.mode === "recording" ? (now() - startedAt) / 1000 : 0;
		return {
			mode: escState.mode,
			levels,
			seconds,
			message: errorMessage,
			preview: resultPreview,
		};
	};

	const statusText = (): string | undefined => {
		switch (escState.mode) {
			case "idle":
				return undefined;
			case "recording":
				return `● REC ${formatClock((now() - startedAt) / 1000)}`;
			case "transcribing":
				return "… transcribing";
			case "result":
				return "✓ stt inserted";
			case "error":
				return `✗ stt: ${errorMessage}`;
		}
	};

	const syncUI = () => {
		if (!ctx?.ui || disposed) return;
		if (escState.mode === "idle") {
			if (widgetInstalled) {
				ctx.ui.setWidget("ordo-stt", undefined);
				widgetInstalled = false;
			}
			ctx.ui.setStatus("ordo-stt", undefined);
			return;
		}
		if (!widgetInstalled) {
			ctx.ui.setWidget(
				"ordo-stt",
				(tui: any) => {
					tuiRef = tui;
					return {
						render: () => renderSttWidget(view()),
						invalidate: () => {},
					};
				},
				{ placement: "belowEditor" },
			);
			widgetInstalled = true;
		}
		ctx.ui.setStatus("ordo-stt", statusText());
		tuiRef?.requestRender?.();
	};

	const clearTick = () => {
		if (tickTimer) clearInterval(tickTimer);
		tickTimer = undefined;
	};

	const fail = (msg: string) => {
		clearTick();
		if (capture) {
			capture.kill();
			capture = null;
		}
		captureRunning = false;
		if (transcribeChild) {
			try {
				transcribeChild.kill("SIGKILL");
			} catch {}
			transcribeChild = null;
		}
		errorMessage = stripStt(msg);
		escState = { ...escState, mode: "error" };
		syncUI();
	};

	const paths = resolveSttPaths(env);

	const startRecording = () => {
		errorMessage = "";
		resultPreview = "";
		const captureBin = findOnPath(paths.capture, env);
		if (!captureBin) {
			fail(`capture command not found: ${paths.capture}`);
			return;
		}
		if (!existsSync(paths.bin)) {
			fail(`missing whisper-cli at ${paths.bin}`);
			return;
		}
		if (!existsSync(paths.model)) {
			fail(`missing model at ${paths.model}`);
			return;
		}
		levels = [];
		startedAt = now();
		escState = { ...escState, mode: "recording" };
		captureRunning = true;
		try {
			capture = startCaptureProcess(
				captureBin,
				(chunk) => {
					levels.push(pcmRms(chunk));
					if (levels.length > BAR_COUNT) levels.shift();
					if (escState.mode === "recording") syncUI();
				},
				spawnImpl,
				(err) => {
					if (captureRunning) fail(`capture failed: ${err.message}`);
				},
			);
		} catch (err) {
			fail(err instanceof Error ? err.message : String(err));
			return;
		}
		tickTimer = setInterval(() => {
			if (escState.mode === "recording") syncUI();
		}, 80);
		syncUI();
	};

	const stopRecording = async () => {
		clearTick();
		captureRunning = false;
		const handle = capture;
		const pcm = handle ? await handle.stop() : Buffer.alloc(0);
		if (capture === handle) capture = null;
		if (disposed) return;
		let dir = "";
		try {
			if (pcm.length < 2) throw new Error("stt: no audio captured");
			dir = mkdtempSync(join(tmpdir(), "ordo-stt-"));
			const wavPath = join(dir, "capture.wav");
			writeFileSync(wavPath, makeWav(pcm, 16000));
			const text = await new Promise<string>((resolve, reject) => {
				// Keep a handle on the transcribe child so shutdown can kill it.
				const origSpawn = spawnImpl;
				const wrapped: SpawnFn = ((...args: any[]) => {
					const child = (origSpawn as any)(...args);
					transcribeChild = child;
					child.on("close", () => {
						if (transcribeChild === child) transcribeChild = null;
					});
					return child;
				}) as SpawnFn;
				transcribeWav(wavPath, { bin: paths.bin, model: paths.model }, wrapped).then(resolve, reject);
			});
			if (disposed) return;
			const existing = ctx.ui.getEditorText();
			const next = appendTranscript(existing, text);
			ctx.ui.setEditorText(next);
			resultPreview = text;
			escState = { ...escState, mode: "result" };
			syncUI();
		} catch (err) {
			if (!disposed) fail(err instanceof Error ? err.message : String(err));
		} finally {
			if (dir) rmSync(dir, { recursive: true, force: true });
		}
	};

	pi.on("session_start", async (_event: any, sessionCtx: any) => {
		if (sessionCtx?.mode !== "tui") return;
		ctx = sessionCtx;
		const CE = deps.CustomEditor ?? (await import("@earendil-works/pi-coding-agent")).CustomEditor;
		class SttEditor extends CE {
			handleInput(data: string): void {
				if (!isEscapeKey(data)) {
					super.handleInput(data);
					return;
				}
				if (this.isShowingAutocomplete()) {
					super.handleInput(data);
					return;
				}
				const res = nextEscState(escState, "escape", now());
				escState = res.state;
				if (res.action === "forward") {
					super.handleInput(data);
					return;
				}
				if (res.action === "ignore") return;
				if (res.action === "start") {
					startRecording();
					return;
				}
				if (res.action === "stop") {
					syncUI();
					void stopRecording();
				}
			}
		}
		ctx.ui.setEditorComponent?.((tui: any, theme: any, keybindings: any) => new SttEditor(tui, theme, keybindings));
		syncUI();
	});

	pi.on("session_shutdown", () => {
		disposed = true;
		clearTick();
		captureRunning = false;
		if (capture) {
			capture.kill();
			capture = null;
		}
		if (transcribeChild) {
			try {
				transcribeChild.kill("SIGKILL");
			} catch {}
			transcribeChild = null;
		}
	});
}
