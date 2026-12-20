import { useEffect } from "react";
import { create } from "zustand";
import { useMessages } from "@/locales";
import { ConfirmDialog } from "./ConfirmDialog";

interface Question {
  body: string;
  answer: (confirmed: boolean) => void;
}

const useQuestion = create<{ question: Question | null }>(() => ({ question: null }));

/** In-app replacement for `window.confirm`; a newer question cancels an open one. */
export function askConfirm(body: string): Promise<boolean> {
  useQuestion.getState().question?.answer(false);
  return new Promise((resolve) => {
    useQuestion.setState({
      question: {
        body,
        answer: (confirmed) => {
          useQuestion.setState({ question: null });
          resolve(confirmed);
        },
      },
    });
  });
}

export function ConfirmHost() {
  const question = useQuestion((state) => state.question);
  const { confirm, cancel } = useMessages().common;
  useEffect(() => {
    if (!question) return;
    // Page shortcuts must not act behind the question.
    const hold = (event: KeyboardEvent) => {
      // A held Enter that opened the question must not answer it.
      if (["Escape", "Enter", " "].includes(event.key) && !event.repeat) return;
      event.stopImmediatePropagation();
      event.preventDefault();
      if (event.key !== "Tab") return;
      const buttons = [...document.querySelectorAll<HTMLElement>("[data-confirm-dialog] button")];
      const at = buttons.indexOf(document.activeElement as HTMLElement);
      buttons[(at + (event.shiftKey ? -1 : 1) + buttons.length) % buttons.length]?.focus();
    };
    window.addEventListener("keydown", hold, true);
    return () => window.removeEventListener("keydown", hold, true);
  }, [question]);
  if (!question) return null;
  return (
    <ConfirmDialog
      body={question.body}
      confirm={confirm}
      cancel={cancel}
      onConfirm={() => question.answer(true)}
      onCancel={() => question.answer(false)}
    />
  );
}
