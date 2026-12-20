import { Check, ChevronDown, ChevronRight, PencilLine, Undo2, X } from "lucide-react";
import { AskButton } from "./DiscussionContext";
import { useState } from "react";
import type { AmbiguousWork, AssistantEvent, AssistantJobSnapshot, AssistantPoll, AssistantProposal, PlanStep, TextProposal } from "@/bridge";
import { IconButton } from "@/components/IconButton";
import { legacyReviewBatch, reviewFailureReason } from "@/components/failureType";
import { format, useMessages } from "@/locales";
import { compactNumber } from "./Dialogs";
import { CopyMessageButton } from "./CopyMessageButton";
import { MiniMarkdown } from "./MiniMarkdown";
import { Action, InlineDiff, type Resolve } from "./ProposalCard";
import { warningLines } from "./warnings";
import styles from "./AssistantPage.module.css";

type StepEvent = Extract<AssistantEvent, { kind: "thinking" | "tool" }>;
type TokensEvent = Extract<AssistantEvent, { kind: "tokens" }>;
type ShownEvent = Exclude<AssistantEvent, StepEvent | TokensEvent | { kind: "proposals" | "uncertainties" }>;
type Block =
  | { key: string; steps: StepEvent[] }
  | { key: string; event: ShownEvent }
  | { key: string; review: number }
  | { key: string; tokens: TokensEvent };

const SILENT_TOOLS = new Set(["ask_user", "propose_note", "update_plan"]);

export function buildBlocks(events: AssistantEvent[]): Block[] {
  const blocks: Block[] = [];
  let proposed = 0;
  let doubts = 0;
  let calls = 0;
  let hasOutcome = false;
  let planAt = -1;
  let spent: TokensEvent | null = null;
  const closeTurn = (key: string) => {
    if (proposed > 0) blocks.push({ key: `review-${key}`, review: proposed });
    if (spent && calls > 0 && !hasOutcome) blocks.push({
      key: `result-${key}`,
      event: { kind: "turn_report", reason: "legacy", seq: spent.seq, at: spent.at, calls, proposed, doubts },
    });
    if (spent) blocks.push({ key: `tokens-${key}`, tokens: spent });
    proposed = 0;
    doubts = 0;
    calls = 0;
    hasOutcome = false;
    planAt = -1;
    spent = null;
  };
  for (const event of events) {
    if (event.kind === "tool") calls += 1;
    if (["assistant", "ask", "note", "job_summary", "job_confirm", "job_notice", "job_checkpoint", "error", "stopped", "turn_report", "step_limit"].includes(event.kind))
      hasOutcome = true;
    if (event.kind === "job_summary") proposed = 0;
    if (event.kind === "proposals") {
      proposed += event.count;
      continue;
    }
    if (event.kind === "uncertainties") {
      doubts += event.count;
      continue;
    }
    if (event.kind === "tokens") {
      spent = event;
      continue;
    }
    if (event.kind === "tool" && event.ok && SILENT_TOOLS.has(event.tool)) continue;
    if (event.kind === "thinking" || event.kind === "tool") {
      const last = blocks[blocks.length - 1];
      if (last && "steps" in last) last.steps.push(event);
      else blocks.push({ key: String(event.seq), steps: [event] });
      continue;
    }
    if (event.kind === "user" && !event.steer_for) closeTurn(String(event.seq));
    // Only the latest plan of a turn is shown; earlier ones are superseded.
    if ((event.kind === "plan" || event.kind === "user") && planAt >= 0) {
      blocks.splice(planAt, 1);
      planAt = -1;
    }
    if (event.kind === "plan") planAt = blocks.length;
    blocks.push({ key: String(event.seq), event });
  }
  closeTurn("end");
  return blocks;
}

/** Plans shown elsewhere leave runs of steps behind; one run is one row. */
function joinSteps(blocks: Block[]): Block[] {
  const joined: Block[] = [];
  for (const block of blocks) {
    const last = joined[joined.length - 1];
    if (last && "steps" in last && "steps" in block) joined[joined.length - 1] = { ...last, steps: last.steps.concat(block.steps) };
    else joined.push(block);
  }
  return joined;
}

interface ChatProps {
  events: AssistantEvent[];
  running: boolean;
  stopping?: boolean;
  chatStart?: number;
  doing: AssistantPoll["doing"];
  canAnswer: boolean;
  busy?: boolean;
  inlineProposals?: AssistantProposal[];
  reviewTitle: string;
  hasEdits: boolean;
  openUncertainties: number;
  currentJob?: AssistantJobSnapshot | null;
  onResolve?: Resolve;
  onConfirmTargets?: (targetIds: string[]) => void;
  onRetryFailed?: () => void;
  onOpenRefusals?: () => void;
  onAnswer: (text: string) => void;
  noteAdded: (text: string) => boolean;
  onAddNote: (text: string) => void;
  onOpenProposals: (tab?: "proposals" | "uncertainties") => void;
  onRewind: (seq: number) => void;
}

export function Chat({
  events,
  running,
  stopping,
  chatStart,
  doing,
  canAnswer,
  busy = false,
  inlineProposals = [],
  reviewTitle,
  hasEdits,
  openUncertainties,
  currentJob,
  onResolve,
  onConfirmTargets,
  onRetryFailed,
  onOpenRefusals,
  onAnswer,
  noteAdded,
  onAddNote,
  onOpenProposals,
  onRewind,
}: ChatProps) {
  const m = useMessages().assistant;
  const blocks = joinSteps(buildBlocks(events).filter((block) =>
    !("event" in block && block.event.kind === "plan" &&
      ((block.event.job_id && block.event.job_id === currentJob?.id) ||
       (chatStart !== undefined && block.event.seq >= chatStart)))));
  const latestReview = blocks.filter(block => "review" in block || ("event" in block && block.event.kind === "job_summary")).at(-1);
  const summaries = events.filter((event) => event.kind === "job_summary");
  const latestSummary = summaries.at(-1);
  const latestByJob = new Map(summaries.map(event => [event.job_id, event.seq]));
  const jobIds = new Set(latestByJob.keys());
  if (currentJob) jobIds.add(currentJob.id);
  const lastUser = blocks.map((block) => ("event" in block ? block.event.kind : "")).lastIndexOf("user");
  const inlineTexts = inlineProposals.filter((item): item is TextProposal => item.kind === "text" && item.status === "pending" && !item.alternative && !item.stale && !item.core_conflict && item.conflict_dst === undefined);
  const showInline = !running && inlineTexts.length > 0 && inlineTexts.length <= 3 && !!onResolve;

  return (
    <div className={styles.thread}>
      {blocks.map((block, position) => {
        if ("steps" in block) return <Steps key={block.key} steps={block.steps} jobIds={jobIds} />;
        if ("event" in block && block.event.kind === "job_summary" && block.event.failed > 0 &&
          (latestByJob.get(block.event.job_id) !== block.event.seq ||
            (currentJob?.id === block.event.job_id && currentJob.status === "running"))) return null;
        if ("review" in block) {
          if (block !== latestReview || !hasEdits) return null;
          return (
            <button key={block.key} type="button" className={styles.reviewLink} onClick={() => onOpenProposals("proposals")}>
              <PencilLine size={16} aria-hidden />
              {reviewTitle}
              <ChevronRight size={14} aria-hidden />
            </button>
          );
        }
        if ("tokens" in block) return <Tokens key={block.key} usage={block.tokens} />;
        return (
          <EventBlock
            key={block.key}
            event={block.event}
            reviewTitle={block === latestReview && hasEdits ? reviewTitle : undefined}
            openUncertainties={block === latestReview ? openUncertainties : 0}
            answerable={canAnswer && !running && position > lastUser}
            canRewind={!running}
            onAnswer={onAnswer}
            noteAdded={noteAdded}
            onAddNote={onAddNote}
            onOpenProposals={onOpenProposals}
            onConfirmTargets={onConfirmTargets}
            liveJob={(block.event.kind === "job_notice" || (block.event.kind === "job_summary" && block.event.seq === latestSummary?.seq)) &&
              currentJob?.id === block.event.job_id && !running ? currentJob : undefined}
            onOpenRefusals={onOpenRefusals}
            onRetryFailed={onRetryFailed}
            onRewind={onRewind}
          />
        );
      })}
      {showInline && onResolve ? (
        <div className={styles.inlineProposalList}>
          {inlineTexts.map((item) => (
            <div key={item.id} className={styles.inlineProposalCard}>
              <div className={styles.inlineProposalHead}>
                <span className={styles.inlineProposalMeta}>
                  {[!item.src?.trim() && m.contextOnly, item.source_label].filter(Boolean).join(" · ")}
                </span>
                <span className={styles.inlineProposalActions}>
                  <AskButton threadKey={"proposal:" + item.id} />
                  <Action label={m.reject} disabled={busy} onClick={() => onResolve("reject", [item.id])}><X size={16} /></Action>
                  <Action label={m.accept} primary disabled={busy} onClick={() => onResolve("accept", [item.id])}><Check size={16} /></Action>
                </span>
              </div>
              <InlineDiff before={item.original_dst} after={item.suggested_dst} hunks={item.hunks} />
              {item.reason ? <div className={styles.inlineProposalReason}>{item.reason}</div> : null}
            </div>
          ))}
        </div>
      ) : null}
      {running && !stopping && !doing.pending_steering && doing.what === "thinking" && doing.text ? (
        <details className={styles.steps}>
          <summary className={styles.thoughtToggle}>{m.thinking}</summary>
          <div className={styles.thinkingText}>{doing.text}</div>
        </details>
      ) : running && !stopping && !doing.pending_steering && doing.what === "reply" && doing.text ? (
        <div className={styles.doing}>{doing.text}</div>
      ) : null}
    </div>
  );
}

function EventBlock({
  liveJob,
  event,
  reviewTitle,
  openUncertainties,
  answerable,
  canRewind,
  onAnswer,
  noteAdded,
  onAddNote,
  onOpenProposals,
  onConfirmTargets,
  onRetryFailed,
  onOpenRefusals,
  onRewind,
}: {
  liveJob?: AssistantJobSnapshot;
  event: ShownEvent;
  reviewTitle?: string;
  openUncertainties: number;
  answerable: boolean;
  canRewind: boolean;
  onAnswer: (text: string) => void;
  noteAdded: (text: string) => boolean;
  onAddNote: (text: string) => void;
  onOpenProposals: (tab?: "proposals" | "uncertainties") => void;
  onConfirmTargets?: (targetIds: string[]) => void;
  onRetryFailed?: () => void;
  onOpenRefusals?: () => void;
  onRewind: (seq: number) => void;
}) {
  const m = useMessages().assistant;
  switch (event.kind) {
    case "user":
      return (
        <div className={styles.userRow}>
          <IconButton size="sm" className={styles.rewind} label={m.rewind} disabled={!canRewind} onClick={() => onRewind(event.seq)}>
            <Undo2 size={14} />
          </IconButton>
          <CopyMessageButton text={event.text} label={m.copyInput} />
          <div className={styles.user}>{event.text}</div>
        </div>
      );
    case "assistant":
      return (
        <div>
          <MiniMarkdown text={event.text} />
          <CopyMessageButton text={event.text} label={m.copyReply} />
        </div>
      );
    case "ask":
      return (
        <div className={styles.ask}>
          <MiniMarkdown text={event.question} />
          <div className={styles.options}>
            {event.options.map((option) => (
              <button
                key={option}
                type="button"
                className={styles.option}
                disabled={!answerable}
                onClick={() => onAnswer(option)}
              >
                {option}
              </button>
            ))}
          </div>
        </div>
      );
    case "note": {
      const added = noteAdded(event.text);
      return (
        <div className={styles.noteProposal}>
          <span className={styles.noteText}>{event.text}</span>
          <button type="button" className={styles.option} disabled={added} onClick={() => onAddNote(event.text)}>
            {added ? m.noteAdded : m.addNote}
          </button>
        </div>
      );
    }
    case "plan":
      return <Plan steps={event.steps} />;
    case "warning": {
      const lines = warningLines(event);
      if (!lines.length) return null;
      return (
        <div className={styles.warning}>
          {lines.map((text, index) => (
            <div key={index}>{text}</div>
          ))}
        </div>
      );
    }
    case "compacted":
      return <div className={styles.divider}>{m.compacted}</div>;
    case "error":
      return <div className={styles.eventError}>{event.message}</div>;
    case "stopped":
      return <div className={styles.note}>{m.stopped}</div>;
    case "turn_report":
      return (
        <div className={styles.jobSummaryCard} role="status">
          <strong>{m.turnEnd[event.reason]}</strong>
          <div className={styles.jobSummaryMeta}>
            {format(m.turnReceipt, { calls: event.calls, proposed: event.proposed, doubts: event.doubts })}
          </div>
          {event.reason === "limit" && <button type="button" className={styles.option} disabled={!answerable}
            onClick={() => onAnswer(m.keepGoing)}>{m.keepGoing}</button>}
        </div>
      );
    case "step_limit":
      return (
        <div className={styles.noteProposal}>
          <span className={styles.noteText}>{m.stepLimit}</span>
          <button type="button" className={styles.option} disabled={!answerable} onClick={() => onAnswer(m.keepGoing)}>
            {m.keepGoing}
          </button>
        </div>
      );
    case "job_notice": {
      const remaining = liveJob?.refusals?.open ?? event.open;
      const title = remaining ? format(m.refusedOpen, { n: remaining }) : m.refusedHandled;
      return liveJob ? <button type="button" className={styles.reviewLink} onClick={onOpenRefusals}>{title}</button>
        : <div className={styles.note}>{title}</div>;
    }
    case "job_checkpoint":
      return <div className={styles.note} role="status">
        {event.reason === "term_confirmation" ? m.jobTermSaved :
          event.reason === "output_limit" ? m.jobOutputSaved : event.message || m.stopped}
        {" · "}{event.segments && event.reviewed !== undefined
          ? format(m.coverageReviewed, { n: event.reviewed + "/" + event.segments })
          : format(m.jobUnits, { done: event.done, total: event.total })}
      </div>;
    case "job_confirm":
      return (
        <JobConfirmCard works={event.ambiguous_works} disabled={!canRewind} onConfirm={onConfirmTargets} />
      );
    case "job_summary": {
      const counts = liveJob?.counts ?? event;
      const sample = liveJob?.sampling ?? event.sampling;
      const inherited = liveJob?.inherited ?? event.inherited;
      const stats = liveJob?.refusals;
      const failures = liveJob ? liveJob.units.filter(u => u.status === "failed" && liveJob.retryable !== false)
        .map(u => ({
          unit_id: u.id, label: event.failed_ranges.find(r => r.unit_id === u.id)?.label || u.chapter_title || u.target_label,
          error: u.error, uncovered_ranges: u.uncovered_ranges,
          remaining_count: u.uncovered_ranges?.length ? u.uncovered_ranges.reduce((n, r) => n + r.count, 0) : null,
        })) : event.failed_ranges;
      const remaining = failures.every(item => item.remaining_count != null)
        ? failures.reduce((total, item) => total + (item.remaining_count ?? 0), 0) : 0;
      return (
        <div className={styles.jobSummaryCard}>
          <div className={styles.jobSummaryHead}>
            <span>{sample ? m.sampleResult : counts.failed > 0 ? m.jobPartialTitle : m.jobSummaryTitle}</span>
            <span className={styles.count}>
              {format(m.jobUnits, { done: counts.done, total: counts.total })} · {format(m.jobRounds, { n: event.rounds })}
            </span>
          </div>
          <div className={styles.jobSummaryMeta}>
            {[
              !!event.coverage.scanned_books.length && format(m.coverageScanned, { n: event.coverage.scanned_books.length }),
              !!event.coverage.read_total && format(m.coverageRead, { n: event.coverage.read_total }),
              sample ? format(m.sampleProgress, {
                done: sample.reviewed, planned: sample.planned, checked: sample.checked, total: sample.total,
              }) : format(m.coverageReviewed, { n: liveJob?.coverage.reviewed_total ?? event.coverage.reviewed_total }),
              sample && format(m.sampleCount, { n: sample.flagged }),
              !!inherited && format(m.sampleReused, { n: inherited }),
              !!stats?.edited && format(m.refusedEdited, { n: stats.edited }),
              !!stats?.skipped && format(m.refusedSkipped, { n: stats.skipped }),
            ].filter(Boolean).join(" · ")}
          </div>
          {failures.length > 0 && (
            <details className={styles.failedRange}>
              <summary>
                {format(m.jobIncompleteRanges, { n: failures.length })}
                {remaining > 0 && <> · {format(m.jobRemainingSegments, { n: remaining })}</>}
              </summary>
              {failures.map((item) => {
                const reason = reviewFailureReason(item.error, m);
                return (
                  <div key={item.unit_id} className={styles.failedRange}>
                    <strong>{item.label}</strong>
                    {item.remaining_count != null && <span> · {format(m.jobRemainingSegments, { n: item.remaining_count })}</span>}
                    <div>{reason}</div>
                    {(reason !== item.error || item.remaining_count != null) && (
                      <details><summary>{m.jobErrorDetails}</summary>
                        {reason !== item.error && <div>{item.error}</div>}
                        {item.remaining_count != null && item.uncovered_ranges?.map(range => (
                          <div key={range.start_id}>{range.start_id} – {range.end_id}</div>
                        ))}
                      </details>
                    )}
                  </div>
                );
              })}
            </details>
          )}
          <div className={styles.options}>
            {reviewTitle && (
              <button type="button" className={styles.option} onClick={() => onOpenProposals("proposals")}>
                {reviewTitle}
              </button>
            )}
            {openUncertainties > 0 ? (
              <button type="button" className={styles.option} onClick={() => onOpenProposals("uncertainties")}>
                {m.uncertainties} ({openUncertainties})
              </button>
            ) : null}
            {!!stats?.open && onOpenRefusals && (
              <button type="button" className={styles.option} onClick={onOpenRefusals}>
                {format(m.refusedOpen, { n: stats.open })}
              </button>
            )}
            {liveJob && liveJob.retryable !== false && counts.failed > 0 && onRetryFailed ? (
              <button type="button" className={styles.option} disabled={!canRewind} onClick={onRetryFailed}>
                {m.jobRetryFailed}
              </button>
            ) : null}
          </div>
        </div>
      );
    }
  }
}

function JobConfirmCard({
  works,
  disabled,
  onConfirm,
}: {
  works: AmbiguousWork[];
  disabled: boolean;
  onConfirm?: (targetIds: string[]) => void;
}) {
  const m = useMessages().assistant;
  const [picked, setPicked] = useState<Record<string, string>>(() =>
    Object.fromEntries(works.map((work) => [`${work.work}|${work.volume}`, work.candidates[0]?.id ?? ""])),
  );
  return (
    <div className={styles.jobSummaryCard}>
      <div className={styles.jobSummaryHead}>
        <span>{m.confirmTargetTitle}</span>
      </div>
      {works.map((work) => {
        const key = `${work.work}|${work.volume}`;
        return (
          <div key={key} className={styles.confirmGroup}>
            <div className={styles.confirmWork}>
              {work.work}
              {work.volume ? ` · ${work.volume}` : ""}
            </div>
            <div className={styles.options}>
              {work.candidates.map((cand) => (
                <button
                  key={cand.id}
                  type="button"
                  className={`${styles.option} ${picked[key] === cand.id ? styles.optionActive : ""}`.trim()}
                  disabled={disabled}
                  onClick={() => setPicked((cur) => ({ ...cur, [key]: cand.id }))}
                >
                  {cand.label}
                </button>
              ))}
            </div>
          </div>
        );
      })}
      {onConfirm ? (
        <div className={styles.options}>
          <button
            type="button"
            className={styles.reviewLink}
            disabled={disabled}
            onClick={() => onConfirm(Object.values(picked).filter(Boolean))}
          >
            {m.confirmTarget}
          </button>
        </div>
      ) : null}
    </div>
  );
}

function Tokens({ usage }: { usage: TokensEvent }) {
  const m = useMessages().assistant;
  const exact = [
    `${m.tokensIn} ${usage.input_tokens.toLocaleString()}`,
    `${m.tokensOut} ${usage.output_tokens.toLocaleString()}`,
    `${m.tokensCached} ${usage.cached_input_tokens.toLocaleString()}`,
  ].join(" · ");
  return (
    <div className={styles.tokens} title={exact}>
      {m.tokensIn} {compactNumber(usage.input_tokens)} · {m.tokensOut} {compactNumber(usage.output_tokens)}
    </div>
  );
}

function Plan({ steps }: { steps: PlanStep[] }) {
  const m = useMessages().assistant;
  const done = steps.filter((step) => step.status === "done").length;
  return (
    <div className={styles.plan}>
      <div className={styles.planHead}>
        <span>{m.plan}</span>
        <span className={styles.count}>
          {done}/{steps.length}
        </span>
      </div>
      <ol className={styles.planList}>
        {steps.map((step, index) => (
          <li key={index} className={styles.planStep} data-status={step.status}>
            <span className={styles.planMark} aria-hidden="true">
              {step.status === "done" ? <Check size={12} /> : null}
            </span>
            <span>{step.text}</span>
          </li>
        ))}
      </ol>
    </div>
  );
}

function Steps({ steps, jobIds }: { steps: StepEvent[]; jobIds: Set<string> }) {
  const m = useMessages().assistant;
  const [open, setOpen] = useState(false);
  const tools = steps.filter((step) => step.kind === "tool");
  const thought = steps.some((step) => step.kind === "thinking");
  // A job owns recovery and reports unresolved ranges once. Keep each
  // attempt in the expanded history, including those from older sessions.
  const standalone = tools.filter(step => step.tool !== "batch_review" ||
    !step.call_id || !jobIds.has(step.call_id.split("-", 1)[0]));
  const partial = standalone.filter(step => step.partial).length;
  const failed = standalone.filter(step => !step.ok && !step.partial).length;
  const label =
    tools.length === 0 ? m.thought : format(thought ? m.thoughtAndSteps : m.steps, { n: tools.length });

  return (
    <div className={styles.steps}>
      <button type="button" className={styles.stepsHead} onClick={() => setOpen((value) => !value)} aria-expanded={open}>
        <span>{label}</span>
        {partial > 0 && <span className={styles.toolFailed}>{format(m.partialSteps, { n: partial })}</span>}
        {failed > 0 ? <span className={styles.toolFailed}>{format(m.failedSteps, { n: failed })}</span> : null}
        {open ? <ChevronDown size={14} aria-hidden /> : <ChevronRight size={14} aria-hidden />}
      </button>
      {open ? (
        <ol className={styles.stepList}>
          {steps.map((step) => (
            <li key={step.seq}>
              {step.kind === "thinking" ? (
                steps.length === 1 ? <div className={styles.thinkingText}>{step.text}</div> :
                  <details><summary className={styles.thoughtToggle}>{m.thought}</summary>
                    <div className={styles.thinkingText}>{step.text}</div>
                  </details>
              ) : <ToolStep step={step} />}
            </li>
          ))}
        </ol>
      ) : null}
    </div>
  );
}

const EDIT_TOOLS = new Set(["propose_edits", "replace_text", "table_edit", "epub_fix"]);

function ToolStep({ step }: { step: Extract<AssistantEvent, { kind: "tool" }> }) {
  const messages = useMessages();
  const m = messages.assistant;
  const checks = messages.translation.proofreadingPage.aiReviewChecks;
  const [open, setOpen] = useState(false);
  const isEdit = EDIT_TOOLS.has(step.tool) && step.proposed + step.rejected.length > 0;
  const batch = step.tool === "batch_review" ? step.batch ?? legacyReviewBatch(step.evidence) : undefined;
  const detail = batch ? format(m.coverageReviewed, { n: `${batch.reviewed}/${batch.total}` }) : step.partial ? step.summary : !step.ok
    ? m.toolFailed
    : isEdit
      ? [
          format(m.proposed, { n: step.proposed }),
          step.rejected.length > 0 ? format(m.rejected, { n: step.rejected.length }) : "",
        ]
          .filter(Boolean)
          .join(" · ")
      : step.summary;
  const evidence = batch ? "" : step.evidence;
  const expandable = step.rejected.length > 0 || Boolean((step.ok && evidence) || step.samples?.length);
  const report = batch ? [
    step.proposed > 0 && format(m.proposed, { n: step.proposed }),
    batch.total > batch.reviewed && format(m.jobRemainingSegments, { n: batch.total - batch.reviewed }),
    !!step.batch?.truncations && format(m.jobTruncations, {
      n: step.batch.truncations, tokens: (step.batch.truncated_output_tokens ?? 0).toLocaleString(),
    }),
    batch.failed > 0 && format(m.jobFailedRequests, { n: batch.failed }),
    batch.error && reviewFailureReason(batch.error, m),
  ].filter(Boolean).join(" · ") : !step.ok && (evidence || step.summary);

  return (
    <>
      <button
        type="button"
        className={styles.toolLine}
        onClick={() => expandable && setOpen((value) => !value)}
        aria-expanded={expandable ? open : undefined}
        disabled={!expandable}
      >
        <span className={styles.stepName}>{m.tools[step.tool] ?? step.tool}</span>
        {!batch && step.tool !== "propose_edits" && step.arguments ? (
          <span className={styles.toolArgs}>{step.arguments}</span>
        ) : null}
        <span className={step.ok ? styles.toolSummary : styles.toolFailed}>{detail}</span>
      </button>
      {report && <p className={step.ok ? styles.note : styles.toolError}>{report}</p>}
      {open ? (
        <ul className={styles.rejectedList}>
          {step.ok && evidence && <li className={styles.rejectedText}>{evidence}</li>}
          {step.samples?.map((sample) => (
            <li key={sample.id}>
              <details>
                <summary>{sample.id}</summary>
                {sample.src && <p>{sample.src}</p>}
                <p>{sample.dst}</p>
              </details>
            </li>
          ))}
          {step.rejected.map((item) => (
            <li key={item.segment_id}>
              <span className={styles.rejectedId}>{item.segment_id}</span>
              {item.failed.map((check) => format(checks[check] ?? check, { term: item.dropped_term })).join("、")}
              <div className={styles.rejectedText}>{item.suggested_dst}</div>
            </li>
          ))}
        </ul>
      ) : null}
    </>
  );
}
