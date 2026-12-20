"use client";

import { useEffect, useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import {
  TrashItem,
  errorKey,
  listTrash,
  restoreBenchmark,
  restoreGold,
  restoreModel,
  restoreWatch,
} from "@/lib/api";
import { useApiError } from "@/lib/errorMsg";
import { Button } from "@/components/ui/Button";

/** Section order (spec §4) — a section renders only when its type has items.
 *  Clés plates (convention i18n 2 niveaux — type Messages de source.test.ts). */
const SECTIONS = {
  watches: "sectionWatches",
  models: "sectionModels",
  gold: "sectionGold",
  benchmarks: "sectionBenchmarks",
} as const;
const TYPES = Object.keys(SECTIONS) as (keyof typeof SECTIONS)[];

/* Icônes : norme app existante (watches/page.tsx, ProjectCard.tsx) — svg 16
   viewBox 24, stroke currentColor 2 round, aria-hidden ; le porteur a
   aria-label/title ou un texte visible. */

function TrashIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d="M3 6h18" />
      <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" />
      <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
      <line x1="10" y1="11" x2="10" y2="17" />
      <line x1="14" y1="11" x2="14" y2="17" />
    </svg>
  );
}

function SearchIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <circle cx="11" cy="11" r="8" />
      <path d="m21 21-4.3-4.3" />
    </svg>
  );
}

function ChevronIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d="m9 18 6-6-6-6" />
    </svg>
  );
}

function RestoreIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
      <path d="M21 3v5h-5" />
    </svg>
  );
}

/**
 * Panneau « Corbeille » commune (spec 2026-12-20-corbeille §4, maquette validée) :
 * barre repliée par défaut (R11) avec badge = éléments accessibles, sections
 * dynamiques par type, items « Supprimé par X · date » + Restaurer, filtre de
 * recherche CLIENT-SIDE (R6 — libellé + auteur, sections vides masquées,
 * compteurs resynchronisés, message « aucun résultat »).
 *
 * Le restore projet (veilles/gold/benchmarks) utilise le `projectId` d'origine
 * de l'item (projet source) ; un projectId null (legacy) replie sur la page hôte.
 */
export function TrashPanel({
  projectId,
  reloadToken = 0,
  onRestored,
}: {
  /** Project scope of the host page — used by the project-scoped restores. */
  projectId: string;
  /** Increment to force a re-read (host page deleted/restored something). */
  reloadToken?: number;
  /** Called after a successful restore: the host page reloads its own list. */
  onRestored?: () => void;
}) {
  const t = useTranslations("trash");
  // « Restaurer » : clé générique réutilisée du namespace watches (spec §6).
  const tw = useTranslations("watches");
  const tl = useTranslations("common");
  const toError = useApiError();
  const [items, setItems] = useState<TrashItem[] | null>(null);
  const [open, setOpen] = useState(false); // R11 : replié par défaut
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listTrash()
      .then((list) => {
        setItems(list);
        setError(null);
      })
      .catch((e) => setError(toError(e)));
  }, [reloadToken, toError]);

  // R6 : filtre client-side — libellé + « supprimé par », sous-chaîne
  // insensible à la casse. Les compteurs (section + global) suivent le visible.
  const q = query.trim().toLowerCase();
  const visible = useMemo(() => {
    const all = items ?? [];
    if (!q) return all;
    return all.filter((it) =>
      `${it.label} ${it.deletedBy ?? ""}`.toLowerCase().includes(q)
    );
  }, [items, q]);

  async function restore(item: TrashItem) {
    const key = `${item.type}:${item.id}`;
    setBusy(key);
    setError(null);
    try {
      // Restore cross-projet : le projet d'origine de l'item prime sur la page
      // hôte ; projectId null (legacy) → repli hôte. Modèles non projetés.
      const scope = item.projectId ?? projectId;
      if (item.type === "models") await restoreModel(item.id);
      else if (item.type === "watches") await restoreWatch(scope, item.id);
      else if (item.type === "gold") await restoreGold(scope, item.id);
      else await restoreBenchmark(scope, item.id);
      onRestored?.(); // la liste de la page courante se recharge
      setItems(await listTrash()); // le panneau se resynchronise
    } catch (err) {
      const detail = err instanceof Error ? err.message : "";
      setError(errorKey(detail) ? toError(err) : t("restoreFailed"));
    } finally {
      setBusy(null);
    }
  }

  return (
    <section
      aria-label={t("title")}
      className="overflow-hidden rounded-xl border border-border bg-surface"
    >
      <button
        type="button"
        aria-expanded={open}
        aria-controls="trash-panel-body"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2.5 px-4 py-3 text-left text-[15px] font-semibold text-foreground transition-colors duration-fast ease-out hover:bg-surface-muted"
      >
        <span className="text-muted">
          <TrashIcon />
        </span>
        <span>{t("title")}</span>
        <span className="ml-auto inline-flex h-6 min-w-6 items-center justify-center rounded-full bg-surface-muted px-1.5 text-xs font-semibold text-muted-foreground">
          {visible.length}
        </span>
        <span
          className={`text-muted transition-transform duration-base ease-out ${open ? "rotate-90" : ""}`}
        >
          <ChevronIcon />
        </span>
      </button>

      {open && (
        <div
          id="trash-panel-body"
          role="region"
          aria-live="polite"
          className="border-t border-border px-2 pb-2.5 pt-1"
        >
          <p className="mx-2 mt-2.5 text-xs text-muted">{t("hint")}</p>
          {error && (
            <p role="alert" className="mx-2 mt-2 text-sm text-danger">
              {error}
            </p>
          )}
          {items === null ? (
            error ? null : (
              <p className="mx-2 my-3 text-sm text-muted">{tl("loading")}</p>
            )
          ) : (items ?? []).length === 0 ? (
            <p className="mx-2 my-3.5 text-sm text-muted">{t("empty")}</p>
          ) : visible.length === 0 ? (
            <p className="mx-2 my-3 text-sm text-muted">{t("noResult")}</p>
          ) : (
            <>
              <div className="mx-2 mt-2.5 flex items-center gap-2 rounded-lg border border-border bg-surface px-2.5 transition-colors duration-fast ease-out focus-within:border-primary">
                <span className="shrink-0 text-muted">
                  <SearchIcon />
                </span>
                <input
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder={t("searchPlaceholder")}
                  aria-label={t("searchLabel")}
                  title={t("searchLabel")}
                  className="min-w-0 flex-1 border-0 bg-transparent py-2 text-sm text-foreground outline-none placeholder:text-muted"
                />
              </div>
              {TYPES.map((type) => {
                const its = visible.filter((it) => it.type === type);
                if (its.length === 0) return null; // R6 : section vide masquée
                return (
                  <div key={type} className="my-1.5">
                    <h3 className="flex items-center gap-2 px-2 py-2 text-xs font-bold uppercase tracking-wide text-muted-foreground">
                      <span>{t(SECTIONS[type])}</span>
                      <span className="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-surface-muted px-1.5 text-[11px] font-semibold">
                        {its.length}
                      </span>
                    </h3>
                    <ul className="flex flex-col gap-1">
                      {its.map((it) => {
                        const key = `${it.type}:${it.id}`;
                        return (
                          <li
                            key={key}
                            className="flex items-center justify-between gap-3.5 rounded-lg border border-border border-l-[3px] border-l-muted bg-surface py-2.5 pl-3 pr-2"
                          >
                            <span className="min-w-0">
                              <span
                                className="block truncate text-sm font-medium text-foreground"
                                title={it.label}
                              >
                                {it.label}
                              </span>
                              <span className="mt-0.5 block text-xs text-muted">
                                {it.deletedBy && (
                                  <>
                                    {t("deletedBy")}{" "}
                                    <span className="font-semibold text-muted-foreground">
                                      {it.deletedBy}
                                    </span>
                                    {it.deletedAt ? " ·" : ""}
                                  </>
                                )}
                                {it.deletedAt && ` ${new Date(it.deletedAt).toLocaleString()}`}
                              </span>
                            </span>
                            <Button
                              size="sm"
                              variant="secondary"
                              disabled={busy === key}
                              onClick={() => void restore(it)}
                              className="shrink-0"
                            >
                              <span aria-hidden>
                                <RestoreIcon />
                              </span>
                              {tw("restore")}
                            </Button>
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                );
              })}
            </>
          )}
        </div>
      )}
    </section>
  );
}