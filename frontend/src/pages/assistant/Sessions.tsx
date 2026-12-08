import { useEffect, useRef, useState } from "react";
import type { AssistantSessionSummary } from "@/bridge";
import { EditIcon, HistoryIcon, TrashIcon } from "@/components/Icon";
import { format, useMessages } from "@/locales";
import { compactNumber } from "./Dialogs";
import styles from "./AssistantPage.module.css";

interface SessionsProps {
  sessions: AssistantSessionSummary[];
  activeId: string | null;
  activeRunning: boolean;
  onSelect: (id: string) => void;
  onRename: (id: string, title: string) => void;
  onDelete: (ids: string[]) => void;
}

export function Sessions({ sessions, activeId, activeRunning, onSelect, onRename, onDelete }: SessionsProps) {
  const m = useMessages().assistant;
  const [open, setOpen] = useState(false);
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const [editing, setEditing] = useState<{ id: string; title: string } | null>(null);
  const anchorRef = useRef<HTMLDivElement>(null);
  const deletable = new Set(
    sessions
      .filter((item) => !item.running && !(item.session_id === activeId && activeRunning))
      .map((item) => item.session_id),
  );
  const picked = [...checked].filter((id) => deletable.has(id));

  useEffect(() => {
    if (!open) return;
    const close = (event: MouseEvent) => {
      if (!anchorRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !editing) setOpen(false);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", escape);
    };
  }, [open, editing]);

  const toggle = (id: string) =>
    setChecked((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const commit = () => {
    if (editing && editing.title.trim()) onRename(editing.id, editing.title.trim());
    setEditing(null);
  };

  return (
    <div className={styles.menuAnchor} ref={anchorRef}>
      <button
        type="button"
        className={`${styles.headerButton} ${open ? styles.headerButtonActive : ""}`.trim()}
        aria-label={m.sessions}
        title={m.sessions}
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        <HistoryIcon size={15} />
      </button>
      {open ? (
        <div className={styles.historyMenu} role="dialog" aria-label={m.sessions}>
          <div className={styles.sessionsHead}>
            {picked.length > 0 ? (
              <>
                <label className={styles.sessionCheck}>
                  <input
                    type="checkbox"
                    checked={picked.length === deletable.size}
                    aria-label={m.selectAll}
                    onChange={(event) => setChecked(event.target.checked ? deletable : new Set())}
                  />
                </label>
                <span className={styles.sessionsTitle}>{format(m.selected, { n: picked.length })}</span>
                <button
                  type="button"
                  className={styles.action}
                  aria-label={m.deleteSessions}
                  title={m.deleteSessions}
                  onClick={() => {
                    if (!window.confirm(format(m.confirmDelete, { n: picked.length }))) return;
                    onDelete(picked);
                    setChecked(new Set());
                  }}
                >
                  <TrashIcon size={14} />
                </button>
              </>
            ) : (
              <span className={styles.sessionsTitle}>{m.sessions}</span>
            )}
          </div>
          {sessions.length === 0 ? <p className={styles.historyEmpty}>{m.noSessions}</p> : null}
          <ul className={styles.sessionList} data-selecting={picked.length > 0 || undefined}>
            {sessions.map((item) => (
              <li key={item.session_id} className={styles.session} data-active={item.session_id === activeId || undefined}>
                <label className={styles.sessionCheck}>
                  <input
                    type="checkbox"
                    disabled={!deletable.has(item.session_id)}
                    checked={checked.has(item.session_id) && deletable.has(item.session_id)}
                    aria-label={item.title}
                    onChange={() => toggle(item.session_id)}
                  />
                </label>
                {editing?.id === item.session_id ? (
                  <input
                    className={styles.sessionRename}
                    value={editing.title}
                    aria-label={m.rename}
                    autoFocus
                    maxLength={80}
                    onFocus={(event) => event.currentTarget.select()}
                    onChange={(event) => setEditing({ id: item.session_id, title: event.target.value })}
                    onBlur={commit}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" && !event.nativeEvent.isComposing) commit();
                      if (event.key === "Escape") setEditing(null);
                    }}
                  />
                ) : (
                  <button
                    type="button"
                    className={styles.sessionTitle}
                    title={item.title}
                    onClick={() => {
                      onSelect(item.session_id);
                      setOpen(false);
                    }}
                    onDoubleClick={() => setEditing({ id: item.session_id, title: item.title })}
                  >
                    {item.running ? <span className={styles.runningDot} aria-hidden="true" /> : null}
                    <span className={styles.sessionName}>{item.title}</span>
                    {item.tokens > 0 ? <span className={styles.sessionTokens}>{compactNumber(item.tokens)}</span> : null}
                  </button>
                )}
                {editing?.id === item.session_id ? null : (
                  <>
                    <button
                      type="button"
                      className={styles.sessionEdit}
                      aria-label={m.rename}
                      title={m.rename}
                      onClick={() => setEditing({ id: item.session_id, title: item.title })}
                    >
                      <EditIcon size={13} />
                    </button>
                    <button
                      type="button"
                      className={styles.sessionEdit}
                      aria-label={m.deleteSessions + " · " + item.title}
                      title={m.deleteSessions}
                      disabled={!deletable.has(item.session_id)}
                      onClick={() => {
                        if (window.confirm(format(m.confirmDeleteChat, { title: item.title }))) onDelete([item.session_id]);
                      }}
                    >
                      <TrashIcon size={13} />
                    </button>
                  </>
                )}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}
