import type { QuickPrompt } from "@/bridge";

type Template = QuickPrompt & { proofread?: boolean | "sample" };
type DefaultPrompt = Template & { template_id: string };

// Before templates were editable, the settings array contained only personal shortcuts.
const originalIds = ["sample", "deep", "glossary", "names", "gender", "residue", "epub"];

export function mergePrompts(defaults: DefaultPrompt[], saved: QuickPrompt[]): Template[] {
  const catalog = new Map(defaults.map(prompt => [prompt.template_id, prompt]));
  const rows: Template[] = [];
  function append(prompt: QuickPrompt) {
    const base = prompt.template_id && catalog.get(prompt.template_id);
    if (!base) {
      rows.push(prompt);
      return;
    }
    catalog.delete(base.template_id);
    rows.push(prompt.use_default ? { ...base, use_default: true } : { ...prompt, proofread: base.proofread });
  }
  if (saved.length && !saved.some(prompt => prompt.template_id)) {
    for (const id of originalIds) {
      const base = catalog.get(id);
      if (base) append({ ...base, use_default: true });
    }
  }
  saved.forEach(append);
  for (const base of catalog.values()) rows.push({ ...base, use_default: true });
  return rows;
}

export function editPrompt(rows: QuickPrompt[], index: number | "new", prompt: QuickPrompt): QuickPrompt[] {
  if (index === "new") return [...rows, prompt];
  return rows.map((old, i) => {
    if (i !== index) return old;
    return old.template_id ? { ...prompt, template_id: old.template_id, use_default: false } : prompt;
  });
}

export function reviewMode(message: string, templates: Template[]): boolean | "sample" {
  const text = message.trim();
  if (/^(?:抽检比例|sample rate)[ \t]*:/i.test(text.normalize("NFKC"))) return "sample";
  for (const template of templates) {
    if (!template.proofread) continue;
    if (text === template.text.trim()) return template.proofread;
    // The original spot-check shortcut had no rate line. Never prefix-match a user's own text.
    if (template.proofread === "sample" && template.use_default !== false) {
      const body = template.text.slice(template.text.indexOf("\n") + 1);
      if (body && text.startsWith(body)) return "sample";
    }
  }
  return false;
}
