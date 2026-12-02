/** Nettoyage des options saisies en virgule-séparé (bug options corrompues 2026-12-01) :
 * trim + repli des séquences d'espaces en un espace, suppression des vides et des
 * doublons exacts (casse conservée). Les mots collés ne sont PAS « devinés » —
 * c'est à l'utilisateur de les séparer. Le backend (check_fields) applique la même
 * règle au PATCH ; ici on évite de les stocker sales avant l'envoi. */
export function cleanOptions(text: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of text.split(",")) {
    const option = raw.replace(/\s+/g, " ").trim();
    if (option && !seen.has(option)) {
      seen.add(option);
      out.push(option);
    }
  }
  return out;
}

/** Skip logic (spec 2026-12-01-questions-conditionnelles): client mirror of the
 * backend's `CONDITION_OPS` / `condition_holds` / `active_fields` — the editor
 * and the review mask never wait for a 400 to know what is active. */
export const CONDITION_OPS: Record<string, string[]> = {
  boolean: ["eq"],
  choice: ["in"],
  multichoice: ["contains_any", "contains_none"],
  integer: ["lt", "eq", "gt"],
};

const normWs = (s: string) => s.replace(/\s+/g, " ").trim();

export function conditionHolds(
  src: { type: string },
  value: unknown,
  op: string,
  expected: unknown,
): boolean {
  if (value == null) return false;
  if (src.type === "boolean") return typeof value === "boolean" && value === expected;
  if (src.type === "choice")
    return (
      typeof value === "string" &&
      Array.isArray(expected) &&
      expected.some((o) => normWs(String(o)) === normWs(value))
    );
  if (src.type === "multichoice") {
    if (!Array.isArray(value)) return false;
    const have = value.filter((x) => typeof x === "string").map((x) => normWs(x));
    const wanted = (Array.isArray(expected) ? expected : []).map((o) => normWs(String(o)));
    return op === "contains_any"
      ? wanted.some((o) => have.includes(o))
      : !wanted.some((o) => have.includes(o));
  }
  if (src.type === "integer")
    return (
      typeof value === "number" &&
      Number.isInteger(value) &&
      ((op === "lt" && value < (expected as number)) ||
        (op === "eq" && value === (expected as number)) ||
        (op === "gt" && value > (expected as number)))
    );
  return false;
}

/** Fields to ask for, given the answers so far (transitive, in field order). */
export function activeFields<T extends { key: string; condition?: { field: string; op: string; value: unknown } }>(
  fields: T[],
  answers: Record<string, unknown>,
): T[] {
  const out: T[] = [];
  const byKey = new Map<string, T>();
  for (const f of fields) {
    const cond = f.condition;
    if (!cond) {
      out.push(f);
      byKey.set(f.key, f);
      continue;
    }
    const src = byKey.get(cond.field);
    if (!src) continue;
    if (conditionHolds({ type: (src as unknown as { type: string }).type }, answers[src.key], cond.op, cond.value)) {
      out.push(f);
      byKey.set(f.key, f);
    }
  }
  return out;
}
