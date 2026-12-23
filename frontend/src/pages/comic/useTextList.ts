import { useMemo, useState } from "react";
import type { ComicText } from "@/bridge";
import { across, filtered, holds, NO_FILTER, type Replaceable, type States, type TextFilter } from "./textFilter";

/** What is in sight of a list of texts: found by words, narrowed by what they are, or about to be replaced. */
export function useTextList(items: ComicText[], states: States, field: Replaceable, wordsOf: (item: ComicText) => string) {
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<TextFilter>(NO_FILTER);
  const [isFilterOpen, setIsFilterOpen] = useState(false);
  // Null while nothing is being replaced.
  const [old, setOld] = useState<string | null>(null);
  const shown = useMemo(() => {
    const words = search.trim().toLocaleLowerCase();
    return filtered(items, filter, states).filter(
      (item) => (!words || across(words).test(wordsOf(item).toLocaleLowerCase())) && (!old || holds(item, field, old)),
    );
  }, [items, states, field, wordsOf, search, filter, old]);
  const toggleFilter = () => {
    setIsFilterOpen(!isFilterOpen);
    if (isFilterOpen) setFilter(NO_FILTER);
  };
  return { items, states, field, search, setSearch, filter, setFilter, isFilterOpen, toggleFilter, old, setOld, shown };
}

export type TextList = ReturnType<typeof useTextList>;
