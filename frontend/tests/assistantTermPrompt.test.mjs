import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

test("term decisions share the composer with the draft and remain directly above it", async () => {
  const server = await createServer({
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  try {
    const { Composer } = await server.ssrLoadModule("/src/pages/assistant/Composer.tsx");
    const { TermPrompt } = await server.ssrLoadModule("/src/pages/assistant/AssistantPage.tsx");
    const item = { reason: "Affects both speakers", usages: [{ text: "Oak", count: 2 }], question: "Keep this spelling?", candidates: ["Oak", "Oaks"], src: "나무", dst: "Oak" };
    const confirmation = createElement(TermPrompt, { item, busy: false });
    const output = renderToStaticMarkup(createElement(Composer, {
      confirmation, savedPrompts: [], draft: "Keep my draft", running: true,
    }));
    assert.match(output, /<div class="[^"]*composerDock_[^"]*"><form [^>]+>/);
    assert.match(output, /Affects both speakers/);
    assert.match(output, /Keep this spelling\?/);
    assert.match(output, /<button type="submit"[^>]*>.*<\/button>.*<\/form><div class="[^"]*composer_[^"]*"><textarea [^>]*>Keep my draft<\/textarea>/);
  } finally {
    await server.close();
  }
});

test("job controls respect pending decisions and remain reachable from collapsed options", async () => {
  const server = await createServer({
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  try {
    const { JobStatus } = await server.ssrLoadModule("/src/pages/assistant/JobStatus.tsx");
    const job = {
      status: "paused", pause_reason: "term_confirmation", counts: { done: 7, total: 19, pending: 12, failed: 0 },
      coverage: { scanned_books: [] }, refusals: { open: 1, skipped: 0, edited: 0 },
      sampling: { rate: 30, reviewed: 140, planned: 350, checked: 4, total: 1167 },
    };
    const render = (props) => renderToStaticMarkup(createElement(JobStatus, {
      job, doing: {}, onAction() {}, onRefusals() {}, onContinueDeep() {}, ...props,
    }));
    const waiting = render({ waitingForTerms: true });
    assert.match(waiting, /被拒段落/);
    assert.doesNotMatch(waiting, /继续未完成|继续深度校对/);
    assert.match(render({ onExpand() {} }), /<button[^>]*>.*已暂停.*7\/19.*<\/button>/);
    const paused = render({ waitingForTerms: false });
    assert.match(paused, /继续未完成/);
    assert.match(paused, /继续深度校对/);
    const active = render({ job: { ...job, status: "running", pause_reason: "" }, running: true, owned: true });
    assert.match(active, /暂停/);
    assert.doesNotMatch(active, /继续未完成|继续深度校对/);
  } finally {
    await server.close();
  }
});
