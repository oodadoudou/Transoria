import assert from "node:assert/strict";
import test from "node:test";
import { amounts, ANY, filtered, NO_FILTER, replaceable } from "../src/pages/comic/textFilter.ts";

const text = (id, more = {}) => ({
  canvas_id: "1", region_id: id, speaker: "", kind: "dialogue", source_text: "", translation: "", as_it_is: false, note: "", ...more,
});
const ids = (items) => items.map((item) => item.region_id);
const STATES = { changed: (item) => item.note !== "", long: (item) => item.translation.length > 3 };
const TEXTS = [
  text("a", { speaker: "c1", translation: "小明来了", note: "corrected" }),
  text("b", { translation: "小明", kind: "sfx" }),
  text("c", { speaker: "c1", translation: "哦", note: "too_long" }),
  text("d", { source_text: "小明已经是中文", translation: "小明已经是中文", as_it_is: true }),
];

test("a filter narrows by every choice at once, and nobody is a person too", () => {
  assert.deepEqual(ids(filtered(TEXTS, NO_FILTER, STATES)), ["a", "b", "c", "d"]);
  assert.deepEqual(ids(filtered(TEXTS, { ...NO_FILTER, state: "changed", speaker: "c1" }, STATES)), ["a", "c"]);
  assert.deepEqual(ids(filtered(TEXTS, { state: "long", speaker: "c1", kind: "dialogue" }, STATES)), ["a"]);
  assert.deepEqual(ids(filtered(TEXTS, { ...NO_FILTER, speaker: "" }, STATES)), ["b", "d"]);
});

test("a state that no text has any more shows nothing instead of everything", () => {
  assert.deepEqual(filtered(TEXTS, { ...NO_FILTER, state: "gone" }, STATES), []);
  assert.equal(ANY in STATES, false);
});

test("the choices say how many texts each has", () => {
  assert.deepEqual([...amounts(TEXTS, (item) => item.speaker)], [["c1", 2], ["", 2]]);
});

test("only what would really change counts for a replacement", () => {
  assert.deepEqual(ids(replaceable(TEXTS, "translation", "小明", "小红")), ["a", "b"]);
  assert.deepEqual(ids(replaceable(TEXTS, "translation", "小明", "")), ["a"]);
  assert.deepEqual(ids(replaceable(TEXTS, "source_text", "小明", "小红")), ["d"]);
  assert.deepEqual(replaceable(TEXTS, "translation", "", "x"), []);
  assert.deepEqual(replaceable(TEXTS, "translation", "小明", "小明"), []);
});
