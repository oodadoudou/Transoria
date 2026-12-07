import { useMessages } from "@/locales";
import type { TranslationPage } from "@/store/useTaskStore";
import { PlaceholderPage } from "../PlaceholderPage";
import { WorkflowPresetsPage } from "../shared/WorkflowPresetsPage";
import { GlossaryPage } from "./GlossaryPage";
import { AgentPage } from "./AgentPage";
import { ProofreadingPage } from "./ProofreadingPage";
import { PromptPage } from "./PromptPage";
import { RunPage } from "./RunPage";
import { SettingsPage } from "./SettingsPage";
import { TextPreservePage } from "./TextPreservePage";
import { TranslationReplacementPage } from "./TranslationReplacementPage";

interface TranslationModuleProps {
  page: TranslationPage;
}

export function TranslationModule({ page }: TranslationModuleProps) {
  const messages = useMessages();
  if (page === "run") return <RunPage />;
  if (page === "settings") return <SettingsPage />;
  if (page === "prompt") return <PromptPage />;
  if (page === "presets") return <WorkflowPresetsPage owner="translation" />;
  if (page === "glossary") return <GlossaryPage />;
  if (page === "proofreading") return <ProofreadingPage />;
  if (page === "agent") return <AgentPage />;
  if (page === "textPreserve") return <TextPreservePage />;
  if (page === "preReplacement")
    return <TranslationReplacementPage group="pre" />;
  if (page === "postReplacement")
    return <TranslationReplacementPage group="post" />;
  return <PlaceholderPage title={messages.pages.translation[page]} />;
}
