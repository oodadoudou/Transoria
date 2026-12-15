type Template = { text: string; proofread?: boolean | "sample" };

export function reviewMode(message: string, templates: Template[]): boolean | "sample" {
  const text = message.trim();
  // Saved templates can be in either language, even after switching the app locale.
  if (/^(?:抽检比例|sample rate)[ \t]*:/i.test(text.normalize("NFKC"))) return "sample";
  for (const template of templates) {
    if (template.proofread === "sample") {
      // Keep recognizing the original template without the rate line.
      const body = template.text.slice(template.text.indexOf("\n") + 1);
      if (body && text.startsWith(body)) return "sample";
    } else if (template.proofread && text === template.text) return true;
  }
  return false;
}
