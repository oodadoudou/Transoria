import { comicBridge, dialogsBridge, type ComicSnapshot } from "@/bridge";
import { format, useMessages } from "@/locales";
import { useToastStore } from "@/store/useToastStore";
import { asError, useComicStore } from "./useComicStore";

export const report = (error: unknown) => useComicStore.setState({ error: asError(error) });
export const tell = (title: string) => useToastStore.getState().push({ variant: "success", title });

/** All texts as a table that can be changed elsewhere and brought back. */
export function useTextTable(comic: ComicSnapshot) {
  const t = useMessages().comic;
  const { apply } = useComicStore();
  return {
    exportTexts: async () => {
      try {
        const { path } = await dialogsBridge.chooseSavePath(`${comic.title} ${t.textTable}.xlsx`, ["xlsx", "txt"]);
        if (path) await comicBridge.exportTexts(comic.task_id, path);
      } catch (error) {
        report(error);
      }
    },
    importTexts: async () => {
      try {
        const { path } = await dialogsBridge.chooseGlossaryFile({ allowJson: false });
        if (!path) return;
        await apply(async ({ task_id }) => {
          const answer = await comicBridge.importTexts(task_id, path);
          tell(format(t.changedTexts, { n: answer.changed }));
          return answer;
        });
      } catch (error) {
        report(error);
      }
    },
  };
}
