import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

test("review log distinguishes the requested decision from follow-up coverage in both locales", async () => {
  const server = await createServer({
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  try {
    const { RequestEntry } = await server.ssrLoadModule("/src/pages/assistant/RequestHistory.tsx");
    const { useI18n } = await server.ssrLoadModule("/src/locales/index.ts");
    const row = { request_id: "r", timestamp: "2026-01-01", kind: "review", status: "completed" };
    const render = (data) => renderToStaticMarkup(createElement(RequestEntry, { row: data, messages: useI18n.getState().messages }));
    assert.match(render(row), /<details/);
    const item = {
      key: "test", term: "Oak", old: "Oaks", requested: "resolve", action: "investigate",
      candidates: 7, selected: 2, recovered: 2, reason: "Local usage", purpose: "Check spelling",
      exclusions: { g: { id: "1:98", reason: "Distinct speaker" } },
      evidence_ids: ["1:45"], selected_ids: ["1:47", "1:88"],
    };
    for (const locale of ["zh", "en"]) {
      useI18n.getState().setLocale(locale);
      const html = render({ ...row, reason: "investigation", investigations: [item] });
      assert.match(html, locale === "zh" ? /候选 7 段 · 选中 2 段 · 含补查 2 段/ : /7 candidates · 2 selected · 2 added/);
      assert.match(html, locale === "zh" ? /无需扩查/ : /No follow-up/);
      for (const value of ["Check spelling", "Distinct speaker", "1:45", "1:47, 1:88", "1:98"]) {
        assert.ok(html.includes(value));
      }
      const evidence = render({ ...row, cast_evidence: ["2:25"], note_evidence: ["2:26"] });
      assert.match(evidence, /2:25.*2:26/);
    }
  } finally {
    await server.close();
  }
});
