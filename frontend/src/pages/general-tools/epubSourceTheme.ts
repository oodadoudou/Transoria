import { HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { EditorView } from "@codemirror/view";
import { tags } from "@lezer/highlight";

const colors = HighlightStyle.define([
  { tag: [tags.tagName, tags.propertyName, tags.className, tags.keyword], color: "var(--warning)" },
  { tag: [tags.angleBracket, tags.comment, tags.processingInstruction, tags.documentMeta, tags.punctuation], color: "var(--muted)" },
  { tag: [tags.attributeName, tags.attributeValue, tags.string, tags.number, tags.unit, tags.color], color: "var(--ink-soft)" },
  { tag: tags.invalid, color: "var(--danger)" },
]);

const look = {
  "&": { color: "var(--ink)", backgroundColor: "transparent", fontSize: "var(--source-font-size)" },
  "&.cm-focused": { outline: "none" },
  ".cm-scroller": { fontFamily: "var(--font-mono)", lineHeight: "1.85" },
  ".cm-content": { caretColor: "var(--ink)", padding: "6px 0 24px" },
  ".cm-cursor, .cm-dropCursor": { borderLeftColor: "var(--ink)" },
  ".cm-gutters": { color: "var(--muted)", backgroundColor: "transparent", border: "0" },
  ".cm-activeLine": { backgroundColor: "var(--hover-wash)" },
  ".cm-activeLineGutter": { color: "var(--ink)", backgroundColor: "transparent" },
  "&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground, .cm-selectionBackground, .cm-content ::selection": { backgroundColor: "var(--text-selection-bg)" },
  ".cm-selectionMatch": { backgroundColor: "var(--active-wash)" },
  ".cm-foldPlaceholder": { color: "var(--muted)", backgroundColor: "var(--hover-wash)", border: "0" },
};

const build = (dark: boolean) => [EditorView.theme(look, { dark }), syntaxHighlighting(colors)];
const light = build(false);
const dark = build(true);

export const sourceTheme = (theme: string) => (theme === "dark" ? dark : light);
