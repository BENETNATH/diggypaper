"use client";

import { Fragment, useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useParams, useSearchParams } from "next/navigation";
import { useTranslations } from "next-intl";
import {
  getProject,
  listBenchmarks,
  listModelsFull,
  cancelBenchmark,
  deleteBenchmark,
  restoreBenchmark,
  errorKey,
  pauseBenchmark,
  resumeBenchmark,
  rerunBenchmark,
  retryBenchmarkErrors,
  BenchmarkRun,
  ModelInfo,
  Project,
} from "@/lib/api";
import { currentSearch } from "@/lib/search";
import { useSearchId, useSearches } from "@/lib/useSearch";
import { useApiError } from "@/lib/errorMsg";
import { useAuth } from "@/lib/auth";
import { isProjectLead } from "@/lib/role";
import { BenchmarkForm } from "@/components/BenchmarkForm";
import { BenchmarkRunCard } from "@/components/BenchmarkRunCard";
import { ComparisonPanel } from "@/components/ComparisonPanel";
import { AgreementPanel } from "@/components/AgreementPanel";
import { RequireAuth } from "@/components/RequireAuth";
import { Button } from "@/components/ui/Button";
import { Skeleton, ErrorBanner, EmptyState } from "@/components/ui/Feedback";
import { UndoRow } from "@/components/UndoRow";
import { notifyTrashChanged } from "@/lib/trashEvents";
import { Modal } from "@/components/ui/Modal";

function BenchmarksContent() {
  const t = useTranslations("benchmarks");
  const tp = useTranslations("project");
  const tc = useTranslations("common");
  const tt = useTranslations("trash");
  const toError = useApiError();
  const { user } = useAuth();
  const projectId = useParams<{ id: string }>().id;
  const searchId = useSearchId(projectId);
  const { searches, current } = useSearches(projectId, searchId);
  const runParam = useSearchParams().get("run"); // deep-link from the analyses list

  const [runs, setRuns] = useState<BenchmarkRun[] | null>(null);
  // spec clarte-2 R3: the corpus size gates the page-level empty state
  const [project, setProject] = useState<Project | null>(null);
  const [models, setModels] = useState<ModelInfo[]>([]);
  // spec 2026-12-04: active models on the server (S1 warning in the form).
  const [modelsTotal, setModelsTotal] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [showForm, setShowForm] = useState(false);
  // Concordance scope (spec 2026-11-08): one search selector for both panels.
  const [concChoice, setConcChoice] = useState<string | null>(null);

  const hasActive = (runs ?? []).some((r) => r.status === "PENDING" || r.status === "RUNNING");
  const isLead = isProjectLead(project, user);
  const [pauseBusy, setPauseBusy] = useState(false);

  const load = useCallback(() => {
    return listBenchmarks(projectId)
      .then((runs) => {
        setRuns(runs);
        setError(null);
      })
      .catch((e) => setError(toError(e)));
  }, [projectId, toError]);

  useEffect(() => {
    load();
    listModelsFull(projectId)
      .then((r) => {
        setModels(r.items);
        setModelsTotal(r.total);
      })
      .catch(() => {});
    getProject(projectId).then(setProject).catch(() => {});
  }, [load, projectId]);

  // Polling only while a run is active (no useless loop).
  useEffect(() => {
    if (!hasActive) return;
    const id = setInterval(() => {
      void load();
    }, 5000);
    return () => clearInterval(id);
  }, [hasActive, load]);

  // spec 2026-12-20-corbeille §5 : l'ARRÊT confirme encore par la Modal (il stoppe
  // un travail en cours) ; la SUPPRESSION d'un run terminé est directe (soft
  // delete) + ligne d'undo animée — le Modal de confirmation est retiré.
  const [stopTarget, setStopTarget] = useState<string | null>(null);
  const [stopBusy, setStopBusy] = useState(false);
  const [undo, setUndo] = useState<{ id: string; index: number; detail?: string } | null>(null);
  const [delBusy, setDelBusy] = useState(false);
  async function handleStop(runId: string) {
    setStopTarget(runId);
  }
  /** Pause / resume d'un benchmark (spec 2026-12-08-pause-reprise-jobs) : lead
   *  uniquement ; les prédictions déjà calculées sont sautées à la reprise. */
  async function handlePauseRun(runId: string) {
    setPauseBusy(true);
    setError(null);
    try {
      await pauseBenchmark(projectId, runId);
      await load();
    } catch (err) {
      setError(toError(err));
    } finally {
      setPauseBusy(false);
    }
  }
  async function handleResumeRun(runId: string) {
    setPauseBusy(true);
    setError(null);
    try {
      await resumeBenchmark(projectId, runId);
      await load();
    } catch (err) {
      setError(toError(err));
    } finally {
      setPauseBusy(false);
    }
  }
  async function handleDelete(runId: string) {
    if (delBusy) return;
    const orderedRuns = [...(runs ?? [])].reverse(); // newest first, comme la liste
    const index = orderedRuns.findIndex((r) => r.id === runId);
    if (index < 0) return;
    const run = orderedRuns[index];
    setDelBusy(true);
    setError(null);
    try {
      await deleteBenchmark(projectId, runId);
      setUndo({
        id: runId,
        index,
        detail: run.created_at ? new Date(run.created_at).toLocaleString() : undefined,
      });
      // le badge du menu corbeille de la navbar se resynchronise (spec §9)
      notifyTrashChanged({ type: "benchmarks", source: "page" });
      await load();
    } catch (err) {
      setError(toError(err));
    } finally {
      setDelBusy(false);
    }
  }

  async function undoDelete() {
    if (!undo) return;
    setDelBusy(true);
    setError(null);
    try {
      await restoreBenchmark(projectId, undo.id);
      setUndo(null);
      notifyTrashChanged({ type: "benchmarks", source: "page" });
      await load();
    } catch (err) {
      const detail = err instanceof Error ? err.message : "";
      setError(errorKey(detail) ? toError(err) : tt("restoreFailed"));
    } finally {
      setDelBusy(false);
    }
  }

  async function confirmStop() {
    if (!stopTarget) return;
    setStopBusy(true);
    setError(null);
    try {
      await cancelBenchmark(projectId, stopTarget);
      setStopTarget(null);
      await load();
    } catch (err) {
      setError(toError(err));
    } finally {
      setStopBusy(false);
    }
  }

  async function handleRerun(runId: string) {
    setError(null);
    try {
      await rerunBenchmark(projectId, runId);
      await load();
    } catch (err) {
      setError(toError(err));
    }
  }

  async function handleRetryErrors(runId: string) {
    setError(null);
    try {
      await retryBenchmarkErrors(projectId, runId);
      // Optimistic update: mark the run as PENDING so the polling kicks in
      // (the celery task changes the status in the DB a moment later).
      setRuns((prev) =>
        prev
          ? prev.map((r) => (r.id === runId ? { ...r, status: "PENDING" } : r))
          : prev
      );
      await load();
    } catch (err) {
      setError(toError(err));
    }
  }

  if (error && !runs) return <ErrorBanner message={error} onRetry={() => void load()} />;
  if (!runs || !searches) return <Skeleton rows={3} />;
  // spec clarte-2 R3: no corpus → no benchmark can run; the empty state replaces the tool
  if (project?.article_count === 0) {
    return (
      <EmptyState
        title={tp("noCorpus")}
        action={
          isProjectLead(project, user) ? (
            <Link href={`/projects/${projectId}/import`}>
              <Button size="sm">{tp("importCta")}</Button>
            </Link>
          ) : undefined
        }
      />
    );
  }

  // Concordance is posed to a standard search (its analyses); the current one
  // wins by default, then the first standard. A stored choice that no longer
  // exists in the list (search deleted in the meantime) falls back instead of
  // leaving the panels pointed at a dead id.
  const standard = searches.filter((s) => s.kind === "standard");
  const concSearchId =
    concChoice && standard.some((s) => s.id === concChoice)
      ? concChoice
      : current && standard.some((s) => s.id === current.id)
        ? current.id
        : (standard[0]?.id ?? null);

  // Newest first.
  const ordered = [...runs].reverse();

  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-foreground">{t("title")}</h1>
          <p className="mt-1 text-sm text-muted">{t("intro")}</p>
        </div>
        <Button onClick={() => setShowForm((v) => !v)} disabled={hasActive}>
          {t("new")}
        </Button>
      </div>
      {hasActive && <p className="text-xs text-muted">{t("oneAtATime")}</p>}

      {error && <ErrorBanner message={error} />}

      {showForm && searches.length > 0 && (
        <BenchmarkForm
          projectId={projectId}
          searches={searches}
          models={models}
          modelsTotal={modelsTotal}
          defaultSearchId={currentSearch(searches, searchId)?.id}
          onLaunched={() => {
            setShowForm(false);
            void load();
          }}
          onCancel={() => setShowForm(false)}
        />
      )}

      {ordered.length === 0 && !undo ? (
        <EmptyState title={t("empty")} hint={t("emptyHint")} />
      ) : (
        <div className="flex flex-col gap-3">
          {ordered.map((run, i) => (
            <Fragment key={run.id}>
              {undo && undo.index === i && (
                <UndoRow
                  title={t("deleted")}
                  detail={undo.detail}
                  busy={delBusy}
                  onUndo={() => void undoDelete()}
                  undoLabel={tc("undo")}
                />
              )}
              <BenchmarkRunCard
                projectId={projectId}
                run={run}
                search={currentSearch(searches, run.search_id ?? undefined)}
                analysisSearchId={searchId}
                onStop={(id) => void handleStop(id)}
                onDelete={(id) => void handleDelete(id)}
                onRerun={(id) => void handleRerun(id)}
                onRetryErrors={(id) => void handleRetryErrors(id)}
                isLead={isLead}
                onPause={(id) => void handlePauseRun(id)}
                onResume={(id) => void handleResumeRun(id)}
                pauseBusy={pauseBusy}
                defaultOpen={run.id === runParam}
              />
            </Fragment>
          ))}
          {/* run supprimé en fin de liste : la ligne d'undo prend sa place */}
          {undo && undo.index >= ordered.length && (
            <UndoRow
              title={t("deleted")}
              detail={undo.detail}
              busy={delBusy}
              onUndo={() => void undoDelete()}
              undoLabel={tc("undo")}
            />
          )}
        </div>
      )}

      {/* Concordance (spec 2026-11-08): the analyses page is simplified — this
          page is the single home for the ad-hoc model comparison and the
          reviewer agreement, per search. */}
      {standard.length > 0 && (
        <section data-testid="bm-concordance" className="flex flex-col gap-3">
          <div>
            <h2 className="text-lg font-bold text-foreground">{t("concordance")}</h2>
            <p className="mt-1 text-sm text-muted">{t("concordanceIntro")}</p>
          </div>
          <div className="flex items-center gap-2">
            <label
              className="text-xs font-medium uppercase tracking-wide text-muted"
              htmlFor="bm-concordance-search"
            >
              {t("concordanceSearch")}
            </label>
            <select
              id="bm-concordance-search"
              data-testid="bm-concordance-search"
              value={concSearchId ?? ""}
              onChange={(e) => setConcChoice(e.target.value)}
              className="rounded-lg border border-border bg-surface px-2 py-1 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-focus"
            >
              {standard.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
            </select>
          </div>
          {concSearchId && (
            <>
              <div data-testid="bm-comparison">
                <ComparisonPanel
                  key={`cmp-${concSearchId}`}
                  projectId={projectId}
                  searchId={concSearchId}
                />
              </div>
              <div data-testid="bm-agreement">
                <AgreementPanel
                  key={`agr-${concSearchId}`}
                  projectId={projectId}
                  searchId={concSearchId}
                  models={models}
                />
              </div>
            </>
          )}
        </section>
      )}
      {stopTarget && (
        <Modal title={t("stop")} onClose={() => setStopTarget(null)}>
          <div className="flex flex-col gap-4">
            <p className="text-sm text-muted">{t("stopConfirm")}</p>
            <div className="flex justify-end gap-2">
              <Button variant="secondary" size="sm" onClick={() => setStopTarget(null)}>
                {tc("cancel")}
              </Button>
              <Button variant="danger" size="sm" loading={stopBusy} onClick={() => void confirmStop()}>
                {t("stop")}
              </Button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  );
}

export default function BenchmarksPage() {
  return (
    <RequireAuth>
      <BenchmarksContent />
    </RequireAuth>
  );
}
