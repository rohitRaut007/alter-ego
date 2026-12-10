import { z } from "zod";

/**
 * Progressive onboarding (ADR 0010). Mirrors goals/serializers.py on the API.
 * The API remains the authority; these validate forms and responses on the client.
 */

export const goalPath = z.enum(["architect", "navigator", "explorer"]);
export type GoalPath = z.infer<typeof goalPath>;

export const goalHorizon = z.enum(["3m", "6m", "1y", "2y", "date"]);
export const goalFeeling = z.enum(["drifting", "bored", "capable_of_more", "wrong_place", "just_finished"]);
export const firstTaskWhen = z.enum(["now", "evening", "before_bed", "tomorrow_morning"]);

/** Mirrors goals.horizon: a picked target date is 14 to 730 days away. */
export const MIN_TARGET_DAYS = 14;
export const MAX_TARGET_DAYS = 730;
export const MINUTES_PER_DAY_MAX = 720;

const isoDate = z.string().regex(/^\d{4}-\d{2}-\d{2}$/, "Use YYYY-MM-DD");

export const seedInput = z
  .strictObject({
    path: goalPath,
    statement: z.string().trim().max(200).optional(),
    direction: z.string().trim().max(200).optional(),
    feeling: goalFeeling.nullable().optional(),
    horizon: goalHorizon,
    target_date: isoDate.nullable().optional(),
    weekday_minutes: z.number().int().min(5).max(MINUTES_PER_DAY_MAX),
    weekend_minutes: z.number().int().min(0).max(MINUTES_PER_DAY_MAX),
    first_task_when: firstTaskWhen,
  })
  .refine((s) => s.horizon !== "date" || !!s.target_date, {
    message: "Pick a target date",
    path: ["target_date"],
  })
  .refine((s) => s.path !== "architect" || !!s.statement?.trim(), {
    message: "Write your goal in one sentence",
    path: ["statement"],
  });
export type SeedInput = z.infer<typeof seedInput>;

export const cardKey = z.enum([
  "goal",
  "reality",
  "tradeoffs",
  "plan",
  "daily_os",
  "knowledge",
  "character",
  "identity",
  "legacy",
  "presence",
]);
export type CardKey = z.infer<typeof cardKey>;

/** Mirrors goals.engine.CardState. */
export const cardState = z.enum(["locked", "needs_input", "calibrating", "active", "needs_review"]);
export type CardState = z.infer<typeof cardState>;

export const cardAnswerInput = z
  .strictObject({
    turn_idx: z.number().int().min(0),
    text: z.string().max(1200).optional(),
    choices: z.array(z.string().max(200)).max(12).optional(),
    skip: z.boolean().optional(),
  })
  .refine((a) => a.skip || !!a.text?.trim() || (a.choices?.length ?? 0) > 0, {
    message: "Write an answer, pick an option, or skip",
  });
export type CardAnswerInput = z.infer<typeof cardAnswerInput>;

export const cardOption = z.object({
  value: z.string(),
  label: z.string(),
  data: z.record(z.string(), z.unknown()).nullable().optional(),
});

export const cardQuestion = z.object({
  idx: z.number().int(),
  slot: z.string(),
  question: z.string(),
  input: z.enum(["text", "chips", "multi_chips", "options"]),
  options: z.array(cardOption),
  allow_custom: z.boolean(),
  skippable: z.boolean(),
  placeholder: z.string(),
  is_followup: z.boolean(),
});

export const card = z.object({
  key: cardKey,
  title: z.string(),
  kind: z.enum(["questions", "plan", "draft"]),
  state: cardState,
  reason: z.string(),
  unlocks_in_days: z.number().int().nullable(),
  est_minutes: z.number().int(),
  progress: z.number().min(0).max(1),
  sections: z.array(z.string()),
  question: cardQuestion.nullable(),
});
export type Card = z.infer<typeof card>;

/** Display copy for a card's locked or review reason token. */
export function cardReasonLabel(reason: string): string {
  const day = /^day:(\d+)$/.exec(reason);
  if (day) return `Unlocks on day ${day[1]}`;
  const labels: Record<string, string> = {
    after_goal: "Unlocks after your goal",
    after_reality: "Unlocks after your starting point",
    not_needed: "Not needed: your goal fits your time",
    tradeoffs: "Choose a tradeoff first",
    after_plan: "Unlocks once your plan is built",
    tier: "Available on the Full plan",
    opt_in: "Turn this on when you want it",
    plan_failed: "The plan needs another try",
    window_ending: "Plan your next two weeks",
    draft_failed: "This section needs another try",
  };
  return labels[reason] ?? "";
}
