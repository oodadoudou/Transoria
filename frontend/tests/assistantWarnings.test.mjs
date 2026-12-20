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
