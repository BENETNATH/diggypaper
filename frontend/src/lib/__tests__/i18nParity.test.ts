import en from "@/messages/en.json";
import fr from "@/messages/fr.json";
import de from "@/messages/de.json";
import es from "@/messages/es.json";

/** Flattens a locale file into its dot-notation key list. */
const flatten = (m: Record<string, unknown>, prefix = ""): string[] =>
  Object.entries(m).flatMap(([k, v]) => (typeof v === "string" ? [`${prefix}${k}`] : flatten(v as Record<string, unknown>, `${prefix}${k}.`)));

// spec 2026-11-02-frontend-vocabulary-a11y-polish: written BEFORE the §1/§2 rewrites,
// so any key forgotten in one locale (or added in only some) fails here.
describe("i18n key parity (4 locales)", () => {
  it("fr, en, de, es have exactly the same key set", () => {
    const sets = {
      fr: new Set(flatten(fr as Record<string, unknown>)),
      en: new Set(flatten(en as Record<string, unknown>)),
      de: new Set(flatten(de as Record<string, unknown>)),
      es: new Set(flatten(es as Record<string, unknown>)),
    };
    for (const [loc, keys] of Object.entries(sets).filter(([loc]) => loc !== "fr")) {
      const missing = [...sets.fr].filter((k) => !keys.has(k)).sort();
      const extra = [...keys].filter((k) => !sets.fr.has(k)).sort();
      expect({ [loc]: { missing, extra } }).toEqual({ [loc]: { missing: [], extra: [] } });
    }
  });

  // spec 2026-11-09-clarte-1: copy pins — removed keys gone everywhere, added keys present everywhere
  it("spec clarte-1: searchLabel/allSearches/activeTag absent, kpiScopeLine present, in the 4 locales", () => {
    const all = [fr, en, de, es];
    for (const m of all) {
      for (const gone of ["searchLabel", "allSearches", "activeTag"]) {
        expect((m.project as Record<string, unknown>)[gone]).toBeUndefined();
      }
      expect((m.project as Record<string, unknown>).kpiScopeLine).toBeTruthy();
    }
  });

  // spec 2026-11-09-clarte-2: copy pins — the optional tooltip is gone, the group legend +
  // counters + empty-corpus CTA exist in every locale
  it("spec clarte-2: optionalTitle absent, measureLegend/counter/importCta/noCorpus/nav.admin present, in the 4 locales", () => {
    const all = [fr, en, de, es];
    for (const m of all) {
      const p = m.project as Record<string, unknown>;
      expect(p.optionalTitle).toBeUndefined();
      for (const k of ["measureLegend", "counterRefs", "counterDraws", "counterActive", "importCta", "noCorpus"]) {
        expect(p[k]).toBeTruthy();
      }
      expect((m.nav as Record<string, unknown>).admin).toBeTruthy();
    }
  });

  // spec 2026-11-09-clarte-3: the gold/bench card + its keys are gone from the 4 locales;
  // the compact reminder + the overview « Réglages » section exist everywhere
  it("spec clarte-3: 11 card keys absent, settingsTitle/optionalToolingIntro/openGold/openBench present, in the 4 locales", () => {
    const all = [fr, en, de, es];
    for (const m of all) {
      const p = m.project as Record<string, unknown>;
      const i = m.inference as Record<string, unknown>;
      for (const gone of [
        "optionalTooling",
        "goldCard",
        "goldCardState",
        "benchCard",
        "benchCardState",
        "openTooling",
      ]) {
        expect(p[gone]).toBeUndefined();
      }
      for (const gone of ["goldSectionTitle", "goldExplained", "goldLink", "benchmarkExplained", "benchmarkLink"]) {
        expect(i[gone]).toBeUndefined();
      }
      for (const k of ["settingsTitle", "optionalToolingIntro", "openGold", "openBench"]) {
        expect(p[k]).toBeTruthy();
      }
      expect(i["triageSaveFailed"]).toBeTruthy(); // audit I-1: the failed save is surfaced
    }
  });

  // spec 2026-11-20-analyses-runs-2 F7: the segment control is « Corpus de questions »
  // (R1/R7) and the dead fork-409 panel copy is gone (R6) — in every locale.
  it("spec analyses-runs-2: project.corporaTitle present, chainPillsAria gone, in the 4 locales", () => {
    const all = [fr, en, de, es];
    for (const m of all) {
      const p = m.project as Record<string, unknown>;
      expect(p.corporaTitle).toBeTruthy();
      expect(p.chainPillsAria).toBeUndefined();
    }
  });

  // spec 2026-11-20-projets-quick-actions R6: the 3 new keys exist in every locale;
  // the role labels are the EXISTING team.lead / team.annotator (reused, not duplicated)
  it("spec projets-quick-actions: deleteProjectTitle/deleteProjectConfirm/shared present, in the 4 locales", () => {
    const all = [fr, en, de, es];
    for (const m of all) {
      const p = m.projects as Record<string, unknown>;
      for (const k of ["deleteProjectTitle", "deleteProjectConfirm", "shared"]) {
        expect(p[k]).toBeTruthy();
      }
      const team = m.team as Record<string, unknown>;
      expect(team.lead).toBeTruthy();
      expect(team.annotator).toBeTruthy();
    }
  });

  // spec 2026-12-21-corbeille R4 : l'annonce vocale sr-only de la suppression
  // (« {label} » déplacé vers la corbeille.) vit dans le namespace trash.
  it("spec corbeille-effet-suppression: trash.movedToTrash present in the 4 locales", () => {
    for (const m of [fr, en, de, es]) {
      expect((m.trash as Record<string, unknown>).movedToTrash).toBeTruthy();
    }
  });

  // spec 2026-12-21-corbeille R6: the UndoRow is gone — its keys must not linger.
  // articles.deleteSuccess and trash.restoreFailed stay (still used).
  it("spec corbeille-effet-suppression: the UndoRow keys are gone, key by key × 4 locales", () => {
    const gone: [keyof typeof fr, string][] = [
      ["models", "deleted"],
      ["gold", "deleted"],
      ["benchmarks", "deleted"],
      ["watches", "deleteSuccess"],
      ["watches", "undo"],
      ["watches", "restoreFailed"],
      ["common", "undo"],
    ];
    const still: string[] = [];
    for (const m of [fr, en, de, es]) {
      for (const [ns, key] of gone) {
        if ((m[ns] as Record<string, unknown>)[key] !== undefined) still.push(`${ns}.${key}`);
      }
    }
    expect(still).toEqual([]);
  });

  it("spec analyses-runs-2: the inference fork-409 keys are gone, the run state keys exist, in the 4 locales", () => {
    const all = [fr, en, de, es];
    for (const m of all) {
      const i = m.inference as Record<string, unknown>;
      for (const gone of ["questionLocked", "relaunch", "rerunWithModel", "rerunLaunch"]) {
        expect(i[gone]).toBeUndefined();
      }
      for (const k of ["corporaEmpty", "corpusCard", "runUnnamed", "outNew", "outOverwrite"]) {
        expect(i[k]).toBeTruthy();
      }
      const jobs = m.jobs as Record<string, unknown>;
      expect(jobs.status_CANCELLED).toBeTruthy(); // the gray « Annulée » badge (runStatusKey)
    }
  });
});
