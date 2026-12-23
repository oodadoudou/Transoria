import type { ComicLanguages, ComicPlan, ComicPreset, ComicSettings, ComicShape, ComicSnapshot, ModelProfile } from "@/bridge";

export const shapeOf = ({ layout, right_to_left }: ComicSettings): ComicShape =>
  layout === "strip" ? "strip" : right_to_left ? "rtl" : "ltr";

export const withShape = ({ source_language, target_language }: ComicLanguages, shape: ComicShape): ComicSettings => ({
  source_language,
  target_language,
  layout: shape === "strip" ? "strip" : "paged",
  right_to_left: shape === "rtl",
});

/** A preset that names no shape leaves a comic the one it has, or was found to have. */
export function settingsFrom(preset: ComicPreset, comic: Pick<ComicSnapshot, "settings" | "layout">): ComicSettings {
  if (preset.shape) return withShape(preset, preset.shape);
  if (comic.settings) return withShape(preset, shapeOf(comic.settings));
  if (comic.layout === "strip") return withShape(preset, "strip");
  return withShape(preset, preset.source_language === "ja" ? "rtl" : "ltr");
}

type Known = Pick<ModelProfile, "id" | "api_key_status">;

/** The plan with the models that will really be used, when one was not chosen or is gone. */
export function planInUse(plan: ComicPlan, models: readonly Known[], painters: readonly Known[], usual: string | null): ComicPlan {
  const known = (id: string | null) => models.find((model) => model.id === id)?.id;
  const painter = painters.find((model) => model.id === plan.painter);
  return {
    ...plan,
    profile_id: known(plan.profile_id) ?? known(usual) ?? models[0]?.id ?? "",
    painter: painter?.id ?? "",
    paint: plan.paint && canPaint(painter),
  };
}

export const canPaint = (painter: Known | undefined): boolean => painter !== undefined && painter.api_key_status !== "missing";

const isSame = (one: unknown, other: unknown): boolean => JSON.stringify(one) === JSON.stringify(other);

/** Whether a comic is still set up the way the preset says. */
export const isAsPreset = (
  comic: Pick<ComicSnapshot, "settings" | "layout" | "plan">,
  preset: ComicPreset,
  inUse: (plan: ComicPlan) => ComicPlan,
): boolean =>
  comic.settings !== null &&
  shapeOf(settingsFrom(preset, comic)) === shapeOf(comic.settings) &&
  comic.settings.source_language === preset.source_language &&
  comic.settings.target_language === preset.target_language &&
  isSame(inUse(comic.plan), inUse(preset.plan));

const STAGE = { profile_id: "", prompt_id: "", pause: false };

export const newPreset = (name: string): ComicPreset => ({
  id: "",
  name,
  source_language: "kr",
  target_language: "zh",
  shape: "",
  plan: {
    profile_id: "",
    paint: false,
    painter: "",
    check: true,
    check_model: "",
    prompt: "",
    stages: { read: STAGE, story: STAGE, terms: STAGE, translate: STAGE },
  },
});
