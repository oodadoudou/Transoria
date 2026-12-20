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

test("the foreground activity separates group progress, pending requests and elapsed time", async () => {
  const server = await createServer({
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  try {
    const { LiveActivity } = await server.ssrLoadModule("/src/pages/assistant/LiveActivity.tsx");
    const render = doing => renderToStaticMarkup(createElement(LiveActivity, { doing, draftCount: 4 }));
    const requests = { stages: ["cast"], sent: 10, completed: 9, active: 1, failed: 0, cancelled: 0, oldest_seconds: 455 };
    const html = render({ what: "cast", done: 8, total: 9, requests });
    assert.match(html, /核对人物关系 8\/9 组 · 待确认 4/);
    assert.match(html, /已发 10 · 已结束 9 · 等待 1 · 最长 07:35/);
    assert.match(html, /title="请求记录"/);
    assert.match(render({ what: "cast" }), /识别主要人物/);
    const checking = render({ what: "job", requests: { ...requests, stages: ["sample_check", "context"] } });
    assert.match(checking, /扩查 · 补充上下文/);
    const settled = render({ what: "tool", tool: "batch_review", requests: {
      ...requests, active: 0, failed: 1, stages: [],
    } });
    assert.match(settled, /批量审校.*已发 10 · 已结束 10/);
    assert.doesNotMatch(settled, /失败 1|最长|待确认/);
  } finally {
    await server.close();
  }
});
