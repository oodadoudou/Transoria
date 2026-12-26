export type ToolFailureKind =
  | "drm"
  | "damaged"
  | "noText"
  | "inUse"
  | "permission"
  | "diskFull"
  | "missing"
  | "sameFile"
  | "outputExists"
  | "nothingSelected"
  | "noFiles"
  | "image"
  | "unknown";

const PATTERNS: ReadonlyArray<[ToolFailureKind, RegExp]> = [
  ["drm", /DRM protected|password required/i],
  ["sameFile", /cannot overwrite a selected input|matches input|overwrite is required/i],
  ["outputExists", /output \w+ already exists|FileExistsError/i],
  ["nothingSelected", /at least one .* (?:is required|must be selected)/i],
  ["noFiles", /no EPUB or TXT files found/i],
  ["inUse", /WinError 32|being used by another process|resource busy/i],
  ["permission", /PermissionError|Permission denied|Access is denied|Read-only file system|Operation not permitted|WinError 5\b/i],
  ["diskFull", /No space left|not enough space|WinError 112|Errno 28/i],
  ["image", /cover image must be|Unsupported cover image|UnidentifiedImageError/i],
  ["damaged", /BadZipFile|not a zip file|Invalid EPUB|OPF file not found|no OPF rootfile|Bad CRC|zlib\.error|\berror: Error -\d|EOFError|ParseError|XMLSyntaxError|empty EPUB archive|failed structure validation/i],
  ["noText", /no readable spine/i],
  ["missing", /FileNotFoundError|No such file|not found|does not exist/i],
];

export function classifyToolFailure(message: string): ToolFailureKind {
  return PATTERNS.find(([, pattern]) => pattern.test(message))?.[0] ?? "unknown";
}

/** The Python class name in front of a message says nothing to a reader. */
export function withoutExceptionName(message: string): string {
  return message
    .replace(/^Unhandled error in [\w.]+: /, "")
    .replace(/^(?:[a-z_]+\.)*[A-Za-z]*(?:Error|Exception|BadZipFile):\s*/, "");
}
