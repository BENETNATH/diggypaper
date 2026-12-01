import { cleanOptions } from "@/lib/schema";

describe("cleanOptions — options clean à la saisie (bug options corrompues 2026-12-01)", () => {
  it("trimme et plie les séquences d'espaces par option", () => {
    expect(cleanOptions("no  interaction of organs,  lack of immune system ")).toEqual([
      "no interaction of organs",
      "lack of immune system",
    ]);
  });

  it("jette les options vides (double virgule, virgule finale)", () => {
    expect(cleanOptions("a, , b,")).toEqual(["a", "b"]);
    expect(cleanOptions(", ,")).toEqual([]);
    expect(cleanOptions("")).toEqual([]);
  });

  it("jette les doublons exacts, garde l'ordre et la casse", () => {
    expect(cleanOptions("a, b, a, B")).toEqual(["a", "b", "B"]);
  });

  it("une option collée en entier reste collée (pas de devinette d'espaces)", () => {
    expect(cleanOptions("generationofasimulationmodel")).toEqual([
      "generationofasimulationmodel",
    ]);
  });
});
