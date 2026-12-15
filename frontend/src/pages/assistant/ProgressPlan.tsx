import { useLayoutEffect, useRef, useState } from "react";
import type { AssistantEvent, AssistantJobSnapshot, AssistantPoll, PlanStep } from "@/bridge";
import { CheckIcon, ChevronDownIcon } from "@/components/Icon";
import { reviewFailureReason } from "@/components/failureType";
import { format, useMessages } from "@/locales";
import styles from "./AssistantPage.module.css";

type Step = { text: string; error?: string; status: PlanStep["status"] | "failed" | "uncertain" };
type Props =
  | { job: AssistantJobSnapshot; active: boolean }
  | { events: AssistantEvent[]; chatStart: number; doing: AssistantPoll["doing"]; stopping: boolean };

export function ProgressPlan(props: Props) {
  const { assistant: m, status } = useMessages();
  const [open, setOpen] = useState(!("job" in props) || props.active);
  const list = useRef<HTMLOListElement>(null);
  const activeRow = useRef<HTMLLIElement>(null);
  const steps: Step[] = [];
  let activity = "";
  if ("job" in props) {
    const multiBook = new Set(props.job.units.map(unit => unit.book_id)).size > 1;
    for (const [index, unit] of props.job.units.entries()) {
      const part = unit.chapter_title && unit.chapter.split("#")[1];
      const title = unit.chapter_title || format(m.jobSection, { n: index + 1 });
      const missing = unit.uncovered_ranges?.reduce((sum, range) => sum + range.count, 0) ?? 0;
      const progress = missing && unit.segment_count >= missing && (unit.status === "failed" || unit.status === "pending")
        ? format(m.jobProcessed, { n: `${unit.segment_count - missing}/${unit.segment_count}` }) : "";
      steps.push({
        text: [multiBook && (unit.work || unit.target_label), unit.expansion && m.sampleExpand, title, part, progress].filter(Boolean).join(" · "),
        error: unit.status === "failed" ? reviewFailureReason(unit.error, m) || status.failed : undefined,
        status: unit.status === "running" ? "doing" : unit.status,
      });
    }
  } else {
    let calls = 0;
    let plan: PlanStep[] = [];
    for (let i = props.events.length - 1; i >= 0; i--) {
      const event = props.events[i];
      if (event.seq < props.chatStart || event.kind === "user") break;
      if (event.kind === "plan") { plan = event.steps; break; }
      if (event.kind === "tool") calls++;
    }
    const tool = props.doing.tool;
    if (props.stopping) activity = m.stoppingTurn;
    else if (props.doing.what === "tool" && tool) activity = m.tools[tool];
    if (plan.length) steps.push(...plan);
    else if (calls || props.doing.what === "tool") {
      steps.push({ text: m.loading, status: "done" }, {
        text: calls ? `${m.checkPassages} · ${format(m.steps, { n: calls })}` : m.checkPassages,
        status: "doing",
      }, { text: m.summarizeFindings, status: "pending" });
    }
  }
  const current = steps.findIndex((step) => step.status === "doing");
  useLayoutEffect(() => {
    const row = activeRow.current;
    const container = list.current;
    if (!open || !row || !container) return;
    if (row.offsetTop < container.scrollTop || row.offsetTop + row.offsetHeight > container.scrollTop + container.clientHeight)
      container.scrollTop = row.offsetTop;
  }, [current, open]);
  if (!steps.length) return null;
  const labels = { doing: status.running, done: status.completed, pending: status.pending,
    failed: status.failed, uncertain: m.uncertainties };
  const done = steps.filter((step) => step.status === "done" || step.status === "uncertain").length;
  return (
    <section className={styles.progressPlan}>
      <button type="button" className={styles.planToggle} aria-expanded={open} onClick={() => setOpen(!open)}>
        <ChevronDownIcon size={13} />
        <strong>{"job" in props ? m.plan : m.turnPlan}</strong>
        {"job" in props
          ? current >= 0 && <span>{format(m.jobCurrentRange, { n: current + 1, total: steps.length })}</span>
          : <span>{done}/{steps.length}</span>}
        <span className={styles.planNow}>{activity || steps[current]?.text}</span>
      </button>
      {open && <ol ref={list} className={styles.livePlanList}>
        {steps.map((step, index) => (
          <li key={index} ref={index === current ? activeRow : undefined} aria-current={index === current ? "step" : undefined}
            className={styles.planStep} data-status={step.status}>
            <span className={styles.planMark} aria-label={labels[step.status]} role="img" title={labels[step.status]}>
              {step.status === "done" ? <CheckIcon size={11} /> :
                step.status === "doing" ? "●" : step.status === "failed" ? "!" : step.status === "uncertain" ? "?" : ""}
            </span>
            <div>{step.text}
              {step.error && <div className={styles.planFailure}>{step.error}</div>}
            </div>
          </li>
        ))}
      </ol>}
    </section>
  );
}
