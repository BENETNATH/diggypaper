import { runProgress } from "@/lib/run-progress";
import type { InferenceJob } from "@/lib/api";

/** Minimal job: only the fields runProgress reads; the rest is boilerplate. */
const job = (fields: Partial<InferenceJob>): InferenceJob => ({
  id: "j1",
  project_id: "p1",
  prompt_template_id: null,
  model_used: "Kev",
  status: "RUNNING",
  result: null,
  error: null,
  created_at: null,
  completed_at: null,
  ...fields,
});

// spec 2026-12-11-run-card-compteur-done R6: cases (a)–(f).
describe("runProgress", () => {
  it("(a) resumed run: result.done is the coverage, n_predictions the fresh predictions", () => {
    const p = runProgress(job({ result: { done: 8605, total: 62085 }, n_predictions: 369 }), 62085);
    expect(p).toEqual({ done: 8605, total: 62085, fresh: 369 });
  });

  it("(b) new run in progress: result.done leads, n_predictions trails", () => {
    const p = runProgress(job({ result: { done: 42, total: 1000 }, n_predictions: 40 }), 1000);
    expect(p).toEqual({ done: 42, total: 1000, fresh: 40 });
  });

  it("(c) no result yet: n_predictions is the coverage, total falls back to the lot", () => {
    const p = runProgress(job({ result: null, n_predictions: 42 }), 100);
    expect(p).toEqual({ done: 42, total: 100, fresh: 42 });
  });

  it("(d) result without done: n_predictions is the coverage, total falls back to the lot", () => {
    const p = runProgress(job({ result: {}, n_predictions: 7 }), 100);
    expect(p).toEqual({ done: 7, total: 100, fresh: 7 });
  });

  it("(e) result without total: the lot is the total", () => {
    const p = runProgress(job({ result: { done: 42 }, n_predictions: 40 }), 100);
    expect(p).toEqual({ done: 42, total: 100, fresh: 40 });
  });

  it("(f) zero progress: 0 everywhere, no crash", () => {
    const p = runProgress(job({ result: { done: 0, total: 100 }, n_predictions: 0 }), 100);
    expect(p).toEqual({ done: 0, total: 100, fresh: 0 });
  });
});