import test from "node:test";
import assert from "node:assert/strict";
import { zh } from "../src/locales/zh.ts";
import { proposalText } from "../src/pages/assistant/proposalText.ts";

const m = zh.assistant;
const text = {
  id: "p1", kind: "text", status: "pending", source: "1", source_label: "书", segment_id: "1/0:1",
  src: "그가 웃었다.", original_dst: "她笑了。", suggested_dst: "他笑了。", issue: "gender", reason: "说话人是男性。",
};

test("copying a suggestion gives the source, both versions and the reason", () => {
  assert.equal(proposalText(text, m), "原文：그가 웃었다.\n修改前：她笑了。\n修改后：他笑了。\n理由：说话人是男性。");
});

test("a handled suggestion says so, and one without a source leaves it out", () => {
  assert.equal(proposalText({ ...text, status: "accepted", src: " ", reason: "" }, m),
    "[已采用]\n修改前：她笑了。\n修改后：他笑了。");
  assert.ok(proposalText({ ...text, status: "rejected" }, m).startsWith("[已拒绝]\n"));
  assert.ok(proposalText({ ...text, status: "accepted", superseded_by: "p2" }, m).startsWith(`[${m.otherVersionTaken}]\n`));
});

test("a suggestion that needs checking also copies the current translation", () => {
  assert.ok(proposalText({ ...text, conflict_dst: "她大笑。" }, m).includes("\n当前译文：她大笑。\n修改前：她笑了。\n修改后：他笑了。"));
  assert.ok(proposalText({ ...text, conflict_dst: null, stale: true }, m).includes(`当前译文：${m.changedPassage}`));
  assert.ok(proposalText({ ...text, term: "민지", core_conflict: "敏智" }, m).includes(`${m.core.relations}：민지 → 敏智\n当前译文：她笑了。`));
  assert.ok(!proposalText({ ...text, conflict_dst: "她大笑。", alternative: true }, m).includes("当前译文"));
});

test("a table suggestion copies each column and marks what changes", () => {
  const row = { id: "r", kind: "row", status: "pending", source: "2", source_label: "表", headers: ["原文", ""], reason: "", group: "" };
  assert.equal(proposalText({ ...row, before: ["민지", "敏志"], after: ["민지", "敏智"] }, m), "修改行\n原文：민지\n第 2 列：敏志 → 敏智");
  assert.equal(proposalText({ ...row, before: null, after: ["민지", "敏智"] }, m), "新增行\n原文：민지\n第 2 列：敏智");
  assert.equal(proposalText({ ...row, before: ["민지", ""], after: null }, m), "删除行\n原文：민지");
});

test("a book operation copies every file, not only those the card has room for", () => {
  const op = { id: "o", kind: "op", status: "pending", source: "3", source_label: "书", operation: "其他", count: 4,
    files: ["a", "b", "c", "d"], options: { hashes: "x", output: "/out.epub", level: 2 }, reason: "整理" };
  assert.equal(proposalText(op, m), '其他\n/out.epub\n4 处\na\nb\nc\nd\n{\n  "level": 2\n}\n理由：整理');
});
