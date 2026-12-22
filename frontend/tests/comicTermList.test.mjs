import assert from "node:assert/strict";
import test from "node:test";
import { completed, matching, nextSort, parseTerms, removable, replacedIn, sorted, ticked } from "../src/pages/comic/termList.ts";

const term = (src, dst, kind, times, decided = false) => ({
  src, dst, kind, note: "", info: "", decided, places: Array.from({ length: times }, () => ({})),
});
const TERMS = [term("Tom", "汤姆", "人名", 12), term("bell 10", "钟", "", 1), term("Bell 2", "铃", "地名", 3), term("Zoo", "动物园", "地名", 1, true)];
const names = (items) => items.map((item) => item.src);

test("a column sorts one way, then the other, then not at all", () => {
  const first = nextSort(null, "times");
  assert.deepEqual(first, { key: "times", isDown: true });
  const second = nextSort(first, "times");
  assert.deepEqual(second, { key: "times", isDown: false });
  assert.equal(nextSort(second, "times"), null);
  assert.deepEqual(nextSort(first, "src"), { key: "src", isDown: false });
  assert.equal(nextSort(nextSort(nextSort(null, "src"), "src"), "src"), null);
});

test("terms are sorted by number, by word and by category", () => {
  assert.deepEqual(names(sorted(TERMS, { key: "times", isDown: true })), ["Tom", "Bell 2", "bell 10", "Zoo"]);
  assert.deepEqual(names(sorted(TERMS, { key: "times", isDown: false })), ["bell 10", "Zoo", "Bell 2", "Tom"]);
  assert.deepEqual(names(sorted(TERMS, { key: "src", isDown: false })), ["Bell 2", "bell 10", "Tom", "Zoo"]);
  for (const isDown of [true, false]) assert.equal(names(sorted(TERMS, { key: "kind", isDown })).at(-1), "bell 10");
  assert.deepEqual(names(sorted(TERMS, null)), names(TERMS));
});

test("only what is shown and was not decided by a person is taken out", () => {
  assert.deepEqual(names(removable(TERMS, 2)), ["bell 10"]);
  assert.deepEqual(names(removable(TERMS, 4)), ["bell 10", "Bell 2"]);
  assert.deepEqual(names(removable(matching(TERMS, "地名"), null)), ["Bell 2"]);
  assert.deepEqual(names(removable(TERMS, 1)), []);
});

const entry = (src, dst, kind = "", note = "") => ({ src, dst, kind, note });

test("terms are read from lines, whatever stands between their parts", () => {
  const text = "Tom\t汤姆, 先生\t人名\t主角\n\nBell=铃\nZoo -> 动物园, 地名\r\nAnn，安，人名，姐姐，长女\nLee: 李\nMay  梅\nA|B|C|D\nBell = 钟";
  assert.deepEqual(parseTerms(text), {
    entries: [
      entry("Tom", "汤姆, 先生", "人名", "主角"),
      entry("Bell", "钟"),
      entry("Zoo", "动物园", "地名"),
      entry("Ann", "安", "人名", "姐姐, 长女"),
      entry("Lee", "李"),
      entry("May", "梅"),
      entry("A", "B", "C", "D"),
    ],
    bad: [],
  });
  assert.deepEqual(parseTerms("Tom\n=x\nTom Lee"), { entries: [], bad: [1, 2, 3] });
  assert.deepEqual(parseTerms(" \n\n"), { entries: [], bad: [] });
});

test("what a line leaves out stays as it was", () => {
  assert.deepEqual(completed([entry("Tom", "汤米"), entry("New", "新", "物品")], TERMS), [entry("Tom", "汤米", "人名"), entry("New", "新", "物品")]);
});

test("replacing touches only the translations that hold the words, and never empties one", () => {
  assert.deepEqual(replacedIn(TERMS, "钟", "鐘").map(({ src, dst }) => [src, dst]), [["bell 10", "鐘"]]);
  assert.deepEqual(replacedIn(TERMS, "钟", ""), []);
  assert.deepEqual(replacedIn(TERMS, "", "x"), []);
  assert.deepEqual(replacedIn(TERMS, "钟", "钟"), []);
  assert.deepEqual(replacedIn(TERMS, ".", "x"), []);
  assert.equal(TERMS[1].dst, "钟");
});

test("ticking one, ticking it off, and a range", () => {
  const order = ["a", "b", "c", "d"];
  assert.deepEqual([...ticked(new Set(), "b", null, false, order)], ["b"]);
  assert.deepEqual([...ticked(new Set(["b"]), "b", "b", false, order)], []);
  assert.deepEqual([...ticked(new Set(["d"]), "b", "d", true, order)].sort(), ["b", "c", "d"]);
  // The last one is not in sight any more.
  assert.deepEqual([...ticked(new Set(), "b", "z", true, order)], ["b"]);
});
