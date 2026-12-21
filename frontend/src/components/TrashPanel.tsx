"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
import { prefersReducedMotion } from "@/lib/motion";
import { notifyTrashChanged, useTrashChanged } from "@/lib/trashEvents";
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

function RestoreIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
      <path d="M21 3v5h-5" />
    </svg>
  );
}

/**
 * Corbeille commune — icône de la navbar (spec 2026-12-20-corbeille §9, maquette
 * validée 2026-12-20-corbeille-navbar) : bouton icône poubelle + badge compteur
 * (caché si 0, monté par le TopBar à gauche du LanguageSwitcher), déroulé ancré
 * dessous contenant le panneau validé — note 30 jours, filtre de recherche
 * CLIENT-SIDE (R6), sections dynamiques par type, items « Supprimé par X · date »
 * + Restaurer. Replié par défaut (R11) ; fermeture Échap + clic extérieur ;
 * focus → recherche à l'ouverture, au bouton à la fermeture.
 *
 * Le restore projet (veilles/gold/benchmarks) utilise le `projectId` d'origine
 * de l'item — PLUS de repli page hôte (§9) ; un projectId null (cas théorique
 * legacy) → l'erreur existante restoreFailed, sans appel. Après un restore,
 * l'événement window resynchronise ce menu et la page courante (§9 — remplace
 * le reloadToken hôte).
 */
export function TrashPanel() {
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
  // spec 2026-12-21-corbeille R3/R4 : pop one-shot de l'icône + annonce sr-only
  // à chaque suppression annoncée par une page (source "page").
  const [movedLabel, setMovedLabel] = useState<string | null>(null);
  const popTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const announceTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);

  const reload = useCallback(() => {
    listTrash()
      .then((list) => {
        setItems(list);
        setError(null);
      })
      .catch((e) => setError(toError(e)));
  }, [toError]);

  useEffect(() => {
    reload();
  }, [reload]);

  // Une suppression / annulation sur une page, ou un restore depuis ce menu,
  // resynchronise badge + items (le menu émet aussi : son écouteur recharge).
  // En plus, une suppression annoncée par une page (source "page" — après R1 des
  // pages, plus d'événement "page" pour l'undo : c'est la suppression) poppe
  // l'icône (~350 ms one-shot, classe retirée à ~400 ms) et annonce le nom
  // (R3/R4) ; le restore du panneau (source "navbar") ne poppe pas.
  useTrashChanged(() => true, (c) => {
    reload();
    if (c.source !== "page") return;
    if (c.label) {
      setMovedLabel(c.label);
      if (announceTimer.current) clearTimeout(announceTimer.current);
      // clear ~1 s later so the same label can be announced again (R4)
      announceTimer.current = setTimeout(() => setMovedLabel(null), 1000);
    }
    if (prefersReducedMotion()) return; // aucune classe (R3) — le badge suit le reload
    const el = buttonRef.current;
    if (!el) return;
    el.classList.remove("trash-pop");
    void el.offsetWidth; // reflow: a second deletion restarts the one-shot animation
    el.classList.add("trash-pop");
    if (popTimer.current) clearTimeout(popTimer.current);
    popTimer.current = setTimeout(() => el.classList.remove("trash-pop"), 400);
  });

  // R6 : filtre client-side — libellé + « supprimé par », sous-chaîne
  // insensible à la casse. Les compteurs (section + badge global) suivent le visible.
  const q = query.trim().toLowerCase();
  const visible = useMemo(() => {
    const all = items ?? [];
    if (!q) return all;
    return all.filter((it) =>
      `${it.label} ${it.deletedBy ?? ""}`.toLowerCase().includes(q)
    );
  }, [items, q]);

  const close = useCallback(() => {
    setOpen(false);
    buttonRef.current?.focus(); // §9 : le focus revient au bouton à la fermeture
  }, []);

  // Fermeture Échap + clic extérieur (norme maison Menu.tsx : mousedown/keydown).
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) close();
    };
    const esc = (e: KeyboardEvent) => e.key === "Escape" && close();
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", esc);
    };
  }, [open, close]);

  // §9 : à l'ouverture le focus va au champ de recherche ; s'il n'est pas monté
  // (corbeille vide / en chargement) le focus reste au bouton (déjà le cas).
  useEffect(() => {
    if (open) searchRef.current?.focus();
  }, [open]);

  async function restore(item: TrashItem) {
    const key = `${item.type}:${item.id}`;
    setBusy(key);
    setError(null);
    try {
      // §9 : le scope est le projet d'ORIGINE de l'item (plus de repli hôte) ;
      // les modèles n'ont pas besoin de scope ; un projectId null (cas théorique
      // gold/benchmark legacy) → l'erreur existante, sans appel.
      if (item.type === "models") {
        await restoreModel(item.id);
      } else if (item.projectId === null) {
        setError(t("restoreFailed"));
        return;
      } else if (item.type === "watches") {
        await restoreWatch(item.projectId, item.id);
      } else if (item.type === "gold") {
        await restoreGold(item.projectId, item.id);
      } else {
        await restoreBenchmark(item.projectId, item.id);
      }
      // ce menu (via son écouteur) + la page courante se resynchronisent
      notifyTrashChanged({ type: item.type, source: "navbar" });
    } catch (err) {
      const detail = err instanceof Error ? err.message : "";
      setError(errorKey(detail) ? toError(err) : t("restoreFailed"));
    } finally {
      setBusy(null);
    }
  }

  // Badge + label dynamiques : le compteur suit le visible (R6), le badge est
  // caché à 0 (§9). Clé plate iconCount (pluriel ICU imbriqué, cf. §9bis) + iconEmpty.
  const count = visible.length;
  const label = count === 0 ? t("iconEmpty") : t("iconCount", { count });

  return (
    <div className="relative" ref={rootRef}>
      <button
        type="button"
        ref={buttonRef}
        aria-expanded={open}
        aria-controls="trash-menu"
        aria-label={label}
        title={label}
        onClick={() => (open ? close() : setOpen(true))}
        className={`relative inline-flex h-9 w-9 items-center justify-center rounded-lg transition-colors duration-fast ease-out focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus ${
          open
            ? "bg-surface-muted text-foreground"
            : "text-muted hover:bg-surface-muted hover:text-foreground"
        }`}
      >
        <TrashIcon />
        {count > 0 && (
          <span
            aria-hidden
            className="absolute top-[-3px] right-[-5px] flex h-[17px] min-w-[17px] items-center justify-center rounded-full border-2 border-surface bg-primary px-1 text-[10.5px] leading-none font-bold text-primary-foreground"
          >
            {count}
          </span>
        )}
      </button>

      {/* SR-only announcement of the deletion (spec 2026-12-21-corbeille R4) —
          the region stays mounted so aria-live catches it; the label is cleared
          ~1 s later so a repeated deletion re-announces. */}
      <span aria-live="polite" className="sr-only">
        {movedLabel ? t("movedToTrash", { label: movedLabel }) : ""}
      </span>

      {open && (
        <div
          id="trash-menu"
          role="region"
          aria-label={t("title")}
          aria-live="polite"
          className="trash-panel-in absolute top-full right-0 z-50 mt-2 max-h-[70vh] w-[440px] max-w-[calc(100vw_-_24px)] overflow-y-auto rounded-xl border border-border bg-surface p-1.5 shadow-lg"
        >
          <p className="mx-2 mt-2 text-xs text-muted">{t("hint")}</p>
          {error && (
            <p role="alert" className="mx-2 mt-2 text-sm text-danger">
              {error}
            </p>
          )}
          {items === null ? (
            error ? null : (
              <p className="mx-2 my-3 text-sm text-muted">{tl("loading")}</p>
            )
          ) : items.length === 0 ? (
            <p className="mx-2 my-3.5 text-sm text-muted">{t("empty")}</p>
          ) : (
            <>
              <div className="mx-2 mt-2.5 flex items-center gap-2 rounded-lg border border-border bg-surface px-2.5 transition-colors duration-fast ease-out focus-within:border-primary">
                <span className="shrink-0 text-muted">
                  <SearchIcon />
                </span>
                <input
                  ref={searchRef}
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder={t("searchPlaceholder")}
                  aria-label={t("searchLabel")}
                  title={t("searchLabel")}
                  className="min-w-0 flex-1 border-0 bg-transparent py-2 text-sm text-foreground outline-none placeholder:text-muted"
                />
              </div>
              {visible.length === 0 ? (
                // la recherche reste saisissable pour effacer le filtre (maquette §9)
                <p className="mx-2 my-3 text-sm text-muted">{t("noResult")}</p>
              ) : (
                TYPES.map((type) => {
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
                })
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}