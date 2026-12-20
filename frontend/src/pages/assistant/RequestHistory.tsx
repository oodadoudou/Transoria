import { ChevronLeft, ChevronRight, Download, RefreshCw } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { assistantBridge, dialogsBridge } from "@/bridge";
import type { AssistantPoll, AssistantRequest, AssistantRequestPage, LogFilter } from "@/bridge/client";
import { format, useMessages } from "@/locales";
import { Button } from "@/components/Button";
import { IconButton } from "@/components/IconButton";
import { Shell } from "./Dialogs";
import { errorText } from "./useAssistantSession";
import styles from "./Panels.module.css";
import css from "./RequestHistory.module.css";

export function RequestEntry({ row, messages }: { row: AssistantRequest; messages: ReturnType<typeof useMessages> }) {
  const { assistant: m, requestLog: log, translation } = messages;
  const t = m.log;
  const labels: Record<string, string> = { ...translation.proofreadingPage.aiReviewChecks, ...t };
  const kind = { chat: t.chat, compact: m.compact, discussion: m.askAgain, tool: log.phaseValidation,
    storage: t.storage, job: m.tools.review_job, review: m.tools.batch_review };
  const status = { completed: log.statusCompleted, failed: log.statusFailed, cancelled: log.statusCancelled,
    unknown: t.unknown, running: log.statusRunning };
  const label = row.block ? t[row.block] : row.rejected ? t.checks + " · " + row.rejected : status[row.status];
  const retry = row.reason === "context" ? t.moreContext : row.reason && labels[row.reason];
  const tokens = [row.input_tokens != null && format(log.inputTokens, { n: row.input_tokens }),
    row.output_tokens != null && format(log.outputTokens, { n: row.output_tokens }),
    row.reasoning_tokens != null && format(t.reasoning, { n: row.reasoning_tokens })].filter(Boolean).join(" · ");
  const date = new Date(row.timestamp);
  return <details className={css.entry}>
    <summary>
      <time title={date.toLocaleString()}>{Number.isNaN(+date) ? "—" : date.toTimeString().slice(0, 8)}</time>
      <strong data-alert={!!row.block || !!row.rejected || row.status === "failed"}>{label}</strong>
      <span>{retry || kind[row.kind]}{row.model_id && <small>{row.model_id}</small>}</span>
      <span>{row.duration_seconds != null && row.duration_seconds + log.secondsSuffix}</span>
      <span>{tokens}</span>
    </summary>
    <div className={css.body}>
      <div className={styles.changeMeta}>
        {[date.toLocaleString(), row.http_status && "HTTP " + row.http_status,
          row.winerror ? "WinError " + row.winerror : row.errno && "errno " + row.errno, row.code, row.format]
          .filter(Boolean).join(" · ")}
      </div>
      {(row.block || row.rejected) && !row.details?.length ? <div>{t.missing}</div> : null}
      {row.investigations?.map(item => <section key={item.key} className={styles.refusedRow}>
        <strong>{[item.term, item.old].filter(Boolean).join(" · ")} · {t[item.action]}</strong>
        <div className={styles.changeMeta}>
          {format(t.selection, { total: item.candidates, n: item.selected })}
          {item.recovered > 0 && <> · {format(t.recovered, { n: item.recovered })}</>}
        </div>
        {item.purpose && <div>{item.purpose}</div>}
        {item.reason && <div>
          {item.requested && item.requested !== item.action && labels[item.requested] && <span>{labels[item.requested]}</span>}
          {item.reason}
        </div>}
        {Object.entries(item.exclusions).map(([group, exclusion]) =>
          <div key={group}><span>{t.excluded} · {exclusion.id}</span>{exclusion.reason}</div>)}
        {!!item.evidence_ids.length && <div className={styles.changeMeta}>{t.evidence} {item.evidence_ids.join(", ")}</div>}
        {!!item.selected_ids.length && <div className={styles.changeMeta}>{t.targets} {item.selected_ids.join(", ")}</div>}
      </section>)}
      {row.details?.map((passage, i) => <section key={i} className={styles.refusedRow}>
        {passage.failed && <strong>{passage.failed.map(check =>
          format(labels[check] ?? check, { term: passage.term ?? "" })).join(" · ")}</strong>}
        <div><span>{passage.src ? m.doubtSource : m.refusedNoSource}</span>{passage.src}</div>
        <div><span>{m.doubtTranslation}</span>{passage.dst}</div>
        {passage.suggested && <div><span>{m.doubtFix}</span>{passage.suggested}</div>}
        {passage.reason && <div><span>{m.doubtReason}</span>{passage.reason}</div>}
      </section>)}
      <div className={styles.changeMeta}>
        {log.requestIndex} {row.request_id}
        {row.review && <> · {m.tools.batch_review} {row.review}</>}
        {row.parent && <> · {t.parent} {row.parent}</>}
        {!!row.targets?.length && <div>{t.targets} {row.targets.join(", ")}</div>}
        {!!row.cast_evidence?.length && <div>{t.castEvidence} {row.cast_evidence.join(", ")}</div>}
        {!!row.note_evidence?.length && <div>{t.noteEvidence} {row.note_evidence.join(", ")}</div>}
        {!!row.context?.length && <div>{t.moreContext} {row.context.join(", ")}</div>}
      </div>
    </div>
  </details>;
}

export function RequestHistory({ sessionId, running, live, onClose, onRefusals }: {
  running?: boolean;
  live?: AssistantPoll["doing"]["requests"];
  sessionId: string; onClose: () => void; onRefusals?: () => void;
}) {
  const messages = useMessages();
  const { requestLog: log, assistant: m } = messages;
  const [filter, setFilter] = useState<LogFilter>("all");
  const revision = running ? [live?.sent, live?.active, live?.failed].join("/") : "";
  const latest = useRef(revision);
  latest.current = revision;
  const list = useRef<HTMLDivElement>(null);
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [page, setPage] = useState<AssistantRequestPage>();
  const [error, setError] = useState("");
  const [saved, setSaved] = useState("");
  const [exporting, setExporting] = useState(false);
  const filters = { all: log.filterAll, blocked: m.log.blocked, checks: m.log.checks, failed: log.filterFailed };

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    setError("");
    setPage(undefined);
    const load = async () => {
      const requested = latest.current;
      try {
        const result = await assistantBridge.requests(sessionId, filter, offset);
        if (!active) return;
        setPage(result);
        setError("");
      } catch (err) {
        if (active) setError(errorText(err));
      }
      if (!active || offset || !requested) return;
      const check = () => {
        if (latest.current !== requested && !list.current?.scrollTop && !list.current?.querySelector("details[open]")) {
          void load();
        } else {
          timer = window.setTimeout(check, 1500);
        }
      };
      timer = window.setTimeout(check, 1500);
    };
    queueMicrotask(() => { if (active) void load(); });
    return () => { active = false; window.clearTimeout(timer); };
  }, [sessionId, filter, offset, refresh]);

  async function save() {
    setExporting(true);
    setSaved("");
    setError("");
    try {
      const folder = await dialogsBridge.chooseOutputDirectory();
      if (folder.path) setSaved((await assistantBridge.exportDiagnostics(sessionId, folder.path)).path);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setExporting(false);
    }
  }

  return <Shell title={log.title} onClose={onClose} foot={<div className={css.controls}>
    {onRefusals && <Button variant="ghost" onClick={onRefusals}>{m.refusedTitle}</Button>}
    <span className={styles.spacer} />
    {page && page.counts[filter] > page.size && <>
      <IconButton label={m.log.previous} disabled={!offset}
        onClick={() => setOffset(offset - page.size)}><ChevronLeft size={16} /></IconButton>
      {offset / page.size + 1} / {Math.ceil(page.counts[filter] / page.size)}
      <IconButton label={m.log.next}
        disabled={offset + page.size >= page.counts[filter]} onClick={() => setOffset(offset + page.size)}>
        <ChevronRight size={16} /></IconButton>
    </>}
    <Button variant="ghost" icon={<Download size={16} />}
      disabled={exporting || !page?.counts.all} onClick={() => void save()}>
      {m.log.export}
    </Button>
  </div>}>
    <div className={css.controls}>
      {(Object.keys(filters) as LogFilter[]).map(key =>
        <button key={key} className={`${css.filter} ${filter === key ? css.filterActive : ""}`.trim()} aria-pressed={filter === key}
          onClick={() => { setOffset(0); setFilter(key); }}>
          {filters[key]} {page?.counts[key]}
        </button>)}
      <span className={styles.spacer} />
      <IconButton label={log.refresh}
        onClick={() => { setOffset(0); setRefresh(n => n + 1); }}><RefreshCw size={16} /></IconButton>
    </div>
    {error && <span role="alert" className={styles.error}>{error}</span>}
    {saved && <span role="status" className={css.path}>{saved}</span>}
    {!error && !page && <span className={styles.empty}>{log.loading}</span>}
    {page && !page.rows.length && <span className={styles.empty}>{log.empty}</span>}
    {page && <div ref={list} className={css.list} key={filter + offset}>
      {page.rows.map(row => <RequestEntry key={row.request_id} row={row} messages={messages} />)}
    </div>}
  </Shell>;
}
