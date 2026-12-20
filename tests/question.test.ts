import { describe, test, expect } from "bun:test";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import questionExtension, { OTHER_LABEL, PARAMETERS, validateQuestions } from "../extensions/question.ts";

type HarnessOpts = {
	mode?: string;
	selectAnswers?: (string | undefined)[];
	inputAnswers?: (string | undefined)[];
	env?: Record<string, string | undefined>;
	events?: boolean;
	runMetadata?: (args: string[]) => Promise<void>;
	useDefaultRunMetadata?: boolean;
	selectError?: unknown;
	inputError?: unknown;
	throwOnInactive?: boolean;
};

function makeHarness(opts: HarnessOpts = {}) {
	let toolDef: any;
	const events: { event: string; data: any }[] = [];
	const timeline: string[] = [];
	const pi: any = { registerTool: (def: any) => { toolDef = def; } };
	if (opts.events !== false) {
		pi.events = {
			emit: (event: string, data: any) => {
				events.push({ event, data });
				timeline.push(`event:${data?.active}`);
				if (opts.throwOnInactive && data?.active === false) throw new Error("inactive listener boom");
			},
		};
	}
	const metadataCalls: string[][] = [];
	const env = opts.env ?? { HERDR_ENV: "1", HERDR_PANE_ID: "pane-1" };
	const runMetadata = opts.runMetadata ?? (async (args: string[]) => {
		metadataCalls.push([...args]);
		timeline.push(args.includes("--token") ? "meta:set" : "meta:clear");
	});
	questionExtension(pi, opts.useDefaultRunMetadata ? { env } : { env, runMetadata });
	const selectCalls: any[] = [];
	const inputCalls: any[] = [];
	const selects = [...(opts.selectAnswers ?? [])];
	const inputs = [...(opts.inputAnswers ?? [])];
	const ctx: any = {
		mode: opts.mode ?? "tui",
		ui: {
			select: async (title: string, options: string[]) => {
				selectCalls.push({ title, options: [...options] });
				timeline.push("select");
				if (opts.selectError !== undefined) throw opts.selectError;
				return selects.shift();
			},
			input: async (title: string, placeholder?: string) => {
				inputCalls.push({ title, placeholder });
				timeline.push("input");
				if (opts.inputError !== undefined) throw opts.inputError;
				return inputs.shift();
			},
		},
	};
	const run = (questions: any) => toolDef.execute("call-1", { questions }, undefined, undefined, ctx);
	return { toolDef, ctx, selectCalls, inputCalls, events, metadataCalls, timeline, run };
}
const text = (r: any) => r.content[0].text;
const q = (over: object = {}) => ({ question: "Pick?", options: ["A", "B"], ...over });

describe("registration metadata", () => {
	test("name/label/executionMode/parameters limits", () => {
		const h = makeHarness();
		expect(h.toolDef.name).toBe("question");
		expect(h.toolDef.label).toBe("Question");
		expect(h.toolDef.executionMode).toBe("sequential");
		expect(h.toolDef.parameters).toEqual(PARAMETERS);
		expect(PARAMETERS.properties.questions.minItems).toBe(1);
		expect(PARAMETERS.properties.questions.maxItems).toBe(5);
		const item: any = PARAMETERS.properties.questions.items;
		expect(item.required).toEqual(["question", "options"]);
		expect(item.properties.options.minItems).toBe(2);
		expect(item.properties.options.maxItems).toBe(5);
		expect(item.properties.options.items.type).toBe("string");
		expect(item.properties.question.type).toBe("string");
	});
});

describe("validation bounds", () => {
	test("0 and 6 questions, 1 and 6 options", () => {
		expect(validateQuestions([])).toContain("1-5");
		expect(validateQuestions([q(), q(), q(), q(), q(), q()])).toContain("1-5");
		expect(validateQuestions([q({ options: ["A"] })])).toContain("questions[0].options must have 2-5");
		expect(validateQuestions([q({ options: ["A", "B", "C", "D", "E", "F"] })])).toContain("2-5");
		expect(validateQuestions([q()])).toBeNull();
	});
	test("empty question, duplicate options, sentinel option, bad allowOther", () => {
		expect(validateQuestions([q({ question: "" })])).toContain("questions[0].question");
		expect(validateQuestions([q({ question: "  " })])).toContain("questions[0].question");
		expect(validateQuestions([q({ options: ["A", "A"] })])).toContain("duplicate");
		expect(validateQuestions([q({ options: ["A", OTHER_LABEL] })])).toContain("Other sentinel");
		expect(validateQuestions([q({ options: ["A", ""] })])).toContain("options[1]");
		expect(validateQuestions([q({ allowOther: "yes" })])).toContain("allowOther must be a boolean");
		expect(validateQuestions([q({ extra: 1 })])).toBeNull();
	});
	test("non-array, null-item, padded sentinel/duplicate inputs return Error", () => {
		expect(validateQuestions(undefined)).toContain("Error:");
		expect(validateQuestions("x")).toContain("Error:");
		expect(validateQuestions([null])).toContain("Error:");
		expect(validateQuestions([q({ options: ["A", ` ${OTHER_LABEL} `] })])).toContain("Other sentinel");
		expect(validateQuestions([q({ options: ["A", "A "] })])).toContain("duplicate");
	});
	test("invalid via execute => isError result naming limit/index", async () => {
		const h = makeHarness();
		const r = await h.run([q({ options: ["A"] })]);
		expect(r.isError).toBe(true);
		expect(text(r)).toContain("Error:");
		expect(text(r)).toContain("questions[0].options");
		expect(r.details).toEqual({ cancelled: false, answers: [] });
		expect(h.selectCalls).toEqual([]);
	});
});

describe("single-select assembly", () => {
	test("details + text lines, custom=false", async () => {
		const h = makeHarness({ selectAnswers: ["B", "Y"] });
		const r = await h.run([
			{ question: "Pick a letter?", options: ["A", "B"] },
			{ question: "Pick?", options: ["X", "Y"], allowOther: false },
		]);
		expect(r.isError).toBeUndefined();
		expect(text(r)).toBe("1. Pick a letter?: B\n2. Pick?: Y");
		expect(r.details).toEqual({
			cancelled: false,
			answers: [
				{ question: "Pick a letter?", answer: "B", custom: false },
				{ question: "Pick?", answer: "Y", custom: false },
			],
		});
		// Other offered by default on q1, absent when allowOther:false on q2
		expect(h.selectCalls[0].options).toEqual(["A", "B", OTHER_LABEL]);
		expect(h.selectCalls[1].options).toEqual(["X", "Y"]);
	});
});

describe("Other free-text", () => {
	test("custom=true, typed text wins", async () => {
		const h = makeHarness({ selectAnswers: [OTHER_LABEL], inputAnswers: ["my own"] });
		const r = await h.run([q()]);
		expect(text(r)).toBe("1. Pick?: my own");
		expect(r.details).toEqual({ cancelled: false, answers: [{ question: "Pick?", answer: "my own", custom: true }] });
		expect(h.inputCalls).toEqual([{ title: "Pick?", placeholder: "Type your own answer" }]);
	});
});

describe("cancel", () => {
	test("cancel at select keeps prior answers, non-error", async () => {
		const h = makeHarness({ selectAnswers: ["A", undefined] });
		const r = await h.run([q(), q({ question: "Second?" })]);
		expect(r.isError).toBeUndefined();
		expect(text(r)).toContain("cancelled");
		expect(text(r)).toContain("1. Pick?: A");
		expect(r.details).toEqual({ cancelled: true, answers: [{ question: "Pick?", answer: "A", custom: false }] });
	});
	test("cancel at Other input (undefined and empty)", async () => {
		for (const ans of [undefined, "", "   "]) {
			const h = makeHarness({ selectAnswers: [OTHER_LABEL], inputAnswers: [ans] });
			const r = await h.run([q()]);
			expect(r.isError).toBeUndefined();
			expect(text(r)).toContain("cancelled");
			expect(r.details).toEqual({ cancelled: true, answers: [] });
		}
	});
});

describe("non-interactive", () => {
	test('mode "rpc" and "print" => isError UI-not-available + plain-chat fragment, no dialogs', async () => {
		for (const mode of ["rpc", "print"]) {
			const h = makeHarness({ mode, selectAnswers: ["A"] });
			const r = await h.run([q()]);
			expect(r.isError).toBe(true);
			expect(text(r).startsWith("Error: UI not available")).toBe(true);
			expect(text(r)).toContain("ask the user in plain chat");
			expect(h.selectCalls).toEqual([]);
			expect(h.inputCalls).toEqual([]);
		}
	});
});

describe("pending question reporting", () => {
	test("pending question normal answer sets token, emits active, then inactive and clears", async () => {
		const h = makeHarness({ selectAnswers: ["A"] });
		const r = await h.run([q({ question: "  Pick?  " })]);
		expect(r.isError).toBeUndefined();
		expect(h.events).toEqual([
			{ event: "herdr:blocked", data: { active: true, label: "Pick?" } },
			{ event: "herdr:blocked", data: { active: false } },
		]);
		expect(h.metadataCalls).toEqual([
			["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--token", "pending_question=1"],
			["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--clear-token", "pending_question"],
		]);
		expect(h.timeline).toEqual(["meta:set", "event:true", "select", "event:false", "meta:clear"]);
	});

	test("pending question cancel at select emits inactive and clears", async () => {
		const h = makeHarness({ selectAnswers: [undefined] });
		const r = await h.run([q()]);
		expect(r.details.cancelled).toBe(true);
		expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
		expect(h.metadataCalls.length).toBe(2);
		expect(h.timeline).toEqual(["meta:set", "event:true", "select", "event:false", "meta:clear"]);
	});

	test("pending question stays active across Other ui.input and clears", async () => {
		const h = makeHarness({ selectAnswers: [OTHER_LABEL], inputAnswers: ["mine"] });
		const r = await h.run([q()]);
		expect(r.details.cancelled).toBe(false);
		expect(h.inputCalls.length).toBe(1);
		expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
		expect(h.timeline).toEqual(["meta:set", "event:true", "select", "input", "event:false", "meta:clear"]);
	});

	test("pending question multi-question emits one pair, clears once, trims label to 80", async () => {
		const longQ = "Q".repeat(100);
		const h = makeHarness({ selectAnswers: ["A", "B"] });
		const r = await h.run([q({ question: `  ${longQ}  ` }), q({ question: "Second?" })]);
		expect(r.details.cancelled).toBe(false);
		expect(h.events).toEqual([
			{ event: "herdr:blocked", data: { active: true, label: "Q".repeat(80) } },
			{ event: "herdr:blocked", data: { active: false } },
		]);
		expect(h.metadataCalls.length).toBe(2);
		expect(h.metadataCalls.filter((a) => a.includes("--clear-token")).length).toBe(1);
		expect(h.timeline).toEqual(["meta:set", "event:true", "select", "select", "event:false", "meta:clear"]);
	});

	test("pending question invalid params emits nothing and skips metadata", async () => {
		const h = makeHarness();
		const r = await h.run([q({ options: ["A"] })]);
		expect(r.isError).toBe(true);
		expect(h.events).toEqual([]);
		expect(h.metadataCalls).toEqual([]);
	});

	test("pending question non-TUI modes emit nothing and skip metadata", async () => {
		for (const mode of ["rpc", "print"]) {
			const h = makeHarness({ mode, selectAnswers: ["A"] });
			const r = await h.run([q()]);
			expect(r.isError).toBe(true);
			expect(h.events).toEqual([]);
			expect(h.metadataCalls).toEqual([]);
		}
	});

	test("pending question env guard skips metadata but still emits; no-events does not throw", async () => {
		const envs = [
			{},
			{ HERDR_ENV: "1" },
			{ HERDR_ENV: "1", HERDR_PANE_ID: "" },
			{ HERDR_ENV: "1", HERDR_PANE_ID: "   " },
			{ HERDR_ENV: "0", HERDR_PANE_ID: "pane-1" },
		];
		for (const env of envs) {
			const h = makeHarness({ env, selectAnswers: ["A"] });
			const r = await h.run([q()]);
			expect(r.isError).toBeUndefined();
			expect(h.metadataCalls).toEqual([]);
			expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
		}
		const h = makeHarness({ events: false, selectAnswers: ["A"] });
		const r = await h.run([q()]);
		expect(r.isError).toBeUndefined();
		expect(h.metadataCalls.length).toBe(2);
		const padded = makeHarness({ env: { HERDR_ENV: "1", HERDR_PANE_ID: "  pane-9  " }, selectAnswers: ["A"] });
		await padded.run([q()]);
		expect(padded.metadataCalls[0][2]).toBe("pane-9");
		expect(padded.metadataCalls[1][2]).toBe("pane-9");
	});

	test("pending question select rejection emits inactive and clears once", async () => {
		const h = makeHarness({ selectError: new Error("select boom") });
		await expect(h.run([q()])).rejects.toThrow("select boom");
		expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
		expect(h.metadataCalls).toEqual([
			["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--token", "pending_question=1"],
			["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--clear-token", "pending_question"],
		]);
	});

	test("pending question input rejection emits inactive and clears once", async () => {
		const h = makeHarness({ selectAnswers: [OTHER_LABEL], inputError: new Error("input boom") });
		await expect(h.run([q()])).rejects.toThrow("input boom");
		expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
		expect(h.metadataCalls).toEqual([
			["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--token", "pending_question=1"],
			["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--clear-token", "pending_question"],
		]);
	});

	test("pending question cancel at Other input emits inactive and clears once", async () => {
		for (const ans of [undefined, "", "   "]) {
			const h = makeHarness({ selectAnswers: [OTHER_LABEL], inputAnswers: [ans] });
			const r = await h.run([q()]);
			expect(r.details.cancelled).toBe(true);
			expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
			expect(h.metadataCalls).toEqual([
				["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--token", "pending_question=1"],
				["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--clear-token", "pending_question"],
			]);
		}
	});

	test("pending question clear still runs when inactive listener throws", async () => {
		const h = makeHarness({ selectAnswers: ["A"], throwOnInactive: true });
		await expect(h.run([q()])).rejects.toThrow("inactive listener boom");
		expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
		expect(h.metadataCalls).toEqual([
			["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--token", "pending_question=1"],
			["pane", "report-metadata", "pane-1", "--source", "ordo-question", "--clear-token", "pending_question"],
		]);
	});

	test("pending question default metadata swallows nonexistent binary", async () => {
		const env = {
			HERDR_ENV: "1",
			HERDR_PANE_ID: "pane-1",
			HERDR_BIN_PATH: join(tmpdir(), "askblock-nonexistent-herdr"),
		};
		const h = makeHarness({ env, useDefaultRunMetadata: true, selectAnswers: ["A"] });
		const r = await h.run([q()]);
		expect(r.isError).toBeUndefined();
		expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
	});

	test("pending question default metadata timeout resolves under 2s", async () => {
		const dir = mkdtempSync(join(tmpdir(), "askblock-"));
		const script = join(dir, "slow-herdr");
		try {
			writeFileSync(script, "#!/bin/sh\nexec sleep 5\n");
			chmodSync(script, 0o755);
			const env = { HERDR_ENV: "1", HERDR_PANE_ID: "pane-1", HERDR_BIN_PATH: script };
			const h = makeHarness({ env, useDefaultRunMetadata: true, selectAnswers: ["A"] });
			const start = Date.now();
			const r = await h.run([q()]);
			const elapsed = Date.now() - start;
			expect(r.isError).toBeUndefined();
			expect(h.events.map((e) => e.data.active)).toEqual([true, false]);
			expect(elapsed).toBeLessThan(2000);
		} finally {
			rmSync(dir, { recursive: true, force: true });
		}
	});
});
