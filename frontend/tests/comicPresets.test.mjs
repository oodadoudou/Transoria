import assert from "node:assert/strict";
import test from "node:test";
import { isAsPreset, newPreset, planInUse, settingsFrom, shapeOf, withShape } from "../src/pages/comic/presets.ts";

const preset = (part = {}) => ({ ...newPreset("mine"), id: "p", ...part });
const model = (id, api_key_status = "present") => ({ id, api_key_status });
const same = (plan) => plan;

test("every shape survives being written down and read again", () => {
  const languages = { source_language: "ja", target_language: "zh" };
  for (const shape of ["ltr", "rtl", "strip"]) assert.equal(shapeOf(withShape(languages, shape)), shape);
});

test("a preset that names a shape decides it, one that does not keeps what the comic has", () => {
  const strip = { settings: null, layout: "strip" };
  const paged = { settings: null, layout: "paged" };
  assert.equal(shapeOf(settingsFrom(preset({ shape: "ltr" }), strip)), "ltr");
  assert.equal(shapeOf(settingsFrom(preset(), strip)), "strip");
  assert.equal(shapeOf(settingsFrom(preset({ source_language: "ja" }), strip)), "strip");
  assert.equal(shapeOf(settingsFrom(preset({ source_language: "ja" }), paged)), "rtl");
  assert.equal(shapeOf(settingsFrom(preset(), paged)), "ltr");
  const started = { settings: withShape({ source_language: "kr", target_language: "zh" }, "ltr"), layout: "strip" };
  assert.equal(shapeOf(settingsFrom(preset({ source_language: "ja" }), started)), "ltr");
});

test("the settings carry the languages of the preset and nothing else of it", () => {
  assert.deepEqual(settingsFrom(preset({ source_language: "en", target_language: "zh-Hant", shape: "rtl" }), { settings: null, layout: "strip" }), {
    source_language: "en",
    target_language: "zh-Hant",
    layout: "paged",
    right_to_left: true,
  });
});

test("a model that is gone is replaced by the usual one, then by any", () => {
  const { plan } = preset();
  const models = [model("a"), model("b")];
  assert.equal(planInUse({ ...plan, profile_id: "b" }, models, [], "a").profile_id, "b");
  assert.equal(planInUse({ ...plan, profile_id: "gone" }, models, [], "b").profile_id, "b");
  assert.equal(planInUse({ ...plan, profile_id: "gone" }, models, [], "gone too").profile_id, "a");
  assert.equal(planInUse(plan, [], [], null).profile_id, "");
});

test("nothing is painted by itself without an image model that can be used", () => {
  const plan = { ...preset().plan, paint: true, painter: "brush" };
  assert.equal(planInUse(plan, [], [model("brush")], null).paint, true);
  assert.equal(planInUse(plan, [], [model("brush", "missing")], null).paint, false);
  const gone = planInUse(plan, [], [model("other")], null);
  assert.deepEqual([gone.painter, gone.paint], ["", false]);
});

test("a comic changed in any part is no longer as its preset", () => {
  const mine = preset({ source_language: "ja" });
  const comic = { settings: settingsFrom(mine, { settings: null, layout: "paged" }), layout: "paged", plan: mine.plan };
  assert.equal(isAsPreset(comic, mine, same), true);
  assert.equal(isAsPreset({ ...comic, settings: null }, mine, same), false);
  assert.equal(isAsPreset({ ...comic, settings: { ...comic.settings, target_language: "en" } }, mine, same), false);
  assert.equal(isAsPreset({ ...comic, plan: { ...comic.plan, check: false } }, mine, same), false);
  assert.equal(isAsPreset(comic, { ...mine, shape: "strip" }, same), false);
  // The shape was left to the program, so another one is still as the preset says.
  assert.equal(isAsPreset({ ...comic, settings: withShape(mine, "strip") }, mine, same), true);
});
