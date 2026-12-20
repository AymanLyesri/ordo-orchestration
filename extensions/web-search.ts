import { spawn } from "node:child_process";

// Local structural types only (no pi package imports).
export type SearchResult = { title: string; url: string; snippet: string };

const DEFAULT_MAX_RESULTS = 5;
const MAX_RESULTS = 10;
const USER_AGENT =
	"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36";

function resultCap(maxResults: number): number {
	return Number.isFinite(maxResults) ? Math.max(0, Math.floor(maxResults)) : DEFAULT_MAX_RESULTS;
}

export const PARAMETERS = {
	type: "object",
	properties: {
		query: { type: "string", description: "Search query" },
		maxResults: { type: "integer", minimum: 1, maximum: MAX_RESULTS, default: DEFAULT_MAX_RESULTS, description: "How many results to return (1-10, default 5)" },
	},
	required: ["query"],
} as const;

// Pure validation: returns an error string naming the violated field, or null. Unknown fields ignored.
export function validateSearchInput(params: unknown): string | null {
	const p = params as Record<string, unknown> | null | undefined;
	if (!p || typeof p.query !== "string" || p.query.trim() === "") {
		return "Error: query must be a non-empty string";
	}
	if (p.maxResults !== undefined) {
		const m = p.maxResults;
		if (typeof m !== "number" || !Number.isInteger(m) || m < 1 || m > MAX_RESULTS) {
			return `Error: maxResults must be an integer 1-10 (got ${typeof m === "number" ? m : JSON.stringify(m)})`;
		}
	}
	return null;
}

const NAMED_ENTITIES: Record<string, string> = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " " };

function decodeEntities(text: string): string {
	return text.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (whole, body: string) => {
		if (body[0] === "#") {
			const hex = body[1] === "x" || body[1] === "X";
			const code = hex ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
			return Number.isFinite(code) && code >= 0 && code <= 0x10ffff ? String.fromCodePoint(code) : whole;
		}
		return NAMED_ENTITIES[body.toLowerCase()] ?? whole;
	});
}

function cleanText(html: string): string {
	return decodeEntities(html.replace(/<[^>]*>/g, " ")).replace(/\s+/g, " ").trim();
}

function attr(tag: string, name: string): string {
	const m = tag.match(new RegExp(`\\b${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)')`, "i"));
	return m ? (m[1] ?? m[2] ?? "") : "";
}

// Substring of `html` from the opening <div> at `start` through its matching </div>; "" when unbalanced.
function balancedDiv(html: string, start: number): string {
	const re = /<div(?![\w-])[^>]*?\/?>|<\/div\s*>|<!--[\s\S]*?-->|<script\b[\s\S]*?<\/script\s*>|<style\b[\s\S]*?<\/style\s*>/gi;
	re.lastIndex = start;
	let depth = 0;
	for (let m = re.exec(html); m; m = re.exec(html)) {
		const tag = m[0];
		if (/^<div/i.test(tag)) {
			if (!/\/>$/.test(tag)) depth += 1;
		} else if (/^<\/div/i.test(tag)) {
			depth -= 1;
			if (depth === 0) return html.slice(start, m.index + tag.length);
		}
	}
	return "";
}

type DivBlock = { tag: string; inner: string };

// First <div> whose class list contains `token`; its open tag and inner HTML.
function divByClass(html: string, token: string): DivBlock | null {
	const re = /<div(?![\w-])[^>]*>/gi;
	for (let m = re.exec(html); m; m = re.exec(html)) {
		if (!attr(m[0], "class").split(/\s+/).includes(token)) continue;
		const block = balancedDiv(html, m.index);
		if (!block) return null;
		return { tag: m[0], inner: block.slice(m[0].length).replace(/<\/div\s*>$/i, "") };
	}
	return null;
}

// Brave result blocks: <div class="snippet ..." data-pos="N" data-type="web" ...>.
function resultBlocks(html: string): string[] {
	const blocks: string[] = [];
	const re = /<div(?![\w-])[^>]*>/gi;
	for (let m = re.exec(html); m; m = re.exec(html)) {
		const classes = attr(m[0], "class").split(/\s+/);
		if (!classes.includes("snippet") || attr(m[0], "data-type") !== "web") continue;
		const block = balancedDiv(html, m.index);
		if (!block) continue;
		blocks.push(block);
		re.lastIndex = m.index + block.length;
	}
	return blocks;
}

// Join a scheme+host head and path crumbs, dropping empty crumbs. "" when there is no host.
function joinUrl(parts: string[]): string {
	const cleaned = parts.map((p) => p.replace(/\s+/g, " ").trim()).filter(Boolean);
	if (cleaned.length === 0) return "";
	const head = cleaned[0].replace(/\s+/g, "");
	const scheme = /^[a-z][a-z0-9+.-]*:\/\//i.exec(head);
	const authority = !scheme && head.startsWith("//");
	const host = scheme ? head.slice(scheme[0].length) : authority ? head.slice(2) : head;
	if (!host.includes(".") && host !== "localhost") return "";
	const crumbs = cleaned.slice(1).map((p) => p.replace(/^\/+|\/+$/g, "")).filter(Boolean);
	return [`${scheme ? scheme[0] : "https://"}${host}`.replace(/\/+$/, ""), ...crumbs].join("/");
}

// Brave hides the destination behind /go/v1/<token>; the visible cite shows the real URL.
function citeUrl(cite: string): string {
	return joinUrl(cleanText(cite).split("›"));
}

// Fallback when the cite is missing: inline JSON meta_url:{scheme:"https",netloc:"...",path:"› ..."}.
function metaUrl(meta: string): string {
	const field = (name: string) => meta.match(new RegExp(`\\b${name}\\s*:\\s*"([^"]*)"`))?.[1] ?? "";
	const host = field("netloc");
	if (!host) return "";
	return joinUrl([`${field("scheme") || "https"}://${host}`, ...field("path").split("›")]);
}

// http(s) URL with a hostname, normalized; "" for anything else. Protocol-relative values resolve against `base`.
function validUrl(raw: string, base?: string): string {
	const value = raw.trim();
	if (!value || /^https?:\/\/(?:\/|$)/i.test(value)) return "";
	try {
		const url = base && value.startsWith("//") ? new URL(value, base) : new URL(value);
		if ((url.protocol !== "http:" && url.protocol !== "https:") || !url.hostname) return "";
		return url.href;
	} catch {
		return "";
	}
}

export function parseResults(html: string, maxResults: number): SearchResult[] {
	const cap = resultCap(maxResults);
	const out: SearchResult[] = [];
	for (const block of resultBlocks(String(html ?? ""))) {
		if (out.length >= cap) break;
		const titleEl = divByClass(block, "search-snippet-title");
		const title = cleanText(titleEl ? attr(titleEl.tag, "title") || titleEl.inner : "");
		const cite = block.match(/<cite\b[^>]*\bclass\s*=\s*["'][^"']*\bsnippet-url\b[^"']*["'][^>]*>([\s\S]*?)<\/cite>/i);
		const meta = block.match(/meta_url:\{([^}]*)\}/i);
		const url = (cite ? citeUrl(cite[1]) : "") || (meta ? metaUrl(meta[1]) : "");
		const snippetEl = divByClass(block, "content");
		if (!title || !url) continue;
		out.push({ title, url, snippet: snippetEl ? cleanText(snippetEl.inner) : "" });
	}
	return out;
}

// Bing hides the destination in <a href="https://www.bing.com/ck/a?...&u=a1<base64url>">: decode it,
// else use the visible <cite>, else the raw href.
function bingResultUrl(href: string, block: string): string {
	const encoded = href.match(/[?&]u=([^&]+)/)?.[1] ?? "";
	if (encoded.startsWith("a1")) {
		const decoded = validUrl(Buffer.from(encoded.slice(2), "base64url").toString("utf8"));
		if (decoded) return decoded;
	}
	const cite = block.match(/<cite\b[^>]*>([\s\S]*?)<\/cite\s*>/i);
	return (cite ? validUrl(citeUrl(cite[1])) : "") || validUrl(href);
}

// Bing organic results: <li class="b_algo" ...> blocks; title/url from the heading link, snippet from the caption.
function bingResultBlocks(html: string): string[] {
	const starts: number[] = [];
	const re = /<li\b[^>]*>/gi;
	for (let m = re.exec(html); m; m = re.exec(html)) {
		if (attr(m[0], "class").split(/\s+/).includes("b_algo")) starts.push(m.index);
	}
	return starts.map((start, i) => {
		const chunk = html.slice(start, starts[i + 1] ?? html.length);
		const end = chunk.search(/<\/li\s*>/i);
		return end >= 0 ? chunk.slice(0, end) : chunk;
	});
}

function parseBingResults(html: string, maxResults: number): SearchResult[] {
	const cap = resultCap(maxResults);
	const out: SearchResult[] = [];
	for (const block of bingResultBlocks(String(html ?? ""))) {
		if (out.length >= cap) break;
		const link = block.match(/<h2\b[^>]*>[\s\S]*?<a\b([^>]*)>([\s\S]*?)<\/a\s*>/i);
		if (!link) continue;
		const title = cleanText(link[2]);
		const url = bingResultUrl(decodeEntities(attr(link[1], "href")).trim(), block);
		if (!title || !url) continue;
		const caption = block.match(/<p\b[^>]*>([\s\S]*?)<\/p\s*>/i);
		out.push({ title, url, snippet: cleanText(caption ? caption[1] : block.replace(link[0], " ")) });
	}
	return out;
}

// DuckDuckGo Lite: <a class="result-link" href="...">title</a> followed by <td class="result-snippet">.
function parseDuckDuckGoLiteResults(html: string, maxResults: number): SearchResult[] {
	const cap = resultCap(maxResults);
	const out: SearchResult[] = [];
	const source = String(html ?? "");
	const links: { start: number; end: number }[] = [];
	const open = /<([a-z][\w-]*)\b[^>]*\bclass\s*=\s*["'][^"']*\bresult-link\b[^"']*["'][^>]*>/gi;
	for (let m = open.exec(source); m; m = open.exec(source)) {
		const close = new RegExp(`</${m[1]}\\s*>`, "i").exec(source.slice(m.index + m[0].length));
		const end = close ? m.index + m[0].length + close.index + close[0].length : source.length;
		links.push({ start: m.index, end });
		open.lastIndex = end;
	}
	for (let i = 0; i < links.length && out.length < cap; i++) {
		const anchor = source.slice(links[i].start, links[i].end).match(/<a\b([^>]*)>([\s\S]*?)<\/a\s*>/i);
		if (!anchor) continue;
		const title = cleanText(anchor[2]);
		const url = validUrl(decodeEntities(attr(anchor[1], "href")).trim(), "https://lite.duckduckgo.com");
		if (!title || !url) continue;
		const tail = source.slice(links[i].end, links[i + 1]?.start ?? source.length);
		const snippet = tail.match(/<([a-z][\w-]*)\b[^>]*\bclass\s*=\s*["'][^"']*\bresult-snippet\b[^"']*["'][^>]*>([\s\S]*?)<\/\1\s*>/i);
		out.push({ title, url, snippet: snippet ? cleanText(snippet[2]) : "" });
	}
	return out;
}

// Captcha/challenge walls (Brave captcha, Bing captcha, DDG anomaly) carry these markers and no results.
const CHALLENGE_MARKER = /\bcaptcha\b|challenge-form|anomaly-modal|unusual traffic|verify (?:that )?you are (?:a )?human|are you a robot/i;

function isChallengePage(html: string): boolean {
	return CHALLENGE_MARKER.test(String(html ?? ""));
}

const STOPWORDS = new Set([
	"the", "and", "are", "but", "not", "you", "all", "any", "can", "had", "her", "was", "one", "our", "out", "has", "his", "how", "its",
	"may", "new", "now", "old", "see", "two", "way", "who", "did", "get", "let", "say", "she", "too", "use", "with", "from", "that", "this",
	"what", "when", "where", "which", "while", "why", "into", "over", "than", "then", "they", "them", "their", "there", "these", "those", "been",
	"have", "does", "doing", "about", "also", "just", "more", "most", "only", "other", "some", "such", "very", "will", "would", "could", "should",
	"after", "before", "between", "during", "under", "again", "further", "once", "here", "each", "both", "few", "own", "same", "until", "against",
	"because", "through",
]);

function queryTokens(query: string): string[] {
	return query
		.toLowerCase()
		.split(/[^a-z0-9]+/)
		.filter((token) => token.length >= 3 && !STOPWORDS.has(token));
}

// Bing anti-bot pages answer 200 with off-topic results; require one query token in title/snippet.
function relevantToQuery(query: string, results: SearchResult[]): boolean {
	const tokens = queryTokens(query);
	if (tokens.length === 0) return true;
	const text = results.map((r) => `${r.title} ${r.snippet}`).join(" ").toLowerCase();
	return tokens.some((token) => text.includes(token));
}

function formatResults(results: SearchResult[]): string {
	return results.map((r, i) => `${i + 1}. ${r.title}\n${r.url}\n${r.snippet}`).join("\n\n");
}

type FetchInit = { method?: string; headers?: Record<string, string>; body?: string; signal?: AbortSignal };
type FetchLike = (input: string, init?: FetchInit) => Promise<{ ok: boolean; status: number; text: () => Promise<string> }>;
type SearchOutcome = { results: SearchResult[]; error?: string };

type CurlResult = { stdout: string; stderr: string; exitCode: number };
type CurlRunner = (args: string[], signal?: AbortSignal) => Promise<CurlResult>;

const STATUS_MARK = "\n__HTTP_STATUS__:";

// Default curl runner: child_process so the extension runs under Node (where pi loads it) as well as Bun.
async function runCurl(args: string[], signal?: AbortSignal): Promise<CurlResult> {
	const child = spawn("curl", args, { stdio: ["ignore", "pipe", "pipe"] });
	let stdout = "";
	let stderr = "";
	child.stdout?.setEncoding("utf8");
	child.stderr?.setEncoding("utf8");
	child.stdout?.on("data", (chunk: string) => { stdout += chunk; });
	child.stderr?.on("data", (chunk: string) => { stderr += chunk; });
	const kill = () => { child.kill(); };
	if (signal?.aborted) kill();
	else signal?.addEventListener("abort", kill, { once: true });
	try {
		const exitCode = await new Promise<number>((resolve, reject) => {
			child.once("error", reject);
			child.once("close", (code) => resolve(code ?? 1));
		});
		return { stdout, stderr, exitCode };
	} finally {
		signal?.removeEventListener("abort", kill);
	}
}

// Fetch-like adapter over curl; the status marker is appended by `-w` and stripped before parsing.
export function curlFetch(runner: CurlRunner = runCurl): FetchLike {
	return async (input, init) => {
		const headers = init?.headers ?? {};
		const post = String(init?.method ?? "GET").toUpperCase() === "POST" && init?.body != null;
		const args = [
			"-sS",
			"-L",
			"--connect-timeout",
			"10",
			"--max-time",
			"20",
			"-A",
			headers["User-Agent"] ?? USER_AGENT,
			"-H",
			`Accept: ${headers.Accept ?? "text/html,application/xhtml+xml"}`,
			"-H",
			`Accept-Language: ${headers["Accept-Language"] ?? "en-US,en;q=0.9"}`,
			...(post ? ["-X", "POST", "-d", String(init?.body), "-H", `Content-Type: ${headers["Content-Type"] ?? "application/x-www-form-urlencoded"}`] : []),
			"-w",
			`${STATUS_MARK}%{http_code}`,
			input,
		];
		const { stdout, stderr, exitCode } = await runner(args, init?.signal);
		if (exitCode !== 0) throw new Error(stderr.trim() || `curl exited with ${exitCode}`);
		const mark = stdout.lastIndexOf(STATUS_MARK);
		const status = mark >= 0 ? Number(stdout.slice(mark + STATUS_MARK.length).trim()) : 0;
		return { ok: status >= 200 && status < 300, status, text: async () => (mark >= 0 ? stdout.slice(0, mark) : stdout) };
	};
}

const COOLDOWN_MS = 60_000;
const BLOCK_COOLDOWN_MS = 300_000;
const SEARCH_BUDGET_MS = 25_000;

type ProviderName = "bing" | "duckduckgo" | "brave";
type ProviderRequest = { url: string; init: FetchInit & { method: "GET" | "POST"; headers: Record<string, string> } };
type Provider = { name: ProviderName; request: (query: string) => ProviderRequest; parse: (html: string, maxResults: number) => SearchResult[] };

function searchHeaders(): Record<string, string> {
	return {
		"User-Agent": USER_AGENT,
		Accept: "text/html,application/xhtml+xml",
		"Accept-Language": "en-US,en;q=0.9",
	};
}

const PROVIDERS: Provider[] = [
	{
		name: "bing",
		request: (query) => ({
			url: `https://www.bing.com/search?${new URLSearchParams({ q: query, setlang: "en" })}`,
			init: { method: "GET", headers: searchHeaders() },
		}),
		parse: parseBingResults,
	},
	{
		name: "duckduckgo",
		request: (query) => ({
			url: "https://lite.duckduckgo.com/lite/",
			init: {
				method: "POST",
				headers: { ...searchHeaders(), "Content-Type": "application/x-www-form-urlencoded" },
				body: new URLSearchParams({ q: query }).toString(),
			},
		}),
		parse: parseDuckDuckGoLiteResults,
	},
	{
		name: "brave",
		request: (query) => ({
			url: `https://search.brave.com/search?${new URLSearchParams({ q: query })}`,
			init: { method: "GET", headers: searchHeaders() },
		}),
		parse: parseResults,
	},
];

// Preferred = last provider that returned results; each failed provider cools down for 60 s.
let preferredProvider: ProviderName | null = null;
const cooldownUntil: Record<ProviderName, number> = { bing: 0, duckduckgo: 0, brave: 0 };
let clock: () => number = () => Date.now();

// Test seam: clears chain state and optionally injects a deterministic clock.
export function resetSearchState(now: () => number = () => Date.now()): void {
	preferredProvider = null;
	for (const name of Object.keys(cooldownUntil) as ProviderName[]) cooldownUntil[name] = 0;
	clock = now;
}

// Preferred first, then the fixed order; cooled providers are skipped unless every provider is cooled.
// When all are cooled, retry only the one whose cooldown ends first (fixed-order tie) to bound a retry to one attempt.
function attemptOrder(): Provider[] {
	const preferred = PROVIDERS.find((p) => p.name === preferredProvider);
	const ordered = preferred ? [preferred, ...PROVIDERS.filter((p) => p !== preferred)] : [...PROVIDERS];
	const now = clock();
	const ready = ordered.filter((p) => cooldownUntil[p.name] <= now);
	if (ready.length > 0) return ready;
	return [[...PROVIDERS].sort((a, b) => cooldownUntil[a.name] - cooldownUntil[b.name])[0]];
}

type Attempt = { kind: "success"; results: SearchResult[] } | { kind: "hard"; error: string; blocked?: boolean } | { kind: "empty" };

async function attemptProvider(provider: Provider, query: string, maxResults: number, fetchImpl: FetchLike, signal?: AbortSignal): Promise<Attempt> {
	try {
		const { url, init } = provider.request(query);
		const response = await fetchImpl(url, { ...init, signal });
		if (!response.ok) return { kind: "hard", error: `search failed (HTTP ${response.status})`, blocked: response.status === 429 };
		const html = await response.text();
		const results = provider.parse(html, maxResults);
		if (results.length > 0) {
			if (provider.name === "bing" && !relevantToQuery(query, results)) return { kind: "empty" };
			return { kind: "success", results };
		}
		if (isChallengePage(html)) return { kind: "hard", error: "search failed: challenge page", blocked: true };
		return { kind: "empty" };
	} catch (err) {
		return { kind: "hard", error: `search failed: ${err instanceof Error ? err.message : String(err)}` };
	}
}

export async function webSearch(
	query: string,
	maxResults: number = DEFAULT_MAX_RESULTS,
	fetchImpl: FetchLike = curlFetch(),
	opts: { signal?: AbortSignal; budgetMs?: number } = {},
): Promise<SearchOutcome> {
	const controller = new AbortController();
	let timedOut = false;
	const onAbort = () => controller.abort();
	if (opts.signal?.aborted) controller.abort();
	else opts.signal?.addEventListener("abort", onAbort, { once: true });
	const timer = setTimeout(() => {
		if (controller.signal.aborted) return;
		timedOut = true;
		controller.abort();
	}, opts.budgetMs ?? SEARCH_BUDGET_MS);
	const failures: string[] = [];
	try {
		for (const provider of attemptOrder()) {
			if (controller.signal.aborted) break;
			const attempt = await attemptProvider(provider, query, maxResults, fetchImpl, controller.signal);
			if (controller.signal.aborted) break;
			if (attempt.kind === "success") {
				preferredProvider = provider.name;
				cooldownUntil[provider.name] = 0;
				return { results: attempt.results };
			}
			cooldownUntil[provider.name] = clock() + (attempt.kind === "hard" && attempt.blocked ? BLOCK_COOLDOWN_MS : COOLDOWN_MS);
			if (attempt.kind === "hard") failures.push(`${provider.name}: ${attempt.error}`);
		}
		if (controller.signal.aborted) return { results: [], error: timedOut ? "search failed: timeout" : "search failed: aborted" };
		return failures.length > 0 ? { results: [], error: failures.join("; ") } : { results: [] };
	} finally {
		clearTimeout(timer);
		opts.signal?.removeEventListener("abort", onAbort);
	}
}

type PiLike = { registerTool: (def: any) => void };

function result(text: string, details: unknown, isError = false) {
	return { content: [{ type: "text", text }], details, ...(isError ? { isError: true } : {}) };
}

export default function webSearchExtension(pi: PiLike, fetchImpl: FetchLike = curlFetch()) {
	pi.registerTool({
		name: "web-search",
		label: "Web Search",
		description:
			"Search the web (Bing, DuckDuckGo Lite, Brave, with failover) and return the top results (title, URL, snippet). Search-only: it never fetches page contents. Use 1-10 maxResults (default 5).",
		parameters: PARAMETERS,
		async execute(_toolCallId: string, params: { query: string; maxResults?: number }, signal: unknown, _onUpdate: unknown, _ctx: unknown) {
			const err = validateSearchInput(params);
			const query = typeof params?.query === "string" ? params.query : "";
			if (err) return result(err, { query, results: [] }, true);
			const maxResults = params.maxResults ?? DEFAULT_MAX_RESULTS;
			const outcome = await webSearch(query, maxResults, fetchImpl, { signal: signal as AbortSignal | undefined });
			if (outcome.error) return result(`Error: ${outcome.error}`, { query, results: [] }, true);
			if (outcome.results.length === 0) return result(`No results found for "${query}"`, { query, results: [] });
			return result(formatResults(outcome.results), { query, results: outcome.results });
		},
	});
}
