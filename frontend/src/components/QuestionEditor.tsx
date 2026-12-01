"use client";

import { useTranslations } from "next-intl";
import { RankMetric, SchemaField } from "@/lib/api";
import { cleanOptions } from "@/lib/schema";
import { RANK_METRICS } from "@/lib/benchmark";
import { Button } from "@/components/ui/Button";
import { Checkbox, Field, Input, Select, Textarea } from "@/components/ui/Field";

const SECTION_KINDS = [
  "abstract",
  "introduction",
  "methods",
  "results",
  "discussion",
  "conclusion",
  "other",
];

/** Suggested example (never applied without a click); the question text is translated.
 *
 * Neutral, document-agnostic example: the previous one was a hardcoded biology
 * schema (AI behavior analysis + animal sex) that leaked into every new analysis.
 */
const SUGGESTED_FIELDS: SchemaField[] = [
  { key: "relevant", label: "Relevant", type: "boolean" },
];

const CHOICE_METRICS: RankMetric[] = ["accuracy"];

const slug = (s: string) =>
  s
    .normalize("NFD")
    .replace(/[̀-ͯ]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "")
    .replace(/^(\d)/, "f_$1")
    .slice(0, 40);

/** Smallest free key: `base`, else `base_2`, `base_3`, … (sliced after the suffix). */
const uniqueKey = (base: string, taken: Set<string>) => {
  let key = base;
  for (let n = 2; taken.has(key); n += 1) key = `${base}_${n}`.slice(0, 40);
  return key;
};

/** Controlled editor: question, answer fields, text parts read by the models. */
export function QuestionEditor({
  question,
  fields,
  sections,
  onChange,
}: {
  question: string;
  fields: SchemaField[];
  sections: string[];
  onChange: (next: {
    question: string;
    fields: SchemaField[];
    sections: string[];
  }) => void;
}) {
  const t = useTranslations("question");
  const ti = useTranslations("import");
  const set = (
    patch: Partial<{ question: string; fields: SchemaField[]; sections: string[] }>
  ) => onChange({ question, fields, sections, ...patch });

  function patchField(i: number, patch: Partial<SchemaField> & { options?: string[] }) {
    set({
      fields: fields.map((f, j) => {
        if (j !== i) return f;
        const { options, ...rest } = patch;
        const next = { ...f, ...rest };
        if (options !== undefined) next.options = options;
        if (rest.label !== undefined && f.key.startsWith("new_")) {
          const base = slug(rest.label);
          if (base) next.key = uniqueKey(base, new Set(fields.filter((_, j) => j !== i).map((x) => x.key)));
        }
        if ((rest.type === "choice" || rest.type === "multichoice") && !next.options?.length)
          next.options = ["YES", "NO"];
        // A choice / multichoice item only has accuracy (no recall / precision).
        if ((next.type === "choice" || next.type === "multichoice") && next.primary)
          next.metric = "accuracy";
        if (next.type === "text" || next.type === "integer") {
          delete next.primary; // the ranking criterion is a boolean / choice / multichoice item
          delete next.metric;
        }
        return next;
      }),
    });
  }

  /** A single ranking criterion: choosing one removes the old one; `null` keeps none. */
  function setPrimary(i: number | null) {
    set({
      fields: fields.map((f, j) => {
        const { primary, metric, ...rest } = f;
        void primary;
        const forced = f.type === "choice" || f.type === "multichoice";
        return j === i ? { ...rest, primary: true, metric: forced ? "accuracy" : (metric ?? "recall") } : rest;
      }),
    });
  }

  /** R4: move an item up / down (the order is the one asked of the model). */
  function move(i: number, dir: -1 | 1) {
    const j = i + dir;
    if (j < 0 || j >= fields.length) return;
    const next = [...fields];
    [next[i], next[j]] = [next[j], next[i]];
    set({ fields: next });
  }

  /** R4: duplicate an item right after itself (same type/options, a fresh key). */
  function duplicate(i: number) {
    const f = fields[i];
    const next = [...fields];
    next.splice(i + 1, 0, { ...f, key: uniqueKey(f.key, new Set(fields.map((x) => x.key))) });
    set({ fields: next });
  }

  function toggleSection(k: string) {
    set({ sections: sections.includes(k) ? sections.filter((x) => x !== k) : [...sections, k] });
  }

  return (
    <div className="flex flex-col gap-5">
      <Field label={t("questionLabel")} hint={t("questionHint")}>
        <Textarea rows={2} value={question} onChange={(e) => set({ question: e.target.value })} />
      </Field>
      {!question.trim() && !fields.length && (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-dashed border-border p-3 text-sm">
          <span className="text-muted">{t("suggestion")} :</span>
          <span className="text-foreground">{t("suggestionText")}</span>
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={() => set({ question: t("suggestionText"), fields: SUGGESTED_FIELDS })}
          >
            {t("suggestionUse")}
          </Button>
        </div>
      )}

      <div>
        <p className="text-sm font-medium text-foreground">{t("fieldsTitle")}</p>
        <p className="mb-2 text-xs text-muted">{t("fieldsHint")}</p>
        <div className="flex flex-col gap-3">
          {fields.map((f, i) => (
            <div key={i} className="grid gap-3 rounded-lg bg-surface-muted p-3 sm:grid-cols-[1fr_9rem_auto]">
              <Field label={t("fieldLabel")}>
                <Input value={f.label} onChange={(e) => patchField(i, { label: e.target.value })} />
              </Field>
              <Field label={t("fieldType")}>
                <Select value={f.type} onChange={(e) => patchField(i, { type: e.target.value as SchemaField["type"] })}>
                  <option value="boolean">{t("typeBoolean")}</option>
                  <option value="choice">{t("typeChoice")}</option>
                  <option value="multichoice">{t("typeMultichoice")}</option>
                  <option value="integer">{t("typeInteger")}</option>
                  <option value="text">{t("typeText")}</option>
                </Select>
              </Field>
              <div className="flex items-end gap-1">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  aria-label={t("moveUp")}
                  disabled={i === 0}
                  onClick={() => move(i, -1)}
                >
                  ↑
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  aria-label={t("moveDown")}
                  disabled={i === fields.length - 1}
                  onClick={() => move(i, 1)}
                >
                  ↓
                </Button>
                <Button type="button" variant="ghost" size="sm" aria-label={t("duplicate")} onClick={() => duplicate(i)}>
                  ⧉
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => set({ fields: fields.filter((_, j) => j !== i) })}
                  disabled={fields.length <= 1}
                >
                  {t("remove")}
                </Button>
              </div>
              <div className="flex flex-wrap items-center gap-3 text-sm sm:col-span-3">
                <label className="flex items-center gap-2 text-foreground">
                  <input
                    type="checkbox"
                    className="h-4 w-4 rounded border-border text-primary focus:ring-2 focus:ring-focus"
                    checked={!!f.badge}
                    onChange={() => patchField(i, { badge: !f.badge })}
                  />
                  {t("badgeLabel")}
                </label>
                <span className="basis-full text-xs text-muted">{t("badgeHint")}</span>
              </div>
              {f.type !== "text" && f.type !== "integer" && (
                <div className="flex flex-wrap items-center gap-3 text-sm sm:col-span-3">
                  <label className="flex items-center gap-2 text-foreground">
                    <input
                      type="radio"
                      name="primary-criterion"
                      className="h-4 w-4 border-border text-primary focus:ring-2 focus:ring-focus"
                      checked={!!f.primary}
                      onChange={() => setPrimary(i)}
                    />
                    {t("primaryLabel")}
                  </label>
                  {f.primary && (
                    <>
                      <Select
                        className="!w-auto !py-1"
                        aria-label={t("metricLabel")}
                        value={f.metric ?? "recall"}
                        onChange={(e) => patchField(i, { metric: e.target.value as RankMetric })}
                      >
                        {(f.type === "choice" || f.type === "multichoice" ? CHOICE_METRICS : RANK_METRICS).map((m) => (
                          <option key={m} value={m}>
                            {t(`metric_${m}`)}
                          </option>
                        ))}
                      </Select>
                      <Button type="button" variant="ghost" size="sm" onClick={() => setPrimary(null)}>
                        {t("primaryClear")}
                      </Button>
                    </>
                  )}
                  <span className="basis-full text-xs text-muted">{t("primaryHint")}</span>
                </div>
              )}
              {(f.type === "choice" || f.type === "multichoice") && (
                <div className="sm:col-span-3">
                  <Field label={t("options")} hint={t("optionsHint")}>
                    {/* Uncontrolled: the raw text stays editable while typing (no
                        live re-split that would eat « a, a » mid-keystroke); the
                        clean options are committed on blur. The key remounts the
                        input when the options change from outside (crate restore). */}
                    <Input
                      key={`${f.key}:${(f.options ?? []).join("|")}`}
                      defaultValue={(f.options ?? []).join(", ")}
                      onBlur={(e) => {
                        const cleaned = cleanOptions(e.target.value);
                        if (cleaned.join(",") !== (f.options ?? []).join(","))
                          patchField(i, { options: cleaned });
                      }}
                    />
                  </Field>
                </div>
              )}
            </div>
          ))}
        </div>
        <div className="mt-2">
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={() => {
              const keys = new Set(fields.map((x) => x.key));
              let n = 1;
              while (keys.has(`new_${n}`)) n += 1;
              set({ fields: [...fields, { key: `new_${n}`, label: "", type: "boolean" }] });
            }}
          >
            + {t("addField")}
          </Button>
        </div>
      </div>

      <div>
        <p className="text-sm font-medium text-foreground">{t("textTitle")}</p>
        <p className="mb-2 text-xs text-muted">{t("textHint")}</p>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          <Checkbox label={ti("kind_all")} checked={sections.includes("all")} onChange={() => toggleSection("all")} />
          {SECTION_KINDS.map((k) => (
            <Checkbox
              key={k}
              label={ti(`kind_${k}`)}
              checked={sections.includes(k) || sections.includes("all")}
              disabled={sections.includes("all")}
              onChange={() => toggleSection(k)}
            />
          ))}
        </div>
      </div>
    </div>
  );
}
