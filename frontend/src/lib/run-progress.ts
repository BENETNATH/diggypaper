import type { InferenceJob } from "@/lib/api";

const num = (v: unknown): number => (typeof v === "number" ? v : 0);

/**
 * Coverage counters of one run (spec 2026-12-11-run-card-compteur-done R1):
 * `done` counts processed articles INCLUDING the reused ones of a resumed run
 * (same counter as the project banner); `fresh` counts the predictions created
 * by this run only.
 */
export function runProgress(
  job: InferenceJob,
  lot: number
): { done: number; total: number; fresh: number } {
  const done = job.result?.done != null ? num(job.result.done) : (job.n_predictions ?? 0);
  const total = num(job.result?.total) || lot;
  const fresh = job.n_predictions ?? done;
  return { done, total, fresh };
}