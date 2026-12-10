"use client";

import { Fragment, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { createPrompt, getBenchmark, getBenchmarkVotes, BenchmarkResult, BenchmarkRun, SearchInfo, BenchmarkVotes } from "@/lib/api";
import { pct, primaryParts, rankResults, resultKey, savedPromptVersion } from "@/lib/benchmark";
import { withSearch } from "@/lib/search";
import { BenchmarkDisagreements } from "@/components/BenchmarkDisagreements";
import { HScroll } from "@/components/HScroll";
import { JobPauseResume } from "@/components/JobPauseResume";
import { ValidationView } from "@/components/ValidationView";
import { Button } from "@/components/ui/Button";
import { Badge, Card, statusColor } from "@/components/ui/Card";
import { ErrorBanner, ProgressBar, Skeleton } from "@/components/ui/Feedback";

const th = "px-2 py-1 text-right font-normal";
const td = "px-2 py-1.5 text-right tabular-nums";

/** Card of a benchmark: header, progress, then (on expansion) ranking, details and disagreements. */
export function BenchmarkRunCard({
  projectId,
  run,
  search,
  analysisSearchId,
  onStop,
  onDelete,
  onRerun,
  onRetryErrors,
  isLead = false,
  onPause,
  onResume,
  pauseBusy = false,
  defaultOpen = false,
}: {
  projectId: string;
  run: BenchmarkRun;
  search?: SearchInfo;
  /** Search to analyze next (the current search, not necessarily the benchmark's sub-batch). */
  analysisSearchId?: string;
  onStop: (runId: string) => void;
  /** Finished runs (spec 2026-11-03 pointers): delete / relaunch. */
  onDelete?: (runId: string) => void;
  onRerun?: (runId: string) => void;
  /** Re-run only the failed predictions of a completed run (provider errors, rate limit). */
  onRetryErrors?: (runId: string) => void;
  /** Pause / resume (spec 2026-12-08-pause-reprise-jobs): lead only. */
  isLead?: boolean;
  onPause?: (runId: string) => void;
  onResume?: (runId: string) => void;
  pauseBusy?: boolean;
  /** Opened by default (deep-link from the analyses list). */
  defaultOpen?: boolean;
}) {
  const t = useTranslations("benchmarks");
  const tj = useTranslations("jobs");
  const locale = useLocale();
  const router = useRouter();
  // PAUSED counts as active: stop stays available (cancelling a paused run is
  // allowed, spec 2026-12-08-pause-reprise-jobs R8) and results wait for the end.
  const active =
    run.status === "PENDING" || run.status === "RUNNING" || run.status === "PAUSED";
  const fields = search?.fields ?? [];

  const [open, setOpen] = useState(defaultOpen);
  const [results, setResults] = useState<BenchmarkResult[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [detail, setDetail] = useState<string | null>(null); // key of the expanded row
  const [busy, setBusy] = useState<string | null>(null);
  const [copied, setCopied] = useState<string | null>(null); // variant name of the last copied prompt
  const [copyError, setCopyError] = useState(false);
  const [votes, setVotes] = useState<BenchmarkVotes | null>(null);
  const saved = useRef<Record<string, string>>({}); // prompts already saved (avoids duplicates)
  const loaded = useRef(false); // results already fetched (avoids re-fetching on open/close)

  // The results are read once at the end of the run (top-1 preview on the collapsed
  // card), or on expansion; re-read when the status changes. While the run is in
  // progress, the read only happens on expansion (partial results = finished variants).
  useEffect(() => {
    if (active) loaded.current = false; // re-read when the run ends
    if (!open && active) return; // nothing to show yet while running
    if (loaded.current) return; // already loaded: no re-fetch (avoids the flash on open)
    let stale = false;
    setResults(null);
    setError(null);
    getBenchmark(projectId, run.id)
      .then((r) => {
        if (stale) return;
        loaded.current = true;
        setResults(r.results ?? []);
      })
      .catch((e) => {
        if (stale) return;
        loaded.current = false; // a failed read may be retried on the next expansion
        setError(e instanceof Error ? e.message : "error");
      });
    return () => {
      stale = true;
    };
  }, [open, active, projectId, run.id, run.status]);

  // Fetch votes for the ranking table (only when the run is finished).
  useEffect(() => {
    if (active) return;
    getBenchmarkVotes(projectId, run.id)
      .then(setVotes)
      .catch(() => {});
  }, [projectId, run.id, run.status, active]);

  const ranked = results ? rankResults(results) : [];
  const crit = primaryParts(ranked.find((r) => r.details?.primary)?.details?.primary, fields);
  const withAgreement = ranked.some((r) => r.details?.agreement != null);
  const withErrors = ranked.some((r) => (r.details?.errors ?? 0) > 0);
  // Score columns (recall/precision/F1/accuracy) only make sense against a gold
  // reference — without one they are empty, so the table hides them.
  const hasGold = ranked.some((r) => r.details?.scored);
  const hasErrors = (run.errors_total ?? 0) > 0;
  const metricLabel = crit ? t(`metric_${crit.metric}`) : withAgreement ? t("agreement") : t("time");

  /** ID of the prompt to use for analyzing: the saved prompt, or the free variant saved on the fly. */
  async function promptFor(r: BenchmarkResult): Promise<string | undefined> {
    const v = run.variants?.find((x) => x.name === r.variant);
    if (!v) return run.prompt_template_id ?? undefined;
    if (v.prompt_template_id) return v.prompt_template_id;
    if (!v.system_prompt) return run.prompt_template_id ?? undefined;
    const key = `${run.id}:${v.name}`;
    if (!saved.current[key]) {
      const p = await createPrompt(projectId, {
        version_number: savedPromptVersion(run.id, v.name),
        title: v.name,
        system_prompt: v.system_prompt,
        ...(v.user_prompt_schema ? { user_prompt_schema: v.user_prompt_schema } : {}),
      });
      saved.current[key] = p.id;
    }
    return saved.current[key];
  }

  async function openAnalysis(r: BenchmarkResult) {
    setBusy(resultKey(r));
    setError(null);
    try {
      const prompt = await promptFor(r);
      const q = new URLSearchParams({ model: r.model_name, new: "1" });
      if (prompt) q.set("prompt", prompt);
      router.push(withSearch(`/projects/${projectId}/inference?${q.toString()}`, analysisSearchId));
    } catch (e) {
      setError(e instanceof Error ? e.message : "error");
      setBusy(null);
    }
  }

  const copy = (name: string, text: string) => {
    navigator.clipboard
      ?.writeText(text)
      .then(() => {
        setCopyError(false);
        setCopied(name);
        setTimeout(() => setCopied((c) => (c === name ? null : c)), 1500);
      })
      .catch(() => setCopyError(true));
  };

  return (
    <Card>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 text-sm">
          <p className="font-medium text-foreground">
            {search?.name ?? t("initialSearch")}
            {search && (
              <span className="ml-2 font-normal text-muted">
                {search.lot_size} {t("articlesUnit")}
              </span>
            )}
          </p>
          <p className="font-mono text-xs text-muted">{run.models_tested?.join(", ") ?? "—"}</p>
          <p className="mt-0.5 flex flex-wrap items-center gap-1.5 text-xs text-muted">
            <span>{t("variantCount", { n: Math.max(1, run.variants?.length ?? 0) })}</span>
            {run.options?.use_gold && <Badge color="blue">{t("badgeGold")}</Badge>}
            {!!run.options?.gold_examples && <Badge color="gray">{t("badgeExamples", { n: run.options.gold_examples })}</Badge>}
            {run.created_at && <span>{new Date(run.created_at).toLocaleString(locale)}</span>}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {active ? (
            <>
              <Button size="sm" variant="danger" onClick={() => onStop(run.id)}>
                ■ {t("stop")}
              </Button>
              {isLead && onPause && onResume && (
                <JobPauseResume
                  status={run.status}
                  isLead
                  busy={pauseBusy}
                  onPause={() => onPause(run.id)}
                  onResume={() => onResume(run.id)}
                />
              )}
            </>
          ) : (
            <>
              {onRetryErrors && hasErrors && (
                <Button size="sm" variant="secondary" onClick={() => onRetryErrors(run.id)}>
                  {t("retryErrors")}
                </Button>
              )}
              {onRerun && (
                <Button size="sm" onClick={() => onRerun(run.id)}>
                  {t("rerun")}
                </Button>
              )}
              {onDelete && (
                <Button size="sm" variant="danger" onClick={() => onDelete(run.id)}>
                  {t("delete")}
                </Button>
              )}
            </>
          )}
          <Badge color={statusColor(run.status)}>{tj(`status_${run.status}`)}</Badge>
        </div>
      </div>

      {active && (
        <div className="mt-3">
          <ProgressBar
            value={run.progress && run.progress.total ? (run.progress.done / run.progress.total) * 100 : null}
            label={
              run.progress
                ? t("progress", {
                    done: run.progress.done,
                    total: run.progress.total,
                    model: [run.progress.model, run.progress.variant].filter(Boolean).join(" · "),
                  })
                : t("starting")
            }
          />
        </div>
      )}

      <div className="mt-3">
        <Button type="button" variant="secondary" size="sm" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
          {open ? "▾" : "▸"} {active ? t("liveResults") : t("results")}
        </Button>
        {!open && !active && ranked.length > 0 && (
          <p className="mt-2 text-xs text-muted">
            {t("topOne", { model: ranked[0].model_name, metric: metricLabel })}
          </p>
        )}
      </div>

      {open && (
        <div className="mt-3 flex flex-col gap-5">
          {active && <p className="text-xs text-muted">{t("partialHint")}</p>}
          {error && <ErrorBanner message={error} />}
          {!results && !error && <Skeleton rows={3} height="h-8" />}
          {results && results.length === 0 && !active && <p className="text-sm text-muted">{t("noResults")}</p>}

          {ranked.length > 0 && (
            <div className="flex flex-col gap-2">
              <h4 className="text-sm font-semibold text-foreground">{t("ranking")}</h4>
              <p className="text-xs text-muted">
                {crit
                  ? t("rankedOn", { item: crit.item ?? t("relevanceLabel"), metric: t(`metric_${crit.metric}`) })
                  : withAgreement
                    ? t("rankedOnAgreement")
                    : t("rankedOnTime")}
              </p>
              <HScroll>
                <table className="w-full min-w-[40rem] text-sm">
                  <thead>
                    <tr className="border-b border-border text-xs text-muted">
                      <th scope="col" className="px-2 py-1 text-left font-normal">#</th>
                      <th scope="col" className="px-2 py-1 text-left font-normal">{t("model")}</th>
                      <th scope="col" className="px-2 py-1 text-left font-normal">{t("variant")}</th>
                      {hasGold && <th scope="col" className={th}>{t("primary")}</th>}
                      {hasGold && <th scope="col" className={th}>{t("recall")}</th>}
                      {hasGold && <th scope="col" className={th}>{t("precision")}</th>}
                      {hasGold && <th scope="col" className={th}>{t("f1")}</th>}
                      {hasGold && <th scope="col" className={th}>{t("accuracy")}</th>}
                      {withAgreement && <th scope="col" className={th}>{t("agreement")}</th>}
                      {votes && votes.total > 0 && <th scope="col" className={th}>{t("votes")}</th>}
                      <th scope="col" className={th}>{t("time")}</th>
                      <th scope="col" className={th}>{t("nScored")}</th>
                      {withErrors && <th scope="col" className={th}>{t("errors")}</th>}
                      <th scope="col" className="px-2 py-1" />
                    </tr>
                  </thead>
                  <tbody>
                    {ranked.map((r, i) => {
                      const key = resultKey(r);
                      const scored = r.details?.scored;
                      return (
                        <Fragment key={key}>
                          <tr className="border-b border-border/50">
                            <td className="px-2 py-1.5 text-left text-muted">{i + 1}</td>
                            <td className="px-2 py-1.5 text-left font-medium text-foreground">
                              {r.model_name}
                            </td>
                            <td className="px-2 py-1.5 text-left">{r.variant ?? t("singlePrompt")}</td>
                            {hasGold && (
                              <td className={`${td} font-semibold text-foreground`}>{pct(r.details?.primary?.value)}</td>
                            )}
                            {hasGold && <td className={td}>{pct(r.recall_score)}</td>}
                            {hasGold && <td className={td}>{pct(r.precision_score)}</td>}
                            {hasGold && <td className={td}>{pct(r.f1_score)}</td>}
                            {hasGold && <td className={td}>{pct(r.accuracy)}</td>}
                            {withAgreement && <td className={td}>{pct(r.details?.agreement)}</td>}
                            {votes && votes.total > 0 && (
                              <td className={`${td} font-medium text-foreground`}>
                                {votes.by_variant[`${r.model_name}|${r.variant ?? ""}`] ?? 0}
                              </td>
                            )}
                            <td className={td}>{r.execution_time_seconds != null ? `${r.execution_time_seconds.toFixed(1)} s` : "—"}</td>
                            <td className={td}>{r.n_scored ?? "—"}</td>
                            {withErrors && (
                              <td className={`${td} ${(r.details?.errors ?? 0) > 0 ? "font-semibold text-danger" : ""}`}>
                                {r.details?.errors ?? 0}
                              </td>
                            )}
                            <td className="whitespace-nowrap px-2 py-1.5 text-right">
                              {scored && (
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="sm"
                                  aria-expanded={detail === key}
                                  onClick={() => setDetail(detail === key ? null : key)}
                                >
                                  {t("details")}
                                </Button>
                              )}
                              <Button type="button" size="sm" loading={busy === key} onClick={() => void openAnalysis(r)}>
                                {t("useForAnalysis")}
                              </Button>
                            </td>
                          </tr>
                          {detail === key && scored && (
                            <tr>
                              <td colSpan={6 + (hasGold ? 5 : 0) + (withAgreement ? 1 : 0) + (withErrors ? 1 : 0)} className="bg-surface-muted/40 p-3">
                                <ValidationView scored={scored} primary={r.details?.primary} fields={fields} />
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      );
                    })}
                  </tbody>
                </table>
              </HScroll>
              <p className="text-xs text-muted">{t("metricsLegend")}</p>
              {!ranked.some((r) => r.details?.scored) && <p className="text-xs text-muted">{t("noGoldScores")}</p>}
              <p className="text-xs text-muted">{t("useForAnalysisHint")}</p>
            </div>
          )}

          {!!run.variants?.length && (
            <details className="rounded-lg bg-surface-muted p-3">
              <summary className="cursor-pointer text-sm font-semibold text-foreground">{t("promptsCompared")}</summary>
              {copyError && <p className="mt-2 text-xs text-danger">{t("copyFailed")}</p>}
              <div className="mt-3 flex flex-col gap-3">
                {run.variants.map((v) => (
                  <div key={v.name}>
                    <div className="flex items-center justify-between gap-2">
                      <p className="text-sm font-medium text-foreground">{v.name}</p>
                      {v.system_prompt && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          onClick={() => copy(v.name, v.system_prompt ?? "")}
                        >
                          {copied === v.name ? t("copied") : t("copyPrompt")}
                        </Button>
                      )}
                    </div>
                    <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap rounded bg-surface-muted p-2 text-xs text-foreground">
                      {v.system_prompt ?? t("savedPrompt")}
                    </pre>
                  </div>
                ))}
              </div>
            </details>
          )}

          {(active || (results && results.length > 0)) && (
            <BenchmarkDisagreements
              projectId={projectId}
              runId={run.id}
              searchId={run.search_id}
              fields={fields}
              live={active}
            />
          )}
        </div>
      )}
    </Card>
  );
}
