"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { useApiError } from "@/lib/errorMsg";
import { Button } from "@/components/ui/Button";
import { ErrorBanner } from "@/components/ui/Feedback";

/** A source connector manifest, as served by GET /api/v1/connectors. */
export interface ConnectorManifest {
  code: string;
  label: string;
  description: string;
  extensions: string[];
  accept?: string;
  help?: string;
}

/**
 * File-source imports (one dropzone per connector registered on the backend):
 * the file is streamed to POST /projects/{id}/import-connector/{code} and the
 * import runs in the background (progress in the jobs banner of the page).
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
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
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

  function pick(f: File | undefined) {
    setError(null);
    if (!f) return;
    const ok = (current.extensions || []).some(
      (ext) => f.name.toLowerCase().endsWith(ext)
    );
    if (!ok) {
      setFile(null);
      setError(t("srcsWrongType", { name: f.name }));
      return;
    }
    setFile(f);
  }

  async function upload() {
    if (!file || !current) return;
    setBusy(true);
    setError(null);
    try {
      const resp = await fetch(
        `/api/v1/projects/${projectId}/import-connector/${current.code}`,
        {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/octet-stream" },
          body: file,
        }
      );
      if (!resp.ok) {
        const body = await resp.json().catch(() => null);
        throw new Error(body?.detail ?? `HTTP ${resp.status}`);
      }
      setFile(null);
      if (inputRef.current) inputRef.current.value = "";
      onStarted();
    } catch (e) {
      setError(toError(e));
    } finally {
      setBusy(false);
    }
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
                  setFile(null);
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
          <div className="flex flex-wrap items-center gap-3">
            <input
              ref={inputRef}
              type="file"
              accept={current.accept || undefined}
              onChange={(e) => pick(e.target.files?.[0])}
              className="text-sm"
              aria-label={t("srcsPick")}
            />
            <Button onClick={upload} disabled={!file || busy}>
              {busy ? t("srcsUploading") : t("srcsRun")}
            </Button>
          </div>
          {current.help && <p className="text-xs text-muted">{current.help}</p>}
        </>
      )}
    </div>
  );
}
