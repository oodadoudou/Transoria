import {
  Children,
  Fragment,
  isValidElement,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown } from "lucide-react";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import styles from "./Select.module.css";

interface SelectProps {
  value: string | number;
  /** Same shape as a native change event, so it drops in for `<select>`. */
  onChange: (event: { target: { value: string } }) => void;
  children: ReactNode;
  /** `field` draws an input box, for forms; the default is bare text. */
  variant?: "plain" | "field";
  /** Muted text before the value. */
  label?: string;
  /** Replaces value and chevron, for icon-only menus. */
  icon?: ReactNode;
  "aria-label"?: string;
  className?: string;
  disabled?: boolean;
  title?: string;
}

interface Option {
  value: string;
  label: string;
  disabled: boolean;
}

const MENU_MAX_HEIGHT = 320;
const EDGE = 8;

function textOf(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textOf).join("");
  return isValidElement<{ children?: ReactNode }>(node) ? textOf(node.props.children) : "";
}

function readOptions(children: ReactNode): Option[] {
  return Children.toArray(children).flatMap((child) => {
    if (!isValidElement<{ value?: string | number; disabled?: boolean; children?: ReactNode }>(child)) return [];
    if (child.type === Fragment) return readOptions(child.props.children);
    const label = textOf(child.props.children);
    return [{ value: String(child.props.value ?? label), label, disabled: Boolean(child.props.disabled) }];
  });
}

export function Select({ value, onChange, children, className, disabled, title, variant = "plain", label, icon, ...aria }: SelectProps) {
  const options = readOptions(children);
  const selected = options.findIndex((option) => option.value === String(value));
  const [open, setOpen] = useState(false);
  const [cursor, setCursor] = useState(selected);
  const [place, setPlace] = useState<CSSProperties>();
  const trigger = useRef<HTMLButtonElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const typed = useRef({ text: "", at: 0 });
  const id = useId();
  useEscapeKey(() => setOpen(false), open);

  const show = () => {
    if (disabled) return;
    setCursor(selected);
    setOpen(true);
  };

  const choose = (index: number) => {
    const option = options[index];
    if (!option || option.disabled) return;
    setOpen(false);
    trigger.current?.focus();
    if (option.value !== String(value)) onChange({ target: { value: option.value } });
  };

  const step = (from: number, by: number) => {
    for (let i = from + by; i >= 0 && i < options.length; i += by) {
      if (!options[i].disabled) return i;
    }
    return from;
  };

  useLayoutEffect(() => {
    if (!open || !trigger.current) return;
    const box = trigger.current.getBoundingClientRect();
    const view = trigger.current.ownerDocument.defaultView ?? window;
    const below = view.innerHeight - box.bottom - EDGE - 4;
    const above = box.top - EDGE - 4;
    const wanted = Math.min(MENU_MAX_HEIGHT, list.current?.scrollHeight ?? MENU_MAX_HEIGHT);
    const up = below < wanted && above > below;
    const width = Math.max(box.width, Math.min(list.current?.offsetWidth ?? 0, view.innerWidth - EDGE * 2));
    setPlace({
      left: Math.max(EDGE, Math.min(box.left, view.innerWidth - width - EDGE)),
      minWidth: box.width,
      maxHeight: Math.min(MENU_MAX_HEIGHT, up ? above : below),
      ...(up ? { bottom: view.innerHeight - box.top + 4 } : { top: box.bottom + 4 }),
    });
  }, [open]);

  useEffect(() => {
    if (!open) return;
    list.current?.children[cursor]?.scrollIntoView({ block: "nearest" });
  }, [open, cursor, place]);

  useEffect(() => {
    if (!open || !trigger.current) return;
    const doc = trigger.current.ownerDocument;
    const outside = (event: Event) => {
      const target = event.target as Node;
      if (!trigger.current?.contains(target) && !list.current?.contains(target)) setOpen(false);
    };
    const resized = () => setOpen(false);
    doc.addEventListener("pointerdown", outside, true);
    doc.addEventListener("scroll", outside, true);
    doc.defaultView?.addEventListener("resize", resized);
    return () => {
      doc.removeEventListener("pointerdown", outside, true);
      doc.removeEventListener("scroll", outside, true);
      doc.defaultView?.removeEventListener("resize", resized);
    };
  }, [open]);

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.nativeEvent.isComposing || event.metaKey || event.ctrlKey || event.altKey) return;
    if (!open) {
      if (["ArrowDown", "ArrowUp", "Enter", " "].includes(event.key)) {
        event.preventDefault();
        show();
      }
      return;
    }
    if (event.key === "Tab") {
      setOpen(false);
      return;
    }
    const moves: Record<string, () => number> = {
      ArrowDown: () => step(cursor, 1),
      ArrowUp: () => step(cursor < 0 ? options.length : cursor, -1),
      Home: () => step(-1, 1),
      End: () => step(options.length, -1),
    };
    if (moves[event.key]) {
      event.preventDefault();
      setCursor(moves[event.key]());
    } else if (event.key === "Enter" || (event.key === " " && Date.now() - typed.current.at > 700)) {
      event.preventDefault();
      choose(cursor);
    } else if (event.key.length === 1) {
      event.preventDefault();
      const now = Date.now();
      typed.current = { text: (now - typed.current.at > 700 ? "" : typed.current.text) + event.key.toLowerCase(), at: now };
      const match = options.findIndex((option) => !option.disabled && option.label.toLowerCase().startsWith(typed.current.text));
      if (match >= 0) setCursor(match);
    }
  };

  const host = trigger.current?.closest("dialog") ?? trigger.current?.ownerDocument.body;
  return (
    <>
      <button
        {...aria}
        ref={trigger}
        type="button"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        aria-activedescendant={open && cursor >= 0 ? `${id}-${cursor}` : undefined}
        className={[styles.trigger, styles[icon ? "icon" : variant], className].filter(Boolean).join(" ")}
        disabled={disabled}
        title={title}
        onClick={() => (open ? setOpen(false) : show())}
        onKeyDown={onKeyDown}
      >
        {icon ?? (
          <>
            {label ? <span className={styles.label}>{label}</span> : null}
            <span className={styles.value}>{options[selected]?.label ?? ""}</span>
            <ChevronDown size={14} aria-hidden className={styles.chevron} />
          </>
        )}
      </button>
      {open && host
        ? createPortal(
            <div ref={list} id={id} role="listbox" className={styles.menu} style={place ?? { visibility: "hidden" }}>
              {options.map((option, index) => (
                <div
                  key={index}
                  id={`${id}-${index}`}
                  role="option"
                  aria-selected={index === selected}
                  aria-disabled={option.disabled || undefined}
                  className={`${styles.option} ${index === cursor ? styles.cursor : ""}`.trim()}
                  onPointerMove={() => {
                    if (!option.disabled && index !== cursor) setCursor(index);
                  }}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={(event) => {
                    event.stopPropagation();
                    choose(index);
                  }}
                >
                  <span className={styles.optionLabel}>{option.label}</span>
                  {index === selected ? <Check size={14} aria-hidden /> : null}
                </div>
              ))}
            </div>,
            host,
          )
        : null}
    </>
  );
}
