import { MessageCircleQuestion } from "lucide-react";
import { createContext, useContext } from "react";
import { IconButton } from "@/components/IconButton";
import { useMessages } from "@/locales";

export const DiscussionContext = createContext<((key: string) => void) | null>(null);

export function AskButton({ threadKey }: { threadKey: string }) {
  const open = useContext(DiscussionContext);
  const label = useMessages().assistant.askAgain;
  if (!open) return null;
  return (
    <IconButton label={label} onClick={(event) => { event.stopPropagation(); open(threadKey); }}>
      <MessageCircleQuestion size={16} />
    </IconButton>
  );
}
