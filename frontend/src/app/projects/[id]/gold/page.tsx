"use client";

import { Fragment, useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { ApiError, createSearch, deleteGold, errorKey, getOverview, getProject, goldFromReviews, listGold, restoreGold, GoldArticle, SchemaField } from "@/lib/api";
import { useApiError } from "@/lib/errorMsg";
import { useAuth } from "@/lib/auth";
import { isProjectLead, roleFromList } from "@/lib/role";
import { CorporaEmpty } from "@/components/CorporaEmpty";
import { currentSearch, withSearch } from "@/lib/search";
import { notifySearchesChanged, storeSearchId, useSearchId, useSearches } from "@/lib/useSearch";
import { RequireAuth } from "@/components/RequireAuth";
import { Button } from "@/components/ui/Button";
import { Field, Input } from "@/components/ui/Field";
import { Badge, Card } from "@/components/ui/Card";
import { UndoRow } from "@/components/UndoRow";
import { notifyTrashChanged } from "@/lib/trashEvents";
import { Skeleton, ErrorBanner, EmptyState } from "@/components/ui/Feedback";

/** A reference is "relevant" from this score (same threshold as the metrics computation). */
const RELEVANT_AT = 0.5;
/** Below this, the gold is too small to measure anything reliable. */
const MIN_GOLD = 30;
// audit 2026-11-10 P2-12: the list is paginated client-side (50/page).
const GOLD_PAGE = 50;
/** Default size of the blind sample (unbiased gold standard). */
const DEFAULT_BLIND_N = 40;
/** Random seed for a blind draw (module scope: impure, kept out of the component). */
const newSeed = (): number => Math.floor(Math.random() * 1e9);

function Stat({ label, value, tone }: { label: string; value: number; tone?: string }) {
  return (
    <div className={`rounded-lg p-2 text-center ${tone ?? "bg-surface-muted"}`}>
      <div className="text-lg font-bold text-foreground">{value.toLocaleString()}</div>
      <div className="text-xs text-muted">{label}</div>
    </div>
  );
}

function GoldContent() {
  const t = useTranslations("gold");
  const tc = useTranslations("common");
  const tt = useTranslations("trash");
  const ts = useTranslations("searches");
  const ta = useTranslations("articles");
  const tp = useTranslations("project");
  const locale = useLocale();
  const errText = useApiError();
  const router = useRouter();
  const projectId = useParams<{ id: string }>().id;
  const searchId = useSearchId(projectId);
  const { searches } = useSearches(projectId, searchId);
  const current = currentSearch(searches, searchId);
  // S1 (spec R2): a corpus-less project never calls search-scoped APIs.
  const noCorpora = searches !== null && searches.length === 0;

  const [gold, setGold] = useState<GoldArticle[] | null>(null);
  const { user } = useAuth();
  const role = user?.role;
  const [lead, setLead] = useState(false);
  // spec clarte-2 R3: the corpus size gates the page-level empty state
  const [articleCount, setArticleCount] = useState<number | null>(null);
  const [fields, setFields] = useState<SchemaField[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null); // "all" or the id of the current row
  // spec 2026-12-20-corbeille §5 : retrait direct (soft delete) + ligne d'undo
  // animée — le Modal de confirmation est retiré (corbeille 30 j = filet).
  const [undo, setUndo] = useState<{ id: string; title: string; index: number } | null>(null);
  // audit 2026-11-10 P2-12: page of the list (client-side, 50/page).
  const [page, setPage] = useState(1);
  // caveman-review 2026-11-10: after a delete `page` may exceed the new total — derive the
  // page to show (clamped), or the list is blank ("3 / 2", nothing to read).
  const safePage = gold ? Math.min(page, Math.max(1, Math.ceil(gold.length / GOLD_PAGE))) : page;
  // Blind sample (moved here from the old Questions tab): the whole blind/gold flow lives in Gold.
  const [blindN, setBlindN] = useState(DEFAULT_BLIND_N);
  const [blindBusy, setBlindBusy] = useState(false);

  const load = useCallback(() => {
    const read = (sid?: string) =>
      Promise.all([listGold(projectId, sid), getProject(projectId, sid)]).then(([g, p]) => {
        setFields(p.fields ?? []);
        setLead(isProjectLead(p, { role }));
        setGold(g);
        setArticleCount(p.article_count ?? null);
        setError(null);
      });
    return read(searchId)
      .catch((e) => {
        // The requested search may have been deleted (404): fall back to the default search.
        if (e instanceof ApiError && e.status === 404) return read(undefined);
        throw e;
      })
      .catch((e) => setError(errText(e)));
  }, [projectId, searchId, role, errText]);

  // Reset the dataset when the search changes (kept null while it reloads).
  const searchKey = `${projectId}:${searchId}`;
  const [prevSearchKey, setPrevSearchKey] = useState(searchKey);
  if (prevSearchKey !== searchKey) {
    setPrevSearchKey(searchKey);
    setGold(null);
    setPage(1);
    setUndo(null); // l'undo portait sur la recherche précédente
  }

  useEffect(() => {
    if (noCorpora) return;
    load();
  }, [load, noCorpora]);

  // S1 (spec R2): no corpus at all — the role comes from the project list, the article
  // count from the overview (the search-scoped load above would 404).
  useEffect(() => {
    if (!noCorpora) return;
    let active = true;
    getOverview(projectId)
      .then((o) => {
        if (active) setArticleCount(o.articles);
      })
      .catch(() => {});
    roleFromList(projectId)
      .then((r) => {
        if (active) setLead(r === "LEAD" || user?.role === "ADMIN");
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [noCorpora, projectId, user]);

  async function act(key: string, fn: () => Promise<unknown>) {
    setBusy(key);
    setError(null);
    setNote(null);
    try {
      await fn();
      await load();
    } catch (err) {
      setError(errText(err));
    } finally {
      setBusy(null);
    }
  }

  const addAll = () =>
    act("all", async () => {
      const r = await goldFromReviews(projectId, {}, searchId);
      setNote(t("addAllResult", r));
    });

  const refresh = (g: GoldArticle) =>
    act(g.id, () => goldFromReviews(projectId, { articleIds: [g.article_id!], refresh: true }, g.search_id ?? undefined));

  /** Retrait direct (soft delete, spec 2026-12-20 R1) : la ligne d'undo prend la
   * place de la référence ; « Annuler » restaure (R3, conflit R7 → message dédié). */
  const remove = async (g: GoldArticle) => {
    const index = (gold ?? []).findIndex((x) => x.id === g.id);
    setBusy(g.id);
    setError(null);
    setNote(null);
    try {
      await deleteGold(projectId, g.id);
      setUndo({ id: g.id, title: g.article_title ?? g.article_id ?? "", index });
      // le badge du menu corbeille de la navbar se resynchronise (spec §9)
      notifyTrashChanged({ type: "gold", source: "page" });
      await load();
    } catch (err) {
      setError(errText(err));
    } finally {
      setBusy(null);
    }
  };

  const undoRemove = async () => {
    if (!undo) return;
    setBusy(undo.id);
    setError(null);
    try {
      await restoreGold(projectId, undo.id);
      setUndo(null);
      notifyTrashChanged({ type: "gold", source: "page" });
      await load();
    } catch (err) {
      const detail = err instanceof Error ? err.message : "";
      setError(errorKey(detail) ? errText(err) : tt("restoreFailed"));
    } finally {
      setBusy(null);
    }
  };

  /** Creates a blind sample (a "blind" search) and opens the re-review. */
  async function handleBlind() {
    setBlindBusy(true);
    setError(null);
    try {
      const from = current && !current.is_default ? current.id : undefined;
      const s = await createSearch(projectId, {
        kind: "blind",
        selection: { from_search_id: from, sample_n: blindN, seed: newSeed() },
      });
      storeSearchId(projectId, s.id);
      notifySearchesChanged();
      router.push(withSearch(`/projects/${projectId}/annotate?queue=all`, s.id));
    } catch (err) {
      setError(errText(err));
      setBlindBusy(false);
    }
  }

  const answer = (v: unknown): string =>
    typeof v === "boolean" ? (v ? ta("yes") : ta("no")) : Array.isArray(v) ? v.join(", ") : String(v ?? "—");

  // S1 (spec R2): a corpus-less project — the overview's count + the role from the list.
  if (noCorpora) {
    if (articleCount === null) return <Skeleton rows={3} />;
    if (articleCount === 0) {
      return (
        <EmptyState
          title={tp("noCorpus")}
          action={
            lead ? (
              <Link href={`/projects/${projectId}/import`}>
                <Button size="sm">{tp("importCta")}</Button>
              </Link>
            ) : undefined
          }
        />
      );
    }
    return <CorporaEmpty projectId={projectId} articleCount={articleCount} isLead={lead} />;
  }

  if (error && !gold) return <ErrorBanner message={error} onRetry={() => void load()} />;
  if (!gold) return <Skeleton rows={3} />;
  // spec clarte-2 R3: no corpus → no gold can be built; the empty state replaces the tool
  if (articleCount === 0) {
    return (
      <EmptyState
        title={tp("noCorpus")}
        action={
          lead ? (
            <Link href={`/projects/${projectId}/import`}>
              <Button size="sm">{tp("importCta")}</Button>
            </Link>
          ) : undefined
        }
      />
    );
  }

  const relevant = gold.filter((g) => Number(g.ground_truth_json.confidence_score ?? 0) >= RELEVANT_AT).length;
  const bySource = (pred: (g: GoldArticle) => boolean) => gold.filter(pred).length;
  const initialId = searches?.find((s) => s.is_default)?.id;
  // Blind sample bounds: the current analysis's lot (no bound until the searches load).
  const blindMax = current?.lot_size ?? undefined;

  // Paginated slice of the list; the undo row is positioned inside it.
  const start = (safePage - 1) * GOLD_PAGE;
  const slice = gold.slice(start, safePage * GOLD_PAGE);

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-xl font-bold text-foreground">{t("title")}</h1>
        <Button loading={busy === "all"} onClick={() => void addAll()}>
          {t("addAll")}
        </Button>
      </div>
      <p className="text-sm text-muted">{t("intro")}</p>

      {error && <ErrorBanner message={error} />}
      {note && (
        <p className="rounded-lg bg-success/10 p-3 text-sm text-foreground" role="status">
          {note}
        </p>
      )}

      {lead ? (
        <Card title={ts("blindTitle")}>
          <p className="text-sm text-muted">{ts("blindIntro")}</p>
          <div className="mt-3 flex flex-wrap items-end gap-3">
            <Field label={ts("blindN")} hint={blindMax ? t("blindNHint", { n: blindMax }) : undefined}>
              <Input
                type="number"
                min={1}
                max={blindMax}
                value={blindN}
                onChange={(e) => setBlindN(Math.max(1, parseInt(e.target.value, 10) || 1))}
                className="w-28"
              />
            </Field>
            <Button variant="secondary" loading={blindBusy} onClick={() => void handleBlind()}>
              {ts("blindCreate")}
            </Button>
          </div>
        </Card>
      ) : (
        <p className="text-sm text-muted">{ts("leadOnly")}</p>
      )}

      {gold.length > 0 && (
        <Card title={t("countersTitle")}>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
            <Stat label={t("countTotal")} value={gold.length} />
            <Stat label={t("countRelevant")} value={relevant} tone="bg-success/10" />
            <Stat label={t("countNotRelevant")} value={gold.length - relevant} tone="bg-danger/10" />
            <Stat label={t("countValidated")} value={bySource((g) => g.source?.status === "VALIDATED")} />
            <Stat label={t("countCorrected")} value={bySource((g) => g.source?.status === "CORRECTED")} tone="bg-warning/10" />
            <Stat label={t("countBlind")} value={bySource((g) => !!g.source?.blind)} />
          </div>
          {gold.length < MIN_GOLD && (
            <p className="mt-3 rounded-lg bg-warning/10 p-3 text-sm text-foreground">
              ⚠ {t("fewWarning", { n: gold.length, min: MIN_GOLD })}
            </p>
          )}
        </Card>
      )}

      {gold.length === 0 && !undo ? (
        <EmptyState title={t("empty")} hint={t("emptyHint")} />
      ) : (
        <Card>
          <ul className="divide-y divide-border">
            {/* audit 2026-11-10 P2-12: client-side slice (50/page); stats above keep the total. */}
            {slice.map((g, i) => (
              <Fragment key={g.id}>
                {undo && undo.index - start === i && (
                  <li className="py-3">
                    <UndoRow
                      title={t("deleted")}
                      detail={undo.title}
                      busy={busy === undo.id}
                      onUndo={() => void undoRemove()}
                      undoLabel={tc("undo")}
                    />
                  </li>
                )}
                <li className="flex flex-col gap-2 py-3 sm:flex-row sm:items-center sm:justify-between">
                <div className="min-w-0">
                  <p className="text-sm font-medium text-foreground">{g.article_title ?? g.article_id}</p>
                  <p className="text-xs text-muted">
                    {fields.map((f) => `${f.label} : ${answer(g.ground_truth_json[f.key])}`).join(" · ")}
                  </p>
                  <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted">
                    {g.source ? (
                      <>
                        <span>
                          {t("reviewedBy", { name: g.source.by ?? "?" })}
                          {g.source.at ? ` · ${new Date(g.source.at).toLocaleDateString(locale)}` : ""}
                        </span>
                        {g.source.status && (
                          <Badge color={g.source.status === "CORRECTED" ? "yellow" : "green"}>
                            {t(`status_${g.source.status}`)}
                          </Badge>
                        )}
                        {g.source.blind && <Badge color="blue">{t("blindBadge")}</Badge>}
                      </>
                    ) : (
                      <Badge>{t("status_MANUAL")}</Badge>
                    )}
                    {g.stale && <Badge color="yellow">{t("staleBadge")}</Badge>}
                  </p>
                  {g.human_reviews && g.human_reviews.filter((r) => r.user_id !== user?.id).length > 0 && (
                    <p className="mt-1.5 flex flex-wrap items-center gap-1.5">
                      <span className="text-xs font-medium text-foreground">{t("humanReviews")} :</span>
                      {g.human_reviews
                        .filter((r) => r.user_id !== user?.id)
                        .map((r) => (
                          <span
                            key={r.user_id}
                            className="rounded-full bg-surface-muted px-2 py-0.5 text-xs text-muted"
                          >
                            {r.by ?? "?"} :{" "}
                            {fields.map((f) => answer((r.answers ?? {})[f.key])).filter(Boolean).join(" · ") || "—"}
                            {r.confidence != null && <> · {Math.round(r.confidence * 100)} %</>}
                          </span>
                        ))}
                    </p>
                  )}
                </div>
                <div className="flex shrink-0 flex-wrap items-center gap-2">
                  {g.stale && (
                    <Button size="sm" loading={busy === g.id} onClick={() => void refresh(g)}>
                      {t("update")}
                    </Button>
                  )}
                  {g.article_id && (
                    <Link
                      href={withSearch(
                        `/projects/${projectId}/annotate?article=${g.article_id}`,
                        g.search_id ?? initialId ?? searchId
                      )}
                      className="text-sm text-primary hover:underline"
                    >
                      {t("seeSource")}
                    </Link>
                  )}
                  {(lead || g.added_by === user?.id) && (
                    <Button size="sm" variant="danger" disabled={busy === g.id} onClick={() => void remove(g)}>
                      {t("remove")}
                    </Button>
                  )}
                </div>
                </li>
              </Fragment>
            ))}
            {/* référence retirée hors de la tranche courante (pagination / clamp) :
                la ligne d'undo ferme la liste */}
            {undo && undo.index - start >= slice.length && (
              <li className="py-3">
                <UndoRow
                  title={t("deleted")}
                  detail={undo.title}
                  busy={busy === undo.id}
                  onUndo={() => void undoRemove()}
                  undoLabel={tc("undo")}
                />
              </li>
            )}
          </ul>
        </Card>
      )}

      {gold.length > GOLD_PAGE && (
        <div className="flex items-center justify-between gap-2">
          <Button variant="secondary" size="sm" disabled={safePage <= 1} onClick={() => setPage((p) => p - 1)}>
            {tc("previous")}
          </Button>
          <span className="text-sm text-muted">
            {safePage} / {Math.ceil(gold.length / GOLD_PAGE)}
          </span>
          <Button
            variant="secondary"
            size="sm"
            disabled={safePage >= Math.ceil(gold.length / GOLD_PAGE)}
            onClick={() => setPage((p) => p + 1)}
          >
            {tc("next")}
          </Button>
        </div>
      )}
    </div>
  );
}

export default function GoldPage() {
  return (
    <RequireAuth>
      <GoldContent />
    </RequireAuth>
  );
}
