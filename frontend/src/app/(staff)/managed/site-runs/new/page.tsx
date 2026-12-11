"use client";
// 새 사이트 준비(설계서 §7-6 마법사 1~3). 외부 대상·가져오기는 [접속 테스트](preflight 0단계)를 통과해야 [생성 시작]이 켜진다.
// 비밀번호는 이 화면 상태에만 두고(React Query·저장소에 넣지 않음) 생성 요청이 성공하면 지운다.
// ?onboarding=<id> 로 열면 그 온보딩의 사이트명·호스팅·DB 를 미리 채우고 생성 요청에 onboarding_id 를 붙인다(JOB-2026-10-24-022).
import { Suspense, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, ClipboardCheck, Loader2, PlugZap, Rocket } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useToast } from "@/components/common/app-toast";
import { DetailSkeleton } from "@/components/common/loading-skeleton";
import { PageTransition } from "@/components/layout/page-transition";
import { Field, selectClass } from "@/components/managed/field";
import { FormSection, useUnsavedGuard } from "@/components/managed/form-kit";
import { SecretFields, StatusBadge } from "@/components/managed/site-run-ui";
import { useNavigationStore } from "@/store/navigation-store";
import staffApi from "@/lib/staff-api";
import { useStaffGet } from "@/lib/staff-ops";
import { useStaffMe } from "@/lib/staff-hooks";
import {
  DEFAULT_STACK, EMPTY_FORM, EMPTY_SECRETS, MODE_LABEL, SOURCE_ALIASES, STACK_LABEL, compactSecrets, isActive, needsSecrets, preflightSignature,
  runError, siteRunFormSchema, suggestUser, toRunParams, unwrap,
  type KnownExtServer, type SiteRunDetail, type SiteRunForm, type SiteRunSecrets,
} from "@/lib/staff-site-runs";
import {
  ONBOARDING_QUERY_ROOT, RE_ONBOARDING_ID, hostingToTarget, onboardingDetailKey, onboardingDetailPath, type OnboardingDetail,
} from "@/lib/staff-onboarding";

type Errors = Partial<Record<keyof SiteRunForm, string>>;

function Err({ msg }: { msg?: string }) {
  return msg ? <span className="block text-xs text-destructive">{msg}</span> : null;
}

function Choice<T extends string>({ value, options, onChange }: { value: T; options: [T, string][]; onChange: (v: T) => void }) {
  return (
    <div className="flex flex-wrap gap-1">
      {options.map(([v, l]) => (
        <button key={v} type="button" onClick={() => onChange(v)}
          className={`rounded-full border px-3 py-1 text-xs ${value === v ? "border-primary bg-primary text-primary-foreground" : "bg-background"}`}>
          {l}
        </button>
      ))}
    </div>
  );
}

// useSearchParams 는 Suspense 안에서만(정적 빌드 오류 방지)
export default function NewSiteRunPageWrapper() {
  return <Suspense fallback={<DetailSkeleton />}><NewSiteRunPage /></Suspense>;
}

function NewSiteRunPage() {
  const router = useRouter();
  const search = useSearchParams();
  const onboardingParam = search.get("onboarding") ?? "";
  const onboardingId = RE_ONBOARDING_ID.test(onboardingParam) ? Number(onboardingParam) : null;
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const setPageTitle = useNavigationStore((s) => s.setPageTitle);
  const { data: me } = useStaffMe();
  const canWrite = !!me?.is_admin && !!me?.write_areas.includes("onboarding");
  const [f, setF] = useState<SiteRunForm>(EMPTY_FORM);
  const [secrets, setSecrets] = useState<SiteRunSecrets>(EMPTY_SECRETS);
  const [errors, setErrors] = useState<Errors>({});
  const [touched, setTouched] = useState({ user: false, dns_label: false, dns_domain: false });
  const [preflight, setPreflight] = useState<{ sig: string; runId: string } | null>(null);
  const [busy, setBusy] = useState<"preflight" | "create" | null>(null);
  const [confirmOpen, setConfirmOpen] = useState(false);
  useEffect(() => { setPageTitle("새 사이트 준비"); }, [setPageTitle]);
  useUnsavedGuard(f.site !== "" || Object.values(secrets).some(Boolean));

  const set = <K extends keyof SiteRunForm>(k: K, v: SiteRunForm[K]) => setF((s) => ({ ...s, [k]: v }));

  // 맥미니가 아는 외부 서버 목록(JOB-2026-11-05-009). 고르면 IP·포트·계정을 채우고 로그인 비밀번호는 받지 않는다
  const { data: knownRaw } = useStaffGet<unknown>(["site-runs", "known-servers"], "/site-runs/known-servers");
  const knownServers = unwrap<KnownExtServer[] | undefined>(knownRaw) ?? [];
  const chosen = f.ext_alias ? knownServers.find((k) => k.alias === f.ext_alias) : undefined;
  // 외부 DB 서버 목록(JOB-2026-11-05-014): 고른 서버의 DB 중 엔진이 맞는 것
  const knownDbs = (chosen?.dbs ?? []).filter((d) => d.engine === f.db_type);
  const chosenDb = f.ext_db_alias ? knownDbs.find((d) => d.alias === f.ext_db_alias) : undefined;
  const chooseDb = (alias: string) => {
    const d = knownDbs.find((x) => x.alias === alias);
    setF((s) => (d ? { ...s, ext_db_alias: d.alias, ext_db_host: d.host, ext_db_port: String(d.port) }
      : { ...s, ext_db_alias: "", ext_db_host: "127.0.0.1", ext_db_port: s.db_type === "mysql" ? "3306" : "5432" }));
  };
  const isSplit = f.target === "external" && chosen?.kind === "split";
  const chooseServer = (alias: string) => {
    const k = knownServers.find((x) => x.alias === alias);
    setF((s) => ({
      ...(k ? { ...s, ext_alias: k.alias, ext_ip: k.ip, ext_port: String(k.port), ext_user: k.user }
        : { ...s, ext_alias: "", ext_ip: "", ext_port: "22", ext_user: "" }),
      // 서버를 바꾸면 고른 DB 서버는 풀고 직접 입력 기본값으로
      ...(s.ext_db_alias ? { ext_db_alias: "", ext_db_host: "127.0.0.1", ext_db_port: s.db_type === "mysql" ? "3306" : "5432" } : {}),
    }));
    if (k) setSecrets((x) => ({ ...x, ext_login_pass: "", ext_sudo_pass: "" }));
  };

  // 온보딩에서 열었으면 그 값을 한 번만 채운다(다시 읽어도 직원이 고친 값은 덮지 않는다)
  const { data: obRaw } = useStaffGet<unknown>(
    onboardingDetailKey(onboardingId ?? ""), onboardingId ? onboardingDetailPath(onboardingId) : null,
  );
  const onboarding = onboardingId ? unwrap<OnboardingDetail | undefined>(obRaw) : undefined;
  const linkedOnboarding = onboarding && onboarding.id === onboardingId ? onboarding : undefined;
  const prefilled = useRef(false);
  // 사이트명에서 계정명·DNS 라벨을 제안(직접 고치면 더 따라가지 않는다)
  const onSite = (raw: string) => {
    const site = raw.trim().toLowerCase();
    setF((s) => ({
      ...s,
      site,
      user: touched.user ? s.user : suggestUser(site),
      dns_label: touched.dns_label ? s.dns_label : site.endsWith(".hankyeul.com") ? site.slice(0, -".hankyeul.com".length) : site.split(".")[0] ?? "",
      dns_domain: touched.dns_domain ? s.dns_domain : site,
    }));
  };

  useEffect(() => {
    if (!linkedOnboarding || prefilled.current) return;
    prefilled.current = true;
    const ob = linkedOnboarding;
    const dbType = ob.db_type ?? EMPTY_FORM.db_type;
    setF((s) => ({
      ...s,
      target: hostingToTarget(ob.hosting),
      db_type: dbType,
      ext_db_host: ob.ext_db?.host ?? s.ext_db_host,
      ext_db_port: ob.ext_db?.port ? String(ob.ext_db.port) : dbType === "mysql" ? "3306" : s.ext_db_port,
      ext_db_name: ob.ext_db?.name ?? s.ext_db_name,
      ext_db_user: ob.ext_db?.user ?? s.ext_db_user,
    }));
    if (ob.site_name) onSite(ob.site_name);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 한 번만 채운다(onSite 는 매 렌더 새 함수)
  }, [linkedOnboarding]);

  const params = useMemo(() => toRunParams(f), [f]);
  const requiresPreflight = needsSecrets(params);
  const sig = preflightSignature(f);
  const preflightRunId = preflight && preflight.sig === sig ? preflight.runId : null;

  // 접속 테스트 run 을 지켜본다(끝날 때까지 2초마다)
  const { data: pfRaw } = useStaffGet<unknown>(["site-runs", "detail", preflightRunId], preflightRunId ? `/site-runs/${preflightRunId}` : null, undefined, {
    refetchInterval: (d) => (isActive(unwrap<SiteRunDetail | undefined>(d)?.status) ? 2000 : false),
  });
  const pf = preflightRunId ? unwrap<SiteRunDetail | undefined>(pfRaw) : undefined;
  const pfMatches = !!pf && pf.id === preflightRunId;
  const pfDone = pfMatches && pf!.status === "done";
  const fingerprint = pfMatches ? ((pf!.result?.host_fingerprint as string | undefined) ?? pf!.params?.host_fingerprint) : undefined;
  const canStart = canWrite && (!requiresPreflight || pfDone);
  // 서버의 dry-run 설정은 run 을 만들어야 알 수 있다 — 접속 테스트 run 이 있으면 그 값을 보여 준다
  const dryRun: boolean | null = pfMatches ? !!pf!.params?.dry_run : null;

  const validate = (): boolean => {
    const r = siteRunFormSchema.safeParse(f);
    if (r.success) { setErrors({}); return true; }
    const e: Errors = {};
    r.error.issues.forEach((i) => { const k = i.path[0] as keyof SiteRunForm; if (k && !e[k]) e[k] = i.message; });
    setErrors(e);
    toast("error", "입력값을 확인해 주세요.");
    return false;
  };

  const missingSecret = (): string | null => {
    if (f.target === "external" && !f.ext_alias && !secrets.ext_login_pass) return "외부 서버 로그인 비밀번호를 입력해 주세요.";
    if (f.target === "external" && f.db_type !== "none" && !secrets.ext_db_pass) return "외부 DB 비밀번호를 입력해 주세요.";
    if (f.mode === "import" && f.src_kind === "ext" && !secrets.src_login_pass) return "원본 서버 로그인 비밀번호를 입력해 주세요.";
    if (f.mode === "import" && f.src_db_type !== "none" && !secrets.src_db_pass) return "원본 DB 비밀번호를 입력해 주세요.";
    return null;
  };

  const body = () => ({ ...params, secrets: compactSecrets(secrets) });

  const runPreflight = async () => {
    if (!validate()) return;
    const miss = missingSecret();
    if (miss) { toast("error", miss); return; }
    setBusy("preflight");
    try {
      // 접속 테스트에도 onboarding_id 를 붙인다 — 연결(attach)은 하지 않고 onboarding_seq 만 남겨 3단계(접속 확인)에 잡힌다
      const preflightBody = onboardingId ? { ...body(), onboarding_id: onboardingId } : body();
      const res = unwrap<{ run_id: string }>((await staffApi.post("/managed/site-runs/preflight", preflightBody)).data);
      setPreflight({ sig, runId: res.run_id });
      toast("info", "접속 테스트를 시작했습니다. 잠시 뒤 결과가 표시됩니다.");
    } catch (err) {
      toast("error", runError(err, "접속 테스트를 시작하지 못했습니다.").message);
    } finally {
      setBusy(null);
    }
  };

  const openConfirm = () => {
    if (!validate()) return;
    const miss = missingSecret();
    if (miss) { toast("error", miss); return; }
    setConfirmOpen(true);
  };

  const create = async () => {
    setBusy("create");
    try {
      // 본 실행은 온보딩에 연결된다(예전 run 이 취소·오류·dry-run 이면 서버가 바꿔 연결한다)
      const createBody = onboardingId ? { ...body(), onboarding_id: onboardingId } : body();
      const res = unwrap<{ run_id: string }>((await staffApi.post("/managed/site-runs", createBody)).data);
      setSecrets(EMPTY_SECRETS);
      setF(EMPTY_FORM);
      setConfirmOpen(false);
      queryClient.invalidateQueries({ queryKey: ["staff", "site-runs"] });
      if (onboardingId) queryClient.invalidateQueries({ queryKey: ONBOARDING_QUERY_ROOT });
      toast("success", "사이트 준비를 시작했습니다.");
      router.push(`/managed/site-runs/${res.run_id}`);
    } catch (err) {
      const e = runError(err, "시작하지 못했습니다.");
      if (e.code === "preflight_required") setPreflight(null);
      toast("error", e.message);
      setConfirmOpen(false);
    } finally {
      setBusy(null);
    }
  };

  const extDb = f.target === "external" && f.db_type !== "none";
  const targetText = f.target === "internal" ? "내부 web2 (192.168.0.12)"
    : chosen ? (isSplit ? `${chosen.label}: 앱 ${chosen.app_name} ${chosen.ip} (사설 ${chosen.app_private_ip})` : `${chosen.label} ${chosen.ip}`)
      : `외부 ${f.ext_ip || "?"}:${f.ext_port || "22"} (${f.ext_user || "?"})`;
  const dnsIp = f.target === "internal" ? "39.124.17.9" : isSplit ? chosen!.web_ip : f.ext_ip || "?";
  const dbText = f.db_type === "none" ? "DB 없음"
    : f.target === "internal" ? `${f.db_type === "postgresql" ? "PostgreSQL — post 192.168.0.110 (pgbouncer)" : "MySQL — db 192.168.0.10"} 에 ${f.user || "?"}DB·계정 생성`
      : `기존 ${f.db_type === "postgresql" ? "PostgreSQL" : "MySQL"} ${f.ext_db_host}:${f.ext_db_port}/${f.ext_db_name} 접속 확인`;
  const dnsText = f.dns_mode === "skip" ? "건너뜀"
    : f.dns_mode === "sub" ? `${f.dns_label || "?"}.hankyeul.com A ${dnsIp}`
      : `새 도메인 ${f.dns_domain || "?"}`;

  return (
    <PageTransition>
      <div className="mx-auto max-w-4xl space-y-4">
        {me && !canWrite && (
          <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            관리자이면서 쓰기 영역(onboarding)이 켜진 경우에만 시작할 수 있습니다.
          </p>
        )}
        {onboardingId && (
          <p className="flex flex-wrap items-center gap-1 rounded-xl border bg-muted/40 px-4 py-2 text-sm">
            <ClipboardCheck className="h-4 w-4 text-muted-foreground" />
            <Link className="underline" href={`/managed/onboarding/${onboardingId}`}>온보딩 #{onboardingId}</Link> 에 연결됨
            {linkedOnboarding && <span className="text-xs text-muted-foreground">— {linkedOnboarding.company_name ?? `업체 #${linkedOnboarding.company_id}`}, 사이트명·호스팅·DB 를 채웠습니다.</span>}
          </p>
        )}

        <FormSection title="기본" description="방식과 호스팅을 고른 뒤 사이트명·계정을 입력합니다.">
          <div className="grid gap-4 sm:grid-cols-2">
            {/* 버튼·체크박스 묶음은 Field(label) 대신 div — label 안 버튼은 캡션 클릭으로 첫 버튼이 눌린다 */}
            <div className="space-y-1 text-sm">
              <span className="text-muted-foreground">방식</span>
              <Choice value={f.mode} onChange={(v) => set("mode", v)} options={[["create", "① 새로 생성"], ["import", "② 가져와서 셋팅"]]} />
            </div>
            <div className="space-y-1 text-sm">
              <span className="text-muted-foreground">호스팅</span>
              <Choice value={f.target} onChange={(v) => set("target", v)} options={[["internal", "내부 web2"], ["external", "외부 서버"]]} />
            </div>
            <Field label="사이트명">
              <Input className="rounded-xl" placeholder="예: abc.hankyeul.com" autoCapitalize="off" spellCheck={false} value={f.site} onChange={(e) => onSite(e.target.value)}
                onBlur={() => { if (f.site && !f.site.includes(".")) onSite(`${f.site}.hankyeul.com`); }} />
              <p className="text-xs text-muted-foreground">도메인 전체를 입력합니다. 점 없이 입력하면 .hankyeul.com 을 붙입니다.</p>
              <Err msg={errors.site} />
            </Field>
            <Field label="계정명(리눅스 사용자)">
              <Input className="rounded-xl font-mono" autoCapitalize="off" spellCheck={false} value={f.user}
                onChange={(e) => { setTouched((t) => ({ ...t, user: true })); set("user", e.target.value.trim().toLowerCase()); }} />
              <Err msg={errors.user} />
            </Field>
            <Field label="DB 유형">
              <select className={selectClass} value={f.db_type} onChange={(e) => {
                const v = e.target.value as SiteRunForm["db_type"];
                // 외부 DB 포트 기본값을 엔진에 맞춘다(직접 바꾼 값은 둔다)
                setF((s) => ({ ...s, db_type: v, ext_db_port: s.ext_db_port === "5432" || s.ext_db_port === "3306" ? (v === "mysql" ? "3306" : "5432") : s.ext_db_port,
                  // 고른 DB 서버는 엔진이 정해져 있어 DB 유형을 바꾸면 푼다
                  ...(s.ext_db_alias ? { ext_db_alias: "", ext_db_host: "127.0.0.1", ext_db_port: v === "mysql" ? "3306" : "5432" } : {}) }));
              }}>
                <option value="postgresql">PostgreSQL(기본)</option>
                <option value="mysql">MySQL</option>
                <option value="none">없음</option>
              </select>
              {f.db_type === "none" && (
                <span className="flex items-center gap-1 text-xs text-amber-700">
                  <AlertTriangle className="h-3.5 w-3.5" /> DB 없음으로 만든 사이트는 createsite 사이트로 등록할 수 없습니다(usersite 는 DB 필요).
                </span>
              )}
            </Field>
            {f.mode === "create" && (
              <Field label="개발 스택(언어)">
                <select className={selectClass} value={f.stack} onChange={(e) => set("stack", e.target.value as SiteRunForm["stack"])}>
                  <option value="next-fastapi">{STACK_LABEL["next-fastapi"]} — 기본</option>
                  <option value="vite-axum">{STACK_LABEL["vite-axum"]}</option>
                  <option value="vite-spring">{STACK_LABEL["vite-spring"]}</option>
                  <option value="vite-fastapi">{STACK_LABEL["vite-fastapi"]}</option>
                  <option value="vite-gin">{STACK_LABEL["vite-gin"]}</option>
                </select>
                {f.stack !== DEFAULT_STACK && (
                  <span className="flex items-start gap-1 text-xs text-amber-700">
                    <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" /> {f.stack === "vite-spring" ? "Java 는 사이트 계정에 JDK 21·Maven 을 내려받아 서버에서 빌드합니다(앱 골격 단계가 몇 분 걸릴 수 있음)." : f.stack === "vite-fastapi" ? "Python 은 사이트 계정의 venv 에 FastAPI 를 설치합니다(프론트는 Next.js 가 아닌 Vite)." : f.stack === "vite-gin" ? "Go 는 사이트 계정에 최신 안정판을 내려받아 서버에서 빌드합니다(앱 골격 단계가 몇 분 걸릴 수 있음)." : "Rust 는 사이트 계정에 rustup 으로 설치하고 서버에서 빌드합니다(앱 골격 단계가 10분 넘게 걸릴 수 있음)."} 이 스택은 createsite 가 코드를 배포하지 않습니다(완료 뒤 등록·SSH 키 설치를 하면 createsite 터미널은 쓸 수 있음).
                  </span>
                )}
              </Field>
            )}
            <div className="space-y-1 text-sm">
              <span className="text-muted-foreground">인증서</span>
              <label className="flex h-10 items-center gap-2 text-sm text-foreground">
                <input type="checkbox" checked={f.tls_www} onChange={(e) => set("tls_www", e.target.checked)} /> www 포함
              </label>
            </div>
          </div>
        </FormSection>

        <FormSection title="DNS" description={f.target === "internal" ? "내부 사이트의 A 레코드는 39.124.17.9 입니다." : "외부 사이트의 A 레코드는 고객 서버 IP 입니다."}>
          <Choice value={f.dns_mode} onChange={(v) => set("dns_mode", v)} options={[["sub", "hankyeul.com 하위"], ["new", "새 도메인"], ["skip", "건너뜀"]]} />
          {f.dns_mode === "sub" && (
            <Field label="라벨">
              <div className="flex items-center gap-1">
                <Input className="max-w-xs rounded-xl font-mono" value={f.dns_label}
                  onChange={(e) => { setTouched((t) => ({ ...t, dns_label: true })); set("dns_label", e.target.value.trim().toLowerCase()); }} />
                <span className="text-sm">.hankyeul.com</span>
              </div>
              <Err msg={errors.dns_label} />
            </Field>
          )}
          {f.dns_mode === "new" && (
            <Field label="도메인">
              <Input className="max-w-md rounded-xl font-mono" value={f.dns_domain}
                onChange={(e) => { setTouched((t) => ({ ...t, dns_domain: true })); set("dns_domain", e.target.value.trim().toLowerCase()); }} />
              <Err msg={errors.dns_domain} />
            </Field>
          )}
        </FormSection>

        {f.target === "external" && (
          <FormSection title="외부 서버" description="목록의 서버는 맥미니가 접속 정보·비밀번호를 갖고 있습니다. 직접 입력한 비밀번호는 서버에서 바로 암호화되어 러너만 풀 수 있고, 2시간 뒤 또는 러너가 가져가면 지워집니다.">
            <Field label="서버">
              <select className={selectClass} value={f.ext_alias} onChange={(e) => chooseServer(e.target.value)}>
                {knownServers.map((k) => <option key={k.alias} value={k.alias}>{k.label}</option>)}
                <option value="">직접 입력</option>
              </select>
              <Err msg={errors.ext_alias} />
            </Field>
            {chosen ? (
              <div className="rounded-xl bg-muted/40 p-3 text-sm">
                {isSplit ? (
                  <>
                    <p>웹 <span className="font-mono">{chosen.web_name} {chosen.web_ip}</span> — nginx·인증서, DNS A 레코드</p>
                    <p>앱 <span className="font-mono">{chosen.app_name} {chosen.ip}</span> (사설 <span className="font-mono">{chosen.app_private_ip}</span>) — 계정·서비스</p>
                    <p className="mt-1 text-xs text-muted-foreground">nginx 가 앱 서버 사설 IP 로 프록시합니다. 새 포트는 Naver ACG 에서 {chosen.web_name} 사설 IP 만 허용해야 하며, 방화벽 단계에서 확인합니다.</p>
                  </>
                ) : (
                  <p>단일 서버 <span className="font-mono">{chosen.app_name} {chosen.user}@{chosen.ip}:{chosen.port}</span> — nginx·인증서·앱</p>
                )}
                <p className="mt-1 text-xs text-muted-foreground">로그인 비밀번호는 맥미니 러너가 읽습니다(입력 안 함).</p>
              </div>
            ) : (
              <div className="grid gap-3 sm:grid-cols-3">
                <Field label="IP"><Input className="rounded-xl font-mono" value={f.ext_ip} onChange={(e) => set("ext_ip", e.target.value.trim())} /><Err msg={errors.ext_ip} /></Field>
                <Field label="SSH 포트"><Input className="rounded-xl" inputMode="numeric" value={f.ext_port} onChange={(e) => set("ext_port", e.target.value.trim())} /><Err msg={errors.ext_port} /></Field>
                <Field label="계정"><Input className="rounded-xl font-mono" autoCapitalize="off" value={f.ext_user} onChange={(e) => set("ext_user", e.target.value.trim())} /><Err msg={errors.ext_user} /></Field>
              </div>
            )}
            {extDb && knownDbs.length > 0 && (
              <Field label="DB 서버">
                <select className={selectClass} value={chosenDb ? f.ext_db_alias : ""} onChange={(e) => chooseDb(e.target.value)}>
                  <option value="">직접 입력</option>
                  {knownDbs.map((d) => <option key={d.alias} value={d.alias}>{d.label}</option>)}
                </select>
                {chosenDb && <p className="text-xs text-muted-foreground">
                  <span className="font-mono">{chosenDb.host}:{chosenDb.port}</span> — DB·계정은 Naver 콘솔에서 먼저 만든 뒤 이름·계정·비밀번호를 입력합니다(접속 확인은 3단계).
                </p>}
              </Field>
            )}
            {extDb && chosenDb && (
              <div className="grid gap-3 sm:grid-cols-2">
                <Field label="DB 이름"><Input className="rounded-xl font-mono" value={f.ext_db_name} onChange={(e) => set("ext_db_name", e.target.value.trim())} /><Err msg={errors.ext_db_name} /></Field>
                <Field label="DB 계정"><Input className="rounded-xl font-mono" value={f.ext_db_user} onChange={(e) => set("ext_db_user", e.target.value.trim())} /><Err msg={errors.ext_db_user} /></Field>
              </div>
            )}
            {extDb && !chosenDb && (
              <div className="grid gap-3 sm:grid-cols-4">
                <Field label="DB host"><Input className="rounded-xl font-mono" value={f.ext_db_host} onChange={(e) => set("ext_db_host", e.target.value.trim())} /><Err msg={errors.ext_db_host} /></Field>
                <Field label="DB port"><Input className="rounded-xl" inputMode="numeric" value={f.ext_db_port} onChange={(e) => set("ext_db_port", e.target.value.trim())} /><Err msg={errors.ext_db_port} /></Field>
                <Field label="DB 이름"><Input className="rounded-xl font-mono" value={f.ext_db_name} onChange={(e) => set("ext_db_name", e.target.value.trim())} /><Err msg={errors.ext_db_name} /></Field>
                <Field label="DB 계정"><Input className="rounded-xl font-mono" value={f.ext_db_user} onChange={(e) => set("ext_db_user", e.target.value.trim())} /><Err msg={errors.ext_db_user} /></Field>
              </div>
            )}
            <SecretFields kind="ext" secrets={secrets} onChange={setSecrets} withDb={extDb} withLogin={!chosen} />
            {!isSplit && <p className="text-xs text-muted-foreground">외부 서버에는 방화벽을 만들지 않습니다. ACG·보안그룹이 80·443 만 열려 있는지 직접 확인해 주세요.</p>}
          </FormSection>
        )}

        {f.mode === "import" && (
          <FormSection title="가져올 원본(source)" description="원본 서버의 사이트 파일·DB 를 새 계정으로 옮깁니다.">
            <Choice value={f.src_kind} onChange={(v) => set("src_kind", v)} options={[["alias", "사내 서버"], ["ext", "외부 서버"]]} />
            {f.src_kind === "alias" ? (
              <Field label="서버" className="block max-w-xs">
                <select className={selectClass} value={f.src_alias} onChange={(e) => set("src_alias", e.target.value)}>
                  {SOURCE_ALIASES.map((a) => <option key={a} value={a}>{a}</option>)}
                </select>
                <Err msg={errors.src_alias} />
              </Field>
            ) : (
              <div className="grid gap-3 sm:grid-cols-3">
                <Field label="IP"><Input className="rounded-xl font-mono" value={f.src_ip} onChange={(e) => set("src_ip", e.target.value.trim())} /><Err msg={errors.src_ip} /></Field>
                <Field label="SSH 포트"><Input className="rounded-xl" inputMode="numeric" value={f.src_port} onChange={(e) => set("src_port", e.target.value.trim())} /><Err msg={errors.src_port} /></Field>
                <Field label="계정"><Input className="rounded-xl font-mono" autoCapitalize="off" value={f.src_user} onChange={(e) => set("src_user", e.target.value.trim())} /><Err msg={errors.src_user} /></Field>
              </div>
            )}
            <Field label="경로" className="block">
              <Input className="rounded-xl font-mono" placeholder="/home/olduser/app" value={f.src_path} onChange={(e) => set("src_path", e.target.value.trim())} />
              <Err msg={errors.src_path} />
            </Field>
            <Field label="원본 DB" className="block max-w-xs">
              <select className={selectClass} value={f.src_db_type} onChange={(e) => {
                const v = e.target.value as SiteRunForm["src_db_type"];
                setF((s) => ({ ...s, src_db_type: v, src_db_port: s.src_db_port === "5432" || s.src_db_port === "3306" ? (v === "mysql" ? "3306" : "5432") : s.src_db_port }));
              }}>
                <option value="none">없음(옮기지 않음)</option>
                <option value="postgresql">PostgreSQL</option>
                <option value="mysql">MySQL</option>
              </select>
            </Field>
            {f.src_db_type !== "none" && (
              <div className="grid gap-3 sm:grid-cols-4">
                <Field label="DB host"><Input className="rounded-xl font-mono" value={f.src_db_host} onChange={(e) => set("src_db_host", e.target.value.trim())} /><Err msg={errors.src_db_host} /></Field>
                <Field label="DB port"><Input className="rounded-xl" inputMode="numeric" value={f.src_db_port} onChange={(e) => set("src_db_port", e.target.value.trim())} /><Err msg={errors.src_db_port} /></Field>
                <Field label="DB 이름"><Input className="rounded-xl font-mono" value={f.src_db_name} onChange={(e) => set("src_db_name", e.target.value.trim())} /><Err msg={errors.src_db_name} /></Field>
                <Field label="DB 계정"><Input className="rounded-xl font-mono" value={f.src_db_user} onChange={(e) => set("src_db_user", e.target.value.trim())} /><Err msg={errors.src_db_user} /></Field>
              </div>
            )}
            {(f.src_kind === "ext" || f.src_db_type !== "none") && (
              <SecretFields kind="src" secrets={secrets} onChange={setSecrets} withDb={f.src_db_type !== "none"} />
            )}
          </FormSection>
        )}

        {requiresPreflight && (
          <FormSection title="접속 테스트" description="외부 서버나 가져오기는 먼저 0단계(사전 점검)만 실행해 접속과 호스트 지문을 확인합니다. 입력을 바꾸면 다시 테스트해야 합니다.">
            <div className="flex flex-wrap items-center gap-2">
              <Button type="button" variant="outline" className="rounded-xl" disabled={!canWrite || busy !== null || (pfMatches && isActive(pf!.status))} onClick={runPreflight}>
                {busy === "preflight" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <PlugZap className="mr-1 h-4 w-4" />} 접속 테스트
              </Button>
              {preflightRunId && !pfMatches && <span className="text-xs text-muted-foreground">불러오는 중…</span>}
              {pfMatches && (
                <>
                  <StatusBadge status={pf!.status} />
                  {isActive(pf!.status) && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
                  {dryRun && <Badge variant="outline" className="border-violet-300 text-violet-700">dry-run</Badge>}
                  <Link className="text-xs underline" href={`/managed/site-runs/${pf!.id}`} target="_blank">진행 화면</Link>
                </>
              )}
            </div>
            {pfMatches && pf!.status === "waiting" && (
              <p className="text-xs text-amber-700">러너가 질문을 보냈습니다. [진행 화면]에서 답한 뒤 돌아오세요.</p>
            )}
            {pfMatches && pf!.status === "error" && (
              <p className="text-xs text-destructive">접속 테스트 실패{pf!.error_code ? `(${pf!.error_code})` : ""}. 입력을 확인하고 다시 테스트해 주세요.</p>
            )}
            {pfDone && (
              <div className="flex items-start gap-2 rounded-xl bg-emerald-50 p-3 text-sm text-emerald-800">
                <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
                <div className="min-w-0">
                  <p>접속 테스트 통과. 이 서버 지문으로 고정됩니다.</p>
                  <p className="break-all font-mono text-xs">{fingerprint || "(지문 없음)"}</p>
                </div>
              </div>
            )}
          </FormSection>
        )}

        <div className="flex items-center justify-end gap-2">
          {requiresPreflight && !pfDone && <span className="text-xs text-muted-foreground">접속 테스트를 통과해야 시작할 수 있습니다.</span>}
          <Button variant="outline" className="rounded-xl" asChild><Link href="/managed/site-runs">목록</Link></Button>
          <Button className="rounded-xl" disabled={!canStart || busy !== null} onClick={openConfirm}>
            <Rocket className="mr-1 h-4 w-4" /> 생성 시작
          </Button>
        </div>
      </div>

      <Dialog open={confirmOpen} onOpenChange={(o) => { if (busy !== "create") setConfirmOpen(o); }}>
        <DialogContent className="max-h-[90vh] overflow-y-auto rounded-2xl sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>사이트 준비를 시작할까요?</DialogTitle>
            <DialogDescription>아래 항목을 차례로 만듭니다. 질문이 있으면 진행 화면에서 답합니다.</DialogDescription>
          </DialogHeader>
          <dl className="grid grid-cols-[7rem_minmax(0,1fr)] gap-x-3 gap-y-1.5 text-sm">
            <dt className="text-muted-foreground">방식</dt><dd>{MODE_LABEL[f.mode]}</dd>
            <dt className="text-muted-foreground">대상 서버</dt><dd>{targetText}</dd>
            <dt className="text-muted-foreground">사이트</dt><dd className="break-all font-mono">{f.site}</dd>
            <dt className="text-muted-foreground">계정</dt><dd className="font-mono">/home/{f.user}</dd>
            <dt className="text-muted-foreground">서비스</dt><dd className="break-all font-mono text-xs">{f.site}-frontend · {f.site}-backend (포트 자동 배정)</dd>
            {f.mode === "create" && <><dt className="text-muted-foreground">개발 스택</dt><dd>{STACK_LABEL[f.stack]}</dd></>}
            <dt className="text-muted-foreground">DB</dt><dd>{dbText}</dd>
            <dt className="text-muted-foreground">nginx</dt><dd>{f.target === "internal" ? `web1 sites-available/${f.site}.conf` : isSplit ? `${chosen!.web_name} ${chosen!.web_ip} → ${chosen!.app_private_ip}` : "고객 서버 nginx"}</dd>
            {f.target === "internal" && <><dt className="text-muted-foreground">방화벽</dt><dd>web2·{f.db_type === "mysql" ? "db" : f.db_type === "postgresql" ? "post" : "-"} 허용 규칙</dd></>}
            {isSplit && <><dt className="text-muted-foreground">방화벽</dt><dd>바꾸지 않음 — ACG 확인({chosen!.web_name} → 앱 포트 열림, 인터넷 → 앱 포트 막힘)</dd></>}
            <dt className="text-muted-foreground">DNS</dt><dd className="break-all">{dnsText}</dd>
            <dt className="text-muted-foreground">인증서</dt><dd>{f.dns_mode === "skip" ? "DNS 건너뜀 — 인증서 단계에서 확인" : `certbot ${f.site}${f.tls_www ? ` + www.${f.site}` : ""}`}</dd>
            {f.mode === "import" && <><dt className="text-muted-foreground">원본</dt><dd className="break-all font-mono text-xs">{params.source?.alias_or_ext}:{f.src_path}</dd></>}
            {fingerprint && <><dt className="text-muted-foreground">호스트 지문</dt><dd className="break-all font-mono text-xs">{fingerprint}</dd></>}
          </dl>
          {dryRun === true && (
            <p className="rounded-xl bg-violet-50 p-3 text-sm text-violet-800">서버가 dry-run 모드입니다. 실제로 만들지 않고 각 단계를 점검만 합니다.</p>
          )}
          {dryRun === null && (
            <p className="text-xs text-muted-foreground">서버 설정에 따라 dry-run(점검만)으로 실행될 수 있습니다. 시작 후 진행 화면에 표시됩니다.</p>
          )}
          <DialogFooter>
            <Button variant="outline" className="rounded-xl" disabled={busy === "create"} onClick={() => setConfirmOpen(false)}>취소</Button>
            <Button className="rounded-xl" disabled={busy === "create"} onClick={create}>
              {busy === "create" && <Loader2 className="mr-1 h-4 w-4 animate-spin" />} 시작
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </PageTransition>
  );
}
