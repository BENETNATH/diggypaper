"use client";

import { Button } from "@/components/ui/Button";
import { prefersReducedMotion } from "@/lib/motion";

/**
 * Ligne d'annulation inline (spec 2026-12-20-corbeille R10) : apparaît À LA PLACE
 * de l'élément supprimé, dans la liste — pas de toast viewport. Persists jusqu'à
 * « Annuler » ou au rechargement de page (la corbeille fait le filet).
 * role=status (annonce SR polie). Animation d'entrée + glow, désactivée sous
 * prefers-reduced-motion (la classe n'est pas ajoutée ; le bloc global de
 * globals.css neutralise toute animation en plus).
 * Component partagé : veilles, modèles, gold, benchmarks — même rendu.
 */
export function UndoRow({
  title,
  detail,
  busy,
  onUndo,
  undoLabel,
}: {
  title: string;
  detail?: string;
  busy: boolean;
  onUndo: () => void;
  undoLabel: string;
}) {
  return (
    <div
      role="status"
      className={`undo-tint flex items-center justify-between gap-3.5 rounded-lg p-3 ${
        prefersReducedMotion() ? "" : "undo-row-in"
      }`}
    >
      <span className="min-w-0">
        <span className="block text-sm font-semibold text-foreground">{title}</span>
        {detail && (
          <span className="mt-0.5 block truncate text-xs text-muted" title={detail}>
            {detail}
          </span>
        )}
      </span>
      <Button size="sm" loading={busy} onClick={onUndo} className="shrink-0">
        {undoLabel}
      </Button>
    </div>
  );
}