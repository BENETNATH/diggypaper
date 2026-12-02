"use client";

import { useEffect, useRef, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { SchemaField } from "@/lib/api";
import { Field, Select, Checkbox, Input, Textarea } from "@/components/ui/Field";
import { activeFields } from "@/lib/schema";
import { Certainty } from "@/components/Certainty";

export type Values = Record<string, unknown>;

/**
 * Text field auto-sized to its height: the model's answers can span several
 * lines; a plain `<input>` truncated them (unreadable in full).
 */
export function AnswerTextarea({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 320)}px`; // ~11 lines, then internal scrolling
  }, [value]);
  return (
    <Textarea
      ref={ref}
      rows={2}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className="leading-snug"
    />
  );
}

/** Default values of a field set (boolean=false, choice/empty, text="").
 *
 * A choice field with no model answer starts EMPTY (neutral placeholder), not on
 * its first option: pre-selecting an answer made it look like the model (or the
 * reviewer) had already answered (relic of the hardcoded MODULE 5 schema).
 */
export function defaultValues(fields: SchemaField[], initial?: Values): Values {
  const out: Values = {};
  for (const f of fields) {
    out[f.key] =
      initial?.[f.key] ??
      (f.type === "boolean" ? false : f.type === "multichoice" ? [] : "");
  }
  return out;
}

/** Renders one field per SchemaField of the project's question. */
export function DecisionFields({
  fields,
  values,
  onChange,
  certainty,
  extra,
}: {
  fields: SchemaField[];
  values: Values;
  onChange: (next: Values) => void;
  /** Model certainty for each answer (field key → 0–1). */
  certainty?: Record<string, number | null>;
  /** Extra content under each field (e.g. the per-field evidence quotes, P-5). */
  extra?: (field: SchemaField) => ReactNode | null;
}) {
  const t = useTranslations("annotate");
  const set = (key: string, v: unknown) => onChange({ ...values, [key]: v });
  // Skip logic (spec 2026-12-01): only the fields active given the answers so far
  // are shown — unchecking the source item hides its dependents live.
  const shown = activeFields(fields, values);

  const renderField = (f: SchemaField) =>
    f.type === "boolean" ? (
      <Checkbox label={f.label} checked={Boolean(values[f.key])} onChange={(e) => set(f.key, e.target.checked)} />
    ) : f.type === "choice" ? (
      <Field label={f.label}>
        <Select value={String(values[f.key] ?? "")} onChange={(e) => set(f.key, e.target.value)}>
          <option value="" disabled>
            {t("notAnswered")}
          </option>
          {f.options?.map((o) => (
            <option key={o} value={o}>
              {o}
            </option>
          ))}
        </Select>
      </Field>
    ) : f.type === "multichoice" ? (
      // spec 2026-11-30 R10 : une case par option, état = tableau de strings, vide autorisé
      <Field label={f.label}>
        <div className="flex flex-col gap-1">
          {f.options?.map((o) => {
            const checked = Array.isArray(values[f.key]) && (values[f.key] as string[]).includes(o);
            return (
              <Checkbox
                key={o}
                label={o}
                checked={checked}
                onChange={() => {
                  const list = Array.isArray(values[f.key]) ? (values[f.key] as string[]) : [];
                  set(f.key, checked ? list.filter((x) => x !== o) : [...list, o]);
                }}
              />
            );
          })}
        </div>
      </Field>
    ) : f.type === "integer" ? (
      // spec 2026-11-30 R10 : entier signé, sans bornes ; "" = non répondu
      <Field label={f.label}>
        <Input
          type="number"
          step={1}
          value={values[f.key] === "" || values[f.key] == null ? "" : String(values[f.key])}
          onChange={(e) => set(f.key, e.target.value === "" ? "" : Number(e.target.value))}
        />
      </Field>
    ) : (
      <Field label={f.label}>
        <AnswerTextarea value={String(values[f.key] ?? "")} onChange={(v) => set(f.key, v)} />
      </Field>
    );

  return (
    <div className="flex flex-col gap-4">
      {shown.map((f) => (
        <div key={f.key}>
          {certainty?.[f.key] != null && (
            <div className="mb-1 flex items-center gap-2 text-xs text-muted">
              {t("modelCertainty")} <Certainty value={certainty[f.key]} />
            </div>
          )}
          {renderField(f)}
          {extra?.(f) ?? null}
        </div>
      ))}
    </div>
  );
}
