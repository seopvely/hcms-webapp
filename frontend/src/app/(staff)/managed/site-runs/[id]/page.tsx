"use client";
// 사이트 준비 진행 화면(설계서 §7-6 4~5). 상태는 언제나 상세 API 로 복원하고,
// 실시간 갱신은 SSE(/stream, 직원 세션 쿠키라 EventSource withCredentials) — 연결이 안 되면 5초마다 상세를 다시 읽는다.
import { useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { AlertCircle, ArrowLeft, Ban, CheckCircle2, Circle, HelpCircle, Loader2, RotateCcw, Send, SkipBack } from "lucide-react";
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
import { SecretFields, StatusBadge } from "@/components/managed/site-run-ui";
import { SiteRunCreatesite } from "@/components/managed/site-run-createsite";
import { SiteRunCrawling } from "@/components/managed/site-run-crawling";
import { SiteRunRemoveCard, SiteRunRemoveResult } from "@/components/managed/site-run-remove";
import { SiteRunWealthreach } from "@/components/managed/site-run-wealthreach";
import { useNavigationStore } from "@/store/navigation-store";
import staffApi from "@/lib/staff-api";
import { useStaffGet } from "@/lib/staff-ops";
import { useStaffMe } from "@/lib/staff-hooks";
import {
  DEFAULT_STACK, EMPTY_SECRETS, MODE_LABEL, RESULT_LABELS, RE_RUN_ID, RULE_HINT, STACK_LABEL, TARGET_LABEL, answerMatchesRule, compactSecrets, fmtValue, stackOf,
  isActive, isSiteRunMode, needsSecrets, removeQueryKey, removeStatePath, runError, siteRunStreamUrl, stepLabels, unwrap,
  type RemoveState, type SiteRunDetail, type SiteRunEvent, type SiteRunSecrets,
} from "@/lib/staff-site-runs";

const EVENT_TYPES = ["step_start", "step_end", "output", "input_required", "done", "error"] as const;
type StepState = "done" | "current" | "waiting" | "error" | "todo";

/**
 * SSE 구독. active 일 때만 연다(서버는 끝난 run 의 스트림을 닫으므로 열어 두면 재접속이 반복된다).
 * 상세에서 이미 받은 마지막 seq 다음부터 받는다(?last_event_id) — 재개된 run 의 옛 error 이벤트를 다시 받아 닫히지 않게.
 * 재접속 때는 브라우저가 마지막 id(=seq)를 Last-Event-ID 헤더로 보내고 백엔드는 헤더를 우선한다.
 * 'error' 는 서버가 보낸 이벤트 이름이기도 하고 EventSource 의 연결 오류 이름이기도 하다 → data 가 있는 MessageEvent 만 run 오류로 본다.
 * 서버의 마지막 신호는 'end'({status}) — 받으면 닫고 상세를 다시 읽는다.
 */
function useRunStream(id: string, active: boolean, sinceSeq: number, onEvent: (type: string, data: Record<string, unknown>) => void) {
  const [connected, setConnected] = useState(false);
  const handler = useRef(onEvent);
  const since = useRef(sinceSeq);
  useEffect(() => { handler.current = onEvent; });
  useEffect(() => { since.current = sinceSeq; }, [sinceSeq]);
  useEffect(() => {
    if (!active || typeof window === "undefined" || typeof EventSource === "undefined") return;
    const start = since.current;
    const url = `${siteRunStreamUrl(id)}?last_event_id=${encodeURIComponent(String(start))}`;
    const es = new EventSource(url, { withCredentials: true });
    const stop = () => { es.close(); setConnected(false); };
    es.onopen = () => setConnected(true);
    EVENT_TYPES.forEach((t) =>
      es.addEventListener(t, (ev) => {
        // 연결 오류(Event, data 없음)는 run 오류가 아니다 — 브라우저가 알아서 다시 붙는다
        if (!(ev instanceof MessageEvent) || typeof ev.data !== "string" || !ev.data) {
          if (t === "error") setConnected(false);
          return;
        }
        let data: Record<string, unknown> = {};
        try { data = JSON.parse(ev.data); } catch { /* 형식이 다르면 상세 재조회만 */ }
        handler.current(t, data);
        const seq = Number(ev.lastEventId);
        if ((t === "done" || t === "error") && Number.isFinite(seq) && seq > start) stop();
      }),
    );
    es.addEventListener("end", () => { stop(); handler.current("end", {}); });
    return stop;
  }, [id, active]);
  return connected;
}

export default function SiteRunPage() {
  const { id } = useParams<{ id: string }>();
  const setPageTitle = useNavigationStore((s) => s.setPageTitle);
  const valid = RE_RUN_ID.test(id);
  const [connected, setConnected] = useState(false);
  const { data: raw, isLoading, error } = useStaffGet<unknown>(["site-runs", "detail", id], valid ? `/site-runs/${id}` : null, undefined, {
    refetchInterval: (d) => (isActive(unwrap<SiteRunDetail | undefined>(d)?.status) && !connected ? 5000 : false),
  });
  const run = unwrap<SiteRunDetail | undefined>(raw);
  useEffect(() => { setPageTitle(run?.site ? `사이트 준비 · ${run.site}` : "사이트 준비"); }, [setPageTitle, run?.site]);
  if (!valid) return <LoadFailed error={{ response: { status: 404 } }} />;
  // 폴링 중 일시 오류는 마지막 화면을 유지한다(처음 조회 실패만 오류 화면)
  if (error && !run) return <LoadFailed error={error} />;
  if (isLoading || !run || run.id !== id) return <DetailSkeleton />;
  return <RunView key={id} run={run} onConnected={setConnected} />;
}

function RunView({ run, onConnected }: { run: SiteRunDetail; onConnected: (c: boolean) => void }) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const { data: me } = useStaffMe();
  const canWrite = !!me?.is_admin && !!me?.write_areas.includes("onboarding");
  const labels = stepLabels(run);
  const events = useMemo(() => run.events ?? [], [run.events]);
  const [liveOutput, setLiveOutput] = useState<{ seq: number; tail: string } | null>(null);
  const refetchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["staff", "site-runs"] });
  };
  // 이벤트가 몰려도 상세 재조회는 0.5초에 한 번
  const refreshSoon = () => {
    if (refetchTimer.current) return;
    refetchTimer.current = setTimeout(() => { refetchTimer.current = null; refresh(); }, 500);
  };
  useEffect(() => () => { if (refetchTimer.current) clearTimeout(refetchTimer.current); }, []);

  const maxSeq = events.reduce((m, e) => (e.seq > m ? e.seq : m), -1);
  const connected = useRunStream(run.id, isActive(run.status), maxSeq, (type, data) => {
    if (type === "output") {
      const tail = typeof data.tail === "string" ? data.tail : null;
      if (tail !== null) setLiveOutput((o) => ({ seq: (o?.seq ?? 0) + 1, tail }));
      return;
    }
    refreshSoon();
  });
  useEffect(() => { onConnected(connected); }, [connected, onConnected]);

  // 상세가 새로 오면 그 출력이 최신이다(SSE 출력은 다음 상세 전까지만 덮어쓴다)
  useEffect(() => { setLiveOutput(null); }, [run.updated_at, run.pending_output]);
  const output = liveOutput?.tail ?? run.pending_output ?? "";
  const outRef = useRef<HTMLPreElement>(null);
  useEffect(() => { if (outRef.current) outRef.current.scrollTop = outRef.current.scrollHeight; }, [output]);

  const lastOf = (type: string): SiteRunEvent | undefined => [...events].reverse().find((e) => e.type === type);
  const lastStart = lastOf("step_start");
  const lastError = lastOf("error");
  const currentStep = run.status === "waiting" && run.pending_step != null ? run.pending_step
    : lastStart && lastStart.step > run.last_completed_step ? lastStart.step : run.last_completed_step + 1;
  const errorStep = run.status === "error" ? (lastError?.step ?? run.last_completed_step + 1) : null;
  const stepState = (i: number): StepState => {
    if (i <= run.last_completed_step) return "done";
    if (errorStep === i) return "error";
    if (i === currentStep && run.status === "waiting") return "waiting";
    if (i === currentStep && (run.status === "running" || run.status === "answered")) return "current";
    return "todo";
  };
  const errorMessage = run.error_message ?? (typeof lastError?.payload?.message === "string" ? (lastError.payload.message as string) : null);

  // ── 동작 ──
  const [confirm, setConfirm] = useState<null | "failed" | "start" | "cancel">(null);
  const [secretsFor, setSecretsFor] = useState<null | "failed" | "start">(null);
  const [secrets, setSecrets] = useState<SiteRunSecrets>(EMPTY_SECRETS);
  const [busy, setBusy] = useState(false);

  const resume = async (from: "failed" | "start", withSecrets?: SiteRunSecrets) => {
    setBusy(true);
    try {
      const body: Record<string, unknown> = { from };
      const s = withSecrets ? compactSecrets(withSecrets) : undefined;
      if (s) body.secrets = s;
      await staffApi.post(`/managed/site-runs/${run.id}/resume`, body);
      setSecrets(EMPTY_SECRETS);
      setSecretsFor(null);
      toast("success", from === "start" ? "처음부터 다시 시작합니다." : "실패한 단계부터 재개합니다.");
      refresh();
    } catch (err) {
      const e = runError(err, "재개하지 못했습니다.");
      if (e.code === "secrets_expired" && !withSecrets) setSecretsFor(from);
      else toast("error", e.message);
      if (withSecrets) setSecrets(EMPTY_SECRETS);
    } finally {
      setBusy(false);
    }
  };

  const cancel = async () => {
    setBusy(true);
    try {
      await staffApi.post(`/managed/site-runs/${run.id}/cancel`, {});
      toast("success", "취소했습니다. 진행 중이던 단계는 러너가 다음 기록 때 멈춥니다.");
      refresh();
    } catch (err) {
      toast("error", runError(err, "취소하지 못했습니다.").message);
    } finally {
      setBusy(false);
    }
  };

  // 사이트 제거(JOB-2026-10-26-012) — 완료된 create run 은 제거 상태를 읽어 '제거됨'이면 연결 카드를 숨긴다
  const removable = run.status === "done" && !run.preflight_only && run.mode === "create";
  const { data: removeRaw } = useStaffGet<unknown>(removeQueryKey(run.id), removable ? removeStatePath(run.id) : null);
  const removedRunId = removable ? unwrap<RemoveState | undefined>(removeRaw)?.removed_run_id ?? null : null;

  const extDb = run.params?.target === "external" && run.params?.db_type !== "none";
  const srcExt = (run.params?.source?.alias_or_ext ?? "").startsWith("ext:");
  const srcDb = !!run.params?.source?.db;
  const finished = run.status === "done" || run.status === "cancelled";
  const result = run.result ?? {};
  const resultRows = [
    ...RESULT_LABELS.filter(([k]) => k in result).map(([k, l]) => [l, result[k]] as const),
    ...Object.entries(result).filter(([k]) => !RESULT_LABELS.some(([rk]) => rk === k)).map(([k, v]) => [k, v] as const),
  ];

  return (
    <PageTransition>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="ghost" size="sm" className="rounded-xl" asChild><Link href="/managed/site-runs"><ArrowLeft className="mr-1 h-4 w-4" /> 목록</Link></Button>
          <h2 className="text-lg font-semibold">{run.site}</h2>
          <StatusBadge status={run.status} />
          {run.params?.dry_run && <Badge variant="outline" className="border-violet-300 text-violet-700">dry-run</Badge>}
          {removedRunId && <Badge variant="outline" className="border-zinc-400 text-zinc-600">제거됨</Badge>}
          {run.preflight_only && <Badge variant="outline">접속 테스트</Badge>}
          {stackOf(run.params) !== DEFAULT_STACK && <Badge variant="outline" className="border-orange-300 text-orange-700">{STACK_LABEL[stackOf(run.params)]}</Badge>}
          <span className="text-xs text-muted-foreground">
            {MODE_LABEL[run.mode]} · {TARGET_LABEL[run.target]}{run.params?.ext ? ` ${run.params.ext.ip}:${run.params.ext.port}` : ""} · 계정 {run.params?.user} · 갱신 {fmtDateTime(run.updated_at)}
          </span>
          {isActive(run.status) && <span className="text-xs text-muted-foreground">{connected ? "실시간 연결됨" : "5초마다 갱신"}</span>}
        </div>
        {run.mode === "pubkey" && run.params?.parent_run_id && (
          <p className="text-xs text-muted-foreground">
            createsite 배포용 SSH 공개키를 web2 의 {run.params.user} 계정에 넣는 작업입니다 — 사이트 작업{" "}
            <Link className="font-mono underline" href={`/managed/site-runs/${encodeURIComponent(run.params.parent_run_id)}`}>{run.params.parent_run_id.slice(0, 8)}</Link>
            {run.params.public_key_fingerprint && <> · 공개키 <span className="break-all font-mono">{run.params.public_key_fingerprint}</span></>}
          </p>
        )}

        {run.mode === "remove" && run.params?.from_run_id && (
          <p className="text-xs text-muted-foreground">
            사이트 제거 작업입니다 — 원래 생성 작업{" "}
            <Link className="font-mono underline" href={`/managed/site-runs/${encodeURIComponent(run.params.from_run_id)}`}>{run.params.from_run_id.slice(0, 8)}</Link>
            {" "}의 생성 기록에 있는 항목만 지웁니다. 첫 삭제 전에 대상 목록과 함께 확인 질문(delete / abort)이 나옵니다.
          </p>
        )}

        <div className="grid gap-4 lg:grid-cols-[280px_minmax(0,1fr)]">
          <Card className="h-fit rounded-2xl"><CardContent className="space-y-1 p-4">
            <h3 className="mb-2 text-sm font-semibold">단계</h3>
            <ol className="space-y-1">
              {labels.map((label, i) => {
                const st = stepState(i);
                return (
                  <li key={i} className={`flex items-center gap-2 rounded-lg px-2 py-1.5 text-sm ${st === "current" || st === "waiting" ? "bg-muted" : ""}`}>
                    {st === "done" ? <CheckCircle2 className="h-4 w-4 text-emerald-600" />
                      : st === "current" ? <Loader2 className="h-4 w-4 animate-spin text-blue-600" />
                        : st === "waiting" ? <HelpCircle className="h-4 w-4 text-amber-600" />
                          : st === "error" ? <AlertCircle className="h-4 w-4 text-red-600" />
                            : <Circle className="h-4 w-4 text-muted-foreground/50" />}
                    <span className="w-5 text-right text-xs tabular-nums text-muted-foreground">{i}</span>
                    <span className={st === "todo" ? "text-muted-foreground" : ""}>{label}</span>
                  </li>
                );
              })}
            </ol>
            {run.status === "queued" && <p className="pt-2 text-xs text-muted-foreground">작업 시작을 기다리는 중입니다(최대 약 10초).</p>}
          </CardContent></Card>

          <div className="min-w-0 space-y-4">
            {run.status === "waiting" && run.pending_question && (
              <QuestionCard key={`${run.pending_step}-${run.pending_question}`} run={run} canWrite={canWrite} onAnswered={refresh} />
            )}

            {run.status === "error" && (
              <Card className="rounded-2xl border-red-200"><CardContent className="space-y-3 p-4">
                <p className="flex items-center gap-1 text-sm font-semibold text-red-700"><AlertCircle className="h-4 w-4" /> {errorStep != null ? `${errorStep}단계(${labels[errorStep] ?? "-"})에서 실패` : "실패"}</p>
                <p className="text-sm">{run.error_code && <span className="mr-2 font-mono text-xs">{run.error_code}</span>}{errorMessage}</p>
                {run.error_code === "claude_login_required" && <p className="text-xs text-muted-foreground">맥미니에서 claude 로그인이 풀렸습니다. 로그인한 뒤 재개해 주세요.</p>}
                {run.mode === "remove" && !run.params?.dry_run ? (
                  // 실제 제거 run 은 재개하지 않는다 — 러너가 삭제 확인을 들고 있어 질문 없이 다시 지운다(서버도 409)
                  <p className="rounded-xl bg-muted/60 p-3 text-xs">
                    실제 제거 작업은 재개하지 않습니다. 원래 생성 작업{" "}
                    {run.params?.from_run_id && <Link className="font-mono underline" href={`/managed/site-runs/${encodeURIComponent(run.params.from_run_id)}`}>{run.params.from_run_id.slice(0, 8)}</Link>}
                    {" "}화면에서 [사이트 제거]를 새로 시작하세요(삭제 확인을 다시 받습니다).
                  </p>
                ) : canWrite && (
                  <div className="flex flex-wrap gap-2">
                    <Button className="rounded-xl" disabled={busy} onClick={() => setConfirm("failed")}><RotateCcw className="mr-1 h-4 w-4" /> 실패 단계부터 재개</Button>
                    <Button variant="outline" className="rounded-xl" disabled={busy} onClick={() => setConfirm("start")}><SkipBack className="mr-1 h-4 w-4" /> 처음부터</Button>
                  </div>
                )}
              </CardContent></Card>
            )}

            {run.status === "done" && run.mode === "remove" && <SiteRunRemoveResult run={run} canWrite={canWrite} />}

            {run.status === "done" && run.mode !== "remove" && (
              <Card className="rounded-2xl border-emerald-200"><CardContent className="space-y-3 p-4">
                <p className="flex items-center gap-1 text-sm font-semibold text-emerald-700"><CheckCircle2 className="h-4 w-4" /> {run.preflight_only ? "접속 테스트 통과" : run.mode === "pubkey" ? "SSH 키 설치 완료" : "사이트 준비 완료"}{run.params?.dry_run ? " (dry-run — 실제로 만들지 않음)" : ""}</p>
                {resultRows.length ? (
                  <dl className="grid grid-cols-[8rem_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
                    {resultRows.map(([l, v]) => (
                      <div key={l} className="contents"><dt className="text-muted-foreground">{l}</dt><dd className="break-all font-mono text-xs leading-5">{fmtValue(v)}</dd></div>
                    ))}
                  </dl>
                ) : <p className="text-sm text-muted-foreground">결과 값이 없습니다.</p>}
                {run.preflight_only
                  ? <p className="text-xs text-muted-foreground">이 지문으로 24시간 안에 같은 사이트·서버의 생성을 시작할 수 있습니다.</p>
                  : run.mode === "pubkey"
                    ? <p className="rounded-xl bg-muted/60 p-3 text-xs">다음: 사이트 작업 화면의 createsite 카드에서 ③ SSH 확인</p>
                    : stackOf(run.params) !== DEFAULT_STACK
                      ? <p className="rounded-xl bg-muted/60 p-3 text-xs">다음: 개발자가 사이트 계정에서 코드를 올리고 <span className="font-mono">sh ~/restart.sh</span>(빌드 포함)로 배포합니다. createsite 는 이 스택에 코드를 배포하지 않습니다 — 아래 createsite 카드에서 ① 등록 ② SSH 키 ③ SSH 확인까지 하면 createsite 터미널을 쓸 수 있습니다. WealthReach·TI 연결은 그대로 할 수 있습니다.</p>
                      : <p className="rounded-xl bg-muted/60 p-3 text-xs">다음: 아래 createsite 등록(사이트·SSH 키·고객 계정)과 WealthReach·TI 연결</p>}
              </CardContent></Card>
            )}

            {/* 사이트를 만든 run 만 연결 카드를 보인다(pubkey 설치 run 은 부모 run 화면에서) */}
            {run.status === "done" && !run.preflight_only && isSiteRunMode(run.mode) && !removedRunId && <SiteRunCreatesite run={run} canWrite={canWrite} />}
            {run.status === "done" && !run.preflight_only && isSiteRunMode(run.mode) && !removedRunId && <SiteRunWealthreach run={run} canWrite={canWrite} />}
            {run.status === "done" && !run.preflight_only && isSiteRunMode(run.mode) && !removedRunId && <SiteRunCrawling run={run} canWrite={canWrite} />}
            {removable && <SiteRunRemoveCard run={run} canWrite={canWrite} />}

            <Card className="rounded-2xl"><CardContent className="space-y-2 p-4">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold">출력(마지막 4000자)</h3>
                {canWrite && !finished && (
                  <Button size="sm" variant="outline" className="rounded-xl text-red-600" disabled={busy} onClick={() => setConfirm("cancel")}><Ban className="mr-1 h-4 w-4" /> 취소</Button>
                )}
              </div>
              <pre ref={outRef} className="max-h-[420px] min-h-32 overflow-auto whitespace-pre-wrap break-all rounded-xl bg-slate-950 p-3 font-mono text-[11px] leading-relaxed text-slate-100">
                {output || (isActive(run.status) ? "출력을 기다리는 중…" : "출력 없음")}
              </pre>
            </CardContent></Card>

            {events.length > 0 && (
              <details className="rounded-2xl border p-4 text-xs">
                <summary className="cursor-pointer text-sm font-semibold">기록({events.length})</summary>
                <ul className="mt-2 max-h-72 space-y-0.5 overflow-auto font-mono">
                  {events.filter((e) => e.type !== "output").map((e) => (
                    <li key={e.seq}><span className="text-muted-foreground">{fmtDateTime(e.created_at)} #{e.seq}</span> {e.type} step {e.step}{e.type === "error" && typeof e.payload?.code === "string" ? ` ${e.payload.code}` : ""}</li>
                  ))}
                </ul>
              </details>
            )}
          </div>
        </div>
      </div>

      <AppAlertDialog
        open={confirm !== null}
        onOpenChange={(o) => { if (!o) setConfirm(null); }}
        title={confirm === "cancel" ? "작업 취소" : confirm === "start" ? "처음부터 다시" : "실패 단계부터 재개"}
        description={confirm === "cancel" ? "진행 중인 단계가 끝나면 러너가 멈춥니다. 이미 만든 계정·설정은 되돌리지 않습니다."
          : confirm === "start" ? "0단계부터 다시 실행합니다. 이미 만든 항목은 하위 명령이 건너뛰거나(skipped) 다시 확인합니다."
            : `${errorStep ?? run.last_completed_step + 1}단계부터 다시 실행합니다.`}
        confirmText={confirm === "cancel" ? "취소하기" : "실행"}
        cancelText="닫기"
        variant={confirm === "cancel" ? "destructive" : "default"}
        onConfirm={() => { const c = confirm; setConfirm(null); if (c === "cancel") cancel(); else if (c) resume(c); }}
      />

      <Dialog open={secretsFor !== null} onOpenChange={(o) => { if (!o) { setSecretsFor(null); setSecrets(EMPTY_SECRETS); } }}>
        <DialogContent className="rounded-2xl sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>비밀번호 다시 입력</DialogTitle>
            <DialogDescription>보관 기간(2시간)이 지났거나 실패로 지워졌습니다. 재개하려면 다시 입력해 주세요.</DialogDescription>
          </DialogHeader>
          <form className="space-y-4" onSubmit={(e) => { e.preventDefault(); if (secretsFor) resume(secretsFor, secrets); }}>
            {run.params?.target === "external" && (
              <div className="space-y-1"><p className="text-xs font-medium">외부 서버 {run.params.ext?.user}@{run.params.ext?.ip}</p>
                <SecretFields kind="ext" secrets={secrets} onChange={setSecrets} withDb={extDb} withLogin={!run.params.ext?.alias} /></div>
            )}
            {run.params?.mode === "import" && (srcExt || srcDb) && (
              <div className="space-y-1"><p className="text-xs font-medium">원본 {run.params.source?.alias_or_ext}</p>
                <SecretFields kind="src" secrets={secrets} onChange={setSecrets} withDb={srcDb} /></div>
            )}
            {(!needsSecrets(run.params ?? run) || (run.params?.target !== "external" && !srcExt && !srcDb)) && (
              <p className="text-sm text-muted-foreground">이 작업에는 입력할 비밀번호가 없습니다. 서버가 비밀값을 요구하면 관리자에게 알려 주세요.</p>
            )}
            <DialogFooter>
              <Button type="button" variant="outline" className="rounded-xl" onClick={() => { setSecretsFor(null); setSecrets(EMPTY_SECRETS); }}>닫기</Button>
              <Button type="submit" className="rounded-xl" disabled={busy || !compactSecrets(secrets)}>재개</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </PageTransition>
  );
}

/** 질문 카드 — 선택지 라디오, 규칙이 있을 때만 자유입력. 한글 조합 중 Enter 는 무시한다. */
function QuestionCard({ run, canWrite, onAnswered }: { run: SiteRunDetail; canWrite: boolean; onAnswered: () => void }) {
  const { toast } = useToast();
  const options = run.pending_options ?? [];
  const rule = run.pending_answer_rule;
  const [choice, setChoice] = useState<string>(options.length === 1 ? options[0] : "");
  const [free, setFree] = useState("");
  const [sending, setSending] = useState(false);
  const useFree = choice === "__free__";
  const answer = useFree ? free.trim() : choice;
  const valid = !!answer && (useFree ? answerMatchesRule(rule, answer) : options.includes(answer));

  const submit = async () => {
    if (!valid || sending) return;
    setSending(true);
    try {
      await staffApi.post(`/managed/site-runs/${run.id}/continue`, { answer });
      toast("success", "답변을 보냈습니다. 러너가 이어서 진행합니다.");
      onAnswered();
    } catch (err) {
      toast("error", runError(err, "답변을 보내지 못했습니다.").message);
    } finally {
      setSending(false);
    }
  };

  return (
    <Card className="rounded-2xl border-amber-300"><CardContent className="space-y-3 p-4">
      <p className="flex items-center gap-1 text-sm font-semibold text-amber-800"><HelpCircle className="h-4 w-4" /> {run.pending_step != null ? `${run.pending_step}단계 질문` : "질문"}</p>
      <p className="whitespace-pre-wrap text-sm">{run.pending_question}</p>
      <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); submit(); }}>
        {options.map((o) => (
          <label key={o} className="flex cursor-pointer items-center gap-2 text-sm">
            <input type="radio" name="answer" checked={choice === o} disabled={!canWrite} onChange={() => setChoice(o)} />
            <span className="font-mono">{o}</span>
          </label>
        ))}
        {rule && (
          <div className="space-y-1">
            <label className="flex cursor-pointer items-center gap-2 text-sm">
              <input type="radio" name="answer" checked={useFree} disabled={!canWrite} onChange={() => setChoice("__free__")} /> 직접 입력
            </label>
            {useFree && (
              <>
                <Input
                  className="max-w-sm rounded-xl font-mono"
                  autoFocus
                  autoComplete="off"
                  value={free}
                  onChange={(e) => setFree(e.target.value)}
                  onKeyDown={(e) => {
                    // IME 조합 중 Enter 는 글자 확정용이다 — 제출하지 않는다
                    if (e.key === "Enter" && (e.nativeEvent.isComposing || e.keyCode === 229)) e.preventDefault();
                  }}
                />
                <p className={`text-xs ${free && !answerMatchesRule(rule, free.trim()) ? "text-destructive" : "text-muted-foreground"}`}>{RULE_HINT[rule]}</p>
              </>
            )}
          </div>
        )}
        {canWrite && (
          <Button type="submit" className="rounded-xl" disabled={!valid || sending}>
            {sending ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Send className="mr-1 h-4 w-4" />} 답변 보내기
          </Button>
        )}
      </form>
    </CardContent></Card>
  );
}
