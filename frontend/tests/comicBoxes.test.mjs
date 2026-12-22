import assert from "node:assert/strict";
import test from "node:test";
import { centred, drawn, GRIPS, MIN_SIDE, moved, resized } from "../src/pages/comic/box.ts";

const page = { width: 400, height: 600 };

test("a moved box keeps its size and its middle on the page", () => {
  assert.deepEqual(moved([10, 20, 110, 60], 5.4, -3.6, page), [15, 16, 115, 56]);
  assert.deepEqual(moved([10, 20, 110, 60], 9999, 9999, page), [350, 580, 450, 620]);
  assert.deepEqual(moved([10, 20, 110, 60], -9999, -9999, page), [-50, -20, 50, 20]);
});

test("every grip moves only its own sides and cannot turn a box inside out", () => {
  const box = [100, 100, 200, 160];
  for (const [x, y] of GRIPS) {
    const [left, top, right, bottom] = resized(box, [x, y], 10, 10);
    assert.deepEqual(
      [left, top, right, bottom],
      [x < 0 ? 110 : 100, y < 0 ? 110 : 100, x > 0 ? 210 : 200, y > 0 ? 170 : 160],
    );
    for (const far of [-9999, 9999]) {
      const extreme = resized(box, [x, y], far, far);
      assert.ok(extreme[2] - extreme[0] >= MIN_SIDE && extreme[3] - extreme[1] >= MIN_SIDE);
    }
  }
});

test("a box can be drawn in every direction, inside the page, and not by accident", () => {
  assert.deepEqual(drawn([50, 80], [10, 20], page), [10, 20, 50, 80]);
  assert.deepEqual(drawn([350, 500], [900, 900], page), [350, 500, 400, 600]);
  assert.equal(drawn([10, 10], [13, 200], page), null);
});

test("a box added from the keyboard lies in the middle of the page", () => {
  assert.deepEqual(centred(page), [140, 270, 260, 330]);
});
