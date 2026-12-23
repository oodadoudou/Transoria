import assert from "node:assert/strict";
import test from "node:test";
import { firstScreen, followed, isFinished, ownStages, promptEdit, reachable, screenAfter, screenToOpen, secondsFor, settingsOf, usualPrompt, withPrompt, withSource } from "../src/pages/comic/steps.ts";

const job = (part = {}) => ({
  status: "stopped",
  settings: {},
  counts: {},
  exported: "",
  paused_at: "",
  progress: null,
  spent: {},
  ...part,
});
const at = (step, part = {}) => job({ status: "running", progress: { step, done: 0, total: 1 }, ...part });

test("a screen opens once there is something to see", () => {
  assert.deepEqual(reachable(job({ settings: null })), ["confirm"]);
  assert.deepEqual(reachable(job()), ["confirm", "texts"]);
  assert.deepEqual(reachable(job({ counts: { texts: 3 } })), ["confirm", "texts", "terms"]);
  assert.deepEqual(reachable(job({ counts: { texts: 3 }, paused_at: "terms" })), ["confirm", "texts", "terms", "translation"]);
  assert.equal(reachable(job({ status: "completed" })).length, 5);
});

test("a job opens where it stands", () => {
  assert.equal(firstScreen(job({ settings: null })), "confirm");
  assert.equal(firstScreen(job({ paused_at: "terms" })), "terms");
  assert.equal(firstScreen(job({ paused_at: "story" })), "texts");
  assert.equal(firstScreen(at("erase")), "translation");
  assert.equal(firstScreen(job({ status: "completed" })), "translation");
});

test("only who watches a step is taken to the next", () => {
  assert.equal(followed(at("story"), at("terms"), "texts"), "terms");
  assert.equal(followed(at("terms"), at("translate"), "terms"), "translation");
  assert.equal(followed(at("story"), at("terms"), "confirm"), null);
  assert.equal(followed(at("terms"), job({ paused_at: "terms" }), "terms"), null);
  assert.equal(followed(at("story"), job({ paused_at: "terms" }), "texts"), "terms");
  assert.equal(followed(at("paint"), job({ status: "completed" }), "translation"), null);
  assert.equal(followed(job(), at("terms"), "texts"), null);
  // Reading one text again on a finished comic is no reason to leave it.
  assert.equal(followed(at("read"), job({ status: "completed" }), "texts"), null);
  assert.equal(followed(at("read", { paused_at: "terms" }), job({ paused_at: "terms" }), "texts"), null);
});

test("what is done says so, with its time", () => {
  assert.equal(screenAfter("story"), "terms");
  assert.equal(screenAfter("terms"), "translation");
  assert.equal(screenAfter(""), null);
  assert.equal(isFinished(job({ paused_at: "terms" }), "texts"), true);
  assert.equal(isFinished(job({ paused_at: "terms" }), "translation"), false);
  assert.equal(isFinished(job(), "texts"), false);
  assert.equal(secondsFor(job({ spent: { find: 2, read: 3, terms: 9 } }), "texts"), 5);
});

test("a trial waits with its translation and goes on from the start", () => {
  const tried = job({ paused_at: "trial", counts: { texts: 40, translated: 24 } });
  assert.equal(firstScreen(tried), "translation");
  assert.equal(followed(at("terms"), tried, "terms"), "translation");
  assert.equal(followed(at("shorten"), tried, "translation"), null);
  assert.equal(screenAfter("trial"), "texts");
  for (const screen of ["texts", "terms", "translation"]) assert.equal(isFinished(tried, screen), false);
  assert.equal(secondsFor(job({ spent: { translate: 4, check: 3, shorten: 2, story: 9 } }), "translation"), 9);
});

test("a prompt is kept only when it says something else than the preset", () => {
  assert.equal(promptEdit("Translate freely.", "Translate."), "Translate freely.");
  assert.equal(promptEdit(" Translate.\n", "Translate."), "");
  assert.equal(promptEdit("  \n", "Translate."), "");
});

test("another preset replaces a rewritten prompt and nothing else", () => {
  const plan = { profile_id: "m", prompt: "mine", stages: { terms: { pause: true }, translate: { profile_id: "", prompt_id: "a", pause: true } } };
  assert.deepEqual(withPrompt(plan, "b"), {
    profile_id: "m",
    prompt: "",
    stages: { terms: { pause: true }, translate: { profile_id: "", prompt_id: "b", pause: true } },
  });
  assert.equal(plan.prompt, "mine");
});

const plan = (part = {}, stages = {}) => ({
  profile_id: "main",
  paint: false,
  check: true,
  check_model: "",
  prompt: "",
  stages: Object.fromEntries(
    ["read", "story", "terms", "translate"].map((stage) => [stage, { profile_id: "", prompt_id: "", pause: false, ...stages[stage] }]),
  ),
  ...part,
});

test("a folded setting that differs from the usual one is named", () => {
  assert.deepEqual(ownStages(plan(), true), []);
  assert.deepEqual(ownStages(plan({}, { terms: { prompt_id: "default-comic-terms-zh", pause: true } }), true), []);
  assert.deepEqual(ownStages(plan({}, { translate: { prompt_id: "mine" } }), true), []);
  assert.deepEqual(ownStages(plan({}, { read: { profile_id: "eyes" }, terms: { prompt_id: "mine" } }), true), ["read", "terms"]);
  assert.deepEqual(ownStages(plan({ check: false }), true), ["check"]);
  assert.deepEqual(ownStages(plan({ check_model: "other" }), true), ["check"]);
  assert.deepEqual(ownStages(plan({ paint: true }), true), ["paint"]);
  assert.deepEqual(ownStages(plan({ paint: true }), false), []);
});

test("choosing the target as the source moves the target", () => {
  assert.deepEqual(withSource({ source_language: "kr", target_language: "zh" }, "zh"), { source_language: "zh", target_language: "zh-Hant" });
  assert.deepEqual(withSource({ source_language: "kr", target_language: "zh" }, "ja"), { source_language: "ja", target_language: "zh" });
});

test("a comic without settings starts with the suggested languages", () => {
  const suggested = { source_language: "en", target_language: "zh-Hant" };
  assert.deepEqual(settingsOf({ settings: null, suggested, layout: "strip" }), { ...suggested, layout: "strip", right_to_left: false });
  const own = { source_language: "ja", target_language: "en", layout: "paged", right_to_left: true };
  assert.equal(settingsOf({ settings: own, suggested: null, layout: "strip" }), own);
});

test("a comic opens on the screen where it was left, while nothing runs", () => {
  const at = (screen, part = {}) => screenToOpen(job({ counts: { texts: 3, translated: 3 }, status: "completed", place: { screen, book: "", pages: {} }, ...part }));
  assert.equal(at("texts"), "texts");
  assert.equal(at("terms"), "terms");
  assert.equal(at("confirm"), "translation");
  assert.equal(at("texts", { place: null }), "translation");
  assert.equal(at("texts", { status: "running", progress: { step: "translate", done: 0, total: 1 } }), "translation");
  assert.equal(at("export", { status: "stopped", counts: {} }), "texts");
});

test("the usual prompt is English as soon as the app or the translation is", () => {
  assert.equal(usualPrompt("comic_translation", "zh", "zh"), "default-comic-translation-zh");
  assert.equal(usualPrompt("comic_translation", "zh", "zh-Hant"), "default-comic-translation-zh");
  assert.equal(usualPrompt("comic_translation", "en", "zh"), "default-comic-translation-en");
  assert.equal(usualPrompt("comic_story", "zh", "en"), "default-comic-story-en");
});
