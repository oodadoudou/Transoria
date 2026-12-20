import { ChevronRight } from "lucide-react";
import type { AssistantPoll } from "@/bridge";
import { format, useMessages } from "@/locales";
import styles from "./AssistantPage.module.css";

type Doing = AssistantPoll["doing"];
type Messages = ReturnType<typeof useMessages>["assistant"];

export function castStatus(doing: Doing, m: Messages) {
  return doing.total
    ? format(m.castGroups, { done: doing.done ?? 0, total: doing.total })
    : m.findingCast;
}

function stageLabel(doing: Doing, m: Messages) {
  if (doing.pending_steering) return format(m.steeringPending, { n: doing.pending_steering });
  if (doing.what === "cast") return castStatus(doing, m);
  if (doing.what === "compacting") return m.compacting;
  const labels: Record<string, string> = { ...m.log, review: m.tools.batch_review, context: m.log.moreContext };
  const phases = doing.requests?.stages.map(stage => labels[stage]).filter(Boolean);
  if (phases?.length) return phases.join(" · ");
  if (doing.what === "loading") return m.loading;
  if (doing.what === "tool" && doing.tool) return m.tools[doing.tool];
  if (doing.what === "job" && doing.label) return doing.label;
  if (doing.what === "thinking" && doing.text) return m.thinking;
  return doing.what === "reply" ? m.log.chat : m.awaitingModel;
}

function requestSummary(stats: NonNullable<Doing["requests"]>, m: Messages) {
  const age = stats.oldest_seconds;
  const time = [Math.floor(age / 60), age % 60].map(n => String(n).padStart(2, "0")).join(":");
  return [
    format(m.liveSent, { n: stats.sent }),
    format(m.liveCompleted, { n: stats.completed }),
    stats.failed && format(m.liveFailed, { n: stats.failed }),
    stats.cancelled && format(m.liveCancelled, { n: stats.cancelled }),
    stats.active && format(m.liveWaiting, { n: stats.active }),
    stats.active && format(m.liveOldest, { time }),
  ].filter(Boolean).join(" · ");
}

export function LiveActivity({ doing, stopping, draftCount, onOpen }: {
  doing: Doing; draftCount?: number; stopping: boolean; onOpen: () => void;
}) {
  const { assistant: m, requestLog } = useMessages();
  const status = stopping ? m.stoppingTurn : stageLabel(doing, m);
  return (
    <div className={styles.doing}>
      <span className={styles.pulse} aria-hidden="true" />
      <button type="button" className={styles.liveActivity} title={requestLog.title} onClick={onOpen}>
        <span aria-live="polite">
          {status}
          {!stopping && doing.what === "cast" && !!draftCount && <> · {m.core.draft} {draftCount}</>}
          {!stopping && doing.what !== "cast" && !!doing.total && <> · {doing.done ?? 0}/{doing.total}</>}
        </span>
        {doing.requests && <small className={styles.progress}>{requestSummary(doing.requests, m)}</small>}
        <ChevronRight size={13} aria-label={requestLog.title} />
      </button>
    </div>
  );
}
