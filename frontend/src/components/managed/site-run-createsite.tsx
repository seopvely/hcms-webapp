"use client";
// 사이트 준비 완료 뒤 createsite 등록 카드(JOB-2026-10-24-031). WealthReach 카드(site-run-wealthreach)와 같은 형식.
// ① 사이트 등록(단계 5) ② SSH 키 발급·설치(맥미니 러너가 web2 에 설치하는 후속 run) ③ SSH 확인(단계 6)
// ④ usersite 첫 코드 배포(createsite 가 백그라운드로 배포 — 그 전에는 사이트에 /api/sync 가 없어 트래커 push 가 실패한다)
// ⑤ 고객 계정 ⑥ 비밀번호 설정 메일(단계 7) ⑦ 트래커 반영(단계 10, WealthReach 트래커 키를 createsite 사이트에 넣는다).
// 상태는 언제나 GET /createsite 로 다시 읽는다(각 단계는 서버에서 멱등 — 다시 눌러도 같은 결과를 이어 받는다).
// 비밀번호 설정 링크(setup_url)는 서버가 메일로만 보내고 화면에는 오지 않는다.
// 고객 이메일은 서버가 원문을 저장하지 않아 ⑤·⑥ 모두 이 컴포넌트 상태로만 들고 보낸다(React Query 캐시·localStorage·console 금지).
import { useState } from "react";
import Link from "next/link";
import { useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Globe, KeyRound, Loader2, Mail, Radio, Rocket, ShieldCheck, UserPlus } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { useToast } from "@/components/common/app-toast";
import { Field, fmtDateTime } from "@/components/managed/field";
import { StatusBadge } from "@/components/managed/site-run-ui";
import { useStaffGet } from "@/lib/staff-ops";
import {
  CS_LINK_STATUS_LABEL, RE_EMAIL, csCodeDeploy, csDeployActive, csError, csIssueKey, csLinkCustomer, csPushTracking, csQueryKey,
  csRegister, csSendInvite, csSshTest, csStatePath, isActive, unwrap,
  type CsLink, type CsState, type SiteRunDetail,
} from "@/lib/staff-site-runs";

type Action = "register" | "key" | "ssh" | "deploy" | "customer" | "invite" | "tracking";

const DEPLOY_STATUS_LABEL = { queued: "대기", running: "배포 중", succeeded: "완료", failed: "실패" } as const;
const DEPLOY_STEP_MARK = { ok: "✓", skipped: "–", failed: "✕", pending: "·" } as const;

function StepTitle({ n, title, done, icon: Icon }: { n: string; title: string; done: boolean; icon: typeof Globe }) {
  return (
    <p className="flex items-center gap-1.5 text-sm font-semibold">
      {done ? <CheckCircle2 className="h-4 w-4 text-emerald-600" /> : <Icon className="h-4 w-4 text-muted-foreground" />}
      <span>{n} {title}</span>
    </p>
  );
}

export function SiteRunCreatesite({ run, canWrite }: { run: SiteRunDetail; canWrite: boolean }) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const dryRun = !!run.params?.dry_run;
  // 키 설치 run·코드 배포가 진행 중이면 5초마다 다시 읽는다(조회가 createsite 배포 상태도 다시 읽어 온다)
  const { data: raw, isLoading, error } = useStaffGet<unknown>(csQueryKey(run.id), dryRun ? null : csStatePath(run.id), undefined, {
    refetchInterval: (d) => {
      const lk = unwrap<CsState | undefined>(d)?.link;
      return isActive(lk?.pubkey_run?.status) || csDeployActive(lk?.external_ids?.code_deploy_status) ? 5000 : false;
    },
  });
  const state = unwrap<CsState | undefined>(raw);
  const enabled = !!state?.enabled;
  const link: CsLink | null = state?.link ?? null;
  const otherRun = state?.other_run ?? null;
  const ids = link?.external_ids ?? {};
  const params = link?.params ?? {};
  const internal = run.target === "internal";
  // 외부는 맥미니가 아는 서버(목록에서 고른 사이트, params.ext.alias)만 키 설치 가능(JOB-2026-11-05-023)
  const keyable = internal || !!run.params?.ext?.alias;

  const [busy, setBusy] = useState<Action | null>(null);
  const [email, setEmail] = useState("");

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["staff", ...csQueryKey(run.id)] });

  /** 공통 실행 — 오류 객체는 요청 본문(이메일)을 들고 있으므로 csError 결과만 쓴다 */
  const act = async (action: Action, fn: () => Promise<unknown>, ok: string, fail: string): Promise<boolean> => {
    if (busy) return false;
    setBusy(action);
    try {
      await fn();
      toast("success", ok);
      return true;
    } catch (err) {
      toast("error", csError(err, fail).message);
      return false;
    } finally {
      setBusy(null);
      refresh();
    }
  };

  // ── 표시 상태 ──
  const registered = !!ids.site_id;
  const pubkeyRun = link?.pubkey_run ?? null;
  const installed = !!link?.key_installed;
  const sshOk = !!ids.ssh_ok_at;
  const codeDeploy = !!params.code_deploy;
  const deployStatus = ids.code_deploy_status ?? null;
  const deploying = csDeployActive(deployStatus);
  const deployed = deployStatus === "succeeded";
  // ⑦ 트래커 반영은 사이트에 /api/sync 가 생긴 뒤(코드 배포 성공)에만 — 가져온 사이트는 저장만(직접 설치), 이미 반영된 사이트는 다시 반영 허용
  const trackingReady = !codeDeploy || deployed || !!ids.tracking_pushed;
  const customerLinked = !!ids.admin_id && !!ids.member_linked;
  const invited = !!ids.invite_sent_at || !!ids.invite_already_active;
  const locked = !enabled || !canWrite || !!otherRun;
  const emailOk = RE_EMAIL.test(email.trim());

  const submitCustomer = () => {
    if (!emailOk) return;
    const to = email;
    act("customer", () => csLinkCustomer(run.id, to), "고객 계정을 연결했습니다.", "고객 계정을 연결하지 못했습니다.");
  };
  const submitInvite = async () => {
    if (!emailOk) return;
    const to = email;
    const sent = await act("invite", () => csSendInvite(run.id, to), "비밀번호 설정 메일을 보냈습니다(이미 설정한 고객이면 보내지 않음).", "메일을 보내지 못했습니다.");
    if (sent) setEmail("");
  };

  if (dryRun) {
    return (
      <Card className="rounded-2xl"><CardContent className="space-y-1 p-4">
        <h3 className="text-sm font-semibold">createsite 등록</h3>
        <p className="text-sm text-muted-foreground">dry-run 실행이라 등록할 수 없음 — 실제 서버에 만든 사이트가 없습니다.</p>
      </CardContent></Card>
    );
  }

  return (
    <Card className="rounded-2xl"><CardContent className="space-y-4 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">createsite 등록</h3>
        {link && <Badge variant="outline" className={link.status === "error" ? "border-red-300 text-red-700" : ""}>{CS_LINK_STATUS_LABEL[link.status] ?? link.status}</Badge>}
        {isLoading && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
      </div>

      {error && !state && <p className="text-sm text-destructive">등록 상태를 불러오지 못했습니다.</p>}
      {state && !enabled && (
        <p className="rounded-xl bg-muted/60 p-3 text-xs">createsite 연동 준비 중 (createsite 내부 API 확인 후 켜짐)</p>
      )}
      {state && enabled && !canWrite && (
        <p className="text-xs text-muted-foreground">조회만 가능합니다(onboarding 쓰기 권한이 있는 관리자만 실행).</p>
      )}
      {otherRun && (
        <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800">
          이 사이트는 다른 run 에서 이미 createsite 에 등록됐습니다({CS_LINK_STATUS_LABEL[otherRun.status] ?? otherRun.status}) —{" "}
          <Link className="font-mono underline" href={`/managed/site-runs/${encodeURIComponent(otherRun.run_id)}`}>{otherRun.run_id.slice(0, 8)}</Link>
          {" "}화면에서 진행하세요. 다른 고객이면 관리자에게 알려 주세요.
        </p>
      )}
      {link?.last_error && (
        <p className="rounded-xl border border-red-200 bg-red-50 p-2 text-xs text-red-700">
          마지막 오류: {link.last_error_message || link.last_error}
          {link.last_error_message && <span className="ml-1 font-mono opacity-70">({link.last_error})</span>}
        </p>
      )}

      {/* ① 사이트 등록 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="①" title="사이트 등록" done={registered} icon={Globe} />
        {registered ? (
          <dl className="grid grid-cols-[7rem_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-sm">
            <dt className="text-muted-foreground">사이트 ID</dt><dd className="break-all font-mono text-xs leading-5">{ids.site_id}</dd>
            <dt className="text-muted-foreground">서버</dt>
            <dd className="font-mono text-xs leading-5">{params.server_ip ?? "-"} · 프론트 {params.frontend_port ?? "-"} · 백엔드 {params.server_port ?? "-"}</dd>
            <dt className="text-muted-foreground">계정·경로</dt><dd className="font-mono text-xs leading-5">{params.ssh_username ?? "-"} · {params.ssh_deploy_path ?? "-"}</dd>
            <dt className="text-muted-foreground">DB</dt><dd>{params.db_type ?? "-"}</dd>
            <dt className="text-muted-foreground">코드 배포</dt><dd>{params.code_deploy ? "사용(새로 만든 usersite)" : "안 함(가져온 사이트·Vite 스택 — 터미널 등 접속 기능만)"}</dd>
            <dt className="text-muted-foreground">host key</dt><dd className="break-all font-mono text-xs leading-5">{params.host_key_type} {params.host_fingerprint}</dd>
          </dl>
        ) : (
          <>
            <p className="text-xs text-muted-foreground">사이트 준비 결과(계정·포트·DB)와 서버 host key 지문으로 createsite 에 사이트를 만듭니다.</p>
            {canWrite && (
              <Button type="button" className="rounded-xl" disabled={locked || busy !== null}
                onClick={() => act("register", () => csRegister(run.id), "createsite 에 사이트를 등록했습니다.", "사이트를 등록하지 못했습니다.")}>
                {busy === "register" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Globe className="mr-1 h-4 w-4" />} 사이트 등록
              </Button>
            )}
          </>
        )}
      </section>

      {/* ② SSH 키 발급·설치 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="②" title="SSH 키 발급·설치" done={installed} icon={KeyRound} />
        {!registered && <p className="text-xs text-muted-foreground">사이트를 먼저 등록하세요.</p>}
        {registered && !keyable && <p className="rounded-xl bg-amber-50 p-2 text-xs text-amber-800">직접 입력한 외부 서버는 키 등록을 지원하지 않습니다(외부 서버 목록에서 고른 사이트만).</p>}
        {ids.public_key_fingerprint && (
          <p className="text-xs">공개키 <span className="break-all font-mono">{ids.public_key_fingerprint}</span> <span className="text-muted-foreground">(비밀값 아님)</span></p>
        )}
        {pubkeyRun && (
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className="text-muted-foreground">설치 작업</span>
            <Link className="font-mono underline" href={`/managed/site-runs/${encodeURIComponent(pubkeyRun.id)}`}>{pubkeyRun.id.slice(0, 8)}</Link>
            <StatusBadge status={pubkeyRun.status} />
            {pubkeyRun.dry_run && <Badge variant="outline" className="border-violet-300 text-violet-700">dry-run</Badge>}
            {pubkeyRun.action && <span className="text-muted-foreground">결과 {pubkeyRun.action}</span>}
            {pubkeyRun.error_code && <span className="font-mono text-red-700">{pubkeyRun.error_code}</span>}
          </div>
        )}
        {pubkeyRun?.status === "done" && pubkeyRun.dry_run && !installed && (
          <p className="text-xs text-amber-800">dry-run 설치는 실제로 키를 넣지 않습니다(설치 run 은 ONBOARDING_DRY_RUN 설정을 따름) — 그 설정을 끈 뒤 다시 누르세요. 켜져 있는 동안은 ③ 이후를 진행할 수 없습니다.</p>
        )}
        {registered && keyable && !installed && canWrite && !isActive(pubkeyRun?.status) && (
          <Button type="button" className="rounded-xl" disabled={locked || busy !== null}
            onClick={() => act("key", () => csIssueKey(run.id), "SSH 키 설치 작업을 만들었습니다.", "SSH 키를 발급하지 못했습니다.")}>
            {busy === "key" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <KeyRound className="mr-1 h-4 w-4" />} {pubkeyRun ? "다시 설치" : "발급·설치"}
          </Button>
        )}
        {isActive(pubkeyRun?.status) && <p className="text-xs text-muted-foreground">{internal ? "web2" : "사이트 서버"} 에 공개키를 넣는 중입니다(이 카드는 5초마다 갱신).</p>}
      </section>

      {/* ③ SSH 확인 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="③" title="SSH 확인" done={sshOk} icon={ShieldCheck} />
        {!installed && <p className="text-xs text-muted-foreground">SSH 키 설치가 끝난 뒤 확인합니다.</p>}
        {ids.ssh_checked_at && (
          <p className="text-xs">
            확인 {fmtDateTime(ids.ssh_checked_at)}
            {ids.last_host_fingerprint && <> · host key <span className="break-all font-mono">{ids.last_host_fingerprint}</span></>}
          </p>
        )}
        {installed && canWrite && (
          <Button type="button" variant={sshOk ? "outline" : "default"} className="rounded-xl" disabled={locked || busy !== null}
            onClick={() => act("ssh", () => csSshTest(run.id), "createsite 가 키로 접속했습니다.", "SSH 확인에 실패했습니다.")}>
            {busy === "ssh" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <ShieldCheck className="mr-1 h-4 w-4" />} {sshOk ? "다시 확인" : "SSH 확인"}
          </Button>
        )}
      </section>

      {/* ④ usersite 첫 코드 배포 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="④" title="코드 배포" done={deployed} icon={Rocket} />
        {registered && !codeDeploy ? (
          <p className="text-xs text-muted-foreground">가져온 사이트·Vite 스택 사이트는 createsite 가 코드를 배포하지 않습니다(등록·SSH 키까지 하면 createsite 터미널을 쓸 수 있습니다).</p>
        ) : !sshOk ? (
          <p className="text-xs text-muted-foreground">③ SSH 확인이 끝난 뒤 배포합니다(배포는 확인된 키·host key 로 접속).</p>
        ) : (
          <p className="text-xs text-muted-foreground">createsite 가 usersite 코드를 사이트 서버에 처음 배포하고, 끝나면 설정을 동기화합니다(보통 2분 안팎, 외부 서버는 더 걸림).</p>
        )}
        {deployStatus && (
          <div className="space-y-1">
            <p className="flex flex-wrap items-center gap-2 text-sm">
              <Badge variant="outline" className={deployStatus === "failed" ? "border-red-300 text-red-700" : deployed ? "border-emerald-300 text-emerald-700" : ""}>
                {deploying && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}{DEPLOY_STATUS_LABEL[deployStatus] ?? deployStatus}
              </Badge>
              <span className="text-xs text-muted-foreground">
                {ids.code_deploy_attempt ? `${ids.code_deploy_attempt}회차 · ` : ""}시작 {fmtDateTime(ids.code_deploy_started_at)}
                {ids.code_deploy_finished_at ? ` · 끝 ${fmtDateTime(ids.code_deploy_finished_at)}` : ""}
              </span>
              {ids.code_deploy_error && <span className="font-mono text-xs text-red-700">{ids.code_deploy_error}</span>}
              {ids.code_deploy_sync && <span className="text-xs text-muted-foreground">동기화 <span className="font-mono">{ids.code_deploy_sync}</span></span>}
            </p>
            {!!ids.code_deploy_steps?.length && (
              <ol className="grid gap-0.5 text-xs sm:grid-cols-2">
                {ids.code_deploy_steps.map((st) => (
                  <li key={st.index} className={st.status === "failed" ? "text-red-700" : st.status === "pending" ? "text-muted-foreground" : ""}>
                    {deploying && ids.code_deploy_current_step === st.index ? <Loader2 className="mr-1 inline h-3 w-3 animate-spin" /> : <span className="mr-1 inline-block w-3 text-center font-mono">{DEPLOY_STEP_MARK[st.status]}</span>}
                    {st.label}
                  </li>
                ))}
              </ol>
            )}
            {deployStatus === "failed" && <p className="text-xs text-muted-foreground">자세한 원인은 createsite 활동 로그·직원 화면에서 봅니다. 고친 뒤 다시 배포하세요.</p>}
          </div>
        )}
        {registered && codeDeploy && sshOk && canWrite && !deploying && (
          <Button type="button" variant={deployed ? "outline" : "default"} className="rounded-xl" disabled={locked || busy !== null}
            onClick={() => act("deploy", () => csCodeDeploy(run.id), "코드 배포를 시작했습니다(이 카드는 5초마다 갱신).", "코드 배포를 시작하지 못했습니다.")}>
            {busy === "deploy" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Rocket className="mr-1 h-4 w-4" />} {deployStatus ? "다시 배포" : "코드 배포"}
          </Button>
        )}
      </section>

      {/* ⑤ 고객 계정 + ⑥ 비밀번호 설정 메일 — 고객 개인 계정을 발급하지 않으면(2026-10-25 결정) 안내만 */}
      {state?.customer_accounts === false ? (
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="⑤" title="고객 계정" done={registered} icon={UserPlus} />
        <p className="text-xs text-muted-foreground">
          고객 개인 계정은 발급하지 않습니다 — 한결랩 관리 계정(kks@hankyeul.com)이 createsite 에서 이 사이트를 관리합니다.
        </p>
      </section>
      ) : (
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="⑤" title="고객 계정" done={customerLinked} icon={UserPlus} />
        <StepTitle n="⑥" title="비밀번호 설정 메일" done={invited} icon={Mail} />
        {!registered && <p className="text-xs text-muted-foreground">사이트를 먼저 등록하세요.</p>}
        {ids.customer_email_masked && <p className="text-sm">고객 <span className="font-mono">{ids.customer_email_masked}</span>{customerLinked ? " · 사이트 소유자로 연결됨" : ""}</p>}
        {ids.invite_sent_at && (
          <p className="text-sm">
            보냄 ({fmtDateTime(ids.invite_sent_at)}){ids.invite_expires_at ? ` · 링크 만료 ${fmtDateTime(ids.invite_expires_at)}` : ""}
            {link?.reissue_attempt ? <span className="ml-1 text-xs text-muted-foreground">발급 {link.reissue_attempt}회</span> : null}
          </p>
        )}
        {ids.invite_already_active && <p className="rounded-xl bg-emerald-50 p-2 text-xs text-emerald-800">고객이 이미 비밀번호를 설정했습니다 — 메일을 보내지 않습니다.</p>}
        {registered && canWrite && !ids.invite_already_active && (
          <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); if (customerLinked) submitInvite(); else submitCustomer(); }}>
            <div className="flex flex-wrap items-end gap-2">
              <Field label="고객 이메일" className="min-w-0 flex-1 sm:max-w-sm">
                <Input type="email" className="rounded-xl" autoComplete="off" spellCheck={false} disabled={locked}
                  value={email} onChange={(e) => setEmail(e.target.value)} placeholder="owner@example.co.kr" />
              </Field>
              {!customerLinked ? (
                <Button type="submit" className="rounded-xl" disabled={locked || !emailOk || busy !== null}>
                  {busy === "customer" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <UserPlus className="mr-1 h-4 w-4" />} 계정 연결
                </Button>
              ) : (
                <Button type="submit" className="rounded-xl" disabled={locked || !emailOk || busy !== null}>
                  {busy === "invite" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Mail className="mr-1 h-4 w-4" />} {ids.invite_sent_at ? "다시 보내기" : "메일 보내기"}
                </Button>
              )}
            </div>
            {email && !emailOk && <p className="text-xs text-destructive">이메일 형식이 올바르지 않습니다.</p>}
            <p className="text-xs text-muted-foreground">
              {customerLinked
                ? "⑤ 에서 연결한 이메일을 다시 입력하세요(서버는 원문을 저장하지 않습니다). 다시 보내면 새 링크를 보내고 이전 링크는 바로 무효가 됩니다."
                : "같은 이메일의 고객은 여러 사이트에서 같은 createsite 계정을 씁니다. 이메일은 저장하지 않고 가린 주소만 보입니다."}
            </p>
          </form>
        )}
      </section>
      )}

      {/* ⑦ 트래커 반영 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="⑦" title="트래커 반영" done={!!ids.tracking_pushed} icon={Radio} />
        {!state?.wealthreach_tracker && <p className="text-xs text-muted-foreground">WealthReach 카드에서 추적 스크립트를 먼저 발급하세요.</p>}
        {ids.tracking_at && (
          <p className="text-sm">
            {ids.tracking_pushed ? "사이트에 반영됨" : ids.tracking_saved ? "createsite 에 저장만 됨" : "저장 안 됨"} ({fmtDateTime(ids.tracking_at)})
            {ids.tracking_push_detail && <span className="ml-1 font-mono text-xs text-muted-foreground">{ids.tracking_push_detail}</span>}
          </p>
        )}
        {ids.tracking_push_detail === "manual_install_required" && (
          <p className="rounded-xl bg-amber-50 p-2 text-xs text-amber-800">가져온 사이트·Vite 스택 사이트는 코드 배포를 하지 않습니다 — WealthReach 스니펫을 사이트에 직접 넣으세요.</p>
        )}
        {registered && state?.wealthreach_tracker && !trackingReady && (
          <p className="text-xs text-muted-foreground">④ 코드 배포가 끝난 뒤 반영합니다(배포 전 사이트에는 설정 동기화 경로가 없습니다).</p>
        )}
        {registered && canWrite && state?.wealthreach_tracker && trackingReady && (
          <Button type="button" variant={ids.tracking_pushed ? "outline" : "default"} className="rounded-xl" disabled={locked || busy !== null || deploying}
            onClick={() => act("tracking", () => csPushTracking(run.id), "트래커 키를 createsite 에 반영했습니다.", "트래커를 반영하지 못했습니다.")}>
            {busy === "tracking" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Radio className="mr-1 h-4 w-4" />} {ids.tracking_at ? "다시 반영" : "반영"}
          </Button>
        )}
      </section>
    </CardContent></Card>
  );
}
