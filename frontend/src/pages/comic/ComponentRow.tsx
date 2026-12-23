import { useEffect, useState } from "react";
import { Check, ChevronDown, CircleAlert, Copy, Download, ExternalLink, FolderOpen, X } from "lucide-react";
import { comicBridge, dialogsBridge, type ComicEnvironment } from "@/bridge";
import { Button } from "@/components/Button";
import { HelpTip } from "@/components/HelpTip";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";
import styles from "./comic.module.css";

const POLL_MS = 400;
const megabytes = (bytes: number) => Math.round(bytes / 1_000_000);

interface ComponentRowProps {
  environment: ComicEnvironment;
  onChange: (environment: ComicEnvironment) => void;
}

export function ComponentRow({ environment, onChange }: ComponentRowProps) {
  const t = useMessages().comic;
  const { state, size, done, error, links } = environment.component;
  const [choice, setChoice] = useState<boolean | null>(null);
  const isManual = choice ?? error !== "";
  const [copied, setCopied] = useState("");
  const isBusy = state === "downloading" || state === "installing" || state === "stopping";
  const step = state === "stopping" ? t.stopping : t.installing;

  useEffect(() => {
    if (!isBusy) return;
    const timer = window.setTimeout(() => {
      // A new object each time keeps the next look coming, also after one that failed.
      comicBridge.environment().then(onChange, () => onChange({ ...environment }));
    }, POLL_MS);
    return () => window.clearTimeout(timer);
  }, [environment, isBusy, onChange]);

  const ask = (request: () => Promise<ComicEnvironment>) =>
    void request().then(onChange, () => onChange({ ...environment }));

  const chooseFile = async () => {
    const picked = await dialogsBridge.chooseAnyFile().catch(() => null);
    if (picked?.path) ask(() => comicBridge.installComponent(picked.path ?? ""));
  };

  const copy = (link: string) => void navigator.clipboard.writeText(link).then(() => setCopied(link), () => undefined);

  if (state === "ready") return null;
  return (
    <div className={styles.field} data-tour="component">
      <span className={styles.label}>
        {t.component}
        <HelpTip ariaLabel={t.component}>{t.componentAbout}</HelpTip>
      </span>
      {isBusy ? (
        <div className={styles.progress}>
          {state === "downloading" ? (
            <progress max={size} value={done} aria-label={t.downloading} />
          ) : (
            <progress aria-label={step} />
          )}
          <span className={styles.count}>
            {state === "downloading" ? `${megabytes(done)} / ${megabytes(size)} MB` : step}
          </span>
          <IconButton label={t.cancel} disabled={state === "stopping"} onClick={() => ask(comicBridge.cancelComponent)}>
            <X size={18} />
          </IconButton>
        </div>
      ) : (
        <>
          {state === "unavailable" || error ? (
            <div className={styles.problem} role="alert">
              <CircleAlert size={16} aria-hidden />
              <span>{t.componentErrors[error || "unavailable"]}</span>
            </div>
          ) : null}
          {state === "missing" ? (
            <div className={styles.needed}>
              {error ? null : <p>{t.componentNeeded}</p>}
              <div className={styles.row}>
                <Button icon={<Download size={16} />} onClick={() => ask(() => comicBridge.installComponent())}>
                  {t.download} {megabytes(size)} MB
                </Button>
                <Button
                  variant="quiet"
                  icon={<ChevronDown size={16} className={isManual ? styles.turned : undefined} />}
                  aria-expanded={isManual}
                  onClick={() => setChoice(!isManual)}
                >
                  {t.manual}
                </Button>
              </div>
              {isManual ? (
                <>
                  <ul className={styles.links}>
                    {links.map((link) => (
                      <li key={link}>
                        <a href={link} target="_blank" rel="noreferrer">
                          <ExternalLink size={16} aria-hidden />
                          {new URL(link).hostname}
                        </a>
                        <IconButton label={t.copyLink} onClick={() => copy(link)}>
                          {copied === link ? <Check size={16} /> : <Copy size={16} />}
                        </IconButton>
                      </li>
                    ))}
                  </ul>
                  <p>{t.manualHint}</p>
                  <Button
                    variant="ghost"
                    className={styles.soft}
                    icon={<FolderOpen size={16} />}
                    onClick={() => void chooseFile()}
                  >
                    {t.haveFile}
                  </Button>
                </>
              ) : null}
            </div>
          ) : null}
        </>
      )}
    </div>
  );
}
