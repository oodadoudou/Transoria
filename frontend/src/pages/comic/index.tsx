import type { ComicPage as Page } from "@/store/useTaskStore";
import { ComicPage } from "./ComicPage";
import { ComicPresetsPage } from "./PresetsPage";
import { ComicPromptPage } from "./PromptPage";

export function ComicModule({ page }: { page: Page }) {
  switch (page) {
    case "presets":
      return <ComicPresetsPage />;
    case "prompt":
      return <ComicPromptPage />;
    default:
      return <ComicPage />;
  }
}
