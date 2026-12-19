// Local structural types only (no pi package imports).
import { readFileSync, realpathSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { ROLES, parseModel, resolveAgentsDir, effectiveProfileRole } from "./profile.ts";

export const MODEL_ERROR_RE = new RegExp(
	[
		"\\bModelDeprecated\\b",
		"\\b410\\b",
		"\\bmodel\\b(?:[^.\\n]|\\.\\d){0,80}\\b(?:deprecat\\w*|retir\\w*|remov\\w*|delet\\w*|disabl\\w*|not found|does not exist|no longer (?:available|supported)|unavailable|unsupported|sunset|unknown)\\b",
		"\\b(?:deprecat\\w*|retir\\w*|sunset)\\b[^.\\n]{0,40}\\bmodel\\b",
		"\\bunknown model\\b",
	].join("|"),
	"i",
);

export function isModelError(errorMessage: unknown): boolean {
	return typeof errorMessage === "string" && MODEL_ERROR_RE.test(errorMessage);
}

// Same frontmatter rule as profile.ts:455-459,488-495; read fresh so pin edits apply.
export function roleModels(role: string, dir: string | undefined = resolveAgentsDir()): ReturnType<typeof parseModel>[] | undefined {
	if (!ROLES.includes(role) || !dir) return undefined;
	let text: string;
	try { text = readFileSync(join(dir, `${role}.md`), "utf8"); } catch { return undefined; }
	const lines = text.split("\n");
	let fm: string[] = [];
	if (lines.length && lines[0].trim() === "---") {
		const close = lines.findIndex((l, i) => i > 0 && l.trim() === "---");
		if (close > 0) fm = lines.slice(1, close);
	}
	const m = fm.find((l) => /^models:\s*/.test(l));
	if (!m) return undefined;
	const raw = m.replace(/^models:\s*/, "").trim();
	if (!raw) return undefined;
	const entries = raw.split(",").map((s) => s.trim());
	if (entries.some((s) => !s)) return undefined;
	try { return entries.map((s) => parseModel(s)); } catch { return undefined; }
}

// Explicit -e/--extension arguments naming an extensions/auto-router.ts, as realpaths.
function explicitAutoRouterExtensions(): string[] {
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
			try {
				if (v.startsWith("~/")) v = join(home, v.slice(2));
				else if (v.startsWith("file://")) v = fileURLToPath(v);
				v = resolve(v);
				if (statSync(v).isDirectory()) v = join(v, "auto-router.ts");
				if (!statSync(v).isFile()) continue;
			} catch { continue; }
			if (!v.replace(/\\/g, "/").endsWith("extensions/auto-router.ts")) continue;
			try { out.push(realpathSync(v)); } catch {}
		}
	} catch {}
	return out;
}

type CtxLike = {
	model?: { provider: string; id: string };
	ui: { notify: (msg: string, kind: string) => void };
	modelRegistry: { find: (provider: string, id: string) => any };
	sessionManager?: { getBranch?: () => any[]; getEntries?: () => any[]; getSessionFile?: () => string | null | undefined };
};
type PiLike = {
	getFlag: (name: string) => any;
	on: (event: string, handler: any) => void;
	setModel: (model: any) => Promise<boolean>;
	setThinkingLevel: (level: string) => void;
	sendMessage: (message: any, options?: any) => void;
};

export default function autoRouterExtension(pi: PiLike) {
	// A discovered copy must yield to an explicit -e copy (same rule as profile.ts:432-437).
	let self = "";
	try { self = realpathSync(fileURLToPath(import.meta.url)); } catch {}
	const explicit = explicitAutoRouterExtensions();
	if (explicit.length && !explicit.includes(self)) return {};

	const tried = new Set<string>();
	let exhausted = false;
	let busy = false;

	pi.on("session_start", () => {
		tried.clear();
		exhausted = false;
		busy = false;
	});

	pi.on("message_end", async (event: any, ctx: CtxLike) => {
		try {
			const msg = event?.message;
			if (!msg || msg.role !== "assistant" || msg.stopReason !== "error") return;
			if (!isModelError(msg.errorMessage)) return;
			if (busy) return;
			busy = true;
			try {
				const failedRef = `${msg.provider ?? ctx.model?.provider ?? "?"}/${msg.model ?? ctx.model?.id ?? "?"}`;
				tried.add(failedRef);
				if (exhausted) return;
				const rawRole = effectiveProfileRole(pi, ctx);
				const role = rawRole ?? "angel";
				const entries = roleModels(role) ?? [];
				const at = entries.findIndex((p) => `${p.provider}/${p.id}` === failedRef);
				const candidates = at >= 0 ? entries.slice(at + 1) : entries;
				let next: ReturnType<typeof parseModel> | undefined;
				for (const parsed of candidates) {
					const ref = `${parsed.provider}/${parsed.id}`;
					if (tried.has(ref)) continue;
					tried.add(ref);
					const model = ctx.modelRegistry.find(parsed.provider, parsed.id);
					if (!model) continue;
					let ok = false;
					try { ok = await pi.setModel(model); } catch { ok = false; }
					if (!ok) continue;
					pi.setThinkingLevel(parsed.level);
					next = parsed;
					break;
				}
				if (!next) {
					exhausted = true;
					const listed = entries.length ? entries.map((p) => `${p.provider}/${p.id}`).join(", ") : `no models in agents/${role}.md`;
					ctx.ui.notify(`auto-router: model list exhausted for ${role} after ${failedRef} (${listed}); not retrying`, "error");
					return;
				}
				const nextRef = `${next.provider}/${next.id}`;
				const detail = String(msg.errorMessage ?? "").split("\n")[0].slice(0, 160);
				ctx.ui.notify(`auto-router: ${failedRef} failed (${detail}); switched to ${nextRef}`, "warning");
				pi.sendMessage({
					customType: "auto-router",
					content: `auto-router: ${failedRef} failed with a model error (${detail}) and the session switched to ${nextRef}. Continue the same task from where it stopped; do not start over.`,
					display: false,
				}, { triggerTurn: true, deliverAs: "followUp" });
			} finally {
				busy = false;
			}
		} catch {}
	});

	return {};
}
