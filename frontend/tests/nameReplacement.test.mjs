import test from "node:test";
import assert from "node:assert/strict";
import { nameReplacement } from "../src/pages/assistant/nameReplacement.ts";

const item = {
  issue: "name", term: "서준", term_to: "徐俊", src: "서준이 웃었다.",
  original_dst: "徐军笑了。", suggested_dst: "徐俊笑了。",
};

test("group only exact, grounded, independent replacements", () => {
  assert.equal(nameReplacement(item), "徐军 → 徐俊");
  assert.equal(nameReplacement({ ...item, src: "", term: "徐军" }), "徐军 → 徐俊");
  for (const patch of [
    { issue: "gender" }, { context_sensitive: true }, { conflict_dst: null }, { stale: true }, { alternative: true }, { core_conflict: "徐珺" }, { reference_kind: "candidate" },
    { src: "다른 이름" }, { suggested_dst: "徐俊哭了。" }, { original_dst: "小徐军笑了。" },
    { suggested_dst: "徐俊先生笑了。" }, { original_dst: "徐军徐军笑了。", suggested_dst: "徐俊徐军笑了。" },
  ]) assert.equal(nameReplacement({ ...item, ...patch }), null);
});
