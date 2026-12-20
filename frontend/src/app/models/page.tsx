"use client";

import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import {
  listModelsFull,
  deleteModel,
  restoreModel,
  errorKey,
  listOllama,
  pullOllama,
  getModelCapabilities,
  ModelCapabilities,
  registerOllama,
  testExternalModel,
  listExternalModels,
  testInstalledModel,
  addExternalModel,
  ModelInfo,
  OllamaModel,
  PullState,
} from "@/lib/api";
import { RequireAuth } from "@/components/RequireAuth";
import { ModelSharing } from "@/components/ModelSharing";
import { useAuth } from "@/lib/auth";
import { HfSearch } from "@/components/HfSearch";
import { Button } from "@/components/ui/Button";
import { Field, Input } from "@/components/ui/Field";
import { Card, Badge } from "@/components/ui/Card";
import { UndoRow } from "@/components/UndoRow";
import { modelErrorMessage } from "@/lib/modelError";
import { notifyTrashChanged } from "@/lib/trashEvents";
import { ErrorBanner, EmptyState, Skeleton, ProgressBar } from "@/components/ui/Feedback";

type Pull = PullState & { name?: string };

function ModelsContent() {
  const t = useTranslations("models");
  const tc = useTranslations("common");
  const tt = useTranslations("trash");
  const isAdmin = useAuth().user?.role === "ADMIN";
  // spec 2026-12-20-corbeille §5 : suppression directe (soft delete) + ligne
  // d'undo animée — le Modal de confirmation est retiré (la corbeille 30 j fait
  // le filet, comme pour les veilles).
  const [undo, setUndo] = useState<{ id: string; name: string; index: number } | null>(null);
  const [delBusy, setDelBusy] = useState(false);
  const [sharing, setSharing] = useState<string | null>(null);
  const [models, setModels] = useState<ModelInfo[] | null>(null);
  // spec 2026-12-04: active models on the server (S1 = models empty + total > 0).
  const [modelsTotal, setModelsTotal] = useState(0);
  const [detected, setDetected] = useState<OllamaModel[]>([]);
  const [pulls, setPulls] = useState<Record<string, Pull>>({});
  const [error, setError] = useState<string | null>(null);
  const [caps, setCaps] = useState<ModelCapabilities | null>(null);
  const [ext, setExt] = useState({ name: "", base_url: "", model: "", api_key: "" });
  const [extMsg, setExtMsg] = useState<{ ok: boolean; text: string } | null>(null);
  // The endpoint model picker (listExternalModels): the fetched ids + the selection.
  const [extList, setExtList] = useState<string[] | null>(null);
  const [extSelected, setExtSelected] = useState<Set<string>>(new Set());
  const [listing, setListing] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  // A listing request in flight must not populate the picker after the endpoint
  // (or key) has changed: the request id captured at call time is stale.
  const listReq = useRef(0);
  // "Test" result per installed model: "running" or {ok, error?}
  const [modelTests, setModelTests] = useState<Record<string, "running" | { ok: boolean; error?: string }>>({});

  const load = useCallback(async () => {
    try {
      const r = await listModelsFull();
      setModels(r.items);
      setModelsTotal(r.total);
    } catch (e) {
      setError(e instanceof Error ? modelErrorMessage(e.message, t) : "error");
    }
    getModelCapabilities().then(setCaps).catch(() => undefined);
    if (!isAdmin) return;
    try {
      const o = await listOllama();
      setDetected(o.items.filter((m) => !m.registered));
      setPulls(o.pulls);
    } catch {
      /* Ollama unreachable: the list of installed models stays usable */
    }
  }, [isAdmin, t]);

  useEffect(() => {
    void load();
  }, [load]);

  // A single tracking panel: we poll while a download is running.
  const running = Object.entries(pulls).filter(([, p]) => p.state === "running");
  const failed = Object.entries(pulls).filter(([, p]) => p.state === "error");
  // audit 2026-11-10 P3-4: the poll only re-reads listOllama (the pulls live there);
  // the models list + capabilities do not change mid-download (was 3 requests / 2 s).
  useEffect(() => {
    if (running.length === 0) return;
    const id = setInterval(async () => {
      try {
        const o = await listOllama();
        setDetected(o.items.filter((m) => !m.registered));
        setPulls(o.pulls);
      } catch {
        /* Ollama unreachable: the previous list stays, next tick retries */
      }
    }, 2000);
    return () => clearInterval(id);
  }, [running.length]);

  async function run(fn: () => Promise<unknown>) {
    setError(null);
    try {
      await fn();
      await load();
    } catch (e) {
      setError(e instanceof Error ? modelErrorMessage(e.message, t) : "error");
    }
  }

  /** Soft delete direct (spec 2026-12-20-corbeille R1) : la ligne d'undo prend la
   * place du modèle supprimé ; « Annuler » restaure (R3). */
  async function handleDelete(m: ModelInfo) {
    if (delBusy) return;
    const index = (models ?? []).findIndex((x) => x.id === m.id);
    setDelBusy(true);
    setError(null);
    try {
      await deleteModel(m.id);
      setUndo({ id: m.id, name: m.name, index });
      // le badge du menu corbeille de la navbar se resynchronise (spec §9)
      notifyTrashChanged({ type: "models", source: "page" });
      await load();
    } catch (e) {
      setError(e instanceof Error ? modelErrorMessage(e.message, t) : "error");
    } finally {
      setDelBusy(false);
    }
  }

  async function undoDelete() {
    if (!undo) return;
    setDelBusy(true);
    setError(null);
    try {
      await restoreModel(undo.id);
      setUndo(null);
      notifyTrashChanged({ type: "models", source: "page" });
      await load();
    } catch (e) {
      const detail = e instanceof Error ? e.message : "";
      setError(errorKey(detail) ? modelErrorMessage(detail, t) : tt("restoreFailed"));
    } finally {
      setDelBusy(false);
    }
  }

  async function testExt() {
    setExtMsg(null);
    try {
      const r = await testExternalModel(ext);
      setExtMsg({ ok: r.ok, text: r.ok ? t("extOk") : t("extFail", { error: modelErrorMessage(r.error ?? "?", t) }) });
    } catch (e) {
      setExtMsg({ ok: false, text: e instanceof Error ? modelErrorMessage(e.message, t) : "error" });
    }
  }

  async function listExt() {
    setExtMsg(null);
    setListing(true);
    const id = ++listReq.current;
    try {
      const r = await listExternalModels({ base_url: ext.base_url, api_key: ext.api_key || undefined });
      // The endpoint or key changed while this request was in flight: drop the
      // stale result instead of populating the picker for the new endpoint.
      if (id !== listReq.current) return;
      if (r.ok) {
        setExtList(r.models ?? []);
        setExtSelected(new Set(r.models ?? [])); // all selected by default
        if ((r.models ?? []).length === 0) setExtMsg({ ok: true, text: t("extListEmpty") });
      } else {
        setExtMsg({ ok: false, text: t("extListFail", { error: modelErrorMessage(r.error ?? "?", t) }) });
      }
    } catch (e) {
      if (id !== listReq.current) return;
      setExtMsg({ ok: false, text: e instanceof Error ? modelErrorMessage(e.message, t) : "error" });
    } finally {
      setListing(false);
    }
  }

  function toggleExtModel(model: string) {
    setExtSelected((s) => {
      const n = new Set(s);
      if (n.has(model)) n.delete(model);
      else n.add(model);
      return n;
    });
  }

  async function testInstalled(modelId: string) {
    setModelTests((s) => ({ ...s, [modelId]: "running" }));
    try {
      const r = await testInstalledModel(modelId);
      setModelTests((s) => ({ ...s, [modelId]: { ok: r.ok, error: r.error } }));
    } catch (e) {
      setModelTests((s) => ({
        ...s,
        [modelId]: { ok: false, error: e instanceof Error ? e.message : "error" },
      }));
    }
  }

  async function addExt(e: React.FormEvent) {
    e.preventDefault();
    if (submitting) return;
    setSubmitting(true);
    try {
      await run(async () => {
        if (extList !== null && extSelected.size > 0) {
          // the picker: one registry model per selection (name = the model id)
          for (const model of extSelected) {
            await addExternalModel({
              name: model,
              base_url: ext.base_url,
              model,
              api_key: ext.api_key || undefined,
            });
          }
          setExtList(null);
          setExtSelected(new Set());
        } else {
          await addExternalModel(ext);
        }
        setExt({ name: "", base_url: "", model: "", api_key: "" });
        setExtMsg({ ok: true, text: t("extAdded") });
      });
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h1 className="text-xl font-bold text-foreground">{t("title")}</h1>
        <p className="mt-1 text-sm text-muted">{isAdmin ? t("intro") : t("introUser")}</p>
      </div>

      {error && <ErrorBanner message={error} onRetry={() => void load()} />}

      {(running.length > 0 || failed.length > 0) && (
        <Card title={t("downloads")}>
          <div className="flex flex-col gap-3">
            {running.map(([k, p]) => (
              <ProgressBar
                key={k}
                value={p.total ? (p.completed / p.total) * 100 : null}
                label={`${p.name ?? k} — ${t("pulling")}`}
              />
            ))}
            {failed.map(([k, p]) => (
              <p key={k} className="rounded-lg bg-danger/10 p-2 text-sm text-danger">
                {p.name ?? k} : {/MLX/i.test(p.error ?? "") ? t("errMlx") : modelErrorMessage(p.error ?? "", t)}
              </p>
            ))}
          </div>
        </Card>
      )}

      <Card title={t("installedTitle")}>
        {models === null ? (
          <Skeleton rows={2} height="h-10" />
        ) : models.length === 0 && !undo && modelsTotal > 0 ? (
          // spec 2026-12-04: S1 — tested BEFORE the "detected" state: models exist on
          // the server, none is shared with this account (the add form stays below).
          <EmptyState title={t("emptyAccessTitle")} hint={t("emptyAccessHint")} />
        ) : models.length === 0 && !undo && detected.length === 0 ? (
          <EmptyState
            title={t("empty")}
            hint={caps?.ollama.mode === "off" ? t("emptyHintOff") : t("emptyHint")}
          />
        ) : (
          <ul className="divide-y divide-border">
            {models.map((m, i) => (
              <Fragment key={m.id}>
                {undo?.index === i && (
                  <li className="py-3">
                    <UndoRow
                      title={t("deleted")}
                      detail={undo.name}
                      busy={delBusy}
                      onUndo={() => void undoDelete()}
                      undoLabel={tc("undo")}
                    />
                  </li>
                )}
                <li className="flex flex-wrap items-center justify-between gap-3 py-3">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-medium text-foreground">{m.name}</span>
                      <Badge color={m.mine ? "green" : m.internal ? "blue" : "gray"}>
                        {m.mine ? t("ownMine") : m.internal ? t("internal") : t("external")}
                      </Badge>
                      {caps?.ollama.mode === "off" && m.backend_type === "OLLAMA" && (
                        <Badge color="gray">{t("offBadge")}</Badge>
                      )}
                    </div>
                    <div className="truncate font-mono text-xs text-muted">
                      {m.model_identifier}
                      {m.endpoint ? ` · ${m.endpoint}` : ""}
                      {m.ram_usage_mb ? ` · ${m.ram_usage_mb} MB` : ""}
                    </div>
                    {typeof modelTests[m.id] === "object" && (
                      (modelTests[m.id] as { ok: boolean; error?: string }).ok ? (
                        <div className="mt-1 text-xs font-medium text-success">
                          ✓ {t("testOk")}
                        </div>
                      ) : (
                        <div className="mt-1 text-xs font-medium text-danger">
                          ✗ {t("testError")} {modelErrorMessage((modelTests[m.id] as { error?: string }).error ?? "?", t)}
                        </div>
                      )
                    )}
                  </div>
                  {(isAdmin || m.mine) && (
                    <div className="flex shrink-0 gap-1">
                      <Button
                        size="sm"
                        variant="secondary"
                        disabled={modelTests[m.id] === "running"}
                        onClick={() => void testInstalled(m.id)}
                      >
                        {modelTests[m.id] === "running" ? t("testRunning") : t("testModel")}
                      </Button>
                      <Button
                        size="sm"
                        variant="secondary"
                        aria-expanded={sharing === m.id}
                        onClick={() => setSharing(sharing === m.id ? null : m.id)}
                      >
                        {sharing === m.id ? t("shareClose") : t("share")}
                      </Button>
                      <Button size="sm" variant="ghost" disabled={delBusy} onClick={() => void handleDelete(m)}>
                        {t("delete")}
                      </Button>
                    </div>
                  )}
                  {sharing === m.id && (
                    <div className="basis-full">
                      <ModelSharing modelId={m.id} />
                    </div>
                  )}
                </li>
              </Fragment>
            ))}
            {/* modèle supprimé en fin de liste : la ligne d'undo prend sa place */}
            {undo && undo.index >= models.length && (
              <li className="py-3">
                <UndoRow
                  title={t("deleted")}
                  detail={undo.name}
                  busy={delBusy}
                  onUndo={() => void undoDelete()}
                  undoLabel={tc("undo")}
                />
              </li>
            )}
            {detected.map((o) => (
              <li key={o.name} className="flex items-center justify-between gap-3 py-3">
                <div className="min-w-0">
                  <span className="font-mono text-sm">{o.name}</span>
                  <div className="text-xs text-muted">{t("detected")}</div>
                </div>
                <Button size="sm" variant="secondary" onClick={() => void run(() => registerOllama(o.name))}>
                  {t("useModel")}
                </Button>
              </li>
            ))}
          </ul>
        )}
      </Card>

      <Card title={t("addTitle")}>
        {/* The internal part (Ollama) only makes sense for the admin: the other users only see the external add.
            With OLLAMA_MODE=off it is hidden altogether: the hardware/recommendations are dead weight. */}
        {isAdmin && caps && caps.ollama.mode !== "off" && (
          <section>
            <h3 className="mb-2 text-sm font-semibold text-foreground">{t("addInternal")}</h3>
            <ul className="flex flex-col gap-2 text-sm">
              <li className="flex flex-wrap items-center gap-2">
                <Badge color={caps.ollama.reachable ? "green" : caps.ollama.configured ? "red" : "gray"}>
                  {caps.ollama.reachable ? t("svcUp") : caps.ollama.configured ? t("svcDown") : t("svcOff")}
                </Badge>
                <span className="font-medium text-foreground">{t("svcOllama")}</span>
                {!caps.ollama.reachable && (
                  <span className="text-xs text-muted">
                    {t("svcHow", { profile: "ollama" })}
                  </span>
                )}
              </li>
            </ul>
            <div className="mt-4 pt-3 text-sm">
              <p className="font-medium text-foreground">
                {t("hwTitle")} : {caps.hardware.cores} {t("hwCores")} · {caps.hardware.ram_gb} {t("hwRam")} ·{" "}
                {caps.hardware.gpu ? t("hwGpu") : t("hwNoGpu")}
                {caps.hardware.avx2 ? "" : ` · ${t("hwNoAvx2")}`}
              </p>
              {caps.recommendation.slow_cpu && <p className="mt-1 text-xs text-warning">{t("hwSlow")}</p>}
              <p className="mt-2 text-xs text-muted">{t(`hwProfile_${caps.recommendation.profile}`)}</p>
              <ul className="mt-2 flex flex-col gap-2">
                {caps.recommendation.models.map((m, i) => (
                  <li key={m.tag} className="flex flex-wrap items-center gap-2">
                    <code className="rounded bg-surface-muted px-1.5 py-0.5 text-xs">{m.tag}</code>
                    <span className="text-xs text-muted">
                      ≈ {m.ram_gb} GB · {t(`hwKind_${m.kind}`)}
                      {i === 0 ? ` · ★ ${t("recommended")}` : ""}
                      {!m.fits ? ` · ${t("hwTooBig")}` : ""}
                    </span>
                    {isAdmin && caps.ollama.reachable && m.fits && (
                      <Button size="sm" variant="secondary" onClick={() => void run(() => pullOllama(m.tag))}>
                        {t("install")}
                      </Button>
                    )}
                  </li>
                ))}
              </ul>
              <p className="mt-2 text-xs text-muted">{t("hwEstimate")}</p>
            </div>
            {isAdmin && caps.ollama.configured && (
              <div className="mt-6 pt-4">
                <HfSearch onStarted={() => void load()} onError={setError} />
              </div>
            )}
          </section>
        )}
        <section className={isAdmin && caps ? "mt-6 pt-4" : ""}>
          <h3 className="mb-2 text-sm font-semibold text-foreground">{t("addExternal")}</h3>
          <p className="text-sm font-medium text-foreground">{t("svcExternal")}</p>
          <div className="mt-3 rounded-lg bg-surface-muted p-3 text-sm">
            <p className="font-semibold text-foreground">{t("generativeTitle")}</p>
            <p className="mt-1 text-muted">{t("generativeBody")}</p>
          </div>
          <div className="mt-4">
            <h4 className="mb-2 text-sm font-semibold text-foreground">{t("extTitle")}</h4>
            <p className="mb-3 text-xs text-muted">{t("extHint")}</p>
            <form onSubmit={addExt} className="grid gap-3 sm:grid-cols-2">
              <Field label={t("name")}>
                <Input value={ext.name} onChange={(e) => setExt({ ...ext, name: e.target.value })} placeholder={t("extNamePlaceholder")} required={!extList?.length} />
              </Field>
              <Field label={t("extModel")}>
                <Input value={ext.model} onChange={(e) => setExt({ ...ext, model: e.target.value })} placeholder={t("extModelPlaceholder")} required={!extList?.length} />
              </Field>
              <Field label={t("extUrl")} hint={t("extUrlHint")}>
                <Input
                  value={ext.base_url}
                  onChange={(e) => {
                    setExt({ ...ext, base_url: e.target.value });
                    setExtList(null); // a stale list would be confusing on another endpoint
                    listReq.current++; // invalidate any in-flight listing
                  }}
                  placeholder={t("extUrlPlaceholder")}
                  required
                />
              </Field>
              <Field label={t("extKey")} hint={t("extKeyHint")}>
                <Input
                  type="password"
                  autoComplete="off"
                  value={ext.api_key}
                  onChange={(e) => {
                    setExt({ ...ext, api_key: e.target.value });
                    setExtList(null); // the list was fetched with the previous key
                    listReq.current++; // invalidate any in-flight listing
                  }}
                />
              </Field>
              {extList !== null && extList.length > 0 && (
                <div className="sm:col-span-2">
                  <span className="mb-1 block text-sm font-medium text-foreground">{t("extListPick")}</span>
                  <div
                    role="group"
                    aria-label={t("extListPick")}
                    className="max-h-48 overflow-y-auto rounded-md bg-surface-muted p-2"
                  >
                    {extList.map((m) => (
                      <label
                        key={m}
                        className="flex cursor-pointer items-center gap-2 rounded px-1 py-1 text-sm hover:bg-surface-muted"
                      >
                        <input
                          type="checkbox"
                          className="h-4 w-4 accent-primary"
                          checked={extSelected.has(m)}
                          onChange={() => toggleExtModel(m)}
                        />
                        <code className="text-foreground">{m}</code>
                      </label>
                    ))}
                  </div>
                </div>
              )}
              <div className="flex flex-wrap items-center gap-3 sm:col-span-2">
                <Button type="button" variant="secondary" onClick={() => void listExt()} disabled={listing || !ext.base_url.trim()}>
                  {listing ? t("extListing") : t("extList")}
                </Button>
                <Button type="button" variant="secondary" onClick={() => void testExt()} disabled={!ext.base_url.trim() || !ext.model.trim()}>
                  {t("extTest")}
                </Button>
                <Button
                  type="submit"
                  variant="secondary"
                  disabled={
                    submitting ||
                    !ext.base_url.trim() ||
                    (extList?.length ? extSelected.size === 0 : !ext.name.trim() || !ext.model.trim())
                  }
                >
                  {t("extAdd")}
                </Button>
                {extMsg && <span className={`text-sm ${extMsg.ok ? "text-success" : "text-danger"}`}>{extMsg.text}</span>}
              </div>
            </form>
          </div>
        </section>
      </Card>
    </div>
  );
}

export default function ModelsPage() {
  return (
    <RequireAuth>
      <ModelsContent />
    </RequireAuth>
  );
}
