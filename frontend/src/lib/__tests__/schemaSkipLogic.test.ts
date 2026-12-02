import { activeFields, conditionHolds, CONDITION_OPS } from "@/lib/schema";

describe("skip logic client mirror (spec 2026-12-01)", () => {
  it("operators per source type match the backend's CONDITION_OPS", () => {
    expect(CONDITION_OPS.boolean).toEqual(["eq"]);
    expect(CONDITION_OPS.choice).toEqual(["in"]);
    expect(CONDITION_OPS.multichoice).toEqual(["contains_any", "contains_none"]);
    expect(CONDITION_OPS.integer).toEqual(["lt", "eq", "gt"]);
  });

  it("conditionHolds evaluates every operator family", () => {
    expect(conditionHolds({ type: "boolean" }, true, "eq", true)).toBe(true);
    expect(conditionHolds({ type: "boolean" }, false, "eq", true)).toBe(false);
    expect(conditionHolds({ type: "boolean" }, "true", "eq", true)).toBe(false);
    expect(conditionHolds({ type: "choice" }, "in vivo", "in", ["in vivo"])).toBe(true);
    expect(conditionHolds({ type: "choice" }, " in  vivo ", "in", ["in vivo"])).toBe(true);
    expect(conditionHolds({ type: "multichoice" }, ["mice"], "contains_any", ["mice"])).toBe(true);
    expect(conditionHolds({ type: "multichoice" }, ["cats"], "contains_none", ["mice"])).toBe(true);
    expect(conditionHolds({ type: "multichoice" }, ["mice"], "contains_none", ["mice"])).toBe(false);
    expect(conditionHolds({ type: "integer" }, 4, "lt", 5)).toBe(true);
    expect(conditionHolds({ type: "integer" }, 5, "eq", 5)).toBe(true);
    expect(conditionHolds({ type: "integer" }, 4, "gt", 5)).toBe(false);
    expect(conditionHolds({ type: "integer" }, null, "gt", 0)).toBe(false);
  });

  it("activeFields is transitive and keeps the field order", () => {
    const fields = [
      { key: "animal", type: "boolean" },
      { key: "group_size", type: "integer", condition: { field: "animal", op: "eq", value: true } },
      {
        key: "subgroup",
        type: "text",
        condition: { field: "group_size", op: "gt", value: 3 },
      },
    ];
    expect(activeFields(fields, {}).map((f) => f.key)).toEqual(["animal"]);
    expect(activeFields(fields, { animal: false, group_size: 4 }).map((f) => f.key)).toEqual([
      "animal",
    ]);
    expect(activeFields(fields, { animal: true, group_size: 4 }).map((f) => f.key)).toEqual([
      "animal",
      "group_size",
      "subgroup",
    ]);
    expect(activeFields(fields, { animal: true, group_size: 3 }).map((f) => f.key)).toEqual([
      "animal",
      "group_size",
    ]);
  });
});
