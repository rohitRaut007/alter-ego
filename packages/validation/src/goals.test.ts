import { describe, expect, it } from "vitest";

import { card, cardAnswerInput, cardReasonLabel, seedInput } from "./goals";

const seed = {
  path: "architect",
  statement: "Ship a deployment dashboard",
  horizon: "3m",
  weekday_minutes: 60,
  weekend_minutes: 120,
  first_task_when: "evening",
} as const;

describe("seedInput", () => {
  it("accepts a valid architect seed", () => {
    expect(seedInput.safeParse(seed).success).toBe(true);
  });

  it("requires a statement for architects only", () => {
    expect(seedInput.safeParse({ ...seed, statement: " " }).success).toBe(false);
    expect(seedInput.safeParse({ ...seed, path: "explorer", statement: undefined }).success).toBe(true);
  });

  it("requires a target date when the horizon is a date", () => {
    expect(seedInput.safeParse({ ...seed, horizon: "date" }).success).toBe(false);
    expect(seedInput.safeParse({ ...seed, horizon: "date", target_date: "2027-03-01" }).success).toBe(true);
  });

  it("bounds the minutes like the API", () => {
    expect(seedInput.safeParse({ ...seed, weekday_minutes: 4 }).success).toBe(false);
    expect(seedInput.safeParse({ ...seed, weekend_minutes: 721 }).success).toBe(false);
  });

  it("rejects unknown keys", () => {
    expect(seedInput.safeParse({ ...seed, extra: 1 }).success).toBe(false);
  });
});

describe("cardAnswerInput", () => {
  it("needs text, a choice, or a skip", () => {
    expect(cardAnswerInput.safeParse({ turn_idx: 0 }).success).toBe(false);
    expect(cardAnswerInput.safeParse({ turn_idx: 0, text: "x" }).success).toBe(true);
    expect(cardAnswerInput.safeParse({ turn_idx: 0, choices: ["yes"] }).success).toBe(true);
    expect(cardAnswerInput.safeParse({ turn_idx: 0, skip: true }).success).toBe(true);
  });
});

describe("card", () => {
  it("parses a card as the API returns it", () => {
    const res = card.safeParse({
      key: "character",
      title: "Character",
      kind: "draft",
      state: "locked",
      reason: "day:3",
      unlocks_in_days: 3,
      est_minutes: 0,
      progress: 0,
      sections: ["character"],
      question: null,
    });
    expect(res.success).toBe(true);
  });
});

describe("cardReasonLabel", () => {
  it("describes day locks and known tokens", () => {
    expect(cardReasonLabel("day:14")).toBe("Unlocks on day 14");
    expect(cardReasonLabel("tier")).toBe("Available on the Full plan");
    expect(cardReasonLabel("unknown")).toBe("");
  });
});
