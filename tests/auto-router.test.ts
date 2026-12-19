import { describe, test, expect, afterEach } from "bun:test";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import autoRouterExtension, { isModelError, roleModels } from "../extensions/auto-router.ts";

const savedEnv: Record<string, string | undefined> = { ORQ_AGENTS_DIR: process.env.ORQ_AGENTS_DIR };
const savedArgv = process.argv;
const tempDirs: string[] = [];
afterEach(() => {
	if (savedEnv.ORQ_AGENTS_DIR === undefined) delete process.env.ORQ_AGENTS_DIR;
	else process.env.ORQ_AGENTS_DIR = savedEnv.ORQ_AGENTS_DIR;
	for (const d of tempDirs.splice(0)) rmSync(d, { recursive: true, force: true });
	process.argv = savedArgv;
});

function makeHarness(opts: { flags?: Record<string, any>; find?: (p: string, id: string) => any; setModelResult?: boolean | ((m: any) => boolean); sessionManager?: any } = {}) {
	const calls: string[] = [];
	const handlers: Record<string, any> = {};
	const notifications: { msg: string; kind: string }[] = [];
	const sent: { message: any; options: any }[] = [];
	const pi: any = {
		getFlag: (n: string) => (opts.flags ?? {})[n],
		on: (ev: string, h: any) => { handlers[ev] = h; },
		setModel: async (m: any) => {
			calls.push(`setModel:${m.provider}/${m.id}`);
			if (typeof opts.setModelResult === "function") return opts.setModelResult(m);
			return opts.setModelResult ?? true;
		},
		setThinkingLevel: (l: string) => calls.push(`setThinkingLevel:${l}`),
		sendMessage: (message: any, options: any) => { sent.push({ message, options }); calls.push(`sendMessage:${message.customType}`); },
	};
	const ctx: any = {
		ui: { notify: (msg: string, kind: string) => notifications.push({ msg, kind }) },
		modelRegistry: { find: (p: string, id: string) => (opts.find ? opts.find(p, id) : { provider: p, id }) },
		...(opts.sessionManager ? { sessionManager: opts.sessionManager } : {}),
	};
	autoRouterExtension(pi);
	return { pi, ctx, handlers, calls, notifications, sent };
}

function agentsDir(files: Record<string, string>): string {
	const dir = mkdtempSync(join(tmpdir(), "orq-autorouter-"));
	tempDirs.push(dir);
	for (const [name, text] of Object.entries(files)) writeFileSync(join(dir, name), text);
	process.env.ORQ_AGENTS_DIR = dir;
	return dir;
}
const roleFile = (models: string) => `---\nmodels: ${models}\ntools: read\n---\n\nBody\n`;
const errorEvent = (over: Record<string, any> = {}) => ({
	message: {
		role: "assistant",
		provider: "p",
		model: "first",
		stopReason: "error",
		errorMessage: '410: {"type":"ModelDeprecated","message":"model first is deprecated"}',
		...over,
	},
});

describe("helpers", () => {
	test("isModelError matches model failures only", () => {
		for (const text of ['410: {"type":"ModelDeprecated"}', "ModelDeprecated", "model muse-ember-1.1-free is deprecated", "Model not found: p/x", "unknown model p/x", "HTTP 410 Gone"]) {
			expect(isModelError(text)).toBe(true);
		}
		for (const text of ["429: too many requests", "500: internal server error", "400: model output was invalid JSON", "prompt is too long for model context", "Connection error", "Provider finish_reason: content_filter", "", undefined]) {
			expect(isModelError(text)).toBe(false);
		}
	});
	test("roleModels reads models: frontmatter like profile.ts", () => {
		agentsDir({ "worker.md": roleFile("p/a:max, p/b#low, p/c") });
		expect(roleModels("worker")).toEqual([
			{ provider: "p", id: "a", level: "max" },
			{ provider: "p", id: "b", level: "low" },
			{ provider: "p", id: "c", level: "medium" },
		]);
		expect(roleModels("nope")).toBeUndefined();
	});
});

describe("message_end", () => {
	test("model error switches to next models entry and queues continuation", async () => {
		agentsDir({ "worker.md": roleFile("p/first:max, p/second:high, p/third") });
		const h = makeHarness({ flags: { profile: "worker" } });
		await h.handlers.message_end(errorEvent(), h.ctx);
		expect(h.calls).toEqual(["setModel:p/second", "setThinkingLevel:high", "sendMessage:auto-router"]);
		expect(h.sent.length).toBe(1);
		expect(h.sent[0].message.customType).toBe("auto-router");
		expect(h.sent[0].message.display).toBe(false);
		expect(h.sent[0].message.content).toContain("p/second");
		expect(h.sent[0].options).toEqual({ triggerTurn: true, deliverAs: "followUp" });
		expect(h.notifications.length).toBe(1);
		expect(h.notifications[0].kind).toBe("warning");
		expect(h.notifications[0].msg).toContain("p/first");
		expect(h.notifications[0].msg).toContain("p/second");
	});
	test("restored branch role drives fallback list when flag is angel", async () => {
		agentsDir({ "worker.md": roleFile("p/first:max, p/second:high") });
		const h = makeHarness({
			flags: { profile: "angel" },
			sessionManager: { getBranch: () => [{ type: "custom", customType: "ordo-profile", data: { role: "worker" } }] },
		});
		await h.handlers.message_end(errorEvent(), h.ctx);
		expect(h.calls).toEqual(["setModel:p/second", "setThinkingLevel:high", "sendMessage:auto-router"]);
		expect(h.notifications[0].msg).toContain("p/second");
	});
	test("non-model errors do nothing", async () => {
		agentsDir({ "worker.md": roleFile("p/first:max, p/second:high, p/third") });
		for (const errorMessage of ["429: too many requests", "500: internal server error", "Connection error: ECONNREFUSED", "Provider finish_reason: content_filter", "prompt is too long for model context"]) {
			const h = makeHarness({ flags: { profile: "worker" } });
			await h.handlers.message_end(errorEvent({ errorMessage }), h.ctx);
			expect(h.calls).toEqual([]);
			expect(h.notifications).toEqual([]);
			expect(h.sent).toEqual([]);
		}
	});
	test("success on first try does nothing", async () => {
		agentsDir({ "worker.md": roleFile("p/first:max, p/second:high") });
		const h = makeHarness({ flags: { profile: "worker" } });
		await h.handlers.message_end({ message: { role: "assistant", provider: "p", model: "first", stopReason: "stop", content: [] } }, h.ctx);
		await h.handlers.message_end({ message: { role: "assistant", provider: "p", model: "first", stopReason: "aborted", errorMessage: "410: ModelDeprecated" } }, h.ctx);
		await h.handlers.message_end({ message: { role: "user", content: "hi" } }, h.ctx);
		expect(h.calls).toEqual([]);
		expect(h.notifications).toEqual([]);
	});
	test("exhausted list stops with one notice and no loop; session_start resets", async () => {
		agentsDir({ "worker.md": roleFile("p/first:max, p/second:high") });
		const h = makeHarness({ flags: { profile: "worker" } });
		await h.handlers.message_end(errorEvent(), h.ctx);
		expect(h.calls).toEqual(["setModel:p/second", "setThinkingLevel:high", "sendMessage:auto-router"]);
		h.calls.length = 0;
		h.notifications.length = 0;
		await h.handlers.message_end(errorEvent({ model: "second" }), h.ctx);
		expect(h.calls).toEqual([]);
		expect(h.notifications.length).toBe(1);
		expect(h.notifications[0].kind).toBe("error");
		expect(h.notifications[0].msg).toContain("p/second");
		h.notifications.length = 0;
		await h.handlers.message_end(errorEvent({ model: "second" }), h.ctx);
		expect(h.calls).toEqual([]);
		expect(h.notifications).toEqual([]);
		await h.handlers.session_start({}, h.ctx);
		await h.handlers.message_end(errorEvent(), h.ctx);
		expect(h.calls).toEqual(["setModel:p/second", "setThinkingLevel:high", "sendMessage:auto-router"]);
		expect(h.notifications.length).toBe(1);
	});
	test("skips entries missing from the registry or refused by setModel", async () => {
		agentsDir({ "worker.md": roleFile("p/first:max, p/missing:low, p/noauth:low, p/third:high") });
		const h = makeHarness({
			flags: { profile: "worker" },
			find: (p, id) => (id === "missing" ? undefined : { provider: p, id }),
			setModelResult: (m) => m.id !== "noauth",
		});
		await h.handlers.message_end(errorEvent(), h.ctx);
		expect(h.calls).toEqual(["setModel:p/noauth", "setModel:p/third", "setThinkingLevel:high", "sendMessage:auto-router"]);
		expect(h.notifications[0].msg).toContain("p/third");
	});
});

describe("duplicate load", () => {
	const extPath = fileURLToPath(new URL("../extensions/auto-router.ts", import.meta.url));
	test("explicit -e copy registers; a discovered copy yields", () => {
		const other = mkdtempSync(join(tmpdir(), "orq-argv-ar-"));
		tempDirs.push(other);
		mkdirSync(join(other, "extensions"), { recursive: true });
		writeFileSync(join(other, "extensions", "auto-router.ts"), "// another copy\n");
		process.argv = ["pi", "-e", join(other, "extensions", "auto-router.ts")];
		const hOther = makeHarness();
		expect(Object.keys(hOther.handlers)).toEqual([]);
		for (const explicit of [extPath, `file://${extPath}`]) {
			process.argv = ["pi", "-e", explicit];
			const hSelf = makeHarness();
			expect(Object.keys(hSelf.handlers).sort()).toEqual(["message_end", "session_start"]);
		}
	});
});
