import assert from "node:assert/strict";
import test from "node:test";
import { relationNetwork, remainingDrafts } from "../src/pages/assistant/relationModel.ts";

const person = (name, translation, relation = "", related = "") =>
  ({ kind: "person", name, translation, relation, related, quote: "" });

test("one network retains the ensemble, reverse edges, multiple roles and independent people", () => {
  const members = Array.from({ length: 180 }, (_, i) => person("p" + i, "演员" + i, "成员", "剧团"));
  const extra = [person("p1", "演员1", "团长", "剧团"), person("p2", "演员2", "姐姐", "演员1"),
    person("p1", "演员1", "搭档", "p2"), person("访客", "路人")];
  const nodes = relationNetwork(members, extra);
  assert.equal(nodes.size, 182);
  assert.equal(nodes.get("剧团").links.size, 180);
  assert.equal(nodes.get("剧团").links.get("p1").length, 2);
  assert.deepEqual(nodes.get("p1").links.get("p2").map(f => f.row.relation), ["姐姐", "搭档"]);
  assert.equal(nodes.get("访客").facts[0].draft, true);
  assert.equal(nodes.get("p179").links.get("剧团")[0].draft, false);
});

test("only unambiguous aliases resolve to an original name", () => {
  const nodes = relationNetwork([{ ...person("원", "元"), aliases: ["队长"] }, person("준", "元")],
    [person("a", "", "队员", "队长"), person("b", "", "朋友", "元")]);
  assert.ok(nodes.get("원").links.has("a"));
  assert.equal(nodes.get("준").links.size, 0);
  assert.ok(nodes.get("元").links.has("b"));
});

test("editing one relationship leaves other endpoints and new evidence pending", () => {
  const a = { ...person("A", "甲", "同事", "B"), quote: "A B C" };
  const b = { ...a, related: "C" };
  const c = { ...a, relation: "邻居", quote: "A and B" };
  const d = person("D", "丁");
  assert.deepEqual(remainingDrafts([{ ...a, relation: "上司" }, d], [a, b, c, d]), [b, c]);
});
