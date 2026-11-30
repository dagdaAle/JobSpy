import type {
  Application,
  ApplicationEvent,
  AutoApplyRun,
  ManualApplication,
  AnalyticsResponse,
  ChannelRequest,
  ChannelsResponse,
  Cv,
  CvSummary,
  CvReview,
  CvPatch,
  CvPdfCheck,
  MatchReport,
  TailorProposal,
  JobsResponse,
  JobDetailResponse,
  LogsResponse,
  SearchRequest,
  StatusResponse,
  Verdict,
  FreehireCompany,
  FreehireResult,
} from "./types";

export async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    // Never serve GETs from the browser HTTP cache — otherwise an immediate
    // refetch after a mutation can return stale data and revert the UI.
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = Array.isArray(body?.detail) ? body.detail.map((e: { msg: string }) => e.msg).join("; ") : body?.detail ?? detail;
    } catch {
      /* ignore */
    }
    // status lets callers tell e.g. 409 (CV changed) from other failures
    throw Object.assign(new Error(detail), { status: res.status });
  }
  return res.json() as Promise<T>;
}

// The backend returns feedback as { job_url: "like" } (a bare verdict string);
// the rest of the app expects { job_url: { verdict: "like" } }. Normalize here.
function normVerdict(v: unknown): { verdict?: "like" | "dislike" } {
  if (typeof v === "string") return { verdict: v as "like" | "dislike" };
  return (v as { verdict?: "like" | "dislike" }) ?? {};
}
function normJobs(res: JobsResponse): JobsResponse {
  const feedback: Record<string, { verdict?: "like" | "dislike" }> = {};
  for (const [url, v] of Object.entries(res.feedback ?? {})) feedback[url] = normVerdict(v);
  return { ...res, feedback };
}

export const api = {
  status: () => req<StatusResponse>("/status"),

  analytics: () => req<AnalyticsResponse>("/analytics"),

  jobs: (archived = false) => req<JobsResponse>(`/jobs?archived=${archived}`).then(normJobs),
  applications: () => req<JobsResponse>("/applications").then(normJobs),
  saveApplication: (body: Application) => req<{ ok: boolean }>("/applications", {
    method: "POST", body: JSON.stringify(body),
  }),
  createManualApplication: (body: ManualApplication) => req<{ ok: boolean; job_url: string }>("/applications/manual", { method: "POST", body: JSON.stringify(body) }),
  applicationHistory: (url: string) => req<{ events: ApplicationEvent[] }>(`/applications/history?url=${encodeURIComponent(url)}`),
  addApplicationNote: (body: { job_url: string; text: string; occurred_on: string }) => req<{ ok: boolean }>("/applications/notes", { method: "POST", body: JSON.stringify(body) }),
  startAutoApply: (body: { job_url: string; dry_run: boolean }) => req<{ run_id: string; status: string }>("/applications/auto", { method: "POST", body: JSON.stringify(body) }),
  autoApply: (url: string) => req<AutoApplyRun>(`/applications/auto?url=${encodeURIComponent(url)}`),
  autoApplyProofUrl: (url: string) => `/applications/auto/proof?url=${encodeURIComponent(url)}`,
  analyzeJob: (url: string) => req<{ ok: boolean }>(`/jobs/analyze?url=${encodeURIComponent(url)}`, { method: "POST" }),
  freehireCompanies: (q: string) => req<{ companies: FreehireCompany[] }>(`/freehire/companies?q=${encodeURIComponent(q)}`),
  freehireSearch: (p: { q: string; location: string; remote: boolean; days: number }) =>
    req<{ results: FreehireResult[] }>(`/freehire/search?${new URLSearchParams({
      q: p.q, location: p.location, remote: String(p.remote), ...(p.days ? { days: String(p.days) } : {}),
    })}`),
  freehireSave: (slug: string) => req<{ job_url: string; created: boolean }>("/freehire/save", {
    method: "POST", body: JSON.stringify({ slug }),
  }),
  restore: (url: string) => req<{ ok: boolean }>(`/jobs/restore?url=${encodeURIComponent(url)}`, { method: "POST" }),

  search: (body: SearchRequest) =>
    req<JobsResponse>("/search", {
      method: "POST",
      body: JSON.stringify(body),
    }).then(normJobs),

  job: (jobUrl: string) =>
    req<JobDetailResponse>(`/job?url=${encodeURIComponent(jobUrl)}`).then((r) => ({
      ...r,
      feedback: r.feedback ? normVerdict(r.feedback) : null,
    })),

  feedback: (jobUrl: string, verdict: Verdict | null, meta?: Partial<{ title: string; company: string; site: string }>) =>
    req<{ ok: boolean }>("/feedback", {
      method: "POST",
      body: JSON.stringify({ job_url: jobUrl, verdict, ...meta }),
    }),

  channels: () => req<ChannelsResponse>("/channels"),

  createChannel: (body: ChannelRequest) =>
    req<{ channel: unknown; new_count: number }>("/channels", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  updateChannel: (id: number, body: Partial<ChannelRequest>) =>
    req<{ channel: unknown }>(`/channels/${id}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  deleteChannel: (id: number) =>
    req<{ ok: boolean; id: number }>(`/channels/${id}`, { method: "DELETE" }),

  refreshChannel: (id: number) =>
    req<{ ok: boolean; id: number; new_count: number }>(
      `/channels/${id}/refresh`,
      { method: "POST" },
    ),

  channelJobs: (id: number) =>
    req<JobsResponse>(`/channels/${id}/jobs`).then(normJobs),

  logs: (limit = 300) => req<LogsResponse>(`/logs?limit=${limit}`),

  exportUrl: (format: "csv" | "xlsx") => `/export?format=${format}`,

  cvs: () => req<{ cvs: CvSummary[] }>("/cvs"),
  cv: (id: number) => req<{ cv: Cv }>(`/cvs/${id}`),
  createCv: (body: { name: string; markdown: string }) => req<{ id: number }>("/cvs", { method: "POST", body: JSON.stringify(body) }),
  uploadCv: (name: string, file: File) => req<{ id: number }>(`/cvs/upload?name=${encodeURIComponent(name)}`, {
    method: "POST", body: file, headers: { "Content-Type": "application/pdf" },
  }),
  updateCv: (id: number, body: { name?: string; markdown?: string; template?: "europass" | "classic" }) => req<{ ok: boolean }>(`/cvs/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  setDefaultCv: (id: number) => req<{ ok: boolean }>(`/cvs/${id}/default`, { method: "POST" }),
  deleteCv: (id: number) => req<{ ok: boolean }>(`/cvs/${id}`, { method: "DELETE" }),
  tailorCv: (body: { job_url: string; base_cv_id?: number | null; attested?: string[]; patches?: CvPatch[]; source_hash?: string }) =>
    req<{ cv: Cv; score_before: number; score_after: number }>("/cvs/tailor", { method: "POST", body: JSON.stringify(body) }),
  cvMatch: (cvId: number, jobUrl: string, refresh?: boolean) =>
    req<MatchReport>(`/cvs/${cvId}/match?job_url=${encodeURIComponent(jobUrl)}${refresh ? "&refresh=1" : ""}`),
  tailorProposal: (cvId: number, jobUrl: string, attested: string[]) => req<TailorProposal>(`/cvs/${cvId}/tailor-proposal`, {
    method: "POST", body: JSON.stringify({ job_url: jobUrl, attested }),
  }),
  cvPdfUrl: (id: number) => `/cvs/${id}/pdf`,
  cvPreviewInfo: (id: number) => req<{ pages: number }>(`/cvs/${id}/preview`),
  reviewCv: (id: number, confirmedFacts: string, jobUrl?: string) => req<CvReview>(`/cvs/${id}/review`, {
    method: "POST", body: JSON.stringify({ confirmed_facts: confirmedFacts, job_url: jobUrl ?? null }),
  }),
  reviseCv: (id: number, sourceHash: string, patches: CvPatch[]) => req<{ cv: Cv }>(`/cvs/${id}/revision`, {
    method: "POST", body: JSON.stringify({ source_hash: sourceHash, patches }),
  }),
  checkCvPdf: (id: number) => req<CvPdfCheck>(`/cvs/${id}/check`, { method: "POST" }),
};
