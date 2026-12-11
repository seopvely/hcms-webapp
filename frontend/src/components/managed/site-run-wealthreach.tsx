"use client";
// 사이트 준비 완료 뒤 WealthReach 연결 카드(JOB-2026-10-24-020).
// ① 회사 만들기(단계 8) ② 추적 스크립트 발급(단계 9) ③ 고객 초대 메일(단계 13) ④ 수신 확인(단계 14).
// 상태는 언제나 GET /wealthreach 로 다시 읽는다(각 단계는 서버에서 멱등 — 다시 눌러도 같은 결과를 이어 받는다).
// 초대 링크(invite_url)는 서버가 메일로만 보내고 화면에는 오지 않는다.
// 초대 이메일은 이 컴포넌트 상태로만 들고 보낸 뒤 지운다(React Query 캐시·localStorage·console 금지).
// 연결 해제(JOB-2026-10-24-025): 관리자만(canWrite = is_admin + onboarding 쓰기 영역, 부모 페이지에서 계산) —
// 사유·사이트 이름·본인 비밀번호를 받아 hcms 기록만 분리한다. WealthReach 를 부르지 않으므로 연동이 꺼져 있어도 보인다.
import { useState } from "react";
import Link from "next/link";
import { useQueryClient } from "@tanstack/react-query";
import { Activity, Building2, CheckCircle2, Code2, Copy, Loader2, Mail, RefreshCw, Unlink } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useToast } from "@/components/common/app-toast";
import { Field, fmtDateTime, selectClass } from "@/components/managed/field";
import { useStaffGet } from "@/lib/staff-ops";
import {
  RE_EMAIL, WR_COMPANY_TYPE_LABEL, WR_INVITE_DONE_ERRORS, WR_DIAG_CLASS, WR_DIAG_LABEL, WR_LINK_STATUS_LABEL, WR_PLAN_MODE_LABEL,
  unwrap, wrCheckDiagnostics, wrCompanyFormError, wrCreateCompany, wrDefaultWorkspace, wrError, wrIssueTracker,
  wrQueryKey, wrSendInvite, wrStatePath, wrUnlink, WR_UNLINK_REASON_MAX, WR_UNLINK_REASON_MIN,
  type SiteRunDetail, type WrCompanyForm, type WrDiagStatus, type WrLink, type WrState,
} from "@/lib/staff-site-runs";

type Action = "company" | "tracker" | "invite" | "diagnostics" | "unlink";

/** 시간대가 붙은 ISO(예: ...Z)는 브라우저 시간으로 바꿔 보여 준다. 그 밖은 기존 표기 그대로 */
function fmtWhen(v: string | null | undefined): string {
  if (!v) return "-";
  if (/(Z|[+-]\d{2}:?\d{2})$/.test(v)) {
    const d = new Date(v);
    if (!Number.isNaN(d.getTime())) {
      const p = (n: number) => String(n).padStart(2, "0");
      return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    }
  }
  return fmtDateTime(v);
}

function StepTitle({ n, title, done, icon: Icon }: { n: string; title: string; done: boolean; icon: typeof Building2 }) {
  return (
    <p className="flex items-center gap-1.5 text-sm font-semibold">
      {done ? <CheckCircle2 className="h-4 w-4 text-emerald-600" /> : <Icon className="h-4 w-4 text-muted-foreground" />}
      <span>{n} {title}</span>
    </p>
  );
}

/** 연결 해제 확인 — 사유 + 사이트 이름 직접 입력 + 본인 비밀번호. 비밀번호는 닫을 때 지운다 */
function UnlinkDialog({ open, site, companyName, pending, onOpenChange, onConfirm }: {
  open: boolean; site: string; companyName?: string | null; pending: boolean;
  onOpenChange: (open: boolean) => void;
  onConfirm: (f: { reason: string; confirm_site: string; password: string }) => Promise<boolean>;
}) {
  const [reason, setReason] = useState("");
  const [confirmSite, setConfirmSite] = useState("");
  const [password, setPassword] = useState("");
  const close = (next: boolean) => {
    if (!next) { setReason(""); setConfirmSite(""); setPassword(""); }
    onOpenChange(next);
  };
  const r = reason.replace(/\s+/g, " ").trim(); // 서버와 같이 줄바꿈·연속 공백은 한 칸
  const reasonOk = r.length >= WR_UNLINK_REASON_MIN && r.length <= WR_UNLINK_REASON_MAX && !/[<>]/.test(r);
  const siteOk = confirmSite.trim().toLowerCase() === site.toLowerCase();
  const ready = reasonOk && siteOk && !!password && !pending;
  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="rounded-2xl sm:max-w-md">
        <DialogHeader>
          <DialogTitle>WealthReach 연결 해제</DialogTitle>
          <DialogDescription>
            hcms 의 연결 기록만 분리합니다. WealthReach 쪽 회사{companyName ? `(${companyName})` : ""}·추적 스크립트(트래커)·초대는
            지워지지 않습니다 — 필요하면 WealthReach 에서 직접 정리하세요.
          </DialogDescription>
        </DialogHeader>
        <form className="space-y-3" onSubmit={async (e) => {
          e.preventDefault();
          if (!ready) return;
          if (await onConfirm({ reason: r, confirm_site: confirmSite, password })) close(false);
          else setPassword("");
        }}>
          <ul className="list-disc space-y-0.5 pl-5 text-xs text-muted-foreground">
            <li>해제 뒤에는 이 화면·온보딩 체크리스트(8·9·14단계)에서 연결이 사라지고 다시 &lsquo;회사 만들기&rsquo;부터 할 수 있습니다.</li>
            <li>같은 run 으로 다시 만들면 WealthReach 는 앞 회사를 그대로 돌려주고 초대 이메일도 처음 주소로 고정됩니다. 다른 회사로 새로 만들려면 새 run 에서 진행하세요.</li>
            <li>사이트에 넣은 추적 스크립트는 그대로 남아 있습니다.</li>
          </ul>
          <Field label={`사유 (${WR_UNLINK_REASON_MIN}~${WR_UNLINK_REASON_MAX}자, 비밀번호·키 등 비밀값은 쓰지 마세요)`}>
            <Textarea className="rounded-xl" rows={2} maxLength={WR_UNLINK_REASON_MAX} value={reason}
              onChange={(e) => setReason(e.target.value)} placeholder="예: 다른 고객 회사로 잘못 연결함" />
          </Field>
          <Field label={`확인을 위해 사이트 이름 입력: ${site}`}>
            <Input className="rounded-xl font-mono" autoComplete="off" spellCheck={false} value={confirmSite}
              onChange={(e) => setConfirmSite(e.target.value)} placeholder={site} />
          </Field>
          <Field label="본인 비밀번호">
            <Input type="password" className="rounded-xl" autoComplete="current-password" value={password}
              onChange={(e) => setPassword(e.target.value)} placeholder="본인 비밀번호" />
          </Field>
          {confirmSite && !siteOk && <p className="text-xs text-destructive">사이트 이름이 다릅니다.</p>}
          <DialogFooter>
            <Button type="button" variant="outline" className="rounded-xl" onClick={() => close(false)}>취소</Button>
            <Button type="submit" variant="destructive" className="rounded-xl" disabled={!ready}>
              {pending ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Unlink className="mr-1 h-4 w-4" />} 연결 해제
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export function SiteRunWealthreach({ run, canWrite }: { run: SiteRunDetail; canWrite: boolean }) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const dryRun = !!run.params?.dry_run;
  const { data: raw, isLoading, error } = useStaffGet<unknown>(wrQueryKey(run.id), dryRun ? null : wrStatePath(run.id));
  const state = unwrap<WrState | undefined>(raw);
  const enabled = !!state?.enabled;
  const link: WrLink | null = state?.link ?? null;
  const otherRun = state?.other_run ?? null;
  const ids = link?.external_ids ?? {};
  const params = link?.params ?? {};
  // 앞 회사 만들기 결과가 불확실하거나 해제 뒤 같은 run 으로 재연결이면 서버가 그때 값만 받는다
  // — 폼 대신 그 값을 보여 주고 그대로 다시 보낸다
  const relink = !link ? state?.relink_company ?? null : null;
  const lockedSrc = relink ?? (!ids.company_id && params.pending_retry ? params : null);
  const replayLocked = !!relink || !!params.replay_locked;
  const lockedCompany: WrCompanyForm | null = lockedSrc?.company_name ? {
    company_name: lockedSrc.company_name,
    company_type: lockedSrc.company_type ?? "advertiser",
    workspace_name: lockedSrc.workspace_name ?? "",
    plan_mode: lockedSrc.plan_mode ?? "trial",
    plan_code: lockedSrc.plan_code ?? "",
  } : null;

  const [busy, setBusy] = useState<Action | null>(null);
  const [claimedNow, setClaimedNow] = useState(false);
  const [company, setCompany] = useState<WrCompanyForm>({
    company_name: "", company_type: "advertiser", workspace_name: wrDefaultWorkspace(run.site), plan_mode: "trial", plan_code: "",
  });
  const [email, setEmail] = useState("");
  const [unlinkOpen, setUnlinkOpen] = useState(false);

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["staff", ...wrQueryKey(run.id)] });

  /** 공통 실행 — 오류 객체는 요청 본문(이메일)을 들고 있으므로 wrError 결과만 쓴다 */
  const act = async (action: Action, fn: () => Promise<unknown>, ok: string, fail: string): Promise<boolean> => {
    if (busy) return false;
    setBusy(action);
    try {
      await fn();
      toast("success", ok);
      return true;
    } catch (err) {
      const e = wrError(err, fail);
      if (e.code && WR_INVITE_DONE_ERRORS.has(e.code)) setClaimedNow(true);
      toast("error", e.message);
      return false;
    } finally {
      setBusy(null);
      refresh();
    }
  };

  const companyForm = lockedCompany ?? company;
  const companyError = wrCompanyFormError(companyForm);
  const submitCompany = () => {
    if (companyError) return;
    const f = companyForm;
    act("company", () => wrCreateCompany(run.id, f), "WealthReach 회사를 만들었습니다.", "회사를 만들지 못했습니다.");
  };
  const emailOk = RE_EMAIL.test(email.trim());
  const submitInvite = async () => {
    if (!emailOk) return;
    const to = email;
    const sent = await act("invite", () => wrSendInvite(run.id, to), "초대 메일을 보냈습니다.", "초대 메일을 보내지 못했습니다.");
    if (sent) setEmail("");
  };

  const submitUnlink = (f: { reason: string; confirm_site: string; password: string }) =>
    act("unlink", () => wrUnlink(run.id, f), "WealthReach 연결을 해제했습니다(hcms 기록만).", "연결을 해제하지 못했습니다.");

  // ── 표시 상태 ──
  const hasCompany = !!ids.company_id;
  const hasTracker = !!ids.installation_id; // 서버는 installation 이 있으면 다시 부르지 않는다
  const inviteDone = claimedNow || (!!link?.last_error && WR_INVITE_DONE_ERRORS.has(link.last_error));
  const inviteDoneText = (link?.last_error ?? "") === "invite_not_reissuable"
    ? "초대가 이미 수락됐거나 취소됨 — 고객이 가입했는지 WealthReach 에서 확인하세요."
    : "고객이 이미 가입함 — 이후 초대는 고객 관리자가 WealthReach 에서 직접 합니다.";
  const sentAt = link?.invite_sent_at ?? ids.invite_sent_at ?? null;
  const expiresAt = link?.invite_expires_at ?? ids.invite_expires_at ?? null;
  const diag = link?.last_diagnostics ?? null;
  const diagStatus = diag?.status as WrDiagStatus | undefined;
  const locked = !enabled || !canWrite || !!otherRun;

  if (dryRun) {
    return (
      <Card className="rounded-2xl"><CardContent className="space-y-1 p-4">
        <h3 className="text-sm font-semibold">WealthReach 연결</h3>
        <p className="text-sm text-muted-foreground">dry-run 실행이라 연결할 수 없음 — 실제 서버에 만든 사이트가 없습니다.</p>
      </CardContent></Card>
    );
  }

  return (
    <Card className="rounded-2xl"><CardContent className="space-y-4 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">WealthReach 연결</h3>
        {link && <Badge variant="outline" className={link.status === "error" ? "border-red-300 text-red-700" : ""}>{WR_LINK_STATUS_LABEL[link.status] ?? link.status}</Badge>}
        {isLoading && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
        {/* 연동이 꺼져 있어도 해제는 된다(WealthReach 를 부르지 않음) — locked 대신 canWrite·otherRun 만 본다 */}
        {link && canWrite && !otherRun && (
          <Button type="button" size="sm" variant="outline" className="ml-auto h-7 rounded-lg px-2 text-xs text-red-600 hover:text-red-700"
            disabled={busy !== null} onClick={() => setUnlinkOpen(true)}>
            <Unlink className="mr-1 h-3.5 w-3.5" /> 연결 해제
          </Button>
        )}
      </div>
      {link && canWrite && !otherRun && (
        <UnlinkDialog open={unlinkOpen} site={run.site} companyName={params.company_name} pending={busy === "unlink"}
          onOpenChange={setUnlinkOpen} onConfirm={submitUnlink} />
      )}

      {error && !state && <p className="text-sm text-destructive">연결 상태를 불러오지 못했습니다.</p>}
      {state && !enabled && (
        <p className="rounded-xl bg-muted/60 p-3 text-xs">WealthReach 연동 준비 중 (wealthreach 쪽 API 배포 후 켜짐)</p>
      )}
      {state && enabled && !canWrite && (
        <p className="text-xs text-muted-foreground">조회만 가능합니다(onboarding 쓰기 권한이 있는 관리자만 실행).</p>
      )}
      {otherRun && (
        <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800">
          이 사이트는 다른 run 에서 이미 WealthReach 에 연결됐습니다
          (회사 {otherRun.company_name ?? "-"}, {WR_LINK_STATUS_LABEL[otherRun.status] ?? otherRun.status}) —{" "}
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

      {/* ① 회사 만들기 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="①" title="회사 만들기" done={hasCompany} icon={Building2} />
        {hasCompany ? (
          <dl className="grid grid-cols-[7rem_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-sm">
            <dt className="text-muted-foreground">회사명</dt><dd>{params.company_name ?? "-"}</dd>
            <dt className="text-muted-foreground">유형</dt><dd>{params.company_type ? WR_COMPANY_TYPE_LABEL[params.company_type] : "-"}</dd>
            <dt className="text-muted-foreground">워크스페이스</dt><dd>{params.workspace_name ?? "-"}</dd>
            <dt className="text-muted-foreground">요금제</dt>
            <dd>{params.plan_mode ? WR_PLAN_MODE_LABEL[params.plan_mode] : "-"}{params.plan_code ? ` · ${params.plan_code}` : ""}</dd>
            <dt className="text-muted-foreground">회사 ID</dt><dd className="break-all font-mono text-xs leading-5">{ids.company_id}</dd>
          </dl>
        ) : (
          <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); submitCompany(); }}>
            {lockedCompany && (
              <p className="rounded-xl bg-amber-50 p-2 text-xs text-amber-800">
                {replayLocked
                  ? "해제했던 연결을 같은 run 으로 다시 만듭니다 — WealthReach 가 앞 회사를 그대로 돌려주므로 앞 값으로만 보냅니다(다른 회사는 새 run 에서)."
                  : "앞 시도의 결과가 불확실합니다(WealthReach 에 이미 생겼을 수 있음) — 처음 입력한 값 그대로 다시 보냅니다."}
              </p>
            )}
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="회사명">
                <Input className="rounded-xl" autoComplete="off" disabled={locked || !!lockedCompany} value={companyForm.company_name}
                  onChange={(e) => setCompany({ ...company, company_name: e.target.value })} placeholder="예: 온보딩테스트(주)" />
              </Field>
              <Field label="유형">
                <select className={selectClass} disabled={locked || !!lockedCompany} value={companyForm.company_type}
                  onChange={(e) => setCompany({ ...company, company_type: e.target.value as WrCompanyForm["company_type"] })}>
                  <option value="advertiser">광고주</option>
                  <option value="agency">대행사</option>
                </select>
              </Field>
              <Field label="워크스페이스명">
                <Input className="rounded-xl" autoComplete="off" disabled={locked || !!lockedCompany} value={companyForm.workspace_name}
                  onChange={(e) => setCompany({ ...company, workspace_name: e.target.value })} />
              </Field>
              <Field label="요금제">
                <select className={selectClass} disabled={locked || !!lockedCompany} value={companyForm.plan_mode}
                  onChange={(e) => setCompany({ ...company, plan_mode: e.target.value as WrCompanyForm["plan_mode"] })}>
                  <option value="trial">체험</option>
                  <option value="contract">계약</option>
                </select>
              </Field>
              {companyForm.plan_mode === "contract" && (
                <Field label="요금제 코드(선택)">
                  <Input className="rounded-xl font-mono" autoComplete="off" disabled={locked || !!lockedCompany} value={companyForm.plan_code}
                    onChange={(e) => setCompany({ ...company, plan_code: e.target.value })} placeholder="비우면 서버 기본 요금제" />
                </Field>
              )}
            </div>
            {companyForm.company_name && companyError && <p className="text-xs text-destructive">{companyError}</p>}
            {canWrite && (
              <Button type="submit" className="rounded-xl" disabled={locked || !!companyError || busy !== null}>
                {busy === "company" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Building2 className="mr-1 h-4 w-4" />} {lockedCompany ? "같은 값으로 다시 보내기" : "회사 만들기"}
              </Button>
            )}
          </form>
        )}
      </section>

      {/* ② 추적 스크립트 발급 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="②" title="추적 스크립트 발급" done={hasTracker} icon={Code2} />
        {!hasCompany && <p className="text-xs text-muted-foreground">회사를 먼저 만드세요.</p>}
        {hasTracker && !ids.snippet_html && (
          <p className="rounded-xl bg-amber-50 p-2 text-xs text-amber-800">
            WealthReach 가 스니펫 HTML 을 주지 않았습니다 — WealthReach 화면의 설치 코드를 쓰세요
            {ids.tracker_script_url ? <> (스크립트 <span className="break-all font-mono">{ids.tracker_script_url}</span>)</> : null}.
            {ids.public_key && <> 공개키 <span className="font-mono">{ids.public_key}</span></>}
          </p>
        )}
        {hasTracker && !!ids.snippet_html && (
          <div className="space-y-2">
            <div className="relative">
              <pre className="overflow-auto whitespace-pre-wrap break-all rounded-xl bg-slate-950 p-3 pr-12 font-mono text-[11px] leading-relaxed text-slate-100">{ids.snippet_html}</pre>
              <Button type="button" size="sm" variant="secondary" className="absolute right-2 top-2 h-7 rounded-lg px-2" aria-label="스니펫 복사"
                onClick={() => navigator.clipboard?.writeText(ids.snippet_html ?? "").then(() => toast("success", "복사했습니다."), () => toast("error", "복사하지 못했습니다."))}>
                <Copy className="h-3.5 w-3.5" />
              </Button>
            </div>
            <ul className="list-disc space-y-0.5 pl-5 text-xs text-muted-foreground">
              <li>usersite 사이트는 createsite 연동 후 자동 삽입 예정 — 지금은 사이트의 <code className="font-mono">&lt;head&gt;</code> 안에 위 코드를 직접 넣어 주세요.</li>
              <li>넣은 뒤 사이트를 한 번 열고 ④ 수신 확인을 누르면 들어오는지 볼 수 있습니다.</li>
              {ids.public_key && <li>공개키 <span className="font-mono">{ids.public_key}</span> (비밀값 아님)</li>}
            </ul>
          </div>
        )}
        {hasCompany && !hasTracker && canWrite && (
          <Button type="button" className="rounded-xl" disabled={locked || busy !== null}
            onClick={() => act("tracker", () => wrIssueTracker(run.id), "추적 스크립트를 발급했습니다.", "추적 스크립트를 발급하지 못했습니다.")}>
            {busy === "tracker" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : ids.property_id ? <RefreshCw className="mr-1 h-4 w-4" /> : <Code2 className="mr-1 h-4 w-4" />}
            {ids.property_id ? "이어서 발급" : "발급"}
          </Button>
        )}
      </section>

      {/* ③ 고객 초대 메일 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="③" title="고객 초대 메일" done={!!sentAt} icon={Mail} />
        {!hasCompany && <p className="text-xs text-muted-foreground">회사를 먼저 만드세요.</p>}
        {sentAt && (
          <p className="text-sm">
            보냄 ({fmtWhen(sentAt)}){expiresAt ? ` · 링크 만료 ${fmtWhen(expiresAt)}` : ""}
            {link?.reissue_attempt ? <span className="ml-1 text-xs text-muted-foreground">재발급 {link.reissue_attempt}회</span> : null}
          </p>
        )}
        {inviteDone && <p className="rounded-xl bg-amber-50 p-2 text-xs text-amber-800">{inviteDoneText}</p>}
        {hasCompany && canWrite && !inviteDone && (
          <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); submitInvite(); }}>
            <div className="flex flex-wrap items-end gap-2">
              <Field label="고객 관리자 이메일" className="min-w-0 flex-1 sm:max-w-sm">
                <Input type="email" className="rounded-xl" autoComplete="off" spellCheck={false} disabled={locked}
                  value={email} onChange={(e) => setEmail(e.target.value)} placeholder="owner@example.co.kr" />
              </Field>
              <Button type="submit" className="rounded-xl" disabled={locked || !emailOk || busy !== null}>
                {busy === "invite" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Mail className="mr-1 h-4 w-4" />} {sentAt ? "다시 보내기" : "보내기"}
              </Button>
            </div>
            {email && !emailOk && <p className="text-xs text-destructive">이메일 형식이 올바르지 않습니다.</p>}
            <p className="text-xs text-muted-foreground">
              {sentAt ? "다시 보내면 새 링크를 발급해 보내고 이전 링크는 바로 무효가 됩니다. " : ""}
              메일에는 &lsquo;이 이메일로 WealthReach 에 로그인(계정 만들기)하고, 회원가입(조직 만들기)은 쓰지 말 것&rsquo;이 안내됩니다. 이메일은 저장하지 않습니다.
            </p>
          </form>
        )}
      </section>

      {/* ④ 수신 확인 */}
      <section className="space-y-2 rounded-xl border p-3">
        <StepTitle n="④" title="수신 확인" done={diagStatus === "receiving"} icon={Activity} />
        {!ids.installation_id && <p className="text-xs text-muted-foreground">추적 스크립트를 먼저 발급하세요.</p>}
        {diag && (
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <Badge className={(diagStatus && WR_DIAG_CLASS[diagStatus]) || "bg-muted"}>{(diagStatus && WR_DIAG_LABEL[diagStatus]) || diag.status}</Badge>
            <span className="text-xs text-muted-foreground">
              최근 24시간 {diag.accepted_24h ?? 0}건 · 처음 {fmtWhen(diag.first_seen_at)} · 마지막 {fmtWhen(diag.last_seen_at)} · 확인 {fmtWhen(diag.checked_at)}
            </span>
          </div>
        )}
        {ids.installation_id && canWrite && (
          <Button type="button" variant="outline" className="rounded-xl" disabled={locked || busy !== null}
            onClick={() => act("diagnostics", () => wrCheckDiagnostics(run.id), "수신 상태를 확인했습니다.", "수신 상태를 확인하지 못했습니다.")}>
            {busy === "diagnostics" ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Activity className="mr-1 h-4 w-4" />} 수신 확인
          </Button>
        )}
      </section>
    </CardContent></Card>
  );
}
