import { useState } from "react";
import type { ComicPlace, ComicSnapshot } from "@/bridge";
import { Select } from "@/components/Select";
import { useMessages } from "@/locales";
import { DraftField } from "./DraftField";
import { useTextActions } from "./useTexts";

const NEW = "+";
const MIXED = "…";

interface SpeakerProps {
  comic: ComicSnapshot;
  regions: ComicPlace[];
  value: string;
  isLookedFor: boolean;
  isMixed?: boolean;
}

export function Speaker({ comic, regions, value, isLookedFor, isMixed = false }: SpeakerProps) {
  const t = useMessages().comic;
  const { edit, say } = useTextActions(comic);
  const [isNew, setIsNew] = useState(false);
  if (isNew) {
    return (
      <DraftField
        autoFocus
        label={t.newPerson}
        value=""
        onSave={(name) => (name.trim() ? say(regions, name.trim()) : Promise.resolve(false))}
        onLeave={() => setIsNew(false)}
      />
    );
  }
  return (
    <Select
      variant="field"
      aria-label={t.speaker}
      value={isMixed ? MIXED : value}
      onChange={({ target }) => {
        if (target.value === NEW) setIsNew(true);
        else if (target.value !== MIXED) void edit(regions, { speaker: target.value });
      }}
    >
      {isMixed ? <option value={MIXED}>{t.speaker}</option> : null}
      <option value="">{isLookedFor ? t.nobody : "—"}</option>
      {comic.people.map((person) => (
        <option key={person.id} value={person.id}>
          {person.name}
        </option>
      ))}
      <option value={NEW}>{t.addPerson}</option>
    </Select>
  );
}
