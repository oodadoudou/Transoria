import { useState } from "react";
import type { AssistantEvent, AssistantPoll, PlanStep } from "@/bridge";
import { CheckIcon, ChevronDownIcon, UndoIcon } from "@/components/Icon";
import { format, useMessages } from "@/locales";
import { compactNumber } from "./Dialogs";
import { MiniMarkdown } from "./MiniMarkdown";
import styles from "./AssistantPage.module.css";

type StepEvent = Extract<AssistantEvent, { kind: "thinking" | "tool" }>;
type TokensEvent = Extract<AssistantEvent, { kind: "tokens" }>;
type ShownEvent = Exclude<AssistantEvent, StepEvent | TokensEvent | { kind: "proposals" }>;
type Block =
  | { key: string; steps: StepEvent[] }
  | { key: string; event: ShownEvent }
  | { key: string; review: number }
  | { key: string; tokens: TokensEvent };

const SILENT_TOOLS = new Set(["ask_user", "propose_note", "update_plan"]);

export function buildBlocks(events: AssistantEvent[]): Block[] {
  const blocks: Block[] = [];
  let proposed = 0;
  let planAt = -1;
  let spent: TokensEvent | null = null;
  const closeTurn = (key: string) => {
    if (proposed > 0) blocks.push({ key: `review-${key}`, review: proposed });
    if (spent) blocks.push({ key: `tokens-${key}`, tokens: spent });
    proposed = 0;
    planAt = -1;
    spent = null;
  };
  for (const event of events) {
    if (event.kind === "proposals") {
      proposed += event.count;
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
    if (event.kind === "user") closeTurn(String(event.seq));
    // Only the latest plan of a turn is shown; earlier ones are superseded.
    if (event.kind === "plan" && planAt >= 0) blocks.splice(planAt, 1);
    if (event.kind === "plan") planAt = blocks.length;
    blocks.push({ key: String(event.seq), event });
  }
  closeTurn("end");
  return blocks;
}

interface ChatProps {
  events: AssistantEvent[];
  running: boolean;
  doing: AssistantPoll["doing"];
  canAnswer: boolean;
  onAnswer: (text: string) => void;
  noteAdded: (text: string) => boolean;
  onAddNote: (text: string) => void;
  onOpenProposals: () => void;
  onRewind: (seq: number) => void;
}

export function Chat({
  events,
  running,
  doing,
  canAnswer,
  onAnswer,
  noteAdded,
  onAddNote,
  onOpenProposals,
  onRewind,
}: ChatProps) {
  const m = useMessages().assistant;
  const blocks = buildBlocks(events);
  const lastUser = blocks.map((block) => ("event" in block ? block.event.kind : "")).lastIndexOf("user");

  return (
    <div className={styles.thread}>
      {blocks.map((block, position) => {
        if ("steps" in block) return <Steps key={block.key} steps={block.steps} />;
        if ("review" in block) {
          return (
            <button key={block.key} type="button" className={styles.reviewLink} onClick={onOpenProposals}>
              {format(m.reviewProposals, { n: block.review })}
            </button>
          );
        }
        if ("tokens" in block) return <Tokens key={block.key} usage={block.tokens} />;
        return (
          <EventBlock
            key={block.key}
            event={block.event}
            answerable={canAnswer && !running && position > lastUser}
            canRewind={!running}
            onAnswer={onAnswer}
            noteAdded={noteAdded}
            onAddNote={onAddNote}
            onRewind={onRewind}
          />
        );
      })}
      {running ? (
        <div className={styles.doing}>
          <span className={styles.pulse} aria-hidden="true" />
          <span className={styles.shimmer}>
            {doing.what === "tool" && doing.tool
              ? m.tools[doing.tool]
              : doing.what === "loading"
                ? m.loading
                : doing.what === "compacting"
                  ? m.compacting
                  : m.thinking}
          </span>
          {doing.total ? (
            <span className={styles.progress}>
              {doing.done ?? 0} / {doing.total}
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function EventBlock({
  event,
  answerable,
  canRewind,
  onAnswer,
  noteAdded,
  onAddNote,
  onRewind,
}: {
  event: ShownEvent;
  answerable: boolean;
  canRewind: boolean;
  onAnswer: (text: string) => void;
  noteAdded: (text: string) => boolean;
  onAddNote: (text: string) => void;
  onRewind: (seq: number) => void;
}) {
  const m = useMessages().assistant;
  switch (event.kind) {
    case "user":
      return (
        <div className={styles.userRow}>
          <button
            type="button"
            className={styles.rewind}
            aria-label={m.rewind}
            title={m.rewind}
            disabled={!canRewind}
            onClick={() => onRewind(event.seq)}
          >
            <UndoIcon size={13} />
          </button>
          <div className={styles.user}>{event.text}</div>
        </div>
      );
    case "assistant":
      return <MiniMarkdown text={event.text} />;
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
    case "warning":
      return (
        <div className={styles.warning}>
          {event.messages.map((text) => (
            <div key={text}>{text}</div>
          ))}
        </div>
      );
    case "compacted":
      return <div className={styles.divider}>{m.compacted}</div>;
    case "error":
      return <div className={styles.eventError}>{event.message}</div>;
    case "stopped":
      return <div className={styles.note}>{m.stopped}</div>;
    case "step_limit":
      return (
        <div className={styles.noteProposal}>
          <span className={styles.noteText}>{m.stepLimit}</span>
          <button type="button" className={styles.option} disabled={!answerable} onClick={() => onAnswer(m.keepGoing)}>
            {m.keepGoing}
          </button>
        </div>
      );
  }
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
              {step.status === "done" ? <CheckIcon size={11} /> : null}
            </span>
            <span>{step.text}</span>
          </li>
        ))}
      </ol>
    </div>
  );
}

function Steps({ steps }: { steps: StepEvent[] }) {
  const m = useMessages().assistant;
  const [open, setOpen] = useState(false);
  const tools = steps.filter((step) => step.kind === "tool");
  const thought = steps.some((step) => step.kind === "thinking");
  const failed = tools.filter((step) => step.kind === "tool" && !step.ok).length;
  const label =
    tools.length === 0 ? m.thought : format(thought ? m.thoughtAndSteps : m.steps, { n: tools.length });

  return (
    <div className={styles.steps}>
      <button type="button" className={styles.stepsHead} onClick={() => setOpen((value) => !value)} aria-expanded={open}>
        <span>{label}</span>
        {failed > 0 ? <span className={styles.toolFailed}>{format(m.failedSteps, { n: failed })}</span> : null}
        <ChevronDownIcon size={13} className={open ? styles.chevronOpen : styles.chevron} />
      </button>
      {open ? (
        <ol className={styles.stepList}>
          {steps.map((step) => (
            <li key={step.seq}>
              {step.kind === "thinking" ? <div className={styles.thinkingText}>{step.text}</div> : <ToolStep step={step} />}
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
  const detail = !step.ok
    ? m.toolFailed
    : isEdit
      ? [
          format(m.proposed, { n: step.proposed }),
          step.rejected.length > 0 ? format(m.rejected, { n: step.rejected.length }) : "",
        ]
          .filter(Boolean)
          .join(" · ")
      : step.summary;
  const expandable = step.rejected.length > 0;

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
        {step.tool !== "propose_edits" && step.arguments ? (
          <span className={styles.toolArgs}>{step.arguments}</span>
        ) : null}
        <span className={step.ok ? styles.toolSummary : styles.toolFailed}>{detail}</span>
      </button>
      {open ? (
        <ul className={styles.rejectedList}>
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
