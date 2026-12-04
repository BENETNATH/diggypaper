"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import {
  streamChat,
  ApiError,
  ChatCitation,
  getResultsIndex,
  ModelInfo,
  ResultsIndexState,
  SearchInfo,
  triggerResultsIndex,
} from "@/lib/api";
import { useSearchId } from "@/lib/useSearch";
import { withSearch } from "@/lib/search";
import { useVectorizeProgress } from "@/hooks/useVectorizeProgress";
import { useApiError } from "@/lib/errorMsg";
import { IndexProgress } from "@/components/IndexProgress";
import { Button } from "@/components/ui/Button";
import { ErrorBanner, Skeleton } from "@/components/ui/Feedback";

type Props = {
  projectId: string;
  /** Models the member can use (from the project, already filtered). */
  models: ModelInfo[];
  /** Active models on the server (spec 2026-12-04: S1 = 0 usable + total > 0). */
  modelsTotal?: number;
  /** Lead or admin of the project (shows the « Indexer le corpus » button). */
  isLead: boolean;
  /** Standard searches the member can scope the chat to (empty → no selector). */
  searches?: SearchInfo[];
  /** CTA « Chatter sur les résultats »: switch to the results mode of that search. */
  resultsRequest?: { searchId: string; nonce: number } | null;
};

type Exchange =
  | { role: "user"; content: string }
  | { role: "assistant"; content: string; citations: ChatCitation[] };

type Current = {
  question: string;
  answer: string;
  citations: ChatCitation[];
  streaming: boolean;
};

const HISTORY_MAX = 12; // user/assistant messages sent with the request (≤ 6 pairs)
const RESULTS_TOP_K = 30; // backend-fixed (spec 2026-11-09-sous-analyse-criteres R5)
const RESULTS_POLL_MS = 3000;

/** Renders `[n]` citation markers of a streamed answer as highlighted marks. */
function renderCited(text: string) {
  return text.split(/(\[\d+\])/g).map((part, i) =>
    /^\[\d+\]$/.test(part) ? (
      <mark key={i} className="evidence-highlight">
        {part}
      </mark>
    ) : (
      <span key={i}>{part}</span>
    )
  );
}

/** The « Sources citées » block under an answer (streaming or committed). */
function CitationsList({
  citations,
  projectId,
  searchId,
}: {
  citations: ChatCitation[];
  projectId: string;
  searchId: string | undefined;
}) {
  const t = useTranslations("chatRag");
  if (citations.length === 0) return null;
  return (
    <div data-testid="chat-citations" className="mt-2">
      <p className="text-xs font-medium uppercase tracking-wide text-muted">{t("citations")}</p>
      <ul className="mt-1 flex flex-col gap-1">
        {citations.map((c) => (
          <li key={c.n} className="rounded-lg bg-surface-muted p-2 text-sm">
            <Link
              href={withSearch(`/projects/${projectId}/annotate?article=${c.article_id}`, searchId)}
              className="font-medium text-primary hover:underline"
            >
              [{c.n}] {c.title || t("untitled")}
            </Link>
            <p className="mt-1 line-clamp-2 text-muted">{c.excerpt}</p>
          </li>
        ))}
      </ul>
    </div>
  );
}

/**
 * Chat on the corpus or on an analysis's results (spec 2026-11-07-chat-rag §5,
 * spec 2026-11-09-sous-analyse-criteres R5/R6). Two modes:
 * - corpus: the current behavior, byte-identical;
 * - results: the triple context (top 30 results + whole-lot stats + corpus
 *   passages for the citations), gated on the results index state.
 * A permanent, mode-aware disclosure (R6) under the mode selector, with a
 * keyboard-accessible tooltip (aria-describedby). No persistence (RGPD).
 */
export function ChatRagPanel({ projectId, models, modelsTotal = 0, isLead, searches = [], resultsRequest }: Props) {
  const t = useTranslations("chatRag");
  const apiError = useApiError();
  const searchId = useSearchId(projectId);
  const defaultModel = models.find((m) => m.backend_type === "OLLAMA") ?? models[0];
  const [model, setModel] = useState("");
  const effectiveModel = model || defaultModel?.name || "";
  // Mode: "corpus" (whole project) or "results" (the triple context of a search).
  const [mode, setMode] = useState<"corpus" | "results">("corpus");
  // Chat scope: "corpus" (whole project) or the id of one standard search.
  const [scope, setScope] = useState<string>("corpus");
  const [question, setQuestion] = useState("");
  const [history, setHistory] = useState<Exchange[]>([]);
  const [current, setCurrent] = useState<Current | null>(null);
  const [busy, setBusy] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  // Results index of the scoped search (distinct scope from the corpus index).
  const [resultsIndex, setResultsIndex] = useState<ResultsIndexState | null>(null);
  const [indexingResults, setIndexingResults] = useState(false);

  const resultsSearchId = mode === "results" && scope !== "corpus" ? scope : null;
  const scopeSearch = searches.find((s) => s.id === scope);

  // Live corpus-index state + trigger (one cheap status read, not a probe
  // semantic search); the hook polls while a run is in flight.
  const { progress, indexing, index } = useVectorizeProgress(projectId);
  const indexed = progress?.indexed;

  // Results-index state: one read per (mode, scope); polled while a run is in
  // flight (auto trigger at the analysis completion, or the retry button).
  // The reset is in the render phase (React's « adjust state when props
  // change » pattern — no synchronous setState inside the effect).
  const [prevResultsSearchId, setPrevResultsSearchId] = useState(resultsSearchId);
  if (prevResultsSearchId !== resultsSearchId) {
    setPrevResultsSearchId(resultsSearchId);
    setResultsIndex(null);
  }
  useEffect(() => {
    if (!resultsSearchId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = async () => {
      let keep = false;
      try {
        const st = await getResultsIndex(projectId, resultsSearchId);
        if (cancelled) return;
        setResultsIndex(st);
        if (indexingResults && st.status !== "indexing") setIndexingResults(false);
        keep = st.status === "indexing" || indexingResults;
      } catch {
        if (!cancelled) setResultsIndex(null);
        keep = indexingResults;
      }
      if (!cancelled && keep) timer = setTimeout(tick, RESULTS_POLL_MS);
    };
    void tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [projectId, resultsSearchId, indexingResults]);

  // CTA « Chatter sur les résultats » (nonce: the same search may be requested
  // twice). Event-like prop: handled in the render phase (React's « adjust
  // state when props change » pattern) — the stream abort stays in the effect
  // (a side effect, not part of the render).
  const reqNonce = resultsRequest?.nonce;
  // undefined (not the current nonce): a request already present at mount is
  // processed on the first render.
  const [prevNonce, setPrevNonce] = useState<number | undefined>(undefined);
  if (prevNonce !== reqNonce) {
    setPrevNonce(reqNonce);
    if (resultsRequest) {
      setMode("results");
      setScope(resultsRequest.searchId);
      setHistory([]);
      setCurrent(null);
      setError(null);
      setBusy(false);
    }
  }
  useEffect(() => {
    abortRef.current?.abort();
  }, [reqNonce]);

  // Elapsed-time ticker while the answer streams (latence assumée).
  useEffect(() => {
    if (!busy) return;
    const started = Date.now();
    const id = setInterval(() => setElapsed(Math.floor((Date.now() - started) / 1000)), 1000);
    return () => clearInterval(id);
  }, [busy]);

  useEffect(() => {
    return () => abortRef.current?.abort();
  }, []);

  function commitExchange(q: string, done: { full_text: string }, citations: ChatCitation[]) {
    setHistory((h) =>
      [
        ...h,
        { role: "user" as const, content: q },
        { role: "assistant" as const, content: done.full_text, citations },
      ].slice(-HISTORY_MAX)
    );
  }

  function clearConversation() {
    abortRef.current?.abort();
    setHistory([]);
    setCurrent(null);
    setError(null);
    setBusy(false);
  }

  async function send() {
    const q = question.trim();
    // R5: no message can be sent while the results index is not ready.
    if (mode === "results" && !resultsReady) return;
    if (!q || busy || !effectiveModel) return;
    setBusy(true);
    setElapsed(0);
    setError(null);
    let citations: ChatCitation[] = [];
    setCurrent({ question: q, answer: "", citations: [], streaming: true });
    const abort = new AbortController();
    abortRef.current = abort;
    // The API history is role/content only (citations are display-only).
    const sent = history.slice(-HISTORY_MAX).map((m) => ({ role: m.role, content: m.content }));
    const body =
      mode === "results"
        ? { question: q, model: effectiveModel, history: sent, mode: "results" as const, search_id: scope }
        : scope === "corpus"
          ? { question: q, model: effectiveModel, history: sent }
          : { question: q, model: effectiveModel, history: sent, search_id: scope };
    try {
      await streamChat(
        projectId,
        body,
        (chunk) => setCurrent((c) => (c ? { ...c, answer: c.answer + chunk } : c)),
        (c) => {
          citations = c;
          setCurrent((cur) => (cur ? { ...cur, citations: c } : cur));
        },
        (done) => {
          // Commit the finished exchange to the history and clear the
          // streaming bubble — the answer renders exactly once.
          commitExchange(q, done, citations);
          setCurrent(null);
        },
        (detail) => {
          setCurrent((c) => (c ? { ...c, streaming: false } : c));
          if (detail.startsWith("model_busy")) setError(t("modelBusy"));
          else if (detail.startsWith("timeout")) setError(t("timeout"));
          else setError(t("error"));
        },
        abort.signal
      );
      setCurrent((c) => (c ? { ...c, streaming: false } : c));
    } catch (e) {
      // aborted on purpose (clear / mode or scope change / new results request): not an error
      if (e instanceof DOMException && e.name === "AbortError") return;
      setCurrent((c) => (c ? { ...c, streaming: false } : c));
      if (e instanceof ApiError) {
        if (e.detail.startsWith("model_busy")) setError(t("modelBusy"));
        else if (e.detail.startsWith("corpus_empty")) setError(t("emptyCorpus"));
        else setError(apiError(e));
      } else {
        setError(t("error"));
      }
    } finally {
      setBusy(false);
    }
  }

  // A mode or scope change switches the server-side context: a mixed history
  // would carry citations from the other scope, so the conversation restarts.
  function changeMode(next: "corpus" | "results") {
    if (next === mode) return;
    setMode(next);
    if (next === "results" && (scope === "corpus" || !searches.some((s) => s.id === scope)))
      setScope(searches[0].id);
    clearConversation();
  }

  function changeScope(next: string) {
    setScope(next);
    clearConversation();
  }

  async function retryResultsIndex() {
    if (!resultsSearchId) return;
    setIndexingResults(true);
    setError(null);
    try {
      await triggerResultsIndex(projectId, resultsSearchId);
    } catch (e) {
      setIndexingResults(false);
      setError(e instanceof ApiError ? e.detail : t("error"));
    }
  }

  const resultsReady = resultsSearchId !== null && resultsIndex?.status === "ready";
  const canSend =
    Boolean(effectiveModel) &&
    question.trim() !== "" &&
    !busy &&
    indexed !== false &&
    (mode !== "results" || resultsReady);

  return (
    <div data-testid="chat-rag-panel" className="flex flex-col gap-3 rounded-lg bg-surface shadow-sm p-3">
      <div className="flex flex-wrap items-center gap-2">
        <label className="text-xs font-medium uppercase tracking-wide text-muted" htmlFor="chat-rag-model">
          {t("model")}
        </label>
        <select
          id="chat-rag-model"
          value={effectiveModel}
          onChange={(e) => setModel(e.target.value)}
          disabled={busy || models.length === 0}
          className="rounded-lg border border-border bg-surface px-2 py-1 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-focus"
        >
          {models.length === 0 && (
            <option value="">{modelsTotal > 0 ? t("noModelAccess") : t("noModel")}</option>
          )}
          {models.map((m) => (
            <option key={m.id} value={m.name}>
              {m.name}
            </option>
          ))}
        </select>
        {searches.length > 0 && (
          <>
            <div role="group" aria-label={t("mode")} className="inline-flex overflow-hidden rounded-lg border border-border">
              {(["corpus", "results"] as const).map((m) => (
                <button
                  key={m}
                  type="button"
                  aria-pressed={mode === m}
                  disabled={busy}
                  onClick={() => changeMode(m)}
                  data-testid={m === "corpus" ? "chat-mode-corpus" : "chat-mode-results"}
                  className={`px-3 py-1 text-sm focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-focus ${
                    mode === m ? "bg-primary font-medium text-primary-foreground" : "bg-surface text-muted"
                  }`}
                >
                  {m === "corpus"
                    ? t("modeCorpus")
                    : scopeSearch && mode === "results"
                      ? t("modeResultsOf", { name: scopeSearch.name })
                      : t("modeResults")}
                </button>
              ))}
            </div>
            <label
              className="text-xs font-medium uppercase tracking-wide text-muted"
              htmlFor="chat-rag-scope"
            >
              {t("scope")}
            </label>
            <select
              id="chat-rag-scope"
              data-testid="chat-scope"
              value={scope}
              onChange={(e) => changeScope(e.target.value)}
              disabled={busy}
              className="rounded-lg border border-border bg-surface px-2 py-1 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-focus"
            >
              {mode === "corpus" ? (
                <>
                  <option value="corpus">{t("scopeCorpus")}</option>
                  {/* Corpus scope: the default search is already covered by « Tout le corpus ». */}
                  {searches
                    .filter((s) => !s.is_default)
                    .map((s) => (
                      <option key={s.id} value={s.id}>
                        {t("scopeSearch")} · {s.name}
                      </option>
                    ))}
                </>
              ) : (
                /* Results mode: any standard analysis (including the default). */
                searches.map((s) => (
                  <option key={s.id} value={s.id}>
                    {t("scopeResultsOf", { name: s.name })}
                  </option>
                ))
              )}
            </select>
          </>
        )}
        {(history.length > 0 || current !== null) && (
          <Button type="button" variant="ghost" size="sm" onClick={() => clearConversation()}>
            {t("clear")}
          </Button>
        )}
      </div>

      {/* R6: the scope is never left to a tooltip — a permanent, mode-aware
          line, plus a keyboard-accessible info (aria-describedby). */}
      <div
        data-testid="chat-disclosure"
        className="flex items-center gap-2 rounded-lg bg-surface-muted px-3 py-2 text-xs text-foreground"
      >
        <span>
          {mode === "results" && scopeSearch
            ? t("disclosureResults", { k: RESULTS_TOP_K, name: scopeSearch.name, n: scopeSearch.predicted })
            : t("disclosureCorpus")}
        </span>
        {/* audit 2026-11-10 P1-2: native button (was a span role="button" with no
            key handler); P2-9: 32px target, tooltip capped to the viewport. */}
        <button
          type="button"
          aria-label={t("tooltipLabel")}
          aria-describedby="chat-rag-tooltip-sr"
          data-testid="chat-info"
          className="group relative ml-auto flex h-8 w-8 flex-none cursor-pointer items-center justify-center rounded-full border border-border bg-surface text-xs font-bold text-muted transition-colors duration-fast ease-out hover:bg-surface-muted"
        >
          i
          <span
            role="tooltip"
            className="pointer-events-none absolute right-full top-1/2 z-10 mr-2 hidden w-[min(340px,calc(100vw_-_3rem))] -translate-y-1/2 rounded-lg bg-foreground p-3 text-left font-normal text-background shadow group-hover:block group-focus-within:block"
          >
            {t("disclosureTooltip", { k: RESULTS_TOP_K })}
          </span>
        </button>
        <span id="chat-rag-tooltip-sr" className="sr-only">
          {t("disclosureTooltip", { k: RESULTS_TOP_K })}
        </span>
      </div>

      {progress !== null && !busy && (
        <IndexProgress
          progress={progress}
          isLead={isLead}
          indexing={indexing}
          onIndex={() => void index()}
        />
      )}

      {/* Results index state (R5): no message can be sent until it is ready. */}
      {mode === "results" && resultsSearchId && (
        resultsIndex === null ? (
          <Skeleton rows={1} />
        ) : resultsIndex.status === "indexing" ? (
          <div data-testid="results-indexing" className="rounded-lg border border-dashed border-border bg-surface-muted p-3 text-center">
            <p className="text-sm font-medium text-foreground">{t("resultsIndexing")}</p>
            <div className="mx-auto my-2 h-1.5 max-w-md overflow-hidden rounded-full bg-border">
              <div
                className="h-full rounded-full bg-primary"
                style={{ width: resultsIndex.total ? `${Math.round((100 * resultsIndex.done) / resultsIndex.total)}%` : "0%" }}
              />
            </div>
            <p className="text-xs text-muted">
              {t("resultsIndexingProgress", { done: resultsIndex.done, total: resultsIndex.total })}
            </p>
          </div>
        ) : resultsIndex.status === "ready" ? null : resultsIndex.status === "empty" ? (
          <p data-testid="results-empty" className="text-sm text-muted">
            {t("resultsEmpty")}
          </p>
        ) : (
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span data-testid="results-not-ready" className={resultsIndex.status === "failed" ? "text-danger" : "text-muted"}>
              {resultsIndex.status === "failed" ? t("resultsIndexFailed") : t("resultsNotIndexed")}
            </span>
            {isLead && (
              <Button
                variant="secondary"
                size="sm"
                data-testid="results-index-button"
                onClick={() => void retryResultsIndex()}
                disabled={indexingResults}
              >
                {t("resultsIndexButton")}
              </Button>
            )}
          </div>
        )
      )}

      {error && <ErrorBanner message={error} />}

      {history.length === 0 && current === null && (
        <p data-testid="chat-empty" className="text-sm text-muted">
          {t("emptyHistory")}
        </p>
      )}

      <ul className="flex flex-col gap-3">
        {history.map((m, i) => (
          <li key={i} className={m.role === "user" ? "text-right" : ""}>
            <div
              data-testid={m.role === "user" ? "chat-user-turn" : "chat-assistant-turn"}
              className={`ml-auto max-w-[85%] whitespace-pre-wrap rounded-lg px-3 py-2 text-sm ${
                m.role === "user"
                  ? "bg-primary/10 text-foreground"
                  : "bg-surface-muted text-foreground"
              }`}
            >
              {m.role === "user" ? m.content : renderCited(m.content)}
            </div>
            {m.role === "assistant" && (
              <CitationsList citations={m.citations} projectId={projectId} searchId={searchId} />
            )}
          </li>
        ))}
        {current && (
          <li>
            <div className="ml-auto max-w-[85%] whitespace-pre-wrap rounded-lg bg-primary/10 px-3 py-2 text-sm text-foreground">
              {current.question}
            </div>
            <div
              data-testid="chat-current-answer"
              className="mt-2 max-w-[95%] whitespace-pre-wrap rounded-lg bg-surface-muted px-3 py-2 text-sm text-foreground"
            >
              {renderCited(current.answer)}
              {current.streaming && (
                <span data-testid="chat-streaming" className="ml-1 inline-block animate-pulse">
                  ▌
                </span>
              )}
            </div>
            {current.streaming && (
              <p data-testid="chat-thinking" className="mt-1 text-xs text-muted">
                {t("thinking")} {elapsed}s
              </p>
            )}
            {/* audit 2026-11-10 P2-5: screen readers never heard the end of a
                streamed answer — announce it in a live region. */}
            <div aria-live="polite" className="sr-only">
              {!current.streaming && t("answerDone")}
            </div>
            {!current.streaming && (
              <CitationsList citations={current.citations} projectId={projectId} searchId={searchId} />
            )}
          </li>
        )}
      </ul>

      <form
        className="flex gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          void send();
        }}
      >
        <input
          type="search"
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          placeholder={t("placeholder")}
          aria-label={t("placeholder")}
          data-testid="chat-input"
          disabled={busy || indexed === false || (mode === "results" && !resultsReady)}
          className="w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-foreground placeholder:text-muted focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-focus"
        />
        <Button type="submit" size="sm" disabled={!canSend}>
          {busy ? t("thinking") : t("send")}
        </Button>
      </form>
    </div>
  );
}
