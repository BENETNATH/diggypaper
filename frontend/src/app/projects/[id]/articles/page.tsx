"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { usePathname, useParams, useRouter, useSearchParams } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import {
  getOverview,
  getProject,
  prismaUrl,
  prismaPdfUrl,
  listArticles,
  listSearchJobs,
  deleteArticle,
  bulkDeleteArticles,
  Article,
  InferenceJob,
  PredictionFilter,
  SchemaField,
} from "@/lib/api";
import { useApiError } from "@/lib/errorMsg";
import { AnswerFilters, Answers } from "@/components/AnswerFilters";
import { PdfDropzone } from "@/components/PdfDropzone";
import { ExportMenu } from "@/components/ExportMenu";
import { ResultRow } from "@/components/ResultRow";
import { ResultsTable } from "@/components/ResultsTable";
import { SemanticSearchBox } from "@/components/SemanticSearchBox";
import { Menu, MenuItem } from "@/components/ui/Menu";
import { Modal } from "@/components/ui/Modal";
import { RequireAuth } from "@/components/RequireAuth";
import { Card } from "@/components/ui/Card";
import { Button } from "@/components/ui/Button";
import { Skeleton, ErrorBanner, EmptyState } from "@/components/ui/Feedback";
import { articlesStoreKey, prefillStoreKey, runStatusKey, selectionFromFilters, withSearch } from "@/lib/search";
import { useSearchId, useSearches } from "@/lib/useSearch";
import { useAuth } from "@/lib/auth";
import { isProjectLead, roleFromList } from "@/lib/role";
import { useHasMounted } from "@/lib/useHasMounted";
import { CorpusList } from "@/components/CorpusList";

const num = (v: unknown): number => (typeof v === "number" ? v : 0);

type Filter = PredictionFilter | "ALL";
const FILTERS: Filter[] = ["ALL", "TO_REVIEW", "AUTO_ACCEPTED", "AUTO_REJECTED", "NONE"];
const PER_PAGE = 100;

type Sort = "added" | "date_desc" | "date_asc" | "score_desc";
/** Filters remembered per project and per search: restored when returning from an article (or a reload). */
function loadSaved(projectId: string, searchId?: string): { filter?: Filter; sort?: Sort; page?: number; answers?: Answers; q?: string; fulltext?: boolean } {
  try {
    return JSON.parse(sessionStorage.getItem(articlesStoreKey(projectId, searchId)) ?? "{}");
  } catch {
    return {};
  }
}

function ResultsContent() {
  const t = useTranslations("articles");
  const tc = useTranslations("common");
  const tp = useTranslations("project");
  const tj = useTranslations("jobs");
  const ti = useTranslations("inference");
  const errText = useApiError(); // raw API error → i18n message
  const { user } = useAuth();
  const locale = useLocale();
  const projectId = useParams<{ id: string }>().id;
  const rawSearchId = useSearchId(projectId);
  const { searches, current } = useSearches(projectId, rawSearchId);
  // R9: a new project has no default search — with no ?search= in the URL, the fetch must
  // target the primary corpus (current); scope=None + a search-only parameter (run,
  // status, …) would 400 "no analysis in this project".
  const searchId = rawSearchId ?? current?.id;
  const noCorpora = searches !== null && searches.length === 0;
  const router = useRouter();
  const pathname = usePathname();
  const sp = useSearchParams();
  const [articleCount, setArticleCount] = useState<number | null>(null);
  const [fulltextCount, setFulltextCount] = useState<number | null>(null);

  // Runs of the current corpus (spec 2026-11-20-analyses-runs-2 R5): newest first.
  const [runs, setRuns] = useState<InferenceJob[] | null>(null);
  const currentId = current?.id ?? null;
  const corpusKey = currentId ?? "none";
  const [prevCorpusKey, setPrevCorpusKey] = useState(corpusKey);
  if (prevCorpusKey !== corpusKey) {
    setPrevCorpusKey(corpusKey);
    setRuns(null);
  }
  useEffect(() => {
    if (!currentId) return;
    let active = true;
    listSearchJobs(projectId, currentId)
      .then((r) => {
        if (active) setRuns(r.jobs);
      })
      .catch(() => {
        if (active) setRuns([]);
      });
    return () => {
      active = false;
    };
  }, [projectId, currentId]);
  // The URL's ?run= wins over the in-memory choice (render reset, not an effect).
  const urlRun = sp.get("run");
  const [pickedRun, setPickedRun] = useState<string | null>(urlRun);
  const [prevUrlRun, setPrevUrlRun] = useState(urlRun);
  if (prevUrlRun !== urlRun) {
    setPrevUrlRun(urlRun);
    setPickedRun(urlRun);
  }
  const runExists = (rid: string | null | undefined) => !!rid && runs?.some((r) => r.id === rid);
  const effectiveRun = runExists(pickedRun) ? pickedRun : (runs?.[0]?.id ?? undefined);
  const runLabel = (r: InferenceJob) =>
    [
      r.name ?? ti("runUnnamed"),
      tj(`status_${runStatusKey(r)}`),
      `${r.n_predictions ?? num(r.result?.done)}/${num(r.result?.total)}`,
      r.created_at ? new Date(r.created_at).toLocaleDateString(locale) : null,
    ]
      .filter(Boolean)
      .join(" · ");

  function pickRun(value: string) {
    setPickedRun(value);
    const params = new URLSearchParams(sp.toString());
    params.set("run", value);
    router.replace(`${pathname}?${params.toString()}`);
  }

  const [articles, setArticles] = useState<Article[] | null>(null);
  const [stats, setStats] = useState<Record<string, number>>({});
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [filter, setFilter] = useState<Filter>("ALL");
  const [sort, setSort] = useState<Sort>("added");
  const [fields, setFields] = useState<SchemaField[]>([]);
  const [accept, setAccept] = useState<number | null>(0.85); // project accept threshold (R3)
  const [pdfOpen, setPdfOpen] = useState(false);
  const [prismaOpen, setPrismaOpen] = useState(false);
  // Cache-bust of the PRISMA modal (spec 2026-12-01 A6): criteria edited after an
  // analysis are recalculated server-side — the SVG URL carries a fresh stamp so
  // the browser never shows the diagram cached before the edit.
  const [prismaStamp, setPrismaStamp] = useState(0);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [answers, setAnswers] = useState<Answers>({}); // applied to the request
  const [draft, setDraft] = useState<Answers>({}); // input (text debounced by 300 ms)
  const [text, setText] = useState(""); // quick search applied (title, authors, PMID, DOI)
  const [textDraft, setTextDraft] = useState("");
  const [fulltext, setFulltext] = useState<boolean | undefined>(undefined); // full text (true) / abstract only (false)
  const [ready, setReady] = useState(false);
  const [isLead, setIsLead] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [deleteConfirm, setDeleteConfirm] = useState<{ ids: string[] } | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  // Restores the remembered filters / sort / page of this search (client only: reads
  // sessionStorage, so it must not run during the server render / hydration).
  const mounted = useHasMounted();
  const storeKey = articlesStoreKey(projectId, searchId);
  // audit 2026-11-10 P3-8: parse the saved filters once per search, not on every render pass.
  const saved = useMemo(
    () => (mounted ? loadSaved(projectId, searchId) : null),
    [mounted, projectId, searchId]
  );
  const [prevStoreKey, setPrevStoreKey] = useState<string | null>(null);
  if (mounted && saved && prevStoreKey !== storeKey) {
    setPrevStoreKey(storeKey);
    setReady(false);
    setFilter(saved.filter ?? "ALL");
    setSort(saved.sort ?? "added");
    setPage(saved.page ?? 1);
    setAnswers(saved.answers ?? {});
    setDraft(saved.answers ?? {});
    setText(saved.q ?? "");
    setTextDraft(saved.q ?? "");
    setFulltext(saved.fulltext);
  }

  // No corpus at all (spec R2): the role comes from the project list, the article count
  // from the overview — the search-scoped calls below would 404 on a deleted corpus.
  useEffect(() => {
    if (!noCorpora) return;
    let active = true;
    getOverview(projectId)
      .then((o) => {
        if (active) {
          setArticleCount(o.articles);
          setFulltextCount(o.fulltext);
        }
      })
      .catch(() => {});
    roleFromList(projectId)
      .then((r) => {
        if (active) setIsLead(r === "LEAD" || user?.role === "ADMIN");
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [projectId, noCorpora, user]);

  // Loads the fields / lead of the search, then marks the restore complete (so the
  // remembered filters can be applied to the first fetch).
  useEffect(() => {
    if (!mounted || noCorpora) return;
    getProject(projectId, searchId)
      .then((p) => {
        setFields(p.fields ?? []);
        setAccept(p.triage_policy?.accept ?? 0.85);
        setIsLead(isProjectLead(p, user));
      })
      .catch(() => setFields([]))
      .finally(() => setReady(true));
  }, [projectId, searchId, user, mounted, noCorpora]);

  useEffect(() => {
    if (!ready) return;
    try {
      sessionStorage.setItem(
        articlesStoreKey(projectId, searchId),
        JSON.stringify({ filter, sort, page, answers, q: text, fulltext })
      );
    } catch {
      /* storage unavailable: filters not remembered */
    }
  }, [ready, projectId, searchId, filter, sort, page, answers, text, fulltext]);

  // Quick search: applied 300 ms after the last keystroke, returns to the first page.
  useEffect(() => {
    if (textDraft === text) return;
    const id = setTimeout(() => {
      setText(textDraft);
      setPage(1);
    }, 300);
    return () => clearTimeout(id);
  }, [textDraft, text]);

  function setAnswer(key: string, value: string, isText: boolean) {
    setDraft((d) => ({ ...d, [key]: value }));
    clearTimeout(timer.current);
    const apply = () => {
      setAnswers((a) => ({ ...a, [key]: value }));
      setPage(1);
    };
    if (isText) timer.current = setTimeout(apply, 300);
    else apply();
  }

  const hasAnswerFilter = Object.values(answers).some((v) => v !== "");
  function resetAnswers() {
    clearTimeout(timer.current);
    setAnswers({});
    setDraft({});
    setPage(1);
  }

  const load = useCallback(() => {
    return listArticles(projectId, page, PER_PAGE, filter === "ALL" ? undefined : filter, sort, answers, searchId, text, fulltext, effectiveRun ?? undefined)
      .then((res) => {
        setArticles(res.items);
        setTotal(res.total);
        setStats(res.stats);
        setError(null);
      })
      .catch((e) => setError(errText(e)));
  }, [projectId, page, filter, sort, answers, searchId, text, fulltext, effectiveRun, errText]);

  // --- Selection & deletion (LEAD / ADMIN only) ---
  function toggleSelect(id: string) {
    setSelected((s) => {
      const next = new Set(s);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }
  function requestDelete(ids: string[]) {
    if (ids.length > 0) setDeleteConfirm({ ids });
  }
  async function confirmDelete() {
    if (!deleteConfirm) return;
    setDeleting(true);
    try {
      const ids = deleteConfirm.ids;
      if (ids.length === 1) await deleteArticle(projectId, ids[0]);
      else await bulkDeleteArticles(projectId, ids);
      setSelected(new Set());
      setDeleteConfirm(null);
      setToast(ids.length === 1 ? t("deleteSuccess") : t("deleteSeriesSuccess", { n: ids.length }));
      await load();
    } catch (e) {
      setToast(errText(e));
    } finally {
      setDeleting(false);
    }
  }
  // Auto-dismiss the confirmation toast.
  useEffect(() => {
    if (!toast) return;
    const id = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(id);
  }, [toast]);

  // The first fetch waits for the corpus's runs: the run parameter (the newest run by
  // default) is only known then, so the list never flashes the unscoped predictions.
  useEffect(() => {
    if (ready && runs !== null) void load();
  }, [ready, runs, load, projectId, searchId]);

  const count = (f: Filter) =>
    f === "ALL"
      ? Object.entries(stats).reduce((a, [k, n]) => (k === "TO_REVIEW" ? a : a + n), 0) // TO_REVIEW recoupe NEEDS_HUMAN_REVIEW
      : stats[f] ?? 0;
  const triaged = count("ALL") - count("NONE") > 0;
  const filtersActive = filter !== "ALL" || text || hasAnswerFilter || fulltext !== undefined;

  /** Empty-state CTA: clears the status filter, the quick search, the answer filters and the text filter. */
  function resetAllFilters() {
    resetAnswers();
    setFilter("ALL");
    setText("");
    setTextDraft("");
    setFulltext(undefined);
  }
  const queue = "list"; // the re-review queue resumes the displayed list (filters, sort)

  /** Opens the Searches page with a selection prefilled by the current filters. */
  function newSearchFromFilters() {
    try {
      sessionStorage.setItem(
        prefillStoreKey(projectId),
        JSON.stringify(selectionFromFilters(filter, answers, searchId, text, fulltext))
      );
    } catch {
      /* storage unavailable: the Searches page opens without prefill */
    }
    router.push(withSearch(`/projects/${projectId}/inference?new=1`, searchId));
  }

  // S1 (spec R2): a corpus-less project — no search-scoped fetch, the overview's article
  // count and the role from the project list drive the state: the corpus view when the
  // project already has articles (spec 2026-11-20-corpus-view), the empty state otherwise.
  if (noCorpora) {
    if (articleCount === null) return <Skeleton rows={5} />;
    if (articleCount > 0) {
      return (
        <CorpusList
          projectId={projectId}
          isLead={isLead}
          articleCount={articleCount}
          fulltextCount={fulltextCount}
        />
      );
    }
    return (
      <EmptyState
        title={tp("noCorpus")}
        action={
          isLead ? (
            <Link href={`/projects/${projectId}/import`}>
              <Button variant="secondary">{tp("importCta")}</Button>
            </Link>
          ) : undefined
        }
      />
    );
  }

  if (error) return <ErrorBanner message={error} onRetry={() => void load()} />;
  if (!articles) return <Skeleton rows={5} />;

  // spec 2026-11-21 R6: the whole list card becomes the PDF drop zone (lead only,
  // and only when there is something to drop on: articles or runs of the corpus).
  // spec 2026-11-06-ux-refonte-v4 R3: ≥ 2 questions → one column per question.
  const listCard =
    fields.length >= 2 ? (
      <Card className="p-1 sm:p-2">
        <ResultsTable
          articles={articles}
          fields={fields}
          accept={accept}
          hrefFor={(a) => withSearch(`/projects/${projectId}/annotate?article=${a.id}&queue=${queue}`, searchId)}
          canDelete={isLead}
          selected={selected}
          onToggleSelect={toggleSelect}
          onDelete={(id) => requestDelete([id])}
        />
      </Card>
    ) : (
      <Card className="p-1 sm:p-2">
        <ul className="divide-y divide-border/60">
          {articles.map((a) => (
            <ResultRow
              key={a.id}
              a={a}
              projectId={projectId}
              fields={fields}
              accept={accept}
              href={withSearch(`/projects/${projectId}/annotate?article=${a.id}&queue=${queue}`, searchId)}
              canDelete={isLead}
              selected={selected}
              onToggleSelect={toggleSelect}
              onDelete={(id) => requestDelete([id])}
            />
          ))}
        </ul>
      </Card>
    );
  const showDrop = isLead && (articles.length > 0 || (runs?.length ?? 0) > 0);

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-xl font-bold text-foreground">
          {t("title")} <span className="text-sm font-normal text-muted">{total.toLocaleString()}</span>
        </h1>
        <div className="flex flex-wrap items-center gap-2">
          {count("TO_REVIEW") > 0 && (
            <Link href={withSearch(`/projects/${projectId}/annotate?queue=review`, searchId)}>
              <Button size="sm">
                {t("startReview")} ({count("TO_REVIEW")})
              </Button>
            </Link>
          )}
          <ExportMenu projectId={projectId} status={filter === "ALL" ? undefined : filter} answers={answers} text={text} fulltext={fulltext} />
          <Menu label={t("tools")}>
            <MenuItem onClick={() => setPdfOpen(true)}>{t("bulkTitle")}</MenuItem>
            <MenuItem
              onClick={() => {
                setPrismaStamp(Date.now());
                setPrismaOpen(true);
              }}
            >
              {t("prisma")}
            </MenuItem>
            {total > 0 && <MenuItem onClick={newSearchFromFilters}>{t("newSearchOnThese", { n: total })}</MenuItem>}
          </Menu>
        </div>
      </div>

      {/* The corpus's runs: the displayed results come from the selected run (newest by default). */}
      {runs !== null && runs.length > 0 && (
        <div className="flex flex-wrap items-center gap-3 rounded-lg bg-surface px-3 py-2">
          <select
            value={effectiveRun ?? ""}
            onChange={(e) => pickRun(e.target.value)}
            aria-label={t("runSelector")}
            className="rounded-lg border border-border bg-surface px-2 py-1 text-sm text-foreground"
          >
            {runs.map((r) => (
              <option key={r.id} value={r.id}>
                {runLabel(r)}
              </option>
            ))}
          </select>
          <p className="text-xs text-muted">{t("runSelectorNote")}</p>
        </div>
      )}

      {!triaged && count("ALL") > 0 && isLead && (
        <p className="rounded-lg bg-primary/5 px-3 py-2 text-sm">
          {t("notTriaged")}{" "}
          <Link href={withSearch(`/projects/${projectId}/inference`, searchId)} className="font-medium text-primary hover:underline">
            {t("goTriage")} →
          </Link>
        </p>
      )}

      <SemanticSearchBox projectId={projectId} isLead={isLead} />

      <div className="relative">
        <span aria-hidden className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-muted">
          ⌕
        </span>
        <input
          type="search"
          value={textDraft}
          onChange={(e) => setTextDraft(e.target.value)}
          placeholder={t("searchPlaceholder")}
          aria-label={t("searchLabel")}
          className="w-full rounded-lg border border-border bg-surface py-2 pl-8 pr-9 text-sm text-foreground placeholder:text-muted focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-focus"
        />
        {textDraft && (
          <button
            type="button"
            onClick={() => {
              setTextDraft("");
              setText("");
              setPage(1);
            }}
            aria-label={t("searchClear")}
            className="absolute right-2 top-1/2 -translate-y-1/2 rounded px-1.5 text-lg leading-none text-muted hover:text-foreground"
          >
            ×
          </button>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <div className="flex flex-wrap gap-2">
          {FILTERS.filter((f) => f === "ALL" || count(f) > 0 || f === filter).map((f) => (
            <button
              key={f}
              aria-pressed={filter === f}
              onClick={() => {
                setFilter(f);
                setPage(1);
              }}
              className={`rounded-full border px-3 py-1 text-sm ${
                filter === f
                  ? "border-primary bg-primary/10 font-medium text-primary"
                  : "border-border text-muted hover:bg-surface-muted"
              }`}
            >
              {t(`filter_${f}`)} <span className="text-xs">({count(f)})</span>
            </button>
          ))}
        </div>
        <div className="ml-auto flex items-center gap-2">
          {fields.length > 0 && (
            <button
              type="button"
              aria-expanded={filtersOpen || hasAnswerFilter}
              onClick={() => setFiltersOpen((o) => !o)}
              className={`rounded-lg border px-3 py-1 text-sm ${
                hasAnswerFilter ? "border-primary bg-primary/10 text-primary" : "border-border text-foreground hover:bg-surface-muted"
              }`}
            >
              {t("filterByAnswer")}
              {hasAnswerFilter && <span className="ml-1 text-xs">•</span>}
            </button>
          )}
          <select
            value={fulltext === undefined ? "" : fulltext ? "yes" : "no"}
            aria-label={t("textFilter")}
            onChange={(e) => {
              setFulltext(e.target.value === "" ? undefined : e.target.value === "yes");
              setPage(1);
            }}
            className={`rounded-lg border bg-surface px-2 py-1 text-sm text-foreground ${
              fulltext === undefined ? "border-border" : "border-primary bg-primary/10"
            }`}
          >
            <option value="">{t("textAll")}</option>
            <option value="yes">{t("textFull")}</option>
            <option value="no">{t("textAbstract")}</option>
          </select>
          <select
            value={sort}
            aria-label={t("sortBy")}
            onChange={(e) => {
              setSort(e.target.value as Sort);
              setPage(1);
            }}
            className="rounded-lg border border-border bg-surface px-2 py-1 text-sm text-foreground"
          >
            <option value="added">{t("sortAdded")}</option>
            <option value="date_desc">{t("sortDateDesc")}</option>
            <option value="date_asc">{t("sortDateAsc")}</option>
            {/* Relevance exists only once the lot has been analysed. */}
            {triaged && <option value="score_desc">{t("sortScore")}</option>}
          </select>
        </div>
      </div>

      {fields.length > 0 && (filtersOpen || hasAnswerFilter) && (
        <div className="flex flex-wrap items-end gap-3 rounded-lg bg-surface shadow-sm p-3">
          <AnswerFilters
            fields={fields}
            values={draft}
            onChange={(k, v) => setAnswer(k, v, fields.find((f) => f.key === k)?.type === "text")}
          />
          {hasAnswerFilter && (
            <Button variant="secondary" size="sm" onClick={resetAnswers}>
              {t("resetFilters")}
            </Button>
          )}
          <span className="ml-auto text-xs text-muted">
            {total} {t("resultsCount")}
          </span>
        </div>
      )}

      {pdfOpen && (
        <Modal title={t("bulkTitle")} onClose={() => setPdfOpen(false)}>
          <PdfDropzone projectId={projectId} variant="inline" onDone={() => void load()} />
        </Modal>
      )}
      {prismaOpen && (
        <Modal title={t("prisma")} onClose={() => setPrismaOpen(false)} wide>
          <div className="flex flex-col items-start gap-3">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={prismaUrl(projectId, locale, searchId, prismaStamp)}
              alt={t("prisma")}
              className="aspect-[3/4] w-full rounded bg-surface-muted object-contain"
            />
            <div className="flex gap-4 text-sm">
              <a
                href={prismaUrl(projectId, locale, searchId, prismaStamp)}
                download="prisma.svg"
                className="text-primary hover:underline"
              >
                ⬇ {t("prismaDownload")}
              </a>
              <a href={prismaPdfUrl(projectId, locale, searchId)} download className="text-primary hover:underline">
                ⬇ {t("prismaDownloadPdf")}
              </a>
            </div>
          </div>
        </Modal>
      )}

      {/* Delete confirmation (single article or a selected series) */}
      {deleteConfirm && (
        <Modal
          title={deleteConfirm.ids.length === 1 ? t("deleteTitle") : t("deleteSeriesTitle")}
          onClose={() => setDeleteConfirm(null)}
        >
          <div className="flex flex-col gap-4">
            <p className="text-sm text-muted">
              {deleteConfirm.ids.length === 1
                ? t("deleteBody")
                : t("deleteSeriesBody", { n: deleteConfirm.ids.length })}
            </p>
            <div className="flex justify-end gap-2">
              <Button variant="secondary" size="sm" onClick={() => setDeleteConfirm(null)} disabled={deleting}>
                {tc("cancel")}
              </Button>
              <Button variant="danger" size="sm" onClick={() => void confirmDelete()} disabled={deleting}>
                {deleting ? "…" : t("delete")}
              </Button>
            </div>
          </div>
        </Modal>
      )}

      {/* Success / error toast */}
      {toast && (
        <div
          role="status"
          className="fixed bottom-4 left-1/2 z-50 -translate-x-1/2 rounded-lg border border-border bg-surface px-4 py-2 text-sm text-foreground shadow-lg"
        >
          {toast}
        </div>
      )}

      {/* Bulk-delete bar (a series of articles, e.g. the result of a search) */}
      {isLead && selected.size > 0 && (
        <div className="flex items-center gap-3 rounded-lg border border-danger/40 bg-danger/5 px-3 py-2 text-sm">
          <span className="text-foreground">{t("selectedCount", { n: selected.size })}</span>
          <div className="ml-auto flex items-center gap-2">
            <Button variant="secondary" size="sm" onClick={() => setSelected(new Set())}>
              {t("deselect")}
            </Button>
            <Button variant="danger" size="sm" disabled={deleting} onClick={() => requestDelete([...selected])}>
              {t("deleteSelected")}
            </Button>
          </div>
        </div>
      )}

      {articles.length === 0 ? (
        <EmptyState
          title={t("empty")}
          hint={filtersActive ? t("emptyFiltered") : t("emptyHint")}
          action={
            // spec clarte-3 R6: an empty lot → the lead always gets the Import CTA;
            // active filters keep their own reset button on priority.
            filtersActive ? (
              <Button variant="secondary" size="sm" onClick={resetAllFilters}>
                {t("resetFilters")}
              </Button>
            ) : isLead ? (
              <Link href={`/projects/${projectId}/import`}>
                <Button variant="secondary" size="sm">{tp("importCta")}</Button>
              </Link>
            ) : undefined
          }
        />
      ) : showDrop ? (
        <PdfDropzone projectId={projectId} variant="overlay" onDone={() => void load()}>
          {listCard}
        </PdfDropzone>
      ) : (
        listCard
      )}

      {total > PER_PAGE && (
        <div className="flex items-center justify-between gap-2">
          <Button variant="secondary" size="sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
            {tc("previous")}
          </Button>
          <span className="text-sm text-muted">
            {page} / {Math.ceil(total / PER_PAGE)}
          </span>
          <Button
            variant="secondary"
            size="sm"
            disabled={page >= Math.ceil(total / PER_PAGE)}
            onClick={() => setPage((p) => p + 1)}
          >
            {tc("next")}
          </Button>
        </div>
      )}
    </div>
  );
}

export default function ArticlesPage() {
  return (
    <RequireAuth>
      <ResultsContent />
    </RequireAuth>
  );
}
