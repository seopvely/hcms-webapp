"use client";
// 사이트 준비 완료 뒤 TI(crawling.hankyeul.com) 고객사 연결 카드(JOB-2026-10-25-009). createsite 카드(site-run-createsite)와 같은 형식.
// ① TI 고객사 연결(단계 11 — 온보딩 업체 = TI 테넌트, 담당자 = tenant_admin 사용자) ② 상태 확인(TI 조회)
// ③ 비밀번호 설정 메일(단계 13 — 확인 다이얼로그 뒤 TI 가 새 링크를 만들고 hcms 가 메일로만 보낸다).
// 상태는 언제나 GET /crawling 으로 다시 읽는다(각 단계는 서버에서 멱등 — 다시 눌러도 같은 결과를 이어 받는다).
// 비밀번호 설정 링크는 화면에 오지 않는다. 담당자 이메일은 서버가 원문을 저장하지 않아 이 컴포넌트 상태로만 들고 보낸다
// (React Query 캐시·localStorage·console 금지).
import { useState } from "react";
import Link from "next/link";
import { useQueryClient } from "@tanstack/react-query";
import { Building2, CheckCircle2, Loader2, Mail, RefreshCw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { AppAlertDialog } from "@/components/common/app-alert-dialog";
import { useToast } from "@/components/common/app-toast";
import { Field, fmtDateTime } from "@/components/managed/field";
import { useStaffGet } from "@/lib/staff-ops";
import {
  RE_EMAIL, TI_LINK_STATUS_LABEL, TI_NAME_MAX, tiConnect, tiError, tiQueryKey, tiRefresh, tiSendInvite, tiStatePath, unwrap,
  type SiteRunDetail, type TiLink, type TiState,
} from "@/lib/staff-site-runs";

type Action = "connect" | "refresh" | "invite";

function StepTitle({ n, title, done, icon: Icon }: { n: string; title: string; done: boolean; icon: typeof Building2 }) {
  return (
    <p className="flex items-center gap-1.5 text-sm font-semibold">
      {done ? <CheckCircle2 className="h-4 w-4 text-emerald-600" /> : <Icon className="h-4 w-4 text-muted-foreground" />}
      <span>{n} {title}</span>
    </p>
  );
}

const yesNo = (v: boolean | null | undefined, yes: string, no: string) => (v == null ? "-" : v ? yes : no);

export function SiteRunCrawling({ run, canWrite }: { run: SiteRunDetail; canWrite: boolean }) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const dryRun = !!run.params?.dry_run;
  const { data: raw, isLoading, error } = useStaffGet<unknown>(tiQueryKey(run.id), dryRun ? null : tiStatePath(run.id));
  const state = unwrap<TiState | undefined>(raw);
  const enabled = !!state?.enabled;
  const link: TiLink | null = state?.link ?? null;
  const otherRun = state?.other_run ?? null;
  const ids = link?.external_ids ?? {};
  const params = link?.params ?? {};
  const diag = link?.last_diagnostics ?? null;

  const [busy, setBusy] = useState<Action | null>(null);
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["staff", ...tiQueryKey(run.id)] });

  /** 공통 실행 — 오류 객체는 요청 본문(이메일)을 들고 있으므로 tiError 결과만 쓴다 */
  const act = async <T,>(action: Action, fn: () => Promise<T>, fail: string): Promise<{ ok: boolean; value?: T }> => {
    if (busy) return { ok: false };
    setBusy(action);
    try {
      return { ok: true, value: await fn() };
    } catch (err) {
      toast("error", tiError(err, fail).message);
      return { ok: false };
    } finally {
      setBusy(null);
      refresh();
    }
  };

  // ── 표시 상태 ──
  const tenantLinked = !!ids.tenant_id;
  const userLinked = !!ids.user_id;
  const invited = !!ids.invite_sent_at || !!ids.invite_already_active;
  const locked = !enabled || !canWrite || !!otherRun;
  const emailOk = RE_EMAIL.test(email.trim());
  const nameOk = name.trim().length > 0 && name.trim().length <= TI_NAME_MAX;
  const company = link ? { name: params.company_name, ref: params.external_ref } : state?.company
    ? { name: state.company.company_name, ref: state.company.external_ref } : null;

  const submitConnect = async () => {
    if (!emailOk || !nameOk) return;
    const to = email, who = name;
    const r = await act("connect", () => tiConnect(run.id, to, who), "TI 고객사를 연결하지 못했습니다.");
    if (r.ok) toast("success", "TI 고객사·사용자를 연결했습니다(메일은 ③ 에서 보냅니다).");
  };
  const submitInvite = async () => {
    if (!emailOk) return;
    const to = email;
    const r = await act("invite", () => tiSendInvite(run.id, to), "메일을 보내지 못했습니다.");
    if (!r.ok) return;
    toast("success", r.value ? "고객이 이미 비밀번호를 설정했습니다 — 메일을 보내지 않았습니다." : "비밀번호 설정 메일을 보냈습니다.");
    setEmail("");
  };

  if (dryRun) {
    return (
      <Card className="rounded-2xl"><CardContent className="space-y-1 p-4">
        <h3 className="text-sm font-semibold">TI 고객사 연결</h3>
        <p className="text-sm text-muted-foreground">dry-run 실행이라 연결할 수 없음 — 실제 서버에 만든 사이트가 없습니다.</p>
      </CardContent></Card>
    );
  }

  return (
    <Card className="rounded-2xl"><CardContent className="space-y-4 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">TI 고객사 연결</h3>
        {link && <Badge variant="outline" className={link.status === "error" ? "border-red-300 text-red-700" : ""}>{TI_LINK_STATUS_LABEL[link.status] ?? link.status}</Badge>}
        {isLoading && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
      </div>

      {error && !state && <p className="text-sm text-destructive">연결 상태를 불러오지 못했습니다.</p>}
      {state && !enabled && (
        <p className="rounded-xl bg-muted/60 p-3 text-xs">TI 연동 준비 중 (TI 프로비저닝 API 배포 후 켜짐)</p>
      )}
      {state && enabled && !canWrite && (
        <p className="text-xs text-muted-foreground">조회만 가능합니다(onboarding 쓰기 권한이 있는 관리자만 실행).</p>
      )}
      {otherRun && (
        <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800">
          이 사이트는 다른 run 에서 이미 TI 에 연결됐습니다({otherRun.company_name ?? "-"}, {TI_LINK_STATUS_LABEL[otherRun.status] ?? otherRun.status}) —{" "}
          <Link className="font-mono underline" href={`/managed/site-runs/${encodeURIComponent(otherRun.run_id)}`}>{otherRun.run_id.slice(0, 8)}</Link>
          {" "}화면에서 진행하세요. 다른 고객이면 관리자에게 알려 주세요.
        </p>
      )}
      {state && !link && state.company_error && (
        <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800">{tiError({ response: { data: { code: state.company_error } } }, "고객 회사를 확인할 수 없습니다.").message}</p>
      )}
      {link?.last_error && (
        <p className="rounded-xl border border-red-200 bg-red-50 p-2 text-xs text-red-700">
          마지막 오류: {link.last_error_message || link.last_error}
          {link.last_error_message && <span className="ml-1 font-mono opacity-70">({link.last_error})</span>}
        </p>
      )}

      {/* ① TI 고객사 연결 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="①" title="TI 고객사 연결" done={tenantLinked && userLinked} icon={Building2} />
        {company && (
          <dl className="grid grid-cols-[7rem_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-sm">
            <dt className="text-muted-foreground">고객사</dt><dd>{company.name ?? "-"}</dd>
            <dt className="text-muted-foreground">external_ref</dt><dd className="break-all font-mono text-xs leading-5">{company.ref ?? "-"}</dd>
            {tenantLinked && <><dt className="text-muted-foreground">TI 테넌트</dt><dd className="font-mono text-xs leading-5">{ids.tenant_id}{ids.tenant_active === false ? " (비활성)" : ""}</dd></>}
            {userLinked && (
              <>
                <dt className="text-muted-foreground">사용자</dt>
                <dd className="text-xs leading-5"><span className="font-mono">{ids.user_id}</span> · {params.display_name ?? "-"} · <span className="font-mono">{ids.user_email_masked ?? "-"}</span> · {ids.role === "tenant_viewer" ? "보기 전용" : "관리자"}</dd>
              </>
            )}
          </dl>
        )}
        {userLinked && ids.role === "tenant_viewer" && (
          <p className="rounded-xl bg-amber-50 p-2 text-xs text-amber-800">이 이메일은 TI 에 이미 보기 전용(tenant_viewer)으로 있던 사용자입니다 — 고객사 관리자 권한이 필요하면 TI 관리자에게 role 변경을 요청하세요.</p>
        )}
        {!userLinked && canWrite && (
          <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); submitConnect(); }}>
            <div className="flex flex-wrap items-end gap-2">
              <Field label="담당자 이름" className="min-w-0 flex-1 sm:max-w-[12rem]">
                <Input className="rounded-xl" autoComplete="off" maxLength={TI_NAME_MAX} disabled={locked || !!state?.company_error}
                  value={name} onChange={(e) => setName(e.target.value)} placeholder="홍길동" />
              </Field>
              <Field label="담당자 이메일" className="min-w-0 flex-1 sm:max-w-sm">
                <Input type="email" className="rounded-xl" autoComplete="off" spellCheck={false} disabled={locked || !!state?.company_error}
                  value={email} onChange={(e) => setEmail(e.target.value)} placeholder="ceo@example.co.kr" />
              </Field>
              <Button type="submit" className="rounded-xl" disabled={locked || !!state?.company_error || !emailOk || !nameOk || busy !== null}>
                {busy === "connect" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Building2 className="mr-1 h-4 w-4" />} TI 고객사 연결
              </Button>
            </div>
            {email && !emailOk && <p className="text-xs text-destructive">이메일 형식이 올바르지 않습니다.</p>}
            <p className="text-xs text-muted-foreground">
              온보딩 업체가 TI 고객사(테넌트)가 되고, 담당자는 고객사 관리자로 만들어집니다. 이 단계에서는 메일을 보내지 않습니다.
              이메일은 저장하지 않고 가린 주소만 보입니다.
            </p>
          </form>
        )}
      </section>

      {/* ② 상태 확인 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="②" title="상태 확인" done={!!diag?.checked_at} icon={RefreshCw} />
        {!tenantLinked && <p className="text-xs text-muted-foreground">TI 고객사를 먼저 연결하세요.</p>}
        {diag?.checked_at && (
          <dl className="grid grid-cols-[7rem_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-sm">
            <dt className="text-muted-foreground">확인</dt><dd>{fmtDateTime(diag.checked_at)}</dd>
            <dt className="text-muted-foreground">고객사</dt><dd>{yesNo(diag.tenant_active, "활성", "비활성")}</dd>
            <dt className="text-muted-foreground">사용자</dt>
            <dd>{diag.user_found ? `${yesNo(diag.user_active, "활성", "비활성")} · ${yesNo(diag.must_set_password, "비밀번호 미설정", "비밀번호 설정함")}` : "TI 에 없음"}</dd>
            <dt className="text-muted-foreground">마지막 로그인</dt><dd>{diag.last_login_at ? fmtDateTime(diag.last_login_at) : "없음"}</dd>
          </dl>
        )}
        {tenantLinked && canWrite && (
          <Button type="button" variant="outline" className="rounded-xl" disabled={locked || busy !== null}
            onClick={async () => { if ((await act("refresh", () => tiRefresh(run.id), "상태를 확인하지 못했습니다.")).ok) toast("success", "TI 상태를 확인했습니다."); }}>
            {busy === "refresh" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-1 h-4 w-4" />} 상태 확인
          </Button>
        )}
      </section>

      {/* ③ 비밀번호 설정 메일 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="③" title="비밀번호 설정 메일" done={invited} icon={Mail} />
        {!userLinked && <p className="text-xs text-muted-foreground">TI 고객사·사용자를 먼저 연결하세요.</p>}
        {ids.invite_sent_at && (
          <p className="text-sm">
            보냄 ({fmtDateTime(ids.invite_sent_at)}){ids.invite_expires_at ? ` · 링크 만료 ${fmtDateTime(ids.invite_expires_at)}` : ""}
            {link?.reissue_attempt ? <span className="ml-1 text-xs text-muted-foreground">발급 {link.reissue_attempt}회</span> : null}
          </p>
        )}
        {ids.invite_already_active && <p className="rounded-xl bg-emerald-50 p-2 text-xs text-emerald-800">고객이 이미 비밀번호를 설정했습니다 — 메일을 보내지 않습니다.</p>}
        {userLinked && canWrite && !ids.invite_already_active && (
          <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); if (emailOk) setConfirmOpen(true); }}>
            <div className="flex flex-wrap items-end gap-2">
              <Field label="담당자 이메일" className="min-w-0 flex-1 sm:max-w-sm">
                <Input type="email" className="rounded-xl" autoComplete="off" spellCheck={false} disabled={locked}
                  value={email} onChange={(e) => setEmail(e.target.value)} placeholder={ids.user_email_masked ?? "ceo@example.co.kr"} />
              </Field>
              <Button type="submit" className="rounded-xl" disabled={locked || !emailOk || busy !== null}>
                {busy === "invite" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Mail className="mr-1 h-4 w-4" />} {ids.invite_sent_at ? "다시 보내기" : "비밀번호 설정 메일 보내기"}
              </Button>
            </div>
            {email && !emailOk && <p className="text-xs text-destructive">이메일 형식이 올바르지 않습니다.</p>}
            <p className="text-xs text-muted-foreground">① 에서 연결한 이메일을 다시 입력하세요(서버는 원문을 저장하지 않습니다).</p>
          </form>
        )}
      </section>

      <AppAlertDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title="비밀번호 설정 메일 보내기"
        description={`${ids.user_email_masked ?? "담당자"} 에게 TI 비밀번호 설정 메일을 보냅니다. 보내면 이전에 보낸 링크는 바로 쓸 수 없게 됩니다.`}
        confirmText="보내기"
        cancelText="닫기"
        onConfirm={() => { setConfirmOpen(false); submitInvite(); }}
      />
    </CardContent></Card>
  );
}
