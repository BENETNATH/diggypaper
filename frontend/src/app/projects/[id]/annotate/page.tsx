"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useParams, useRouter, useSearchParams } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { ArticleLinks, biblioLine } from "@/components/Certainty";
import { CopyButton } from "@/components/CopyButton";
import { sourceLabel } from "@/lib/source";
import { AnnotationForm, Annotation } from "@/components/AnnotationForm";
import { ModelRef } from "@/components/ModelRef";
import { EvidenceHighlighter } from "@/components/EvidenceHighlighter";
import { SwipeableCard } from "@/components/SwipeableCard";
import { Button } from "@/components/ui/Button";
import { Modal } from "@/components/ui/Modal";
import { addQuote } from "@/lib/highlight";
import { splitEvidence } from "@/lib/evidence";
import { articlesStoreKey, withSearch } from "@/lib/search";
import { useSearchId, useSearches } from "@/lib/useSearch";
import { useApiError } from "@/lib/errorMsg";
import { useAuth } from "@/lib/auth";
import { isProjectLead, roleFromList } from "@/lib/role";
import { EmptyState } from "@/components/ui/Feedback";
import {
  Article,
  ArticlePrediction,
  ArticleReview,
  articlePdfUrl,
  getArticle,
  getArticleWithPrediction,
  getOverview,
  getPrediction,
  getProject,
  goldFromReviews,
  listArticles,
  PredictionFilter,
  SchemaField,
  submitAnnotation,
  uploadArticlePdf,
  searchArticleFulltext,
} from "@/lib/api";

/**
 * Mobile-first annotation viewer (MODULE 5).
 *
 * - Desktop: two columns (document on the left, form on the right).
 * - Mobile / tablet: single-column tabbed view (Document / Annotation)
 *   with a bottom navigation bar.
 * - Dynamic highlighting of the `evidence_quotes` (EvidenceHighlighter).
 * - Swipe: right = confirm the model's answer, left = correct (form).
 */
export default function AnnotatePage() {
  const t = useTranslations("annotate");
  const ti = useTranslations("import"); // labels of the text parts
  const tc = useTranslations("common");
  const ta = useTranslations("articles"); // labels of the source
  const tp = useTranslations("project");
  const { user } = useAuth();
  const locale = useLocale();
  const params = useParams<{ id: string }>();
  const searchParams = useSearchParams();
  const projectId = params.id;
  const articleId = searchParams.get("article") ?? "";
  // queue=review: the cases to re-review (default after a ranking), restricted to the list's
  // answer filters; list: exactly the filtered/sorted list we just left; all: everything.
  const queueMode = searchParams.get("queue") ?? "review";
  const rawSearchId = useSearchId(projectId);
  const { searches, current } = useSearches(projectId, rawSearchId);
  // R9: a new project has no default search — with no ?search= in the URL, the fetch must
  // target the primary corpus (current); scope=None + a search-only parameter (run,
  // status, …) would 400 "no analysis in this project".
  const searchId = rawSearchId ?? current?.id;
  const apiError = useApiError();
  // Blind search: we re-review without seeing the model's answer (unbiased gold).
  const isBlind = current?.kind === "blind";
  // S1 (spec R2): a corpus-less project never calls search-scoped APIs.
  const noCorpora = searches !== null && searches.length === 0;
  const [articleCount, setArticleCount] = useState<number | null>(null);
  const [isLead, setIsLead] = useState(false);

  const [article, setArticle] = useState<Article | null>(null);
  const [prediction, setPrediction] = useState<ArticlePrediction | null>(null);
  const [review, setReview] = useState<ArticleReview | null>(null);
  const [saved, setSaved] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // Bug 2026-12-01 : l'erreur de soumission (confirmation ou formulaire) est
  // distincte de l'erreur de chargement — elle doit rester un bandeau inline,
  // jamais remplacer la page (document + formulaire).
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [tab, setTab] = useState<"document" | "annotation">("document");
  const router = useRouter();
  const [fields, setFields] = useState<SchemaField[]>([]);
  const [sections, setSections] = useState<string[]>(["methods"]); // text parts read by the search
  const [queue, setQueue] = useState<string[]>([]);
  const [status, setStatus] = useState<
    "idle" | "accepted" | "rejected" | "submitted"
  >("idle");
  // Evidence excerpts of the current annotation (model's answer, existing re-review, manual additions)
  const [quotes, setQuotes] = useState<string[]>([]);
  // Excerpt to reveal in the document: click on a quote from the form → scroll + flash.
  // `n` (nonce) re-triggers the scroll even on the same quote.
  const [focus, setFocus] = useState<{ quote: string; n: number } | null>(null);
  const [goldBusy, setGoldBusy] = useState(false);
  const [goldNote, setGoldNote] = useState<string | null>(null);

  // S1 (spec R2): no corpus at all — the article count comes from the overview (the
  // search-scoped calls below would 404).
  useEffect(() => {
    if (!noCorpora) return;
    let active = true;
    getOverview(projectId)
      .then((o) => {
        if (active) setArticleCount(o.articles);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [noCorpora, projectId]);

  // The role comes from the project list (getProject 404s on a corpus-less project).
  useEffect(() => {
    let active = true;
    roleFromList(projectId)
      .then((r) => {
        if (active) setIsLead(isProjectLead({ role_in_project: r }, user));
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [projectId, user]);

  // Queue of the project's articles: used to open the first, then to chain through them.
  useEffect(() => {
    // Never fire a search-scoped fetch before the search list is known: on a
    // corpus-mode project the queue would 400 and set a stale error shown by
    // the corpus branch (spec 2026-11-20-fiche-article-corpus R2).
    if (!projectId || searches === null || noCorpora) return;
    const load = async () => {
      // Article list filters (remembered by the tab).
      let saved: { filter?: string; sort?: "added" | "date_desc" | "date_asc" | "score_desc"; answers?: Record<string, string | boolean>; q?: string; fulltext?: boolean } = {};
      try {
        saved = JSON.parse(sessionStorage.getItem(articlesStoreKey(projectId, searchId)) ?? "{}");
      } catch {
        /* no remembered filters */
      }
      const status =
        queueMode === "review" ? "TO_REVIEW" : queueMode === "list" && saved.filter && saved.filter !== "ALL" ? (saved.filter as PredictionFilter) : undefined;
      const sort = queueMode === "list" ? (saved.sort ?? "added") : "added";
      const answers = queueMode === "all" ? {} : (saved.answers ?? {});
      let r = await listArticles(projectId, 1, 200, status, sort, answers, searchId, queueMode === "all" ? undefined : saved.q, queueMode === "all" ? undefined : saved.fulltext);
      // The list is paginated by 200: we keep going until the opened article is found.
      const ids = r.items.map((a) => a.id);
      // shortcut: queue capped at 5 pages × 200 items; beyond ~1000 the stepper hides and
      // "next" wraps to the first item — raise the cap if very large lots become common.
      for (let p = 2; articleId && !ids.includes(articleId) && ids.length < r.total && p <= 5; p++) {
        ids.push(...(await listArticles(projectId, p, 200, status, sort, answers, searchId, queueMode === "all" ? undefined : saved.q, queueMode === "all" ? undefined : saved.fulltext)).items.map((a) => a.id));
      }
      // Nothing to re-review (not ranked yet / all accepted): we offer all articles.
      if (ids.length === 0 && queueMode === "review") r = await listArticles(projectId, 1, 200, undefined, "added", {}, searchId);
      return { ...r, items: ids.length ? ids.map((id) => ({ id })) : r.items };
    };
    load()
      .then((r) => {
        setQueue(r.items.map((a) => a.id));
        if (!articleId) {
          if (r.items.length > 0) {
            router.replace(
              withSearch(`/projects/${projectId}/annotate?article=${r.items[0].id}&queue=${queueMode}`, searchId)
            );
          } else {
            setLoading(false);
          }
        }
      })
      .catch((e) => {
        setError(apiError(e));
        setLoading(false);
      });
  }, [projectId, articleId, router, queueMode, searchId, apiError, noCorpora, searches]);

  // Spinner while the article loads (reset when the article or search changes).
  const loadKey = `${projectId}:${articleId}:${searchId}`;
  const [prevLoadKey, setPrevLoadKey] = useState(loadKey);
  if (prevLoadKey !== loadKey) {
    setPrevLoadKey(loadKey);
    setLoading(true);
  }

  useEffect(() => {
    if (!projectId || !articleId || noCorpora) return;
    getProject(projectId, searchId)
      .then((p) => {
        setFields(p.fields ?? []);
        setSections(p.text_sections ?? ["methods"]);
      })
      .catch(() => {});
    getArticleWithPrediction(projectId, articleId, searchId)
      .then(({ article, prediction, review }) => {
        setArticle(article);
        setPrediction(prediction);
        setReview(review);
        setSaved(null);
        setGoldNote(null);
        setFocus(null);
        setSubmitError(null);
      })
      .catch((e) => setError(apiError(e)))
      .finally(() => setLoading(false));
  }, [projectId, articleId, searchId, apiError, noCorpora]);

  // spec 2026-11-20-fiche-article-corpus R2: corpus mode (no analysis) — the article
  // sheet of the corpus view, fetched without search (the search-scoped calls 404).
  useEffect(() => {
    if (!noCorpora || !projectId || !articleId) return;
    let active = true;
    getArticle(projectId, articleId)
      .then((a) => {
        if (active) setArticle(a);
      })
      .catch((e) => {
        if (active) setError(apiError(e));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [noCorpora, projectId, articleId, apiError]);

  // caveman-review 2026-11-10: submit-in-flight guard — a double-click (or a second
  // confirmation while the first is in flight) must not double-submit.
  const [confirming, setConfirming] = useState(false);

  // Swipe: right = confirm the model's answer as-is;
  // left = disagreement, we switch to the form to correct.
  const confirmPrediction = useCallback(async () => {
    if (!articleId || !prediction?.decision_json) {
      setTab("annotation");
      return;
    }
    // caveman-review 2026-11-10: already submitting — ignore the double-click.
    if (confirming) return;
    setConfirming(true);
    try {
      const r = await submitAnnotation(projectId, articleId, {
        ...prediction.decision_json,
        confidence_score: prediction.confidence_score ?? 0.5,
        // annotation humaine = liste plate (le dict du modèle est aplatit, P-5)
        evidence_quotes: splitEvidence(prediction.evidence_quotes).all,
      }, searchId, isBlind);
      setReview({ ...r, decision_json: prediction.decision_json, notes: null });
      setStatus("accepted");
      setSubmitError(null);
    } catch (e) {
      setSubmitError(apiError(e));
    } finally {
      setConfirming(false);
    }
  }, [projectId, articleId, prediction, searchId, isBlind, confirming, apiError]);

  // Starts from the re-review's excerpts, otherwise from the model's (nothing in blind mode
  // before re-review). Re-seeded when the seed changes; the user can then add/remove quotes.
  const locked = isBlind && !review;
  const own = review?.decision_json?.evidence_quotes;
  const seedQuotes = Array.isArray(own)
    ? (own as string[])
    : review || locked
      ? []
      : splitEvidence(prediction?.evidence_quotes).all; // union du dict par champ (P-5)
  const seedKey = `${articleId}|${JSON.stringify(seedQuotes)}`;
  const [prevSeedKey, setPrevSeedKey] = useState(seedKey);
  if (prevSeedKey !== seedKey) {
    setPrevSeedKey(seedKey);
    setQuotes(seedQuotes);
  }

  const [pdfBusy, setPdfBusy] = useState(false);
  const [pdfError, setPdfError] = useState<string | null>(null);
  // audit 2026-11-10 P3-14: the "this PDF does not match" decision uses the Modal (was window.confirm).
  const [mismatchFile, setMismatchFile] = useState<File | null>(null);
  const handlePdf = useCallback(
    async (file: File | undefined) => {
      if (!file) return;
      setPdfBusy(true);
      setPdfError(null);
      try {
        try {
          setArticle(await uploadArticlePdf(projectId, articleId, file, false, searchId));
        } catch (e) {
          // The PDF does not look like this article: we let the user decide.
          if (!(e instanceof Error && e.message === "pdf_mismatch")) throw e;
          setMismatchFile(file);
        }
      } catch (e) {
        setPdfError(apiError(e));
      } finally {
        setPdfBusy(false);
      }
    },
    [projectId, articleId, searchId, apiError]
  );

  const confirmMismatch = useCallback(async () => {
    const file = mismatchFile;
    if (!file) return;
    setMismatchFile(null);
    setPdfBusy(true);
    setPdfError(null);
    try {
      setArticle(await uploadArticlePdf(projectId, articleId, file, true, searchId));
    } catch (e) {
      setPdfError(apiError(e));
    } finally {
      setPdfBusy(false);
    }
  }, [mismatchFile, projectId, articleId, searchId, apiError]);

  const [searching, setSearching] = useState(false);
  const [searchNote, setSearchNote] = useState<string | null>(null);
  const handleSearch = useCallback(async () => {
    setSearching(true);
    setSearchNote(null);
    setPdfError(null);
    try {
      const r = await searchArticleFulltext(projectId, articleId, searchId);
      setArticle(r.article);
      setSearchNote(r.found ? t("searchFound", { source: r.source ?? "" }) : t("searchNone"));
    } catch (e) {
      setPdfError(apiError(e));
    } finally {
      setSearching(false);
    }
  }, [projectId, articleId, searchId, t, apiError]);

  const handleSwipeRight = useCallback(() => {
    void confirmPrediction();
  }, [confirmPrediction]);
  const handleSwipeLeft = useCallback(() => {
    setTab("annotation");
  }, []);

  const handleSubmit = useCallback(
    async (annotation: Annotation) => {
      try {
        const r = await submitAnnotation(projectId, articleId, annotation, searchId, isBlind);
        setReview({ ...r, decision_json: annotation, notes: String(annotation.reasoning_summary ?? "") });
        setSaved(r.status ?? "MANUAL");
        setStatus("submitted");
        setGoldNote(null);
        setSubmitError(null);
        // In blind mode, the model's answer is revealed only once the re-review is saved.
        if (isBlind) setPrediction(await getPrediction(projectId, articleId, searchId).catch(() => null));
      } catch (e) {
        setSubmitError(apiError(e));
      }
    },
    [projectId, articleId, searchId, isBlind, apiError]
  );

  const addToGold = useCallback(async () => {
    setGoldBusy(true);
    setGoldNote(null);
    try {
      const r = await goldFromReviews(projectId, { articleIds: [articleId], refresh: true }, searchId);
      setGoldNote(r.added ? t("goldAdded") : r.updated ? t("goldUpdated") : t("goldSkipped"));
    } catch (e) {
      setGoldNote(apiError(e));
    } finally {
      setGoldBusy(false);
    }
  }, [projectId, articleId, searchId, t, apiError]);

  // audit 2026-11-10 P3-14: the "this PDF does not match" decision (upload flow).
  const mismatchModal = mismatchFile ? (
    <Modal title={t("replacePdf")} onClose={() => setMismatchFile(null)}>
      <div className="flex flex-col gap-4">
        <p className="text-sm text-muted">{t("pdfMismatch")}</p>
        <div className="flex justify-end gap-2">
          <Button variant="secondary" size="sm" onClick={() => setMismatchFile(null)}>
            {tc("cancel")}
          </Button>
          <Button variant="danger" size="sm" onClick={() => void confirmMismatch()}>
            {t("replacePdf")}
          </Button>
        </div>
      </div>
    </Modal>
  ) : null;

  // S1 (spec R2): a corpus-less project — the overview's count + the role from the list.
  if (noCorpora) {
    if (articleCount === null) return <div className="p-4">{tc("loading")}</div>;
    if (articleCount === 0) {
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
    // spec 2026-11-20-fiche-article-corpus R2: a corpus-view row click — the article sheet
    // without a question: the document column alone (no queue/stepper, no model banner,
    // no annotation form, no blind banner, no swipe).
    if (articleId) {
      if (loading || !article) return <div className="p-4">{tc("loading")}</div>;
      if (error) return <div className="p-4 text-danger">{error}</div>;
      return (
        <div className="flex flex-col">
          <header className="border-b p-4">
            <Link
              href={`/projects/${projectId}/articles`}
              className="text-sm text-primary hover:underline"
            >
              ← {t("backToCorpus")}
            </Link>
            <h1 className="mt-1 flex items-start gap-1.5 text-lg font-semibold">
              {article.title ?? `Article ${article.pmid ?? article.id}`}
              {article.title && (
                <CopyButton
                  value={article.title}
                  label={tc("copyTitle")}
                  title={tc("titleNoun")}
                  className="mt-0.5 shrink-0"
                />
              )}
            </h1>
            {biblioLine(article) && (
              <p className="text-sm text-foreground/80">{biblioLine(article)}</p>
            )}
            <p className="text-xs text-muted">
              {sourceLabel(article.source, article.native_id, ta("sourceFile")) ??
                ta("sourceNotRecorded")}{" "}
              · {article.has_fulltext ? ta("corpusFulltext") : ta("corpusAbstractOnly")}
            </p>
            <ArticleLinks
              article={article}
              pdfHref={article.has_pdf ? articlePdfUrl(projectId, article.id) : null}
              className="mt-0.5"
            />
          </header>
          <main className="max-h-[calc(100vh_-_10rem)] overflow-y-auto p-4">
            <h2 className="mb-2 text-sm font-medium text-muted">
              {article.has_fulltext ? ta("corpusFulltext") : t("document")}
            </h2>
            <div
              className={`mb-2 rounded p-2 text-xs ${
                article.has_fulltext ? "bg-surface-muted" : "border border-warning/40 bg-warning/10"
              }`}
            >
              {!article.has_fulltext && (
                <p className="text-foreground">
                  {article.fulltext_note === "preprint_not_archived"
                    ? t("preprintNote")
                    : article.fulltext_note === "metadata_only"
                      ? t("metadataOnlyNote")
                      : t("abstractOnlyNote")}
                </p>
              )}
              {isLead && (
                <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1">
                  {!article.fulltext_source ||
                  !["upload", "ocr", "pdf:upload"].includes(article.fulltext_source) ? (
                    <button
                      type="button"
                      className="font-medium text-primary hover:underline disabled:opacity-50"
                      disabled={searching || pdfBusy}
                      onClick={() => void handleSearch()}
                    >
                      {searching ? t("searching") : t("searchFulltext")}
                    </button>
                  ) : null}
                  <label className="cursor-pointer rounded font-medium text-primary hover:underline focus-within:ring-2 focus-within:ring-focus">
                    {pdfBusy ? t("pdfBusy") : article.has_fulltext ? t("replacePdf") : t("addPdf")}
                    <input
                      type="file"
                      accept="application/pdf"
                      className="sr-only"
                      disabled={pdfBusy || searching}
                      onChange={(e) => void handlePdf(e.target.files?.[0])}
                    />
                  </label>
                  {searchNote && <span className="text-muted">{searchNote}</span>}
                  {pdfError && <span className="text-danger">{pdfError}</span>}
                </div>
              )}
            </div>
            <EvidenceHighlighter
              text={article.text ?? article.methods_text ?? ""}
              quotes={[]}
            />
          </main>
          {mismatchModal}
        </div>
      );
    }
    return (
      <div className="p-4 text-sm">
        <Link
          href={`/projects/${projectId}/articles`}
          className="font-medium text-primary hover:underline"
        >
          {ta("corpusCount", { n: articleCount })} – {t("viewCorpus")} →
        </Link>
      </div>
    );
  }
  if (loading || searches === null) return <div className="p-4">{tc("loading")}</div>;
  if (error) return <div className="p-4 text-danger">{error}</div>;
  if (!article)
    return (
      <div className="p-4 text-sm">
        {t("noArticles")}{" "}
        <Link href={withSearch(`/projects/${projectId}/import`, searchId)} className="text-primary hover:underline">
          {t("goImport")} →
        </Link>
      </div>
    );

  const position = queue.indexOf(articleId);
  const nextId = queue[position + 1] ?? null;
  const prevId = position > 0 ? queue[position - 1] : null;
  const goTo = (id: string) =>
    withSearch(`/projects/${projectId}/annotate?article=${id}&queue=${queueMode}`, searchId);
  const stepCls = (on: boolean) =>
    `rounded border px-3 py-1 text-sm ${
      on ? "border-border text-primary hover:bg-surface-muted" : "pointer-events-none border-border/50 text-muted/50"
    }`;
  const stepper =
    queue.length > 1 && position >= 0 ? (
      <nav aria-label={t("navArticles")} className="flex shrink-0 items-center gap-2">
        {prevId ? (
          <Link href={goTo(prevId)} className={stepCls(true)}>
            ← {t("previousArticle")}
          </Link>
        ) : (
          <span className={stepCls(false)}>← {t("previousArticle")}</span>
        )}
        <span className="text-xs tabular-nums text-muted">
          {position + 1} / {queue.length}
        </span>
        {nextId ? (
          <Link href={goTo(nextId)} className={stepCls(true)}>
            {t("nextShort")} →
          </Link>
        ) : (
          <span className={stepCls(false)}>{t("nextShort")} →</span>
        )}
      </nav>
    ) : null;

  // In blind mode and not yet re-reviewed: nothing from the model (no answers, no highlighted evidence).
  const blindLocked = isBlind && !review;
  const shownPrediction = blindLocked ? null : prediction;

  // An existing re-review takes precedence over the AI's answer: we correct from it.
  // evidence_quotes stays in its raw shape (dict → the form's per-field bullets, P-5);
  // the highlight list is `quotes` (the flat union).
  const initialAnnotation = review?.decision_json
    ? { ...review.decision_json, field_confidence: shownPrediction?.decision_json?.field_confidence }
    : shownPrediction?.decision_json
    ? {
        ...shownPrediction.decision_json,
        confidence_score: shownPrediction.confidence_score ?? 0.5,
        evidence_quotes: shownPrediction.evidence_quotes ?? [],
      }
    : undefined;

  return (
    <div className="flex flex-col">
      {/* Top bar (desktop) */}
      <header className="hidden border-b p-4 md:block">
        <div className="flex items-center justify-between gap-3">
          <Link
            href={withSearch(`/projects/${projectId}/articles`, searchId)}
            className="text-sm text-primary hover:underline"
          >
            ← {t("backToArticles")}
          </Link>
          {stepper}
        </div>
        <h1 className="mt-1 flex items-start gap-1.5 text-lg font-semibold">
          {article.title ?? `Article ${article.pmid ?? article.id}`}
          {article.title && (
            <CopyButton
              value={article.title}
              label={tc("copyTitle")}
              title={tc("titleNoun")}
              className="mt-0.5 shrink-0"
            />
          )}
        </h1>
        {biblioLine(article) && <p className="text-sm text-foreground/80">{biblioLine(article)}</p>}
        <p className="text-xs text-muted">
          {sourceLabel(article.source, article.native_id, ta("sourceFile")) ?? ta("sourceNotRecorded")}
        </p>
        <ArticleLinks
          article={article}
          pdfHref={article.has_pdf ? articlePdfUrl(projectId, article.id) : null}
          className="mt-0.5"
        />
        {shownPrediction && (
          <p className="text-sm text-muted">
            {t("model")}:{" "}
            <ModelRef
              name={shownPrediction.model_used}
              identifier={shownPrediction.model_identifier}
              version={shownPrediction.model_version}
            />{" "}
            · {t("status")}:{" "}
            {ta(`status_${shownPrediction.status}`)}
          </p>
        )}
        {!shownPrediction && !review?.decision_json && (
          <p className="text-sm text-muted">{t("noModelAnswer")}</p>
        )}
      </header>

      {/* Top bar (mobile): back to articles */}
      <header className="flex items-center justify-between gap-2 border-b p-3 md:hidden">
        <Link
          href={withSearch(`/projects/${projectId}/articles`, searchId)}
          className="text-sm text-primary hover:underline"
        >
          ← {t("backToArticles")}
        </Link>
        {stepper}
      </header>

      {isBlind && (
        <div className="border-b border-warning/40 bg-warning/10 p-3 text-sm text-foreground" role="status">
          <strong>{t("blindBanner")}</strong>{" "}
          {blindLocked ? t("blindHidden") : t("blindRevealed")}
        </div>
      )}

      {/* Body: two columns (desktop) / single-column tabs (mobile) */}
      <main className="flex flex-col md:h-[calc(100vh_-_14rem)] md:flex-row md:overflow-hidden">
        {/* Document (left on desktop, tab on mobile) */}
        <section
          className={`max-h-[70vh] min-h-0 flex-[3] overflow-y-auto p-4 md:max-h-none ${
            tab === "document" ? "block" : "hidden md:block"
          }`}
        >
          <SwipeableCard
            onSwipeRight={handleSwipeRight}
            onSwipeLeft={handleSwipeLeft}
            className="h-full"
          >
            <h2 className="mb-2 text-sm font-medium text-muted">
              {sections.includes("all") ? ti("kind_all") : sections.map((k) => ti(`kind_${k}`)).join(" · ")}
            </h2>
            <div
              className={`mb-2 rounded p-2 text-xs ${
                article.has_fulltext ? "bg-surface-muted" : "border border-warning/40 bg-warning/10"
              }`}
            >
              {!article.has_fulltext && (
                <p className="text-foreground">
                  {article.fulltext_note === "preprint_not_archived"
                    ? t("preprintNote")
                    : article.fulltext_note === "metadata_only"
                      ? t("metadataOnlyNote")
                      : t("abstractOnlyNote")}
                </p>
              )}
              {isLead && (
                <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1">
                  {!article.fulltext_source || !["upload", "ocr", "pdf:upload"].includes(article.fulltext_source) ? (
                    <button
                      type="button"
                      className="font-medium text-primary hover:underline disabled:opacity-50"
                      disabled={searching || pdfBusy}
                      onClick={() => void handleSearch()}
                    >
                      {searching ? t("searching") : t("searchFulltext")}
                    </button>
                  ) : null}
                  <label className="cursor-pointer rounded font-medium text-primary hover:underline focus-within:ring-2 focus-within:ring-focus">
                    {pdfBusy ? t("pdfBusy") : article.has_fulltext ? t("replacePdf") : t("addPdf")}
                    <input
                      type="file"
                      accept="application/pdf"
                      className="sr-only"
                      disabled={pdfBusy || searching}
                      onChange={(e) => void handlePdf(e.target.files?.[0])}
                    />
                  </label>
                  {searchNote && <span className="text-muted">{searchNote}</span>}
                  {pdfError && <span className="text-danger">{pdfError}</span>}
                </div>
              )}
            </div>
            {shownPrediction && splitEvidence(shownPrediction.evidence_quotes).all.length === 0 && (
              <p className="mb-2 rounded bg-surface-muted p-2 text-xs text-muted">{t("noEvidence")}</p>
            )}
            <EvidenceHighlighter
              text={article.text ?? article.methods_text ?? ""}
              quotes={quotes}
              onAdd={(q) => setQuotes((prev) => addQuote(prev, q))}
              focus={focus}
            />
            {status !== "idle" && (
              <div className="mt-4">
                <p
                  className={`rounded p-2 text-sm ${
                    status === "accepted"
                      ? "bg-success/15 text-success"
                      : status === "rejected"
                        ? "bg-danger/15 text-danger"
                        : "bg-primary/15 text-primary"
                  }`}
                >
                  {status === "accepted" && t("accepted")}
                  {status === "rejected" && t("rejected")}
                  {status === "submitted" && t(saved ? `saved_${saved}` : "submitted")}
                </p>
                {nextId ? (
                  <Link
                    href={withSearch(`/projects/${projectId}/annotate?article=${nextId}&queue=${queueMode}`, searchId)}
                    className="mt-2 inline-block text-sm font-medium text-primary hover:underline"
                  >
                    {t("nextArticle")} →
                  </Link>
                ) : (
                  <Link
                    href={withSearch(`/projects/${projectId}/articles`, searchId)}
                    className="mt-2 inline-block text-sm font-medium text-primary hover:underline"
                  >
                    {t("backToArticles")} →
                  </Link>
                )}
              </div>
            )}
          </SwipeableCard>
        </section>

        {/* Form (right on desktop, tab on mobile) */}
        <section
          className={`max-h-[70vh] min-h-0 flex-[2] overflow-y-auto border-t p-4 md:max-h-none md:border-l md:border-t-0 ${
            tab === "annotation" ? "block" : "hidden md:block"
          }`}
        >
          <h2 className="mb-2 text-sm font-medium text-muted">
            {t("annotation")}
          </h2>
          {submitError && (
            // Bug 2026-12-01 : le rejet (422 « one of [...] ») est affiché ici,
            // sans effondrer la page — le formulaire reste modifiable pour
            // corriger la valeur et resoumettre.
            <div
              role="alert"
              className="mb-3 rounded border border-danger/40 bg-danger/10 p-2 text-sm text-danger"
            >
              {submitError}
            </div>
          )}
          {/* audit 2026-11-10 P1-1: keyboard/SR equivalent of the right-swipe
              (accept the model answer as-is). Hidden in blind mode before
              re-review, where the model answer is not shown. */}
          {shownPrediction?.decision_json && (
            <div className="mb-3">
              <Button
                type="button"
                size="sm"
                onClick={() => void confirmPrediction()}
                disabled={confirming}
              >
                {t("confirmModel")}
              </Button>
            </div>
          )}
          {review && (
            <p className="mb-3 rounded border border-success/40 bg-success/10 p-2 text-xs text-foreground">
              ✓{" "}
              {t("reviewDone", {
                name: review.by ?? "?",
                date: review.at ? new Date(review.at).toLocaleString(locale) : "",
              })}
              {review.status && ` – ${t(`reviewStatus_${review.status}`)}`}
              <span className="mt-1 block text-muted">{t("reviewEditHint")}</span>
              <span className="mt-2 flex flex-wrap items-center gap-2">
                <Button type="button" size="sm" variant="secondary" loading={goldBusy} onClick={() => void addToGold()}>
                  {t("addToGold")}
                </Button>
                {goldNote && (
                  <span className="text-foreground" role="status">
                    {goldNote}
                  </span>
                )}
              </span>
            </p>
          )}
          <AnnotationForm
            key={`${fields.map((f) => f.key).join(",")}:${review?.at ?? ""}`}
            fields={fields}
            onSubmit={handleSubmit}
            initial={initialAnnotation}
            quotes={quotes}
            text={article.text ?? article.methods_text ?? ""}
            onQuotesChange={setQuotes}
            onQuoteClick={(q) => {
              setFocus((prev) => ({ quote: q, n: (prev?.n ?? 0) + 1 }));
              setTab("document"); // mobile: the document is under a tab
            }}
          />
        </section>
      </main>

      {/* Bottom navigation bar (mobile) */}
      <nav className="flex border-t md:hidden">
        <button
          onClick={() => setTab("document")}
          aria-current={tab === "document" ? "page" : undefined}
          className={`flex-1 py-3 text-sm ${
            tab === "document" ? "font-semibold text-primary" : "text-muted"
          }`}
        >
          {t("document")}
        </button>
        <button
          onClick={() => setTab("annotation")}
          aria-current={tab === "annotation" ? "page" : undefined}
          className={`flex-1 py-3 text-sm ${
            tab === "annotation" ? "font-semibold text-primary" : "text-muted"
          }`}
        >
          {t("annotation")}
        </button>
      </nav>

      {mismatchModal}
    </div>
  );
}
