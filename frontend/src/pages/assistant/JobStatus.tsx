import { AlertTriangle, Check, CircleHelp, Clock, Loader, Pause, Play, RotateCw } from "lucide-react";
import { castStatus } from "./LiveActivity";
import { useState } from "react";
import type { AssistantJobSnapshot, AssistantPoll } from "@/bridge";
import { Button } from "@/components/Button";
import { format, useMessages } from "@/locales";
import { OptionRow } from "@/components/Options";
import styles from "./AssistantPage.module.css";

const SLOW_REPLY_SECONDS = 120;
const ICONS = { running: Loader, paused: Pause, completed: Check, partial: Check, pending_confirm: CircleHelp, cancelled: Clock };

type JobAction = "pause" | "resume" | "confirm_version_change" | "retry_failed";

export function JobStatus({ job, owned, running, stopping, doing, waitingForTerms, onAction, onRefusals, onContinueDeep, onExpand }: {
  job: AssistantJobSnapshot;
  owned: boolean;
  running: boolean;
  stopping: boolean;
  doing: AssistantPoll["doing"];
  waitingForTerms: boolean;
  onAction: (action: JobAction, extra?: { budget_tokens: number }) => void;
  onRefusals: () => void;
  onContinueDeep?: () => void;
  /** One line that opens the full status, for when the options are closed. */
  onExpand?: () => void;
}) {
  const messages = useMessages();
  const m = messages.assistant;
  const [budget, setBudget] = useState("");
  const { refusals, sampling, counts, coverage } = job;
  const surveying = owned && running && doing.what === "cast" && !stopping;
  const silence = doing.silent_seconds ?? 0;
  let status = {
    running: messages.status.running,
    paused: messages.status.paused,
    completed: messages.status.completed,
    partial: m.jobPartial,
    pending_confirm: m.jobPendingConfirm,
    cancelled: m.jobCancelled,
  }[job.status];
  if (running && owned && (stopping || job.pause_reason === "term_confirmation")) status = messages.status.pausing;
  else if (owned && job.status === "paused" && doing.what === "loading") status = m.loading;
  else if (surveying && !onExpand) status = castStatus(doing, m);
  else if (owned && job.status === "running" && silence >= SLOW_REPLY_SECONDS)
    status = format(m.awaitingMinutes, { n: Math.floor(silence / 60) });

  const Icon = ICONS[job.status];
  if (onExpand) {
    return (
      <Button variant="ghost" className={styles.jobLine} icon={<Icon size={16} />} onClick={onExpand}>
        {sampling ? m.sampleJob : m.wholeBookJob} · {status} · {counts.done}/{counts.total}
      </Button>
    );
  }

  const meter = surveying ? doing : counts;
  const idle = !running && !waitingForTerms;
  const paused = idle && job.status === "paused";
  const hint = job.status === "paused" && job.pause_reason !== "user_paused" && job.pause_reason !== "term_confirmation" && job.recovery_hint;
  const details = [
    format(m.jobUnits, { done: counts.done, total: counts.total }),
    counts.failed > 0 && format(m.jobIncompleteRanges, { n: counts.failed }),
    !!coverage.scanned_books.length && format(m.coverageScanned, { n: coverage.scanned_books.length }),
    !!coverage.read_total && format(m.coverageRead, { n: coverage.read_total }),
    sampling?.rate && format(m.sampleRate, { rate: sampling.rate }),
    sampling ? format(m.sampleProgress, {
      done: sampling.reviewed, planned: sampling.planned, checked: sampling.checked, total: sampling.total,
    }) : format(m.coverageReviewed, { n: [coverage.reviewed_total, job.units.reduce((n, unit) => n + unit.segment_count, 0)].join("/") }),
    !!job.inherited && format(m.sampleReused, { n: job.inherited }),
    !!refusals?.edited && format(m.refusedEdited, { n: refusals.edited }),
    !!refusals?.skipped && format(m.refusedSkipped, { n: refusals.skipped }),
  ].filter(Boolean);

  return (
    <>
      <div className={styles.job}>
        <Icon size={16} aria-hidden />
        <strong>{sampling ? m.sampleJob : m.wholeBookJob}</strong>
        <span role="status">{status}</span>
        <div className={styles.jobMeter}>
          <span style={{ width: `${meter.total ? ((meter.done ?? 0) / meter.total) * 100 : 0}%` }} />
        </div>
        <p>{details.join(" · ")}</p>
        {hint ? <p className={styles.jobHint}>{job.pause_reason === "output_limit" ? m.jobOutputPaused : hint}</p> : null}
      </div>
      {owned && job.status === "running" && !stopping ? (
        <OptionRow icon={<Pause size={16} />} label={m.jobPause} onClick={() => onAction("pause")} />
      ) : null}
      {paused && job.pause_reason === "target_changed" ? (
        <OptionRow icon={<Play size={16} />} label={m.confirmVersionChange} onClick={() => onAction("confirm_version_change")} />
      ) : idle && job.pause_reason === "budget_exceeded" ? (
        <div className={styles.jobBudget}>
          <label>
            {m.jobBudget}
            <input type="number" min={job.tokens_used + 1} value={budget} onChange={(event) => setBudget(event.target.value)} />
          </label>
          <Button
            disabled={!Number.isSafeInteger(Number(budget)) || Number(budget) <= job.tokens_used}
            onClick={() => onAction("resume", { budget_tokens: Number(budget) })}
          >
            {m.jobResume}
          </Button>
        </div>
      ) : paused && (counts.pending > 0 || job.pause_reason === "term_confirmation" || job.pause_reason === "checkpoint_write") ? (
        <OptionRow icon={<Play size={16} />} label={m.jobResume} onClick={() => onAction("resume")} />
      ) : null}
      {refusals && refusals.open + refusals.edited + refusals.skipped > 0 ? (
        <OptionRow
          icon={<AlertTriangle size={16} />}
          label={refusals.open ? m.refusedRow : m.refusedHandled}
          value={refusals.open || undefined}
          onClick={onRefusals}
        />
      ) : null}
      {idle && job.retryable !== false && counts.failed > 0 &&
        (job.status === "partial" || (job.status === "paused" && !counts.pending && job.pause_reason === "user_paused")) ? (
        <OptionRow icon={<RotateCw size={16} />} label={m.jobRetryFailed} value={counts.failed} onClick={() => onAction("retry_failed")} />
      ) : null}
      {idle && sampling && sampling.reviewed > 0 && sampling.reviewed < sampling.total &&
        ["paused", "partial", "completed"].includes(job.status) ? (
        <OptionRow icon={<Play size={16} />} label={m.sampleContinue} disabled={!onContinueDeep} onClick={() => onContinueDeep?.()} />
      ) : null}
    </>
  );
}
