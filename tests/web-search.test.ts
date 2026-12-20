import { beforeEach, describe, expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import webSearchExtension, { PARAMETERS, curlFetch, parseResults, resetSearchState, validateSearchInput, webSearch } from "../extensions/web-search.ts";

type FetchCall = { url: string; init: any };

function makeHarness(response?: any) {
	let toolDef: any;
	const calls: FetchCall[] = [];
	const fetchImpl = async (url: string, init?: any) => {
		calls.push({ url, init });
		if (response instanceof Error) throw response;
		return response ?? { ok: true, status: 200, text: async () => "" };
	};
	const pi: any = { registerTool: (def: any) => { toolDef = def; } };
	webSearchExtension(pi, fetchImpl);
	const run = (params: any, signal?: any) => toolDef.execute("call-1", params, signal, undefined, {});
	return { toolDef, calls, run };
}
const text = (r: any) => r.content[0].text;
const htmlResponse = (html: string) => ({ ok: true, status: 200, text: async () => html });

// Brave Search markup: destination hidden behind /go/v1/<token>; the cite carries the real URL.
const FIXTURE = `
<div class="snippet svelte-jmfu5f" data-pos="0" data-type="web" data-keynav="true">
  <div class="result-body"><div class="result-content"><a href="/go/v1/opaque-token" target="_self" rel="noopener">
    <div class="site-name-wrapper"><cite class="snippet-url desktop-small-regular t-tertiary"><!--[0-->https://<!--]-->example.com <!--[-1--><span class="text-ellipsis">› page  › sub</span><!--]--></cite></div>
    <div class="title search-snippet-title line-clamp-1" title="Example &amp; Title">Example &amp; <b>Title</b></div>
  </a>
  <div class="generic-snippet"><div class="content desktop-default-regular t-primary">A <b>snippet</b> with &quot;entities&quot; &amp; more.</div></div>
  </div></div>
</div>
<div class="snippet svelte-jmfu5f" data-pos="1" data-type="web">
  <div class="result-body"><a href="/go/v1/another-token">
    <div class="site-name-wrapper"><cite class="snippet-url desktop-small-regular"><!--[-1--><!--]-->second.example <!--[-1--><span class="text-ellipsis">› direct</span><!--]--></cite></div>
    <div class="title search-snippet-title">Second</div>
  </a>
  <div class="generic-snippet"><div class="content desktop-default-regular">Second snippet.</div></div>
  </div>
</div>
<div class="snippet svelte-jmfu5f" data-pos="2" data-type="web">
  <div class="result-body"><a href="/go/v1/third-token">
    <div class="site-name-wrapper"><cite class="snippet-url">https://third.example/ &#8250; path &#8250; &#8250; end</cite></div>
    <div class="title search-snippet-title">Third</div>
  </a>
  <div class="generic-snippet"><div class="content">October 26, 2025 - Third snippet.</div></div>
  </div>
</div>
<div class="snippet svelte-jmfu5f" id="discussions" data-pos="3">
  <div class="title search-snippet-title">Not a web result</div>
  <cite class="snippet-url">https://ignored.example/</cite>
</div>
`;

const EXPECTED = [
	{ title: "Example & Title", url: "https://example.com/page/sub", snippet: 'A snippet with "entities" & more.' },
	{ title: "Second", url: "https://second.example/direct", snippet: "Second snippet." },
	{ title: "Third", url: "https://third.example/path/end", snippet: "October 26, 2025 - Third snippet." },
];

const resultBlock = (title: string, cite: string, snippet = "") =>
	`<div class="snippet" data-type="web"><div class="title search-snippet-title">${title}</div><cite class="snippet-url">${cite}</cite><div class="content">${snippet}</div></div>`;
const bingBlock = (title: string, href: string, snippet = "") =>
	`<li class="b_algo"><h2><a href="${href}">${title}</a></h2><p>${snippet}</p></li>`;
const ddgResult = (title: string, href: string, snippet = "") =>
	`<tr><td><a rel="nofollow" href="${href}" class='result-link'>${title}</a></td></tr><tr><td class='result-snippet'>${snippet}</td></tr>`;

// Real pages, trimmed; see the fixture headers.
const BING_FIXTURE = readFileSync(new URL("./fixtures/bing.html", import.meta.url), "utf8");
const DDG_FIXTURE = readFileSync(new URL("./fixtures/ddg-lite.html", import.meta.url), "utf8");

// Chain state is module-level, so every test starts from a known clock and clean order.
let clock = 0;
beforeEach(() => {
	clock = 1000;
	resetSearchState(() => clock);
});

const providerOf = (url: string): string => {
	if (url.startsWith("https://www.bing.com/")) return "bing";
	if (url.startsWith("https://lite.duckduckgo.com/")) return "duckduckgo";
	if (url.startsWith("https://search.brave.com/")) return "brave";
	return "unknown";
};

type ChainReply = { status?: number; body?: string } | Error;

function chainFetch(reply: (provider: string, call: number) => ChainReply) {
	const calls: FetchCall[] = [];
	const fetchImpl = async (url: string, init?: any) => {
		const provider = providerOf(url);
		calls.push({ url, init });
		const r = reply(provider, calls.length);
		if (r instanceof Error) throw r;
		const status = r.status ?? 200;
		return { ok: status >= 200 && status < 300, status, text: async () => r.body ?? "" };
	};
	return { calls, fetchImpl, providers: () => calls.map((c) => providerOf(c.url)) };
}

describe("registration metadata", () => {
	test("name/label/parameters; no executionMode", () => {
		const h = makeHarness();
		expect(h.toolDef.name).toBe("web-search");
		expect(h.toolDef.label).toBe("Web Search");
		expect(h.toolDef.executionMode).toBeUndefined();
		expect(h.toolDef.parameters).toEqual(PARAMETERS);
		expect(PARAMETERS.required).toEqual(["query"]);
		expect(PARAMETERS.properties.query.type).toBe("string");
		expect(PARAMETERS.properties.maxResults.type).toBe("integer");
		expect(PARAMETERS.properties.maxResults.minimum).toBe(1);
		expect(PARAMETERS.properties.maxResults.maximum).toBe(10);
		expect(PARAMETERS.properties.maxResults.default).toBe(5);
	});
});

describe("validation bounds", () => {
	test("query must be a non-empty string", () => {
		expect(validateSearchInput({ query: "term" })).toBeNull();
		expect(validateSearchInput({ query: "" })).toContain("Error:");
		expect(validateSearchInput({ query: "   " })).toContain("query");
		expect(validateSearchInput({})).toContain("query");
		expect(validateSearchInput({ query: 7 })).toContain("query");
		expect(validateSearchInput(undefined)).toContain("Error:");
	});
	test("maxResults integer 1..10", () => {
		expect(validateSearchInput({ query: "q", maxResults: 1 })).toBeNull();
		expect(validateSearchInput({ query: "q", maxResults: 10 })).toBeNull();
		expect(validateSearchInput({ query: "q", maxResults: 0 })).toContain("1-10");
		expect(validateSearchInput({ query: "q", maxResults: 11 })).toContain("1-10");
		expect(validateSearchInput({ query: "q", maxResults: 1.5 })).toContain("1-10");
		expect(validateSearchInput({ query: "q", maxResults: "5" })).toContain("1-10");
	});
	test("invalid via execute => isError result, zero fetch calls", async () => {
		const h = makeHarness(htmlResponse(FIXTURE));
		for (const params of [{ query: "" }, { query: "q", maxResults: 99 }]) {
			const r = await h.run(params);
			expect(r.isError).toBe(true);
			expect(text(r)).toContain("Error:");
			expect(r.details.results).toEqual([]);
		}
		expect(h.calls).toEqual([]);
	});
});

describe("parser", () => {
	test("Brave blocks: title attr/text, cite url reconstruction, snippet kept verbatim", () => {
		expect(parseResults(FIXTURE, 5)).toEqual(EXPECTED);
	});
	test("cite: missing scheme defaults to https, entities decoded, empty crumbs dropped", () => {
		const html = [
			resultBlock("No scheme", "noscheme.example"),
			resultBlock("Entities", "third.example &#8250; a &#8250; &#8250; b"),
		].join("");
		expect(parseResults(html, 5)).toEqual([
			{ title: "No scheme", url: "https://noscheme.example", snippet: "" },
			{ title: "Entities", url: "https://third.example/a/b", snippet: "" },
		]);
	});
	test("meta_url fallback when the cite is missing", () => {
		const html = `<div class="snippet" data-type="web">
			<div class="title search-snippet-title" title="Meta">Meta</div>
			<meta_url:{scheme:"https",netloc:"meta.example",hostname:"meta.example",path:"› docs  › intro"}>
			<div class="content">Meta snippet.</div>
		</div>`;
		expect(parseResults(html, 5)).toEqual([{ title: "Meta", url: "https://meta.example/docs/intro", snippet: "Meta snippet." }]);
	});
	test("cap at maxResults and empty html", () => {
		expect(parseResults(FIXTURE, 1)).toEqual([EXPECTED[0]]);
		expect(parseResults(FIXTURE, 0)).toEqual([]);
		expect(parseResults("", 5)).toEqual([]);
	});
	test("cite: protocol-relative URL keeps its authority", () => {
		const html = resultBlock("Protocol relative", "//example.com/path");
		expect(parseResults(html, 5)).toEqual([{ title: "Protocol relative", url: "https://example.com/path", snippet: "" }]);
	});
	test("script and comment literals do not skew div balance", () => {
		const html = [
			`<div class="snippet" data-type="web"><script>const s = "</div>";</script><!-- </div> --><div class="title search-snippet-title">Scripted</div><cite class="snippet-url">scripted.example</cite><div class="content">S</div></div>`,
			resultBlock("Next", "next.example", "N"),
		].join("");
		expect(parseResults(html, 5)).toEqual([
			{ title: "Scripted", url: "https://scripted.example", snippet: "S" },
			{ title: "Next", url: "https://next.example", snippet: "N" },
		]);
	});
	test("custom and self-closing divs are not opens; </div > closes", () => {
		const html = [
			`<div class="snippet" data-type="web"><div-custom>x</div-custom><div class="spacer" /><div class="title search-snippet-title">Odd</div><cite class="snippet-url">odd.example</cite><div class="content">O</div ></div>`,
			resultBlock("After", "after.example", "A"),
		].join("");
		expect(parseResults(html, 5)).toEqual([
			{ title: "Odd", url: "https://odd.example", snippet: "O" },
			{ title: "After", url: "https://after.example", snippet: "A" },
		]);
	});
	test("custom tags with classes are not scanner open tags", () => {
		const html = [
			`<div class="snippet" data-type="web"><div class="title search-snippet-title">Custom content</div><cite class="snippet-url">custom.example</cite><div-custom class="content">ignored</div-custom></div>`,
			`<div-custom class="snippet" data-type="web"><cite class="snippet-url">ghost.example</cite><div class="title search-snippet-title">Ghost</div></div-custom>`,
			resultBlock("Real", "real.example", "R"),
		].join("");
		expect(parseResults(html, 5)).toEqual([
			{ title: "Custom content", url: "https://custom.example", snippet: "" },
			{ title: "Real", url: "https://real.example", snippet: "R" },
		]);
	});
	test("unbalanced block recovers at the next result", () => {
		const html =
			`<div class="snippet" data-type="web"><div class="title search-snippet-title">Broken</div><div class="content">unclosed` +
			resultBlock("Recovered", "recovered.example", "R");
		expect(parseResults(html, 5)).toEqual([{ title: "Recovered", url: "https://recovered.example", snippet: "R" }]);
	});
	test("drops empty title, empty url and host-less cite", () => {
		const html = [
			resultBlock("", "https://no-title.example/"),
			resultBlock("No URL", ""),
			resultBlock("No host", "› path-only"),
			resultBlock("Kept", "kept.example › x", "kept snippet"),
		].join("");
		expect(parseResults(html, 5)).toEqual([{ title: "Kept", url: "https://kept.example/x", snippet: "kept snippet" }]);
	});
});

describe("webSearch direct", () => {
	test("injected fetch: provider request URLs and bodies, parsed results and error shapes", async () => {
		const calls: FetchCall[] = [];
		const okFetch = async (url: string, init?: any) => {
			calls.push({ url, init });
			return htmlResponse(FIXTURE);
		};
		const ok = await webSearch("a b", 2, okFetch as any);
		expect(calls.map((c) => providerOf(c.url))).toEqual(["bing", "duckduckgo", "brave"]);
		expect(calls[0].url).toBe("https://www.bing.com/search?q=a+b&setlang=en");
		expect(calls[0].init.method).toBe("GET");
		expect(calls[1].url).toBe("https://lite.duckduckgo.com/lite/");
		expect(calls[1].init.method).toBe("POST");
		expect(calls[1].init.body).toBe("q=a+b");
		expect(calls[2].url).toBe("https://search.brave.com/search?q=a+b");
		expect(calls[2].init.method).toBe("GET");
		expect(ok).toEqual({ results: [EXPECTED[0], EXPECTED[1]] });
		const httpErr = await webSearch("q", 5, (async () => ({ ok: false, status: 429, text: async () => "" })) as any);
		expect(httpErr).toEqual({ results: [], error: "brave: search failed (HTTP 429)" });
		const thrown = await webSearch("q", 5, (async () => { throw new Error("boom"); }) as any);
		expect(thrown).toEqual({ results: [], error: "bing: search failed: boom" });
	});
});

describe("curl request path", () => {
	type RunnerCall = { args: string[]; signal?: AbortSignal };
	const fakeRunner = (result: { stdout?: string; stderr?: string; exitCode?: number } | Error) => {
		const calls: RunnerCall[] = [];
		const runner = async (args: string[], signal?: AbortSignal) => {
			calls.push({ args, signal });
			if (result instanceof Error) throw result;
			return { stdout: result.stdout ?? "", stderr: result.stderr ?? "", exitCode: result.exitCode ?? 0 };
		};
		return { calls, runner };
	};

	test("curl args: provider URLs, chrome UA, accept headers, status write-out, POST body; parses body", async () => {
		const { calls, runner } = fakeRunner({ stdout: `${FIXTURE}\n__HTTP_STATUS__:200` });
		const out = await webSearch("a b", 2, curlFetch(runner));
		expect(out).toEqual({ results: [EXPECTED[0], EXPECTED[1]] });
		expect(calls.length).toBe(3);
		expect(calls[0].args[calls[0].args.length - 1]).toBe("https://www.bing.com/search?q=a+b&setlang=en");
		expect(calls[1].args[calls[1].args.length - 1]).toBe("https://lite.duckduckgo.com/lite/");
		expect(calls[2].args[calls[2].args.length - 1]).toBe("https://search.brave.com/search?q=a+b");
		for (const { args } of calls) {
			expect(args).toContain("-sS");
			expect(args).toContain("-L");
			expect(args[args.indexOf("--connect-timeout") + 1]).toBe("10");
			expect(args[args.indexOf("--max-time") + 1]).toBe("20");
			expect(args[args.indexOf("-A") + 1]).toContain("Mozilla/5.0");
			expect(args).toContain("Accept: text/html,application/xhtml+xml");
			expect(args).toContain("Accept-Language: en-US,en;q=0.9");
			expect(args[args.indexOf("-w") + 1]).toBe("\n__HTTP_STATUS__:%{http_code}");
		}
		expect(calls[1].args).toContain("-X");
		expect(calls[1].args[calls[1].args.indexOf("-d") + 1]).toBe("q=a+b");
		expect(calls[1].args).toContain("Content-Type: application/x-www-form-urlencoded");
		expect(calls[0].args).not.toContain("-d");
		expect(calls[0].args).not.toContain("-X");
	});

	test("strips the status marker from the body", async () => {
		const { runner } = fakeRunner({ stdout: "<html>body</html>\n__HTTP_STATUS__:200" });
		const res = await curlFetch(runner)("https://search.brave.com/search?q=x", { headers: {} });
		expect(res.status).toBe(200);
		expect(await res.text()).toBe("<html>body</html>");
	});

	test("HTTP non-2xx status => search failed (HTTP n)", async () => {
		const { runner } = fakeRunner({ stdout: "blocked\n__HTTP_STATUS__:429" });
		expect(await webSearch("q", 5, curlFetch(runner))).toEqual({
			results: [],
			error: "bing: search failed (HTTP 429); duckduckgo: search failed (HTTP 429); brave: search failed (HTTP 429)",
		});
	});

	test("curl non-zero exit => search failed: stderr", async () => {
		const { runner } = fakeRunner({ stderr: "curl: (6) Could not resolve host: example", exitCode: 6 });
		expect(await webSearch("q", 5, curlFetch(runner))).toEqual({
			results: [],
			error: "bing: search failed: curl: (6) Could not resolve host: example; duckduckgo: search failed: curl: (6) Could not resolve host: example; brave: search failed: curl: (6) Could not resolve host: example",
		});
	});

	test("runner throws (curl missing) => search failed: message", async () => {
		const { runner } = fakeRunner(new Error('Executable not found in $PATH: "curl"'));
		expect(await webSearch("q", 5, curlFetch(runner))).toEqual({
			results: [],
			error: 'bing: search failed: Executable not found in $PATH: "curl"; duckduckgo: search failed: Executable not found in $PATH: "curl"; brave: search failed: Executable not found in $PATH: "curl"',
		});
	});

	test("execute propagates the abort signal to the curl runner", async () => {
		const calls: RunnerCall[] = [];
		const runner = async (args: string[], signal?: AbortSignal) => {
			calls.push({ args, signal });
			return new Promise<never>((_resolve, reject) => {
				if (signal?.aborted) return reject(new Error("aborted"));
				signal?.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
			});
		};
		let toolDef: any;
		webSearchExtension({ registerTool: (def: any) => { toolDef = def; } } as any, curlFetch(runner));
		const controller = new AbortController();
		const pending = toolDef.execute("call-1", { query: "signal" }, controller.signal, undefined, {});
		controller.abort();
		const r = await pending;
		expect(r.isError).toBe(true);
		expect(text(r)).toBe("Error: search failed: aborted");
		expect(calls.length).toBe(1);
		expect(calls[0].signal).toBeInstanceOf(AbortSignal);
	});
});

describe("execute success", () => {
	test("numbered text blocks + details; provider chain requests, headers, signal", async () => {
		const h = makeHarness(htmlResponse(FIXTURE));
		const controller = new AbortController();
		const r = await h.run({ query: "hello world" }, controller.signal);
		expect(r.isError).toBeUndefined();
		expect(text(r)).toBe(
			"1. Example & Title\nhttps://example.com/page/sub\n" +
				'A snippet with "entities" & more.\n\n' +
				"2. Second\nhttps://second.example/direct\nSecond snippet.\n\n" +
				"3. Third\nhttps://third.example/path/end\nOctober 26, 2025 - Third snippet.",
		);
		expect(r.details).toEqual({ query: "hello world", results: EXPECTED });
		expect(h.calls.map((c) => providerOf(c.url))).toEqual(["bing", "duckduckgo", "brave"]);
		expect(h.calls[0].init.method).toBe("GET");
		expect(h.calls[1].init.method).toBe("POST");
		expect(h.calls[2].url).toBe("https://search.brave.com/search?q=hello+world");
		expect(h.calls[2].init.method).toBe("GET");
		for (const call of h.calls) {
			expect(call.init.headers["User-Agent"]).toContain("Mozilla/5.0");
			expect(call.init.signal).toBeInstanceOf(AbortSignal);
			expect(call.init.signal.aborted).toBe(false);
		}
	});
	test("maxResults default 5 and explicit cap", async () => {
		const many = Array.from({ length: 7 }, (_, i) => resultBlock(`T${i}`, `https://e${i}.example/`, `S${i}`)).join("");
		const h = makeHarness(htmlResponse(many));
		const r = await h.run({ query: "q" });
		expect(r.details.results.length).toBe(5);
		expect(text(r)).toContain("5. T4");
		expect(text(r)).not.toContain("6. T5");
		const r2 = await h.run({ query: "q", maxResults: 2 });
		expect(r2.details.results.length).toBe(2);
	});
	test("empty results => non-error text + empty details", async () => {
		const h = makeHarness(htmlResponse("<html><body>nothing</body></html>"));
		const r = await h.run({ query: "nothing" });
		expect(r.isError).toBeUndefined();
		expect(text(r)).toBe('No results found for "nothing"');
		expect(r.details).toEqual({ query: "nothing", results: [] });
	});
});

describe("execute errors", () => {
	test("HTTP non-ok => isError with status", async () => {
		const h = makeHarness({ ok: false, status: 503, text: async () => "" });
		const r = await h.run({ query: "q" });
		expect(r.isError).toBe(true);
		expect(text(r)).toBe("Error: bing: search failed (HTTP 503); duckduckgo: search failed (HTTP 503); brave: search failed (HTTP 503)");
		expect(r.details).toEqual({ query: "q", results: [] });
	});
	test("thrown/network error => isError with message", async () => {
		const h = makeHarness(new Error("network down"));
		const r = await h.run({ query: "q" });
		expect(r.isError).toBe(true);
		expect(text(r)).toBe("Error: bing: search failed: network down; duckduckgo: search failed: network down; brave: search failed: network down");
		expect(r.details).toEqual({ query: "q", results: [] });
	});
});

describe("provider parsers on real fixtures", () => {
	test("Bing b_algo blocks: heading link title/href, caption snippet, maxResults cap", async () => {
		const h = chainFetch((provider) => ({ body: provider === "bing" ? BING_FIXTURE : "<html>nothing</html>" }));
		const out = await webSearch("q", 5, h.fetchImpl);
		expect(out.results.length).toBe(2);
		expect(out.results[0].title).toBe("Lidl map - Google Maps");
		expect(out.results[0].url).toBe("https://www.google.com/maps/search/lidl%20map");
		expect(out.results[0].snippet).toBe("Find local businesses, view maps and get driving directions in Google Maps.");
		expect(out.results[1].title).toBe("Lidl : Commandez en ligne et retrouvez nos produits en supermarché");
		expect(out.results[1].url).toBe("https://www.lidl.fr/");
		expect(out.results[1].snippet).toContain("Dans votre boutique en ligne LIDL");
		const capped = await webSearch("q", 1, h.fetchImpl);
		expect(capped.results.length).toBe(1);
	});

	test("DuckDuckGo Lite result-link/result-snippet pairs", async () => {
		const h = chainFetch((provider) => ({ body: provider === "duckduckgo" ? DDG_FIXTURE : "<html>nothing</html>" }));
		const out = await webSearch("q", 5, h.fetchImpl);
		expect(out.results.length).toBe(2);
		expect(out.results[0].title).toBe("[2503.13657] Why Do Multi-Agent LLM Systems Fail? - arXiv.org");
		expect(out.results[0].url).toBe("https://arxiv.org/abs/2503.13657");
		expect(out.results[0].snippet.startsWith("Despite enthusiasm for Multi-Agent LLM Systems")).toBe(true);
		expect(out.results[1].url).toBe(
			"https://proceedings.neurips.cc/paper_files/paper/2025/hash/b1041e52d3be19f0a9bc491657488e4a-Abstract-Datasets_and_Benchmarks_Track.html",
		);
		expect(out.results[1].snippet.startsWith("Abstract Despite enthusiasm")).toBe(true);
	});

	test("Bing URLs: u= target decoded, else cite destination, else raw href", async () => {
		const redirect = "https://www.bing.com/ck/a?!&&p=x&u=a1aHR0cHM6Ly9kZWNvZGVkLmV4YW1wbGUvcA";
		const html = [
			bingBlock("Decoded", redirect, "D"),
			`<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?no-u=1">From cite</a></h2><cite>https://cite.example › docs</cite></li>`,
			bingBlock("Raw", "https://raw.example/y", "R"),
		].join("");
		const h = chainFetch((provider) => ({ body: provider === "bing" ? html : "<html>nothing</html>" }));
		const out = await webSearch("q", 5, h.fetchImpl);
		expect(out.results.map((r) => r.url)).toEqual(["https://decoded.example/p", "https://cite.example/docs", "https://raw.example/y"]);
	});

	test("Bing drops hostless URLs; entities and tags are cleaned", async () => {
		const html = [
			bingBlock("Hostless", "http://", "H"),
			bingBlock("Triple slash", "http:///x", "T"),
			bingBlock("Good &amp; <b>bold</b>", "https://good.example/path?x=1&amp;y=2", "S &amp; T"),
		].join("");
		const h = chainFetch((provider) => ({ body: provider === "bing" ? html : "<html>nothing</html>" }));
		const out = await webSearch("q", 5, h.fetchImpl);
		expect(out.results).toEqual([{ title: "Good & bold", url: "https://good.example/path?x=1&y=2", snippet: "S & T" }]);
	});

	test("DuckDuckGo Lite resolves protocol-relative URLs, rejects hostless, decodes entities", async () => {
		const html = [
			ddgResult("Protocol &amp; relative", "//example.com/a?b=1&c=2", "S &amp; T"),
			ddgResult("Hostless", "http://", "H"),
			ddgResult("Triple slash", "http:///x", "T"),
		].join("");
		const h = chainFetch((provider) => ({ body: provider === "duckduckgo" ? html : "<html>nothing</html>" }));
		const out = await webSearch("q", 5, h.fetchImpl);
		expect(out.results).toEqual([{ title: "Protocol & relative", url: "https://example.com/a?b=1&c=2", snippet: "S & T" }]);
	});
});

describe("provider chain", () => {
	test("tries Bing, DuckDuckGo Lite, Brave in order and stops at the first provider with results", async () => {
		const h = chainFetch((provider) => ({ body: provider === "brave" ? FIXTURE : "<html>empty</html>" }));
		const out = await webSearch("q", 5, h.fetchImpl);
		expect(h.providers()).toEqual(["bing", "duckduckgo", "brave"]);
		expect(out.results).toEqual(EXPECTED);
	});

	test("all-cooled retries only the earliest-cooling provider", async () => {
		clock = 0;
		const h = chainFetch(() => ({ status: 503 }));
		expect(await webSearch("q", 5, h.fetchImpl)).toEqual({
			results: [],
			error: "bing: search failed (HTTP 503); duckduckgo: search failed (HTTP 503); brave: search failed (HTTP 503)",
		});
		expect(h.providers()).toEqual(["bing", "duckduckgo", "brave"]);
		h.calls.length = 0;
		clock = 1_000;
		expect(await webSearch("q", 5, h.fetchImpl)).toEqual({ results: [], error: "bing: search failed (HTTP 503)" });
		expect(h.providers()).toEqual(["bing"]);
	});

	test("all-cooled retry picks the strictly earliest cooldown", async () => {
		clock = 0;
		let phase = 1;
		const h = chainFetch((provider) => {
			if (phase === 1) {
				if (provider === "bing") return { status: 429 };
				if (provider === "duckduckgo") return { status: 500 };
				return { body: FIXTURE };
			}
			return { status: 500 };
		});
		expect((await webSearch("q", 5, h.fetchImpl)).results).toEqual(EXPECTED);
		expect(h.providers()).toEqual(["bing", "duckduckgo", "brave"]);
		// bing cools 300 s, duckduckgo 60 s, brave 70 s (failed at clock 10 s).
		h.calls.length = 0;
		phase = 2;
		clock = 10_000;
		expect(await webSearch("q", 5, h.fetchImpl)).toEqual({ results: [], error: "brave: search failed (HTTP 500)" });
		expect(h.providers()).toEqual(["brave"]);
		h.calls.length = 0;
		clock = 20_000;
		expect(await webSearch("q", 5, h.fetchImpl)).toEqual({ results: [], error: "duckduckgo: search failed (HTTP 500)" });
		expect(h.providers()).toEqual(["duckduckgo"]);
	});

	test("the last provider with results is preferred first on the next search", async () => {
		const h = chainFetch((provider) => ({ body: provider === "duckduckgo" ? DDG_FIXTURE : "<html>empty</html>" }));
		expect((await webSearch("q", 5, h.fetchImpl)).results.length).toBe(2);
		expect(h.providers()).toEqual(["bing", "duckduckgo"]);
		h.calls.length = 0;
		expect((await webSearch("q", 5, h.fetchImpl)).results.length).toBe(2);
		expect(h.providers()).toEqual(["duckduckgo"]);
	});

	test("a failed provider is skipped for 60 s, then re-enters the order", async () => {
		const h = chainFetch((_provider, call) => {
			if (call === 1) return { status: 500 }; // Bing fails
			if (call === 2) return { body: DDG_FIXTURE }; // DDG succeeds
			if (call === 3) return { status: 500 }; // DDG fails
			if (call === 4) return { status: 500 }; // Brave fails
			return { body: BING_FIXTURE }; // Bing is back after its cooldown
		});
		expect((await webSearch("q", 5, h.fetchImpl)).results.length).toBe(2);
		clock = 30_000;
		expect(await webSearch("q", 5, h.fetchImpl)).toEqual({ results: [], error: "duckduckgo: search failed (HTTP 500); brave: search failed (HTTP 500)" });
		clock = 61_000;
		expect((await webSearch("q", 5, h.fetchImpl)).results.length).toBe(2);
		expect(h.providers()).toEqual(["bing", "duckduckgo", "duckduckgo", "brave", "bing"]);
	});

	test("429/challenge cooldown outlasts generic failures", async () => {
		clock = 0;
		const h = chainFetch((_provider, call) => {
			if (call === 1) return { status: 500 };
			if (call === 2) return { status: 429 };
			if (call === 3) return { body: '<html><body>Verify you are human <div class="captcha"></div></body></html>' };
			if (call === 4) return { status: 500 };
			return { body: FIXTURE };
		});
		await webSearch("q", 5, h.fetchImpl);
		h.calls.length = 0;
		clock = 61_000;
		expect(await webSearch("q", 5, h.fetchImpl)).toEqual({ results: [], error: "bing: search failed (HTTP 500)" });
		expect(h.providers()).toEqual(["bing"]);
	});

	test("final error attributes each failing provider", async () => {
		const h = chainFetch((provider) => {
			if (provider === "bing") return { status: 500 };
			if (provider === "duckduckgo") return { body: "<html>Verify you are human</html>" };
			return { status: 429 };
		});
		expect(await webSearch("q", 5, h.fetchImpl)).toEqual({
			results: [],
			error: "bing: search failed (HTTP 500); duckduckgo: search failed: challenge page; brave: search failed (HTTP 429)",
		});
	});

	test("search aborts when total budget expires", async () => {
		const calls: FetchCall[] = [];
		const fetchImpl = (url: string, init?: any) => {
			calls.push({ url, init });
			return new Promise((_resolve, reject) => {
				const signal = init?.signal as AbortSignal | undefined;
				if (signal?.aborted) return reject(new Error("aborted"));
				signal?.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
			});
		};
		const out = await webSearch("q", 5, fetchImpl as any, { budgetMs: 10 });
		expect(out).toEqual({ results: [], error: "search failed: timeout" });
		expect(calls.length).toBe(1);
	}, 1000);

	test("search aborts when the caller signal aborts", async () => {
		const calls: FetchCall[] = [];
		const fetchImpl = (url: string, init?: any) => {
			calls.push({ url, init });
			return new Promise((_resolve, reject) => {
				const signal = init?.signal as AbortSignal | undefined;
				if (signal?.aborted) return reject(new Error("aborted"));
				signal?.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
			});
		};
		const controller = new AbortController();
		const pending = webSearch("q", 5, fetchImpl as any, { signal: controller.signal });
		controller.abort();
		expect(await pending).toEqual({ results: [], error: "search failed: aborted" });
		expect(calls.length).toBe(1);
	});

	test("caller abort before budget expiry reports aborted, not timeout", async () => {
		const calls: FetchCall[] = [];
		const fetchImpl = (url: string, init?: any) => {
			calls.push({ url, init });
			return new Promise((_resolve, reject) => {
				const signal = init?.signal as AbortSignal | undefined;
				signal?.addEventListener("abort", () => setTimeout(() => reject(new Error("aborted")), 25), { once: true });
			});
		};
		const controller = new AbortController();
		const pending = webSearch("q", 5, fetchImpl as any, { signal: controller.signal, budgetMs: 5 });
		controller.abort();
		expect(await pending).toEqual({ results: [], error: "search failed: aborted" });
		expect(calls.length).toBe(1);
	});

	test("pre-aborted caller signal makes zero fetches", async () => {
		const h = chainFetch(() => ({ body: FIXTURE }));
		expect(await webSearch("q", 5, h.fetchImpl, { signal: AbortSignal.abort() })).toEqual({ results: [], error: "search failed: aborted" });
		expect(h.calls).toEqual([]);
	});

	test("caller abort after a resolved search leaves the success result intact", async () => {
		const h = chainFetch((provider) => ({ body: provider === "brave" ? FIXTURE : "<html>empty</html>" }));
		const controller = new AbortController();
		const out = await webSearch("q", 5, h.fetchImpl, { signal: controller.signal });
		expect(out.results).toEqual(EXPECTED);
		controller.abort();
		expect(out.results).toEqual(EXPECTED);
	});

	test("all failed: every hard error is attributed, all clean-empty has no error", async () => {
		const lastHard = chainFetch((provider) => (provider === "brave" ? { status: 429 } : { body: "<html>empty</html>" }));
		expect(await webSearch("q", 5, lastHard.fetchImpl)).toEqual({ results: [], error: "brave: search failed (HTTP 429)" });

		resetSearchState(() => clock);
		const mixed = chainFetch((provider) => (provider === "bing" ? { status: 500 } : { body: "<html>empty</html>" }));
		expect(await webSearch("q", 5, mixed.fetchImpl)).toEqual({ results: [], error: "bing: search failed (HTTP 500)" });

		resetSearchState(() => clock);
		const empty = chainFetch(() => ({ body: "<html>empty</html>" }));
		expect(await webSearch("q", 5, empty.fetchImpl)).toEqual({ results: [] });

		resetSearchState(() => clock);
		const thrown = chainFetch(() => new Error("boom"));
		expect(await webSearch("q", 5, thrown.fetchImpl)).toEqual({
			results: [],
			error: "bing: search failed: boom; duckduckgo: search failed: boom; brave: search failed: boom",
		});
	});

	test("a captcha/challenge page is a hard failure and triggers failover", async () => {
		const h = chainFetch((provider) => ({
			body: provider === "bing" ? '<html><body>Verify you are human <div class="captcha"></div></body></html>' : "<html>empty</html>",
		}));
		expect(await webSearch("q", 5, h.fetchImpl)).toEqual({ results: [], error: "bing: search failed: challenge page" });
		expect(h.providers()).toEqual(["bing", "duckduckgo", "brave"]);
	});

	test("off-topic Bing results are treated as empty and fail over", async () => {
		const offTopic = bingBlock("Wikipedia", "https://en.wikipedia.org/", "The free encyclopedia that anyone can edit.");
		const h = chainFetch((provider) => ({ body: provider === "bing" ? offTopic : provider === "duckduckgo" ? DDG_FIXTURE : "<html>empty</html>" }));
		const out = await webSearch("Why Do Multi-Agent LLM Systems Fail MAST", 5, h.fetchImpl);
		expect(h.providers()).toEqual(["bing", "duckduckgo"]);
		expect(out.results[0].url).toBe("https://arxiv.org/abs/2503.13657");
	});

	test("relevant Bing results are accepted", async () => {
		const relevant = bingBlock("Why Do Multi-Agent LLM Systems Fail? - arXiv", "https://arxiv.org/abs/2503.13657", "MAST taxonomy of multi-agent failures.");
		const h = chainFetch((provider) => ({ body: provider === "bing" ? relevant : "<html>empty</html>" }));
		const out = await webSearch("Why Do Multi-Agent LLM Systems Fail MAST", 5, h.fetchImpl);
		expect(h.providers()).toEqual(["bing"]);
		expect(out.results).toEqual([{ title: "Why Do Multi-Agent LLM Systems Fail? - arXiv", url: "https://arxiv.org/abs/2503.13657", snippet: "MAST taxonomy of multi-agent failures." }]);
	});
});

describe("node runtime", () => {
	test("default curl runner spawns curl under node (no Bun global)", () => {
		const dir = mkdtempSync(join(tmpdir(), "ordo-curl-ok-"));
		const shim = join(dir, "curl");
		writeFileSync(shim, "#!/bin/sh\nprintf '<html>ok</html>\\n__HTTP_STATUS__:200'\n");
		chmodSync(shim, 0o755);
		try {
			const moduleUrl = new URL("../extensions/web-search.ts", import.meta.url).href;
			const script =
				"const m = await import(" + JSON.stringify(moduleUrl) + ");\n" +
				'const res = await m.curlFetch()("https://example.test/page", { headers: {} });\n' +
				"const body = await res.text();\n" +
				'if (res.status !== 200 || body !== "<html>ok</html>") { console.error("bad response", res.status, body); process.exit(1); }\n' +
				'console.log("node-curl-ok");\n';
			const run = spawnSync("node", ["--input-type=module", "-e", script], {
				env: { ...process.env, PATH: dir + ":" + (process.env.PATH ?? "") },
				encoding: "utf8",
			});
			expect(run.stderr).not.toContain("Bun is not defined");
			expect(run.status).toBe(0);
			expect(run.stdout).toContain("node-curl-ok");
		} finally {
			rmSync(dir, { recursive: true, force: true });
		}
	});

	test("default runner kills curl on an already-aborted signal", async () => {
		const dir = mkdtempSync(join(tmpdir(), "ordo-curl-abort-"));
		const shim = join(dir, "curl");
		writeFileSync(shim, "#!/bin/sh\nexec sleep 5\n");
		chmodSync(shim, 0o755);
		const oldPath = process.env.PATH;
		process.env.PATH = dir + ":" + (oldPath ?? "");
		try {
			const controller = new AbortController();
			controller.abort();
			const started = Date.now();
			await expect(curlFetch()("https://example.test/", { signal: controller.signal })).rejects.toThrow();
			expect(Date.now() - started).toBeLessThan(2000);
		} finally {
			if (oldPath === undefined) delete process.env.PATH;
			else process.env.PATH = oldPath;
			rmSync(dir, { recursive: true, force: true });
		}
	});

	// PATH shim harness for the real runCurl; `null` hides curl entirely.
	const withCurlShim = async (shim: string | null, fn: () => Promise<void>) => {
		const dir = mkdtempSync(join(tmpdir(), "ordo-curl-shim-"));
		if (shim !== null) {
			writeFileSync(join(dir, "curl"), shim);
			chmodSync(join(dir, "curl"), 0o755);
		}
		const oldPath = process.env.PATH;
		process.env.PATH = shim === null ? dir : dir + ":" + (oldPath ?? "");
		try {
			await fn();
		} finally {
			if (oldPath === undefined) delete process.env.PATH;
			else process.env.PATH = oldPath;
			rmSync(dir, { recursive: true, force: true });
		}
	};

	test("default runner: missing curl rejects with the spawn error", async () => {
		await withCurlShim(null, async () => {
			await expect(curlFetch()("https://example.test/", { headers: {} })).rejects.toThrow(/curl/);
		});
	});

	test("default runner: nonzero exit surfaces stderr", async () => {
		await withCurlShim("#!/bin/sh\necho 'curl: (6) Could not resolve host' >&2\nexit 6\n", async () => {
			await expect(curlFetch()("https://example.test/", { headers: {} })).rejects.toThrow("curl: (6) Could not resolve host");
		});
	});

	test("default runner: abort after start kills curl promptly", async () => {
		await withCurlShim("#!/bin/sh\nexec sleep 5\n", async () => {
			const controller = new AbortController();
			const started = Date.now();
			const pending = curlFetch()("https://example.test/", { signal: controller.signal });
			setTimeout(() => controller.abort(), 100);
			await expect(pending).rejects.toThrow();
			expect(Date.now() - started).toBeLessThan(2000);
		});
	});

	test("default runner: stdout without the status marker is HTTP 0", async () => {
		await withCurlShim("#!/bin/sh\nprintf '<html>ok</html>'\n", async () => {
			const res = await curlFetch()("https://example.test/", { headers: {} });
			expect(res.status).toBe(0);
			expect(res.ok).toBe(false);
			expect(await res.text()).toBe("<html>ok</html>");
		});
	});
});
