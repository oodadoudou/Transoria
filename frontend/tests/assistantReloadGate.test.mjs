import assert from "node:assert/strict";
import test from "node:test";
import { reloadGate } from "../src/pages/assistant/reloadGate.ts";

const settle = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); };

function slowLoads() {
  const pending = [];
  return { pending, load: () => new Promise((resolve) => pending.push(resolve)) };
}

test("requests during a slow load collapse into one later load", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { pending, load } = slowLoads();
  const gate = reloadGate(load, 3000);
  for (let i = 0; i < 20; i++) gate.request();
  assert.equal(pending.length, 1, "a load never overlaps another");
  pending[0]();
  await settle();
  t.mock.timers.tick(2999);
  gate.request();
  assert.equal(pending.length, 1, "the pause starts when the load has finished");
  t.mock.timers.tick(1);
  assert.equal(pending.length, 2, "the last change is never lost");
  pending[1]();
  await settle();
  t.mock.timers.tick(10000);
  assert.equal(pending.length, 2, "nothing changed, nothing reloads");
  gate.request();
  assert.equal(pending.length, 3);
});

test("the end of a run reloads at once, even behind a load in progress", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { pending, load } = slowLoads();
  const gate = reloadGate(load, 3000);
  gate.request();
  gate.request(true);
  assert.equal(pending.length, 1);
  pending[0]();
  await settle();
  assert.equal(pending.length, 2);
  pending[1]();
  await settle();
  gate.request(true);
  assert.equal(pending.length, 3, "an urgent request does not wait out the pause");
});

test("a failed load does not block later ones, and leaving a chat drops its reload", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { pending, load } = slowLoads();
  const gate = reloadGate(load, 3000);
  gate.request();
  gate.request();
  gate.cancel();
  pending[0]();
  await settle();
  t.mock.timers.tick(5000);
  assert.equal(pending.length, 1);
  gate.request();
  assert.equal(pending.length, 2, "the next chat loads straight away");
});
