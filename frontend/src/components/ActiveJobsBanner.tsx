"use client";

import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { ActiveProjectJob, getActiveProjectJobs } from "@/lib/api";
import { usePolling } from "@/components/ui/usePolling";

const POLL_MS = 5000;

/**
 * §1 — The project's in-progress jobs (imports / analyses / benchmarks), at the
 * top of the project page. Re-fetched every 5 s while a job is running;
 * hidden when nothing is active.
 */
export function ActiveJobsBanner({ projectId }: { projectId: string }) {
  const t = useTranslations("activity");
  const { data } = usePolling(
    () => getActiveProjectJobs(projectId),
    POLL_MS,
    (d) => d.jobs.length === 0
  );
  const jobs = data?.jobs;
  if (!jobs || jobs.length === 0) return null;

  return (
    <section
      data-testid="active-jobs"
      aria-label={t("activeJobs")}
      className="rounded-lg bg-primary/5 p-3"
    >
      <ActiveJobsList jobs={jobs} projectId={projectId} />
    </section>
  );
}

function ActiveJobsList({ jobs, projectId }: { jobs: ActiveProjectJob[]; projectId: string }) {
  const t = useTranslations("activity");
  const tj = useTranslations("jobs");
  const locale = useLocale();
  return (
    <>
      <h2 className="text-sm font-semibold text-foreground">{t("activeJobs")}</h2>
      <ul className="mt-2 flex flex-col gap-1.5">
        {jobs.map((j) => (
          <li key={j.id} className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-sm text-foreground">
            {/* audit 2026-11-10 P3-5: same « in progress » mark as GlobalJobsIndicator (pulse, audit 2026-11-23 F-6). */}
            <span className="relative flex h-2 w-2 shrink-0" aria-hidden>
              <span className="absolute inline-flex h-full w-full animate-pulse rounded-full bg-primary opacity-60 motion-reduce:animate-none" />
              <span className="relative inline-flex h-2 w-2 rounded-full bg-primary" />
            </span>
            <span className="font-medium">{j.kind === "fulltext" ? tj("kind_fulltext") : t(j.kind)}</span>
            {j.detail && (
              <code className="max-w-full truncate text-xs text-muted" title={j.detail}>
                {j.detail}
              </code>
            )}
            {/* spec 2026-12-03-batch R5: connector batch job — the current file's
            position on its own line above the per-file bar (no banner rework:
            the row already flex-wraps). */}
            {j.progress && typeof j.progress.file_index === "number" && (
              <span
                className="basis-full min-w-0 truncate text-xs text-muted"
                title={j.progress.file_name}
              >
                {t("fileOf", {
                  index: j.progress.file_index,
                  count: j.progress.file_count ?? "?",
                  name: j.progress.file_name ?? "",
                })}
              </span>
            )}
            {/* spec clarte-1 R4: mini progress bar done/total per row */}
            {j.progress && j.progress.total > 0 && (
              <span className="flex items-center gap-1.5">
                <span
                  role="progressbar"
                  aria-valuenow={j.progress.done}
                  aria-valuemin={0}
                  aria-valuemax={j.progress.total}
                  className="h-1.5 w-16 overflow-hidden rounded-full bg-surface-muted"
                >
                  <span
                    className="block h-full rounded-full bg-primary"
                    style={{ width: `${Math.min(100, (j.progress.done / j.progress.total) * 100)}%` }}
                  />
                </span>
                <span className="text-xs tabular-nums text-muted">
                  {j.progress.done}/{j.progress.total}
                </span>
              </span>
            )}
            {j.models && j.models.length > 0 && (
              <span className="text-xs text-muted">{j.models.join(", ")}</span>
            )}
            <span className="text-xs text-muted">
              · {tj(`status_${j.status}`)}
              {j.started_at && <> · {new Date(j.started_at).toLocaleString(locale)}</>}
            </span>
            {(j.kind === "import" || j.kind === "fulltext") && (
              <Link
                href={`/projects/${projectId}/import`}
                className="text-xs text-primary hover:underline"
              >
                {t("open")}
              </Link>
            )}
            {j.kind === "analysis" && (
              <Link
                href={`/projects/${projectId}/inference${j.search_id ? `?search=${j.search_id}` : ""}`}
                className="text-xs text-primary hover:underline"
              >
                {t("open")}
              </Link>
            )}
            {j.kind === "benchmark" && (
              <Link
                href={`/projects/${projectId}/benchmarks`}
                className="text-xs text-primary hover:underline"
              >
                {t("open")}
              </Link>
            )}
          </li>
        ))}
      </ul>
    </>
  );
}
