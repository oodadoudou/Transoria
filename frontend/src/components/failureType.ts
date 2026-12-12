export type FailureType =
  | "thinkingRequired"
  | "thinkingIgnored"
  | "outputLimit"
  | "contentFilter"
  | "timeout"
  | "rateLimit"
  | "connection"
  | "format"
  | "lineCount"
  | "languageMismatch"
  | "emptyInput"
  | "unknown";

export function classifyFailure(code: string, message: string): FailureType {
  const haystack = `${code} ${message}`.toLowerCase();
  if (haystack.includes("thinking_off_unsupported")) {
    return "thinkingRequired";
  }
  if (haystack.includes("thinking_off_ignored")) {
    return "thinkingIgnored";
  }
  if (haystack.includes("length_truncated") || /finish_reason=['"]?(length|max_tokens|model_context_window_exceeded)\b/.test(haystack)) {
    return "outputLimit";
  }
  if (haystack.includes("content_filter")) {
    return "contentFilter";
  }
  if (
    haystack.includes("429") ||
    haystack.includes("rate") ||
    haystack.includes("限流") ||
    haystack.includes("too many requests")
  ) {
    return "rateLimit";
  }
  if (haystack.includes("timeout") || haystack.includes("timed out")) {
    return "timeout";
  }
  if (
    haystack.includes("connect") ||
    haystack.includes("network") ||
    haystack.includes("readerror") ||
    haystack.includes("transport")
  ) {
    return "connection";
  }
  if (
    haystack.includes("line_count") ||
    haystack.includes("line count") ||
    haystack.includes("行数")
  ) {
    return "lineCount";
  }
  if (
    haystack.includes("json") ||
    haystack.includes("format") ||
    haystack.includes("decode") ||
    haystack.includes("格式")
  ) {
    return "format";
  }
  if (
    haystack.includes("source language") ||
    haystack.includes("configured source") ||
    haystack.includes("源语言") ||
    haystack.includes("未检测到")
  ) {
    return "languageMismatch";
  }
  if (
    haystack.includes("empty") ||
    haystack.includes("no chunks") ||
    haystack.includes("no usable") ||
    haystack.includes("空")
  ) {
    return "emptyInput";
  }
  return "unknown";
}

export function reviewFailureReason(error: string, labels: { jobInvalidReply: string; jobFilteredReply: string; jobOutputLimit: string }): string {
  if (/^Invalid review reply/i.test(error)) return labels.jobInvalidReply;
  const reason = classifyFailure("", error);
  if (reason === "outputLimit") return labels.jobOutputLimit;
  return reason === "contentFilter" ? labels.jobFilteredReply : error;
}

// Older sessions stored the model-facing tool reply in the visible event.
export function legacyReviewBatch(evidence = "") {
  const counts = /^reviewed (\d+)\/(\d+) segments\b/.exec(evidence);
  if (!counts) return undefined;
  const failure = /failed requests: (\d+); first: \S+: ([^\n]*)/.exec(evidence);
  return {
    reviewed: Number(counts[1]), total: Number(counts[2]),
    failed: Number(failure?.[1] ?? 0), error: failure?.[2] ?? "",
  };
}
