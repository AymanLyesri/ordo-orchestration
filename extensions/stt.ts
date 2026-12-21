// Local structural types only (no pi package imports at top level).
// Offline speech-to-text (STT): global ctrl+space toggles capture (idle/result/error -> record,
// recording -> stop/final pass/insert), Esc cancels recording only, live partial transcripts
// refine in the prompt editor while recording, the below-editor widget is the only indicator
// with a dB-smoothed bar visualizer, whisper.cpp transcribes locally, and the transcript is
// appended to the prompt editor for review (no auto-submit).
// Editing inside a displayed live transcript slot is replaced by the next pass (STT-owned).
//
// Local paths (env overrides):
//   ORDO_STT_BIN          ~/.local/share/ordo-stt/bin/whisper-cli
//   ORDO_STT_MODEL        ~/.local/share/ordo-stt/models/ggml-base.en.bin
//   ORDO_STT_CAPTURE_BIN  parec (looked up on PATH)
//   ORDO_STT_SERVER_BIN   ~/.local/share/ordo-stt/bin/whisper-server
//   ORDO_STT_SERVER_SOCKET  test seam: POST to this unix socket, skip spawn
// Partial passes re-transcribe the whole uncommitted phrase and replace live text: short phrases use
// audio_ctx=512 (measured ~0.7-0.9 s refresh); pending audio beyond ~10.2 s and full-context
// sentence commits after a silence pause use full context (~2.0-2.5 s per pass). A pause-ready tick
// skips the fast partial and commits queued sentences in one full pass, catching up back-to-back on
// audio that arrived during the pass. The final pass on stop keeps full context.
// Install reference:
//   git clone --depth 1 https://github.com/ggml-org/whisper.cpp ~/.local/share/ordo-stt/src/whisper.cpp
//   cmake -S ~/.local/share/ordo-stt/src/whisper.cpp -B ~/.local/share/ordo-stt/src/whisper.cpp/build -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF
//   cmake --build ~/.local/share/ordo-stt/src/whisper.cpp/build --target whisper-cli whisper-server -j8
//   install -m755 ~/.local/share/ordo-stt/src/whisper.cpp/build/bin/whisper-cli ~/.local/share/ordo-stt/bin/whisper-cli
//   install -m755 ~/.local/share/ordo-stt/src/whisper.cpp/build/bin/whisper-server ~/.local/share/ordo-stt/bin/whisper-server
//   curl -fL -o ~/.local/share/ordo-stt/models/ggml-base.en.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin
import { spawn as nodeSpawn } from "node:child_process";
import { chmodSync, existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { request as httpRequest } from "node:http";
import { connect as netConnect } from "node:net";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";

export const PARTIAL_TICK_MS = 250;
export const PARTIAL_MIN_AUDIO_MS = 400;
// Measured warm whisper-server on 1-5 s of 16 kHz PCM: ~2.0-2.5 s with full audio_ctx, ~0.6-0.8 s
// with per-request audio_ctx=512. Single in-flight passes refresh live text ~0.7-0.9 s for short fast
// partials; long-pending full-context partials and batched sentence commits refresh ~2.0-2.5 s per
// pass. Pause-ready ticks skip the fast pass; a finished commit catches up immediately.
export const PARTIAL_AUDIO_CTX = 512;
export const PARTIAL_TIMEOUT_MS = 2500;
// Dedicated budget for full-context partial passes (measured warm passes ~2.0-2.5 s).
export const FULL_PARTIAL_TIMEOUT_MS = 8000;
// audio_ctx=512 covers ~10.2 s (~102 chunks of 100 ms); longer pending phrases use full context.
const PARTIAL_WINDOW_CHUNKS = Math.floor((PARTIAL_AUDIO_CTX * 20) / 100);
const SENTENCE_SILENCE_MIN_CHUNKS = 3;
// Pause = >=3 chunks at/below 0.02 RMS; any non-zero quiet audio in the run stays in the sentence span.
const SENTENCE_SILENCE_MAX_RMS = 0.02;
export const FINAL_TIMEOUT_MS = 15000;
export const SERVER_START_TIMEOUT_MS = 8000;
export const SERVER_START_PARTIAL_GRACE_MS = 1000;
export const SERVER_MAX_FAILURES = 2;
export type SttState = "idle" | "recording" | "transcribing" | "result" | "error";

export const BAR_GLYPHS = " ▁▂▃▄▅▆▇█";
export const BAR_COUNT = 24;
export const VISUAL_TICK_MS = 50;
export const BAR_ATTACK = 0.6;
export const BAR_DECAY = 0.22;

function isEscapeKey(data: string): boolean {
	if (data === "\x1b") return true;
	// Kitty CSI-u unmodified Esc press: \x1b[27u, optionally with ;1 press flag and :1 event type.
	return /^\x1b\[27(?:;1(?::1)?)?u$/.test(data);
}

export function isCtrlSpaceKey(data: string): boolean {
	if (data === "\x00") return true;
	// Kitty CSI-u ctrl+space: codepoint 32, mod param 5 (ctrl=4 + 1), no event type or :1 press only
	// (repeat :2 and release :3 would otherwise toggle twice on Kitty-protocol terminals).
	if (/^\x1b\[32(?::\d+)?(?::\d+)?;5(?::1)?u$/.test(data)) return true;
	// modifyOtherKeys ctrl+space: CSI 27 ; mod 5 ; codepoint 32 ~.
	return /^\x1b\[27;5;32~$/.test(data);
}

// Kitty CSI-u ctrl+space repeat (:2) or release (:3): consumed but never toggles.
function isCtrlSpaceRepeatOrRelease(data: string): boolean {
	return /^\x1b\[32(?::\d+)?(?::\d+)?;5(?::[23])u$/.test(data);
}

// dB scaling so normal speech lands mid-range instead of near-zero.
// Floor -64 dB (brief's -60 floor left 0.12 at 0.693, below the 0.7 contract).
export function rmsToBarLevel(rms: number): number {
	if (!(rms > 0)) return 0;
	const clamped = Math.min(1, Math.max(0, rms));
	const db = Math.max(-64, 20 * Math.log10(clamped));
	return Math.min(1, Math.max(0, (db + 64) / 64));
}

export function smoothBarLevels(
	current: number[],
	target: number[],
	attack = BAR_ATTACK,
	decay = BAR_DECAY,
): number[] {
	const out: number[] = [];
	for (let i = 0; i < BAR_COUNT; i++) {
		const cur = current[i] ?? 0;
		const tgt = target[i] ?? 0;
		const rate = tgt > cur ? attack : decay;
		out.push(cur + (tgt - cur) * rate);
	}
	return out;
}

type PendingChunk = { pcm: Buffer; rms: number };

function findSentenceCut(
	pending: PendingChunk[],
	available: number,
): { spanStart: number; spanEnd: number; consumeEnd: number } | null {
	let firstSpeech = -1;
	for (let i = 0; i < available; i++) {
		if (pending[i].rms > SENTENCE_SILENCE_MAX_RMS) {
			firstSpeech = i;
			break;
		}
	}
	if (firstSpeech < 0) return null;
	// Keep non-zero quiet onset before the first loud chunk in the sentence span (lead all-zero runs excluded).
	let spanStart = firstSpeech;
	while (spanStart > 0 && pending[spanStart - 1].rms > 0) spanStart--;
	// Last ready pause batches all queued sentences into one span; trailing all-zero pause is consumed only.
	let cut: { spanStart: number; spanEnd: number; consumeEnd: number } | null = null;
	for (let i = firstSpeech; i < available; ) {
		if (pending[i].rms > SENTENCE_SILENCE_MAX_RMS) {
			i++;
			continue;
		}
		let runEnd = i;
		while (runEnd < available && pending[runEnd].rms <= SENTENCE_SILENCE_MAX_RMS) runEnd++;
		if (runEnd - i >= SENTENCE_SILENCE_MIN_CHUNKS) {
			// Keep any non-zero (quiet) audio in the pause run inside the sentence span.
			let spanEnd = i;
			for (let j = runEnd - 1; j >= i; j--) {
				if (pending[j].rms > 0) {
					spanEnd = j + 1;
					break;
				}
			}
			cut = { spanStart, spanEnd, consumeEnd: runEnd };
		}
		i = runEnd;
	}
	return cut;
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
	liveText?: string;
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
			return [
				`● REC ${formatClock(view.seconds ?? 0)}  ctrl+space stop · Esc cancel`,
				bars.join(""),
				...(view.liveText ? [view.liveText] : []),
			];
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
	serverBin: string;
	serverSocket: string;
} {
	const base = join(homedir(), ".local/share/ordo-stt");
	return {
		bin: env.ORDO_STT_BIN || join(base, "bin/whisper-cli"),
		model: env.ORDO_STT_MODEL || join(base, "models/ggml-base.en.bin"),
		capture: env.ORDO_STT_CAPTURE_BIN || "parec",
		serverBin: env.ORDO_STT_SERVER_BIN || join(base, "bin/whisper-server"),
		serverSocket: env.ORDO_STT_SERVER_SOCKET || "",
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

function normalizeTranscript(raw: string): string {
	return raw
		.trim()
		.split(/\r?\n/)
		.map((l) => l.trim())
		.filter(Boolean)
		.join(" ");
}

type SpawnFn = typeof nodeSpawn;

export function transcribeWav(
	wavPath: string,
	opts: { bin?: string; model?: string; timeoutMs?: number; audioCtx?: number } = {},
	spawnImpl: SpawnFn = nodeSpawn,
): Promise<string> {
	const paths = resolveSttPaths();
	const bin = opts.bin ?? paths.bin;
	const model = opts.model ?? paths.model;
	const timeoutMs = opts.timeoutMs ?? 60000;
	const args = ["-m", model, "-f", wavPath, "-l", "en", "-nt"];
	if (opts.audioCtx) args.push("-ac", String(opts.audioCtx));
	if (!existsSync(bin)) return Promise.reject(new Error(`stt: missing whisper-cli at ${bin}`));
	if (!existsSync(model)) return Promise.reject(new Error(`stt: missing model at ${model}`));
	if (!existsSync(wavPath)) return Promise.reject(new Error(`stt: missing audio file at ${wavPath}`));

	return new Promise((resolve, reject) => {
		let settled = false;
		let stdout = "";
		let stderr = "";
		let killTimer: ReturnType<typeof setTimeout> | undefined;
		const child = spawnImpl(bin, args, {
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
			const text = normalizeTranscript(stdout);
			if (!text) {
				finish(() => reject(new Error("stt: no speech detected")));
				return;
			}
			finish(() => resolve(text));
		});
	});
}

type SttServerError = Error & { serverHealth?: boolean; noSpeech?: boolean };

function serverHealthError(message: string): SttServerError {
	const err: SttServerError = new Error(message);
	err.serverHealth = true;
	return err;
}

function serverNoSpeechError(): SttServerError {
	const err: SttServerError = new Error("stt: no speech detected");
	err.noSpeech = true;
	return err;
}

export function transcribeViaServer(
	wav: Buffer,
	opts: {
		socketPath: string;
		timeoutMs?: number;
		audioCtx?: number;
		onRequest?: (abort: () => void) => void;
	},
): Promise<string> {
	const timeoutMs = opts.timeoutMs ?? 60000;
	return new Promise((resolve, reject) => {
		let settled = false;
		let timer: ReturnType<typeof setTimeout> | undefined;
		const finish = (fn: () => void) => {
			if (settled) return;
			settled = true;
			if (timer) clearTimeout(timer);
			fn();
		};
		const boundary = `----ordo-stt-${Math.random().toString(36).slice(2)}`;
		const field = (name: string, value: string) =>
			Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="${name}"\r\n\r\n${value}\r\n`);
		const body = Buffer.concat([
			Buffer.from(
				`--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\nContent-Type: audio/wav\r\n\r\n`,
			),
			wav,
			Buffer.from("\r\n"),
			field("language", "en"),
			field("no_timestamps", "true"),
			field("response_format", "json"),
			...(opts.audioCtx ? [field("audio_ctx", String(opts.audioCtx))] : []),
			Buffer.from(`--${boundary}--\r\n`),
		]);
		const req = httpRequest(
			{
				socketPath: opts.socketPath,
				path: "/inference",
				method: "POST",
				agent: false,
				headers: {
					Connection: "close",
					"Content-Type": `multipart/form-data; boundary=${boundary}`,
					"Content-Length": body.length,
				},
			},
			(res) => {
				let data = "";
				res.setEncoding("utf8");
				res.on("data", (chunk: string) => (data += chunk));
				res.on("end", () => {
					finish(() => {
						if (res.statusCode !== 200) {
							reject(serverHealthError(`stt: whisper-server responded ${res.statusCode}`));
							return;
						}
						let parsed: any;
						try {
							parsed = JSON.parse(data);
						} catch {
							reject(serverHealthError("stt: invalid whisper-server response"));
							return;
						}
						if (typeof parsed?.text !== "string") {
							reject(serverHealthError("stt: invalid whisper-server response"));
							return;
						}
						const text = normalizeTranscript(parsed.text);
						if (!text) {
							reject(serverNoSpeechError());
							return;
						}
						resolve(text);
					});
				});
				res.on("error", (err: Error) =>
					finish(() => reject(serverHealthError(`stt: whisper-server response failed: ${err.message}`))),
				);
				res.on("aborted", () =>
					finish(() => reject(serverHealthError("stt: whisper-server response aborted"))),
				);
				res.on("close", () => {
					if (!res.complete) {
						finish(() => reject(serverHealthError("stt: whisper-server response closed")));
					}
				});
			},
		);
		opts.onRequest?.(() => {
			finish(() => reject(new Error("stt: whisper-server request aborted")));
			req.destroy();
		});
		req.on("error", (err: Error) =>
			finish(() => reject(serverHealthError(`stt: whisper-server request failed: ${err.message}`))),
		);
		timer = setTimeout(() => {
			finish(() => reject(serverHealthError(`stt: whisper-server timed out after ${timeoutMs} ms`)));
			req.destroy();
		}, timeoutMs);
		req.end(body);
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
	env?: Record<string, string | undefined>;
	now?: () => number;
	spawn?: SpawnFn;
	setTimer?: (fn: () => void, ms: number) => any;
	clearTimer?: (handle: any) => void;
};

export default function sttExtension(pi: any, deps: SttDeps = {}): void {
	const env = deps.env ?? process.env;
	const now = deps.now ?? (() => Date.now());
	const spawnImpl = deps.spawn ?? nodeSpawn;
	const setTimer = deps.setTimer ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
	const clearTimer = deps.clearTimer ?? ((h: any) => clearTimeout(h));

	let ctx: any;

	let mode: SttState = "idle";
	let errorMessage = "";
	let resultPreview = "";
	let targetLevels: number[] = [];
	let displayLevels: number[] = Array(BAR_COUNT).fill(0);
	let startedAt = 0;
	let tickTimer: ReturnType<typeof setInterval> | undefined;
	let partialTimer: ReturnType<typeof setInterval> | undefined;
	let capture: CaptureHandle | null = null;
	let captureRunning = false;
	let passInFlight = false;
	let activeRequest: { abort: () => void } | null = null;
	let serverChild: any = null;
	let serverSockPath = "";
	let serverSockDir = "";
	let serverReady = false;
	let serverStarting: Promise<boolean> | null = null;
	let serverStartAt = 0;
	let serverFailures = 0;
	let serverDisabled = false;
	let tuiRef: any = null;
	let widgetInstalled = false;
	let disposed = false;
	let baseText = "";
	let committedText = "";
	let liveText = "";
	let tailText = "";
	let lastWrittenText = "";
	let pending: { pcm: Buffer; rms: number }[] = [];
	let consumedChunks = 0;
	let lastAttemptedChunks = 0;
	let passGeneration = 0;
	let recDir = "";
	let wavSeq = 0;
	let unsubInput: (() => void) | null = null;

	const paths = resolveSttPaths(env);

	const view = (): SttWidgetView => {
		const seconds = mode === "recording" ? (now() - startedAt) / 1000 : 0;
		return {
			mode,
			levels: displayLevels,
			seconds,
			message: errorMessage,
			preview: resultPreview,
			liveText: appendTranscript(committedText, liveText),
		};
	};

	const syncUI = () => {
		if (!ctx?.ui || disposed) return;
		if (mode === "idle") {
			if (widgetInstalled) {
				ctx.ui.setWidget("ordo-stt", undefined);
				widgetInstalled = false;
			}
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
		tuiRef?.requestRender?.();
	};

	const clearTick = () => {
		if (tickTimer) clearInterval(tickTimer);
		tickTimer = undefined;
	};

	const clearPartialTimer = () => {
		if (partialTimer) clearInterval(partialTimer);
		partialTimer = undefined;
	};

	const removeRecDir = () => {
		if (recDir) {
			try {
				rmSync(recDir, { recursive: true, force: true });
			} catch {}
			recDir = "";
		}
	};

	const killPass = () => {
		passInFlight = false;
		const active = activeRequest;
		activeRequest = null;
		if (active) {
			try {
				active.abort();
			} catch {}
		}
	};

	const cleanupServerDir = (dir: string) => {
		if (!dir) return;
		try {
			rmSync(dir, { recursive: true, force: true });
		} catch {}
	};

	const noteServerFailure = () => {
		if (disposed) return;
		serverFailures++;
		if (serverFailures >= SERVER_MAX_FAILURES) {
			serverDisabled = true;
			stopServer();
		}
	};

	const startServer = (): Promise<boolean> => {
		let dir = "";
		try {
			dir = mkdtempSync(join(tmpdir(), "ordo-stt-"));
			chmodSync(dir, 0o700);
		} catch {
			cleanupServerDir(dir);
			noteServerFailure();
			return Promise.resolve(false);
		}
		const sock = join(dir, "server.sock");
		try {
			rmSync(sock, { force: true });
		} catch {}
		let child: any;
		try {
			child = spawnImpl(
				paths.serverBin,
				["-m", paths.model, "--host", sock, "--port", "8080", "-l", "en", "-nt"],
				{ stdio: ["ignore", "ignore", "ignore"] },
			);
		} catch {
			cleanupServerDir(dir);
			noteServerFailure();
			return Promise.resolve(false);
		}
		serverChild = child;
		serverSockPath = sock;
		serverSockDir = dir;
		serverReady = false;
		let exited = false;
		let readied = false;
		return new Promise<boolean>((resolve) => {
			let settled = false;
			const finish = (ok: boolean) => {
				if (settled) return;
				settled = true;
				resolve(ok);
			};
			const dropChild = () => {
				if (serverChild === child) {
					serverChild = null;
					serverSockPath = "";
					serverSockDir = "";
					serverReady = false;
				}
				cleanupServerDir(dir);
			};
			const abortStart = () => {
				dropChild();
				try {
					child.kill("SIGKILL");
				} catch {}
				noteServerFailure();
				finish(false);
			};
			child.on("error", () => {
				exited = true;
				if (serverChild === child) abortStart();
				else finish(false);
			});
			child.on("exit", () => {
				exited = true;
				if (serverChild !== child) {
					finish(false);
					return;
				}
				dropChild();
				noteServerFailure();
				if (!readied) finish(false);
			});
			const deadline = Date.now() + SERVER_START_TIMEOUT_MS;
			const attempt = () => {
				if (exited || serverChild !== child) {
					if (serverChild === child) abortStart();
					else finish(false);
					return;
				}
				const conn = netConnect(sock);
				conn.once("connect", () => {
					conn.destroy();
					if (exited || serverChild !== child) {
						if (serverChild === child) abortStart();
						else finish(false);
						return;
					}
					readied = true;
					serverReady = true;
					serverFailures = 0;
					finish(true);
				});
				conn.once("error", () => {
					conn.destroy();
					if (exited) {
						if (serverChild === child) abortStart();
						else finish(false);
						return;
					}
					if (serverChild !== child) {
						finish(false);
						return;
					}
					if (Date.now() >= deadline) {
						abortStart();
						return;
					}
					setTimeout(attempt, 100);
				});
			};
			attempt();
		});
	};

	const ensureServer = (): Promise<boolean> => {
		if (paths.serverSocket) return Promise.resolve(true);
		if (serverDisabled) return Promise.resolve(false);
		if (serverReady && serverChild) return Promise.resolve(true);
		if (serverStarting) return serverStarting;
		if (!existsSync(paths.serverBin) || !existsSync(paths.model)) return Promise.resolve(false);
		let start: Promise<boolean>;
		serverStartAt = Date.now();
		start = startServer().then((ok) => {
			if (serverStarting === start) serverStarting = null;
			return ok;
		});
		serverStarting = start;
		return start;
	};

	const stopServer = () => {
		if (paths.serverSocket) return;
		const child = serverChild;
		const dir = serverSockDir;
		serverChild = null;
		serverSockPath = "";
		serverSockDir = "";
		serverReady = false;
		serverStarting = null;
		if (child) {
			try {
				child.kill("SIGKILL");
			} catch {}
		}
		cleanupServerDir(dir);
	};

	const renderEditorText = () =>
		appendTranscript(baseText, appendTranscript(committedText, liveText)) + tailText;

	const reanchorEditor = () => {
		const cur = ctx.ui.getEditorText();
		if (cur === lastWrittenText) return;
		const transcript = appendTranscript(committedText, liveText);
		const body = appendTranscript(baseText, transcript);

		// 1. Our displayed transcript is still intact: split user base and suffix around it.
		if (transcript.length > 0) {
			const idx = cur.lastIndexOf(transcript);
			if (idx >= 0) {
				baseText = cur.slice(0, idx);
				tailText = cur.slice(idx + transcript.length);
				lastWrittenText = cur;
				return;
			}
		}

		// 2. Nothing transcribed yet: only base and suffix state exist.
		if (transcript.length === 0) {
			if (body.length > 0 && cur.startsWith(body)) {
				tailText = cur.slice(body.length);
				lastWrittenText = cur;
				return;
			}
			if (cur.length < lastWrittenText.length && lastWrittenText.startsWith(cur)) {
				if (cur.length >= baseText.length) {
					tailText = cur.slice(baseText.length);
				} else {
					baseText = cur;
					tailText = "";
				}
				lastWrittenText = cur;
				return;
			}
			if (tailText.length > 0 && cur.endsWith(tailText)) {
				baseText = cur.slice(0, cur.length - tailText.length);
				lastWrittenText = cur;
				return;
			}
			baseText = cur;
			tailText = "";
			lastWrittenText = cur;
			return;
		}

		// 3. Pure deletion from the end that reached the transcript or base.
		if (cur.length < lastWrittenText.length && lastWrittenText.startsWith(cur)) {
			if (!baseText || cur.startsWith(baseText)) {
				committedText = "";
				liveText = "";
				tailText = "";
			} else if (baseText.startsWith(cur)) {
				baseText = cur;
				tailText = "";
			} else {
				baseText = cur;
				committedText = "";
				liveText = "";
				tailText = "";
			}
			lastWrittenText = cur;
			return;
		}

		// 4. Transcript edited: recover a surviving user suffix from the last observed tail.
		let head = cur;
		let suffix: string | null = null;
		if (tailText.length > 0) {
			let tailIdx = cur.lastIndexOf(tailText);
			if (tailIdx >= 0 && tailText.length === 1) {
				while (tailIdx > 0 && cur[tailIdx - 1] === tailText) tailIdx--;
			}
			if (tailIdx >= 0) {
				suffix = cur.slice(tailIdx);
				head = cur.slice(0, tailIdx);
			}
		}
		if (suffix === null && tailText.length > 0) {
			// User replaced the suffix with different punctuation while editing the transcript.
			const punct = cur.match(/[!?.,;:]+$/);
			if (punct && (!baseText || cur.slice(0, cur.length - punct[0].length).startsWith(baseText))) {
				suffix = punct[0];
				head = cur.slice(0, cur.length - suffix.length);
			}
		}
		if (suffix !== null && (!baseText || head.startsWith(baseText))) {
			committedText = "";
			liveText = "";
			tailText = suffix;
			lastWrittenText = cur;
			return;
		}

		// 5. Transcript edited after an intact base: drop the stale transcript, keep the base.
		if (baseText && cur.startsWith(baseText)) {
			committedText = "";
			liveText = "";
			// Preserve any suffix we could identify; otherwise treat the rest as edited transcript.
			tailText = suffix ?? "";
			lastWrittenText = cur;
			return;
		}

		// 6. Cannot separate user text from our transcript: adopt the buffer as base.
		baseText = cur;
		committedText = "";
		liveText = "";
		tailText = suffix ?? "";
		lastWrittenText = cur;
	};

	const flushEditor = () => {
		const cur = ctx.ui.getEditorText();
		const next = renderEditorText();
		if (next !== cur) ctx.ui.setEditorText(next);
		lastWrittenText = next;
	};

	const writePassWav = (pcm: Buffer): string => {
		if (!recDir) recDir = mkdtempSync(join(tmpdir(), "ordo-stt-"));
		const wavPath = join(recDir, `pass-${++wavSeq}.wav`);
		writeFileSync(wavPath, makeWav(pcm, 16000));
		return wavPath;
	};

	const transcribePass = async (pcm: Buffer, timeoutMs: number, audioCtx?: number): Promise<string> => {
		const gen = ++passGeneration;
		passInFlight = true;
		const deadline = Date.now() + timeoutMs;
		const setAbort = (abort: () => void) => {
			if (gen === passGeneration) activeRequest = { abort };
		};
		const done = () => {
			if (gen === passGeneration) {
				passInFlight = false;
				activeRequest = null;
			}
		};
		try {
			const serverSock = !serverDisabled ? paths.serverSocket || (serverReady ? serverSockPath : "") : "";
			if (serverSock) {
				try {
					const text = await transcribeViaServer(makeWav(pcm, 16000), {
						socketPath: serverSock,
						timeoutMs,
						audioCtx,
						onRequest: setAbort,
					});
					if (gen !== passGeneration || disposed) throw new Error("stt: pass cancelled");
					serverFailures = 0;
					return text;
				} catch (err) {
					if (gen !== passGeneration || disposed) throw err;
					if ((err as SttServerError).noSpeech) {
						serverFailures = 0;
						throw err;
					}
					if ((err as SttServerError).serverHealth) noteServerFailure();
					if (deadline - Date.now() <= 0) throw err;
				}
			}
			const cliTimeoutMs = serverSock ? Math.max(1, deadline - Date.now()) : timeoutMs;
			const wavPath = writePassWav(pcm);
			try {
				const wrapped: SpawnFn = ((...args: any[]) => {
					const child = (spawnImpl as any)(...args);
					setAbort(() => {
						try {
							child.kill("SIGKILL");
						} catch {}
					});
					return child;
				}) as SpawnFn;
				const text = await transcribeWav(
					wavPath,
					{ bin: paths.bin, model: paths.model, timeoutMs: cliTimeoutMs, audioCtx },
					wrapped,
				);
				if (gen !== passGeneration || disposed) throw new Error("stt: pass cancelled");
				return text;
			} finally {
				try {
					rmSync(wavPath, { force: true });
				} catch {}
			}
		} finally {
			done();
		}
	};

	const runPartialTick = async () => {
		for (;;) {
			if (mode !== "recording" || passInFlight) return;
			if (serverStarting && Date.now() - serverStartAt < SERVER_START_PARTIAL_GRACE_MS) return;
			if (pending.length * 100 < PARTIAL_MIN_AUDIO_MS) return;
			const chunks = pending.length;
			const cut = findSentenceCut(pending, chunks);
			if (cut) {
				const spanPcm = Buffer.concat(pending.slice(cut.spanStart, cut.spanEnd).map((c) => c.pcm));
				let sentence: string;
				try {
					sentence = await transcribePass(spanPcm, FINAL_TIMEOUT_MS);
				} catch {
					// Sentence pass failures are swallowed: the final Esc pass stays authoritative.
					// Retry on the next tick so a failing server reaches SERVER_MAX_FAILURES.
					lastAttemptedChunks = 0;
					return;
				}
				if (disposed || mode !== "recording") return;
				reanchorEditor();
				committedText = appendTranscript(committedText, sentence);
				liveText = "";
				pending = pending.slice(cut.consumeEnd);
				consumedChunks += cut.consumeEnd;
				lastAttemptedChunks = 0;
				flushEditor();
				syncUI();
				// Catch up immediately on audio captured during the pass; short/empty pending exits above.
				continue;
			}
			if (chunks === lastAttemptedChunks) return;
			const audioCtx = chunks > PARTIAL_WINDOW_CHUNKS ? undefined : PARTIAL_AUDIO_CTX;
			const timeoutMs = audioCtx === undefined ? FULL_PARTIAL_TIMEOUT_MS : PARTIAL_TIMEOUT_MS;
			const pcm = Buffer.concat(pending.map((c) => c.pcm));
			lastAttemptedChunks = chunks;
			try {
				const text = await transcribePass(pcm, timeoutMs, audioCtx);
				if (disposed || mode !== "recording") return;
				reanchorEditor();
				liveText = text;
				flushEditor();
				syncUI();
				return;
			} catch {
				// Partial pass failures are swallowed: the final Esc pass stays authoritative.
				// Retry a failed partial on the next tick so a failing server reaches SERVER_MAX_FAILURES.
				lastAttemptedChunks = 0;
				return;
			}
		}
	};

	const fail = (msg: string) => {
		clearTick();
		clearPartialTimer();
		passGeneration++;
		killPass();
		if (capture) {
			capture.kill();
			capture = null;
		}
		captureRunning = false;
		pending = [];
		removeRecDir();
		errorMessage = stripStt(msg);
		mode = "error";
		syncUI();
	};

	const startRecording = () => {
		errorMessage = "";
		resultPreview = "";
		baseText = ctx.ui.getEditorText();
		committedText = "";
		liveText = "";
		tailText = "";
		lastWrittenText = baseText;
		pending = [];
		consumedChunks = 0;
		lastAttemptedChunks = 0;
		const captureBin = findOnPath(paths.capture, env);
		if (!captureBin) {
			fail(`capture command not found: ${paths.capture}`);
			return;
		}
		if (!paths.serverSocket) {
			if (!existsSync(paths.bin) && !existsSync(paths.serverBin)) {
				fail(`missing whisper-cli at ${paths.bin}`);
				return;
			}
			if (!existsSync(paths.model)) {
				fail(`missing model at ${paths.model}`);
				return;
			}
		}
		targetLevels = [];
		displayLevels = Array(BAR_COUNT).fill(0);
		startedAt = now();
		mode = "recording";
		captureRunning = true;
		removeRecDir();
		recDir = mkdtempSync(join(tmpdir(), "ordo-stt-"));
		try {
			capture = startCaptureProcess(
				captureBin,
				(chunk) => {
					const rms = pcmRms(chunk);
					targetLevels.push(rmsToBarLevel(rms));
					if (targetLevels.length > BAR_COUNT) targetLevels.shift();
					pending.push({ pcm: Buffer.from(chunk), rms });
					if (mode === "recording") syncUI();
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
			if (mode !== "recording") return;
			const padded = Array(BAR_COUNT - targetLevels.length)
				.fill(0)
				.concat(targetLevels);
			displayLevels = smoothBarLevels(displayLevels, padded);
			syncUI();
		}, VISUAL_TICK_MS);
		partialTimer = setInterval(() => {
			void runPartialTick();
		}, PARTIAL_TICK_MS);
		serverFailures = 0;
		serverDisabled = false;
		void ensureServer();
		syncUI();
	};

	const stopRecording = async () => {
		mode = "transcribing";
		syncUI();
		clearTick();
		clearPartialTimer();
		captureRunning = false;
		passGeneration++;
		killPass();
		const handle = capture;
		try {
			const pcm = handle ? await handle.stop() : Buffer.alloc(0);
			if (capture === handle) capture = null;
			if (disposed) return;
			if (pcm.length < 2) throw new Error("stt: no audio captured");
			reanchorEditor();
			const completeEnd = (consumedChunks + pending.length) * 3200;
			const tail = pcm.length > completeEnd ? pcm.subarray(completeEnd) : Buffer.alloc(0);
			const pendingPcm = Buffer.concat([...pending.map((c) => c.pcm), tail]);
			let finalText = "";
			let finalFailed: unknown = null;
			let finalOk = false;
			if (pendingPcm.length > 0) {
				try {
					finalText = await transcribePass(pendingPcm, FINAL_TIMEOUT_MS);
					finalOk = true;
				} catch (err) {
					finalFailed = err;
				}
			}
			if (disposed) return;
			reanchorEditor();
			if (!finalOk) finalText = liveText;
			if (finalFailed && !committedText && !liveText) throw finalFailed;
			const full = appendTranscript(committedText, finalText);
			const next = appendTranscript(baseText, full) + tailText;
			if (next !== ctx.ui.getEditorText()) ctx.ui.setEditorText(next);
			lastWrittenText = next;
			resultPreview = full;
			mode = "result";
			syncUI();
		} catch (err) {
			if (!disposed) fail(err instanceof Error ? err.message : String(err));
		} finally {
			pending = [];
			removeRecDir();
		}
	};

	const cancelRecording = () => {
		clearTick();
		clearPartialTimer();
		passGeneration++;
		killPass();
		captureRunning = false;
		if (capture) {
			capture.kill();
			capture = null;
		}
		pending = [];
		removeRecDir();
		reanchorEditor();
		const restored = baseText + tailText;
		if (restored !== ctx.ui.getEditorText()) ctx.ui.setEditorText(restored);
		lastWrittenText = restored;
		committedText = "";
		liveText = "";
		targetLevels = [];
		displayLevels = Array(BAR_COUNT).fill(0);
		resultPreview = "";
		errorMessage = "";
		mode = "idle";
		syncUI();
	};

	const handleTerminalInput = (data: string): { consume?: boolean } | undefined => {
		if (isCtrlSpaceKey(data)) {
			if (mode === "recording") {
				clearTick();
				clearPartialTimer();
				syncUI();
				void stopRecording();
			} else if (mode !== "transcribing") {
				startRecording();
			}
			return { consume: true };
		}
		if (isCtrlSpaceRepeatOrRelease(data)) return { consume: true };
		if (isEscapeKey(data)) {
			if (mode === "recording") {
				cancelRecording();
				return { consume: true };
			}
			return undefined;
		}
		return undefined;
	};

	pi.on("session_start", async (_event: any, sessionCtx: any) => {
		if (sessionCtx?.mode !== "tui") return;
		ctx = sessionCtx;
		unsubInput = ctx.ui.onTerminalInput(handleTerminalInput);
		syncUI();
	});

	pi.on("session_shutdown", () => {
		disposed = true;
		if (unsubInput) {
			unsubInput();
			unsubInput = null;
		}
		targetLevels = [];
		displayLevels = [];
		clearTick();
		clearPartialTimer();
		passGeneration++;
		captureRunning = false;
		if (capture) {
			capture.kill();
			capture = null;
		}
		killPass();
		stopServer();
		pending = [];
		removeRecDir();
	});
}
