import { useState } from "react";
import { Segmented } from "@/components/Segmented";
import { useMessages } from "@/locales";
import { PromptConfigPage } from "../shared/PromptConfigPage";

type Stage = "comic_translation" | "comic_story" | "comic_terms";

export function ComicPromptPage() {
  const { stages, prompt } = useMessages().comic;
  const [stage, setStage] = useState<Stage>("comic_translation");
  return (
    <PromptConfigPage
      kind={stage}
      isChosenHere={false}
      stageSwitch={
        <Segmented<Stage>
          ariaLabel={prompt}
          options={[
            { id: "comic_translation", label: stages.translate },
            { id: "comic_story", label: stages.story },
            { id: "comic_terms", label: stages.terms },
          ]}
          value={stage}
          onChange={setStage}
        />
      }
    />
  );
}
