// 고객 온보딩 체크리스트(사이트당 1건, 14단계) 직원 화면 공용 — 타입·검증·상태 이름·요청 함수.
// 백엔드 /api/managed/onboarding (incident-hub JOB-2026-10-24-022, Phase 2).
// auto 단계는 서버가 기존 테이블(계약·담당자·provision_run·service_link)에서 그때그때 계산하고,
// manual 단계만 직원이 완료·건너뛰기·되돌리기 한다. pending 단계는 "준비 중"으로만 보인다.
// 비밀번호·초대 링크는 이 API 에 오가지 않는다(외부 DB 도 host·port·name·user 만).
import { z } from "zod";
import staffApi from "@/lib/staff-api";
import { RE_DBNAME, RE_IPV4, RE_SITE, runError, unwrap, type DbType } from "@/lib/staff-site-runs";

export type OnboardingStatus = "draft" | "in_progress" | "done" | "cancelled";
export type Hosting = "I" | "E";
export type StepKind = "auto" | "manual" | "pending";
export type StepStatus = "todo" | "in_progress" | "waiting" | "done" | "error" | "skipped" | "not_applicable" | "pending";
export type StepLinkType = "site_run" | "contract" | "company";

export interface OnboardingExtDb {
  host: string;
  port: number;
  name: string;
  user: string;
}

export interface OnboardingListItem {
  id: number;
  company_id: number;
  company_name: string | null;
  contract_seq: number | null;
  /** 계약 서명으로 자동 생성된 초안은 사이트명이 비어 있을 수 있다 */
  site_name: string | null;
  hosting: Hosting | null;
  db_type: DbType | null;
  status: OnboardingStatus;
  progress: { done: number; total: number };
  created_at: string;
  updated_at: string;
}

export interface OnboardingStep {
  no: number;
  key: string;
  label: string;
  kind: StepKind;
  status: StepStatus;
  note: string | null;
  done_by_name: string | null;
  /** auto 단계지만 직접 완료·건너뛰기를 받는다(createsite 5·6·7 — API 등록 전) */
  manual_ok?: boolean;
  done_at: string | null;
  link?: { type: StepLinkType; id: string | number } | null;
  hint?: string | null;
}

export interface OnboardingDetail extends OnboardingListItem {
  memo: string | null;
  ext_db: OnboardingExtDb | null;
  provision_run_id: string | null;
  /** 13단계 [통합 안내 메일] — 서버 설정 ONBOARDING_WELCOME_MAIL_ENABLED(꺼져 있으면 버튼 비활성 "준비 중") */
  welcome_mail_enabled?: boolean;
  steps: OnboardingStep[];
}

export const ONBOARDING_STATUS_LABEL: Record<OnboardingStatus, string> = {
  draft: "초안",
  in_progress: "진행 중",
  done: "완료",
  cancelled: "취소됨",
};
export const ONBOARDING_STATUS_CLASS: Record<OnboardingStatus, string> = {
  draft: "bg-slate-100 text-slate-700",
  in_progress: "bg-blue-100 text-blue-700",
  done: "bg-emerald-100 text-emerald-700",
  cancelled: "bg-zinc-100 text-zinc-500",
};
export const STEP_STATUS_LABEL: Record<StepStatus, string> = {
  todo: "할 일",
  in_progress: "진행 중",
  waiting: "답변 필요",
  done: "완료",
  error: "오류",
  skipped: "건너뜀",
  not_applicable: "해당 없음",
  pending: "준비 중",
};
export const STEP_STATUS_CLASS: Record<StepStatus, string> = {
  todo: "bg-slate-100 text-slate-700",
  in_progress: "bg-blue-100 text-blue-700",
  waiting: "bg-amber-100 text-amber-800",
  done: "bg-emerald-100 text-emerald-700",
  error: "bg-red-100 text-red-700",
  skipped: "bg-zinc-100 text-zinc-500",
  not_applicable: "bg-zinc-100 text-zinc-500",
  pending: "bg-violet-50 text-violet-700",
};
export const HOSTING_LABEL: Record<Hosting, string> = { I: "내부 web2", E: "외부" };
export const DB_TYPE_LABEL: Record<DbType, string> = { postgresql: "PostgreSQL", mysql: "MySQL", none: "없음" };

/** 사이트 준비(site-runs) 화면의 target 과 온보딩 hosting 은 이름이 다르다 — 여기서만 바꾼다 */
export const hostingToTarget = (h: Hosting | null | undefined): "internal" | "external" => (h === "E" ? "external" : "internal");

/** 단계 4(사이트 준비) — 연결된 run 이 없거나 바꿔야 하면 [사이트 준비 시작]·[기존 작업 연결]을 보여 준다 */
export const SITE_RUN_STEP_NO = 4;

/**
 * 단계 4 에서 새 run 을 시작·연결할 수 있는지. 서버(services/onboarding._auto·_replaceable)와 맞춘 규칙:
 * run 없음 / 오류 / 취소·dry-run 완료(todo + hint). 대기 중(queued)도 todo 지만 hint 가 없어 여기서 빠진다.
 */
export function siteRunReplaceable(s: { no: number; status: StepStatus; hint?: string | null }, runId: string | null): boolean {
  if (s.no !== SITE_RUN_STEP_NO) return false;
  if (!runId) return true;
  return s.status === "error" || (s.status === "todo" && !!s.hint);
}

/** 단계 연결 → 직원 화면 주소 */
export function stepLinkHref(link: { type: StepLinkType; id: string | number }): string {
  const id = encodeURIComponent(String(link.id));
  if (link.type === "site_run") return `/managed/site-runs/${id}`;
  if (link.type === "contract") return `/managed/contracts/${id}`;
  return `/managed/accounts/${id}`;
}
export const STEP_LINK_LABEL: Record<StepLinkType, string> = { site_run: "사이트 준비", contract: "계약서", company: "업체" };

export const RE_ONBOARDING_ID = /^[1-9]\d{0,9}$/;

// ── 입력 폼(생성·사이트 정보 수정 공용) ──
const port = z.coerce.number().int().min(1).max(65535);
const host = z.string().refine((v) => RE_IPV4.test(v) || RE_SITE.test(v) || v === "localhost", "IPv4 또는 호스트명");

export const onboardingFormSchema = z
  .object({
    site_name: z.string().regex(RE_SITE, "소문자 도메인 형식이 아닙니다"),
    hosting: z.enum(["I", "E"]),
    db_type: z.enum(["postgresql", "mysql", "none"]),
    ext_db_host: z.string(),
    ext_db_port: z.string(),
    ext_db_name: z.string(),
    ext_db_user: z.string(),
    memo: z.string().max(2000, "메모는 2000자 이하"),
  })
  .superRefine((f, ctx) => {
    const need = (ok: boolean, path: string, message: string) => {
      if (!ok) ctx.addIssue({ code: "custom", path: [path], message });
    };
    // 외부 DB 는 외부 호스팅 + DB 있음일 때만(비밀번호는 받지 않는다 — 사이트 준비 화면에서 입력)
    if (f.hosting === "E" && f.db_type !== "none") {
      need(host.safeParse(f.ext_db_host).success, "ext_db_host", "IPv4 또는 호스트명");
      need(f.ext_db_port.trim() !== "" && port.safeParse(f.ext_db_port).success, "ext_db_port", "포트는 1~65535");
      need(RE_DBNAME.test(f.ext_db_name), "ext_db_name", "영문·숫자·_ 1~64자");
      need(RE_DBNAME.test(f.ext_db_user), "ext_db_user", "영문·숫자·_ 1~64자");
    }
  });

export type OnboardingForm = z.infer<typeof onboardingFormSchema>;
export type OnboardingFormErrors = Partial<Record<keyof OnboardingForm, string>>;

export const EMPTY_ONBOARDING_FORM: OnboardingForm = {
  site_name: "", hosting: "I", db_type: "postgresql",
  ext_db_host: "127.0.0.1", ext_db_port: "5432", ext_db_name: "", ext_db_user: "",
  memo: "",
};

/** 상세 → 수정 폼 값(초안은 빈 칸이 있을 수 있다) */
export function formFromDetail(d: OnboardingDetail): OnboardingForm {
  return {
    site_name: d.site_name ?? "",
    hosting: d.hosting ?? "I",
    db_type: d.db_type ?? "postgresql",
    ext_db_host: d.ext_db?.host ?? EMPTY_ONBOARDING_FORM.ext_db_host,
    ext_db_port: d.ext_db?.port ? String(d.ext_db.port) : d.db_type === "mysql" ? "3306" : "5432",
    ext_db_name: d.ext_db?.name ?? "",
    ext_db_user: d.ext_db?.user ?? "",
    memo: d.memo ?? "",
  };
}

/** 폼 검증 — 실패하면 칸별 첫 오류 */
export function validateOnboardingForm(f: OnboardingForm): OnboardingFormErrors | null {
  const r = onboardingFormSchema.safeParse(f);
  if (r.success) return null;
  const e: OnboardingFormErrors = {};
  r.error.issues.forEach((i) => { const k = i.path[0] as keyof OnboardingForm; if (k && !e[k]) e[k] = i.message; });
  return e;
}

/** 검증된 폼 → 요청 본문(company_id·contract_seq 는 생성 때만 따로 붙인다) */
export function toOnboardingBody(f: OnboardingForm) {
  return {
    site_name: f.site_name,
    hosting: f.hosting,
    db_type: f.db_type,
    ext_db: f.hosting === "E" && f.db_type !== "none"
      ? { host: f.ext_db_host, port: Number(f.ext_db_port), name: f.ext_db_name, user: f.ext_db_user }
      : null,
    memo: f.memo.trim(),
  };
}

// ── 요청(useStaffGet 경로는 앞의 /managed 를 빼고, staffApi 직접 호출은 /managed 부터) ──
export const onboardingListPath = "/onboarding";
export const onboardingDetailPath = (id: number | string) => `/onboarding/${encodeURIComponent(String(id))}`;
export const onboardingDetailKey = (id: number | string) => ["onboarding", "detail", String(id)];
/** 목록·상세를 함께 다시 읽게 하는 키(useStaffGet 이 "staff" 를 앞에 붙인다) */
export const ONBOARDING_QUERY_ROOT = ["staff", "onboarding"];

const base = (id: number | string) => `/managed/onboarding/${encodeURIComponent(String(id))}`;

export async function createOnboarding(body: ReturnType<typeof toOnboardingBody> & { company_id: number; contract_seq: number | null }): Promise<OnboardingDetail> {
  return unwrap<OnboardingDetail>((await staffApi.post("/managed/onboarding", body)).data);
}
export async function updateOnboarding(id: number, body: ReturnType<typeof toOnboardingBody> & { contract_seq?: number | null }): Promise<OnboardingDetail> {
  return unwrap<OnboardingDetail>((await staffApi.patch(base(id), body)).data);
}
export type StepAction = "done" | "skip" | "reopen";
export async function stepAction(id: number, no: number, action: StepAction, note?: string): Promise<OnboardingDetail> {
  const body = action === "reopen" ? {} : note?.trim() ? { note: note.trim() } : {};
  return unwrap<OnboardingDetail>((await staffApi.post(`${base(id)}/steps/${no}/${action}`, body)).data);
}
export async function linkSiteRun(id: number, runId: string): Promise<OnboardingDetail> {
  return unwrap<OnboardingDetail>((await staffApi.post(`${base(id)}/link-site-run`, { run_id: runId })).data);
}
export async function cancelOnboarding(id: number, reason?: string): Promise<OnboardingDetail> {
  return unwrap<OnboardingDetail>((await staffApi.post(`${base(id)}/cancel`, reason?.trim() ? { reason: reason.trim() } : {})).data);
}

/** 목록 응답(감싼 {ok, data} 포함) → {items, total} */
export function listOf(v: unknown): { items: OnboardingListItem[]; total: number } {
  const d = unwrap<unknown>(v);
  if (Array.isArray(d)) return { items: d as OnboardingListItem[], total: d.length };
  const o = (d ?? {}) as { items?: OnboardingListItem[]; total?: number };
  return { items: o.items ?? [], total: o.total ?? o.items?.length ?? 0 };
}

// invalid(422)는 넣지 않는다 — 온보딩 API 의 422 는 늘 한글 문장(detail)이라 runError 가 그 문장을 그대로 준다
const CODE_MESSAGE: Record<string, string> = {
  disabled: "온보딩 기능이 꺼져 있습니다(서버 설정 ONBOARDING_ENABLED). 조회만 됩니다.",
};

/** 오류 해석 — 형식은 사이트 준비와 같다(runError). 서버 한글 문구가 있으면 그대로, 꺼짐(disabled)만 고정 문구 */
export function onboardingError(err: unknown, fallback: string): { code: string | null; message: string; status?: number } {
  const e = runError(err, fallback);
  const known = e.code ? CODE_MESSAGE[e.code] : undefined;
  // 서버가 "disabled" 를 문장 속에 넣어 보내는 경우도 꺼짐으로 본다
  if (!known && e.status === 409 && /disabled|ONBOARDING_ENABLED/i.test(e.message)) return { ...e, code: "disabled", message: CODE_MESSAGE.disabled };
  return known ? { ...e, message: known } : e;
}

export const progressPct =(p: { done: number; total: number } | undefined) =>
  p && p.total > 0 ? Math.min(100, Math.round((p.done / p.total) * 100)) : 0;

// ── 13단계 통합 안내 메일(JOB-2026-10-26-003) ──
// 미리보기는 외부 호출·발급 없이 서비스별 예정만 돌려준다. 발송하면 서버가 다시 판정하고 그 순간 링크를 새로 발급한다
// (WealthReach·TI 의 이전 링크는 바로 무효). 링크는 화면·응답에 오지 않는다(메일 본문에만).
export const WELCOME_STEP_KEY = "welcome";
export type WelcomeServiceKey = "hcms" | "wealthreach" | "crawling";
export type WelcomeMode = "link" | "login" | "excluded";

export interface WelcomeRecipient {
  manager_seq: number;
  name: string | null;
  login_id: string | null;
  email: string | null;
  email_ok: boolean;
  has_password: boolean;
}
export interface WelcomeServicePlan {
  key: WelcomeServiceKey;
  label: string;
  mode: WelcomeMode;
  mode_label: string;
  /** 제외 사유(mode=excluded 일 때) */
  reason: string | null;
}
export interface WelcomePreview {
  enabled: boolean;
  site_url: string | null;
  cancelled: boolean;
  recipients: WelcomeRecipient[];
  manager_seq: number | null;
  services: WelcomeServicePlan[];
  last_sent: { note: string; done_at: string | null } | null;
}
export interface WelcomeSendResult extends OnboardingDetail {
  welcome_result?: { to: string; services: { key: WelcomeServiceKey; mode: WelcomeMode }[] };
}

export const welcomePreviewPath = (id: number | string, managerSeq: number | null) =>
  `/onboarding/${encodeURIComponent(String(id))}/welcome${managerSeq ? `?manager_seq=${managerSeq}` : ""}`;
export const welcomePreviewKey = (id: number | string, managerSeq: number | null) => ["onboarding", "welcome", String(id), managerSeq ?? 0];

export async function sendWelcomeMail(id: number, managerSeq: number, services: WelcomeServiceKey[]): Promise<WelcomeSendResult> {
  return unwrap<WelcomeSendResult>((await staffApi.post(`${base(id)}/welcome`, { manager_seq: managerSeq, services })).data);
}

