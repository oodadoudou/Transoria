import assert from "node:assert/strict";
import test from "node:test";
import { discussionTopic } from "../src/pages/assistant/discussionTopic.ts";

const view = { tab: "proposals", filter: "pending", selected: ["p1"] };
const cards = [{ kind: "text", status: "pending", id: "p1" }];

test("an aside binds only to one visible text proposal and keeps the question editable", () => {
  assert.deepEqual(discussionTopic(" /BTW  谁说的？ ", view, cards, []),
    { key: "proposal:p1", initial: "谁说的？" });
  assert.equal(discussionTopic("/btwxyz", view, cards, []), null);
  assert.equal(discussionTopic("继续查", view, cards, []), null);
});

test("empty, grouped, stale and ambiguous selections route to the picker, never steering", () => {
  for (const choice of [null, { ...view, selected: [] }, { ...view, selected: ["group"] },
    { ...view, selected: ["p1", "p2"] }, { ...view, filter: "accepted" }, { ...view, tab: "uncertainties" }]) {
    assert.deepEqual(discussionTopic("/btw", choice, cards, []), { key: "", initial: "" });
  }
});
