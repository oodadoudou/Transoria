import { useState } from "react";
import type { AgentEvent, AgentPoll } from "@/bridge";
import { ChevronDownIcon } from "@/components/Icon";
import { format, useMessages } from "@/locales";
import { MiniMarkdown } from "./MiniMarkdown";
import styles from "./AgentPage.module.css";

type StepEvent = Extract<AgentEvent, { kind: "thinking" | "tool" }>;
type Block = { key: number; steps: StepEvent[] } | { key: number; event: Exclude<AgentEvent, StepEvent> };

const SILENT_TOOLS = new Set(["ask_user", "propose_note"]);

export function buildBlocks(events: AgentEvent[]): Block[] {
  const blocks: Block[] = [];
  for (const event of events) {
    if (event.kind === "tool" && event.ok && SILENT_TOOLS.has(event.tool)) continue;
    if (event.kind === "thinking" || event.kind === "tool") {
      const last = blocks[blocks.length - 1];
      if (last && "steps" in last) last.steps.push(event);
      else blocks.push({ key: event.seq, steps: [event] });
      continue;
    }
    blocks.push({ key: event.seq, event });
  }
  return blocks;
}

interface AgentChatProps {
  events: AgentEvent[];
  running: boolean;
  doing: AgentPoll["doing"];
  canAnswer: boolean;
  onAnswer: (text: string) => void;
  noteAdded: (text: string) => boolean;
  onAddNote: (text: string) => void;
}

export function AgentChat({ events, running, doing, canAnswer, onAnswer, noteAdded, onAddNote }: AgentChatProps) {
  const m = useMessages().translation.agentPage;
  const blocks = buildBlocks(events);
  const lastUser = blocks.map((block) => ("event" in block ? block.event.kind : "")).lastIndexOf("user");

  return (
    <div className={styles.thread}>
      {blocks.map((block, position) =>
        "steps" in block ? (
          <Steps key={block.key} steps={block.steps} />
        ) : (
          <EventBlock
            key={block.key}
            event={block.event}
            answerable={canAnswer && !running && position > lastUser}
            onAnswer={onAnswer}
            noteAdded={noteAdded}
            onAddNote={onAddNote}
          />
        ),
      )}
      {running ? (
        <div className={styles.doing}>
          <span className={styles.pulse} aria-hidden="true" />
          <span className={styles.shimmer}>
            {doing.what === "tool" && doing.tool ? m.tools[doing.tool] : m.thinking}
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
  onAnswer,
  noteAdded,
  onAddNote,
}: {
  event: Exclude<AgentEvent, StepEvent>;
  answerable: boolean;
  onAnswer: (text: string) => void;
  noteAdded: (text: string) => boolean;
  onAddNote: (text: string) => void;
}) {
  const m = useMessages().translation.agentPage;
  switch (event.kind) {
    case "user":
      return <div className={styles.user}>{event.text}</div>;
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
    case "error":
      return <div className={styles.eventError}>{event.message}</div>;
    case "stopped":
      return <div className={styles.note}>{m.stopped}</div>;
    case "step_limit":
      return <div className={styles.note}>{m.stepLimit}</div>;
  }
}

function Steps({ steps }: { steps: StepEvent[] }) {
  const m = useMessages().translation.agentPage;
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
            <li key={step.seq}>{step.kind === "thinking" ? <Thinking text={step.text} /> : <ToolStep step={step} />}</li>
          ))}
        </ol>
      ) : null}
    </div>
  );
}

function Thinking({ text }: { text: string }) {
  return <div className={styles.thinkingText}>{text}</div>;
}

function ToolStep({ step }: { step: Extract<AgentEvent, { kind: "tool" }> }) {
  const messages = useMessages();
  const m = messages.translation.agentPage;
  const checks = messages.translation.proofreadingPage.aiReviewChecks;
  const [open, setOpen] = useState(false);
  const isEdit =
    step.tool === "propose_edits" || (step.tool === "replace_text" && step.proposed.length + step.rejected.length > 0);
  const detail = !step.ok
    ? m.toolFailed
    : isEdit
      ? [
          format(m.proposed, { n: step.proposed.length }),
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
