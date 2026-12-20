import { useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Minus, Plus, Scan } from "lucide-react";
import type { CoreRelation } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { SearchField } from "@/components/SearchField";
import { useMessages } from "@/locales";
import { relationNetwork, type Character, type Fact } from "./relationModel";
import css from "./RelationGraph.module.css";

function Name({ person }: { person: Character }) {
  return <><strong>{person.label}</strong>{person.name !== person.label && <small>{person.name}</small>}</>;
}

function caption({ row }: Fact) {
  return [row.name, row.relation, row.related].filter(Boolean).join(" → ");
}

export function RelationGraph({ rows, drafts, confirmed }: { confirmed: boolean; rows: CoreRelation[]; drafts: CoreRelation[] }) {
  const { assistant: m, common } = useMessages();
  const c = m.core;
  const nodes = useMemo(() => relationNetwork(rows, drafts), [rows, drafts]);
  const people = [...nodes.values()].sort((a, b) => b.links.size - a.links.size);
  const [picked, setPicked] = useState(people[0]?.name);
  const focus = nodes.get(picked) ?? people[0];
  const [query, setQuery] = useState("");
  const matches = people.filter(p => [...p.spellings].some(s => s.toLowerCase().includes(query.trim().toLowerCase())));
  const [zoom, setZoom] = useState(1);
  const [fit, setFit] = useState(1);
  const scale = fit * zoom;
  const view = useRef<HTMLDivElement>(null);
  const arrow = useId().replace(/:/g, "");
  const peers = [...focus?.links ?? []];
  const count = peers.length;
  // Switch to a vertical tree when the ring would no longer fit the panel.
  const tree = count > 8;
  const rx = tree ? 250 : Math.max(212, count * 30);
  const ry = tree ? (Math.ceil(count / 2) - 1) * 36 : count < 3 ? 0 : count > 6 ? 146 : 128;
  const cx = rx + 74, cy = ry + 40;
  const points = peers.map(([key, facts], i) => {
    const angle = 2 * Math.PI * i / count;
    const dx = tree ? (i % 2 ? -rx : rx) : rx * Math.cos(angle);
    const dy = tree ? Math.floor(i / 2) * 72 - ry : ry * Math.sin(angle);
    const inset = tree ? 68 / rx : Math.min(68 / Math.abs(dx), 30 / Math.abs(dy));
    const x = cx + dx, y = cy + dy;
    const path = tree
      ? `M${cx + dx * inset} ${cy} H${cx + Math.sign(dx) * 84} V${y} H${x - dx * inset}`
      : `M${cx + dx * inset} ${cy + dy * inset} L${x - dx * inset} ${y - dy * inset}`;
    return { key, facts, x, y, dx, dy, path };
  });
  const links = tree ? [] : points.flatMap((a, i) => points.slice(i + 1).flatMap(b => {
    const facts = nodes.get(a.key)!.links.get(b.key);
    if (!facts) return [];
    // Bend peer links away from the focused character.
    const opposite = Math.hypot(a.dx + b.dx, a.dy + b.dy) < 1;
    const qx = cx + (opposite ? a.dy : (a.dx + b.dx) * .68);
    const qy = cy + (opposite ? -a.dx * .68 : (a.dy + b.dy) * .68);
    return [{ a, b, facts, path: `M${a.x} ${a.y} Q${qx} ${qy} ${b.x} ${b.y}` }];
  }));
  const center = () => {
    const box = view.current;
    if (box) {
      box.scrollLeft = (box.scrollWidth - box.clientWidth) / 2;
      box.scrollTop = (box.scrollHeight - box.clientHeight) / 2;
    }
  };
  useLayoutEffect(() => {
    const box = view.current;
    if (!box) return;
    const observer = new ResizeObserver(() => {
      setFit(Math.max(.75, Math.min(1, box.clientWidth / (2 * cx), tree ? 1 : box.clientHeight / (2 * cy))));
      center();
    });
    observer.observe(box);
    return () => observer.disconnect();
  }, [cx, cy, tree, !!focus]);
  useLayoutEffect(center, [focus?.name, count, scale]);
  if (!focus) return null;
  const choose = (name: string) => {
    setPicked(name);
    setQuery("");
    center();
  };
  const names = [...focus.spellings].join(" · ");
  const describe = ({ row }: Fact) => [
    nodes.get(row.name.trim())?.label ?? row.name,
    row.relation,
    nodes.get(row.related.trim())?.label ?? row.related,
  ].filter(Boolean).join(" → ");
  const properties = focus.facts.map(f => f.row.relation).filter(Boolean);
  return <div className={css.graph}>
    <aside className={css.directory}>
      <SearchField value={query} onChange={setQuery} label={common.search}
        onKeyDown={e => { if (e.key === "Enter" && !e.nativeEvent.isComposing && matches[0]) choose(matches[0].name); }} />
      <div className={css.people}>
        {!matches.length && <span>{c.noMatch}</span>}
        {matches.map(person => <button key={person.name} type="button" aria-pressed={person === focus}
          onClick={() => choose(person.name)} title={[...person.spellings].join(" · ")}>
          <div><Name person={person} /></div><small>{person.links.size || ""}</small>
        </button>)}
      </div>
    </aside>
    <div className={css.network}>
      <header>
        <span>{focus.label} · {c.connections} {count}</span>
        <IconButton label={c.zoomOut} size="sm" disabled={zoom <= .5} onClick={() => setZoom(z => z - .25)}><Minus size={15} /></IconButton>
        <IconButton label={c.center} size="sm" onClick={() => { setZoom(1); center(); }}><Scan size={15} /></IconButton>
        <IconButton label={c.zoomIn} size="sm" disabled={zoom >= 2} onClick={() => setZoom(z => z + .25)}><Plus size={15} /></IconButton>
      </header>
      <div className={css.view} ref={view} tabIndex={0} aria-label={c.graph}>
        <div className={css.sheet} style={{ width: cx * 2 * scale, height: cy * 2 * scale }}>
          <div className={css.canvas} style={{ width: cx * 2, height: cy * 2, transform: `scale(${scale})` }}>
            <svg width="100%" height="100%" aria-hidden>
              <defs><marker id={arrow} refX={6} refY={4} markerWidth={8} markerHeight={8} orient="auto-start-reverse">
                <path d="M1 1L6 4L1 7" fill="none" stroke="currentColor" />
              </marker></defs>
              {links.map(({ a, b, facts, path }) => <path key={JSON.stringify([a.key, b.key])}
                d={path} fill="none" stroke="var(--action-link)" opacity=".55"
                strokeDasharray={facts.every(f => f.draft) ? "3 4" : undefined}>
                <title>{facts.map(caption).join("\n")}</title>
              </path>)}
              {points.map(({ key, facts, path }) => {
                const end = (forward: boolean) => facts.some(f => (f.row.name.trim() === focus.name) === forward)
                  ? `url(#${arrow})` : undefined;
                return <path key={key} d={path} fill="none"
                  stroke="currentColor" strokeDasharray={facts.every(f => f.draft) ? "4 4" : undefined}
                  markerStart={end(false)} markerEnd={end(true)} />;
              })}
            </svg>
            <div className={css.hub} style={{ left: cx, top: cy }} title={names}><Name person={focus} />
              {!!properties.length && <small>{properties.join(" · ")}</small>}
            </div>
            {points.map(({ key, facts, x, y, dx, dy }) => <div key={key}>
              <span className={css.edge} title={facts.map(caption).join("\n")} style={{ left: cx + dx * (tree ? .54 : .5), top: tree ? y : cy + dy / 2 }}>
                {facts[0].row.relation}{facts.length > 1 && ` +${facts.length - 1}`}
              </span>
              <button type="button" className={css.node} style={{ left: x, top: y }} onClick={() => choose(key)}
                title={facts.map(caption).join("\n")}><Name person={nodes.get(key)!} /></button>
            </div>)}
          </div>
        </div>
      </div>
      <div className={css.evidence} key={focus.name}>
        {[...focus.facts, ...peers.flatMap(([, facts]) => facts), ...links.flatMap(link => link.facts)].map((fact, i) => <details key={JSON.stringify([i, fact.row])}>
          <summary>{describe(fact)}<small>{fact.draft ? c.draft : confirmed ? m.confirmed : c.selected}</small></summary>
          {fact.row.quote || caption(fact)}
        </details>)}
      </div>
    </div>
  </div>;
}
