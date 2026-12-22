import { useCallback, useEffect, useState } from "react";
import { Folder, ImagePlus, Play, Plus, Trash2 } from "lucide-react";
import { comicBridge, dialogsBridge, type ComicJob } from "@/bridge";
import { Button } from "@/components/Button";
import { askConfirm } from "@/components/confirm";
import { IconButton } from "@/components/IconButton";
import { format, useMessages } from "@/locales";
import { ComponentRow } from "./ComponentRow";
import { Problem } from "./Problem";
import { asError, useComicStore } from "./useComicStore";
import { useEnvironment } from "./useEnvironment";
import styles from "./comic.module.css";

const isPartly = (job: ComicJob): boolean =>
  job.ready < job.books && (job.ready > 0 || job.status === "completed") && !["running", "stopping", "failed"].includes(job.status);

export function Home() {
  const t = useMessages().comic;
  const { open, busy } = useComicStore();
  const [environment, setEnvironment] = useEnvironment();
  const [jobs, setJobs] = useState<ComicJob[]>([]);
  const [own, setOwn] = useState<{ taskId: string; title: string; paths: string[] } | null>(null);

  const report = (error: unknown) => useComicStore.setState({ error: asError(error) });
  const refresh = useCallback(() => {
    comicBridge.list().then((answer) => setJobs(answer.jobs), report);
  }, []);
  useEffect(refresh, [refresh]);

  const openPaths = useCallback(
    (paths: string[]) => {
      if (paths.length === 0) return;
      setOwn(null);
      // Only a question; if it cannot be answered the comic opens as always.
      void comicBridge.madeFrom(paths).then(({ job }) => job, () => null).then((job) => {
        if (job) setOwn({ taskId: job.task_id, title: job.title, paths });
        else void open(() => comicBridge.open(paths));
      });
    },
    [open],
  );

  useEffect(() => {
    const onDrop = (event: Event) => {
      const paths = (event as CustomEvent<unknown>).detail;
      if (Array.isArray(paths)) openPaths(paths.filter((path): path is string => typeof path === "string"));
    };
    window.addEventListener("transoria-files-dropped", onDrop);
    return () => window.removeEventListener("transoria-files-dropped", onDrop);
  }, [openPaths]);

  const choose = async () => {
    try {
      const { path } = await dialogsBridge.chooseInputDirectory();
      openPaths(path ? [path] : []);
    } catch (error) {
      report(error);
    }
  };

  const remove = async (job: ComicJob) => {
    if (!(await askConfirm(t.deleteJob))) return;
    try {
      await comicBridge.remove(job.task_id);
    } catch (error) {
      report(error);
    }
    if (own?.taskId === job.task_id) setOwn(null);
    refresh();
  };

  return (
    <div className={styles.home}>
      <div className={styles.drop} data-tour="drop" aria-busy={busy}>
        <ImagePlus size={28} aria-hidden />
        <strong>{t.open}</strong>
        <span>{t.formats}</span>
        <Button variant="primary" icon={<Folder size={16} />} disabled={busy} onClick={() => void choose()}>
          {t.chooseFolder}
        </Button>
      </div>
      {own ? (
        <div className={styles.needed} role="alert">
          <p>{format(t.ownExport, { title: own.title })}</p>
          <div className={styles.row}>
            <Button icon={<Play size={16} />} disabled={busy} onClick={() => void open(() => comicBridge.snapshot(own.taskId))}>
              {t.goOnWithJob}
            </Button>
            <Button
              variant="ghost"
              className={styles.soft}
              icon={<Plus size={16} />}
              disabled={busy}
              onClick={() => void open(() => comicBridge.open(own.paths))}
            >
              {t.openAnew}
            </Button>
          </div>
        </div>
      ) : null}
      <Problem />
      {environment ? <ComponentRow environment={environment} onChange={setEnvironment} /> : null}
      {jobs.length > 0 ? (
        <section>
          <h2 className={styles.label}>{t.recent}</h2>
          <ul className={styles.jobs}>
            {jobs.map((job) => (
              <li key={job.task_id}>
                <button
                  type="button"
                  className={styles.job}
                  disabled={busy}
                  onClick={() => void open(() => comicBridge.snapshot(job.task_id))}
                >
                  <span className={styles.name}>{job.title}</span>
                  {job.books > 0 ? <span className={styles.quiet}>{format(t.books, { n: job.books })}</span> : null}
                  <span className={job.status === "failed" ? styles.failed : styles.quiet}>
                    {isPartly(job) ? format(t.readyBooks, { n: job.ready, all: job.books }) : t.status[job.status]}
                  </span>
                </button>
                <IconButton
                  label={t.delete}
                  disabled={job.status === "running" || job.status === "stopping"}
                  onClick={() => void remove(job)}
                >
                  <Trash2 size={16} />
                </IconButton>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  );
}
