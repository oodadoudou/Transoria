import { useEffect, useState } from "react";
import { create } from "zustand";
import { comicBridge, type ComicPreset } from "@/bridge";
import { report } from "./tables";

export interface Editing {
  seed: ComicPreset;
  draft?: ComicPreset;
}

interface PresetsState {
  /** Left open to add a model; it is shown again when the person comes back. */
  unfinished: Editing | null;
  presets: ComicPreset[] | null;
  /** The one new comics start with. */
  used: string;
  load: () => Promise<void>;
  /** Answers with what was saved, or null. */
  save: (preset: ComicPreset) => Promise<ComicPreset | null>;
  remove: (id: string) => Promise<void>;
}

export const useComicPresetsStore = create<PresetsState>((set) => ({
  unfinished: null,
  presets: null,
  used: "",
  load: () => comicBridge.presets().then(set, report),
  save: async (preset) => {
    try {
      const { saved, ...known } = await comicBridge.savePreset(preset);
      set(known);
      return known.presets.find(({ id }) => id === saved) ?? null;
    } catch (error) {
      report(error);
      return null;
    }
  },
  remove: (id) => comicBridge.deletePreset(id).then(set, report),
}));

export function useComicPresets() {
  const store = useComicPresetsStore();
  const { load } = store;
  useEffect(() => {
    void load();
  }, [load]);
  return store;
}

/** The preset that is open in the editor. */
export function usePresetEditor() {
  const [editing, setEditing] = useState<Editing | null>(() => useComicPresetsStore.getState().unfinished);
  useEffect(() => useComicPresetsStore.setState({ unfinished: null }), []);
  return {
    editing,
    edit: (seed: ComicPreset) => setEditing({ seed }),
    close: () => setEditing(null),
    leave: (draft: ComicPreset) => useComicPresetsStore.setState({ unfinished: editing && { seed: editing.seed, draft } }),
  };
}
