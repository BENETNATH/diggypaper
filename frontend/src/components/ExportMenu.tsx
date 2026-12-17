"use client";

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { useApiError } from "@/lib/errorMsg";
import {
  checkExportPdfs,
  crateDownloadUrl,
  CrateExport,
  exportPdfsUrl,
  getCrateExport,
  getProject,
  getXlsxExport,
  referencesUrl,
  startCrateExport,
  startXlsxExport,
  xlsxDownloadUrl,
  XlsxExportOpts,
} from "@/lib/api";
import { Menu, MenuItem, MenuNote, MenuSeparator } from "@/components/ui/Menu";
import { useAuth } from "@/lib/auth";
import { isProjectLead } from "@/lib/role";
import { useSearchId } from "@/lib/useSearch";

/**
 * Exports of the current search: references (RIS / BibTeX, following the list's filters) and, as
 * background tasks (tracked here + e-mail at the end), the tabular export (Excel / CSV / CSV.gz,
 * format + preset options) and the full RO-Crate corpus — the sync xlsx route stays for API
 * consumers, the menu no longer uses it (R9).
 */
export function ExportMenu({
  projectId,
  status,
  answers,
  text,
  fulltext,
}: {
  projectId: string;
  status?: string;
  answers?: Record<string, string>;
  text?: string;
  fulltext?: boolean;
}) {
  const t = useTranslations("articles");
  const apiError = useApiError();
  const searchId = useSearchId(projectId);
  const { user } = useAuth();
  const [lead, setLead] = useState(false);
  useEffect(() => {
    getProject(projectId).then((p) => setLead(isProjectLead(p, user))).catch(() => setLead(false));
  }, [projectId, user]);
  const [job, setJob] = useState<CrateExport | null>(null);
  const [xlsxJob, setXlsxJob] = useState<CrateExport | null>(null);
  // Clés de re-armement des boucles de polling : incrémentées à chaque tentative
  // planifiée (succès OU échec) pour qu'un fetch en échec ne tue plus la boucle.
  const [cratePollTick, setCratePollTick] = useState(0);
  const [xlsxPollTick, setXlsxPollTick] = useState(0);
  const [error, setError] = useState<string | null>(null);
  // Options tabulaires (spec 2026-12-17-export-tabulaire R10) : les défauts sont
  // le comportement actuel — rien de plus n'est envoyé tant que l'user ne change rien.
  const [format, setFormat] = useState<NonNullable<XlsxExportOpts["format"]>>("xlsx");
  const [preset, setPreset] = useState<NonNullable<XlsxExportOpts["preset"]>>("full");
  const [onlyPredicted, setOnlyPredicted] = useState(false);
  const filtered = Boolean(status) || fulltext != null || Boolean(text?.trim()) || Object.values(answers ?? {}).some((v) => v !== "");

  // On visit: fetch the current export states.
  useEffect(() => {
    let active = true;
    getCrateExport(projectId, searchId)
      .then((j) => {
        if (active) setJob(j);
      })
      .catch(() => {});
    getXlsxExport(projectId, searchId)
      .then((j) => {
        if (active) setXlsxJob(j);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [projectId, searchId]);

  const busy = job?.status === "PENDING" || job?.status === "RUNNING";
  const xlsxBusy = xlsxJob?.status === "PENDING" || xlsxJob?.status === "RUNNING";

  // While a job is in flight: re-poll every 3 s. A failed fetch does NOT stop the loop:
  // the poll tick increments on every attempt (success or failure) and is part of the
  // deps, so the effect always re-arms the next fetch while busy stays true; the last
  // known state stays displayed between failures (spec 2026-12-17-export-menu-polling §1).
  useEffect(() => {
    if (!busy) return;
    const id = setTimeout(() => {
      getCrateExport(projectId, searchId)
        .then(setJob)
        .catch(() => {})
        .finally(() => setCratePollTick((n) => n + 1));
    }, 3000);
    return () => clearTimeout(id);
  }, [busy, projectId, searchId, job, cratePollTick]);
  useEffect(() => {
    if (!xlsxBusy) return;
    const id = setTimeout(() => {
      getXlsxExport(projectId, searchId)
        .then(setXlsxJob)
        .catch(() => {})
        .finally(() => setXlsxPollTick((n) => n + 1));
    }, 3000);
    return () => clearTimeout(id);
  }, [xlsxBusy, projectId, searchId, xlsxJob, xlsxPollTick]);

  async function start() {
    setError(null);
    try {
      setJob(await startCrateExport(projectId, searchId));
    } catch (e) {
      setError(apiError(e));
    }
  }
  async function startXlsx() {
    setError(null);
    try {
      // Seules les options changées sont envoyées : un clic sans changement =
      // l'appel exact d'aujourd'hui (contrat actuel, R10).
      const opts: XlsxExportOpts = {};
      if (format !== "xlsx") opts.format = format;
      if (preset !== "full") opts.preset = preset;
      if (onlyPredicted) opts.include_unpredicted = false;
      if (Object.keys(opts).length) setXlsxJob(await startXlsxExport(projectId, searchId, opts));
      else setXlsxJob(await startXlsxExport(projectId, searchId));
    } catch (e) {
      setError(apiError(e));
    }
  }
  async function downloadPdfs() {
    setError(null);
    try {
      await checkExportPdfs(projectId, searchId);
    } catch (e) {
      setError(apiError(e));
      return;
    }
    const a = document.createElement("a");
    a.href = exportPdfsUrl(projectId, searchId);
    a.download = "";
    a.click();
  }
  const r = job?.result ?? {};
  const mb = r.size ? (r.size / 1048576).toFixed(1) : "?";
  const xr = xlsxJob?.result ?? {};
  const xmb = xr.size ? (xr.size / 1048576).toFixed(1) : "?";

  return (
    <Menu label={t("exportMenu")} busy={busy || xlsxBusy} closeOnClick={false}>
      <MenuItem onClick={() => void downloadPdfs()}>
        <span aria-hidden>⬇</span> {t("exportPdfs")}
      </MenuItem>
      <MenuItem href={referencesUrl(projectId, "ris", status, answers, searchId, text, fulltext)} download>
        <span aria-hidden>⬇</span> {t("exportRis")}
      </MenuItem>
      <MenuItem href={referencesUrl(projectId, "bib", status, answers, searchId, text, fulltext)} download>
        <span aria-hidden>⬇</span> {t("exportBib")}
      </MenuItem>
      {filtered && <MenuNote>{t("exportRefsFiltered")}</MenuNote>}
      <MenuSeparator />
      <MenuItem onClick={() => void startXlsx()} disabled={xlsxBusy}>
        <span aria-hidden>⬇</span> {format === "xlsx" ? t("exportXlsxAsync") : t("exportCsvAsync")}
      </MenuItem>
      <div className="space-y-1 px-3 py-1.5 text-xs text-muted">
        <label className="flex items-center justify-between gap-2">
          <span>{t("exportFormat")}</span>
          <select
            aria-label={t("exportFormat")}
            value={format}
            onChange={(e) => setFormat(e.target.value as NonNullable<XlsxExportOpts["format"]>)}
            className="rounded border border-border bg-surface px-1 py-0.5 text-xs text-foreground"
          >
            <option value="xlsx">{t("exportFormatXlsx")}</option>
            <option value="csv">{t("exportFormatCsv")}</option>
            <option value="csv.gz">{t("exportFormatCsvGz")}</option>
          </select>
        </label>
        <label className="flex items-center justify-between gap-2">
          <span>{t("exportPreset")}</span>
          <select
            aria-label={t("exportPreset")}
            value={preset}
            onChange={(e) => setPreset(e.target.value as NonNullable<XlsxExportOpts["preset"]>)}
            className="rounded border border-border bg-surface px-1 py-0.5 text-xs text-foreground"
          >
            <option value="full">{t("exportPresetFull")}</option>
            <option value="lite">{t("exportPresetLite")}</option>
          </select>
        </label>
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            checked={onlyPredicted}
            onChange={(e) => setOnlyPredicted(e.target.checked)}
          />
          <span>{t("exportOnlyPredicted")}</span>
        </label>
      </div>
      {xlsxBusy && (
        <MenuNote>
          <span role="status">
            {t("exportXlsxRunning", { done: xr.done ?? 0, total: xr.total ?? 0 })} {t("exportXlsxMail")}
          </span>
        </MenuNote>
      )}
      {xlsxJob?.status === "COMPLETED" && xlsxJob.download && (
        <MenuItem href={xlsxDownloadUrl(projectId, xlsxJob.id)} download>
          <span className="text-primary">⬇ {t("exportXlsxReady", { mb: xmb, articles: xr.articles ?? 0 })}</span>
        </MenuItem>
      )}
      {xlsxJob?.status === "FAILED" && <MenuNote><span className="text-danger">{t("exportXlsxFailed")}</span></MenuNote>}
      {lead && (
        <>
        <MenuItem onClick={() => void start()} disabled={busy}>
          <span aria-hidden>📦</span> {t("exportZip")}
        </MenuItem>
        <MenuNote>{t("exportZipHelp")}</MenuNote>
        {busy && (
          <MenuNote>
            <span role="status">
              {t("exportZipRunning", { done: r.done ?? 0, total: r.total ?? 0 })} {t("exportZipMail")}
            </span>
          </MenuNote>
        )}
        {job?.status === "COMPLETED" && job.download && (
          <MenuItem href={crateDownloadUrl(projectId, job.id)} download>
            <span className="text-primary">⬇ {t("exportZipReady", { mb, articles: r.articles ?? 0, pdf: r.pdf ?? 0 })}</span>
          </MenuItem>
        )}
        {job?.status === "FAILED" && <MenuNote><span className="text-danger">{t("exportZipFailed")}</span></MenuNote>}
        </>
      )}
      {error && <MenuNote><span className="text-danger">{error}</span></MenuNote>}
    </Menu>
  );
}
