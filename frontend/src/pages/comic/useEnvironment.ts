import { useEffect, useState } from "react";
import { comicBridge, type ComicEnvironment } from "@/bridge";

export function useEnvironment() {
  const [environment, setEnvironment] = useState<ComicEnvironment | null>(null);
  useEffect(() => {
    comicBridge.environment().then(setEnvironment, () => undefined);
  }, []);
  return [environment, setEnvironment] as const;
}
