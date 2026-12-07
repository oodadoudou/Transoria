import { useState } from "react";
import type { AssistantSessionSummary } from "@/bridge";
import { EditIcon, PlusIcon, TrashIcon } from "@/components/Icon";
import { format, useMessages } from "@/locales";
import styles from "./AssistantPage.module.css";

interface SessionsProps {
  sessions: AssistantSessionSummary[];
  activeId: string | null;
  onSelect: (id: string) => void;
  onNew: () => void;
  onRename: (id: string, title: string) => void;
  onDelete: (ids: string[]) => void;
}

export function Sessions({ sessions, activeId, onSelect, onNew, onRename, onDelete }: SessionsProps) {
  const m = useMessages().assistant;
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const [editing, setEditing] = useState<{ id: string; title: string } | null>(null);
  const live = new Set(sessions.map((item) => item.session_id));
  const picked = [...checked].filter((id) => live.has(id));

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
    <aside className={styles.sessions} aria-label={m.sessions}>
      <div className={styles.sessionsHead}>
        {picked.length > 0 ? (
          <>
            <label className={styles.sessionCheck}>
              <input
                type="checkbox"
                checked={picked.length === sessions.length}
                aria-label={m.selectAll}
                onChange={(event) => setChecked(event.target.checked ? new Set(live) : new Set())}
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
          <>
            <span className={styles.sessionsTitle}>{m.sessions}</span>
            <button type="button" className={styles.action} aria-label={m.newSession} title={m.newSession} onClick={onNew}>
              <PlusIcon size={14} />
            </button>
          </>
        )}
      </div>
      <ul className={styles.sessionList} data-selecting={picked.length > 0 || undefined}>
        {activeId === null ? (
          <li className={styles.session} data-active="true">
            <span className={styles.sessionCheck} />
            <span className={styles.sessionTitle}>{m.newSession}</span>
          </li>
        ) : null}
        {sessions.map((item) => (
          <li key={item.session_id} className={styles.session} data-active={item.session_id === activeId || undefined}>
            <label className={styles.sessionCheck}>
              <input
                type="checkbox"
                checked={checked.has(item.session_id)}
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
                onClick={() => onSelect(item.session_id)}
                onDoubleClick={() => setEditing({ id: item.session_id, title: item.title })}
              >
                {item.running ? <span className={styles.runningDot} aria-hidden="true" /> : null}
                <span>{item.title}</span>
              </button>
            )}
            {editing?.id === item.session_id ? null : (
              <button
                type="button"
                className={styles.sessionEdit}
                aria-label={m.rename}
                title={m.rename}
                onClick={() => setEditing({ id: item.session_id, title: item.title })}
              >
                <EditIcon size={13} />
              </button>
            )}
          </li>
        ))}
      </ul>
    </aside>
  );
}
