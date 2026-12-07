import { BridgeError } from "./errors";
import { getTransport } from "./transport";
import type { DialogPathResult, GlossaryFileResult } from "./types";

interface NativeApi {
  open_epub_editor?: (payload: { path: string }) => Promise<{ opened: boolean }>;
  close_epub_editor?: () => Promise<{ closed: boolean }>;
  toggle_editor_fullscreen?: () => Promise<{ ok: boolean }>;
  choose_directory?: (payload?: {
    initial_path?: string;
  }) => Promise<DialogPathResult> | DialogPathResult;
  choose_directories?: (payload?: {
    initial_path?: string;
  }) => Promise<{ paths: string[] }> | { paths: string[] };
  choose_file?: (payload?: {
    initial_path?: string;
    extensions?: string[];
  }) => Promise<DialogPathResult> | DialogPathResult;
  choose_files?: (payload?: {
    initial_path?: string;
    extensions?: string[];
  }) => Promise<{ paths: string[] }> | { paths: string[] };
  save_file?: (payload?: {
    default_filename?: string;
    extensions?: string[];
  }) => Promise<DialogPathResult> | DialogPathResult;
  open_directory?: (payload: {
    path: string;
  }) => Promise<Record<string, unknown>> | Record<string, unknown>;
  reveal_file?: (payload: {
    path: string;
  }) => Promise<Record<string, unknown>> | Record<string, unknown>;
}

export const nativeEditor = {
  async open(path = ""): Promise<boolean> {
    if (!new URLSearchParams(window.location.search).has("desktop")) return false;
    if (!window.pywebview?.api) {
      await new Promise<void>((resolve, reject) => {
        const ready = () => { cleanup(); resolve(); };
        const timer = window.setTimeout(() => { cleanup(); reject(missing("open_epub_editor")); }, 5000);
        const cleanup = () => { window.clearTimeout(timer); window.removeEventListener("pywebviewready", ready); };
        window.addEventListener("pywebviewready", ready);
        if (window.pywebview?.api) ready();
      });
    }
    const handler = nativeApi().open_epub_editor;
    if (!handler) throw missing("open_epub_editor");
    await handler({ path });
    return true;
  },
  async close(): Promise<void> {
    const handler = nativeApi().close_epub_editor;
    if (!handler) throw missing("close_epub_editor");
    await handler();
    window.transoriaEditorCloseAcknowledged = true;
  },
  async toggleFullscreen(): Promise<void> {
    const handler = nativeApi().toggle_editor_fullscreen;
    if (!handler) throw missing("toggle_editor_fullscreen");
    await handler();
  },
};

declare global {
  interface Window {
    transoriaEditorCloseAcknowledged?: boolean;
    pywebview?: {
      api?: NativeApi;
    };
  }
}

function nativeApi(): NativeApi {
  const api = window.pywebview?.api;
  if (!api) {
    throw new BridgeError({
      code: "bridge.io_error",
      message: "Native desktop API is unavailable in browser mode.",
      retryable: false,
    });
  }
  return api;
}

export const nativeDialogs = {
  async chooseDirectory(initialPath?: string): Promise<DialogPathResult> {
    const handler = nativeApi().choose_directory;
    if (!handler) {
      throw missing("choose_directory");
    }
    return handler({ initial_path: initialPath });
  },

  async chooseDirectories(initialPath?: string): Promise<{ paths: string[] }> {
    const multi = nativeApi().choose_directories;
    if (multi) {
      return multi({ initial_path: initialPath });
    }
    const single = await this.chooseDirectory(initialPath);
    return { paths: single.path ? [single.path] : [] };
  },

  async chooseFile(
    initialPath: string | undefined,
    extensions: string[],
  ): Promise<DialogPathResult> {
    const handler = nativeApi().choose_file;
    if (!handler) {
      throw missing("choose_file");
    }
    return handler({ initial_path: initialPath, extensions });
  },

  async chooseFiles(
    initialPath: string | undefined,
    extensions: string[],
  ): Promise<{ paths: string[] }> {
    const multi = nativeApi().choose_files;
    if (multi) {
      return multi({ initial_path: initialPath, extensions });
    }
    const single = await this.chooseFile(initialPath, extensions);
    return { paths: single.path ? [single.path] : [] };
  },

  async chooseGlossaryFile(
    initialPath: string | undefined,
    extensions: string[],
  ): Promise<GlossaryFileResult> {
    const result = await this.chooseFile(initialPath, extensions);
    return {
      path: result.path,
      format: inferGlossaryFormat(result.path),
    };
  },

  async chooseSavePath(
    defaultFilename: string,
    extensions: string[],
  ): Promise<DialogPathResult> {
    const handler = nativeApi().save_file;
    if (!handler) {
      throw missing("save_file");
    }
    return handler({ default_filename: defaultFilename, extensions });
  },

  async openDirectory(path: string): Promise<Record<string, never>> {
    const handler = optionalNativeApi()?.open_directory;
    if (!handler) {
      await getTransport().call("dialogs.open_directory", { path });
      return {};
    }
    await handler({ path });
    return {};
  },

  async revealFile(path: string): Promise<Record<string, never>> {
    const handler = optionalNativeApi()?.reveal_file;
    if (!handler) {
      await getTransport().call("dialogs.reveal_file", { path });
      return {};
    }
    await handler({ path });
    return {};
  },
};

function missing(method: string): BridgeError {
  return new BridgeError({
    code: "bridge.not_found",
    message: `Native method not registered: ${method}`,
    retryable: false,
  });
}

function optionalNativeApi(): NativeApi | null {
  return window.pywebview?.api ?? null;
}

function inferGlossaryFormat(path: string | null): "xlsx" | "json" | null {
  if (!path) return null;
  const lowered = path.toLowerCase();
  if (lowered.endsWith(".xlsx")) return "xlsx";
  if (lowered.endsWith(".json")) return "json";
  return null;
}
