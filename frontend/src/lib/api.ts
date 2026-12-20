/**
 * API client (frontend → backend FastAPI).
 *
 * Calls are made client-side (fetch, same-origin). In prod, nginx proxies
 * /api/v1 to the backend; in dev, the next.config.mjs rewrite does the same.
 * Auth is an httpOnly JWT cookie set by the backend (credentials: include).
 */

const API_BASE = process.env.NEXT_PUBLIC_API_BASE ?? "/api/v1";

// --- Shared types -----------------------------------------------------------

export interface User {
  id: string;
  email: string;
  full_name: string | null;
  role: "ADMIN" | "RESEARCHER";
  language_preference: string;
  data_consent_given: boolean;
  can_create_projects: boolean;
  created_at: string;
  /** Personal API key (spec 2026-11-21): presence only — the key itself is never returned. */
  api_key_set: boolean;
  api_key_created_at: string | null;
}

/** Ranking metric for an item (benchmark): recall by default. */
export type RankMetric = "recall" | "precision" | "f1" | "accuracy";

export interface SchemaField {
  key: string;
  label: string;
  type: "boolean" | "choice" | "multichoice" | "integer" | "text";
  options?: string[];
  /** Ranking criterion for the benchmark's models / prompts (a single item) and its metric. */
  primary?: boolean;
  metric?: RankMetric;
  /** Colored result cell for this question (opt-in at creation, spec 2026-11-09 R3). */
  badge?: boolean;
  /** Skip logic (spec 2026-12-01): asked only if the earlier `field` answers `op value`. */
  condition?: { field: string; op: string; value: unknown };
  /** PRISMA exclusion criterion (spec 2026-12-01): an article answering `triage_when` is excluded. */
  triage?: boolean;
  triage_when?: boolean | string;
}

/** PRISMA badge on an article row: the first criterion its answer matches. */
export interface TriageExclusion {
  key: string;
  label: string;
  when: boolean | string;
}

export interface Project {
  retention_delete_on?: string | null; // scheduled deletion due to inactivity
  id: string;
  title: string;
  description: string | null;
  status: "DRAFT" | "PROCESSING" | "FROZEN" | "COMPLETED";
  created_by: string | null;
  default_language: string;
  text_sections?: string[];
  question?: string;
  fields?: SchemaField[];
  /** Project triage presets (null = default 0.85/0.15; null value = family disabled). */
  triage_policy?: { accept: number | null; reject: number | null } | null;
  custom_schema?: boolean;
  question_set?: boolean;
  created_at: string | null;
  article_count?: number;
  fulltext_count?: number;
  role_in_project?: "LEAD" | "ANNOTATOR" | null;
  /** Number of members of the project (sent by list_projects, spec 2026-11-20-projets-quick-actions R5). */
  member_count: number;
}

export interface Article {
  id: string;
  pmid: string | null;
  source?: string | null; // pubmed | crossref | file...; null: older data
  native_id?: string | null; // identifier in this source (PMID, DOI...)
  pmcid: string | null;
  doi: string | null;
  title: string | null;
  abstract: string | null;
  methods_text: string | null;
  text?: string;
  has_fulltext?: boolean;
  origin?: string | null; // pubmed | references | citation
  origin_seeds?: number | null;
  fulltext_source?: string | null;
  fulltext_note?: string | null;
  has_pdf?: boolean;
  doi_url?: string | null;
  fulltext_url?: string | null;
  journal?: string | null;
  pub_date?: string | null;
  authors?: string[];
  first_author?: string | null;
  last_author?: string | null;
  pub_types?: string[];
  answers?: { key: string; label: string; value: unknown; confidence: number | null; source?: "human" | "model" }[];
  prediction_status?: "AUTO_ACCEPTED" | "AUTO_REJECTED" | "NEEDS_HUMAN_REVIEW" | "ERROR" | null;
  confidence?: number | null;
  /** Per-field confidences of the last prediction (null: old predictions). */
  field_confidences?: Record<string, number> | null;
  /** The model's own answers (field keys), for the per-field AI+human coupling. */
  model_json?: Record<string, unknown> | null;
  /** Latest human re-read (who + its answers); null = not re-read. */
  human?: { annotator: string | null; decision_json: Record<string, unknown> | null } | null;
  annotated?: boolean;
  /** PRISMA criterion the article's answer matches (null: not excluded). */
  triage_excluded?: TriageExclusion | null;
  review?: Review | null;
  original_language: string | null;
  created_at: string | null;
}

/** Latest human re-review of an article. */
export interface Review {
  by: string | null;
  at: string | null;
  status: "VALIDATED" | "CORRECTED" | "MANUAL" | null;
}

export interface ArticleReview extends Review {
  decision_json: Record<string, unknown> | null;
  notes: string | null;
}

export interface ArticlePrediction {
  id: string;
  article_id: string;
  prompt_template_id: string | null;
  model_used: string;
  /** Model ID and version frozen at prediction time (null: older data). */
  model_identifier?: string | null;
  model_version?: string | null;
  decision_json: Record<string, unknown> | null;
  confidence_score: number | null;
  /** Flat list (legacy) or per-field dict (spec 2026-11-23 P-5). */
  evidence_quotes: string[] | Record<string, string[]> | null;
  /** Per-field confidences (null: old predictions, spec 2026-11-09 §2). */
  field_confidences?: Record<string, number> | null;
  /** Latest human re-read for the per-field AI+human coupling (R4). */
  human?: { annotator: string | null; decision_json: Record<string, unknown> | null } | null;
  status: "AUTO_ACCEPTED" | "AUTO_REJECTED" | "NEEDS_HUMAN_REVIEW" | "ERROR";
  created_at: string | null;
}

/** Decision: one field per project SchemaField + standard keys. */
export type AnnotationPayload = Record<string, unknown>;

export interface ImportJob {
  id: string;
  task: string;
  kind?: "import" | "fulltext" | "references" | "citations" | "crate";
  source?: string | null; // queried database; null: references, crate, full text
  status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED" | "PAUSED";
  query: string | null;
  result: Record<string, unknown> | null;
  error: string | null;
  created_at: string | null;
  completed_at: string | null;
}

export interface GoldArticle {
  id: string;
  project_id?: string | null;
  article_id: string | null;
  article_title: string | null;
  ground_truth_json: Record<string, unknown>;
  search_id?: string | null;
  /** Re-review whose reference is the copy (null: older manual entry). */
  source?: {
    annotation_id: string;
    by: string | null;
    at: string | null;
    status: "VALIDATED" | "CORRECTED" | "MANUAL" | null;
    blind: boolean;
  } | null;
  added_by?: string | null;
  /** The re-review changed since the copy: "update". */
  stale?: boolean;
  /** R5 (spec v4): the latest human review of every member (name + answers + confidence). */
  human_reviews?: {
    user_id: string;
    by: string | null;
    at: string | null;
    status: "VALIDATED" | "CORRECTED" | "MANUAL" | null;
    blind: boolean;
    answers: Record<string, unknown>;
    confidence: number;
  }[];
}

// --- Recherches -------------------------------------------------------------

export type SearchKind = "standard" | "tuning" | "blind";

/** A search: a question (its items) posed to a batch of articles. */
export interface SearchInfo {
  /** Scheduled analysis: waiting for the source search to finish, started, or failed. */
  schedule_state?: "waiting" | "started" | "failed" | null;
  schedule?: { model: string; prefilter_model?: string | null; instructions?: string | null; error?: string } | null;
  id: string;
  name: string;
  kind: SearchKind;
  is_default: boolean;
  /** The real question; null when none was set (no legacy fallback). */
  question: string | null;
  fields: SchemaField[];
  text_sections: string[] | null;
  read_windows?: number | null;
  parent: { id: string; name: string } | null;
  parent_spec: Selection | null;
  created_at: string | null;
  created_by: string | null;
  lot_size: number;
  predicted: number;
  reviewed: number;
  /** Distribution of the AI results in the batch ({} for a blind search). */
  breakdown: Partial<Record<"AUTO_ACCEPTED" | "AUTO_REJECTED" | "NEEDS_HUMAN_REVIEW" | "ERROR" | "NONE", number>>;
  /** Uncertain, not yet re-reviewed. */
  to_review: number;
  last_job: { status: InferenceJob["status"]; model: string; model_version?: string | null } | null;
  /** Latest benchmark run on this lot (null: never benchmarked). */
  last_benchmark: { id: string; status: string; created_at: string | null } | null;
}

/** Project overview: global counts (distinct articles) + state of each search. */
export interface ProjectOverview {
  articles: number;
  fulltext: number;
  analysed: number;
  reviewed: number;
  gold: number;
  searches: SearchInfo[];
}
export const getOverview = (projectId: string): Promise<ProjectOverview> =>
  request(`/projects/${projectId}/overview`);

/** Which articles: cumulative criteria over a search's results (none = the whole corpus). */
export interface Selection {
  from_search_id?: string;
  status?: PredictionFilter;
  answers?: Record<string, string | boolean>;
  reviewed?: boolean;
  has_fulltext?: boolean;
  q?: string;
  confidence_min?: number;
  confidence_max?: number;
  ids?: string[];
  sample_n?: number;
  seed?: number;
}

export interface PromptTemplate {
  id: string;
  project_id: string | null;
  version_number: string;
  title: string | null;
  system_prompt: string | null;
  user_prompt_schema: string | null;
  prompt_type: string | null;
  status: "DRAFT" | "VALIDATED" | "ARCHIVED";
}

export interface ModelInfo {
  id: string;
  name: string;
  backend_type: string | null;
  /** OPENAI_API: model name only (the URL never leaves the server). */
  model_identifier: string;
  /** OPENAI_API: `scheme://host[:port]`; null for the other backends. */
  endpoint?: string | null;
  ram_usage_mb: number | null;
  is_active: boolean | null;
  /** Model defined by the current user. */
  mine?: boolean;
  /** Platform model (installed by an administrator). */
  platform?: boolean;
  /** Served internally (Ollama/LLaMA.cpp/Transformers, or an API on a private network). */
  internal?: boolean;
}

/** Confusion matrix and metrics for relevance or a boolean item. */
export interface Prf {
  tp: number;
  fp: number;
  fn: number;
  tn: number;
  precision: number;
  recall: number;
  f1: number;
  accuracy: number;
  specificity: number;
}

/** Metrics for an item: boolean (confusion + prf), choice (accuracy), text (word f1). */
export interface ItemMetrics extends Partial<Prf> {
  type: SchemaField["type"];
  n: number;
}

/** Model answers compared to the gold (benchmark: details.scored; analysis: validation). */
export interface Scored {
  n: number;
  relevance: Prf;
  items: Record<string, ItemMetrics>;
  accuracy: number | null;
}

/** Ranking criterion: item (or "relevance") + metric + value. */
export interface PrimaryCriterion {
  item: string;
  metric: RankMetric;
  value: number | null;
}

export type Validation = Scored & { primary?: PrimaryCriterion };

/** A phrasing to compare in a benchmark. */
export interface BenchmarkVariant {
  name: string;
  system_prompt?: string;
  user_prompt_schema?: string;
  prompt_template_id?: string;
}

export interface BenchmarkResult {
  model_name: string;
  variant?: string | null;
  n_scored?: number | null;
  execution_time_seconds: number | null;
  accuracy: number | null;
  precision_score: number | null;
  recall_score: number | null;
  f1_score: number | null;
  details?: {
    articles?: number;
    /** Failed predictions of the variant (provider errors, invalid JSON). */
    errors?: number;
    /** Agreement (0..1) with the majority of variants. */
    agreement?: number | null;
    scored?: Scored;
    primary?: PrimaryCriterion;
  } | null;
}

export interface BenchmarkRun {
  id: string;
  project_id: string | null;
  search_id?: string | null;
  prompt_template_id: string | null;
  models_tested: string[] | null;
  variants?: BenchmarkVariant[] | null;
  options?: { use_gold?: boolean; gold_examples?: number } | null;
  progress?: { done: number; total: number; model?: string; variant?: string } | null;
  status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED" | "PAUSED";
  /** Failed predictions of the whole run (provider errors, invalid JSON). */
  errors_total?: number;
  created_at: string | null;
  results?: BenchmarkResult[];
}

/** Answer of a (model, variant) for an article. */
export interface BenchmarkOutput {
  model: string;
  variant: string | null;
  decision: Record<string, unknown> | null;
  error: string | null;
}

export interface BenchmarkArticleRow {
  article_id: string;
  title: string | null;
  gold: Record<string, unknown> | null;
  disagree: boolean;
  outputs: BenchmarkOutput[];
}

/** Snapshot of a model frozen at analysis start (never a key or full URL). */
export interface ModelSnapshot {
  name: string;
  backend: string | null;
  identifier: string;
  version: string | null;
  endpoint?: string;
  parameter_size?: string;
  quantization?: string;
  family?: string;
  format?: string;
  size?: number;
  modified_at?: string;
}

export interface InferenceJob {
  id: string;
  project_id: string | null;
  prompt_template_id: string | null;
  model_used: string;
  search_id?: string | null;
  prefilter_model?: string | null;
  /** Snapshot of both stages (null: older analysis). */
  model_info?: { main: ModelSnapshot | null; prefilter: ModelSnapshot | null } | null;
  status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED" | "PAUSED";
  /** Auto-name (YYMMDD-n) or user-chosen name; null for legacy runs. */
  name?: string | null;
  /** Fingerprint of the analysis definition (question + model + options). */
  definition_hash?: string | null;
  /** Predictions produced so far (progress). */
  n_predictions?: number;
  /** Triage breakdown so far (status → count). */
  breakdown?: Partial<Record<string, number>>;
  result: Record<string, unknown> | null;
  error: string | null;
  created_at: string | null;
  completed_at: string | null;
}

// --- Generic client ---------------------------------------------------------

export class ApiError extends Error {
  status: number;
  detail: string;
  constructor(status: number, detail: string) {
    super(detail);
    this.status = status;
    this.detail = detail;
  }
}

/**
 * Map a backend error detail to a known i18n key (``errors.*``) so errors render in the
 * user's language; ``null`` when the detail is unknown (the caller falls back to the raw
 * string). Details are taken from backend/app/api/v1.
 */
export function errorKey(detail: string | undefined): string | null {
  const d = (detail ?? "").trim().toLowerCase();
  if (!d) return "errors.generic";
  if (d === "lead required" || d === "project lead required") return "errors.leadRequired";
  if (d === "question_locked") return "errors.questionLocked";
  if (d === "no_match") return "errors.noMatch";
  if (d === "ambiguous") return "errors.ambiguous";
  if (d.includes("not found")) return "errors.notFound";
  if (d === "conflict") return "errors.conflict";
  if (d === "rate_limited") return "errors.rateLimited";
  if (d === "no_pdf") return "errors.noPdf";
  if (d === "zip_too_large") return "errors.zipTooLarge";
  if (d === "search_without_criteria") return "errors.searchWithoutCriteria";
  return null;
}

/**
 * Human-readable error message of a non-OK response body. FastAPI validation errors
 * (422) carry ``detail`` as an array of ``{loc, msg, type}``; a bare string or a
 * single object are also accepted. ``undefined`` when the body has no usable detail.
 */
export function errorDetail(body: unknown): string | undefined {
  const raw =
    (body as { detail?: unknown } | null)?.detail ?? (body as { error?: unknown } | null)?.error;
  if (raw == null) return undefined;
  if (typeof raw === "string") return raw;
  if (Array.isArray(raw)) {
    const msgs = raw
      .map((i) => (typeof i === "string" ? i : (i as { msg?: unknown } | null)?.msg))
      .filter((m): m is string => typeof m === "string" && m.length > 0);
    return msgs.length ? msgs.join("; ") : JSON.stringify(raw);
  }
  if (typeof raw === "object") {
    const o = raw as Record<string, unknown>;
    if (typeof o.msg === "string") return o.msg;
    if (typeof o.detail === "string") return o.detail;
    return JSON.stringify(raw);
  }
  return String(raw);
}

// audit 2026-11-10 P2-10: identical GETs fired at the same time (layout + page on the
// same navigation, overlapping polls) share the in-flight request. GETs only: POSTs
// and the like keep their own call.
const inflightGet = new Map<string, Promise<unknown>>();
// caveman-review 2026-11-10: a GET that never settles (network hang on a poll) must not
// pin its key forever — after this timeout the entry is dropped, so later identical
// callers get a fresh request instead of the never-resolving promise.
export const DEDUP_SETTLE_TIMEOUT_MS = 60_000;

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  // caveman-review 2026-11-10: a caller with an AbortSignal opts out of the shared
  // request — its abort (and any differing body) cannot be represented in the key.
  if ((options?.method ?? "GET") === "GET" && !options?.signal) {
    // shortcut: key is path + headers, not the whole options — a future GET that varies by
    // body would dedupe onto the wrong caller; add it to the key when needed.
    const key = path + JSON.stringify(options?.headers ?? {});
    const hit = inflightGet.get(key);
    if (hit) return hit as Promise<T>;
    const settleTimer = setTimeout(() => inflightGet.delete(key), DEDUP_SETTLE_TIMEOUT_MS);
    const pending = doRequest<T>(path, options).finally(() => {
      clearTimeout(settleTimer);
      inflightGet.delete(key);
    });
    inflightGet.set(key, pending);
    return pending;
  }
  return doRequest<T>(path, options);
}

/** 401 redirect destination (spec 2026-11-20 R6): /login?next=<current url, encoded>. */
export function loginRedirectHref(pathname: string, search: string): string {
  return `/login?next=${encodeURIComponent(pathname + search)}`;
}

/** Guest-flow auth endpoints whose 401 is a business error, not an expired session. */
const NO_401_REDIRECT = ["/auth/login", "/auth/register", "/auth/password-reset/"];

/** Spec 2026-11-20 R6: session expired → hard redirect to the login page. */
function shouldRedirectOn401(path: string): boolean {
  return (
    !NO_401_REDIRECT.some((p) => path.startsWith(p)) &&
    path !== "/auth/me" &&
    location.pathname !== "/login"
  );
}

async function doRequest<T>(path: string, options?: RequestInit): Promise<T> {
  const { headers, ...rest } = options ?? {};
  const resp = await fetch(`${API_BASE}${path}`, {
    credentials: "include",
    ...rest,
    headers: { "Content-Type": "application/json", ...(headers ?? {}) },
  });
  // Spec 2026-11-20 R6: session expired → hard redirect to the login page; the
  // page unmounts on navigation, so the call stays pending (no error raised).
  // Never on the login page itself: the AuthProvider's /auth/me 401 there would
  // otherwise loop /login?next=/login?next=…
  // Never for /auth/me itself (any page; /auth/me/api-key still redirects): a 401
  // there is the guest state, not an expired session — redirecting would kick invitees off /register?token=….
  // Never for /auth/register (invalid/expired invite token → the page's own message)
  // nor login / password-reset. Logged-in /auth/* calls (change-password, api-key,
  // invite) still redirect.
  if (resp.status === 401 && shouldRedirectOn401(path)) {
    window.location.href = loginRedirectHref(location.pathname, location.search);
    return new Promise<T>(() => {});
  }
  if (!resp.ok) {
    // nginx's own 429 (auth limit_req) has an HTML body: same message as the app's.
    let detail = resp.status === 429 ? "rate_limited" : resp.statusText;
    try {
      const body = await resp.json();
      detail = errorDetail(body) ?? detail;
    } catch {
      /* no JSON body */
    }
    throw new ApiError(resp.status, detail);
  }
  if (resp.status === 204) return undefined as T;
  return resp.json();
}

/** Query string `?a=1&b=2` without empty values (empty string if none). */
function qs(params: Record<string, string | number | boolean | undefined>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== "" && v !== false) q.set(k, String(v));
  const s = q.toString();
  return s ? `?${s}` : "";
}

// --- Auth -------------------------------------------------------------------

export const getPublicConfig = (): Promise<{ privacy_url: string | null }> =>
  request("/auth/config");

export async function login(
  email: string,
  password: string,
  consent?: boolean
): Promise<User> {
  const body: Record<string, unknown> = { email, password };
  if (consent !== undefined) body.consent = consent;
  const data = await request<{ user: User }>("/auth/login", {
    method: "POST",
    body: JSON.stringify(body),
  });
  return data.user;
}

export async function register(
  token: string,
  password: string,
  fullName?: string
): Promise<User> {
  return request<User>("/auth/register", {
    method: "POST",
    body: JSON.stringify({ token, password, full_name: fullName ?? null }),
  });
}

/** Password reset step 1: always 200 (generic body, no user enumeration). */
export async function requestPasswordReset(email: string): Promise<void> {
  await request("/auth/password-reset/request", {
    method: "POST",
    body: JSON.stringify({ email }),
  });
}

/** Password reset step 2: token from the e-mail link + new password. */
export async function confirmPasswordReset(token: string, newPassword: string): Promise<void> {
  await request("/auth/password-reset/confirm", {
    method: "POST",
    body: JSON.stringify({ token, new_password: newPassword }),
  });
}

export async function me(): Promise<User> {
  return request<User>("/auth/me");
}

/** Client-side logout (the cookie is httpOnly, so we can only ask
 *  the server to clear it; here we force a reload to /login). */
export async function logout(): Promise<void> {
  try {
    await request("/auth/logout", { method: "POST" });
  } finally {
    // A hard reload (not router.push): wipe client state (per-search filters
    // in sessionStorage, cached documents) between two users of the same tab.
    window.location.href = "/login"; // eslint-disable-line @next/next/no-location-assign-relative-destination
  }
}

export async function updateProfile(patch: {
  full_name?: string;
  language_preference?: string;
}): Promise<User> {
  return request<User>("/auth/me", { method: "PATCH", body: JSON.stringify(patch) });
}

export async function changePassword(current_password: string, new_password: string): Promise<void> {
  await request("/auth/change-password", {
    method: "POST",
    body: JSON.stringify({ current_password, new_password }),
  });
}

export async function exportMyData(): Promise<unknown> {
  return request("/users/me/export-data");
}

export async function anonymizeMe(): Promise<void> {
  await request("/users/me/anonymize", { method: "DELETE" });
}

/** Personal API key (spec 2026-11-21): generates the key — the plaintext is returned ONLY here. */
export async function generateApiKey(): Promise<{ api_key: string }> {
  return request<{ api_key: string }>("/auth/me/api-key", { method: "POST" });
}

export async function revokeApiKey(): Promise<void> {
  await request("/auth/me/api-key", { method: "DELETE" });
}

// --- Projets ----------------------------------------------------------------

export async function listProjects(): Promise<Project[]> {
  const data = await request<{ items: Project[] }>("/projects");
  return data.items;
}

export async function createProject(payload: {
  title: string;
  description?: string;
  default_language?: string;
}): Promise<Project> {
  return request<Project>("/projects", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

/** The project; question, items and text parts are those of search `searchId` (default: initial). */
export async function getProject(projectId: string, searchId?: string): Promise<Project> {
  return request<Project>(`/projects/${projectId}${qs({ search: searchId })}`);
}

export async function deleteProject(projectId: string): Promise<void> {
  await request<void>(`/projects/${projectId}`, { method: "DELETE" });
}

/** Deletes one article (its file, predictions, annotations, gold, search links cascade). LEAD/ADMIN. */
export async function deleteArticle(projectId: string, articleId: string): Promise<void> {
  await request<void>(`/projects/${projectId}/articles/${articleId}`, { method: "DELETE" });
}

/** Deletes a series of articles (e.g. the result of a search). LEAD/ADMIN. Returns the count. */
export async function bulkDeleteArticles(
  projectId: string,
  articleIds: string[]
): Promise<{ deleted: number }> {
  return request<{ deleted: number }>(`/projects/${projectId}/articles/bulk-delete`, {
    method: "POST",
    body: JSON.stringify({ article_ids: articleIds }),
  });
}

// --- Import (MODULE 2) ------------------------------------------------------

export async function queryVolume(
  projectId: string,
  query: string,
  source = "pubmed"
): Promise<{ count: number; max: number }> {
  return request<{ count: number; max: number }>(`/projects/${projectId}/query-volume`, {
    method: "POST",
    body: JSON.stringify({ query, source }),
  });
}

export async function triggerImport(
  projectId: string,
  query: string,
  source = "pubmed"
): Promise<{ job_id: string; status: string }> {
  return request<{ job_id: string; status: string }>(
    `/projects/${projectId}/import`,
    { method: "POST", body: JSON.stringify({ query, source }) }
  );
}

export interface ReferencesPreview {
  format: "list" | "bibtex" | "ris" | "csl" | "csv";
  count: number;
  with_doi: number;
  with_pmid: number;
  title_only: number;
  max: number;
}

/** List of references (DOI/PMID, BibTeX, RIS, CSL JSON, CSV): preview (dryRun) or import. */
export async function importReferences(
  projectId: string,
  content: string,
  dryRun: boolean
): Promise<ReferencesPreview> {
  return request<ReferencesPreview>(`/projects/${projectId}/import-references`, {
    method: "POST",
    body: JSON.stringify({ content, dry_run: dryRun }),
  });
}

export interface CitationPreview {
  selected: number;
  seeds: number;
  candidates: number;
  by_overlap: Record<string, number>;
  max: number;
}
export interface CitationRequest {
  selection: Selection;
  direction: "backward" | "forward" | "both";
  min_overlap: number;
  max_candidates: number;
}

/** Citation chaining: estimate (dryRun) or import of the candidates most linked to the seeds. */
export async function expandByCitations(
  projectId: string,
  body: CitationRequest,
  dryRun: boolean
): Promise<CitationPreview> {
  return request<CitationPreview>(`/projects/${projectId}/citations`, {
    method: "POST",
    body: JSON.stringify({ ...body, dry_run: dryRun }),
  });
}

export interface QueryCheck {
  count?: number;
  translation?: string;
  not_found?: string[];
  too_long?: boolean;
  recall?: { total: number; found: number; missing: string[] };
  error?: string;
}
export interface QueryAssist {
  reply: string;
  query: string | null;
  refused: boolean;
  check: QueryCheck | null;
}

/** Query assistant: a model proposes a query in the engine's syntax, the source verifies it. */
export async function assistQuery(
  projectId: string,
  body: {
    model: string;
    source?: string;
    messages: { role: "user" | "assistant"; content: string }[];
    seeds: string;
  }
): Promise<QueryAssist> {
  return request<QueryAssist>(`/projects/${projectId}/query-assistant`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export async function completeFulltext(projectId: string): Promise<void> {
  await request(`/projects/${projectId}/fulltext`, { method: "POST" });
}

export async function listJobs(projectId: string): Promise<ImportJob[]> {
  const data = await request<{ jobs: ImportJob[] }>(`/projects/${projectId}/jobs`);
  return data.jobs;
}

// --- Activity & traceability (spec 2026-11-03-activite-tracabilite) ---------

/** One in-progress job of the project (import / fulltext / analysis / benchmark). */
export interface ActiveProjectJob {
  kind: "import" | "fulltext" | "analysis" | "benchmark";
  id: string;
  status: "PENDING" | "RUNNING";
  /** import / fulltext: the query — analysis / benchmark: the search name (or null). */
  detail: string | null;
  /** import / fulltext / analysis / benchmark progress (or null). The connector
   * batch jobs (spec 2026-12-03-batch R5) carry the current file's position. */
  progress:
    | {
        done: number;
        total: number;
        model?: string;
        variant?: string;
        file_index?: number;
        file_count?: number;
        file_name?: string;
      }
    | null;
  /** benchmark: the models tested; analysis: [model_used]. */
  models: string[] | null;
  /** analysis / benchmark: the linked search (for the link), or null. */
  search_id: string | null;
  started_at: string | null;
}

/** Instance counters — no project information at all (§2). */
export interface GlobalActiveJobs {
  count: number;
  by_kind: { import: number; analysis: number; benchmark: number };
}

/** One recent action (import / analysis / benchmark) with its launcher (§3). */
export interface ActivityAction {
  type: "import" | "analysis" | "benchmark";
  id: string;
  /** Launcher's full_name, else email; null if created_by is unknown. */
  user: string | null;
  detail: string | null;
  status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED";
  started_at: string | null;
  finished_at: string | null;
  /** admin (global) mode only: the project's title. */
  project_title?: string | null;
}

/** The project's in-progress jobs (§1) — members only. */
export async function getActiveProjectJobs(projectId: string): Promise<{ jobs: ActiveProjectJob[] }> {
  return request(`/projects/${projectId}/jobs/active`);
}

/** The instance's in-progress job counters (§2) — any authenticated user. */
export async function getGlobalActiveJobs(): Promise<GlobalActiveJobs> {
  return request("/jobs/active");
}

/** The project's recent actions, with the launcher (§3) — members only. */
export async function getProjectActivity(projectId: string, limit = 20): Promise<{ actions: ActivityAction[] }> {
  return request(`/projects/${projectId}/activity?limit=${limit}`);
}

/** The instance's recent actions, all projects (§3) — admin only. */
export async function getAdminActivity(limit = 20): Promise<{ actions: ActivityAction[] }> {
  return request(`/admin/activity?limit=${limit}`);
}

export async function updateProject(
  projectId: string,
  patch: {
    text_sections?: string[];
    question?: string;
    fields?: SchemaField[];
    /** Project-level triage presets (no searchId; spec 2026-11-09 R1). */
    triage_policy?: { accept: number | null; reject: number | null } | null;
  },
  searchId?: string
): Promise<Project> {
  return request<Project>(`/projects/${projectId}${qs({ search: searchId })}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });
}

export async function generatePrompt(projectId: string, searchId?: string): Promise<PromptTemplate> {
  return request<PromptTemplate>(`/projects/${projectId}/prompts/generate${qs({ search: searchId })}`, {
    method: "POST",
  });
}

// --- Articles (MODULE 2/5) --------------------------------------------------

export type PredictionFilter = "AUTO_ACCEPTED" | "AUTO_REJECTED" | "NEEDS_HUMAN_REVIEW" | "NONE" | "TO_REVIEW";

export async function listArticles(
  projectId: string,
  page = 1,
  perPage = 50,
  status?: PredictionFilter,
  sort: "added" | "date_desc" | "date_asc" | "score_desc" = "added",
  answers: Record<string, string | boolean> = {},
  searchId?: string,
  text?: string,
  fulltext?: boolean,
  /** A specific run's results (a search's predictions by default). */
  run?: string
): Promise<{
  items: Article[];
  total: number;
  page: number;
  per_page: number;
  stats: Record<string, number>;
}> {
  const active = Object.fromEntries(Object.entries(answers).filter(([, v]) => v !== "" && v != null));
  const q =
    (status ? `&status=${status}` : "") +
    (searchId ? `&search=${searchId}` : "") +
    (text?.trim() ? `&q=${encodeURIComponent(text.trim())}` : "") +
    (fulltext != null ? `&fulltext=${fulltext}` : "") +
    (run ? `&run=${run}` : "") +
    `&sort=${sort}` +
    (Object.keys(active).length ? `&answers=${encodeURIComponent(JSON.stringify(active))}` : "");
  return request(`/projects/${projectId}/articles?page=${page}&per_page=${perPage}${q}`);
}

export async function getArticle(
  projectId: string,
  articleId: string,
  searchId?: string
): Promise<Article> {
  return request<Article>(`/projects/${projectId}/articles/${articleId}${qs({ search: searchId })}`);
}

export async function getPrediction(
  projectId: string,
  articleId: string,
  searchId?: string
): Promise<ArticlePrediction | null> {
  return request<ArticlePrediction | null>(
    `/projects/${projectId}/articles/${articleId}/prediction${qs({ search: searchId })}`
  );
}

export async function getReview(
  projectId: string,
  articleId: string,
  searchId?: string
): Promise<ArticleReview | null> {
  return request<ArticleReview | null>(
    `/projects/${projectId}/articles/${articleId}/annotation${qs({ search: searchId })}`
  );
}

export async function getArticleWithPrediction(
  projectId: string,
  articleId: string,
  searchId?: string
): Promise<{ article: Article; prediction: ArticlePrediction | null; review: ArticleReview | null }> {
  const article = await getArticle(projectId, articleId, searchId);
  const prediction = await getPrediction(projectId, articleId, searchId).catch(() => null);
  const review = await getReview(projectId, articleId, searchId).catch(() => null);
  return { article, prediction, review };
}

/** Manual upload of an article's PDF: the text is extracted and replaces the full text. */
export async function uploadArticlePdf(
  projectId: string,
  articleId: string,
  file: File,
  force = false,
  searchId?: string
): Promise<Article & { pdf_check?: "match" | "unverified" | "forced" }> {
  return request(`/projects/${projectId}/articles/${articleId}/fulltext${qs({ force, search: searchId })}`, {
    method: "POST",
    headers: { "Content-Type": "application/pdf" },
    body: file,
  });
}

/** Batch upload: links this PDF to the project article whose title / DOI it carries. */
export async function matchArticlePdf(
  projectId: string,
  file: File
): Promise<{ article_id: string; title: string | null; score: number }> {
  return request(`/projects/${projectId}/fulltext/match`, {
    method: "POST",
    headers: { "Content-Type": "application/pdf" },
    body: file,
  });
}

/** Imports an RO-Crate (zip exported by Diggypaper): creates a project and restores its content. */
export function importCrate(file: File): Promise<{ project_id: string; job_id: string }> {
  return request("/projects/import-crate", {
    method: "POST",
    headers: { "Content-Type": "application/zip" },
    body: file,
  });
}

/** Re-reads the article's PubMed record, then re-runs the search for its full text. */
export const searchArticleFulltext = (
  projectId: string,
  articleId: string,
  searchId?: string
): Promise<{ found: boolean; source: string | null; article: Article }> =>
  request(`/projects/${projectId}/articles/${articleId}/fulltext/search${qs({ search: searchId })}`, {
    method: "POST",
  });

export async function submitAnnotation(
  projectId: string,
  articleId: string,
  annotation: AnnotationPayload,
  searchId?: string,
  blind = false
): Promise<Review> {
  return request<Review>(`/projects/${projectId}/articles/${articleId}/annotation${qs({ search: searchId, blind })}`, {
    method: "POST",
    body: JSON.stringify(annotation),
  });
}

// --- Gold (MODULE 3) --------------------------------------------------------

export async function listGold(projectId: string, searchId?: string): Promise<GoldArticle[]> {
  const data = await request<{ items: GoldArticle[] }>(`/projects/${projectId}/gold${qs({ search: searchId })}`);
  return data.items;
}

/** Adds to the gold the latest re-review of the given articles (default: all re-reviewed articles). */
export const goldFromReviews = (
  projectId: string,
  opts: { articleIds?: string[]; refresh?: boolean } = {},
  searchId?: string
): Promise<{ added: number; updated: number; skipped: number }> =>
  request(`/projects/${projectId}/gold/from-reviews${qs({ search: searchId })}`, {
    method: "POST",
    body: JSON.stringify({
      ...(opts.articleIds ? { article_ids: opts.articleIds } : {}),
      ...(opts.refresh ? { refresh: true } : {}),
    }),
  });

export async function deleteGold(projectId: string, goldId: string): Promise<void> {
  await request(`/projects/${projectId}/gold/${goldId}`, { method: "DELETE" });
}

/** Undo a soft delete (spec 2026-12-20-corbeille R3): 409 ``gold_not_deleted``
 *  when not in the trash, 409 ``gold_already_active`` over an active twin (R7). */
export const restoreGold = (projectId: string, goldId: string): Promise<GoldArticle> =>
  request(`/projects/${projectId}/gold/${goldId}/restore`, { method: "POST" });

// --- Prompts (MODULE 3) -----------------------------------------------------

export async function createPrompt(
  projectId: string,
  payload: {
    version_number: string;
    title?: string;
    system_prompt?: string;
    user_prompt_schema?: string;
    prompt_type?: string;
  }
): Promise<PromptTemplate> {
  return request<PromptTemplate>(`/projects/${projectId}/prompts`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

// --- Models (MODULE 3) ------------------------------------------------------

/** The `/models` response: usable models + the number of active models on the
 *  server (spec 2026-12-04: `total` distinguishes S0 "none on the server" from
 *  S1 "none usable by this account"). */
export async function listModelsFull(
  projectId?: string
): Promise<{ items: ModelInfo[]; total: number }> {
  const q = projectId ? `?project_id=${projectId}` : "";
  return request<{ items: ModelInfo[]; total: number }>(`/models${q}`);
}

/** Models the user can use (in this project if `projectId`). */
export async function listModels(projectId?: string): Promise<ModelInfo[]> {
  return (await listModelsFull(projectId)).items;
}

export interface ModelShare {
  id: string;
  type: "user" | "project";
  label: string;
  email: string | null;
  project_id: string | null;
}

export const listModelShares = async (modelId: string): Promise<ModelShare[]> =>
  (await request<{ items: ModelShare[] }>(`/models/${modelId}/shares`)).items;

export const addModelShare = (modelId: string, target: { email?: string; project_id?: string }): Promise<void> =>
  request(`/models/${modelId}/shares`, { method: "POST", body: JSON.stringify(target) });

export const removeModelShare = (modelId: string, shareId: string): Promise<void> =>
  request(`/models/${modelId}/shares/${shareId}`, { method: "DELETE" });

export async function deleteModel(modelId: string): Promise<void> {
  await request(`/models/${modelId}`, { method: "DELETE" });
}

/** Undo a soft delete (spec 2026-12-20-corbeille R3): 200 + the model; 409
 *  ``model_not_deleted`` when not in the trash. Owner/admin only (R5). */
export const restoreModel = (modelId: string): Promise<ModelInfo> =>
  request(`/models/${modelId}/restore`, { method: "POST" });

export async function testInstalledModel(modelId: string): Promise<{ ok: boolean; error?: string }> {
  return request(`/models/${modelId}/test`, { method: "POST" });
}

export interface OllamaModel {
  name: string;
  size: number | null;
  registered: boolean;
}
export interface PullState {
  state: "running" | "done" | "error";
  status: string;
  completed: number;
  total: number;
  error?: string;
}

export interface HfModel {
  id: string;
  downloads: number;
  likes: number;
  decision?: boolean; // decision model (no chat): not installed via Ollama
}
export interface HfFile {
  file: string;
  quant?: string | null;
  size?: number | null;
  recommended?: boolean;
}

export async function searchHf(q: string): Promise<HfModel[]> {
  return (await request<{ items: HfModel[] }>(`/models/search?q=${encodeURIComponent(q)}`)).items;
}

export async function hfFiles(repo: string): Promise<{ items: HfFile[] }> {
  return request(`/models/hf/files?repo=${encodeURIComponent(repo)}`);
}

export async function installHf(payload: { repo: string; quant?: string }): Promise<void> {
  await request("/models/hf/install", { method: "POST", body: JSON.stringify(payload) });
}

export async function listOllama(): Promise<{
  items: OllamaModel[];
  pulls: Record<string, PullState>;
}> {
  return request("/models/ollama");
}

export async function pullOllama(name: string): Promise<void> {
  await request("/models/ollama/pull", { method: "POST", body: JSON.stringify({ name }) });
}

export interface ExternalModelInput {
  name: string;
  base_url: string;
  model: string;
  api_key?: string;
}

export async function testExternalModel(p: ExternalModelInput): Promise<{ ok: boolean; error?: string }> {
  return request("/models/external/test", { method: "POST", body: JSON.stringify(p) });
}

export async function listExternalModels(p: {
  base_url: string;
  api_key?: string;
}): Promise<{ ok: boolean; error?: string; models?: string[] }> {
  return request("/models/external/list", { method: "POST", body: JSON.stringify(p) });
}

export async function addExternalModel(p: ExternalModelInput): Promise<void> {
  await request("/models/external", { method: "POST", body: JSON.stringify(p) });
}

export async function registerOllama(name: string): Promise<void> {
  await request("/models/ollama/register", { method: "POST", body: JSON.stringify({ name }) });
}

// --- Benchmarks (MODULE 3) --------------------------------------------------

export interface BenchmarkCreate {
  models: string[];
  search_id?: string;
  variants?: BenchmarkVariant[];
  prompt_template_id?: string;
  use_gold?: boolean;
  gold_examples?: number;
}

export async function triggerBenchmark(
  projectId: string,
  payload: BenchmarkCreate
): Promise<{ run_id: string; status: string; calls?: number }> {
  return request<{ run_id: string; status: string; calls?: number }>(
    `/projects/${projectId}/benchmarks`,
    { method: "POST", body: JSON.stringify(payload) }
  );
}

export async function listBenchmarks(projectId: string): Promise<BenchmarkRun[]> {
  const data = await request<{ items: BenchmarkRun[] }>(
    `/projects/${projectId}/benchmarks`
  );
  return data.items;
}

export async function getBenchmark(
  projectId: string,
  runId: string
): Promise<BenchmarkRun> {
  return request<BenchmarkRun>(`/projects/${projectId}/benchmarks/${runId}`);
}

/** Article × (model, variant) grid of a benchmark, disagreements first. */
export const listBenchmarkArticles = (
  projectId: string,
  runId: string,
  opts: { disagree?: boolean; page?: number; perPage?: number } = {}
): Promise<{ total: number; page: number; per_page: number; items: BenchmarkArticleRow[] }> =>
  request(
    `/projects/${projectId}/benchmarks/${runId}/articles${qs({
      disagree: opts.disagree,
      page: String(opts.page ?? 1),
      per_page: String(opts.perPage ?? 25),
    })}`
  );

/** Aggregated votes per variant + the current user's own votes. */
export interface BenchmarkVotes {
  by_variant: Record<string, number>;
  my_votes: Record<string, string>; // article_id -> model_name
  total: number;
}

export async function getBenchmarkVotes(
  projectId: string,
  runId: string
): Promise<BenchmarkVotes> {
  return request<BenchmarkVotes>(`/projects/${projectId}/benchmarks/${runId}/votes`);
}

export async function castBenchmarkVote(
  projectId: string,
  runId: string,
  articleId: string,
  model: string,
  variant?: string | null
): Promise<void> {
  await request(`/projects/${projectId}/benchmarks/${runId}/articles/${articleId}/vote`, {
    method: "PUT",
    body: JSON.stringify({ model_name: model, variant: variant ?? null }),
  });
}

export async function removeBenchmarkVote(
  projectId: string,
  runId: string,
  articleId: string
): Promise<void> {
  await request(`/projects/${projectId}/benchmarks/${runId}/articles/${articleId}/vote`, {
    method: "DELETE",
  });
}

// --- Inference (MODULE 4) ---------------------------------------------------

export async function triggerInference(
  projectId: string,
  payload: {
    model: string;
    prefilter_model?: string;
    prompt_template_id?: string;
    resume?: boolean;
    search_id?: string;
    gold_examples?: number;
    instructions?: string;
    validate_with_gold?: boolean;
    /** Named output (exclusively with `overwrite_job_id`): the run's name. */
    name?: string;
    /** Replace this run's results (same lot): `name` must be absent. */
    overwrite_job_id?: string;
  }
): Promise<{ job_id: string; status: string }> {
  return request<{ job_id: string; status: string }>(
    `/projects/${projectId}/inference`,
    { method: "POST", body: JSON.stringify(payload) }
  );
}

export const cancelInference = (projectId: string): Promise<unknown> =>
  request(`/projects/${projectId}/inference/cancel`, { method: "POST" });

/** Stops the running import (LEAD/admin): articles already imported are kept. */
export const cancelImport = (projectId: string): Promise<unknown> =>
  request(`/projects/${projectId}/import/cancel`, { method: "POST" });

export const cancelBenchmark = (projectId: string, runId: string): Promise<unknown> =>
  request(`/projects/${projectId}/benchmarks/${runId}/cancel`, { method: "POST" });

// Pause / resume of a job (spec 2026-12-08-pause-reprise-jobs): lead only,
// PAUSED keeps the progress; resume re-queues from the checkpoint.
export const pauseImportJob = (projectId: string, jobId: string): Promise<unknown> =>
  request(`/projects/${projectId}/import/jobs/${jobId}/pause`, { method: "POST" });

export const resumeImportJob = (projectId: string, jobId: string): Promise<unknown> =>
  request(`/projects/${projectId}/import/jobs/${jobId}/resume`, { method: "POST" });

export const pauseInferenceJob = (projectId: string, jobId: string): Promise<unknown> =>
  request(`/projects/${projectId}/inference/jobs/${jobId}/pause`, { method: "POST" });

export const resumeInferenceJob = (projectId: string, jobId: string): Promise<unknown> =>
  request(`/projects/${projectId}/inference/jobs/${jobId}/resume`, { method: "POST" });

export const pauseBenchmark = (projectId: string, runId: string): Promise<unknown> =>
  request(`/projects/${projectId}/benchmarks/${runId}/pause`, { method: "POST" });

export const resumeBenchmark = (projectId: string, runId: string): Promise<unknown> =>
  request(`/projects/${projectId}/benchmarks/${runId}/resume`, { method: "POST" });

/** Relaunch a finished run (same configuration); the original stays in the history. */
export const rerunBenchmark = (
  projectId: string,
  runId: string
): Promise<{ run_id: string; status: string }> =>
  request(`/projects/${projectId}/benchmarks/${runId}/rerun`, { method: "POST" });

/** Re-run only the failed predictions of a completed run (provider errors, invalid JSON). */
export const retryBenchmarkErrors = (
  projectId: string,
  runId: string
): Promise<{ run_id: string; status: string; errors: number }> =>
  request(`/projects/${projectId}/benchmarks/${runId}/retry-errors`, { method: "POST" });

/** Delete a finished benchmark run and its results (LEAD). */
export const deleteBenchmark = (projectId: string, runId: string): Promise<unknown> =>
  request(`/projects/${projectId}/benchmarks/${runId}`, { method: "DELETE" });

/** Undo a soft delete (spec 2026-12-20-corbeille R3): 409 ``benchmark_not_deleted``
 *  when the run is not in the trash. */
export const restoreBenchmark = (projectId: string, runId: string): Promise<BenchmarkRun> =>
  request(`/projects/${projectId}/benchmarks/${runId}/restore`, { method: "POST" });

/** Latest job of the search; with ``active``, the project's current job (all searches). */
export async function getInference(
  projectId: string,
  searchId?: string,
  active = false
): Promise<InferenceJob | null> {
  const r = await request<{ job: InferenceJob | null }>(
    `/projects/${projectId}/inference${qs({ search: searchId, active: active ? "true" : undefined })}`
  );
  return r.job;
}

// --- Re-run & comparison (spec 2026-11-07) ----------------------------------

/**
 * Re-runs the same search with another model: a NEW job, previous predictions kept —
 * or, with ``overwrite_job_id``, replaces that run's results in place (same lot, same name).
 */
export const rerunSearch = (
  projectId: string,
  searchId: string,
  model: string,
  opts?: { overwrite_job_id?: string }
): Promise<{ job_id: string; status: string }> =>
  request(`/projects/${projectId}/searches/${searchId}/rerun`, {
    method: "POST",
    body: JSON.stringify({ model, ...(opts?.overwrite_job_id ? { overwrite_job_id: opts.overwrite_job_id } : {}) }),
  });

/** The search's runs (inference jobs), newest first. */
export const listSearchJobs = (
  projectId: string,
  searchId: string
): Promise<{ jobs: InferenceJob[] }> =>
  request(`/projects/${projectId}/searches/${searchId}/jobs`);

/** Deletes a finished run and its results (LEAD). */
export const deleteSearchJob = (
  projectId: string,
  searchId: string,
  jobId: string
): Promise<void> =>
  request(`/projects/${projectId}/searches/${searchId}/jobs/${jobId}`, { method: "DELETE" });

export interface ComparisonRow {
  article_id: string;
  title: string | null;
  decision_a: unknown;
  decision_b: unknown;
  confidence_a: number | null;
  confidence_b: number | null;
  agree: boolean;
}

export interface Comparison {
  n: number;
  n_agree: number;
  agreement: number | null;
  model_a: { name: string; version: string | null };
  model_b: { name: string; version: string | null };
  n_excluded: number;
  rows: ComparisonRow[];
  disagreements: Array<{
    article_id: string;
    title: string | null;
    decision_a: unknown;
    decision_b: unknown;
  }>;
}

/** Two jobs of the same search compared article by article (intersection). */
export const getComparison = (
  projectId: string,
  searchId: string,
  jobA: string,
  jobB: string
): Promise<Comparison> =>
  request(`/projects/${projectId}/searches/${searchId}/comparison${qs({ job_a: jobA, job_b: jobB })}`);

// --- Reviewer agreement (humans & AI, PRISMA metrics) -----------------------

export interface AgreementField {
  field: string;
  n: number;
  n_agree: number;
  acc: number | null;
  kappa: number | null;
}
export interface AgreementDisagreement {
  article_id: string;
  title: string | null;
  value_a: unknown;
  value_b: unknown;
  fields_diff?: Record<string, { a: unknown; b: unknown }>;
}
export interface Agreement {
  humans: {
    user_a: { id: string; email: string } | null;
    user_b: { id: string; email: string } | null;
    n: number;
    n_agree: number;
    acc: number | null;
    kappa: number | null;
    by_field: AgreementField[];
    disagreements: AgreementDisagreement[];
  };
  ai: {
    model: string;
    user: { id: string; email: string } | null;
    n: number;
    n_agree: number;
    acc: number | null;
    kappa: number | null;
  } | null;
  disagreements: AgreementDisagreement[];
  n_reviewers: number;
  reviewers: { id: string; email: string; count: number }[];
  summary: string;
}
export const getAgreement = (
  projectId: string,
  searchId: string,
  params: { user_a?: string; user_b?: string; model?: string } = {}
): Promise<Agreement> =>
  request(`/projects/${projectId}/searches/${searchId}/agreement${qs(params)}`);

// --- Settings (MODULE 7, admin) --------------------------------------------

export type SettingsScope = "GLOBAL" | "PROJECT" | "USER";

/** Values from the server environment (.env): they apply while the database is empty. */
export type EnvSettings = Record<string, { set: boolean; value: string | null }>;
export const getEnvSettings = (): Promise<EnvSettings> => request("/admin/settings/env");

export interface DiskStatus {
  total: number;
  used: number;
  free: number;
  percent: number;
  low: boolean;
  alert_percent: number;
  alert_free_gb: number;
}
export interface StorageProject {
  id: string;
  title: string;
  articles: number;
  pdf_bytes: number;
  last_activity: string;
  idle_days: number;
  warned_at: string | null;
  delete_on: string | null;
}
export interface Storage {
  disk: DiskStatus;
  db_bytes: number | null;
  pdf_bytes: number;
  retention_days: number;
  grace_days: number;
  projects: StorageProject[];
}
export const getStorageStatus = (): Promise<DiskStatus> => request("/admin/storage/status");
export const getStorage = (): Promise<Storage> => request("/admin/storage");
/** "Keep this project": cancels the scheduled deletion due to inactivity. */
export const keepProject = (projectId: string): Promise<{ kept_at: string }> =>
  request(`/projects/${projectId}/keep`, { method: "POST" });

export async function getSettings(params?: {
  scope?: SettingsScope;
  project_id?: string;
  user_id?: string;
}): Promise<Record<string, Record<string, string | null>>> {
  const qs = new URLSearchParams();
  if (params?.scope) qs.set("scope", params.scope);
  if (params?.project_id) qs.set("project_id", params.project_id);
  if (params?.user_id) qs.set("user_id", params.user_id);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return request<Record<string, Record<string, string | null>>>(
    `/admin/settings${suffix}`
  );
}

export async function updateSettings(payload: {
  scope: SettingsScope;
  project_id?: string;
  user_id?: string;
  values: Record<string, string>;
}): Promise<Record<string, Record<string, string | null>>> {
  return request<Record<string, Record<string, string | null>>>("/admin/settings", {
    method: "PUT",
    body: JSON.stringify(payload),
  });
}

export async function testSmtp(to?: string): Promise<{ sent: boolean; error?: string }> {
  return request<{ sent: boolean; error?: string }>("/admin/settings/smtp/test", {
    method: "POST",
    body: JSON.stringify({ to: to ?? null }),
  });
}

// --- Utilisateur (RGPD) -----------------------------------------------------

export interface OllamaCapability {
  mode: "docker" | "host" | "off";
  configured: boolean;
  reachable: boolean;
}
export interface ModelRecommendation {
  profile: "small" | "medium" | "large" | "gpu";
  slow_cpu: boolean; // CPU without AVX2: inference 2 to 3 times slower
  models: { tag: string; ram_gb: number; kind: "tiny" | "small" | "moe" | "gpu"; fits: boolean }[];
}
export interface ModelCapabilities {
  ollama: OllamaCapability;
  hardware: { cores: number; ram_gb: number; avx: boolean; avx2: boolean; avx512: boolean; gpu: boolean };
  recommendation: ModelRecommendation;
}
export const getModelCapabilities = (): Promise<ModelCapabilities> => request("/models/capabilities");

// --- Team + export ----------------------------------------------------------

export interface Member {
  user_id: string;
  email: string;
  full_name: string | null;
  role: "LEAD" | "ANNOTATOR";
}

export const listMembers = async (projectId: string): Promise<Member[]> =>
  (await request<{ items: Member[] }>(`/projects/${projectId}/members`)).items;

export const inviteMember = (
  projectId: string,
  email: string,
  role: Member["role"],
  language?: string
): Promise<{ status: "added" | "invited"; email_sent: boolean; link: string | null }> =>
  request(`/projects/${projectId}/members/invite`, {
    method: "POST",
    body: JSON.stringify({ email, role, language }),
  });

export const removeMember = (projectId: string, userId: string): Promise<void> =>
  request(`/projects/${projectId}/members/${userId}`, { method: "DELETE" });

/** Download link for the Excel workbook (the auth cookie is enough). */
export const exportUrl = (projectId: string, searchId?: string): string =>
  `${API_BASE}/projects/${projectId}/export.xlsx${qs({ search: searchId })}`;

/** Download link for the ZIP of the search's stored PDFs (same auth/scoping as the xlsx). */
export const exportPdfsUrl = (projectId: string, searchId?: string): string =>
  `${API_BASE}/projects/${projectId}/export/pdfs${qs({ search: searchId })}`;

/** Download preflight: the ZIP is a plain link, its 404/413/429 would only show as a failed download. */
export const checkExportPdfs = (projectId: string, searchId?: string): Promise<void> =>
  request(`/projects/${projectId}/export/pdfs/check${qs({ search: searchId })}`);

/** Stored-PDF route of one article (P-3): opens inline in a new tab. */
export const articlePdfUrl = (projectId: string, articleId: string): string =>
  `${API_BASE}/projects/${projectId}/articles/${articleId}/pdf`;

/** RIS references (Zotero, EndNote, Mendeley...) or BibTeX, with the same filters as the list. */
export function referencesUrl(
  projectId: string,
  fmt: "ris" | "bib",
  status?: string,
  answers: Record<string, string> = {},
  searchId?: string,
  text?: string,
  fulltext?: boolean
): string {
  const active = Object.fromEntries(Object.entries(answers).filter(([, v]) => v !== ""));
  const q = new URLSearchParams();
  if (searchId) q.set("search", searchId);
  if (fulltext != null) q.set("fulltext", String(fulltext));
  if (text?.trim()) q.set("q", text.trim());
  if (status) q.set("status", status);
  if (Object.keys(active).length) q.set("answers", JSON.stringify(active));
  const qs = q.toString();
  return `${API_BASE}/projects/${projectId}/export.${fmt}${qs ? `?${qs}` : ""}`;
}

export interface CrateExport {
  id: string;
  status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED";
  result: { done?: number; total?: number; size?: number; articles?: number; pdf?: number } | null;
  error: string | null;
  created_at: string | null;
  download: boolean;
}

/** Deletes a question (search) — lead only; the default question cannot be deleted. */
export const deleteSearch = (projectId: string, searchId: string): Promise<void> =>
  request(`/projects/${projectId}/searches/${searchId}`, { method: "DELETE" });

export const prismaPdfUrl = (projectId: string, lang: string, searchId?: string): string =>
  `${API_BASE}/projects/${projectId}/prisma.pdf${qs({ lang, search: searchId })}`;

/** PRISMA 2020 diagram (SVG); ``lang`` = label language. ``stamp`` (cache-bust):
 * a truthy value appends `t=stamp` so an edited question never shows a stale diagram. */
export const prismaUrl = (projectId: string, lang: string, searchId?: string, stamp?: number): string =>
  `${API_BASE}/projects/${projectId}/prisma.svg${qs({ lang, search: searchId, t: stamp || undefined })}`;

/** RO-Crate (.zip): background task (e-mail at the end) then download. */
export const startCrateExport = (projectId: string, searchId?: string): Promise<CrateExport> =>
  request(`/projects/${projectId}/export/crate${qs({ search: searchId })}`, { method: "POST" });
export const getCrateExport = (projectId: string, searchId?: string): Promise<CrateExport | null> =>
  request(`/projects/${projectId}/export/crate${qs({ search: searchId })}`);
export const crateDownloadUrl = (projectId: string, jobId: string): string =>
  `${API_BASE}/projects/${projectId}/export/crate/${jobId}/download`;

/** Options de l'export tabulaire (spec 2026-12-17-export-tabulaire §1) : seules
 *  les valeurs NON défaut sont transmises — un clic sans changement garde le
 *  contrat actuel à l'identique. */
export interface XlsxExportOpts {
  format?: "xlsx" | "csv" | "csv.gz";
  preset?: "full" | "lite";
  include_unpredicted?: boolean;
}

/** Excel / CSV / CSV.gz (.xlsx) : same background pattern as the RO-Crate
 *  (spec 2026-12-17). `opts` transmis tels quels — pas via `qs`, qui omettrait
 *  `include_unpredicted=false`. */
export const startXlsxExport = (
  projectId: string,
  searchId?: string,
  opts?: XlsxExportOpts
): Promise<CrateExport> => {
  const q = new URLSearchParams();
  if (searchId) q.set("search", searchId);
  if (opts?.format) q.set("format", opts.format);
  if (opts?.preset) q.set("preset", opts.preset);
  if (opts?.include_unpredicted !== undefined)
    q.set("include_unpredicted", String(opts.include_unpredicted));
  const suffix = q.toString() ? `?${q.toString()}` : "";
  return request(`/projects/${projectId}/export/xlsx${suffix}`, { method: "POST" });
};
export const getXlsxExport = (projectId: string, searchId?: string): Promise<CrateExport | null> =>
  request(`/projects/${projectId}/export/xlsx${qs({ search: searchId })}`);
export const xlsxDownloadUrl = (projectId: string, jobId: string): string =>
  `${API_BASE}/projects/${projectId}/export/xlsx/${jobId}/download`;

// --- Account administration --------------------------------------------------

export interface AdminUser {
  id: string;
  email: string;
  full_name: string | null;
  role: "ADMIN" | "RESEARCHER";
  language_preference: string | null;
  is_active: boolean;
  can_create_projects: boolean;
  anonymized: boolean;
  created_at: string | null;
  projects: number;
  created_projects: number;
  models: number;
  annotations: number;
}

export interface AdminInvitation {
  id: string;
  email: string;
  language: string;
  project: string | null;
  role: string | null;
  invited_by: string | null;
  created_at: string | null;
}

export interface AdminProject {
  id: string;
  title: string;
  created_by: string | null;
  created_at: string | null;
  members: number;
  articles: number;
}

export const listAdminUsers = async (): Promise<AdminUser[]> =>
  (await request<{ items: AdminUser[] }>("/admin/users")).items;

export const patchAdminUser = (
  id: string,
  patch: Partial<Pick<AdminUser, "full_name" | "role" | "language_preference" | "is_active" | "can_create_projects">>
): Promise<void> => request(`/admin/users/${id}`, { method: "PATCH", body: JSON.stringify(patch) });

export const deleteAdminUser = (
  id: string,
  deleteTheirProjects: boolean
): Promise<{ deleted_projects: number; orphaned_projects: string[] }> =>
  request(`/admin/users/${id}?delete_their_projects=${deleteTheirProjects}`, { method: "DELETE" });

export const inviteCreator = (
  email: string,
  language: string
): Promise<{ email_sent: boolean; link: string | null }> =>
  request("/auth/invite", {
    method: "POST",
    body: JSON.stringify({ email, language, can_create_projects: true }),
  });

export const purgeOrphanUsers = (): Promise<{ deleted: number }> =>
  request("/admin/users/purge-orphans", { method: "POST" });

export const listAdminInvitations = async (): Promise<AdminInvitation[]> =>
  (await request<{ items: AdminInvitation[] }>("/admin/invitations")).items;

export const resendInvitation = (id: string): Promise<{ email_sent: boolean; link: string | null }> =>
  request(`/admin/invitations/${id}/resend`, { method: "POST" });

export const revokeInvitation = (id: string): Promise<void> =>
  request(`/admin/invitations/${id}`, { method: "DELETE" });

export const listAdminProjects = async (): Promise<AdminProject[]> =>
  (await request<{ items: AdminProject[] }>("/admin/projects")).items;

// --- Searches (a question posed to a batch of articles) ----------------------

export const listSearches = async (projectId: string): Promise<SearchInfo[]> =>
  (await request<{ items: SearchInfo[] }>(`/projects/${projectId}/searches`)).items;

/** Number of articles matching the selection (before creating the search). */
export const previewSelection = async (projectId: string, selection: Selection): Promise<number> =>
  (
    await request<{ count: number }>(`/projects/${projectId}/searches/preview`, {
      method: "POST",
      body: JSON.stringify(selection),
    })
  ).count;

// --- Results index + results-mode chat (spec 2026-11-09-sous-analyse-criteres §4)

/** State of the results index of a search (distinct scope from the corpus index). */
export interface ResultsIndexState {
  status: "ready" | "indexing" | "failed" | "not_started" | "empty";
  done: number;
  total: number;
}
export const getResultsIndex = (projectId: string, searchId: string): Promise<ResultsIndexState> =>
  request(`/projects/${projectId}/searches/${searchId}/results-index`);
/** Re-triggers the results indexing pass (retry — lead only). */
export const triggerResultsIndex = (projectId: string, searchId: string): Promise<void> =>
  request(`/projects/${projectId}/searches/${searchId}/results-index`, { method: "POST" });

export interface SearchCreate {
  name?: string; // vide : AAMMJJ-n
  question?: string;
  fields?: SchemaField[];
  text_sections?: string[];
  kind?: SearchKind;
  selection: Selection;
  /** Scheduled analysis: starts when the source search (selection.from_search_id) finishes. */
  schedule?: { model: string; prefilter_model?: string; instructions?: string };
}

export const createSearch = (projectId: string, payload: SearchCreate): Promise<SearchInfo> =>
  request(`/projects/${projectId}/searches`, { method: "POST", body: JSON.stringify(payload) });

/** Duplicate a standard search into another project (spec 2026-12-03 R1–R5). */
export const duplicateSearch = (
  projectId: string,
  searchId: string,
  targetProjectId: string,
  name?: string
): Promise<SearchInfo> =>
  request(`/projects/${projectId}/searches/${searchId}/duplicate`, {
    method: "POST",
    body: JSON.stringify({ target_project_id: targetProjectId, ...(name ? { name } : {}) }),
  });

// --- Watches (corpus watch / veille) -----------------------------------------

/** One alert criterion (spec 2026-11-08-criteres-veille). */
export interface WatchCriterion {
  kind: "field" | "free";
  field_key?: string;
  question?: string;
  expected: boolean | string;
  conf_min?: number | null;
  conf_max?: number | null;
}

/** Snapshot of the last pass: `{run_at, found, imported, new, matched, matched_ids}`. */
export interface Watch {
  id: string;
  source: string;
  source_name: string;
  query: string;
  date_from: string | null;
  search: { id: string; name: string } | null;
  match_threshold: number | null; // legacy watches only (criteria is null)
  notify_all: boolean;
  criteria: WatchCriterion[] | null;
  combine: "AND" | "OR" | null;
  last_run_at: string | null;
  last_matched: {
    run_at?: string | null;
    found?: number;
    imported?: number;
    matched?: number;
    matched_ids?: string[];
    matched_details?: { id: string; title: string | null; pmid: string | null; confidence: number | null }[];
    new?: string[];
    job_id?: string | null;
    note?: string;
  } | null;
  status: "ACTIVE" | "PAUSED";
  created_by: string | null;
  created_at: string | null;
  /** ISO 8601 — set only by the trash listing (GET /watches/deleted, spec 2026-12-20). */
  deletedAt?: string | null;
}

export interface WatchCreate {
  source: string;
  query: string;
  search_id: string;
  date_from?: string | null;
  notify_all?: boolean;
  criteria?: WatchCriterion[] | null;
  combine?: "AND" | "OR" | null;
}

export interface WatchUpdate {
  status?: "ACTIVE" | "PAUSED";
  notify_all?: boolean;
  criteria?: WatchCriterion[] | null;
  combine?: "AND" | "OR" | null;
}

export const listWatches = async (projectId: string): Promise<Watch[]> =>
  (await request<{ items: Watch[] }>(`/projects/${projectId}/watches`)).items;

/** The trash (spec 2026-12-20): soft-deleted watches, most recent first, + deletedAt. */
export const listDeletedWatches = async (projectId: string): Promise<Watch[]> =>
  (await request<{ items: Watch[] }>(`/projects/${projectId}/watches/deleted`)).items;

/** Undo a soft delete: the watch is back in the active list; 409 when not in the trash. */
export const restoreWatch = (projectId: string, watchId: string): Promise<Watch> =>
  request(`/projects/${projectId}/watches/${watchId}/restore`, { method: "POST" });

// --- Trash (corbeille commune, spec 2026-12-20 §3/§4) ------------------------

/** One soft-deleted element of the shared trash (GET /trash): project-scoped
 *  restores (watches/gold/benchmarks) use the item's own projectId (its source
 *  project); a null projectId falls back to the host page's project. */
export interface TrashItem {
  type: "watches" | "models" | "gold" | "benchmarks";
  id: string;
  label: string;
  /** ISO 8601 — null only for rows stamped before the deleted_at column (R12). */
  deletedAt: string | null;
  /** Displayed name (full_name or email) — null when the deleter is unknown. */
  deletedBy: string | null;
  /** Source project of the item — null for models (their restore is not
   *  project-scoped) and legacy rows; the host page's project is the fallback. */
  projectId: string | null;
}

/** The shared trash: everything soft-deleted and accessible to the caller (R5),
 *  most recent first. The search filter is client-side (R6) — no ``?q=``. */
export const listTrash = async (): Promise<TrashItem[]> =>
  (await request<{ items: TrashItem[] }>(`/trash`)).items;

export const createWatch = (projectId: string, payload: WatchCreate): Promise<Watch> =>
  request(`/projects/${projectId}/watches`, { method: "POST", body: JSON.stringify(payload) });

export const updateWatch = (projectId: string, watchId: string, patch: WatchUpdate): Promise<Watch> =>
  request(`/projects/${projectId}/watches/${watchId}`, { method: "PATCH", body: JSON.stringify(patch) });

export const deleteWatch = (projectId: string, watchId: string): Promise<void> =>
  request(`/projects/${projectId}/watches/${watchId}`, { method: "DELETE" });

/** Run one pass now (re-push + import + analyze). Returns the watch once the pass is done. */
export const runWatch = (projectId: string, watchId: string): Promise<Watch> =>
  request(`/projects/${projectId}/watches/${watchId}/run`, { method: "POST" });

/** RAG semantic result (one vectorized section). */
export interface SemanticResult {
  article: { id: string; title: string | null; pmid: string | null; doi: string | null };
  section_title: string | null;
  excerpt: string;
  score: number;
}

/** Hybrid semantic search over the project's vectorized corpus (RAG). */
export const semanticSearch = (projectId: string, query: string, limit = 20): Promise<{ results: SemanticResult[]; indexed: boolean }> =>
  request(`/projects/${projectId}/semantic-search`, { method: "POST", body: JSON.stringify({ query, limit }) });

/** Manually (re)index the project corpus (lead). Enqueues the Celery task. */
export const triggerVectorize = (projectId: string): Promise<{ task_id: string; queued: boolean }> =>
  request(`/projects/${projectId}/vectorize`, { method: "POST" });

/** Live status of the corpus index + the current (re)indexing run (RAG). */
export interface VectorizeProgress {
  status: "IDLE" | "RUNNING" | "DONE" | "ERROR" | null;
  total: number;
  done: number;
  model: string | null;
  started_at: string | null;
  finished_at: string | null;
  indexed: boolean;
}

/**
 * Cheap status read for the index: replaces the previous probe (a fake
 * semantic search that loaded every section just to learn ``indexed``).
 */
export const getVectorizeProgress = (projectId: string): Promise<VectorizeProgress> =>
  request(`/projects/${projectId}/vectorize-progress`);

// --- Chat RAG (spec 2026-11-07-chat-rag §5) ----------------------------------

/** A cited section of the corpus (the `[n]` markers of the streamed answer). */
export interface ChatCitation {
  n: number;
  article_id: string;
  title: string;
  excerpt: string;
}

/** Terminal payload of a streamed answer. */
export interface ChatDone {
  full_text: string;
  model: string;
  n_citations: number;
}

/**
 * Streams a Chat RAG answer (POST → SSE, so a fetch ReadableStream — no
 * EventSource, which is GET-only). Pre-stream failures (403/400/409) reject
 * with an ApiError; mid-stream failures surface as an ``error`` SSE event
 * (onError) and the promise still resolves. Resolves with the ``done``
 * payload (or undefined if the stream ended without it).
 */
export async function streamChat(
  projectId: string,
  body: {
    question: string;
    model: string;
    history?: { role: "user" | "assistant"; content: string }[];
    /** Optional scope: limit the context to the articles of this search. */
    search_id?: string;
    /** "results" = the triple context of the search's results (requires search_id). */
    mode?: "corpus" | "results";
  },
  onToken?: (chunk: string) => void,
  onCitations?: (citations: ChatCitation[]) => void,
  onDone?: (done: ChatDone) => void,
  onError?: (detail: string) => void,
  signal?: AbortSignal
): Promise<ChatDone | undefined> {
  const resp = await fetch(`${API_BASE}/projects/${projectId}/chat`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (resp.status === 401 && shouldRedirectOn401(`/projects/${projectId}/chat`)) {
    window.location.href = loginRedirectHref(location.pathname, location.search);
    return new Promise<undefined>(() => {});
  }
  if (!resp.ok || !resp.body) {
    let detail = resp.statusText;
    try {
      const j = await resp.json();
      detail = errorDetail(j) ?? detail;
    } catch {
      /* no JSON body */
    }
    throw new ApiError(resp.status, detail);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let done: ChatDone | undefined;
  for (;;) {
    const { value, done: eof } = await reader.read();
    if (eof) break;
    buffer += decoder.decode(value, { stream: true });
    let sep = buffer.indexOf("\n\n");
    while (sep !== -1) {
      const frame = buffer.slice(0, sep);
      buffer = buffer.slice(sep + 2);
      let event = "message";
      const dataLines: string[] = [];
      for (const line of frame.split("\n")) {
        if (line.startsWith("event: ")) event = line.slice(7).trim();
        else if (line.startsWith("data: ")) dataLines.push(line.slice(6));
      }
      if (dataLines.length) {
        try {
          const data: unknown = JSON.parse(dataLines.join("\n"));
          if (event === "token") onToken?.((data as { t: string }).t);
          else if (event === "citations") onCitations?.(data as ChatCitation[]);
          else if (event === "done") {
            done = data as ChatDone;
            onDone?.(done);
          } else if (event === "error") onError?.((data as { detail: string }).detail);
        } catch {
          /* malformed frame: skip */
        }
      }
      sep = buffer.indexOf("\n\n");
    }
  }
  return done;
}
