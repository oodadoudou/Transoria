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
