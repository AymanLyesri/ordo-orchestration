import { existsSync, readFileSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

export const ROLES = ["angel", "foreman", "planner", "researcher", "reviewer", "scout", "worker"];
const THINKING_LEVELS = ["off", "minimal", "low", "medium", "high", "xhigh", "max"];

export function stripFrontmatter(text: string): string {
	const lines = text.split("\n");
	if (lines.length && lines[0].trim() === "---") {
		for (let i = 1; i < lines.length; i++) {
			if (lines[i].trim() === "---") {
				const body = lines.slice(i + 1);
				while (body.length && body[0].trim() === "") body.shift();
				return body.join("\n");
			}
		}
	}
	// No (closed) frontmatter: return text with leading blank lines stripped.
	const body = [...lines];
	while (body.length && body[0].trim() === "") body.shift();
	return body.join("\n");
}

// Mirrors spawn.py parse_model: plain=>medium, `id:level`, legacy `id#level`.
// Returns {provider,id,level}; throws on bad input.
export function parseModel(rawInput: string) {
	const raw = String(rawInput ?? "").trim();
	const bad = () => new Error(`bad model '${raw.slice(0, 80)}' (want provider/model[:thinking])`);
	if (!raw || /\s/.test(raw)) throw bad();
	let base: string, level: string;
	if (raw.includes("#")) {
		const idx = raw.indexOf("#");
		base = raw.slice(0, idx); level = raw.slice(idx + 1);
		if (!level || base.includes(":")) throw bad();
	} else if (raw.slice(raw.lastIndexOf("/") + 1).includes(":")) {
		const idx = raw.lastIndexOf(":");
		base = raw.slice(0, idx); level = raw.slice(idx + 1);
		if (!level) throw bad();
	} else { base = raw; level = "medium"; }
	if (!THINKING_LEVELS.includes(level)) throw bad();
	const slash = base.indexOf("/");
	if (slash < 0) throw bad();
	const provider = base.slice(0, slash), id = base.slice(slash + 1);
	if (!provider || !id || provider.includes(":") || provider.includes("#") || id.includes(":") || id.includes("#")) throw bad();
	return { provider, id, level };
}

export function toolsForRole(activeTools: string[], declared: string[]): string[] {
	return declared.filter((n) => activeTools.includes(n));
}

// Mirrors paths.py _tree_key/OUT: ORDO_PI_TMP is an exact root, else a per-tree
// dir under persistent ~/.local/state/ordo keyed by herdr workspace (pane
// prefix as fallback, then unscoped).
export function outDir(env: Record<string, string | undefined> = process.env): string {
	const tmp = env.ORDO_PI_TMP;
	if (tmp) return join(tmp.startsWith("~/") ? join(homedir(), tmp.slice(2)) : tmp, "out");
	let ws = (env.HERDR_WORKSPACE_ID ?? "").trim();
	if (!ws) {
		const pane = (env.HERDR_PANE_ID ?? "").trim();
		if (pane.includes(":")) ws = pane.split(":")[0];
	}
	const key = ws.replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^[._-]+|[._-]+$/g, "") || "unscoped";
	return join(homedir(), ".local/state/ordo", "trees", key, "out");
}

// Agent name from pi argv (`--name <role>-<slug>`); a fallback glob keeps a
// hand-run profile confined to its own role's report names.
export function agentNameFromArgv(argv: string[] = process.argv, role: string): string {
	let name: string | undefined;
	for (let i = 0; i < argv.length; i++) {
		const arg = argv[i];
		if (arg === "--name" && i + 1 < argv.length) { name = argv[i + 1]; break; }
		if (arg.startsWith("--name=")) { name = arg.slice("--name=".length); break; }
	}
	const escaped = role.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
	// A name must be a plain slug (no glob metacharacters) and carry this role's prefix.
	if (name !== undefined && /^[A-Za-z0-9._-]+$/.test(name) && new RegExp(`^${escaped}-.+`).test(name)) return name;
	return `${role}-*`;
}

export function expandWrites(globs: string[], out: string, name: string): string[] {
	return globs.map((g) => g.split("$OUT").join(out).split("$NAME").join(name));
}

// Anchored, case-sensitive. `**` crosses `/`, `*` does not; every other
// character is literal (no ?, [] or {} classes).
export function globMatch(glob: string, absPath: string): boolean {
	let pattern = "";
	for (let i = 0; i < glob.length; i++) {
		const c = glob[i];
		if (c === "*") {
			if (glob[i + 1] === "*") { pattern += ".*"; i++; }
			else pattern += "[^/]*";
		} else pattern += c.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
	}
	return new RegExp(`^${pattern}$`).test(absPath);
}

type ShellTok = { op: boolean; value: string; fd?: boolean };

function skipHeredoc(src: string, i: number, delim: string, stripTabs: boolean): number {
	while (i < src.length) {
		let end = src.indexOf("\n", i);
		if (end < 0) end = src.length;
		let line = src.slice(i, end);
		if (line.endsWith("\r")) line = line.slice(0, -1);
		i = end < src.length ? end + 1 : end;
		if ((stripTabs ? line.replace(/^\t+/, "") : line) === delim) break;
	}
	return i;
}

// Small shell lexer: words (quotes removed, escapes applied) and operators.
// Heredoc bodies are skipped as data, so a report quoting `rm -rf /` passes.
function lexShell(src: string): ShellTok[] {
	const toks: ShellTok[] = [];
	let word = "";
	let inWord = false;
	let touching = false; // last consumed char was word content with no gap since
	const pending: { delim: string; stripTabs: boolean }[] = [];
	let expectDelim: { stripTabs: boolean } | null = null;
	const pushWord = () => {
		if (!inWord) return;
		if (expectDelim) { pending.push({ delim: word, stripTabs: expectDelim.stripTabs }); expectDelim = null; }
		toks.push({ op: false, value: word });
		word = "";
		inWord = false;
	};
	const pushOp = (op: string) => { pushWord(); toks.push({ op: true, value: op }); };
	// Digits touching a redirect are an fd prefix (`2>&1`), never an operand.
	const pushRedirect = (op: string) => {
		pushOp(op);
		const prev = toks[toks.length - 2];
		if (touching && prev && !prev.op && /^\d+$/.test(prev.value)) prev.fd = true;
		touching = false;
	};
	let i = 0;
	while (i < src.length) {
		const c = src[i];
		if (c === "#" && !inWord) {
			while (i < src.length && src[i] !== "\n") i++;
			continue;
		}
		if (c === " " || c === "\t") { pushWord(); touching = false; i++; continue; }
		if (c === "\n") {
			pushOp("\n");
			touching = false;
			i++;
			for (const h of pending) i = skipHeredoc(src, i, h.delim, h.stripTabs);
			pending.length = 0;
			continue;
		}
		if (c === "'" || c === '"') {
			inWord = true;
			touching = true;
			i++;
			while (i < src.length && src[i] !== c) {
				if (c === '"' && src[i] === "\\" && i + 1 < src.length && '"\\$`'.includes(src[i + 1])) { word += src[i + 1]; i += 2; }
				else { word += src[i]; i++; }
			}
			i++;
			continue;
		}
		if (c === "\\") {
			inWord = true;
			touching = true;
			if (i + 1 < src.length) { if (src[i + 1] !== "\n") word += src[i + 1]; i += 2; }
			else i++;
			continue;
		}
		// `[[ ... ]]` is one word: `>`/`<<` inside a test are comparisons, not redirects.
		if (src.startsWith("[[", i)) {
			const close = src.indexOf("]]", i + 2);
			const j = close < 0 ? src.length : close + 2;
			word += src.slice(i, j);
			inWord = true;
			touching = true;
			i = j;
			continue;
		}
		// Arithmetic ($((...)) expansion or ((...)) command): one word chunk, so
		// operators like << or > inside are data, not shell syntax.
		if ((c === "$" && src.startsWith("$((", i)) || src.startsWith("((", i)) {
			let depth = 0;
			let j = c === "$" ? i + 1 : i;
			while (j < src.length) {
				if (src[j] === "(") depth++;
				else if (src[j] === ")") { depth--; if (depth === 0) { j++; break; } }
				j++;
			}
			word += src.slice(i, j);
			inWord = true;
			touching = true;
			i = j;
			continue;
		}
		if (src.startsWith("<<<", i)) { pushRedirect("<<<"); i += 3; continue; }
		if (src.startsWith("<<", i)) {
			pushRedirect("<<");
			i += 2;
			const stripTabs = src[i] === "-";
			if (stripTabs) i++;
			expectDelim = { stripTabs };
			continue;
		}
		if (src.startsWith("&>>", i)) { pushRedirect("&>>"); i += 3; continue; }
		const two = src.slice(i, i + 2);
		if (["&&", "||"].includes(two)) { pushOp(two); touching = false; i += 2; continue; }
		if ([">>", ">|", "&>", ">&"].includes(two)) { pushRedirect(two); i += 2; continue; }
		if (c === ">" || c === "<") { pushRedirect(c); i++; continue; }
		if (";|()&".includes(c)) { pushOp(c); touching = false; i++; continue; }
		inWord = true;
		touching = true;
		word += c;
		i++;
	}
	pushWord();
	return toks;
}

function checkTarget(word: string, cwd: string, globs: string[]): string | undefined {
	if (/[$`*?[{~]/.test(word)) return `unresolved target ${word}`;
	const resolved = resolve(cwd, word);
	return globs.some((g) => globMatch(g, resolved)) ? undefined : `write to ${resolved}`;
}

const REDIRECTS = new Set([">", ">>", ">|", "&>", "&>>", ">&", "<", "<<", "<<<"]);
const STDOUT_TARGETS = ["/dev/null", "/dev/stdout", "/dev/stderr"];

function segmentViolation(seg: ShellTok[], globs: string[], cwd: string): string | undefined {
	const plain: string[] = [];
	for (let i = 0; i < seg.length; i++) {
		const t = seg[i];
		if (!t.op) {
			// A numeric fd prefix that touches its redirect (`2>&1`) is not an operand.
			const after = seg[i + 1];
			if (t.fd && after && after.op && REDIRECTS.has(after.value)) continue;
			plain.push(t.value);
			continue;
		}
		if (!REDIRECTS.has(t.value)) continue;
		const next = seg[i + 1];
		if (t.value === "<" || t.value === "<<" || t.value === "<<<") { if (next) i++; continue; }
		if (!next || next.op) return "redirect with unresolved target";
		if (t.value === ">&" && /^(\d+|-)$/.test(next.value)) { i++; continue; }
		if (STDOUT_TARGETS.includes(next.value)) { i++; continue; }
		const v = checkTarget(next.value, cwd, globs);
		if (v) return v;
		i++;
	}
	let k = 0;
	while (k < plain.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(plain[k])) k++;
	if (!plain[k]) return undefined;
	const cmd = basename(plain[k]);
	const args = plain.slice(k + 1);
	const operands = args.filter((a) => !a.startsWith("-"));
	const checkAll = (words: string[]) => {
		for (const w of words) { const v = checkTarget(w, cwd, globs); if (v) return v; }
		return undefined;
	};
	switch (cmd) {
		case "tee":
		case "rm":
			return checkAll(operands);
		case "mv":
		case "cp": {
			// -t DIR / --target-directory[=]DIR: the destination, never an operand.
			let targetDir: string | undefined;
			const rest: string[] = [];
			for (let j = 0; j < args.length; j++) {
				const a = args[j];
				if (a === "--target-directory") { targetDir = args[j + 1]; j++; continue; }
				if (a.startsWith("--target-directory=")) { targetDir = a.slice("--target-directory=".length); continue; }
				if (a.startsWith("-") && !a.startsWith("--") && a !== "-") {
					// Short cluster: `t` takes the remainder or the next arg (`-tDIR`, `-ft DIR`).
					for (let k = 1; k < a.length; k++) {
						if (a[k] !== "t") continue;
						const remainder = a.slice(k + 1);
						if (remainder) targetDir = remainder;
						else { targetDir = args[j + 1]; j++; }
						break;
					}
					continue;
				}
				if (a.startsWith("-")) continue;
				rest.push(a);
			}
			if (targetDir !== undefined) {
				const dests = rest.length ? rest.map((s) => join(targetDir!, basename(s))) : [targetDir];
				for (const d of dests) { const v = checkTarget(d, cwd, globs); if (v) return v; }
				return cmd === "mv" ? checkAll(rest) : undefined;
			}
			if (cmd === "mv") return rest.length >= 2 ? checkAll(rest) : undefined;
			return rest.length >= 2 ? checkTarget(rest[rest.length - 1], cwd, globs) : undefined;
		}
		case "truncate": {
			const rest: string[] = [];
			for (let j = 0; j < args.length; j++) {
				const a = args[j];
				if (a.startsWith("-")) {
					if (["-s", "--size", "-r", "--reference"].includes(a)) j++;
					continue;
				}
				rest.push(a);
			}
			return checkAll(rest);
		}
		case "dd":
			for (const a of args) if (/^of=.+/.test(a)) { const v = checkTarget(a.slice(3), cwd, globs); if (v) return v; }
			return undefined;
		case "sed":
			return args.some((a) => /^-[A-Za-z]*i/.test(a) || a.startsWith("--in-place")) ? "sed -i" : undefined;
		default:
			return undefined;
	}
}

// Static lexical guardrail (not a sandbox): checks write indicators and
// redirect targets; wrappers like bash -c and interpreters are not followed.
export function bashWriteViolation(command: string, globs: string[], cwd: string): string | undefined {
	const segments: ShellTok[][] = [];
	let cur: ShellTok[] = [];
	for (const t of lexShell(command)) {
		if (t.op && [";", "&&", "||", "|", "(", ")", "\n", "&"].includes(t.value)) {
			if (cur.length) segments.push(cur);
			cur = [];
		} else cur.push(t);
	}
	if (cur.length) segments.push(cur);
	for (const seg of segments) {
		const v = segmentViolation(seg, globs, cwd);
		if (v) return v;
	}
	return undefined;
}

// Explicit -e/--extension arguments naming an extensions/profile.ts, as realpaths.
function explicitProfileExtensions(): string[] {
	const out: string[] = [];
	const home = process.env.HOME || homedir();
	try {
		const argv = process.argv ?? [];
		for (let i = 0; i < argv.length; i++) {
			let v: string | undefined;
			if ((argv[i] === "-e" || argv[i] === "--extension") && argv[i + 1]) v = argv[i + 1];
			else if (argv[i].startsWith("--extension=")) v = argv[i].slice("--extension=".length);
			else if (argv[i].startsWith("-e=")) v = argv[i].slice(3);
			if (!v) continue;
			// Normalize the way pi does before touching the filesystem.
			try {
				if (v.startsWith("~/")) v = join(home, v.slice(2));
				else if (v.startsWith("file://")) v = fileURLToPath(v);
				v = resolve(v);
				if (statSync(v).isDirectory()) v = join(v, "profile.ts");
				if (!statSync(v).isFile()) continue;
			} catch { continue; }
			if (!v.replace(/\\/g, "/").endsWith("extensions/profile.ts")) continue;
			try { out.push(realpathSync(v)); } catch {}
		}
	} catch {}
	return out;
}

export function agentsDirCandidates(): string[] {
	const out: string[] = [];
	const env = process.env.ORQ_AGENTS_DIR;
	if (env) return [env]; // explicit override is authoritative (no fallthrough)
	// (2) import.meta.url dir/../agents
	let metaDir = "";
	try { metaDir = dirname(fileURLToPath(import.meta.url)); } catch {}
	if (metaDir) out.push(join(metaDir, "..", "agents"));
	// (3) realpath variant
	if (metaDir) {
		try { out.push(join(realpathSync(metaDir), "..", "agents")); } catch {}
	}
	// (4) __dirname variant — never reference unguarded (bun ESM may lack it)
	try {
		// typeof guard: direct reference in typeof is safe even if undeclared
		if (typeof __dirname !== "undefined" && __dirname) out.push(join(__dirname, "..", "agents"));
	} catch {}
	// (5) argv -e/--extension scan for .../extensions/profile.ts
	for (const v of explicitProfileExtensions()) out.push(join(dirname(v), "..", "agents"));
	// (6) well-known install location, last so the sibling lookups win when they work
	const home = process.env.HOME || homedir();
	if (home) out.push(join(home, ".agents", "skills", "ordo-orchestration", "agents"));
	return out;
}

export function resolveAgentsDir(): string | undefined {
	for (const c of agentsDirCandidates()) {
		try { if (existsSync(c) && statSync(c).isDirectory()) return c; } catch {}
	}
	return undefined;
}

export function skillsDirCandidates(): string[] {
	const env = process.env.ORQ_SKILLS_DIR;
	if (env) return [env]; // explicit override is authoritative (no fallthrough)
	return [
		join(process.cwd(), ".agents", "skills"),
		join(process.env.HOME || homedir(), ".agents", "skills"),
	];
}

export function resolveSkillFile(name: string): string | undefined {
	for (const c of skillsDirCandidates()) {
		const file = join(c, name, "SKILL.md");
		try { if (existsSync(file) && statSync(file).isFile()) return file; } catch {}
	}
	return undefined;
}

export const ROLE_ENTRY = "ordo-profile";

export function explicitProfileRole(argv: string[] = process.argv): string | undefined {
	for (let i = 0; i < argv.length; i++) {
		const arg = String(argv[i]);
		let v: string | undefined;
		if (arg === "--profile" && i + 1 < argv.length) v = String(argv[i + 1]);
		else if (arg.startsWith("--profile=")) v = arg.slice("--profile=".length);
		if (v !== undefined) return v.trim() || undefined;
	}
	return undefined;
}

export function storedProfileRole(ctx: { sessionManager?: SessionManagerLike } | undefined): string | undefined {
	const entries = ctx?.sessionManager?.getBranch?.() ?? ctx?.sessionManager?.getEntries?.() ?? [];
	if (!Array.isArray(entries)) return undefined;
	for (let i = entries.length - 1; i >= 0; i--) {
		const e: any = entries[i];
		if (!e || e.type !== "custom" || e.customType !== ROLE_ENTRY) continue;
		const role = e.data?.role;
		if (typeof role === "string" && ROLES.includes(role)) return role;
	}
	return undefined;
}

export function effectiveProfileRole(pi: { getFlag: (name: string) => any }, ctx: { sessionManager?: SessionManagerLike } | undefined, argv: string[] = process.argv): string | undefined {
	const explicit = explicitProfileRole(argv);
	if (explicit) return explicit;
	const stored = storedProfileRole(ctx);
	if (stored) return stored;
	const flag = pi?.getFlag?.("profile");
	if (flag == null) return undefined;
	const role = String(flag).trim();
	return role || undefined;
}

// Local structural types only (no pi package imports).
type SessionManagerLike = {
	getBranch?: () => any[];
	getEntries?: () => any[];
	getSessionFile?: () => string | null | undefined;
};
type CtxLike = {
	cwd?: string;
	ui: { notify: (msg: string, kind: string) => void; setStatus: (key: string, text: string) => void };
	modelRegistry: { find: (provider: string, id: string) => any };
	sessionManager?: SessionManagerLike;
};
type PiLike = {
	registerFlag: (name: string, opts: any) => void;
	getFlag: (name: string) => any;
	registerCommand: (name: string, opts: any) => void;
	on: (event: string, handler: any) => void;
	setModel: (model: any) => Promise<boolean>;
	setThinkingLevel: (level: string) => void;
	setActiveTools: (tools: string[]) => void;
	getActiveTools: () => string[];
	appendEntry?: (customType: string, data?: any) => void;
};

export default function profileExtension(pi: PiLike) {
	// A discovered copy must yield to an explicit -e copy; no latch, so reloads and new sessions re-register.
	let self = "";
	try { self = realpathSync(fileURLToPath(import.meta.url)); } catch {}
	const explicit = explicitProfileExtensions();
	if (explicit.length && !explicit.includes(self)) return { applyProfile: async () => false };
	let activeRole: string | undefined;
	let activeWrites: string[] | undefined;
	let activeBody = "";

	function persistRole(pi: PiLike, ctx: CtxLike, role: string): void {
		try {
			if (typeof pi.appendEntry !== "function") return;
			if (!ctx.sessionManager?.getSessionFile?.()) return;
			if (storedProfileRole(ctx) === role) return;
			pi.appendEntry(ROLE_ENTRY, { role });
		} catch {}
	}

	async function applyProfile(roleArg: string, ctx: CtxLike, keepModel: boolean): Promise<boolean> {
		const role = String(roleArg ?? "").trim();
		const fail = (msg: string) => { ctx.ui.notify(msg, "error"); return false; };
		if (!ROLES.includes(role)) {
			return fail(`profile: unknown role "${role}" (available: ${ROLES.join(", ")})`);
		}
		const dir = resolveAgentsDir();
		if (!dir) return fail("profile: cannot locate agents dir");
		let text: string;
		try { text = readFileSync(join(dir, `${role}.md`), "utf8"); }
		catch { return fail(`profile: missing agents/${role}.md`); }
		const allLines = text.split("\n");
		let fmLines: string[] = [];
		if (allLines.length && allLines[0].trim() === "---") {
			const close = allLines.findIndex((l, i) => i > 0 && l.trim() === "---");
			if (close > 0) fmLines = allLines.slice(1, close);
		}
		const m = fmLines.find((l) => /^models:\s*/.test(l));
		if (!m) return fail(`profile: no models: line in agents/${role}.md`);
		const t = fmLines.find((l) => /^tools:\s*/.test(l));
		if (!t) return fail(`profile: no tools: line in agents/${role}.md`);
		const declared = t.replace(/^tools:\s*/, "").split(",").map((s) => s.trim()).filter(Boolean);
		if (!declared.length) return fail(`profile: empty tools: line in agents/${role}.md`);
		const usable = toolsForRole(pi.getActiveTools(), declared);
		if (!usable.length) return fail(`profile: no usable tools in agents/${role}.md`);
		// skills: optional comma-separated names; validate all before loading or applying anything.
		const skillBodies: string[] = [];
		const s = fmLines.find((l) => /^skills:\s*/.test(l));
		if (s !== undefined) {
			const raw = s.replace(/^skills:\s*/, "").split(",").map((n) => n.trim()).filter(Boolean);
			if (!raw.length) return fail(`profile: empty skills: line in agents/${role}.md`);
			const names: string[] = [];
			for (const name of raw) {
				if (!/^[a-z0-9][a-z0-9-]*$/.test(name)) return fail(`profile: bad skill name "${name}" in agents/${role}.md`);
				if (!names.includes(name)) names.push(name);
			}
			for (const name of names) {
				const file = resolveSkillFile(name);
				if (!file) return fail(`profile: skill not found: ${name}`);
				let skillText: string;
				try { skillText = readFileSync(file, "utf8"); }
				catch { return fail(`profile: cannot read skill: ${name}`); }
				const body = stripFrontmatter(skillText);
				if (body) skillBodies.push(body);
			}
		}
		const rawModels = m.replace(/^models:\s*/, "").trim();
		if (!rawModels) return fail(`profile: empty models: line in agents/${role}.md`);
		const modelEntries = rawModels.split(",").map((s) => s.trim());
		if (modelEntries.some((s) => !s)) return fail(`profile: bad models: line in agents/${role}.md`);
		const parsedModels: ReturnType<typeof parseModel>[] = [];
		try { for (const entry of modelEntries) parsedModels.push(parseModel(entry)); }
		catch { return fail(`profile: bad models: line in agents/${role}.md`); }
		// writes: optional comma-separated globs ($OUT/$NAME); absent = unrestricted.
		const w = fmLines.find((l) => /^writes:\s*/.test(l));
		let writes: string[] | undefined;
		if (w !== undefined) {
			const raw = w.replace(/^writes:\s*/, "").split(",").map((g) => g.trim()).filter(Boolean);
			if (!raw.length) return fail(`profile: empty writes: line in agents/${role}.md`);
			writes = expandWrites(raw, outDir(), agentNameFromArgv(process.argv, role));
		}
		if (!keepModel) {
			let applied = false;
			for (const parsed of parsedModels) {
				const model = ctx.modelRegistry.find(parsed.provider, parsed.id);
				if (!model) continue;
				const ok = await pi.setModel(model);
				if (!ok) continue;
				pi.setThinkingLevel(parsed.level);
				applied = true;
				break;
			}
			if (!applied) return fail(`profile: no model available from models: ${modelEntries.join(", ")}`);
		}
		pi.setActiveTools(usable);
		activeRole = role;
		activeWrites = writes;
		activeBody = [stripFrontmatter(text), ...skillBodies].filter(Boolean).join("\n\n");
		ctx.ui.setStatus("profile", `profile: ${role}`);
		persistRole(pi, ctx, role);
		return true;
	}

	pi.registerFlag("profile", { description: "Profile role to apply", type: "string", default: "angel" });
	pi.registerFlag("profile-keep-model", { description: "Keep model/thinking from argv, apply only prompt/tools/status", type: "boolean", default: false });

	pi.on("session_start", async (_event: any, ctx: CtxLike) => {
		const role = effectiveProfileRole(pi, ctx);
		if (role == null || role === "") return;
		await applyProfile(String(role), ctx, Boolean(pi.getFlag("profile-keep-model")));
	});

	pi.on("before_agent_start", (event: any) => {
		if (!activeRole) return undefined;
		return { systemPrompt: event.systemPrompt + "\n\n" + activeBody };
	});

	pi.on("resources_discover", () => {
		const dir = resolveAgentsDir();
		if (!dir) return undefined;
		const file = resolve(dir, "..", "SKILL.md");
		try { if (statSync(file).isFile()) return { skillPaths: [file] }; } catch {}
		return undefined;
	});

	// One hook for the writes: allow-list: write/edit targets plus a static
	// lexical bash write guard. A guardrail, not a sandbox.
	pi.on("tool_call", (event: any, ctx: CtxLike) => {
		try {
			if (!activeRole || activeWrites === undefined) return undefined;
			const role = activeRole;
			const globs = activeWrites;
			const deny = (tool: string, target: string) => ({
				block: true,
				reason: `writes: ${role} may only write ${globs.join(", ")}; blocked ${tool} ${target}`,
			});
			const cwd = ctx.cwd ?? process.cwd();
			const toolName = String(event?.toolName ?? "");
			if (toolName === "write" || toolName === "edit") {
				const raw = event?.input?.path;
				if (typeof raw !== "string" || !raw) return deny(toolName, "<missing path>");
				const target = resolve(cwd, raw.startsWith("@") ? raw.slice(1) : raw);
				return globs.some((g) => globMatch(g, target)) ? undefined : deny(toolName, target);
			}
			if (toolName === "bash") {
				const v = bashWriteViolation(String(event?.input?.command ?? ""), globs, cwd);
				if (v) return { block: true, reason: `writes: ${role} may only write ${globs.join(", ")}; blocked bash write (${v})` };
			}
			return undefined;
		} catch { return undefined; }
	});

	pi.registerCommand("profile", {
		description: "Show or apply a profile role",
		handler: async (args: string, ctx: CtxLike) => {
			const arg = String(args ?? "").trim();
			if (!arg) {
				ctx.ui.notify(`profile: active ${activeRole ?? "none"}; available: ${ROLES.join(", ")}`, "info");
				return;
			}
			// keepModel is session_start-only (argv --model override); /profile always applies the pin.
			await applyProfile(arg, ctx, false);
		},
	});

	return { applyProfile };
}
