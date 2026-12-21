"use client";

import { useEffect, useRef } from "react";
import { TrashItem } from "@/lib/api";

/** Pattern maison `useSearch.ts` (SEARCHES_EVENT) : un événement window pour
 *  resynchroniser les composants montés ailleurs (menu corbeille de la navbar,
 *  page courante) — spec 2026-12-20-corbeille §9 (plus de reloadToken hôte). */
const TRASH_EVENT = "diggy:trash";

/** Nom de l'événement window (exporté pour les tests du contrat émetteur/écouteur). */
export const TRASH_EVENT_NAME = TRASH_EVENT;

/** Ce qui a changé dans la corbeille commune : `type` = l'entité concernée,
 *  `source` = qui l'a déplacée — "page" (suppression / annulation de la page
 *  courante) ou "navbar" (restauration depuis le menu corbeille). */
export interface TrashChange {
  type: TrashItem["type"];
  source: "page" | "navbar";
  /** Display name of the deleted item (spec 2026-12-21-corbeille R2) — carried
   *  by deletion announcements so the trash icon can pop + announce it.
   *  Optional: emitters without a name (panel restore) stay valid. */
  label?: string;
}

/** Annonce un changement de la corbeille aux abonnés montés. */
export function notifyTrashChanged(change: TrashChange): void {
  window.dispatchEvent(new CustomEvent<TrashChange>(TRASH_EVENT, { detail: change }));
}

/** S'abonne aux changements de corbeille filtrés par `want`. Identités de
 *  `want`/`handler` libres (ref mise à jour dans un effet : pas de
 *  ré-abonnement à chaque rendu, pas de closure obsolète). Le handler reçoit
 *  le détail de l'événement (spec 2026-12-21-corbeille R3 : le pop de
 *  l'icône a besoin de `source`/`label`). */
export function useTrashChanged(want: (c: TrashChange) => boolean, handler: (c: TrashChange) => void): void {
  const ref = useRef({ want, handler });
  useEffect(() => {
    ref.current = { want, handler };
  });
  useEffect(() => {
    const on = (e: Event) => {
      const detail = (e as CustomEvent<TrashChange>).detail;
      if (detail && ref.current.want(detail)) ref.current.handler(detail);
    };
    window.addEventListener(TRASH_EVENT, on);
    return () => window.removeEventListener(TRASH_EVENT, on);
  }, []);
}