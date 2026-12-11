// 사이트 준비(provision_run) 직원 화면 공용 — 타입·검증 정규식·단계 이름·오류 해석.
// 백엔드 /api/managed/site-runs (incident-hub JOB-2026-10-24-014, 설계서 §7-5·§7-6).
// 비밀번호가 담긴 요청(생성·접속 테스트·비밀값 재입력 재개)은 useMutation 을 쓰지 않는다 —
// mutation 캐시의 variables 에 평문이 남기 때문이다. staffApi.post 를 직접 부르고 결과만 쓴다.
import { z } from "zod";
import staffApi from "@/lib/staff-api";

// pubkey = 완료된 사이트 run 뒤 hcms 가 만드는 SSH 키 설치 run(createsite 연동, 단계 1개) — 직원이 직접 만들지 않는다
// remove = 완료된 create run 화면의 [사이트 제거]로 만드는 사이트 제거 run(JOB-2026-10-26-012)
export type RunMode = "create" | "import" | "pubkey" | "remove";
export type RunTarget = "internal" | "external";
export type RunStatus = "queued" | "running" | "waiting" | "answered" | "error" | "done" | "cancelled";
export type DbType = "postgresql" | "mysql" | "none";
/** 새로 생성할 때의 앱 스택(JOB-2026-12-07-016). 백엔드 RunIn.stack 과 같은 값. 기본값은 params 에 넣지 않는다 */
export type Stack = "next-fastapi" | "vite-axum" | "vite-spring" | "vite-fastapi" | "vite-gin";
export const DEFAULT_STACK: Stack = "next-fastapi";
export const STACK_LABEL: Record<Stack, string> = {
  "next-fastapi": "Next.js + FastAPI (Python)",
  "vite-axum": "Vite + React + TanStack Query / Rust (Axum + SQLx)",
  "vite-spring": "Vite + React + TanStack Query / Java (Spring Boot)",
  "vite-fastapi": "Vite + React + TanStack Query / Python (FastAPI)",
  "vite-gin": "Vite + React + TanStack Query / Go (Gin)",
};
export const stackOf = (p: { stack?: Stack } | null | undefined): Stack => p?.stack ?? DEFAULT_STACK;
export type DnsMode = "new" | "sub" | "skip";
export type AnswerRule = "user" | "port" | "site" | "domain_label";

export interface SiteRunParams {
  mode: RunMode;
  target: RunTarget;
  site: string;
  user: string;
  db_type: DbType;
  stack?: Stack;
  dns_mode: DnsMode;
  dns_domain?: string;
  dns_label?: string;
  tls_www: boolean;
  dry_run?: boolean;
  ext?: { ip: string; port: number; user: string; alias?: string };
  ext_db?: { host: string; port: number; name: string; user: string; alias?: string };
  source?: { alias_or_ext: string; path: string; db?: { type: string; host: string; port: number; name: string; user: string } };
  host_fingerprint?: string;
  /** pubkey run 만 — 부모 사이트 run 과 설치할 공개키(비밀값 아님) */
  parent_run_id?: string;
  public_key_line?: string;
  public_key_fingerprint?: string;
  /** remove run 만 — 지울 사이트를 만든 원래 create run */
  from_run_id?: string;
}

export interface SiteRunListItem {
  id: string;
  site: string;
  mode: RunMode;
  target: RunTarget;
  status: RunStatus;
  last_completed_step: number;
  dry_run: boolean;
  preflight_only?: boolean;
  /** 실제로 제거된 create run 이면 그 제거 run id(목록의 '제거됨' 표시) */
  removed_by_run_id?: string | null;
  created_at: string;
  updated_at: string;
}

export interface SiteRunEvent {
  seq: number;
  type: string;
  step: number;
  payload: Record<string, unknown>;
  created_at?: string;
}

export interface SiteRunDetail {
  id: string;
  site: string;
  mode: RunMode;
  target: RunTarget;
  status: RunStatus;
  preflight_only: boolean;
  last_completed_step: number;
  pending_step: number | null;
  pending_question: string | null;
  pending_options: string[] | null;
  pending_answer_rule: AnswerRule | null;
  pending_answer?: string | null;
  pending_output: string | null;
  params: SiteRunParams;
  result: Record<string, unknown> | null;
  error_code: string | null;
  error_message?: string | null;
  secrets_present?: boolean;
  steps?: (string | { step?: number; label: string })[];
  events?: SiteRunEvent[];
  created_at: string;
  updated_at: string;
}

// ── 단계 이름(러너와 같은 번호) ──
export const STEPS_CREATE = ["사전 점검", "포트 배정", "계정", "DB", "앱 골격", "방화벽", "nginx", "DNS", "인증서", "결과"];
export const STEPS_IMPORT = ["사전 점검", "source 분석", "포트 배정", "계정", "DB 이전", "파일 이전", "환경 재구성", "서비스", "방화벽·nginx", "도메인 전환", "마무리"];
export const STEPS_PUBKEY = ["SSH 키 설치"];
export const STEPS_REMOVE = ["사전 점검", "nginx", "인증서", "DNS", "서비스·권한", "방화벽", "DB", "계정", "정리"];

/** 상세 응답의 steps 를 쓰고, 없으면 방식별 기본 이름. 접속 테스트(preflight_only)는 0단계만. */
export function stepLabels(run: Pick<SiteRunDetail, "mode" | "preflight_only" | "steps">): string[] {
  const fromApi = (run.steps ?? []).map((s) => (typeof s === "string" ? s : s.label)).filter(Boolean);
  const all = fromApi.length ? fromApi : run.mode === "import" ? STEPS_IMPORT : run.mode === "pubkey" ? STEPS_PUBKEY : run.mode === "remove" ? STEPS_REMOVE : STEPS_CREATE;
  return run.preflight_only ? all.slice(0, 1) : all;
}

export const ACTIVE_STATUSES: RunStatus[] = ["queued", "running", "waiting", "answered"];
export const isActive = (s: RunStatus | undefined) => !!s && ACTIVE_STATUSES.includes(s);

export const STATUS_LABEL: Record<RunStatus, string> = {
  queued: "대기열",
  running: "진행 중",
  waiting: "답변 필요",
  answered: "답변 전달",
  error: "실패",
  done: "완료",
  cancelled: "취소됨",
};
export const STATUS_CLASS: Record<RunStatus, string> = {
  queued: "bg-slate-100 text-slate-700",
  running: "bg-blue-100 text-blue-700",
  waiting: "bg-amber-100 text-amber-800",
  answered: "bg-sky-100 text-sky-700",
  error: "bg-red-100 text-red-700",
  done: "bg-emerald-100 text-emerald-700",
  cancelled: "bg-zinc-100 text-zinc-500",
};
export const MODE_LABEL: Record<RunMode, string> = { create: "새로 생성", import: "가져와서 셋팅", pubkey: "SSH 키 설치", remove: "사이트 제거" };
/** 사이트를 만드는 run(WealthReach·createsite 연결 대상). pubkey 는 후속 작업 */
export const isSiteRunMode = (m: RunMode | undefined) => m === "create" || m === "import";
export const TARGET_LABEL: Record<RunTarget, string> = { internal: "내부 web2", external: "외부" };

// ── 검증 정규식(백엔드·러너와 같은 값) ──
export const RE_SITE = /^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
export const RE_USER = /^[a-z][a-z0-9]{2,30}$/;
// 외부·원본 서버 SSH 로그인 계정(root·ubuntu·ec2-user·deploy_user 등) — 백엔드 LOGIN_USER_RE·러너·addsite 와 같음
export const RE_LOGIN_USER = /^[a-z_][a-z0-9_-]{0,31}$/;
export const RE_IPV4 = /^((25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$/;
export const RE_DBNAME = /^[A-Za-z0-9_]{1,64}$/;
export const RE_PATH = /^\/[A-Za-z0-9._/-]{1,200}$/;
export const RE_LABEL = /^[a-z0-9-]{1,63}$/; // 답변 규칙 domain_label 용
// 사이트 DNS 라벨(params.dns_label) — 앞뒤 '-' 불가(백엔드 DNS_LABEL_RE·러너·addsite 와 같음)
export const RE_DNS_LABEL = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/;
// 사내 source 는 사이트 계정 홈 아래만(백엔드 INTERNAL_SOURCE_PATH_RE 와 같음)
export const RE_INTERNAL_SRC_PATH = /^\/home\/[a-z][a-z0-9_-]{0,31}(\/[A-Za-z0-9._-]+)*$/;
export const RE_PORT_ANSWER = /^\d{4,5}$/;

/** 질문 카드 자유입력 규칙(설계서 §7-5-2). 규칙이 없으면 자유입력을 받지 않는다. */
export function answerMatchesRule(rule: AnswerRule | null, v: string): boolean {
  if (!rule) return false;
  if (rule === "user") return RE_USER.test(v);
  // 수동 frontend 포트 — backend 는 +1 이라 9999 까지(백엔드·러너와 같음)
  if (rule === "port") return RE_PORT_ANSWER.test(v) && Number(v) >= 8000 && Number(v) <= 9999;
  if (rule === "site") return RE_SITE.test(v);
  if (rule === "domain_label") return RE_LABEL.test(v);
  return false;
}
export const RULE_HINT: Record<AnswerRule, string> = {
  user: "영문 소문자로 시작, 소문자·숫자 3~31자",
  port: "8000~9999 사이 frontend 포트(backend 는 +1)",
  site: "소문자 도메인(예: abc.hankyeul.com)",
  domain_label: "소문자·숫자·하이픈 1~63자",
};

/** 사이트명 첫 라벨의 영문·숫자만 소문자로(숫자로 시작하면 앞 숫자는 뺀다), 31자 이하 */
export function suggestUser(site: string): string {
  const first = site.trim().toLowerCase().split(".")[0] ?? "";
  return first.replace(/[^a-z0-9]/g, "").replace(/^[0-9]+/, "").slice(0, 31);
}

// 가져오기 source 로 고를 수 있는 사내 서버 — addsite inspect-source 가 아는 앱 서버만(백엔드 SOURCE_ALIASES 와 같음)
export const SOURCE_ALIASES = ["web2"];

const port = z.coerce.number().int().min(1, "포트는 1~65535").max(65535, "포트는 1~65535");
const host = z.string().refine((v) => RE_IPV4.test(v) || RE_SITE.test(v) || v === "localhost", "IPv4 또는 호스트명");
const dbType = z.enum(["postgresql", "mysql", "none"]);

/** 화면 입력(문자열) → 검증된 요청 params. 비밀번호는 여기 넣지 않는다(따로 보낸다). */
export const siteRunFormSchema = z
  .object({
    mode: z.enum(["create", "import"]),
    target: z.enum(["internal", "external"]),
    site: z.string().regex(RE_SITE, "도메인 전체를 소문자로 입력하세요(예: abc.hankyeul.com)"),
    user: z.string().regex(RE_USER, "영문 소문자로 시작하는 소문자·숫자 3~31자"),
    db_type: dbType,
    stack: z.enum(["next-fastapi", "vite-axum", "vite-spring", "vite-fastapi", "vite-gin"]),
    dns_mode: z.enum(["new", "sub", "skip"]),
    dns_label: z.string(),
    dns_domain: z.string(),
    tls_www: z.boolean(),
    ext_alias: z.string(),
    ext_ip: z.string(),
    ext_port: z.string(),
    ext_user: z.string(),
    ext_db_alias: z.string(),
    ext_db_host: z.string(),
    ext_db_port: z.string(),
    ext_db_name: z.string(),
    ext_db_user: z.string(),
    src_kind: z.enum(["alias", "ext"]),
    src_alias: z.string(),
    src_ip: z.string(),
    src_port: z.string(),
    src_user: z.string(),
    src_path: z.string(),
    src_db_type: dbType,
    src_db_host: z.string(),
    src_db_port: z.string(),
    src_db_name: z.string(),
    src_db_user: z.string(),
  })
  .superRefine((f, ctx) => {
    const need = (ok: boolean, path: string, message: string) => {
      if (!ok) ctx.addIssue({ code: "custom", path: [path], message });
    };
    const portOk = (v: string) => port.safeParse(v).success && v.trim() !== "";
    if (f.dns_mode === "sub") {
      if (!RE_DNS_LABEL.test(f.dns_label)) need(false, "dns_label", "소문자·숫자·하이픈 1~63자(앞뒤 하이픈 불가)");
      // 러너·addsite 는 라벨.hankyeul.com 이 사이트명과 다르면 거부한다
      else need(`${f.dns_label}.hankyeul.com` === f.site, "dns_label", `사이트명이 ${f.dns_label}.hankyeul.com 이어야 합니다(다른 도메인이면 '새 도메인' 또는 '건너뜀')`);
    }
    if (f.dns_mode === "new") need(RE_SITE.test(f.dns_domain), "dns_domain", "소문자 도메인 형식이 아닙니다");
    if (f.target === "external") {
      // 목록 서버(ext_alias)는 IP·포트·계정이 고를 때 채워지고 서버가 다시 대조한다
      if (f.ext_alias && f.mode !== "create") need(false, "ext_alias", "목록 서버는 '새로 생성'에서만 고를 수 있습니다(가져오기는 직접 입력)");
      need(RE_IPV4.test(f.ext_ip), "ext_ip", "IPv4 주소");
      need(portOk(f.ext_port), "ext_port", "포트는 1~65535");
      need(RE_LOGIN_USER.test(f.ext_user), "ext_user", "소문자·숫자·_·- 1~32자(예: ubuntu, ec2-user)");
      if (f.db_type !== "none") {
        need(host.safeParse(f.ext_db_host).success, "ext_db_host", "IPv4 또는 호스트명");
        need(portOk(f.ext_db_port), "ext_db_port", "포트는 1~65535");
        need(RE_DBNAME.test(f.ext_db_name), "ext_db_name", "영문·숫자·_ 1~64자");
        need(RE_DBNAME.test(f.ext_db_user), "ext_db_user", "영문·숫자·_ 1~64자");
      }
    }
    if (f.mode === "import") {
      if (f.src_kind === "alias") need(SOURCE_ALIASES.includes(f.src_alias), "src_alias", "사내 서버를 고르세요");
      else {
        need(RE_IPV4.test(f.src_ip), "src_ip", "IPv4 주소");
        need(portOk(f.src_port), "src_port", "포트는 1~65535");
        need(RE_LOGIN_USER.test(f.src_user), "src_user", "소문자·숫자·_·- 1~32자(예: ubuntu, ec2-user)");
      }
      const pathOk = RE_PATH.test(f.src_path) && !f.src_path.split("/").includes("..");
      if (!pathOk) need(false, "src_path", "/ 로 시작하는 경로(영문·숫자·._/- , .. 불가)");
      else if (f.src_kind === "alias") need(RE_INTERNAL_SRC_PATH.test(f.src_path), "src_path", "사내 서버는 /home/<계정> 아래 경로만");
      if (f.src_db_type !== "none") {
        need(host.safeParse(f.src_db_host).success, "src_db_host", "IPv4 또는 호스트명");
        need(portOk(f.src_db_port), "src_db_port", "포트는 1~65535");
        need(RE_DBNAME.test(f.src_db_name), "src_db_name", "영문·숫자·_ 1~64자");
        need(RE_DBNAME.test(f.src_db_user), "src_db_user", "영문·숫자·_ 1~64자");
      }
    }
  });

export type SiteRunForm = z.infer<typeof siteRunFormSchema>;

export const EMPTY_FORM: SiteRunForm = {
  mode: "create", target: "internal", site: "", user: "", db_type: "postgresql", stack: "next-fastapi",
  dns_mode: "sub", dns_label: "", dns_domain: "", tls_www: false,
  ext_alias: "", ext_ip: "", ext_port: "22", ext_user: "",
  ext_db_alias: "", ext_db_host: "127.0.0.1", ext_db_port: "5432", ext_db_name: "", ext_db_user: "",
  src_kind: "alias", src_alias: "web2", src_ip: "", src_port: "22", src_user: "", src_path: "",
  src_db_type: "none", src_db_host: "", src_db_port: "5432", src_db_name: "", src_db_user: "",
};

/** 검증된 화면 값 → 요청 params(필요한 항목만) */
export function toRunParams(f: SiteRunForm): Omit<SiteRunParams, "dry_run" | "host_fingerprint"> {
  const p: Omit<SiteRunParams, "dry_run" | "host_fingerprint"> = {
    mode: f.mode, target: f.target, site: f.site, user: f.user, db_type: f.db_type, dns_mode: f.dns_mode, tls_www: f.tls_www,
  };
  if (f.mode === "create" && f.stack !== DEFAULT_STACK) p.stack = f.stack;
  if (f.dns_mode === "sub") { p.dns_domain = "hankyeul.com"; p.dns_label = f.dns_label; }
  if (f.dns_mode === "new") p.dns_domain = f.dns_domain;
  if (f.target === "external") {
    p.ext = { ip: f.ext_ip, port: Number(f.ext_port), user: f.ext_user };
    if (f.ext_alias) p.ext.alias = f.ext_alias;
    if (f.db_type !== "none") {
      p.ext_db = { host: f.ext_db_host, port: Number(f.ext_db_port), name: f.ext_db_name, user: f.ext_db_user };
      if (f.ext_db_alias) p.ext_db.alias = f.ext_db_alias;
    }
  }
  if (f.mode === "import") {
    p.source = {
      // addsite --source 형식: 사내 별칭 또는 ext:<IP>:<포트>:<계정>
      alias_or_ext: f.src_kind === "alias" ? f.src_alias : `ext:${f.src_ip}:${Number(f.src_port)}:${f.src_user}`,
      path: f.src_path,
    };
    if (f.src_db_type !== "none") {
      p.source.db = { type: f.src_db_type, host: f.src_db_host, port: Number(f.src_db_port), name: f.src_db_name, user: f.src_db_user };
    }
  }
  return p;
}

/** 접속 테스트 결과가 유효한 입력 묶음(바뀌면 다시 테스트) */
export function preflightSignature(f: SiteRunForm): string {
  const p = toRunParams(f);
  return JSON.stringify([p.mode, p.target, p.site, p.ext ?? null, p.ext_db ?? null, p.source ?? null, p.stack ?? null]);
}

// ── 비밀번호(화면 상태로만 두고 제출 뒤 지운다) ──
export interface SiteRunSecrets {
  ext_login_pass: string;
  ext_sudo_pass: string;
  ext_db_pass: string;
  src_login_pass: string;
  src_sudo_pass: string;
  src_db_pass: string;
}
export const EMPTY_SECRETS: SiteRunSecrets = { ext_login_pass: "", ext_sudo_pass: "", ext_db_pass: "", src_login_pass: "", src_sudo_pass: "", src_db_pass: "" };

/** 빈 값은 빼고 보낸다. 하나도 없으면 undefined. */
export function compactSecrets(s: SiteRunSecrets): Partial<SiteRunSecrets> | undefined {
  const out: Partial<SiteRunSecrets> = {};
  (Object.keys(s) as (keyof SiteRunSecrets)[]).forEach((k) => { if (s[k]) out[k] = s[k]; });
  return Object.keys(out).length ? out : undefined;
}

/** 외부 대상 또는 가져오기는 러너가 비밀값을 써야 한다 */
export const needsSecrets = (p: Pick<SiteRunParams, "mode" | "target">) => p.target === "external" || p.mode === "import";

/** 맥미니가 아는 외부 서버(GET /managed/site-runs/known-servers, JOB-2026-11-05-009). 비밀번호·파일 경로 없음 */
export interface KnownExtServer {
  alias: string;
  label: string;
  kind: "split" | "single";
  ip: string;
  port: number;
  user: string;
  app_name: string;
  app_private_ip?: string;
  web_name?: string;
  web_ip?: string;
  /** 그 앱 서버에서 쓰는 DB 서버(host 는 앱 서버에서 보는 주소). DB·계정은 콘솔에서 만든다 */
  dbs: { alias: string; label: string; engine: "postgresql" | "mysql"; host: string; port: number }[];
}

// ── 응답·오류 ──
/** {ok:true, data} 로 감싼 응답이면 data 를 꺼낸다 */
export function unwrap<T>(v: unknown): T {
  if (v && typeof v === "object" && (v as { ok?: unknown }).ok === true && "data" in (v as object)) return (v as { data: T }).data;
  return v as T;
}

const CODE_MESSAGE: Record<string, string> = {
  disabled: "사이트 준비 기능이 꺼져 있습니다(서버 설정 ONBOARDING_ENABLED).",
  run_active: "이 사이트에 이미 진행 중인 작업이 있습니다.",
  preflight_required: "접속 테스트를 먼저 통과해야 합니다(24시간 안, 같은 사이트·서버).",
  invalid: "입력 형식이 올바르지 않습니다.",
  answer_invalid: "선택지에 없거나 형식에 맞지 않는 답변입니다.",
  not_waiting: "지금은 답변을 기다리는 상태가 아닙니다.",
  not_resumable: "실패한 작업만 재개할 수 있습니다.",
  secrets_expired: "보관 기간이 지나 비밀번호를 다시 입력해야 합니다.",
  already_finished: "이미 끝난 작업입니다.",
};

/**
 * 오류 응답에서 code·message 만 꺼낸다. axios 오류 객체는 요청 본문(비밀번호)을 들고 있으므로
 * 상태에 저장하거나 console 에 찍지 말고 이 함수 결과만 쓴다.
 * 형식: {ok:false, code, message} 또는 FastAPI {detail: string | {code, message} | [...검증 오류]}
 */
export function runError(err: unknown, fallback: string): { code: string | null; message: string; status?: number } {
  const res = (err as { response?: { status?: number; data?: unknown } })?.response;
  const data = res?.data as Record<string, unknown> | undefined;
  let code: string | null = null;
  let message: string | null = null;
  if (data && typeof data === "object") {
    const d = data.detail;
    if (typeof data.code === "string") code = data.code;
    if (typeof data.message === "string") message = data.message;
    if (d && typeof d === "object" && !Array.isArray(d)) {
      const o = d as Record<string, unknown>;
      if (typeof o.code === "string") code = o.code;
      if (typeof o.message === "string") message = o.message;
    } else if (typeof d === "string") {
      if (/^[a-z_]+$/.test(d)) code = code ?? d;
      else message = message ?? d;
    } else if (Array.isArray(d)) {
      code = code ?? "invalid";
    }
  }
  if (!code && res?.status === 422) code = "invalid";
  return { code, message: message || (code && CODE_MESSAGE[code]) || fallback, status: res?.status };
}

// ── 완료 결과 표시 ──
export const RESULT_LABELS: [string, string][] = [
  ["user", "계정"],
  ["server_ip", "서버 IP"],
  ["frontend_port", "프론트 포트"],
  ["backend_port", "백엔드 포트"],
  ["frontend_unit", "프론트 유닛"],
  ["backend_unit", "백엔드 유닛"],
  ["ssh_deploy_path", "배포 경로"],
  ["nginx_conf_path", "nginx conf"],
  ["db_engine", "DB 엔진"],
  ["db_name", "DB 이름"],
  ["dns", "DNS"],
  ["dns_record", "DNS 레코드"],
  ["cert", "인증서"],
  ["cert_domains", "인증서 도메인"],
  ["host_fingerprint", "호스트 지문"],
];

export const fmtValue = (v: unknown): string =>
  v === null || v === undefined || v === "" ? "-" : typeof v === "object" ? JSON.stringify(v) : String(v);

/** 스트림 URL — staffApi 와 같은 baseURL(운영은 같은 출처의 /api) */
export const siteRunStreamUrl = (id: string) => `${process.env.NEXT_PUBLIC_API_URL ?? ""}/managed/site-runs/${encodeURIComponent(id)}/stream`;
export const RE_RUN_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

// ── 사이트 제거(완료된 create run → remove run, JOB-2026-10-26-012) ──
// 백엔드 /api/managed/site-runs/{create run id}/remove. 본인 비밀번호는 다이얼로그 상태로만 들고 보낸 뒤 지운다
// (useMutation·React Query 캐시·localStorage 금지 — staffApi.post 를 직접 부른다). 진행·질문·결과는 기존 run 화면.
export interface RemoveState {
  enabled: boolean;
  /** 서버 ONBOARDING_DRY_RUN — 켜져 있으면 실제 제거를 골라도 확인(dry-run)으로만 돈다 */
  forced_dry_run: boolean;
  from_run_id: string | null;
  eligible: boolean;
  reason_code: string | null;
  reason: string | null;
  removed_run_id: string | null;
  removed_at: string | null;
  checked_run_id: string | null;
  active_run_id: string | null;
  runs: SiteRunListItem[];
}
export interface RemoveForm {
  reason: string;
  confirm_site: string;
  password: string;
  dry_run: boolean;
}
/** 러너 결과(runner._remove_result) + hcms 정리(hcms_cleanup) */
export interface RemoveResult {
  removed?: Record<string, unknown[]>;
  backup_dirs?: string[];
  manual_left?: string[];
  site_sync?: unknown;
  dry_run?: boolean;
  hcms_cleanup?: {
    dry_run?: boolean;
    note?: string;
    would?: { service_links?: { service: string; status: string }[]; onboarding_id?: number | null; domains?: { seq: number; status: string | null }[]; createsite?: string | null } | null;
    createsite?: { status: string; already?: boolean; deactivated_at?: string | null; code?: string; retryable?: boolean;
      left_for_incident_hub?: { kind: string; count?: number; value?: string }[] } | null;
    service_links?: { service: string; run_id?: string | null }[];
    onboarding_cancelled?: number | null;
    domains_inactivated?: number[];
    errors?: string[];
    notes?: string[];
  };
}
export const REMOVE_REASON_MIN = 2;
export const REMOVE_REASON_MAX = 200;
export const REMOVED_LABELS: [string, string][] = [
  ["nginx", "nginx conf"], ["tls", "인증서"], ["dns", "DNS"], ["units", "서비스 유닛"], ["sudoers", "sudoers"],
  ["ufw", "방화벽 규칙"], ["db", "DB"], ["role", "DB 계정"], ["users", "서버 계정"],
];
export const removeStatePath = (runId: string) => `/site-runs/${encodeURIComponent(runId)}/remove`;
export const removeQueryKey = (runId: string) => ["site-runs", "remove", runId];
/** 새 remove run id 를 돌려준다 */
export async function siteRunRemove(createRunId: string, f: RemoveForm): Promise<{ run_id: string; dry_run: boolean }> {
  const res = await staffApi.post(`/managed/site-runs/${encodeURIComponent(createRunId)}/remove`, {
    reason: f.reason.trim(), confirm_site: f.confirm_site.trim(), password: f.password, dry_run: f.dry_run,
  });
  return unwrap<{ run_id: string; dry_run: boolean }>(res.data);
}
const REMOVE_CODE_MESSAGE: Record<string, string> = {
  site_remove_disabled: "사이트 제거 기능 준비 중입니다.",
  remove_not_create: "새로 생성(create) run 에서만 제거할 수 있습니다.",
  remove_external: "외부 서버 사이트는 아직 제거할 수 없습니다(1차 범위 밖).",
  remove_not_done: "생성이 끝난 run 에서만 제거할 수 있습니다.",
  remove_dry_run_parent: "dry-run 으로 끝난 생성 run 이라 지울 것이 없습니다.",
  already_removed: "이미 제거된 사이트입니다.",
  remove_params_invalid: "원래 run 의 계정·DB 정보가 올바르지 않아 제거할 수 없습니다.",
  run_active: "이 사이트에 진행 중인 작업이 있습니다.",
  confirm_site_mismatch: "입력한 사이트 이름이 이 작업의 사이트와 다릅니다.",
  step_up_failed: "비밀번호가 일치하지 않습니다.",
};
/** 제거 오류 해석 — 오류 객체는 요청 본문(비밀번호)을 들고 있으므로 이 함수 결과만 쓴다 */
export function removeError(err: unknown, fallback: string): { code: string | null; message: string; status?: number } {
  const e = runError(err, fallback);
  const known = e.code ? REMOVE_CODE_MESSAGE[e.code] : undefined;
  return { ...e, message: known ?? e.message };
}

// ── WealthReach 연결(완료된 run 뒤 단계 8·9·13·14, JOB-2026-10-24-020) ──
// 백엔드 /api/managed/site-runs/{id}/wealthreach. 계약은 incident-hub docs/handoff/onboarding-wealthreach.md §3.
// 초대 링크(invite_url)는 서버가 메일로만 보내고 화면에는 오지 않는다. 초대 이메일은 폼 상태로만 들고 보낸 뒤 지운다
// (useMutation·React Query 캐시·localStorage 에 넣지 않는다 — staffApi.post 를 직접 부른다).
export type WrLinkStatus = "pending" | "company_created" | "tracker_issued" | "invited" | "receiving" | "error";
export type WrCompanyType = "advertiser" | "agency";
export type WrPlanMode = "trial" | "contract";
export type WrDiagStatus = "receiving" | "stale" | "never_received" | "disabled";

export interface WrExternalIds {
  company_id?: string;
  workspace_id?: string;
  property_id?: string;
  installation_id?: string;
  invitation_id?: string;
  public_key?: string;
  snippet_html?: string;
  tracker_script_url?: string;
  invite_sent_at?: string;
  invite_expires_at?: string;
}

export interface WrParams {
  company_name?: string;
  company_type?: WrCompanyType;
  plan_mode?: WrPlanMode;
  plan_code?: string;
  workspace_name?: string;
  dry_run?: boolean;
  /** 앞 회사 만들기 결과가 불확실 — 이 값으로만 다시 보낼 수 있다(서버 409 company_params_locked) */
  pending_retry?: boolean;
  /** 해제 뒤 같은 run 으로 재연결 — WealthReach 가 앞 회사를 재생하므로 앞 값으로만 보낼 수 있다(다른 회사는 새 run) */
  replay_locked?: boolean;
}

export interface WrDiagnostics {
  status: WrDiagStatus | string;
  first_seen_at?: string | null;
  last_seen_at?: string | null;
  accepted_24h?: number | null;
  checked_at?: string | null;
}

export interface WrLink {
  status: WrLinkStatus;
  external_ids: WrExternalIds;
  params: WrParams;
  last_diagnostics: WrDiagnostics | null;
  last_error: string | null;
  /** last_error 의 한글 문구(서버가 아는 코드만) */
  last_error_message?: string | null;
  run_id?: string;
  reissue_attempt: number;
  invite_sent_at?: string | null;
  invite_expires_at?: string | null;
  created_at?: string;
  updated_at?: string;
}

/** 같은 사이트를 다른 run 이 이미 연결함(이 run 에서는 진행 불가) */
export interface WrOtherRun {
  run_id: string;
  company_name?: string | null;
  status: WrLinkStatus;
}

export interface WrState {
  enabled: boolean;
  link: WrLink | null;
  other_run?: WrOtherRun | null;
  /** 이 run 이 해제한 연결의 회사 입력 — 다시 연결할 때 이 값으로만 받는다(연결이 없을 때만 온다) */
  relink_company?: Pick<WrParams, "company_name" | "company_type" | "workspace_name" | "plan_mode" | "plan_code"> | null;
}

/** 이 오류가 남아 있으면 초대 단계는 더 할 수 없다(고객 가입·초대 수락·취소) */
export const WR_INVITE_DONE_ERRORS = new Set(["provision.company_already_claimed", "invite_not_reissuable"]);

export interface WrCompanyForm {
  company_name: string;
  company_type: WrCompanyType;
  workspace_name: string;
  plan_mode: WrPlanMode;
  plan_code: string;
}

export const WR_LINK_STATUS_LABEL: Record<WrLinkStatus, string> = {
  pending: "준비",
  company_created: "회사 만듦",
  tracker_issued: "스크립트 발급",
  invited: "초대 보냄",
  receiving: "수신 중",
  error: "오류",
};
export const WR_DIAG_LABEL: Record<WrDiagStatus, string> = {
  receiving: "수신 중",
  never_received: "아직 수신 없음",
  stale: "최근 수신 없음(끊김)",
  disabled: "설치 비활성",
};
export const WR_DIAG_CLASS: Record<WrDiagStatus, string> = {
  receiving: "bg-emerald-100 text-emerald-700",
  never_received: "bg-slate-100 text-slate-700",
  stale: "bg-amber-100 text-amber-800",
  disabled: "bg-zinc-100 text-zinc-500",
};
export const WR_COMPANY_TYPE_LABEL: Record<WrCompanyType, string> = { advertiser: "광고주", agency: "대행사" };
export const WR_PLAN_MODE_LABEL: Record<WrPlanMode, string> = { trial: "체험", contract: "계약" };

// 회사·워크스페이스 이름(서버도 검사한다 — 여기서는 빈 값·길이만)
export const WR_NAME_MAX = 100;
export const RE_PLAN_CODE = /^[A-Za-z0-9_.-]{1,64}$/; // 백엔드 PLAN_CODE_RE 와 같다
// 초대 이메일 — 형식만 대략 본다(정규화·최종 검증은 서버)
export const RE_EMAIL = /^[^\s@]{1,64}@[^\s@]+\.[^\s@]{2,}$/;

/** 워크스페이스 기본 이름 = 사이트 첫 라벨(예: abc.hankyeul.com → abc) */
export const wrDefaultWorkspace = (site: string) => site.trim().toLowerCase().split(".")[0] ?? "";

export function wrCompanyFormError(f: WrCompanyForm): string | null {
  const name = f.company_name.trim();
  const ws = f.workspace_name.trim();
  if (!name) return "회사명을 입력하세요.";
  if (name.length > WR_NAME_MAX) return `회사명은 ${WR_NAME_MAX}자 이하`;
  if (!ws) return "워크스페이스명을 입력하세요.";
  if (ws.length > WR_NAME_MAX) return `워크스페이스명은 ${WR_NAME_MAX}자 이하`;
  if (f.plan_mode === "contract" && f.plan_code.trim() && !RE_PLAN_CODE.test(f.plan_code.trim())) return "요금제 코드는 영문·숫자·_·.·- 1~64자";
  return null;
}

const wrBase = (runId: string) => `/managed/site-runs/${encodeURIComponent(runId)}/wealthreach`;
/** useStaffGet 용 경로(앞의 /managed 는 useStaffGet 이 붙인다) */
export const wrStatePath = (runId: string) => `/site-runs/${encodeURIComponent(runId)}/wealthreach`;
export const wrQueryKey = (runId: string) => ["site-runs", "wealthreach", runId];

export async function wrCreateCompany(runId: string, f: WrCompanyForm): Promise<unknown> {
  const body: Record<string, unknown> = {
    company_name: f.company_name.trim(),
    company_type: f.company_type,
    workspace_name: f.workspace_name.trim(),
    plan_mode: f.plan_mode,
  };
  if (f.plan_mode === "contract" && f.plan_code.trim()) body.plan_code = f.plan_code.trim();
  return (await staffApi.post(`${wrBase(runId)}/company`, body)).data;
}
export async function wrIssueTracker(runId: string): Promise<unknown> {
  return (await staffApi.post(`${wrBase(runId)}/tracker`, {})).data;
}
/** 응답은 쓰지 않는다(초대 링크는 오지 않으며, 상태는 다시 조회해서 본다) */
export async function wrSendInvite(runId: string, email: string): Promise<void> {
  await staffApi.post(`${wrBase(runId)}/invite`, { email: email.trim() });
}
export async function wrCheckDiagnostics(runId: string): Promise<unknown> {
  return (await staffApi.post(`${wrBase(runId)}/diagnostics`, {})).data;
}

// 연결 해제 사유 — 백엔드 UnlinkIn 과 같은 길이(2~200자)
export const WR_UNLINK_REASON_MIN = 2;
export const WR_UNLINK_REASON_MAX = 200;
export interface WrUnlinkForm {
  reason: string;
  confirm_site: string;
  password: string;
}
/** hcms 의 연결 기록만 분리한다(WealthReach 쪽 회사·트래커는 지워지지 않음). 응답은 GET 과 같은 상태 — 화면은 다시 조회한다 */
export async function wrUnlink(runId: string, f: WrUnlinkForm): Promise<void> {
  await staffApi.post(`${wrBase(runId)}/unlink`, {
    reason: f.reason.trim(), confirm_site: f.confirm_site.trim(), password: f.password,
  });
}

const WR_CODE_MESSAGE: Record<string, string> = {
  wealthreach_disabled: "WealthReach 연동이 꺼져 있습니다(wealthreach 쪽 API 배포 후 켜짐).",
  dry_run_run: "dry-run 실행이라 연결할 수 없습니다.",
  wealthreach_state_mismatch: "WealthReach 쪽에 저장된 항목이 없습니다(삭제됐거나 다른 환경). 관리자에게 알려 주세요.",
  wealthreach_unreachable: "WealthReach 서버에 연결하지 못했습니다. 잠시 뒤 다시 시도하세요.",
  wealthreach_secret_missing: "WealthReach 연동 키 파일이 없습니다. 관리자에게 알려 주세요.",
  run_not_done: "사이트 준비가 끝난 작업만 연결할 수 있습니다.",
  company_required: "회사를 먼저 만드세요.",
  tracker_required: "추적 스크립트를 먼저 발급하세요.",
  invite_mail_failed: "초대 메일을 보내지 못했습니다. 다시 보내면 새 링크로 보냅니다.",
  invite_email_changed: "처음 초대한 이메일로만 다시 보낼 수 있습니다(주소를 바꾸려면 관리자에게 문의).",
  invite_url_missing: "WealthReach 가 새 초대 링크를 주지 않았습니다. 다시 시도하세요.",
  invite_not_reissuable: "초대가 이미 수락됐거나 취소됨 — 고객이 가입했는지 WealthReach 에서 확인하세요.",
  wealthreach_bad_response: "WealthReach 응답이 올바르지 않습니다(초대 링크 주소 등). 관리자에게 알려 주세요.",
  company_params_locked: "앞 시도의 결과가 불확실해 처음 입력한 값으로만 다시 보낼 수 있습니다.",
  not_linked: "해제할 WealthReach 연결이 없습니다(이미 해제됨).",
  confirm_site_mismatch: "입력한 사이트 이름이 이 작업의 사이트와 다릅니다.",
  step_up_failed: "비밀번호가 일치하지 않습니다.",
  "provision.company_already_claimed": "고객이 이미 가입했습니다. 이후 초대는 고객 관리자가 직접 합니다.",
  "members.already_member": "이미 이 회사의 멤버인 이메일입니다.",
  "plan.limit_reached": "요금제 한도에 걸렸습니다(사이트 수·사용자 수).",
  "properties.name_conflict": "같은 이름의 사이트가 WealthReach 에 이미 있습니다.",
  "properties.domain_conflict": "같은 도메인이 WealthReach 에 이미 등록돼 있습니다.",
  validation_error: "WealthReach 가 입력을 거부했습니다(요금제 코드 등 확인).",
  service_unavailable: "WealthReach 설정이 아직 준비되지 않았습니다(기본 요금제·초대 주소 등).",
};

/** WealthReach 연결 오류 해석 — 알려진 코드는 고정 문구를 우선한다(서버 문구는 짧은 안전 문구) */
export function wrError(err: unknown, fallback: string): { code: string | null; message: string; status?: number } {
  const e = runError(err, fallback);
  const known = e.code ? WR_CODE_MESSAGE[e.code] : undefined;
  return { ...e, message: known ?? e.message };
}

// ── createsite 등록(완료된 run 뒤 단계 5·6·7·10, JOB-2026-10-24-031) ──
// 백엔드 /api/managed/site-runs/{id}/createsite. 비밀번호 설정 링크(setup_url)는 서버가 메일로만 보내고 화면에는 오지 않는다.
// 고객 이메일은 서버가 원문을 저장하지 않으므로 ④ 고객 계정·⑤ 메일 둘 다 폼 상태로만 들고 보낸다(캐시·localStorage 금지).
export type CsLinkStatus = "pending" | "site_registered" | "key_issued" | "key_installed" | "ssh_ok" | "customer_linked" | "invited" | "error";

export interface CsExternalIds {
  site_id?: string;
  public_key_line?: string;
  public_key_fingerprint?: string;
  marker?: string | null;
  pubkey_run_id?: string;
  key_issued_at?: string;
  key_installed_at?: string;
  ssh_checked_at?: string;
  ssh_ok_at?: string;
  last_host_fingerprint?: string | null;
  admin_id?: string;
  /** 화면용 가린 주소(o***@example.com) — 원문은 저장하지 않는다 */
  customer_email_masked?: string | null;
  member_linked?: boolean;
  must_set_password?: boolean;
  invite_sent_at?: string;
  invite_expires_at?: string | null;
  invite_already_active?: boolean;
  tracking_saved?: boolean;
  tracking_pushed?: boolean;
  tracking_push_detail?: string | null;
  tracking_at?: string;
  /** ④ usersite 첫 코드 배포 — createsite 가 백그라운드로 돌리고 연결 조회 때 상태를 다시 읽는다 */
  code_deploy_id?: string | null;
  code_deploy_attempt?: number | null;
  code_deploy_status?: CsDeployStatus | null;
  code_deploy_steps?: CsDeployStep[] | null;
  code_deploy_current_step?: number | null;
  code_deploy_error?: string | null;
  /** 배포 뒤 설정 동기화 결과(HTTP 200 | push_failed | sync_disabled) */
  code_deploy_sync?: string | null;
  code_deploy_started_at?: string | null;
  code_deploy_finished_at?: string | null;
  code_deploy_checked_at?: string | null;
}

export type CsDeployStatus = "queued" | "running" | "succeeded" | "failed";
export interface CsDeployStep {
  index: number;
  label: string;
  status: "ok" | "skipped" | "failed" | "pending";
}
export const csDeployActive = (s?: CsDeployStatus | null) => s === "queued" || s === "running";

/** createsite 에 등록한 값(비밀 없음) */
export interface CsParams {
  name?: string;
  domain?: string;
  server_ip?: string;
  server_port?: number;
  frontend_port?: number;
  ssh_username?: string;
  ssh_port?: number;
  ssh_deploy_path?: string;
  db_type?: string;
  host_fingerprint?: string;
  host_key_type?: string;
  code_deploy?: boolean;
}

export interface CsPubkeyRun {
  id: string;
  status: RunStatus;
  error_code: string | null;
  dry_run: boolean;
  action: "added" | "replaced" | "skipped" | null;
  updated_at?: string | null;
}

export interface CsLink {
  status: CsLinkStatus;
  run_id?: string;
  external_ids: CsExternalIds;
  params: CsParams;
  key_installed: boolean;
  pubkey_run: CsPubkeyRun | null;
  last_error: string | null;
  last_error_message?: string | null;
  reissue_attempt: number;
  created_at?: string;
  updated_at?: string;
}

export interface CsState {
  enabled: boolean;
  /** 고객 개인 createsite 계정 발급(⑤·⑥). 꺼짐 = 한결랩 관리 계정(kks@)이 관리 */
  customer_accounts?: boolean;
  run_mode?: RunMode;
  target?: RunTarget;
  dry_run?: boolean;
  link: CsLink | null;
  /** 같은 run 의 WealthReach 트래커가 발급됐나(⑦ 조건) */
  wealthreach_tracker?: boolean;
  other_run?: { run_id: string; status: CsLinkStatus } | null;
}

export const CS_LINK_STATUS_LABEL: Record<CsLinkStatus, string> = {
  pending: "준비",
  site_registered: "사이트 등록",
  key_issued: "키 발급",
  key_installed: "키 설치됨",
  ssh_ok: "SSH 확인",
  customer_linked: "고객 계정",
  invited: "메일 보냄",
  error: "오류",
};

const csBase = (runId: string) => `/managed/site-runs/${encodeURIComponent(runId)}/createsite`;
/** useStaffGet 용 경로(앞의 /managed 는 useStaffGet 이 붙인다) */
export const csStatePath = (runId: string) => `/site-runs/${encodeURIComponent(runId)}/createsite`;
export const csQueryKey = (runId: string) => ["site-runs", "createsite", runId];

export async function csRegister(runId: string): Promise<unknown> {
  return (await staffApi.post(`${csBase(runId)}/register`, {})).data;
}
export async function csIssueKey(runId: string): Promise<unknown> {
  return (await staffApi.post(`${csBase(runId)}/key`, {})).data;
}
export async function csSshTest(runId: string): Promise<unknown> {
  return (await staffApi.post(`${csBase(runId)}/ssh-test`, {})).data;
}
/** 응답은 쓰지 않는다(상태는 다시 조회해서 본다) — 이메일이 든 요청 */
export async function csLinkCustomer(runId: string, email: string): Promise<void> {
  await staffApi.post(`${csBase(runId)}/customer`, { email: email.trim() });
}
/** 비밀번호 설정 링크는 오지 않는다. ④ 와 같은 이메일이어야 서버가 보낸다 */
export async function csSendInvite(runId: string, email: string): Promise<void> {
  await staffApi.post(`${csBase(runId)}/invite`, { email: email.trim() });
}
export async function csCodeDeploy(runId: string): Promise<unknown> {
  return (await staffApi.post(`${csBase(runId)}/code-deploy`, {})).data;
}
export async function csPushTracking(runId: string): Promise<unknown> {
  return (await staffApi.post(`${csBase(runId)}/tracking`, { push: true })).data;
}

const CS_CODE_MESSAGE: Record<string, string> = {
  createsite_disabled: "createsite 연동이 꺼져 있습니다(createsite 내부 API 확인 후 켜짐).",
  createsite_unreachable: "createsite 서버에 연결하지 못했습니다. 잠시 뒤 다시 시도하세요.",
  createsite_secret_missing: "createsite 연동 키 파일이 없습니다. 관리자에게 알려 주세요.",
  createsite_state_mismatch: "createsite 쪽에 저장된 항목이 없습니다(삭제됐거나 다른 환경). 관리자에게 알려 주세요.",
  createsite_link_other_run: "이 사이트는 다른 run 에서 이미 createsite 에 등록됐습니다.",
  run_not_done: "사이트 준비가 끝난 작업만 등록할 수 있습니다.",
  run_not_site: "사이트 생성/가져오기 작업에서만 등록할 수 있습니다.",
  dry_run_run: "dry-run 실행이라 등록할 수 없습니다.",
  run_result_invalid: "사이트 준비 결과 값이 부족하거나 형식이 다릅니다(관리자 확인).",
  db_none: "DB 없는 사이트는 createsite 에 등록할 수 없습니다.",
  host_key_unknown: "host key 지문이 없어 등록할 수 없습니다.",
  host_key_type_unknown: "외부 사이트 host key 형식을 확인하지 못해 등록할 수 없습니다.",
  site_required: "먼저 사이트를 등록하세요.",
  external_key_unsupported: "직접 입력한 외부 서버는 키 등록을 지원하지 않습니다(외부 서버 목록에서 고른 사이트만).",
  pubkey_line_invalid: "createsite 가 준 공개키 형식이 올바르지 않습니다. 관리자에게 알려 주세요.",
  run_active: "이 사이트에 진행 중인 다른 작업이 있습니다.",
  key_required: "SSH 키 설치가 끝난 뒤에 확인할 수 있습니다.",
  ssh_key_not_registered: "createsite 에 SSH 키가 아직 등록되지 않았습니다.",
  host_key_mismatch: "서버 host key 가 등록한 지문과 다릅니다(관리자 확인 필요).",
  ssh_failed: "createsite 가 사이트 서버에 SSH 로 접속하지 못했습니다.",
  customer_email_changed: "처음 입력한 고객 이메일과 다릅니다(같은 주소로 진행하세요).",
  customer_required: "고객 계정을 먼저 연결하세요.",
  email_in_use_by_staff: "직원 계정이 쓰는 이메일입니다 — 고객용 다른 주소를 쓰세요.",
  invite_mail_failed: "메일을 보내지 못했습니다. 다시 보내면 새 링크로 보냅니다.",
  invite_url_missing: "createsite 가 비밀번호 설정 링크를 주지 않았습니다. 다시 시도하세요.",
  createsite_bad_response: "createsite 응답이 올바르지 않습니다(링크 주소 등). 관리자에게 알려 주세요.",
  tracker_required: "WealthReach 트래커(추적 스크립트)를 먼저 발급하세요.",
  ssh_required: "먼저 ③ SSH 확인을 하세요.",
  code_deploy_disabled: "가져온 사이트는 createsite 가 코드를 배포하지 않습니다.",
  deploy_running: "이 사이트에 다른 배포·트래커 반영이 진행 중입니다. 끝난 뒤 다시 시도하세요.",
  deploy_in_progress: "이 사이트에 코드 배포가 진행 중입니다. 끝난 뒤 다시 시도하세요.",
  conflict: "createsite 에 같은 사이트·도메인·계정이 다른 값으로 이미 있습니다(관리자 확인).",
  idempotency_conflict: "같은 단계가 다른 내용으로 이미 전송됐습니다(관리자 확인).",
};

/** createsite 등록 오류 해석 — 알려진 코드는 고정 문구를 우선한다 */
export function csError(err: unknown, fallback: string): { code: string | null; message: string; status?: number } {
  const e = runError(err, fallback);
  const known = e.code ? CS_CODE_MESSAGE[e.code] : undefined;
  return { ...e, message: known ?? e.message };
}

// ── TI(crawling) 고객사 연결(완료된 run 뒤 단계 11·13, JOB-2026-10-25-009) ──
// 백엔드 /api/managed/site-runs/{id}/crawling. 계약은 TI todevelope.md §6(T4).
// 비밀번호 설정 링크(password_setup_url)는 서버가 메일로만 보내고 화면에는 오지 않는다(사용자 생성 첫 응답의 링크는 서버가 버린다).
// 담당자 이메일은 서버가 원문을 저장하지 않으므로 ① 연결·③ 메일 둘 다 폼 상태로만 들고 보낸다(캐시·localStorage 금지).
export type TiLinkStatus = "pending" | "tenant_linked" | "user_linked" | "invited" | "error";

export interface TiExternalIds {
  tenant_id?: string | null;
  tenant_active?: boolean | null;
  user_id?: string | null;
  role?: string | null;
  /** 화면용 가린 주소(c***@example.com) — 원문은 저장하지 않는다 */
  user_email_masked?: string | null;
  must_set_password?: boolean | null;
  user_created?: boolean | null;
  user_linked_at?: string | null;
  invite_sent_at?: string | null;
  invite_expires_at?: string | null;
  invite_already_active?: boolean | null;
}

/** 테넌트 기준 회사(처음 보낼 때 고정한 값) + 담당자 이름 */
export interface TiParams {
  company_id?: number | null;
  company_name?: string | null;
  external_ref?: string | null;
  display_name?: string | null;
}

/** [상태 확인] 결과 — 이 연결의 사용자 한 명만 */
export interface TiDiagnostics {
  tenant_active?: boolean;
  user_found?: boolean;
  user_active?: boolean | null;
  must_set_password?: boolean | null;
  last_login_at?: string | null;
  users_count?: number;
  checked_at?: string;
}

export interface TiLink {
  status: TiLinkStatus;
  run_id?: string;
  external_ids: TiExternalIds;
  params: TiParams;
  last_diagnostics: TiDiagnostics | null;
  last_error: string | null;
  last_error_message?: string | null;
  reissue_attempt: number;
  created_at?: string;
  updated_at?: string;
}

export interface TiState {
  enabled: boolean;
  dry_run?: boolean;
  /** run 에 연결된 온보딩의 고객 회사(TI 테넌트 기준). 없으면 company_error */
  company: { company_id: number; company_name: string; external_ref: string } | null;
  company_error?: string | null;
  link: TiLink | null;
  other_run?: { run_id: string; company_name?: string | null; status: TiLinkStatus } | null;
}

export const TI_LINK_STATUS_LABEL: Record<TiLinkStatus, string> = {
  pending: "준비",
  tenant_linked: "고객사 연결",
  user_linked: "사용자 연결",
  invited: "메일 보냄",
  error: "오류",
};
export const TI_NAME_MAX = 100; // 백엔드 NAME_MAX 와 같다

const tiBase = (runId: string) => `/managed/site-runs/${encodeURIComponent(runId)}/crawling`;
/** useStaffGet 용 경로(앞의 /managed 는 useStaffGet 이 붙인다) */
export const tiStatePath = (runId: string) => `/site-runs/${encodeURIComponent(runId)}/crawling`;
export const tiQueryKey = (runId: string) => ["site-runs", "crawling", runId];

/** 테넌트(없으면) → 사용자(tenant_admin). 응답은 쓰지 않는다(상태는 다시 조회) — 이메일이 든 요청 */
export async function tiConnect(runId: string, email: string, displayName: string): Promise<void> {
  await staffApi.post(`${tiBase(runId)}/connect`, { email: email.trim(), display_name: displayName.trim() });
}
export async function tiRefresh(runId: string): Promise<unknown> {
  return (await staffApi.post(`${tiBase(runId)}/refresh`, {})).data;
}
/** 비밀번호 설정 링크는 오지 않는다. ① 과 같은 이메일이어야 서버가 보낸다. 돌려주는 값 = 이미 비밀번호를 설정한 고객인가 */
export async function tiSendInvite(runId: string, email: string): Promise<boolean> {
  const res = (await staffApi.post(`${tiBase(runId)}/invite`, { email: email.trim() })).data;
  return !!unwrap<TiLink | undefined>(res)?.external_ids?.invite_already_active;
}

const TI_CODE_MESSAGE: Record<string, string> = {
  crawling_disabled: "TI 연동 준비 중입니다(TI 프로비저닝 API 배포 후 켜짐).",
  crawling_unreachable: "TI 서버에 연결하지 못했습니다. 잠시 뒤 다시 시도하세요.",
  crawling_error: "TI 가 알 수 없는 오류를 돌려줬습니다. 잠시 뒤 다시 시도하세요.",
  crawling_secret_missing: "TI 연동 키 파일이 없습니다. 관리자에게 알려 주세요.",
  crawling_invalid_id: "hcms 에 저장된 TI 식별자 형식이 올바르지 않습니다. 관리자에게 알려 주세요.",
  crawling_state_mismatch: "TI 쪽에 이 고객사·사용자가 없습니다(삭제됐거나 다른 환경). 관리자에게 알려 주세요.",
  crawling_link_other_run: "이 사이트는 다른 run 에서 이미 TI 에 연결됐습니다.",
  crawling_link_conflict: "동시에 다른 요청이 연결을 만들고 있습니다. 다시 시도하세요.",
  crawling_bad_response: "TI 응답이 올바르지 않습니다(링크 주소 등). 관리자에게 알려 주세요.",
  onboarding_required: "이 작업에 연결된 온보딩(고객 회사)이 없습니다 — 온보딩 화면에서 이 작업을 연결하세요.",
  company_name_invalid: "고객 회사 이름이 비었거나 형식이 맞지 않습니다 — 업체 정보를 고치세요.",
  tenant_required: "먼저 TI 고객사를 연결하세요.",
  user_required: "먼저 TI 사용자 연결을 끝내세요.",
  user_params_locked: "앞 시도의 결과가 불확실해 처음 입력한 이메일·이름으로만 다시 보낼 수 있습니다.",
  user_email_changed: "처음 연결한 이메일과 다릅니다(같은 주소로 보내세요).",
  run_not_done: "사이트 준비가 끝난 작업만 연결할 수 있습니다.",
  run_not_site: "사이트 생성/가져오기 작업에서만 연결할 수 있습니다.",
  dry_run_run: "dry-run 실행이라 연결할 수 없습니다.",
  provision_not_configured: "TI 쪽 연동 키가 아직 설정되지 않았습니다.",
  ip_not_allowed: "TI 가 hcms 출발지를 허용하지 않습니다(관리자 확인).",
  missing_auth: "TI 가 연동 키를 알아보지 못했습니다(관리자 확인).",
  stale_timestamp: "서버 시계가 맞지 않아 TI 가 거부했습니다(관리자 확인).",
  bad_signature: "연동 키가 TI 와 다릅니다(관리자 확인).",
  replayed_nonce: "TI 가 중복 요청으로 거부했습니다. 다시 시도하세요.",
  idempotency_mismatch: "같은 단계가 다른 내용으로 이미 전송됐습니다(관리자 확인).",
  invalid_request: "TI 가 입력을 거부했습니다(이메일·이름 형식 확인).",
  email_in_other_tenant: "이 이메일은 TI 의 다른 고객사에 이미 있습니다 — 다른 주소를 쓰거나 관리자에게 문의하세요.",
  already_activated: "고객이 이미 비밀번호를 설정했습니다 — 메일을 보내지 않습니다.",
  tenant_inactive: "TI 고객사가 비활성 상태라 사용자를 추가할 수 없습니다(관리자 확인).",
  invite_mail_failed: "메일을 보내지 못했습니다. 다시 보내면 새 링크로 보냅니다.",
  invite_url_missing: "TI 가 비밀번호 설정 링크를 주지 않았습니다. 다시 시도하세요.",
  invite_url_rejected: "TI 가 준 비밀번호 설정 링크 형식을 받지 않아 메일을 보내지 않았습니다 — 이전에 보낸 링크도 폐기됐을 수 있습니다(관리자 확인).",
};

/** TI 연결 오류 해석 — 알려진 코드는 고정 문구를 우선한다 */
export function tiError(err: unknown, fallback: string): { code: string | null; message: string; status?: number } {
  const e = runError(err, fallback);
  const known = e.code ? TI_CODE_MESSAGE[e.code] : undefined;
  return { ...e, message: known ?? e.message };
}
