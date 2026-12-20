import { useMemo, useSyncExternalStore } from "react";

export function useMediaQuery(query: string) {
  const store = useMemo(() => {
    const media = typeof window !== "undefined" ? window.matchMedia?.(query) : null;
    return {
      matches: () => media?.matches ?? false,
      subscribe: (update: () => void) => {
        media?.addEventListener("change", update);
        return () => media?.removeEventListener("change", update);
      },
    };
  }, [query]);
  return useSyncExternalStore(store.subscribe, store.matches, () => false);
}
