import type { ComicLanguages, ComicPlan, ComicSettings, ComicSnapshot, ComicStage, ComicStep, Language, PromptKind } from "@/bridge";

export type ComicScreen = "confirm" | "texts" | "terms" | "translation" | "export";
export type ComicResult = Exclude<ComicScreen, "confirm" | "export">;

export const SCREENS: readonly ComicScreen[] = ["confirm", "texts", "terms", "translation", "export"];
export const STAGES: readonly ComicStage[] = ["read", "story", "terms", "translate"];

export const SOURCES: readonly Language[] = ["kr", "ja", "zh", "zh-Hant", "en"];
export const TARGETS: readonly Language[] = ["zh", "zh-Hant", "en"];

/** Another original language; what it was translated into may have to give way. */
export const withSource = ({ target_language }: ComicLanguages, source: Language): ComicLanguages => ({
  source_language: source,
  target_language: target_language === source ? (TARGETS.find((id) => id !== source) ?? target_language) : target_language,
});

/** The settings of a comic, or what it would start with. */
export const settingsOf = (comic: Pick<ComicSnapshot, "settings" | "suggested" | "layout">): ComicSettings =>
  comic.settings ?? {
    source_language: comic.suggested?.source_language ?? "kr",
    target_language: comic.suggested?.target_language ?? "zh",
    layout: comic.layout,
    right_to_left: false,
  };

/** The stages that work for the translation. */
export const HELPERS = ["read", "story", "terms"] as const satisfies readonly ComicStage[];

/** The steps beside the translation that do not go the usual way. */
export const ownStages = (plan: ComicPlan, canPaint: boolean): ComicStep[] => [
  ...HELPERS.filter((stage) => {
    const { profile_id, prompt_id } = plan.stages[stage];
    return profile_id !== "" || (prompt_id !== "" && !prompt_id.startsWith("default-"));
  }),
  ...(plan.check && plan.check_model === "" ? [] : (["check"] as const)),
  ...(canPaint && plan.paint ? (["paint"] as const) : []),
];

/** The usual prompt; it is English when the app or the translation is. */
export const usualPrompt = (kind: PromptKind, locale: string, target: Language): string =>
  `default-${kind.replace("_", "-")}-${locale === "en" || target === "en" ? "en" : "zh"}`;

/** What to keep of a typed prompt: nothing when it is empty or says the same as the preset. */
export const promptEdit = (typed: string, preset: string): string =>
  typed.trim() === "" || typed.trim() === preset.trim() ? "" : typed;

/** Another preset for the translation, as it is. */
export const withPrompt = (plan: ComicPlan, id: string): ComicPlan => ({
  ...plan,
  prompt: "",
  stages: { ...plan.stages, translate: { ...plan.stages.translate, prompt_id: id } },
});

/** Where the results of a step are shown. */
const SHOWN_ON: Record<ComicStep | "trial", ComicResult> = {
  open: "texts",
  find: "texts",
  read: "texts",
  story: "texts",
  terms: "terms",
  translate: "translation",
  check: "translation",
  shorten: "translation",
  trial: "translation",
  erase: "translation",
  paint: "translation",
};

type Job = Pick<ComicSnapshot, "status" | "settings" | "counts" | "exported" | "paused_at" | "progress" | "spent">;

export const isRunning = (comic: Pick<Job, "status">): boolean =>
  comic.status === "running" || comic.status === "stopping";

export function screenOf(step: ComicStep | "trial" | "" | undefined): ComicResult | null {
  return (step && SHOWN_ON[step]) || null;
}

export function reachable(comic: Job): readonly ComicScreen[] {
  if (!comic.settings) return ["confirm"];
  const { texts = 0, translated = 0 } = comic.counts;
  const isDone = comic.status === "completed" || Boolean(comic.exported);
  const open: Record<ComicScreen, boolean> = {
    confirm: true,
    texts: true,
    terms: isDone || texts > 0,
    translation: isDone || translated > 0 || ["terms", "trial"].includes(comic.paused_at) || screenOf(comic.progress?.step) === "translation",
    export: isDone || translated > 0,
  };
  return SCREENS.filter((screen) => open[screen]);
}

export function firstScreen(comic: Job): ComicScreen {
  if (!comic.settings) return "confirm";
  if (comic.status === "completed") return "translation";
  return screenOf(comic.progress?.step) ?? screenOf(comic.paused_at) ?? ((comic.counts.translated ?? 0) > 0 ? "translation" : "texts");
}

/** Where the person was, unless something is happening elsewhere. */
export function screenToOpen(comic: Job & Pick<ComicSnapshot, "place">): ComicScreen {
  const last = comic.place?.screen;
  const isStillThere = last && last !== "confirm" && reachable(comic).includes(last);
  return isStillThere && !isRunning(comic) ? last : firstScreen(comic);
}

/** Where to look next when a job moved on, or null to stay: only who was watching is taken along. */
export function followed(before: Job, now: Job, screen: ComicScreen): ComicScreen | null {
  const was = screenOf(before.progress?.step);
  if (!isRunning(before) || was !== screen) return null;
  // A job that only did one text again is still paused where it was.
  const next = isRunning(now) ? screenOf(now.progress?.step) : before.paused_at ? null : screenOf(now.paused_at);
  return next && SCREENS.indexOf(next) > SCREENS.indexOf(screen) ? next : null;
}

/** The screen that fills once a job goes on from where it paused. */
export function screenAfter(paused: ComicStage | "trial" | ""): ComicResult | null {
  if (paused === "trial") return "texts";
  return screenOf(paused ? STAGES[STAGES.indexOf(paused) + 1] : "");
}

/** Whether what a screen shows is complete. */
export function isFinished(comic: Job, screen: ComicResult): boolean {
  if (isRunning(comic)) return false;
  if (comic.status === "completed") return true;
  if (comic.paused_at === "trial") return false;
  const reached = screenOf(comic.paused_at);
  return reached !== null && SCREENS.indexOf(reached) >= SCREENS.indexOf(screen);
}

export function secondsFor(comic: Job, screen: ComicResult): number {
  const steps = Object.keys(SHOWN_ON) as ComicStep[];
  return steps.reduce((sum, step) => sum + (SHOWN_ON[step] === screen ? (comic.spent[step] ?? 0) : 0), 0);
}
