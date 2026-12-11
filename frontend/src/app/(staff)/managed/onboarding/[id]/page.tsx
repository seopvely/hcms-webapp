"use client";
// 온보딩 체크리스트(14단계). auto 단계 상태는 서버가 계약·담당자·사이트 준비·WealthReach 연결에서 계산해 준다.
// manual 단계만 [완료]·[건너뛰기]·[되돌리기], pending 단계는 "준비 중"(아직 연동 전)으로만 보인다.
// 13단계(안내 메일)에는 [통합 안내 메일] — 서버 설정이 꺼져 있으면 비활성 "준비 중"(JOB-2026-10-26-003).
import { useEffect, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Ban, Check, ExternalLink, Link2, Loader2, Mail, Pencil, Rocket, SkipForward, Undo2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { AppAlertDialog } from "@/components/common/app-alert-dialog";
import { useToast } from "@/components/common/app-toast";
import { DetailSkeleton } from "@/components/common/loading-skeleton";
import { PageTransition } from "@/components/layout/page-transition";
import { fmtDateTime } from "@/components/managed/field";
import { LoadFailed } from "@/components/managed/load-failed";
import { NoteConfirmDialog, OnboardingSiteFields, OnboardingStatusBadge, ProgressBar, StepStatusBadge } from "@/components/managed/onboarding-ui";
import { WelcomeMailDialog } from "@/components/managed/onboarding-welcome";
import { useNavigationStore } from "@/store/navigation-store";
import { useStaffGet } from "@/lib/staff-ops";
import { useStaffMe } from "@/lib/staff-hooks";
import { RE_RUN_ID, unwrap } from "@/lib/staff-site-runs";
import {
  DB_TYPE_LABEL, HOSTING_LABEL, ONBOARDING_QUERY_ROOT, RE_ONBOARDING_ID, STEP_LINK_LABEL, WELCOME_STEP_KEY,
  cancelOnboarding, formFromDetail, linkSiteRun, onboardingDetailKey, onboardingDetailPath, onboardingError, siteRunReplaceable, stepAction,
  stepLinkHref, toOnboardingBody, updateOnboarding, validateOnboardingForm,
  type OnboardingDetail, type OnboardingForm, type OnboardingFormErrors, type OnboardingStep,
} from "@/lib/staff-onboarding";

export default function OnboardingDetailPage() {
  const { id } = useParams<{ id: string }>();
  const setPageTitle = useNavigationStore((s) => s.setPageTitle);
  const valid = RE_ONBOARDING_ID.test(id);
  const { data: raw, isLoading, error } = useStaffGet<unknown>(onboardingDetailKey(id), valid ? onboardingDetailPath(id) : null);
  const ob = unwrap<OnboardingDetail | undefined>(raw);
  useEffect(() => { setPageTitle(ob?.site_name ? `온보딩 · ${ob.site_name}` : "온보딩"); }, [setPageTitle, ob?.site_name]);
  if (!valid) return <LoadFailed error={{ response: { status: 404 } }} />;
  if (error && !ob) return <LoadFailed error={error} />;
  if (isLoading || !ob || String(ob.id) !== id) return <DetailSkeleton />;
  return <OnboardingView key={id} ob={ob} />;
}

const STEP_DONE_LIKE = new Set(["done", "skipped"]);

function OnboardingView({ ob }: { ob: OnboardingDetail }) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const { data: me } = useStaffMe();
  const canWrite = !!me?.is_admin && !!me?.write_areas.includes("onboarding");
  const cancelled = ob.status === "cancelled";
  const editable = canWrite && !cancelled;
  const [busy, setBusy] = useState(false);
  const [stepDlg, setStepDlg] = useState<{ step: OnboardingStep; action: "done" | "skip" } | null>(null);
  const [reopenStep, setReopenStep] = useState<OnboardingStep | null>(null);
  const [cancelOpen, setCancelOpen] = useState(false);
  const [editOpen, setEditOpen] = useState(false);
  const [linkOpen, setLinkOpen] = useState(false);
  const [welcomeOpen, setWelcomeOpen] = useState(false);
  const welcomeEnabled = !!ob.welcome_mail_enabled;

  // 응답이 새 상세면 캐시에 바로 넣고, 목록도 다시 읽게 한다
  const applied = (d: OnboardingDetail | undefined) => {
    if (d && typeof d === "object" && "steps" in d) queryClient.setQueryData(["staff", ...onboardingDetailKey(ob.id), {}], d);
    queryClient.invalidateQueries({ queryKey: ONBOARDING_QUERY_ROOT });
  };
  const run = async (fn: () => Promise<OnboardingDetail>, ok: string, fail: string): Promise<boolean> => {
    setBusy(true);
    try {
      applied(await fn());
      toast("success", ok);
      return true;
    } catch (err) {
      toast("error", onboardingError(err, fail).message);
      return false;
    } finally {
      setBusy(false);
    }
  };

  const steps = [...(ob.steps ?? [])].sort((a, b) => a.no - b.no);

  return (
    <PageTransition>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="ghost" size="sm" className="rounded-xl" asChild><Link href="/managed/onboarding"><ArrowLeft className="mr-1 h-4 w-4" /> 목록</Link></Button>
          <h2 className="text-lg font-semibold">{ob.site_name || "(사이트명 미입력)"}</h2>
          <OnboardingStatusBadge status={ob.status} />
          <ProgressBar progress={ob.progress} />
          <span className="text-xs text-muted-foreground">#{ob.id} · 갱신 {fmtDateTime(ob.updated_at)}</span>
          <div className="ml-auto flex gap-2">
            {editable && (
              <Button size="sm" variant="outline" className="rounded-xl" disabled={busy} onClick={() => setEditOpen(true)}><Pencil className="mr-1 h-4 w-4" /> 사이트 정보</Button>
            )}
            {editable && (
              <Button size="sm" variant="outline" className="rounded-xl text-red-600" disabled={busy} onClick={() => setCancelOpen(true)}><Ban className="mr-1 h-4 w-4" /> 취소</Button>
            )}
          </div>
        </div>
        {me && !canWrite && (
          <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            조회만 할 수 있습니다. 변경은 관리자이면서 쓰기 영역(onboarding)이 켜진 경우에만 됩니다.
          </p>
        )}

        <div className="grid gap-4 lg:grid-cols-[300px_minmax(0,1fr)]">
          <Card className="h-fit rounded-2xl"><CardContent className="space-y-3 p-4">
            <h3 className="text-sm font-semibold">기본 정보</h3>
            <dl className="grid grid-cols-[5.5rem_minmax(0,1fr)] gap-x-3 gap-y-1.5 text-sm">
              <dt className="text-muted-foreground">업체</dt>
              <dd className="break-all"><Link className="underline" href={stepLinkHref({ type: "company", id: ob.company_id })}>{ob.company_name ?? `#${ob.company_id}`}</Link></dd>
              <dt className="text-muted-foreground">계약</dt>
              <dd>{ob.contract_seq ? <Link className="underline" href={stepLinkHref({ type: "contract", id: ob.contract_seq })}>#{ob.contract_seq}</Link> : "-"}</dd>
              <dt className="text-muted-foreground">사이트</dt><dd className="break-all font-mono text-xs leading-5">{ob.site_name || "-"}</dd>
              <dt className="text-muted-foreground">호스팅</dt><dd>{ob.hosting ? HOSTING_LABEL[ob.hosting] : "-"}</dd>
              <dt className="text-muted-foreground">DB</dt><dd>{ob.db_type ? DB_TYPE_LABEL[ob.db_type] : "-"}</dd>
              {ob.ext_db && <><dt className="text-muted-foreground">외부 DB</dt><dd className="break-all font-mono text-xs leading-5">{ob.ext_db.host}:{ob.ext_db.port}/{ob.ext_db.name} ({ob.ext_db.user})</dd></>}
              <dt className="text-muted-foreground">사이트 준비</dt>
              <dd className="break-all">{ob.provision_run_id ? <Link className="font-mono text-xs underline" href={stepLinkHref({ type: "site_run", id: ob.provision_run_id })}>{ob.provision_run_id.slice(0, 8)}…</Link> : "-"}</dd>
              {/* 사이트 제거(JOB-2026-10-26-012)는 사이트 준비 화면에서 — 제거가 끝나면 이 온보딩은 '사이트 제거' 사유로 취소된다 */}
              {ob.provision_run_id && !cancelled && (
                <><dt className="text-muted-foreground">제거</dt>
                <dd><Link className="text-xs underline" href={stepLinkHref({ type: "site_run", id: ob.provision_run_id })}>사이트 준비 화면의 [사이트 제거]</Link></dd></>
              )}
              <dt className="text-muted-foreground">생성</dt><dd>{fmtDateTime(ob.created_at)}</dd>
            </dl>
            {ob.memo && <p className="whitespace-pre-wrap rounded-xl bg-muted/60 p-3 text-xs">{ob.memo}</p>}
          </CardContent></Card>

          <Card className="rounded-2xl"><CardContent className="p-0">
            <ol className="divide-y">
              {steps.map((s) => {
                const manual = s.kind === "manual" || !!s.manual_ok;
                const doneLike = STEP_DONE_LIKE.has(s.status);
                // run 이 없거나, 연결된 run 이 오류·취소·dry-run 으로 끝났으면 새로 시작하거나 다른 작업으로 바꿔 연결한다
                const siteRunStart = siteRunReplaceable(s, ob.provision_run_id);
                return (
                  <li key={s.no} className="flex flex-wrap items-start gap-x-3 gap-y-2 px-4 py-3">
                    <span className="w-6 pt-0.5 text-right text-xs tabular-nums text-muted-foreground">{s.no}</span>
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className={`text-sm font-medium ${s.status === "pending" || s.status === "not_applicable" ? "text-muted-foreground" : ""}`}>{s.label}</span>
                        <StepStatusBadge status={s.status} />
                        {s.kind === "auto" && <Badge variant="outline" className="text-[10px] text-muted-foreground">자동</Badge>}
                        {s.link && (
                          <Link className="inline-flex items-center gap-0.5 text-xs underline" href={stepLinkHref(s.link)}>
                            {STEP_LINK_LABEL[s.link.type] ?? "열기"} <ExternalLink className="h-3 w-3" />
                          </Link>
                        )}
                      </div>
                      {s.hint && <p className="text-xs text-muted-foreground">{s.hint}</p>}
                      {s.note && <p className="whitespace-pre-wrap text-xs">메모: {s.note}</p>}
                      {(s.done_by_name || s.done_at) && <p className="text-[11px] text-muted-foreground">{s.done_by_name ?? "-"} · {fmtDateTime(s.done_at)}</p>}
                    </div>
                    <div className="flex flex-wrap gap-1">
                      {editable && manual && !doneLike && (
                        <>
                          <Button size="sm" className="h-8 rounded-xl" disabled={busy} onClick={() => setStepDlg({ step: s, action: "done" })}><Check className="mr-1 h-3.5 w-3.5" /> 완료</Button>
                          <Button size="sm" variant="outline" className="h-8 rounded-xl" disabled={busy} onClick={() => setStepDlg({ step: s, action: "skip" })}><SkipForward className="mr-1 h-3.5 w-3.5" /> 건너뛰기</Button>
                        </>
                      )}
                      {editable && manual && doneLike && (
                        <Button size="sm" variant="ghost" className="h-8 rounded-xl" disabled={busy} onClick={() => setReopenStep(s)}><Undo2 className="mr-1 h-3.5 w-3.5" /> 되돌리기</Button>
                      )}
                      {editable && s.key === WELCOME_STEP_KEY && (
                        <Button size="sm" variant="outline" className="h-8 rounded-xl" disabled={busy || !welcomeEnabled}
                          title={welcomeEnabled ? undefined : "준비 중(서버 설정 ONBOARDING_WELCOME_MAIL_ENABLED)"} onClick={() => setWelcomeOpen(true)}>
                          <Mail className="mr-1 h-3.5 w-3.5" /> {welcomeEnabled ? "통합 안내 메일" : "통합 안내 메일(준비 중)"}
                        </Button>
                      )}
                      {editable && siteRunStart && (
                        <>
                          <Button size="sm" className="h-8 rounded-xl" asChild>
                            <Link href={`/managed/site-runs/new?onboarding=${ob.id}`}><Rocket className="mr-1 h-3.5 w-3.5" /> 사이트 준비 시작</Link>
                          </Button>
                          <Button size="sm" variant="outline" className="h-8 rounded-xl" disabled={busy} onClick={() => setLinkOpen(true)}><Link2 className="mr-1 h-3.5 w-3.5" /> 기존 작업 연결</Button>
                        </>
                      )}
                    </div>
                  </li>
                );
              })}
            </ol>
            {!steps.length && <p className="p-4 text-sm text-muted-foreground">단계 정보가 없습니다.</p>}
          </CardContent></Card>
        </div>
      </div>

      <NoteConfirmDialog
        open={stepDlg !== null}
        title={stepDlg ? `${stepDlg.step.no}. ${stepDlg.step.label} — ${stepDlg.action === "done" ? "완료" : "건너뛰기"}` : ""}
        description={stepDlg?.action === "skip" ? "이 고객에게 필요 없는 단계로 표시합니다. 나중에 되돌릴 수 있습니다." : "완료로 표시합니다. 나중에 되돌릴 수 있습니다."}
        confirmText={stepDlg?.action === "skip" ? "건너뛰기" : "완료"}
        busy={busy}
        onClose={() => setStepDlg(null)}
        onConfirm={async (note) => {
          if (!stepDlg) return;
          const { step, action } = stepDlg;
          await run(() => stepAction(ob.id, step.no, action, note), action === "done" ? "완료로 표시했습니다." : "건너뛰었습니다.", "바꾸지 못했습니다.");
          setStepDlg(null);
        }}
      />

      <NoteConfirmDialog
        open={cancelOpen}
        title="온보딩 취소"
        description="이 온보딩을 취소합니다. 사이트 준비 작업·WealthReach 는 그대로 두고 연결만 풉니다(같은 사이트의 새 온보딩에 다시 연결할 수 있습니다)."
        noteLabel="사유(선택)"
        confirmText="취소하기"
        destructive
        busy={busy}
        onClose={() => setCancelOpen(false)}
        onConfirm={async (reason) => {
          await run(() => cancelOnboarding(ob.id, reason), "취소했습니다.", "취소하지 못했습니다.");
          setCancelOpen(false);
        }}
      />

      <AppAlertDialog
        open={reopenStep !== null}
        onOpenChange={(o) => { if (!o) setReopenStep(null); }}
        title="되돌리기"
        description={reopenStep ? `${reopenStep.no}. ${reopenStep.label} 을(를) 할 일로 되돌립니다.` : ""}
        confirmText="되돌리기"
        cancelText="닫기"
        onConfirm={() => { const s = reopenStep; setReopenStep(null); if (s) run(() => stepAction(ob.id, s.no, "reopen"), "되돌렸습니다.", "되돌리지 못했습니다."); }}
      />

      {editOpen && <EditDialog ob={ob} busy={busy} onClose={() => setEditOpen(false)}
        onSave={async (f) => {
          if (await run(() => updateOnboarding(ob.id, toOnboardingBody(f)), "저장했습니다.", "저장하지 못했습니다.")) setEditOpen(false);
        }} />}

      {welcomeOpen && <WelcomeMailDialog onboardingId={ob.id} onClose={() => setWelcomeOpen(false)}
        onSent={(d) => {
          applied(d);
          queryClient.invalidateQueries({ queryKey: ["staff", "onboarding", "welcome", String(ob.id)] });
          toast("success", `통합 안내 메일을 보냈습니다(${d.welcome_result?.to ?? "담당자"}).`);
          setWelcomeOpen(false);
        }} />}

      {linkOpen && <LinkRunDialog busy={busy} onClose={() => setLinkOpen(false)}
        onLink={async (runId) => {
          if (await run(() => linkSiteRun(ob.id, runId), "사이트 준비 작업을 연결했습니다.", "연결하지 못했습니다.")) setLinkOpen(false);
        }} />}
    </PageTransition>
  );
}

function EditDialog({ ob, busy, onClose, onSave }: { ob: OnboardingDetail; busy: boolean; onClose: () => void; onSave: (f: OnboardingForm) => void }) {
  const [f, setF] = useState<OnboardingForm>(() => formFromDetail(ob));
  const [errors, setErrors] = useState<OnboardingFormErrors>({});
  const save = () => {
    const e = validateOnboardingForm(f);
    setErrors(e ?? {});
    if (!e) onSave(f);
  };
  return (
    <Dialog open onOpenChange={(o) => { if (!o && !busy) onClose(); }}>
      <DialogContent className="max-h-[90vh] overflow-y-auto rounded-2xl sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>사이트 정보</DialogTitle>
          <DialogDescription>사이트 준비를 이미 시작했다면 여기 값을 바꿔도 그 작업에는 반영되지 않습니다.</DialogDescription>
        </DialogHeader>
        <OnboardingSiteFields f={f} onChange={setF} errors={errors} />
        <DialogFooter>
          <Button variant="outline" className="rounded-xl" disabled={busy} onClick={onClose}>닫기</Button>
          <Button className="rounded-xl" disabled={busy} onClick={save}>{busy && <Loader2 className="mr-1 h-4 w-4 animate-spin" />} 저장</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** 이미 만든 사이트 준비 작업(run id)을 이 온보딩에 연결 — 다른 온보딩에 연결된 작업은 서버가 거부한다 */
function LinkRunDialog({ busy, onClose, onLink }: { busy: boolean; onClose: () => void; onLink: (runId: string) => void }) {
  const [runId, setRunId] = useState("");
  const ok = RE_RUN_ID.test(runId);
  return (
    <Dialog open onOpenChange={(o) => { if (!o && !busy) onClose(); }}>
      <DialogContent className="rounded-2xl sm:max-w-md">
        <DialogHeader>
          <DialogTitle>기존 사이트 준비 연결</DialogTitle>
          <DialogDescription>사이트 준비 목록에 보이는 작업 ID(uuid)를 붙여 넣습니다.</DialogDescription>
        </DialogHeader>
        <Input className="rounded-xl font-mono text-xs" placeholder="xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx" autoCapitalize="off" spellCheck={false}
          value={runId} onChange={(e) => setRunId(e.target.value.trim().toLowerCase())} />
        {runId && !ok && <span className="text-xs text-destructive">uuid 형식이 아닙니다</span>}
        <DialogFooter>
          <Button variant="outline" className="rounded-xl" disabled={busy} onClick={onClose}>닫기</Button>
          <Button className="rounded-xl" disabled={busy || !ok} onClick={() => onLink(runId)}>{busy && <Loader2 className="mr-1 h-4 w-4 animate-spin" />} 연결</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
