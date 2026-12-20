import { useState } from "react";
import { Plus, X } from "lucide-react";
import { assistantBridge, type AssistantSource, type CoreRelation } from "@/bridge";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { ModalOverlay } from "@/components/ModalOverlay";
import { Select } from "@/components/Select";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { useMessages } from "@/locales";
import { errorText } from "./useAssistantSession";
import styles from "./Panels.module.css";

const emptyRow: CoreRelation = { kind: "person", name: "", translation: "", related: "", relation: "", quote: "" };
const fields = ["name", "translation", "relation", "related"] as const;

function matchingReference(target: AssistantSource, sources: AssistantSource[], path?: string) {
  const references = sources.filter(item => item.role === "source_ref" || item.role === "bilingual_ref");
  const matches = references.filter(item => item.work?.toLowerCase() === target.work?.toLowerCase() && item.volume === target.volume);
  const bilingual = matches.filter(item => item.role === "bilingual_ref");
  const preferred = bilingual.length ? bilingual : matches;
  const automatic = references.find(item => item.path && item.path === target.auto_reference_path) ||
    (target.reference_path == null && references.find(item => item.id && item.id === target.pair_with)) ||
    (preferred.length === 1 ? preferred[0] : undefined);
  const embedded = target.bilingual || target.kind === "task";
  const original = embedded ? target : path === undefined ? automatic : references.find(item => item.path === path);
  return { references, automatic, embedded, original };
}

export function ReferenceSelect({ target, sources, path, busy, onChange }: {
  target: AssistantSource;
  sources: AssistantSource[];
  path?: string;
  busy: boolean;
  onChange: (path?: string) => void;
}) {
  const c = useMessages().assistant.core;
  const { references, automatic, embedded } = matchingReference(target, sources, path);
  if (embedded || !references.length) return null;
  return (
    <Select className={styles.reference} label={c.reference} value={path ?? "auto"} disabled={busy}
      aria-label={c.reference} onChange={event => onChange(event.target.value === "auto" ? undefined : event.target.value)}>
      <option value="auto">{automatic ? c.automatic + " · " + automatic.label : c.select}</option>
      <option value="">{c.none}</option>
      {path && !references.some(ref => ref.path === path) && <option value={path} disabled>{c.select}</option>}
      {references.map(ref => <option value={ref.path} key={ref.path}>{ref.label}</option>)}
    </Select>
  );
}

function RelationGraph({ rows }: { rows: CoreRelation[] }) {
  const links = new Map<string, CoreRelation[]>();
  const labels = new Map<string, string>();
  const endpoints = new Set<string>();
  for (const row of rows) {
    if (!row.name) continue;
    if (row.translation && row.translation !== row.name) labels.set(row.name, row.translation);
    const group = links.get(row.name) ?? [];
    if (row.related || row.relation) group.push(row);
    if (row.related) endpoints.add(row.related);
    links.set(row.name, group);
  }
  const node = (name: string) => (
    <strong>{labels.get(name) || name}{labels.has(name) && <small>{name}</small>}</strong>
  );
  return <div className={styles.coreGraph}>
    {[...links].map(([name, edges]) => {
      if (!edges.length && endpoints.has(name)) return null;
      return <div className={styles.coreBranch} key={name}>
        {node(name)}
        <div>{edges.map((row, i) => <div key={i} className={styles.coreEdge}>
          {row.related ? <><span>{row.relation}</span>{node(row.related)}</> : <div>{row.relation}</div>}
        </div>)}</div>
      </div>;
    })}
  </div>;
}

function sameRelation(a: CoreRelation, b: CoreRelation) {
  return a.name === b.name && a.relation === b.relation && a.related === b.related && a.translation === b.translation;
}

export function RelationsDialog({ target, sources, running, progress, onClose, onConfirm }: {
  running: boolean;
  progress?: string;
  target: AssistantSource;
  sources: AssistantSource[];
  onClose: () => void;
  onConfirm: (original: AssistantSource, next: AssistantSource) => Promise<void>;
}) {
  const m = useMessages().assistant;
  const c = m.core;
  // Polls supply new drafts. Keep the edit buffer and its original version until explicit confirmation.
  const [initial] = useState(target);
  const [rows, setRows] = useState(initial.core_relations ?? []);
  const [path, setPath] = useState(target.reference_path ?? undefined);
  const [busy, setBusy] = useState(false);
  const [graph, setGraph] = useState(false);
  const [error, setError] = useState("");
  const [usage, setUsage] = useState(0);
  const close = () => { if (!busy) onClose(); };
  useEscapeKey(close);

  const save = async () => {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await onConfirm(initial, { ...target, reference_path: path ?? null, core_relations: rows });
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const { original } = matchingReference(target, sources, path);
  const drafts = path === (target.reference_path ?? undefined)
    ? (target.relation_drafts ?? []).filter(item => !rows.some(row => sameRelation(item, row) ||
        (row.quote && row.quote === item.quote && row.name === item.name && row.related === item.related)))
    : [];
  const update = (index: number, patch: Partial<CoreRelation>) =>
    setRows(current => current.map((row, i) => i === index ? { ...row, ...patch } : row));

  const generate = async () => {
    if (!original || busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await assistantBridge.draftRelations(original);
      setUsage(result.usage.input_tokens + result.usage.output_tokens);
      if (!result.rows.length) setError(c.noEvidence);
      setRows(current => {
        const keys = new Set(current.map(row => JSON.stringify([row.name, row.relation, row.related])));
        const fresh = result.rows.filter(row => {
          const key = JSON.stringify([row.name, row.relation, row.related]);
          if (keys.has(key)) return false;
          keys.add(key);
          return true;
        });
        return [...current, ...fresh].slice(0, 24);
      });
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <ModalOverlay className={styles.dialogOverlay} role="dialog" aria-modal="true" aria-label={c.relations} onClick={close}>
      <div className={styles.dialog + " " + styles.dialogResizable} onClick={event => event.stopPropagation()}>
        <div className={styles.dialogHead}>
          <span className={styles.coreTitle} title={target.label}>{c.relations} · {target.label}</span>
          <IconButton label={m.close} onClick={close}><X size={16} /></IconButton>
        </div>
        <div className={styles.dialogBody}>
          <ReferenceSelect target={target} sources={sources} path={path} busy={busy || running} onChange={setPath} />
          <div className={styles.coreBar}>
            {original && !running && <Button variant="ghost" disabled={busy || rows.length >= 24} onClick={() => void generate()}>
              {busy ? c.generating : c.generate}
            </Button>}
            {progress && <span role="status">{progress}</span>}
            {usage > 0 && <span>{c.draft} · {c.usage} {usage.toLocaleString()} tokens</span>}
            <span className={styles.spacer} />
            <Button variant="ghost" disabled={!rows.length && !drafts.length} onClick={() => setGraph(!graph)}>{graph ? c.table : c.graph}</Button>
          </div>
          {error && <div role="alert">{error}</div>}
          {drafts.length > 0 && <section>
            <strong aria-live="polite">{c.draft} · {drafts.length}</strong>
            {graph ? <RelationGraph rows={drafts} /> : drafts.map(row => (
              <div className={styles.coreBar} key={JSON.stringify(row)}>
                <details className={styles.coreQuote}>
                  <summary>{[row.name, row.translation && row.translation !== row.name && row.translation,
                    [row.relation, row.related].filter(Boolean).join(" → ")].filter(Boolean).join(" · ")}</summary>
                  {row.basis === "src" ? c.original : c.translation} · {row.quote}
                </details>
                <IconButton size="sm" disabled={rows.length >= 24 || busy}
                  label={c.add} aria-label={c.add + " " + row.name} onClick={() => setRows([...rows, row])}>
                  <Plus size={14} />
                </IconButton>
              </div>
            ))}
          </section>}
          {graph && running && !progress && !rows.length && !drafts.length && <span className={styles.targetMeta}>{c.noDraft}</span>}
          {rows.length > 0 && <strong>{c.selected} · {rows.length}</strong>}
          {graph ? <RelationGraph rows={rows} /> : <>
            {rows.length === 0 && !drafts.length && !busy && !progress && <span className={styles.targetMeta}>{running ? c.noDraft : c.noRows}</span>}
            {rows.length > 0 && <div className={styles.coreGrid}>
              <span>{c.kind}</span>{fields.map(field => <span key={field}>{c[field]}</span>)}
            </div>}
            {rows.map((row, index) => (
              <div key={index}>
                <div className={styles.coreGrid}>
                  <Select variant="field" disabled={busy} aria-label={c.kind} value={row.kind}
                    onChange={event => update(index, { kind: event.target.value as CoreRelation["kind"] })}>
                    {(["person", "organization", "term"] as const).map(kind => <option key={kind} value={kind}>{c[kind]}</option>)}
                  </Select>
                  {fields.map(field => <input disabled={busy} key={field} aria-label={c[field]} value={row[field]}
                    maxLength={160} onChange={event => update(index, { [field]: event.target.value, ...(field === "name" && { aliases: undefined }) })} />)}
                  <IconButton disabled={busy} label={c.remove}
                    onClick={() => setRows(current => current.filter((_, i) => i !== index))}><X size={14} /></IconButton>
                </div>
                {row.quote && <details className={styles.coreQuote}><summary>{row.basis === "dst" ? c.translation : c.original}</summary>{row.quote}</details>}
              </div>
            ))}
            {rows.length < 24 && <div><Button variant="ghost" icon={<Plus size={16} />} disabled={busy} onClick={() => setRows([...rows, emptyRow])}>
              {c.add}</Button></div>}
          </>}
        </div>
        <div className={styles.dialogFoot}>
          <Button variant="ghost" disabled={busy} onClick={close}>{m.cancel}</Button>
          <Button disabled={busy || rows.some(row => !row.name.trim())} onClick={() => void save()}>{c.confirm}</Button>
        </div>
      </div>
    </ModalOverlay>
  );
}
