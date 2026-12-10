"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useTranslations } from "next-intl";
import {
  queryVolume,
  triggerImport,
  completeFulltext,
  listJobs,
  getProject,
  pauseImportJob,
  resumeImportJob,
  ImportJob,
  Project,
} from "@/lib/api";
import { withSearch } from "@/lib/search";
import { useSearchId } from "@/lib/useSearch";
import { useAuth } from "@/lib/auth";
import { isProjectLead } from "@/lib/role";
import { RequireAuth } from "@/components/RequireAuth";
import { DocumentUpload } from "@/components/DocumentUpload";
import { ReferencesImport } from "@/components/ReferencesImport";
import { CitationExpand } from "@/components/CitationExpand";
import { ConnectorUpload } from "@/components/ConnectorUpload";
import { QueryAssistant } from "@/components/QueryAssistant";
import { JobPauseResume } from "@/components/JobPauseResume";
import { sourceLabel, sourceName } from "@/lib/source";
import { useApiError } from "@/lib/errorMsg";
import { Button } from "@/components/ui/Button";
import { Field, Input } from "@/components/ui/Field";
import { Card, Badge, statusColor } from "@/components/ui/Card";
import { ErrorBanner, ProgressBar } from "@/components/ui/Feedback";
import { Modal } from "@/components/ui/Modal";

const num = (v: unknown): number => (typeof v === "number" ? v : 0);

/** Readable progress of a job: phase, percentage, counters. */
function JobProgress({
  job,
  onRetry,
  isLead,
  busy,
  onPause,
  onResume,
}: {
  job: ImportJob;
  onRetry?: (job: ImportJob) => void;
  isLead: boolean;
  busy: boolean;
  onPause: () => void;
  onResume: () => void;
}) {
  const t = useTranslations("import");
  const tj = useTranslations("jobs");
  const toError = useApiError();
  const projectId = useParams<{ id: string }>().id;
  const r = job.result ?? {};
  const active = job.status === "PENDING" || job.status === "RUNNING";
  const total = num(r.total);
  const done = num(r.done);

  let label = t("phasePending");
  let value: number | null = null;
  if (job.kind === "fulltext") {
    if (job.status === "RUNNING" && total > 0) {
      value = (done / total) * 100;
      label = t("phaseFulltext", { done, total, found: num(r.found) });
    }
  } else if (job.status === "RUNNING") {
    if (r.phase === "linking" && total > 0) {
      value = (done / total) * 100;
      label = t("phaseLinking", { done, total });
    } else if (r.phase === "importing" && total > 0) {
      value = (done / total) * 100;
      label = t("phaseImporting", { done, total });
    } else {
      label = t("phaseSearching");
    }
  }

  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-center justify-between gap-2">
        <code className="min-w-0 truncate text-xs text-muted">
          {job.kind === "fulltext" ? t("fulltextJob") : job.kind === "references" ? t("refsJob") : job.kind === "citations" ? t("citJob") : job.query}
        </code>
        <div className="flex items-center gap-2">
          <JobPauseResume
            status={job.status}
            isLead={isLead}
            busy={busy}
            onPause={onPause}
            onResume={onResume}
          />
          <Badge color={statusColor(job.status)}>{tj(`status_${job.status}`)}</Badge>
        </div>
      </div>
      {active && <ProgressBar value={value} label={label} />}
      {job.kind === "fulltext" && job.status === "COMPLETED" && (
        <p className="text-sm text-foreground">
          {t("fulltextDone", { found: num(r.found), total })}
          {typeof r.sources === "object" && r.sources !== null && (
            <span className="text-muted">
              {" "}
              ({Object.entries(r.sources as Record<string, number>).map(([k, n]) => `${k}: ${n}`).join(", ")})
            </span>
          )}
        </p>
      )}
      {job.kind !== "fulltext" && (job.status === "COMPLETED" || num(r.imported) > 0 || num(r.failed) > 0) && (
        <dl className="grid grid-cols-2 gap-2 text-center sm:grid-cols-4">
          {[
            ["imported", num(r.imported)],
            ["fulltext", num(r.fulltext)],
            ["failed", num(r.failed)],
            ["total", num(r.total_count)],
          ].map(([k, v]) => (
            <div key={k as string} className="rounded-lg bg-surface-muted p-2">
              <dt className="text-xs text-muted">{t(k as string)}</dt>
              <dd className="text-lg font-bold text-foreground">{(v as number).toLocaleString()}</dd>
            </div>
          ))}
        </dl>
      )}
      {job.kind === "citations" && job.status === "COMPLETED" && (
        <div className="flex flex-col gap-1 text-sm">
          <span className="text-muted">{t("citDone", { found: num(r.candidates), n: num(r.imported) })}</span>
          {typeof r.search_id === "string" && (
            <Link
              href={withSearch(`/projects/${projectId}/inference`, r.search_id)}
              className="font-medium text-primary hover:underline"
            >
              {t("citAnalyse", { n: num(r.imported) })} →
            </Link>
          )}
        </div>
      )}
      {job.kind === "references" && job.status === "COMPLETED" && (
        <div className="flex flex-col gap-1 text-xs text-muted">
          {typeof r.sources === "object" && r.sources !== null && (
            <span>
              {t("refsSources", {
                pubmed: num((r.sources as Record<string, unknown>).pubmed),
                crossref: num((r.sources as Record<string, unknown>).crossref),
                file: num((r.sources as Record<string, unknown>).file),
              })}
              {num(r.duplicates) > 0 && ` · ${t("refsDuplicates", { n: num(r.duplicates) })}`}
            </span>
          )}
          {Array.isArray(r.failed_items) && r.failed_items.length > 0 && (
            <details>
              <summary className="cursor-pointer text-danger">
                {t("refsFailed", { n: r.failed_items.length })}
              </summary>
              <ul className="mt-1 max-h-40 overflow-y-auto font-mono">
                {(r.failed_items as string[]).map((x, i) => (
                  <li key={i}>{x}</li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
      {job.status === "COMPLETED" && r.truncated === true && (
        <p className="text-sm text-warning">{t("truncated", { n: num(r.imported).toLocaleString() })}</p>
      )}
      {job.kind === "import" && job.status === "COMPLETED" && num(r.imported) > num(r.fulltext) && (
        <p className="text-xs text-muted">{t("fulltextHint")}</p>
      )}
      {job.kind === "import" && job.status === "COMPLETED" && num(r.duplicates_doi) > 0 && (
        <p className="text-xs text-muted">{t("refsDuplicates", { n: num(r.duplicates_doi) })}</p>
      )}
      {job.status === "FAILED" && job.error && (
        <p className="rounded-lg bg-danger/10 p-3 text-sm text-danger">{toError(job.error)}</p>
      )}
      {job.status === "FAILED" && onRetry && job.kind !== "references" && job.kind !== "citations" && job.kind !== "crate" && (
        <div className="flex flex-col items-start gap-1">
          <Button size="sm" onClick={() => onRetry(job)}>
            ↻ {t("retry")}
          </Button>
          <span className="text-xs text-muted">{t("retryHint")}</span>
        </div>
      )}
    </div>
  );
}

function ImportContent() {
  const t = useTranslations("import");
  const tc = useTranslations("common");
  const toError = useApiError();
  const params = useParams<{ id: string }>();
  const projectId = params.id;
  const searchId = useSearchId(projectId);
  const { user } = useAuth();

  const [project, setProject] = useState<Project | null>(null);
  const [jobs, setJobs] = useState<ImportJob[] | null>(null);
  const [mode, setMode] = useState<"pubmed" | "refs" | "cites" | "docs" | "srcs">("pubmed");
  const [source, setSource] = useState<"pubmed" | "europepmc" | "openalex" | "hal">("pubmed");
  const [query, setQuery] = useState("");
  const [volume, setVolume] = useState<number | null>(null);
  const [cap, setCap] = useState(Infinity); // import cap of the instance (unlimited: beyond 1e9)
  const [checking, setChecking] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [jobBusy, setJobBusy] = useState(false); // pause/resume of a job card
  const [watching, setWatching] = useState(false); // active tracking (import launched or running)
  // spec clarte-3 R8: a >1000-result import confirms through the Modal (was window.confirm).
  const [bigOpen, setBigOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [jobsBefore, setJobsBefore] = useState(0);

  const load = useCallback(() => {
    return Promise.all([getProject(projectId), listJobs(projectId)])
      .then(([p, js]) => {
        setProject(p);
        setJobs(js);
        // the layout (tabs) does not reload in place: we give it the updated state
        window.dispatchEvent(new CustomEvent("diggy:project", { detail: p }));
        return js;
      })
      .catch((e) => {
        setError(toError(e));
        return null;
      });
  }, [projectId, toError]);

  useEffect(() => {
    load();
  }, [load]);

  const activeJob = jobs?.find((j) => j.status === "PENDING" || j.status === "RUNNING") ?? null;
  const polling = watching;

  // Resumes tracking if an import is already running (page reloaded / revisited).
  if (activeJob && !watching) setWatching(true);

  // Tracking: self-rescheduling loop, independent of React state. It stops only
  // when no import is active AND the launched job has appeared (or after 30 s).
  useEffect(() => {
    if (!watching) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const started = Date.now();
    const tick = async () => {
      const js = await load();
      if (stopped) return;
      const active = js?.some((j) => j.status === "PENDING" || j.status === "RUNNING") ?? true;
      const appeared = (js?.length ?? 0) > jobsBefore;
      if (!active && (appeared || Date.now() - started > 30000)) {
        setWatching(false);
        return;
      }
      timer = setTimeout(tick, 2000);
    };
    timer = setTimeout(tick, 1000);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [watching, load, jobsBefore]);

  const locked = project?.status === "PROCESSING";
  const hasCorpus = (project?.article_count ?? 0) > 0;
  const isLead = isProjectLead(project, user);

  async function handleCheckVolume(e: React.FormEvent) {
    e.preventDefault();
    setChecking(true);
    setError(null);
    try {
      const r = await queryVolume(projectId, query, source);
      setVolume(r.count);
      setCap(r.max >= 1e9 ? Infinity : r.max);
    } catch (err) {
      const raw = err instanceof Error ? err.message : "error";
      const name = sourceName(raw.replace(/_unavailable$/, ""));
      setError(name ? t("srcDown", { src: name }) : toError(err));
    } finally {
      setChecking(false);
    }
  }

  async function handleFulltext() {
    setError(null);
    try {
      setJobsBefore(jobs?.length ?? 0);
      await completeFulltext(projectId);
      setWatching(true);
    } catch (err) {
      setError(toError(err));
    }
  }

  /** Restarts a failed job (same request + source: the already-imported articles
   *  are ignored). */
  async function handleRetry(failed: ImportJob) {
    if (failed.kind === "fulltext") return handleFulltext();
    if (failed.kind === "references" || failed.kind === "citations" || failed.kind === "crate") return;
    setError(null);
    try {
      setJobsBefore(jobs?.length ?? 0);
      await triggerImport(projectId, failed.query ?? "", failed.source ?? "pubmed");
      setWatching(true);
    } catch (err) {
      setError(toError(err));
    }
  }

  function handleImport() {
    if (volume !== null && volume > 1000) {
      setBigOpen(true);
      return;
    }
    void doImport();
  }
  async function doImport() {
    setBigOpen(false);
    setSubmitting(true);
    setError(null);
    try {
      setJobsBefore(jobs?.length ?? 0);
      await triggerImport(projectId, query, source);
      setWatching(true);
    } catch (err) {
      setError(toError(err));
    } finally {
      setSubmitting(false);
    }
  }

  /** Pause / resume d'un job d'import (spec 2026-12-08-pause-reprise-jobs) : lead
   *  uniquement ; le progrès est conservé, le resume rejoue les mêmes paramètres. */
  async function handlePauseJob(job: ImportJob) {
    setJobBusy(true);
    setError(null);
    try {
      await pauseImportJob(projectId, job.id);
      await load();
    } catch (err) {
      setError(toError(err));
    } finally {
      setJobBusy(false);
    }
  }

  async function handleResumeJob(job: ImportJob) {
    setJobBusy(true);
    setError(null);
    try {
      await resumeImportJob(projectId, job.id);
      await load();
    } catch (err) {
      setError(toError(err));
    } finally {
      setJobBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h1 className="text-xl font-bold text-foreground">{t("title")}</h1>
        <p className="mt-1 text-sm text-muted">{t("intro")}</p>
        <p className="mt-1 text-sm text-muted">{t("backgroundNote")}</p>
      </div>

      {error && <ErrorBanner message={error} />}

      {/* 1. Add articles — the primary action comes first (spec wording-clarte */}
      {/* 1. Query */}
      <Card title={hasCorpus ? t("queryTitleMore") : t("queryTitle")}>
        {locked ? (
          <p className="text-sm text-muted">{t("lockedProcessing")}</p>
        ) : (
          <>
            {/* spec v4: the 4 import modes (the Documents mode hosts the .txt/.pdf drag&drop) */}
            <div className="mb-4 inline-flex flex-wrap gap-1 rounded-lg border border-border p-1 text-sm">
              {(
                [
                  ["pubmed", "modeQuery"],
                  ["refs", "modeRefs"],
                  ["cites", "modeCites"],
                  ["docs", "modeDocs"],
                  ["srcs", "modeSources"],
                ] as const
              ).map(([m, labelKey]) => (
                <button
                  key={m}
                  type="button"
                  aria-pressed={mode === m}
                  onClick={() => setMode(m)}
                  className={`rounded-md px-3 py-1 ${
                    mode === m ? "bg-primary text-primary-foreground" : "text-muted hover:text-foreground"
                  }`}
                >
                  {t(labelKey)}
                </button>
              ))}
            </div>
            {mode === "docs" ? (
              isLead ? (
                <DocumentUpload projectId={projectId} onSettled={() => void load()} />
              ) : (
                <p className="text-sm text-muted">{t("docsLeadOnly")}</p>
              )
            ) : mode === "cites" ? (
              <CitationExpand
                projectId={projectId}
                onStarted={() => {
                  setJobsBefore(jobs?.length ?? 0);
                  setWatching(true);
                }}
              />
            ) : mode === "refs" ? (
              <ReferencesImport
                projectId={projectId}
                onStarted={() => {
                  setJobsBefore(jobs?.length ?? 0);
                  setWatching(true);
                }}
              />
            ) : mode === "srcs" ? (
              <ConnectorUpload
                projectId={projectId}
                isLead={isLead}
                onStarted={() => {
                  setJobsBefore(jobs?.length ?? 0);
                  setWatching(true);
                }}
              />
            ) : (
            <div className="flex flex-col gap-4">
            <details className="rounded-lg bg-surface shadow-sm p-3">
              <summary className="cursor-pointer text-sm font-medium text-foreground">{t("qaTitle")}</summary>
              <div className="mt-3">
                <QueryAssistant
                  key={source}
                  projectId={projectId}
                  source={source}
                  onUse={(q) => {
                    setQuery(q);
                    setVolume(null);
                  }}
                />
              </div>
            </details>
          <form onSubmit={handleCheckVolume} className="flex flex-col gap-4">
            {hasCorpus && <p className="text-sm text-muted">{t("addHint", { n: project?.article_count ?? 0 })}</p>}
            <fieldset className="flex flex-wrap gap-x-4 gap-y-1 text-sm">
              <legend className="mb-1 font-medium text-foreground">{t("sourceLabel")}</legend>
              {(["pubmed", "europepmc", "openalex", "hal"] as const).map((s) => (
                <label key={s} className="flex items-center gap-1.5">
                  <input
                    type="radio"
                    name="import-source"
                    value={s}
                    checked={source === s}
                    onChange={() => {
                      setSource(s);
                      setVolume(null);
                    }}
                  />
                  {sourceLabel(s, null, "")}
                </label>
              ))}
            </fieldset>
            <Field label={t("queryLabel")} hint={source === "pubmed" ? t("queryHint") : t("queryHintGeneric")}>
              <Input
                value={query}
                onChange={(e) => {
                  setQuery(e.target.value);
                  setVolume(null);
                }}
                required
                placeholder='"mouse" AND "behavior"'
              />
            </Field>
            {volume !== null && (
              <p className="rounded-lg bg-surface-muted p-3 text-sm text-foreground">
                {t("volumeResult")} : <strong>{volume.toLocaleString()}</strong>
                {volume > cap && <span className="text-warning"> — {t("capNote", { max: cap.toLocaleString() })}</span>}
              </p>
            )}
            <div className="flex flex-wrap gap-2">
              <Button type="submit" variant="secondary" loading={checking} disabled={!query.trim()}>
                {t("checkVolume")}
              </Button>
              <Button
                type="button"
                onClick={handleImport}
                loading={submitting}
                disabled={!query.trim() || volume === null || volume === 0 || polling}
              >
                {hasCorpus ? t("importMore") : t("import")}
              </Button>
            </div>
            {!query.trim() ? (
              <p className="text-xs text-muted">{t("queryRequired")}</p>
            ) : volume === null ? (
              <p className="text-xs text-muted">{t("checkFirst")}</p>
            ) : null}
          </form>
            </div>
            )}
          </>
        )}
      </Card>


      {/* Full text: supplement via open sources (Europe PMC, Unpaywall, preprints) */}
      {project && (project.status === "FROZEN" || project.status === "COMPLETED") && (
        <Card title={t("fulltextTitle")}>
          <p className="text-sm text-foreground">
            {t("fulltextCount", { n: project.fulltext_count ?? 0, total: project.article_count ?? 0 })}
          </p>
          <p className="mt-1 text-xs text-muted">{t("fulltextExplain")}</p>
          <Button
            className="mt-3"
            variant="secondary"
            onClick={handleFulltext}
            disabled={polling || !!activeJob || (project.fulltext_count ?? 0) >= (project.article_count ?? 0)}
          >
            {t("fulltextButton")}
          </Button>
        </Card>
      )}


      {/* History (spec wording-clarte 2026-12-02): one single section for the
          imports — the live status of the latest job AND the past ones. No
          duplicated progress blocks. */}
      {jobs && jobs.length > 0 && (
        <Card title={t("historyTitle")}>
          {watching && !activeJob && jobs?.length === jobsBefore && (
            <ProgressBar value={null} label={t("phasePending")} />
          )}
          <ul className="divide-y divide-border">
            {[...jobs].reverse().map((j, i) => (
              <li key={j.id} className="py-3">
                <JobProgress
                  job={j}
                  onRetry={i === 0 && !activeJob && !watching ? handleRetry : undefined}
                  isLead={isLead}
                  busy={jobBusy}
                  onPause={() => void handlePauseJob(j)}
                  onResume={() => void handleResumeJob(j)}
                />
                {i === 0 && j.status === "COMPLETED" && !polling && (
                  <Link
                    href={withSearch(`/projects/${projectId}/articles`, searchId)}
                    className="mt-3 inline-block text-sm font-medium text-primary hover:underline"
                  >
                    {t("viewArticles")} →
                  </Link>
                )}
              </li>
            ))}
          </ul>
        </Card>
      )}

      {bigOpen && (
        <Modal title={t("import")} onClose={() => setBigOpen(false)}>
          <div className="flex flex-col gap-4">
            <p className="text-sm text-muted">
              {t("confirmBig", { n: (volume ?? 0).toLocaleString() })}
            </p>
            <div className="flex justify-end gap-2">
              <Button variant="secondary" size="sm" onClick={() => setBigOpen(false)}>
                {tc("cancel")}
              </Button>
              <Button variant="danger" size="sm" loading={submitting} onClick={() => void doImport()}>
                {hasCorpus ? t("importMore") : t("import")}
              </Button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}

export default function ImportPage() {
  return (
    <RequireAuth>
      <ImportContent />
    </RequireAuth>
  );
}
