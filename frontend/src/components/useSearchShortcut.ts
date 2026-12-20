import { useEffect } from "react";

/** ⌘F / Ctrl+F goes to the page's own search instead of the browser's find bar. */
export function useSearchShortcut(focusSearch: () => void): void {
  useEffect(() => {
    function handler(event: KeyboardEvent): void {
      if (!(event.metaKey || event.ctrlKey)) return;
      if (event.key !== "f" && event.key !== "F") return;
      event.preventDefault();
      if (document.querySelector('[aria-modal="true"]')) return;
      focusSearch();
    }
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [focusSearch]);
}
