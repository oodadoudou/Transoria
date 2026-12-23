import test from "node:test";
import assert from "node:assert/strict";
import { zh } from "../src/locales/zh.ts";
import { doubtText } from "../src/pages/assistant/doubtText.ts";

const m = zh.assistant;
const item = {
  id: "q1", status: "open", origin: "model", source: "1", source_label: "书", segment_id: "1/0:1",
  question: "“他”指谁？", src: "그가 웃었다.", dst: "他笑了。", candidates: [], reason: "",
};

test("copying a doubt gives the text shown on its card", () => {
  assert.equal(doubtText({
    ...item, replacements: ["她笑了。", "他笑了。"], candidates: ["他 → 她", "少爷笑了。", "他笑了。"],
    reason: "前文是女性。", missing_evidence: "说话人", evidence: "她推开门", context_quote: "门开了",
  }, m), [
    "“他”指谁？", "原文：그가 웃었다.", "译文：他笑了。", "改为：她笑了。", "可选：少爷笑了。",
    "理由：前文是女性。", "缺少依据：说话人", "> 她推开门", "> 门开了",
  ].join("\n"));
});

test("a handled doubt copies its result, not the options that were turned down", () => {
  const done = { ...item, replacements: ["她笑了。"], candidates: ["少爷笑了。"] };
  assert.equal(doubtText({ ...done, status: "edited", resolution: "徐俊笑了。" }, m),
    "[已修改] “他”指谁？\n原文：그가 웃었다.\n译文：他笑了。\n改为：徐俊笑了。");
  assert.equal(doubtText({ ...done, status: "kept" }, m), "[已保留] “他”指谁？\n原文：그가 웃었다.\n译文：他笑了。");
});

test("a relation doubt copies its relations and quotes", () => {
  assert.equal(doubtText({ ...item, reason: "不显示", relations: [{ relation: "徐俊 → 哥哥", quote: "哥，等等我" }] }, m),
    "“他”指谁？\n徐俊 → 哥哥：哥，等等我");
});

test("a rename held for many places and a spelling to settle both show what accepting writes", () => {
  assert.ok(doubtText({ ...item, bulk_dst: "敏智笑了。" }, m).endsWith("改为：敏智笑了。"));
  assert.ok(doubtText({ ...item, consistency: true, term: "민지", candidates: ["敏智", "闵智"], bulk_dst: "敏智" }, m)
    .endsWith("改为：민지 → 敏智\n改为：민지 → 闵智"));
});
