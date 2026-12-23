import type { ComicPage as Page } from "@/store/useTaskStore";
import { ComicPage } from "./ComicPage";
import { ComicPresetsPage } from "./PresetsPage";
import { ComicPromptPage } from "./PromptPage";
import { ComicSettingsPage } from "./SettingsPage";

export function ComicModule({ page }: { page: Page }) {
  switch (page) {
    case "presets":
      return <ComicPresetsPage />;
    case "prompt":
      return <ComicPromptPage />;
    case "settings":
      return <ComicSettingsPage />;
    default:
      return <ComicPage />;
  }
}
