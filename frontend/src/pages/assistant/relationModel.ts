import type { CoreRelation } from "@/bridge";

export type Fact = { row: CoreRelation; draft: boolean };
export type Character = {
  name: string;
  label: string;
  spellings: Set<string>;
  facts: Fact[];
  links: Map<string, Fact[]>;
};

const identity = (r: CoreRelation) => JSON.stringify([r.kind, r.name, r.translation, r.relation, r.related]);
const evidence = (r: CoreRelation) => JSON.stringify([r.name, r.related, r.quote]);

export function remainingDrafts(rows: CoreRelation[], drafts: CoreRelation[]) {
  const selected = new Set(rows.map(identity));
  const edited = new Set(rows.filter(r => r.quote).map(evidence));
  return drafts.filter(r => !selected.has(identity(r)) && !edited.has(evidence(r)));
}

/** A node may be named only as an endpoint. Never merge two original names by a shared translation. */
export function relationNetwork(rows: CoreRelation[], drafts: CoreRelation[]) {
  const nodes = new Map<string, Character>();
  const owners = new Map<string, string | null>();
  const node = (name: string) => {
    if (!nodes.has(name)) nodes.set(name, { name, label: name, spellings: new Set([name]), facts: [], links: new Map() });
    return nodes.get(name)!;
  };
  const facts = [...rows.map(row => ({ row, draft: false })), ...drafts.map(row => ({ row, draft: true }))];
  for (const { row } of facts) {
    const name = row.name.trim();
    if (!name) continue;
    const person = node(name);
    if (row.translation && person.label === name) person.label = row.translation;
    for (const spelling of [row.translation, ...(row.aliases ?? [])]) {
      if (!spelling) continue;
      person.spellings.add(spelling);
      owners.set(spelling, owners.has(spelling) && owners.get(spelling) !== name ? null : name);
    }
  }
  const link = (a: Character, b: Character, fact: Fact) => {
    if (!a.links.has(b.name)) a.links.set(b.name, []);
    a.links.get(b.name)!.push(fact);
  };
  for (const fact of facts) {
    const name = fact.row.name.trim();
    if (!name) continue;
    const from = node(name);
    const target = fact.row.related.trim();
    const to = target ? node(nodes.has(target) ? target : owners.get(target) ?? target) : from;
    if (to === from) from.facts.push(fact);
    else {
      link(from, to, fact);
      link(to, from, fact);
    }
  }
  return nodes;
}
