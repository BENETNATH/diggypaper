import { createTranslator } from "next-intl";
import fr from "@/messages/fr.json";
import en from "@/messages/en.json";
import de from "@/messages/de.json";
import es from "@/messages/es.json";

// spec 2026-12-20-corbeille §9bis : next-intl ne résout PAS les clés plates _one/_other
// (convention i18next) — le pluriel doit être imbriqué dans la valeur (ICU). Les jest
// mockaient useTranslations (clé rendue telle quelle) → bug invisible. Ce test résout
// les catalogues RÉELS via le moteur next-intl, sans aucun mock.
const cases = [
  { locale: "fr", messages: fr, one: "Corbeille – 1 élément", other: "Corbeille – 2 éléments" },
  { locale: "en", messages: en, one: "Trash – 1 item", other: "Trash – 2 items" },
  { locale: "de", messages: de, one: "Papierkorb – 1 Element", other: "Papierkorb – 2 Elemente" },
  { locale: "es", messages: es, one: "Papelera – 1 elemento", other: "Papelera – 2 elementos" },
];

describe("trash.iconCount — résolution réelle next-intl (4 locales)", () => {
  it.each(cases)("$locale : count 1 → singulier, count 2 → pluriel", ({ locale, messages, one, other }) => {
    const t = createTranslator<{ trash: Record<string, string> }, "trash">({
      locale,
      messages: { trash: (messages as Record<string, Record<string, string>>).trash },
      namespace: "trash",
    });
    expect(t("iconCount", { count: 1 })).toBe(one);
    expect(t("iconCount", { count: 2 })).toBe(other);
  });
});