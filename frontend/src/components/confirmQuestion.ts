import { create } from "zustand";

interface Question {
  body: string;
  answer: (confirmed: boolean) => void;
}

// On its own, so that a hot update cannot leave the asking page and the dialog with different copies.
export const useQuestion = create<{ question: Question | null }>(() => ({ question: null }));
