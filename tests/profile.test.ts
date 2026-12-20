import { describe, test, expect, afterEach } from "bun:test";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import profileExtension, {
	ROLES,
	stripFrontmatter, parseModel, toolsForRole, agentsDirCandidates, resolveAgentsDir,
	skillsDirCandidates, resolveSkillFile,
	outDir, agentNameFromArgv, expandWrites, globMatch, bashWriteViolation,
} from "../extensions/profile.ts";

const savedEnv: Record<string, string | undefined> = {
	ORQ_AGENTS_DIR: process.env.ORQ_AGENTS_DIR,
	ORQ_SKILLS_DIR: process.env.ORQ_SKILLS_DIR,
	ORDO_PI_TMP: process.env.ORDO_PI_TMP,
	HERDR_WORKSPACE_ID: process.env.HERDR_WORKSPACE_ID,
	HERDR_PANE_ID: process.env.HERDR_PANE_ID,
};
const tempDirs: string[] = [];
const savedArgv = process.argv;
afterEach(() => {
	process.argv = savedArgv;
	for (const [key, value] of Object.entries(savedEnv)) {
		if (value === undefined) delete process.env[key];
		else process.env[key] = value;
	}
	for (const d of tempDirs.splice(0)) rmSync(d, { recursive: true, force: true });
});

function makeHarness(opts: { setModelResult?: boolean; findResult?: any; flags?: Record<string, any>; activeTools?: string[]; cwd?: string; sessionManager?: any; noAppendEntry?: boolean } = {}) {
	const calls: string[] = [];
	const entries: any[] = [];
	const handlers: Record<string, any> = {};
	const flagOpts: Record<string, any> = {};
	let commandHandler: any;
	const flags = opts.flags ?? {};
	const pi: any = {
		registerFlag: (n: string, o: any) => { calls.push(`registerFlag:${n}`); flagOpts[n] = o; },
		getFlag: (n: string) => flags[n],
		registerCommand: (n: string, o: any) => { calls.push(`registerCommand:${n}`); commandHandler = o.handler; },
		on: (ev: string, h: any) => { handlers[ev] = h; },
		setModel: async (m: any) => { calls.push(`setModel:${m.provider}/${m.id}`); return opts.setModelResult ?? true; },
		setThinkingLevel: (l: string) => calls.push(`setThinkingLevel:${l}`),
		setActiveTools: (t: string[]) => calls.push(`setActiveTools:${t.join(",")}`),
		getActiveTools: () => opts.activeTools ?? ["read", "bash", "edit", "write", "grep", "find", "ls"],
		appendEntry: (customType: string, data?: any) => { entries.push({ type: "custom", customType, data }); },
		getAllTools: () => [],
		getThinkingLevel: () => "medium",
	};
	if (opts.noAppendEntry) delete pi.appendEntry;
	const notifications: any[] = [];
	const statuses: any[] = [];
	const ctx: any = {
		cwd: opts.cwd ?? "/nonexistent-cwd-that-must-not-be-searched",
		ui: {
			notify: (msg: string, kind: string) => notifications.push({ msg, kind }),
			setStatus: (k: string, t: string) => { statuses.push([k, t]); calls.push(`setStatus:${k}:${t}`); },
		},
		modelRegistry: {
			find: (p: string, id: string) => {
				if ("findResult" in opts) return opts.findResult;
				return { provider: p, id };
			},
		},
		...(opts.sessionManager ? { sessionManager: opts.sessionManager } : {}),
	};
	profileExtension(pi);
	calls.length = 0; // registration noise
	return { pi, ctx, handlers, calls, notifications, statuses, flagOpts, entries, getCommand: () => commandHandler };
}
const setters = (calls: string[]) => calls.filter((c) => /^(setModel|setThinkingLevel|setActiveTools|setStatus)/.test(c));
// Pins live in agents/<role>.md (single source); tests read them instead of hardcoding.
function pinnedModels(role: string) {
	const text = readFileSync(join(resolveAgentsDir()!, `${role}.md`), "utf8");
	const line = text.match(/^models:\s*(.+)$/m)![1].trim();
	return line.split(",").map((s) => s.trim()).filter(Boolean).map((raw) => {
		const m = parseModel(raw);
		return { ref: `${m.provider}/${m.id}`, level: m.level };
	});
}
function pinnedModel(role: string) { return pinnedModels(role)[0]; }
function pinnedModelsLine(role: string): string {
	const text = readFileSync(join(resolveAgentsDir()!, `${role}.md`), "utf8");
	return text.match(/^models:\s*(.+)$/m)![1].trim();
}
function frontmatterLine(role: string, key: string): string | undefined {
	const lines = readFileSync(join(resolveAgentsDir()!, `${role}.md`), "utf8").split("\n");
	if (lines[0]?.trim() !== "---") return undefined;
	const close = lines.findIndex((l, i) => i > 0 && l.trim() === "---");
	return lines.slice(1, close).find((l) => l.startsWith(`${key}:`));
}
const listOf = (line: string) => line.replace(/^[^:]+:\s*/, "").split(",").map((s) => s.trim()).filter(Boolean);

// The single source of truth this slice ships: explicit per-role tools.
const EXPECTED_TOOLS: Record<string, string[]> = {
	angel: ["read", "bash", "edit", "write", "question", "web-search"],
	foreman: ["read", "bash", "write", "grep", "find", "ls"],
	planner: ["read", "bash", "write", "grep", "find", "ls"],
	researcher: ["read", "bash", "write", "grep", "find", "ls", "web-search"],
	reviewer: ["read", "bash", "write", "grep", "find", "ls"],
	scout: ["read", "bash", "write", "grep", "find", "ls"],
	worker: ["read", "bash", "edit", "write", "grep", "find", "ls"],
};
const AVAILABLE = "angel, foreman, planner, researcher, reviewer, scout, worker";
// persistent: is read by Python paths.persistent_of (strict), ignored by profile.ts.
const EXPECTED_PERSISTENT: Record<string, string> = {
	angel: "persistent: false",
	foreman: "persistent: true",
	planner: "persistent: false",
	researcher: "persistent: false",
	reviewer: "persistent: false",
	scout: "persistent: false",
	worker: "persistent: true",
};

describe("helpers", () => {
	test("constants pinned", () => {
		expect(ROLES).toEqual(["angel", "foreman", "planner", "researcher", "reviewer", "scout", "worker"]);
	});
	test("parseModel plain => medium, :level, legacy #", () => {
		expect(parseModel("opencode-go/muse-ember-1.1-free")).toEqual({ provider: "opencode-go", id: "muse-ember-1.1-free", level: "medium" });
		expect(parseModel("opencode-go/deepseek-v4.1-flash:max")).toEqual({ provider: "opencode-go", id: "deepseek-v4.1-flash", level: "max" });
		expect(parseModel("prov/mod#high")).toEqual({ provider: "prov", id: "mod", level: "high" });
	});
	test("parseModel rejects bad", () => {
		for (const b of ["", "noslash", "prov/", "/mod", "prov/mod:", "prov/mod#", "prov/mod:bogus", "prov/mod:high:extra", "a b/c", "prov/mod#high:x"]) {
			expect(() => parseModel(b)).toThrow();
		}
	});
	test("stripFrontmatter", () => {
		expect(stripFrontmatter("---\nmodels: x/y\n---\n\n\nBody line\n")).toBe("Body line\n");
		expect(stripFrontmatter("no frontmatter\nbody")).toBe("no frontmatter\nbody");
		expect(stripFrontmatter("\n\nhello")).toBe("hello");
	});
	test("toolsForRole filters declared to active, preserving declared order", () => {
		const active = ["read", "bash", "edit", "write", "grep", "find", "ls"];
		expect(toolsForRole(active, ["bash", "read"])).toEqual(["bash", "read"]);
		expect(toolsForRole(active, ["read", "question", "bogus"])).toEqual(["read"]);
		expect(toolsForRole(["read", "question"], ["read", "question"])).toEqual(["read", "question"]);
	});
	test("toolsForRole: empty declared or empty active => []", () => {
		const active = ["read", "bash", "edit", "write", "grep", "find", "ls"];
		expect(toolsForRole(active, [])).toEqual([]);
		expect(toolsForRole([], ["read", "bash"])).toEqual([]);
	});
	test("agentsDirCandidates env first, resolve finds real dir", () => {
		process.env.ORQ_AGENTS_DIR = "/tmp/some-custom-agents";
		expect(agentsDirCandidates()[0]).toBe("/tmp/some-custom-agents");
		delete process.env.ORQ_AGENTS_DIR;
		const dir = resolveAgentsDir();
		expect(dir).toBeTruthy();
		expect(dir!.endsWith("agents")).toBe(true);
		expect(existsSync(join(dir!, "worker.md"))).toBe(true);
	});
	test("factory registers profile flags with defaults", () => {
		const h = makeHarness();
		expect(h.flagOpts.profile.default).toBe("angel");
		expect(h.flagOpts["profile-keep-model"].default).toBe(false);
	});
});

describe("(a) --profile worker applies", () => {
	test("session_start ordered setters, status, body append", async () => {
		const w = pinnedModel("worker");
		const h = makeHarness({ flags: { profile: "worker" } });
		await h.handlers.session_start({}, h.ctx);
		expect(h.calls).toEqual([
			`setModel:${w.ref}`,
			`setThinkingLevel:${w.level}`,
			"setActiveTools:read,bash,edit,write,grep,find,ls",
			"setStatus:profile:profile: worker",
		]);
		expect(h.statuses).toEqual([["profile", "profile: worker"]]);
		expect(h.notifications).toEqual([]);
		const out = h.handlers.before_agent_start({ systemPrompt: "BASE" });
		expect(out.systemPrompt.startsWith("BASE\n\nYou are the worker")).toBe(true);
	});
	test("no-profile session_start => no setters, no setStatus", async () => {
		const h = makeHarness({ flags: {} });
		await h.handlers.session_start({}, h.ctx);
		expect(setters(h.calls)).toEqual([]);
		expect(h.statuses).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" })).toBeUndefined();
	});
});

describe("(b) /profile command", () => {
	test("planner switches; no-arg info; bogus zero-mutation", async () => {
		const h = makeHarness({ flags: { profile: "worker" }, activeTools: ["read", "bash", "edit", "write", "grep", "find", "ls"] });
		await h.handlers.session_start({}, h.ctx);
		h.calls.length = 0; h.notifications.length = 0;
		const p = pinnedModel("planner");
		await h.getCommand()("planner", h.ctx);
		expect(h.calls).toEqual([
			`setModel:${p.ref}`,
			`setThinkingLevel:${p.level}`,
			"setActiveTools:read,bash,write,grep,find,ls",
			"setStatus:profile:profile: planner",
		]);
		const out = h.handlers.before_agent_start({ systemPrompt: "BASE" });
		expect(out.systemPrompt.startsWith("BASE\n\nYou are the planner")).toBe(true);
		// no-arg info
		h.calls.length = 0; h.notifications.length = 0;
		await h.getCommand()("", h.ctx);
		expect(h.notifications).toEqual([{
			msg: `profile: active planner; available: ${AVAILABLE}`, kind: "info",
		}]);
		expect(setters(h.calls)).toEqual([]);
		// bogus after prior good: error + zero setters, prior status/body untouched
		h.calls.length = 0; h.notifications.length = 0; const stBefore = [...h.statuses];
		await h.getCommand()("bogus", h.ctx);
		expect(h.notifications).toEqual([{
			msg: `profile: unknown role "bogus" (available: ${AVAILABLE})`, kind: "error",
		}]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.statuses).toEqual(stBefore);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt).toContain("You are the planner");
	});
});

describe("(c) failure cases: error + zero mutation after prior good apply", () => {
	async function priorGood(h: ReturnType<typeof makeHarness>) {
		await h.getCommand()("worker", h.ctx);
		h.calls.length = 0; h.notifications.length = 0;
	}
	test("unknown role", async () => {
		const h = makeHarness({});
		await priorGood(h);
		await h.getCommand()("nope", h.ctx);
		expect(h.notifications[0].kind).toBe("error");
		expect(setters(h.calls)).toEqual([]);
	});
	test("cannot locate agents dir via ORQ_AGENTS_DIR=/nonexistent", async () => {
		process.env.ORQ_AGENTS_DIR = "/nonexistent/orq-agents-dir";
		const h = makeHarness({});
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: cannot locate agents dir", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "B" })).toBeUndefined();
	});
	test("missing file via ORQ_AGENTS_DIR empty temp", async () => {
		const empty = mkdtempSync(join(tmpdir(), "orq-empty-agents-"));
		tempDirs.push(empty);
		process.env.ORQ_AGENTS_DIR = empty;
		const h = makeHarness({});
		// prior good cannot happen with env overridden before creation from same dir;
		// apply worker first is impossible, so: zero setters + exact error is the pin here,
		// and prior-state-untouched is covered by unknown/find/setModel cases below.
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: missing agents/worker.md", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "B" })).toBeUndefined();
	});
	test("find undefined", async () => {
		const h = makeHarness({ findResult: undefined });
		// need prior good: use keep-model session_start as prior (find not consulted; keep-model is session_start-only), then unset flag for failing /profile call
		h.pi.getFlag = (n: string) => n === "profile" ? "worker" : n === "profile-keep-model" ? true : undefined;
		await h.handlers.session_start({}, h.ctx);
		h.calls.length = 0; h.notifications.length = 0;
		h.pi.getFlag = () => undefined;
		await h.getCommand()("planner", h.ctx);
		expect(h.notifications).toEqual([{ msg: `profile: no model available from models: ${pinnedModelsLine("planner")}`, kind: "error" }]);
		expect(h.calls).toEqual([]); // find is not a setter; zero setters recorded
		expect(h.handlers.before_agent_start({ systemPrompt: "B" }).systemPrompt).toContain("You are the worker");
	});
	test("setModel false", async () => {
		// Assumption (extensions.md:1971): Pi setModel false means auth not configured, with no model state change; the mock only records calls, so zero later setters pins the rest.
		const h = makeHarness({ setModelResult: false });
		h.pi.getFlag = (n: string) => n === "profile" ? "worker" : n === "profile-keep-model" ? true : undefined;
		await h.handlers.session_start({}, h.ctx);
		h.calls.length = 0; h.notifications.length = 0;
		h.pi.getFlag = () => undefined;
		await h.getCommand()("planner", h.ctx);
		expect(h.notifications).toEqual([{ msg: `profile: no model available from models: ${pinnedModelsLine("planner")}`, kind: "error" }]);
		// only the failed setModel attempt; no setThinkingLevel/setActiveTools/setStatus
		expect(h.calls).toEqual([`setModel:${pinnedModel("planner").ref}`]);
		expect(h.handlers.before_agent_start({ systemPrompt: "B" }).systemPrompt).toContain("You are the worker");
	});
});

describe("(d) keep-model", () => {
	test("skips setModel/setThinkingLevel, applies tools/status/body", async () => {
		const h = makeHarness({ flags: { profile: "planner", "profile-keep-model": true }, findResult: undefined });
		await h.handlers.session_start({}, h.ctx);
		expect(h.calls).toEqual([
			"setActiveTools:read,bash,write,grep,find,ls",
			"setStatus:profile:profile: planner",
		]);
		expect(h.notifications).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt.startsWith("BASE\n\nYou are the planner")).toBe(true);
	});
	test("/profile under keep-model applies pin (keep-model is session_start-only)", async () => {
		const h = makeHarness({ flags: { profile: "worker", "profile-keep-model": true } });
		await h.handlers.session_start({}, h.ctx);
		expect(h.calls).toEqual([
			"setActiveTools:read,bash,edit,write,grep,find,ls",
			"setStatus:profile:profile: worker",
		]);
		h.calls.length = 0; h.notifications.length = 0;
		const p = pinnedModel("planner");
		await h.getCommand()("planner", h.ctx);
		expect(h.calls).toEqual([
			`setModel:${p.ref}`,
			`setThinkingLevel:${p.level}`,
			"setActiveTools:read,bash,write,grep,find,ls",
			"setStatus:profile:profile: planner",
		]);
		expect(h.notifications).toEqual([]);
	});
});

describe("(e) tools: frontmatter", () => {
	const tempWorker = (content: string, activeTools = ["read", "bash", "edit", "write", "grep", "find", "ls", "question"]) => {
		const dir = mkdtempSync(join(tmpdir(), "orq-tools-agents-"));
		tempDirs.push(dir);
		writeFileSync(join(dir, "worker.md"), content);
		process.env.ORQ_AGENTS_DIR = dir;
		return makeHarness({ activeTools });
	};
	const header = "---\nmodels: opencode-go/muse-ember-1.1-free:max\n";
	test("temp agents dir: tools line drives setActiveTools order", async () => {
		const h = tempWorker(`${header}tools: read,question,bash\n---\n\nYou are the worker (temp).\n`);
		await h.getCommand()("worker", h.ctx);
		expect(h.calls).toEqual([
			"setModel:opencode-go/muse-ember-1.1-free",
			"setThinkingLevel:max",
			"setActiveTools:read,question,bash",
			"setStatus:profile:profile: worker",
		]);
		expect(h.notifications).toEqual([]);
	});
	test("tools names whitespace trimmed", async () => {
		const h = tempWorker(`${header}tools: read , question , bash\n---\n\nYou are the worker (temp).\n`);
		await h.getCommand()("worker", h.ctx);
		expect(h.calls).toEqual([
			"setModel:opencode-go/muse-ember-1.1-free",
			"setThinkingLevel:max",
			"setActiveTools:read,question,bash",
			"setStatus:profile:profile: worker",
		]);
		expect(h.notifications).toEqual([]);
	});
	test("empty/whitespace-only tools line is a load error, zero setters", async () => {
		for (const toolsLine of ["tools:", "tools:  "]) {
			const h = tempWorker(`${header}${toolsLine}\n---\n\nYou are the worker (temp).\n`);
			await h.getCommand()("worker", h.ctx);
			expect(h.notifications).toEqual([{ msg: "profile: empty tools: line in agents/worker.md", kind: "error" }]);
			expect(setters(h.calls)).toEqual([]);
		}
	});
	test("missing tools line is a load error, zero setters (body tools: line ignored)", async () => {
		const h = tempWorker(`${header}---\n\ntools: read\nYou are the worker (temp).\n`);
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: no tools: line in agents/worker.md", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
	});
	test("all-unknown tools line errors before setModel", async () => {
		const h = tempWorker(`${header}tools: bogus,nope\n---\n\nYou are the worker (temp).\n`);
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: no usable tools in agents/worker.md", kind: "error" }]);
		expect(h.calls.some((c) => c.startsWith("setModel:"))).toBe(false);
		expect(setters(h.calls)).toEqual([]);
	});
	test("body models: line ignored when frontmatter has none -> no models error", async () => {
		const h = tempWorker("---\ntools: read\n---\n\nmodels: opencode-go/muse-ember-1.1-free:max\nYou are the worker (temp).\n");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: no models: line in agents/worker.md", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
	});
});

describe("(g) skills: frontmatter", () => {
	const header = "---\nmodels: opencode-go/muse-ember-1.1-free:max\n";
	const tempWorker = (skillsLine: string | undefined, activeTools?: string[]) => {
		const dir = mkdtempSync(join(tmpdir(), "orq-skills-agents-"));
		tempDirs.push(dir);
		const fm = `${header}tools: read,bash\n${skillsLine === undefined ? "" : `${skillsLine}\n`}`;
		writeFileSync(join(dir, "worker.md"), `${fm}---\n\nPROFILE BODY`);
		process.env.ORQ_AGENTS_DIR = dir;
		return makeHarness({ activeTools });
	};
	const tempSkills = (skills: Record<string, string>) => {
		const dir = mkdtempSync(join(tmpdir(), "orq-skills-dir-"));
		tempDirs.push(dir);
		for (const [name, content] of Object.entries(skills)) {
			mkdirSync(join(dir, name), { recursive: true });
			writeFileSync(join(dir, name, "SKILL.md"), content);
		}
		process.env.ORQ_SKILLS_DIR = dir;
		return dir;
	};
	const alpha = "---\nname: alpha\ndescription: A\n---\n\nALPHA";
	const beta = "---\nname: beta\ndescription: B\n---\n\nBETA";
	const SETTERS = [
		"setModel:opencode-go/muse-ember-1.1-free",
		"setThinkingLevel:max",
		"setActiveTools:read,bash",
		"setStatus:profile:profile: worker",
	];

	test("skillsDirCandidates env authoritative, else cwd then home", () => {
		process.env.ORQ_SKILLS_DIR = "/tmp/x";
		expect(skillsDirCandidates()).toEqual(["/tmp/x"]);
		delete process.env.ORQ_SKILLS_DIR;
		expect(skillsDirCandidates()).toEqual([
			join(process.cwd(), ".agents", "skills"),
			join(process.env.HOME || homedir(), ".agents", "skills"),
		]);
	});
	test("resolveSkillFile reads candidates in order; missing => undefined", () => {
		const dir = tempSkills({ alpha });
		expect(resolveSkillFile("alpha")).toBe(join(dir, "alpha", "SKILL.md"));
		expect(resolveSkillFile("nope")).toBeUndefined();
		mkdirSync(join(dir, "weird", "SKILL.md"), { recursive: true });
		expect(resolveSkillFile("weird")).toBeUndefined(); // a directory is not a file
	});
	test("exact prompt: profile body then skill bodies in declared order", async () => {
		tempSkills({ alpha, beta });
		const h = tempWorker("skills: alpha, beta");
		await h.getCommand()("worker", h.ctx);
		expect(h.calls).toEqual(SETTERS);
		expect(h.notifications).toEqual([]);
		const out = h.handlers.before_agent_start({ systemPrompt: "BASE" });
		expect(out.systemPrompt).toBe("BASE\n\nPROFILE BODY\n\nALPHA\n\nBETA");
		expect(out.systemPrompt).not.toContain("name: alpha");
	});
	test("skills names trimmed and deduped in declared order", async () => {
		tempSkills({ alpha, beta });
		const h = tempWorker("skills:  alpha , alpha , beta  ");
		await h.getCommand()("worker", h.ctx);
		const prompt = h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt;
		expect(prompt).toBe("BASE\n\nPROFILE BODY\n\nALPHA\n\nBETA");
		expect(prompt.split("ALPHA")).toHaveLength(2);
	});
	test("absent skills: line applies with no skill body", async () => {
		const h = tempWorker(undefined);
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt).toBe("BASE\n\nPROFILE BODY");
	});
	test("frontmatter-only skill body appends nothing", async () => {
		tempSkills({ empty: "---\nname: empty\ndescription: E\n---\n" });
		const h = tempWorker("skills: empty");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt).toBe("BASE\n\nPROFILE BODY");
	});
	test("unreadable skill is a load error, zero setters", async () => {
		if (process.getuid?.() === 0) return; // root can read mode-000 files
		const dir = tempSkills({ locked: alpha });
		const file = join(dir, "locked", "SKILL.md");
		chmodSync(file, 0o000);
		const h = tempWorker("skills: locked");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: cannot read skill: locked", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		chmodSync(file, 0o644); // let afterEach clean up
	});
	test("empty/whitespace-only skills line is a load error, zero setters", async () => {
		for (const line of ["skills:", "skills:  "]) {
			const h = tempWorker(line);
			await h.getCommand()("worker", h.ctx);
			expect(h.notifications).toEqual([{ msg: "profile: empty skills: line in agents/worker.md", kind: "error" }]);
			expect(setters(h.calls)).toEqual([]);
		}
	});
	test("bad skill name is a load error, zero setters", async () => {
		const h = tempWorker("skills: ../evil");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: 'profile: bad skill name "../evil" in agents/worker.md', kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
	});
	test("missing skill is a load error, zero setters, no prompt", async () => {
		tempSkills({});
		const h = tempWorker("skills: nope");
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: skill not found: nope", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" })).toBeUndefined();
	});
	test("missing skill after a good apply keeps the prior prompt and status", async () => {
		tempSkills({ alpha });
		const h = tempWorker("skills: alpha");
		await h.getCommand()("worker", h.ctx);
		const prompt = h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt;
		expect(prompt).toBe("BASE\n\nPROFILE BODY\n\nALPHA");
		h.calls.length = 0; h.notifications.length = 0; const stBefore = [...h.statuses];
		writeFileSync(join(process.env.ORQ_AGENTS_DIR!, "worker.md"), `${header}tools: read,bash\nskills: nope\n---\n\nPROFILE BODY`);
		tempSkills({}); // switch to an empty skills dir
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: skill not found: nope", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.statuses).toEqual(stBefore);
		expect(h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt).toBe(prompt);
	});
});

describe("(h) duplicate profile extension in one load", () => {
	const extPath = fileURLToPath(new URL("../extensions/profile.ts", import.meta.url));
	const savedArgv = process.argv;
	afterEach(() => { process.argv = savedArgv; });

	test("reload: a second load with no explicit argv still registers", () => {
		const h1 = makeHarness();
		const h2 = makeHarness();
		for (const h of [h1, h2]) {
			expect(h.flagOpts.profile.default).toBe("angel");
			expect(h.getCommand()).toBeDefined();
			expect(Object.keys(h.handlers)).toContain("session_start");
		}
	});
	test("explicit -e copy registers; a discovered copy yields to it", () => {
		const other = mkdtempSync(join(tmpdir(), "orq-argv-ext-"));
		tempDirs.push(other);
		mkdirSync(join(other, "extensions"));
		writeFileSync(join(other, "extensions", "profile.ts"), "// another copy\n");
		process.argv = ["pi", "-e", join(other, "extensions", "profile.ts")];
		const hOther = makeHarness();
		expect(hOther.flagOpts).toEqual({});
		expect(hOther.getCommand()).toBeUndefined();
		expect(Object.keys(hOther.handlers)).toEqual([]);
		for (const explicit of [extPath, `file://${extPath}`]) {
			process.argv = ["pi", "-e", explicit];
			const hSelf = makeHarness();
			expect(hSelf.flagOpts.profile.default).toBe("angel");
			expect(hSelf.getCommand()).toBeDefined();
			expect(Object.keys(hSelf.handlers)).toContain("session_start");
		}
	});
});

describe("(f) real profiles", () => {
	test("every role declares tools matching the map; researcher and angel have web-search", () => {
		for (const role of ROLES) {
			const line = frontmatterLine(role, "tools");
			expect(line).toBeTruthy();
			const declared = listOf(line!);
			expect(declared).toEqual(EXPECTED_TOOLS[role]);
			expect(declared.includes("web-search")).toBe(role === "researcher" || role === "angel");
		}
	});
	test("angel.md stays under the 4 KB file budget", () => {
		const text = readFileSync(join(resolveAgentsDir()!, "angel.md"), "utf8");
		expect(Buffer.byteLength(text, "utf8")).toBeLessThanOrEqual(4096);
	});
	test("every role declares skills: ponytail", () => {
		for (const role of ROLES) expect(frontmatterLine(role, "skills")).toBe("skills: ponytail");
	});
	test("every role declares persistent: true only for foreman/worker", () => {
		for (const role of ROLES) expect(frontmatterLine(role, "persistent")).toBe(EXPECTED_PERSISTENT[role]);
	});
	test("deny-edit roles declare writes:, all roles have write, edit only angel/worker", () => {
		const WRITES = "writes: $OUT/$NAME.md, $OUT/$NAME.progress.md";
		const denyEdit = ["foreman", "planner", "researcher", "reviewer", "scout"];
		for (const role of ROLES) {
			expect(frontmatterLine(role, "writes")).toBe(denyEdit.includes(role) ? WRITES : undefined);
			const tools = listOf(frontmatterLine(role, "tools")!);
			expect(tools.includes("write")).toBe(true);
			expect(tools.includes("edit")).toBe(role === "angel" || role === "worker");
		}
	});
	test("real worker prompt appends the ponytail body after the worker body", async () => {
		const h = makeHarness({});
		await h.getCommand()("worker", h.ctx);
		const prompt = h.handlers.before_agent_start({ systemPrompt: "BASE" }).systemPrompt;
		expect(prompt).toContain("# Ponytail");
		expect(prompt.indexOf("# Ponytail")).toBeGreaterThan(prompt.indexOf("You are the worker"));
	});
	test("researcher applies declared tools in declared order, filtered to active", async () => {
		const h = makeHarness({ activeTools: ["question", "web-search", "ls", "find", "grep", "write", "edit", "bash", "read"] });
		await h.getCommand()("researcher", h.ctx);
		const r = pinnedModel("researcher");
		expect(h.calls).toEqual([
			`setModel:${r.ref}`,
			`setThinkingLevel:${r.level}`,
			"setActiveTools:read,bash,write,grep,find,ls,web-search",
			"setStatus:profile:profile: researcher",
		]);
		expect(h.notifications).toEqual([]);
	});
});

describe("(i) writes: guard", () => {
	const header = "---\nmodels: opencode-go/muse-ember-1.1-free:max\n";
	const tempProfile = (role: string, fm: string, cwd?: string) => {
		const dir = mkdtempSync(join(tmpdir(), "orq-writes-agents-"));
		tempDirs.push(dir);
		writeFileSync(join(dir, `${role}.md`), `${header}${fm}---\n\nYou are the ${role} (temp).\n`);
		process.env.ORQ_AGENTS_DIR = dir;
		return makeHarness({ cwd: cwd ?? dir, activeTools: ["read", "bash", "write", "grep", "find", "ls"] });
	};
	const withArgv = async <T>(argv: string[], fn: () => T | Promise<T>): Promise<T> => {
		const saved = process.argv;
		process.argv = argv;
		try { return await fn(); } finally { process.argv = saved; }
	};
	// A restricted planner applied with --name planner-ordofix, OUT under a temp root.
	const restricted = async (argv = ["pi", "--name", "planner-ordofix"], cwd?: string) => {
		const tmp = mkdtempSync(join(tmpdir(), "orq-writes-out-"));
		tempDirs.push(tmp);
		process.env.ORDO_PI_TMP = tmp;
		const h = tempProfile("planner", "tools: read,bash,write\nwrites: $OUT/$NAME.md, $OUT/$NAME.progress.md\n", cwd ?? tmp);
		await withArgv(argv, () => h.getCommand()("planner", h.ctx));
		expect(h.notifications).toEqual([]);
		return { h, out: join(tmp, "out") };
	};

	test("outDir mirrors paths.py: ORDO_PI_TMP exact root, else tree key", () => {
		const set = (env: Record<string, string | undefined>) => {
			delete process.env.ORDO_PI_TMP;
			delete process.env.HERDR_WORKSPACE_ID;
			delete process.env.HERDR_PANE_ID;
			for (const [k, v] of Object.entries(env)) if (v !== undefined) process.env[k] = v;
		};
		set({ ORDO_PI_TMP: "/tmp/x" });
		expect(outDir()).toBe("/tmp/x/out");
		set({ ORDO_PI_TMP: "/tmp/x", HERDR_WORKSPACE_ID: "w9" });
		expect(outDir()).toBe("/tmp/x/out");
		set({ HERDR_WORKSPACE_ID: "w9" });
		expect(outDir()).toBe(join(homedir(), ".local/state/ordo", "trees", "w9", "out"));
		set({ HERDR_PANE_ID: "w3:p1" });
		expect(outDir()).toBe(join(homedir(), ".local/state/ordo", "trees", "w3", "out"));
		set({});
		expect(outDir()).toBe(join(homedir(), ".local/state/ordo", "trees", "unscoped", "out"));
		set({ HERDR_WORKSPACE_ID: " w 9.. " });
		expect(outDir()).toBe(join(homedir(), ".local/state/ordo", "trees", "w_9", "out"));
		set({ ORDO_PI_TMP: "~/x" });
		expect(outDir()).toBe(join(homedir(), "x", "out"));
	});

	test("globMatch: anchored, * never crosses /, ** does, metachars literal", () => {
		expect(globMatch("/out/planner-*.md", "/out/planner-a.md")).toBe(true);
		expect(globMatch("/out/planner-*.md", "/out/x/planner-a.md")).toBe(false);
		expect(globMatch("/out/**/planner.md", "/out/x/y/planner.md")).toBe(true);
		expect(globMatch("/out/a.md", "/out/a.md.bak")).toBe(false);
		expect(globMatch("/out/a.md", "x/out/a.md")).toBe(false);
		expect(globMatch("/out/a.md", "/out/aXmd")).toBe(false);
		expect(globMatch("/out/a+b.md", "/out/a+b.md")).toBe(true);
		expect(globMatch("/out/a[1].md", "/out/a1.md")).toBe(false);
	});

	test("$NAME from argv --name; fallback <role>-* still confined", async () => {
		const { h, out } = await restricted();
		const write = (path: string) => h.handlers.tool_call({ toolName: "write", input: { path } }, h.ctx);
		expect(write(join(out, "planner-ordofix.md"))).toBeUndefined();
		expect(write(join(out, "planner-other.md"))?.block).toBe(true);
		expect(write(join(out, "planner-ordofix.prev.md"))?.block).toBe(true);
		expect(expandWrites(["$OUT/$NAME.md"], "/o", "planner-x")).toEqual(["/o/planner-x.md"]);
		expect(agentNameFromArgv(["pi", "--name=planner-x"], "planner")).toBe("planner-x");
		expect(agentNameFromArgv(["pi", "--name", "worker-x"], "planner")).toBe("planner-*");
		expect(agentNameFromArgv(["pi", "--name", "planner-*"], "planner")).toBe("planner-*");
		expect(agentNameFromArgv(["pi", "--name", "planner-a b"], "planner")).toBe("planner-*");
		expect(agentNameFromArgv(["pi", "--name", "planner-a_b.c"], "planner")).toBe("planner-a_b.c");
		const fallback = await restricted(["pi"]);
		expect(fallback.h.handlers.tool_call({ toolName: "write", input: { path: join(fallback.out, "planner-any.md") } }, fallback.h.ctx)).toBeUndefined();
	});

	test("empty writes: line is a load error; absent writes is unrestricted; failed apply keeps last good", async () => {
		const { h, out } = await restricted();
		const agentsDir = process.env.ORQ_AGENTS_DIR!;
		writeFileSync(join(agentsDir, "planner.md"), `${header}tools: read,bash,write\nwrites:  \n---\n\nYou are the planner (bad).\n`);
		h.calls.length = 0; h.notifications.length = 0;
		await h.getCommand()("planner", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: empty writes: line in agents/planner.md", kind: "error" }]);
		expect(setters(h.calls)).toEqual([]);
		expect(h.handlers.tool_call({ toolName: "write", input: { path: join(out, "planner-ordofix.md") } }, h.ctx)).toBeUndefined();
		expect(h.handlers.tool_call({ toolName: "write", input: { path: "/tmp/x.md" } }, h.ctx)?.block).toBe(true);
		const free = tempProfile("worker", "tools: read,bash,write\n");
		await free.getCommand()("worker", free.ctx);
		expect(free.notifications).toEqual([]);
		expect(free.handlers.tool_call({ toolName: "write", input: { path: "/anywhere/x" } }, free.ctx)).toBeUndefined();
		expect(free.handlers.tool_call({ toolName: "bash", input: { command: "rm -rf /tmp/x" } }, free.ctx)).toBeUndefined();
	});

	test("write/edit tool_call: allow-list, @ prefix, cwd resolution, missing path", async () => {
		const { h, out } = await restricted();
		const tw = (path: any, toolName = "write") => h.handlers.tool_call({ toolName, input: path === undefined ? {} : { path } }, h.ctx);
		expect(tw(join(out, "planner-ordofix.md"))).toBeUndefined();
		expect(tw(`@${join(out, "planner-ordofix.progress.md")}`)).toBeUndefined();
		expect(tw("out/planner-ordofix.md")).toBeUndefined(); // relative resolves against ctx.cwd
		for (const bad of ["/tmp/x.md", "../briefs/a.md", "out/a.md"]) {
			const r = tw(bad);
			expect(r.block).toBe(true);
			expect(r.reason).toContain("planner");
			expect(r.reason).toContain(join(out, "planner-ordofix.md"));
		}
		const globs = `${join(out, "planner-ordofix.md")}, ${join(out, "planner-ordofix.progress.md")}`;
		expect(tw("/tmp/x.md").reason).toBe(`writes: planner may only write ${globs}; blocked write /tmp/x.md`);
		expect(tw(undefined).block).toBe(true);
		expect(tw(join(out, "planner-ordofix.md"), "edit")).toBeUndefined();
		const r = tw("/tmp/x.md", "edit");
		expect(r.block).toBe(true);
		expect(r.reason).toContain("blocked edit /tmp/x.md");
	});

	test("bash tool_call table: report/progress writes pass, other writes block", async () => {
		const { h, out } = await restricted();
		const bash = (command: string) => h.handlers.tool_call({ toolName: "bash", input: { command } }, h.ctx);
		const report = join(out, "planner-ordofix.md");
		const progress = join(out, "planner-ordofix.progress.md");
		const allowed = [
			`tee ${report} <<'EOF'\nrm -rf /\n> /etc/passwd\nEOF`,
			`tee ${report} 2>&1`,
			`rm ${progress} 2>/dev/null`,
			`tee ${report} >&/dev/null`,
			`echo ok > ${progress}`,
			`echo ok >> ${report}`,
			"ls >/dev/null",
			"git status 2>&1",
			`cp /tmp/a ${report}`,
			`cp -t ${out} ${report}`,
			`mv --target-directory=${out} ${report}`,
			`rm ${progress}`,
			`truncate -s 0 ${report}`,
			`cat <<EOF > ${report}\nhi\nEOF`,
			`tee ${report} <<-'EOF'\n\trm -rf /\n\tEOF`,
			`cat <<A <<B > ${report}\nfirst\nA\nsecond\nB`,
			"python3 scripts/orq.py brief worker slug <<'EOF'\nbody\nEOF",
			"rg -n 'a > b' SKILL.md",
			"[[ a > b ]]",
			"[[ a = a ]]",
			"(( x > 0 ))",
			"(( 1 ))",
			"echo hi # > /tmp/x",
		];
		for (const command of allowed) expect({ command, result: bash(command) }).toEqual({ command, result: undefined });
		const blocked = [
			"echo x > /tmp/x",
			"echo x >> /tmp/x",
			"echo x | tee /tmp/x",
			"rm -rf /tmp/x",
			"mv /tmp/a /tmp/b",
			`mv ${report} /tmp/x`,
			"cp /tmp/a /tmp/b",
			`cp -t /tmp/x ${report}`,
			`cp -t/tmp/x ${report}`,
			`mv -t/tmp/x ${report}`,
			`cp -ft /tmp/x ${report}`,
			`cp --target-directory=/tmp/x ${report}`,
			`mv --target-directory=/tmp/x ${report}`,
			`sed -i s/a/b/ ${report}`,
			`sed -ri s/a/b/ ${report}`,
			"dd if=/dev/zero of=/tmp/x",
			"truncate -s 0 /tmp/x",
			"echo x > $DIR/x",
			`tee /tmp/a ${report}`,
			"echo x >&/tmp/x",
			"echo $((1 << 2))\nrm -rf /tmp/x",
			"[[ a = a ]] > /tmp/x",
			"(( 1 )) > /tmp/x",
			"rm 2 >/dev/null",
		];
		for (const command of blocked) {
			const r = bash(command);
			expect({ command, block: r?.block }).toEqual({ command, block: true });
			expect(r.reason).toContain("writes: planner may only write");
		}
		expect(bash(`sed -i s/a/b/ ${report}`).reason).toContain("sed -i");
		expect(bash("echo x > $DIR/x").reason).toContain("unresolved target $DIR/x");
		expect(bash("echo x > /tmp/x").reason).toContain("write to /tmp/x");
		expect(bash(`tee /tmp/a ${report}`).reason).toContain("write to /tmp/a");
		expect(h.handlers.tool_call({ toolName: "read", input: { path: "/tmp/x" } }, h.ctx)).toBeUndefined();
		expect(h.handlers.tool_call({ toolName: "grep", input: { pattern: "x" } }, h.ctx)).toBeUndefined();
		const ok = bashWriteViolation(`echo x > ${report}`, [report], "/");
		expect(ok).toBeUndefined();
		expect(bashWriteViolation("rm -rf /tmp/x", [report], "/")).toBe("write to /tmp/x");
	});

	test("real angel and worker profiles are unrestricted", async () => {
		for (const role of ["angel", "worker"]) {
			const h = makeHarness({});
			await h.getCommand()(role, h.ctx);
			expect(h.notifications).toEqual([]);
			expect(h.handlers.tool_call({ toolName: "write", input: { path: "/tmp/any" } }, h.ctx)).toBeUndefined();
			expect(h.handlers.tool_call({ toolName: "bash", input: { command: "rm -rf /tmp/x" } }, h.ctx)).toBeUndefined();
		}
	});
});

describe("(j) models: list", () => {
	const tempModels = (modelsLine: string) => {
		const dir = mkdtempSync(join(tmpdir(), "orq-models-agents-"));
		tempDirs.push(dir);
		writeFileSync(join(dir, "worker.md"), `---\n${modelsLine}\ntools: read\n---\n\nYou are the worker (temp).\n`);
		process.env.ORQ_AGENTS_DIR = dir;
		return makeHarness({});
	};
	test("models list: registry miss and setModel false fall through; first success wins", async () => {
		const h = tempModels("models: prov/one:low, prov/two:max, prov/three:minimal");
		h.ctx.modelRegistry.find = (p: string, id: string) => `${p}/${id}` === "prov/one" ? undefined : { provider: p, id };
		h.pi.setModel = async (m: any) => {
			h.calls.push(`setModel:${m.provider}/${m.id}`);
			return `${m.provider}/${m.id}` !== "prov/two";
		};
		await h.getCommand()("worker", h.ctx);
		expect(h.calls).toEqual([
			"setModel:prov/two", "setModel:prov/three", "setThinkingLevel:minimal",
			"setActiveTools:read", "setStatus:profile:profile: worker",
		]);
		expect(h.notifications).toEqual([]);
		const ok = tempModels("models: prov/one:low, prov/two:max");
		await ok.getCommand()("worker", ok.ctx);
		expect(ok.calls).toEqual([
			"setModel:prov/one", "setThinkingLevel:low", "setActiveTools:read", "setStatus:profile:profile: worker",
		]);
	});
	test("models list: all entries fail -> one error naming the list, zero other setters", async () => {
		const h = tempModels("models: prov/one:low, prov/two:max");
		h.pi.setModel = async (m: any) => { h.calls.push(`setModel:${m.provider}/${m.id}`); return false; };
		await h.getCommand()("worker", h.ctx);
		expect(h.notifications).toEqual([{ msg: "profile: no model available from models: prov/one:low, prov/two:max", kind: "error" }]);
		expect(h.calls).toEqual(["setModel:prov/one", "setModel:prov/two"]);
	});
	test("models list: empty line and empty/malformed entries are load errors before setters", async () => {
		for (const [line, expected] of [
			["models:", "profile: empty models: line in agents/worker.md"],
			["models: prov/one:low, ", "profile: bad models: line in agents/worker.md"],
			["models: bad", "profile: bad models: line in agents/worker.md"],
		] as const) {
			const h = tempModels(line);
			await h.getCommand()("worker", h.ctx);
			expect(h.notifications).toEqual([{ msg: expected, kind: "error" }]);
			expect(setters(h.calls)).toEqual([]);
		}
	});
});

describe("(k) role persistence and restore", () => {
	const withSession = (branch: any[] = []) => ({
		getBranch: () => branch,
		getEntries: () => branch,
		getSessionFile: () => "/tmp/ordo-test-session.jsonl",
	});
	const roleEntry = (role: string) => ({ type: "custom", customType: "ordo-profile", data: { role } });

	test("explicit --profile worker argv persists role once", async () => {
		process.argv = ["pi", "--profile", "worker"];
		const branch: any[] = [];
		const h = makeHarness({ flags: { profile: "angel" }, sessionManager: withSession(branch) });
		await h.handlers.session_start({}, h.ctx);
		expect(h.entries).toEqual([roleEntry("worker")]);
		expect(h.statuses).toEqual([["profile", "profile: worker"]]);
	});
	test("restored session with branch entry worker beats default angel flag, no duplicate", async () => {
		process.argv = ["pi"];
		const branch = [roleEntry("worker")];
		const h = makeHarness({ flags: { profile: "angel" }, sessionManager: withSession(branch) });
		await h.handlers.session_start({}, h.ctx);
		const w = pinnedModel("worker");
		expect(h.calls).toEqual([
			`setModel:${w.ref}`,
			`setThinkingLevel:${w.level}`,
			"setActiveTools:read,bash,edit,write,grep,find,ls",
			"setStatus:profile:profile: worker",
		]);
		expect(h.entries).toEqual([]);
		const out = h.handlers.before_agent_start({ systemPrompt: "BASE" });
		expect(out.systemPrompt.startsWith("BASE\n\nYou are the worker")).toBe(true);
	});
	test("explicit --profile=planner overrides stored worker and persists planner", async () => {
		process.argv = ["pi", "--profile=planner"];
		const branch = [roleEntry("worker")];
		const h = makeHarness({ flags: { profile: "angel" }, sessionManager: withSession(branch) });
		await h.handlers.session_start({}, h.ctx);
		expect(h.statuses).toEqual([["profile", "profile: planner"]]);
		expect(h.entries).toEqual([roleEntry("planner")]);
	});
	test("malformed/unknown stored entries ignored and fall back to flag", async () => {
		process.argv = ["pi"];
		const branch = [
			roleEntry("bogus"),
			{ type: "custom", customType: "ordo-profile", data: null },
			{ type: "custom", customType: "other", data: { role: "worker" } },
		];
		const h = makeHarness({ flags: { profile: "planner" }, sessionManager: withSession(branch) });
		await h.handlers.session_start({}, h.ctx);
		expect(h.statuses).toEqual([["profile", "profile: planner"]]);
	});
	test("falsy getSessionFile keeps planner applied but does not persist", async () => {
		process.argv = ["pi", "--profile", "planner"];
		const branch = [roleEntry("worker")];
		const sessionManager = { getBranch: () => branch, getEntries: () => branch, getSessionFile: () => null };
		const h = makeHarness({ flags: { profile: "angel" }, sessionManager });
		await h.handlers.session_start({}, h.ctx);
		const p = pinnedModel("planner");
		expect(h.calls).toEqual([
			`setModel:${p.ref}`,
			`setThinkingLevel:${p.level}`,
			"setActiveTools:read,bash,write,grep,find,ls",
			"setStatus:profile:profile: planner",
		]);
		expect(h.statuses).toEqual([["profile", "profile: planner"]]);
		expect(h.entries).toEqual([]);
	});
	test("missing appendEntry applies --profile worker without persisting", async () => {
		process.argv = ["pi", "--profile", "worker"];
		let sessionReads = 0;
		const sessionManager = {
			getBranch: () => [],
			getEntries: () => [],
			getSessionFile: () => { sessionReads++; return "/tmp/ordo-test-session.jsonl"; },
		};
		const h = makeHarness({ flags: { profile: "angel" }, sessionManager, noAppendEntry: true });
		await h.handlers.session_start({}, h.ctx);
		const w = pinnedModel("worker");
		expect(h.calls).toEqual([
			`setModel:${w.ref}`,
			`setThinkingLevel:${w.level}`,
			"setActiveTools:read,bash,edit,write,grep,find,ls",
			"setStatus:profile:profile: worker",
		]);
		expect(h.statuses).toEqual([["profile", "profile: worker"]]);
		expect(h.notifications).toEqual([]);
		expect(h.entries).toEqual([]);
		// Missing appendEntry returns before the session manager is consulted.
		expect(sessionReads).toBe(0);
	});
	test("/profile planner persists and a failure does not", async () => {
		process.argv = ["pi"];
		const branch = [roleEntry("worker")];
		const h = makeHarness({ flags: { profile: "worker" }, sessionManager: withSession(branch) });
		await h.getCommand()("planner", h.ctx);
		expect(h.entries).toEqual([roleEntry("planner")]);
		await h.getCommand()("bogus", h.ctx);
		expect(h.entries).toEqual([roleEntry("planner")]);
	});
	test("resources_discover advertises sibling SKILL.md only when present", () => {
		const h = makeHarness();
		const discover = h.handlers.resources_discover;
		expect(typeof discover).toBe("function");
		const file = join(resolveAgentsDir()!, "..", "SKILL.md");
		expect(discover()).toEqual({ skillPaths: [file] });
		expect(existsSync(file)).toBe(true);
		const dir = mkdtempSync(join(tmpdir(), "orq-discover-agents-"));
		tempDirs.push(dir);
		process.env.ORQ_AGENTS_DIR = dir;
		expect(discover()).toBeUndefined();
	});
});
