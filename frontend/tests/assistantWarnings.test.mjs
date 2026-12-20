import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

test("live and restored chats keep the conversation visible across warning formats", async () => {
  const server = await createServer({
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  try {
    const { Chat } = await server.ssrLoadModule("/src/pages/assistant/Chat.tsx");
    const warnings = [
      { message: "保留原建议" },
      { messages: ["第一条", "第二条"] },
      { messages: null, message: "回退提示" },
      { messages: [null, {}, "有效提示"] },
      { messages: "单条文本" },
      { messages: [], message: "原有提示" },
      { messages: ["优先提示"], message: "旧版本重复提示" },
      {},
    ].map((event, i) => ({ seq: i + 2, kind: "warning", ...event }));
    for (const running of [true, false]) {
      const html = renderToStaticMarkup(createElement(Chat, {
        events: [
          { seq: 1, kind: "error", message: "前一条事件" },
          ...warnings,
          { seq: 11, kind: "error", message: "后一条事件" },
        ],
        running, doing: {}, canAnswer: false, openUncertainties: 0,
      }));
      assert.match(html, /前一条事件.*保留原建议.*第一条.*第二条.*回退提示.*有效提示.*单条文本.*原有提示.*优先提示.*后一条事件/s);
      assert.doesNotMatch(html, /旧版本重复提示|undefined|\[object Object\]/);
    }
  } finally {
    await server.close();
  }
});

test("job retries keep attempt details out of the headline and leave real gaps actionable", async () => {
  const server = await createServer({
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  try {
    const { Chat } = await server.ssrLoadModule("/src/pages/assistant/Chat.tsx");
    const { LiveActivity } = await server.ssrLoadModule("/src/pages/assistant/LiveActivity.tsx");
    const render = (events, currentJob) => renderToStaticMarkup(createElement(Chat, {
      events, currentJob, running: false, doing: {}, canAnswer: false, openUncertainties: 0,
      onRetryFailed: () => {},
    }));
    const attempts = Array.from({ length: 10 }, (_, seq) => ({
      seq, kind: "tool", tool: "batch_review", call_id: "job1-u" + seq, ok: false,
      summary: "local limit", proposed: 0, rejected: [],
    }));
    const failed = {
      seq: 11, kind: "job_summary", job_id: "job1", rounds: 59,
      status: "partial", failed: 5, done: 49, total: 54, coverage: { scanned_books: [], read_total: 0, reviewed_total: 5516 },
      failed_ranges: [21, 29, 27, 20, 28].map((n, i) => ({
        unit_id: String(i), label: "章节 " + i, error: "local limit", remaining_count: n,
      })),
    };
    const currentJob = {
      id: "job1", counts: failed, coverage: failed.coverage,
      units: failed.failed_ranges.map(r => ({
        id: r.unit_id, status: "failed", error: r.error, uncovered_ranges: [{ start_id: "a", end_id: "b", count: r.remaining_count }],
      })),
    };
    const partial = render([...attempts, failed], currentJob);
    assert.doesNotMatch(partial, /10 个失败/);
    assert.match(partial, /<summary>5 个区间待补查 · 剩余 125 段<\/summary>/);
    assert.match(partial, /续查未完成区间/);
    const success = { ...failed, seq: 13, status: "completed", done: 54, failed: 0, failed_ranges: [] };
    const done = render([...attempts, failed, success]);
    assert.doesNotMatch(done, /个失败|待补查|剩余 125 段|local limit/);
    assert.match(done, /54\/54/);
    assert.match(render([{ ...attempts[0], call_id: "manual" }]), /1 个失败/);
    const live = renderToStaticMarkup(createElement(LiveActivity, {
      stopping: false, doing: { what: "job", requests: {
        sent: 22, completed: 17, failed: 2, cancelled: 0, active: 3, stages: ["review"], oldest_seconds: 10,
      } },
    }));
    assert.match(live, /已结束 19.*等待 3/);
    assert.doesNotMatch(live, /失败 2/);
  } finally {
    await server.close();
  }
});
