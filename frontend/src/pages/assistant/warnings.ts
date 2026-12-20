// Older sessions and already-running workers may emit a singular message.
export function warningLines(event: { messages?: unknown; message?: unknown }): string[] {
  for (const value of [event.messages, event.message]) {
    const lines = (Array.isArray(value) ? value : [value])
      .filter((line): line is string => typeof line === "string" && !!line.trim());
    if (lines.length) return lines;
  }
  return [];
}
