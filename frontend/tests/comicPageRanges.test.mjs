import assert from "node:assert/strict";
import test from "node:test";
import { pageRanges } from "../src/pages/comic/pageRanges.ts";

test("neighbouring pages are written as one range", () => {
  assert.equal(pageRanges([], "、"), "");
  assert.equal(pageRanges([3], "、"), "3");
  assert.equal(pageRanges([1, 2, 3, 7, 9, 10], "、"), "1–3、7、9–10");
});
