import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import test, { after, before } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const root = fileURLToPath(new URL("../src/", import.meta.url));
let server;
let Proposals;
let cardEvents;
const stored = new Map();

before(async () => {
  globalThis.localStorage = { getItem: (key) => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value) };
  server = await createServer({
    configFile: false,
    resolve: { alias: [
      { find: "@/components/ModalOverlay", replacement: fileURLToPath(new URL("./fixtures/inlineModal.mjs", import.meta.url)) },
      { find: /^@\//, replacement: root },
    ] },
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  ({ Proposals } = await server.ssrLoadModule("/src/pages/assistant/Proposals.tsx"));
  ({ cardEvents } = await server.ssrLoadModule("/src/pages/assistant/ProposalCard.tsx"));
});
after(() => server.close());

const proposal = (n, extra = {}) => ({
  id: `p${n}`, kind: "text", status: "pending", source: "1", source_label: "Book", segment_id: `1/0:${n}`,
  src: "원문", original_dst: `旧句子${n}`, suggested_dst: `新句子${n}`, issue: "mistranslation", reason: "", ...extra,
});
const question = (n) => ({
  id: `q${n}`, status: "open", source: "1", source_label: "Book", segment_id: `1/0:${n}`, question: "?", src: "원문", dst: `译文${n}`,
  candidates: [], reason: "",
});
const draw = (props) => renderToStaticMarkup(createElement(Proposals, {
  sessionId: "s", rejected: [], notice: null, blocked: false, proposals: [], uncertainties: [], busy: false,
  tab: "proposals", onTab() {}, onResolve() {}, onAcceptQuestions() {}, onClose() {}, ...props,
}));
const cards = (html) => html.match(/<article/g)?.length ?? 0;
const many = (make) => Array.from({ length: 3000 }, (_, n) => make(n));

for (const [name, props] of [
  ["suggestions", { proposals: many(proposal) }],
  ["conflicts", { proposals: many((n) => proposal(n, { conflict_dst: "别的" })) }],
  ["competing versions", { proposals: many((n) => proposal(n, { alternative: true, segment_id: `1/0:${n >> 1}` })) }],
  ["questions", { tab: "uncertainties", uncertainties: many(question) }],
]) {
  test(`a whole book of ${name} draws only the first cards but keeps every place and count`, () => {
    const html = draw(props);
    assert.ok(cards(html) > 0 && cards(html) <= 20, `${cards(html)} cards drawn`);
    assert.equal(html.match(/slotEmpty/g).length + cards(html), 3000);
    assert.match(html, /3000/);
  });
}

test("the card being read and the card last selected are drawn wherever they are", () => {
  stored.set("transoria.assistant.review.s", JSON.stringify({
    anchor: "p2500", offsets: { pending: 99999 }, resume: { pending: { unit: "p1700", past: 10 } },
  }));
  const html = draw({ proposals: many(proposal) });
  stored.clear();
  assert.match(html, /data-unit="p2500"/);
  assert.match(html, /data-unit="p1700"/);
  assert.ok(cards(html) <= 20);
});

test("a gender question offers each record with its source sentence and nothing to edit or rename", () => {
  const row = (relation, quote) => ({ kind: "person", name: "윤하", translation: "允河", relation, related: "", quote, basis: "src" });
  const item = { ...question(1), relations: [row("男性", "남자인 윤하"), row("女性", "여자인 윤하")] };
  const props = { tab: "uncertainties", onResolveUncertainty() {} };
  const html = draw({ ...props, uncertainties: [item] });
  for (const text of ["男性", "남자인 윤하", "女性", "여자인 윤하"]) assert.ok(html.includes(text), text);
  const actions = (markup) => markup.match(/<article[\s\S]*<\/article>/)[0].match(/aria-label="[^"]*"/g);
  const plain = draw({ ...props, uncertainties: [question(1)] });
  assert.ok(!html.includes("译文1"));
  assert.equal(actions(html).filter((label) => actions(plain).includes(label)).length, actions(plain).length - 2);
  const closed = draw({ ...props, uncertainties: [{ ...item, status: "relation_confirmed", resolution: "윤하 · 男性" }] });
  assert.ok(closed.includes("已确认") || closed.includes("Confirmed"));
});

test("doubts can be copied one by one and all open ones at once, even while the assistant is busy", () => {
  const list = [question(1), question(2), { ...question(3), status: "kept" }];
  const html = draw({ tab: "uncertainties", uncertainties: list, busy: true });
  assert.equal(html.match(/<button[^>]*aria-label="复制"[^>]*>/g).length, 3);
  const all = html.match(/<button[^>]*aria-label="复制全部 2"[^>]*>/)[0];
  assert.doesNotMatch(all, /disabled/);
  assert.doesNotMatch(draw({ tab: "uncertainties", uncertainties: [list[2]] }), /复制全部/);
});

test("suggestions can be copied one by one, by selection and all at once, even while the assistant is busy", () => {
  stored.set("transoria.assistant.review.s", JSON.stringify({ selected: ["p1", "p2"] }));
  const list = [proposal(1), proposal(2, { conflict_dst: "别的" }), proposal(3, { status: "accepted" })];
  const html = draw({ proposals: list, busy: true });
  stored.clear();
  assert.equal(html.match(/<button[^>]*aria-label="复制"[^>]*>/g).length, 2);
  const all = html.match(/<button[^>]*aria-label="复制全部 2"[^>]*>/)[0];
  const chosen = html.match(/<button[^>]*aria-label="复制所选"[^>]*>/)[0];
  assert.doesNotMatch(all + chosen, /disabled/);
  assert.match(html, /已选 2/);
  assert.doesNotMatch(draw({ proposals: [] }), /复制全部/);
});

test("every pending suggestion can be accepted alone, by selection and all at once", () => {
  const hard = [proposal(1, { conflict_dst: "别的", conflict_result: "新的别的" }), proposal(2, { core_conflict: "男性" }),
    proposal(3, { stale: true, conflict_dst: null }), proposal(4, { alternative: true }), proposal(5, { alternative: true, segment_id: "1/0:4" })];
  const accept = (html) => html.match(/<button[^>]*aria-label="采用 \(1\)"[^>]*>/g) ?? [];
  stored.set("transoria.assistant.review.s", JSON.stringify({ selected: hard.map((item) => item.id) }));
  const html = draw({ proposals: hard });
  stored.clear();
  assert.equal(accept(html).length, 5);
  assert.doesNotMatch(accept(html).join(""), /disabled/);
  assert.match(html, /全部采用(<!-- -->| )*5/);
  assert.match(html, /<button[^>]*title="采用 \(1\)"[^>]*>/);
  assert.match(html, /title="别的"/);
  assert.match(html, /title="新的别的"/);
});

test("ticked doubts with a wording to write can be accepted together", () => {
  const list = [1, 2, 3].map((n) => ({ ...question(n), ...(n < 3 && { replacements: [`改后${n}`], bulk_dst: `改后${n}` }) }));
  stored.set("transoria.assistant.review.s", JSON.stringify({ tab: "uncertainties", selected: list.map((q) => `question:${q.id}:${q.segment_id}`) }));
  const html = draw({ tab: "uncertainties", uncertainties: list, onResolveUncertainty() {} });
  stored.clear();
  const [button] = html.match(/<button[^>]*>(?:(?!<\/button>).)*采纳所选(?:(?!<\/button>).)*<\/button>/);
  assert.match(button, /2/);
  assert.doesNotMatch(button, /disabled/);
});

test("dragging over a card's text does not pick the card, while clicks and shift ranges still do", () => {
  let text = false;
  globalThis.window = { getSelection: () => ({ isCollapsed: !text }) };
  try {
    const picks = [];
    const events = cardEvents((event) => picks.push(event.name));
    const press = (name, extra = {}, control = null) => {
      let prevented = false;
      const event = { name, shiftKey: false, target: { closest: () => control }, preventDefault() { prevented = true; }, ...extra };
      events.onMouseDown(event);
      events.onClick(event);
      return prevented;
    };
    assert.equal(press("click"), false);
    text = true;
    assert.equal(press("drag"), false);
    assert.equal(press("shift", { shiftKey: true }), true);
    text = false;
    assert.equal(press("button", { shiftKey: true }, {}), false);
    assert.deepEqual(picks, ["click", "shift"]);
  } finally {
    delete globalThis.window;
  }
});
