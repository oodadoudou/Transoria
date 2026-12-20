import { useState } from "react";
import { useMessages } from "@/locales";
import { Segmented } from "@/components/Segmented";
import { PromptConfigPage } from "../shared/PromptConfigPage";

type Stage = "translation" | "translation_review";

export function PromptPage() {
  const stages = useMessages().translation.promptStages;
  const [stage, setStage] = useState<Stage>("translation");
  return (
    <PromptConfigPage
      kind={stage}
      stageSwitch={
        <Segmented<Stage>
          ariaLabel={stages.label}
          options={[
            { id: "translation", label: stages.translate },
            { id: "translation_review", label: stages.review },
          ]}
          value={stage}
          onChange={setStage}
        />
      }
    />
  );
}
