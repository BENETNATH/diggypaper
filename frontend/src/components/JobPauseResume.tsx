"use client";

import { useTranslations } from "next-intl";
import { Button } from "@/components/ui/Button";

/**
 * Pause / Resume buttons of a job card (spec 2026-12-08-pause-reprise-jobs).
 * Lead only; nothing is shown for finished jobs (PENDING/RUNNING → Pause,
 * PAUSED → Resume). The backend enforces the same rule (403/409).
 */
export function JobPauseResume({
  status,
  isLead,
  busy = false,
  onPause,
  onResume,
}: {
  status: string;
  isLead: boolean;
  busy?: boolean;
  onPause: () => void;
  onResume: () => void;
}) {
  const tj = useTranslations("jobs");
  if (!isLead) return null;
  if (status === "PENDING" || status === "RUNNING") {
    return (
      <Button size="sm" variant="secondary" loading={busy} onClick={onPause}>
        {tj("pause")}
      </Button>
    );
  }
  if (status === "PAUSED") {
    return (
      <Button size="sm" variant="secondary" loading={busy} onClick={onResume}>
        {tj("resume")}
      </Button>
    );
  }
  return null;
}