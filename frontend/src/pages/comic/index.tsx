import type { ComicPage as Page } from "@/store/useTaskStore";
import { ComicPage } from "./ComicPage";
import { ComicSettingsPage } from "./SettingsPage";

export function ComicModule({ page }: { page: Page }) {
  return page === "settings" ? <ComicSettingsPage /> : <ComicPage />;
}
