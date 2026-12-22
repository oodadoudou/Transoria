import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { IconButton } from "@/components/IconButton";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import styles from "./comic.module.css";

export interface MenuItem {
  label: string;
  icon: ReactNode;
  disabled?: boolean;
  onPick: () => void;
}

export function Menu({ label, icon, items }: { label: string; icon: ReactNode; items: readonly MenuItem[] }) {
  const [isOpen, setIsOpen] = useState(false);
  const anchor = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLButtonElement>(null);
  const close = () => {
    setIsOpen(false);
    opener.current?.focus();
  };
  useEscapeKey(close, isOpen);

  useEffect(() => {
    if (!isOpen) return;
    anchor.current?.querySelector<HTMLElement>("li button:not(:disabled)")?.focus();
    const outside = (event: Event) => {
      if (!anchor.current?.contains(event.target as Node)) setIsOpen(false);
    };
    document.addEventListener("pointerdown", outside, true);
    return () => document.removeEventListener("pointerdown", outside, true);
  }, [isOpen]);

  const onKeyDown = (event: KeyboardEvent) => {
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const rows = [...(anchor.current?.querySelectorAll<HTMLElement>("li button:not(:disabled)") ?? [])];
    rows[rows.indexOf(document.activeElement as HTMLElement) + step]?.focus();
  };

  return (
    <div ref={anchor} className={styles.menuAnchor}>
      <IconButton ref={opener} label={label} aria-haspopup="menu" aria-expanded={isOpen} active={isOpen} onClick={() => setIsOpen(!isOpen)}>
        {icon}
      </IconButton>
      {isOpen ? (
        <ul className={`${styles.menu} ${styles.actionsMenu}`} role="menu" onKeyDown={onKeyDown}>
          {items.map((item) => (
            <li key={item.label} role="none">
              <button
                type="button"
                role="menuitem"
                className={styles.item}
                disabled={item.disabled}
                onClick={() => {
                  close();
                  item.onPick();
                }}
              >
                {item.icon}
                {item.label}
              </button>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
