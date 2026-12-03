"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { useApiError } from "@/lib/errorMsg";
import { errorDetail } from "@/lib/api";
import { Button } from "@/components/ui/Button";
import { ErrorBanner, ProgressBar } from "@/components/ui/Feedback";

/** A source connector manifest, as served by GET /api/v1/connectors. */
export interface ConnectorManifest {
  code: string;
  label: string;
  description: string;
  extensions: string[];
  accept?: string;
  help?: string;
}

/** Readable size of the selection footer (no i18n units: plain To/Mo). */
function humanSize(bytes: number): string {
  const mb = bytes / (1024 * 1024);
  return mb >= 1024 ? `${(mb / 1024).toFixed(1)} Go` : `${mb.toFixed(1)} Mo`;
}

/**
 * File-source imports (one card per connector registered on the backend):
 * multiple files are sent in ONE multipart POST
 * /projects/{id}/import-connector/{code}/batch (field ``files``) and imported
 * in list order by a single job (spec 2026-12-03-batch-connector-upload).
 * Progress of the import in the jobs banner of the page.
 */
export function ConnectorUpload({
  projectId,
  isLead,
  onStarted,
}: {
  projectId: string;
  /** Uploads are lead-only, like the .txt/.pdf documents. */
  isLead: boolean;
  onStarted: () => void;
}) {
  const t = useTranslations("import");
  const toError = useApiError();
  const [connectors, setConnectors] = useState<ConnectorManifest[] | null>(null);
  const [code, setCode] = useState<string>("");
  const [files, setFiles] = useState<File[]>([]);
  const [busy, setBusy] = useState(false);
  // null = indeterminate (body fully sent, waiting for the server 202);
  // 0..99 = percentage of the body actually sent over the wire.
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const resp = await fetch("/api/v1/connectors", { credentials: "same-origin" });
        if (!resp.ok) throw new Error(String(resp.status));
        const list: ConnectorManifest[] = await resp.json();
        if (cancelled) return;
        setConnectors(list);
        if (list.length > 0) setCode(list[0].code);
      } catch {
        if (!cancelled) setConnectors([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  if (connectors === null) return null; // still loading: render nothing yet
  if (connectors.length === 0) return null; // no connector registered on the backend

  const current = connectors.find((c) => c.code === code) ?? connectors[0];

  /** Multiple selection: the valid files (extension checked per file) are
   * APPENDED to the list, never replaced; the invalid ones are refused by
   * name in the banner, the valid ones stay (mockup note A). */
  function pick(list: FileList | null) {
    if (!list || list.length === 0) return;
    const accepted: File[] = [];
    const refused: string[] = [];
    for (const f of Array.from(list)) {
      const ok = (current.extensions || []).some((ext) =>
        f.name.toLowerCase().endsWith(ext)
      );
      if (ok) accepted.push(f);
      else refused.push(f.name);
    }
    setError(refused.length ? t("srcsWrongTypes", { names: refused.join(", ") }) : null);
    if (!accepted.length) return;
    setFiles((prev) => {
      // Re-picking an already-listed file does not duplicate it.
      const seen = new Set(prev.map((f) => `${f.name}:${f.size}`));
      return [...prev, ...accepted.filter((f) => !seen.has(`${f.name}:${f.size}`))];
    });
    if (inputRef.current) inputRef.current.value = "";
  }

  function removeAt(i: number) {
    setFiles((prev) => prev.filter((_, j) => j !== i));
  }

  /**
   * XHR (not fetch): only XMLHttpRequest reports the upload progress
   * (``upload.onprogress``). ONE multipart body, N parts under ``files``:
   * one transfer bar over the combined size (mockup note A).
   */
  function upload() {
    if (files.length === 0 || !current) return;
    setBusy(true);
    setError(null);
    setProgress(0);
    const xhr = new XMLHttpRequest();
    xhr.open(
      "POST",
      `/api/v1/projects/${projectId}/import-connector/${current.code}/batch`
    );
    const finish = () => {
      setBusy(false);
      setProgress(null);
    };
    const combined = files.reduce((s, f) => s + f.size, 0);
    xhr.upload.onprogress = (e) => {
      const total = e.total > 0 ? e.total : combined;
      setProgress(total ? Math.min(99, Math.round((e.loaded / total) * 100)) : null);
    };
    // Body fully sent: the server still has to write the parts to disk and
    // validate the headers before the 202 — the bar goes indeterminate.
    xhr.upload.onload = () => setProgress(null);
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        setFiles([]);
        finish();
        onStarted();
      } else {
        let msg = `HTTP ${xhr.status}`;
        try {
          const body = JSON.parse(xhr.responseText);
          const errs = (body as { errors?: unknown } | null)?.errors;
          if (Array.isArray(errs) && errs.length > 0) {
            // Batch 422 (R2): every refused file, with its reason.
            msg =
              t("srcsRefused", { count: errs.length }) +
              "\n" +
              (errs as { name: string; detail: string }[])
                .map((e) => `• ${e.name} — ${e.detail}`)
                .join("\n");
          } else {
            msg = errorDetail(body) ?? msg;
          }
        } catch {
          // non-JSON body: keep the status message
        }
        finish();
        setError(toError(new Error(msg)));
      }
    };
    xhr.onerror = () => {
      finish();
      setError(toError(new Error("Failed to fetch")));
    };
    const fd = new FormData();
    files.forEach((f) => fd.append("files", f));
    xhr.send(fd);
  }

  return (
    <div className="flex flex-col gap-3">
      <p className="text-sm text-muted">{t("srcsIntro")}</p>
      {error && <ErrorBanner message={error} />}
      {!isLead ? (
        <p className="text-sm text-muted">{t("docsLeadOnly")}</p>
      ) : (
        <>
          {connectors.length > 1 && (
            <label className="flex items-center gap-2 text-sm">
              {t("srcsSource")}
              <select
                value={current.code}
                onChange={(e) => {
                  setCode(e.target.value);
                  setFiles([]);
                }}
                className="rounded-md border border-border bg-surface px-2 py-1"
                aria-label={t("srcsSource")}
              >
                {connectors.map((c) => (
                  <option key={c.code} value={c.code}>
                    {c.label}
                  </option>
                ))}
              </select>
            </label>
          )}
          <div className="text-sm text-muted">{current.description}</div>
          <input
            ref={inputRef}
            type="file"
            multiple
            accept={current.accept || undefined}
            onChange={(e) => pick(e.target.files)}
            className="text-sm"
            aria-label={t("srcsPick")}
            disabled={busy}
          />
          {files.length > 0 && (
            <>
              <ul
                className="max-h-48 overflow-y-auto rounded-lg border border-border bg-surface text-sm"
                aria-label={t("srcsCount", { count: files.length })}
              >
                {files.map((f, i) => (
                  <li
                    key={`${f.name}:${i}`}
                    className="flex items-center gap-2 border-b border-border/40 px-2.5 py-1.5 last:border-b-0"
                  >
                    <span className="min-w-0 flex-1 truncate" title={f.name}>
                      {f.name}
                    </span>
                    <span className="shrink-0 text-xs text-muted">
                      {humanSize(f.size)}
                    </span>
                    <button
                      type="button"
                      onClick={() => removeAt(i)}
                      className="shrink-0 rounded px-1.5 text-muted hover:text-danger"
                      aria-label={t("srcsRemove", { name: f.name })}
                    >
                      ×
                    </button>
                  </li>
                ))}
              </ul>
              <p className="text-xs text-muted">
                {t("srcsCount", { count: files.length })} ·{" "}
                {humanSize(files.reduce((s, f) => s + f.size, 0))}
              </p>
            </>
          )}
          <Button onClick={upload} disabled={files.length === 0 || busy}>
            {busy ? t("srcsUploading") : t("srcsRun", { count: files.length })}
          </Button>
          {busy && (
            <ProgressBar
              value={progress}
              label={
                progress === null
                  ? t("phasePending")
                  : t("srcsUploadingProgress", { pct: progress })
              }
            />
          )}
          {current.help && <p className="text-xs text-muted">{current.help}</p>}
        </>
      )}
    </div>
  );
}
