"use client";
// 사이트 제거(JOB-2026-10-26-012). 완료된 create run 화면의 [사이트 제거] 카드와 remove run 의 결과 카드.
// 시작하면 새 remove run 이 생기고 그 화면으로 이동한다 — 진행·삭제 확인 질문(delete/abort)·결과는 기존 run 화면을 그대로 쓴다.
// 먼저 '확인만'(dry-run)으로 지울 목록을 보고, 확인 run 결과 화면의 [실제로 제거]로 다시 시작한다.
// 관리자만(canWrite = is_admin + onboarding 쓰기 영역, 부모 페이지에서 계산). 본인 비밀번호는 다이얼로그 상태로만 들고
// 제출 뒤 지운다(React Query 캐시·localStorage·console 금지).
import { useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { AlertTriangle, CheckCircle2, Loader2, Trash2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useToast } from "@/components/common/app-toast";
import { Field, fmtDateTime } from "@/components/managed/field";
import { useStaffGet } from "@/lib/staff-ops";
import {
  REMOVED_LABELS, REMOVE_REASON_MAX, REMOVE_REASON_MIN, fmtValue, removeError, removeQueryKey, removeStatePath, siteRunRemove,
  unwrap, type RemoveForm, type RemoveResult, type RemoveState, type SiteRunDetail,
} from "@/lib/staff-site-runs";

const runHref = (id: string) => `/managed/site-runs/${encodeURIComponent(id)}`;
const short = (id: string) => id.slice(0, 8);

/** 제거 확인 — 사유 + 사이트 이름 직접 입력 + 본인 비밀번호 + '먼저 확인만'. 비밀번호는 닫을 때 지운다 */
function RemoveDialog({ open, site, initialDryRun, forcedDryRun, onOpenChange, onDone }: {
  open: boolean; site: string; initialDryRun: boolean; forcedDryRun: boolean;
  onOpenChange: (open: boolean) => void;
  onDone: (f: RemoveForm) => Promise<boolean>;
}) {
  const [reason, setReason] = useState("");
  const [confirmSite, setConfirmSite] = useState("");
  const [password, setPassword] = useState("");
  const [dryRun, setDryRun] = useState(initialDryRun);
  const [pending, setPending] = useState(false);
  const close = (next: boolean) => {
    if (!next) { setReason(""); setConfirmSite(""); setPassword(""); setDryRun(initialDryRun); }
    onOpenChange(next);
  };
  const r = reason.replace(/\s+/g, " ").trim(); // 서버와 같이 줄바꿈·연속 공백은 한 칸
  const reasonOk = r.length >= REMOVE_REASON_MIN && r.length <= REMOVE_REASON_MAX && !/[<>]/.test(r);
  const siteOk = confirmSite.trim().toLowerCase() === site.toLowerCase();
  const ready = reasonOk && siteOk && !!password && !pending;
  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="rounded-2xl sm:max-w-md">
        <DialogHeader>
          <DialogTitle>사이트 제거{dryRun ? " — 확인만" : ""}</DialogTitle>
          <DialogDescription>
            이 생성 작업이 만든 서버 항목(nginx·인증서·DNS·서비스·방화벽·DB·계정)을 백업한 뒤 지웁니다. 지울 대상은 생성 기록에 있는 것만입니다.
          </DialogDescription>
        </DialogHeader>
        <form className="space-y-3" onSubmit={async (e) => {
          e.preventDefault();
          if (!ready) return;
          setPending(true);
          try {
            if (await onDone({ reason: r, confirm_site: confirmSite, password, dry_run: dryRun })) close(false);
            else setPassword("");
          } finally {
            setPending(false);
          }
        }}>
          <ul className="list-disc space-y-0.5 pl-5 text-xs text-muted-foreground">
            <li>&lsquo;먼저 확인만&rsquo;은 서버를 바꾸지 않고 지울 목록만 보여 줍니다. 결과를 보고 [실제로 제거]를 누르세요.</li>
            <li>실제 제거 중 첫 삭제 전에 대상 목록과 함께 확인 질문(delete / abort)이 한 번 더 나옵니다.</li>
            <li>끝나면 hcms 의 WealthReach·TI·createsite 연결은 &lsquo;해제&rsquo;, 온보딩은 &lsquo;취소&rsquo;, 같은 이름의 도메인은 &lsquo;비활성&rsquo;이 됩니다. createsite 사이트는 createsite 에서 &lsquo;비활성&rsquo;(배포·SSH·트래커 키 정리, 멤버 해제 — 콘텐츠는 보관)되고, WealthReach·TI 데이터는 그대로입니다.</li>
          </ul>
          <label className="flex cursor-pointer items-center gap-2 text-sm">
            <input type="checkbox" checked={dryRun} disabled={forcedDryRun} onChange={(e) => setDryRun(e.target.checked)} />
            먼저 확인만(dry-run)
          </label>
          {forcedDryRun && <p className="text-xs text-amber-700">서버가 dry-run 모드(ONBOARDING_DRY_RUN)라 확인으로만 실행됩니다.</p>}
          <Field label={`사유 (${REMOVE_REASON_MIN}~${REMOVE_REASON_MAX}자, 비밀번호·키 등 비밀값은 쓰지 마세요)`}>
            <Textarea className="rounded-xl" rows={2} maxLength={REMOVE_REASON_MAX} value={reason}
              onChange={(e) => setReason(e.target.value)} placeholder="예: 시험 사이트 정리 / 고객 계약 종료" />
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
            <Button type="submit" variant={dryRun ? "default" : "destructive"} className="rounded-xl" disabled={!ready}>
              {pending ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Trash2 className="mr-1 h-4 w-4" />}
              {dryRun ? " 확인 시작" : " 실제로 제거"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** 상태 조회 + 다이얼로그 제출(성공하면 새 remove run 화면으로) */
function useRemove(run: SiteRunDetail) {
  const router = useRouter();
  const { toast } = useToast();
  const { data: raw, isLoading, error } = useStaffGet<unknown>(removeQueryKey(run.id), removeStatePath(run.id));
  const state = unwrap<RemoveState | undefined>(raw);
  const submit = async (f: RemoveForm): Promise<boolean> => {
    const from = state?.from_run_id;
    if (!from) return false;
    try {
      const res = await siteRunRemove(from, f);
      toast("success", res.dry_run ? "확인(dry-run)을 시작했습니다." : "사이트 제거를 시작했습니다.");
      router.push(runHref(res.run_id));
      return true;
    } catch (err) {
      toast("error", removeError(err, "제거를 시작하지 못했습니다.").message);
      return false;
    }
  };
  return { state, isLoading, error, submit };
}

/** create run(done) 화면 — [사이트 제거] 또는 '제거됨' */
export function SiteRunRemoveCard({ run, canWrite }: { run: SiteRunDetail; canWrite: boolean }) {
  const { state, isLoading, error, submit } = useRemove(run);
  const [open, setOpen] = useState(false);
  if (state?.removed_run_id) {
    return (
      <Card className="rounded-2xl border-zinc-300"><CardContent className="space-y-1 p-4">
        <p className="flex items-center gap-1.5 text-sm font-semibold"><Trash2 className="h-4 w-4" /> 제거됨</p>
        <p className="text-sm text-muted-foreground">
          {state.removed_at ? `${fmtDateTime(state.removed_at)} ` : ""}이 사이트는 제거됐습니다 — 결과·백업 위치는{" "}
          <Link className="font-mono underline" href={runHref(state.removed_run_id)}>{short(state.removed_run_id)}</Link> 에서 봅니다.
        </p>
      </CardContent></Card>
    );
  }
  const enabled = !!state?.enabled;
  const disabledText = !state ? null : !enabled ? "준비 중" : !state.eligible ? state.reason : state.active_run_id ? "제거 진행 중" : null;
  return (
    <Card className="rounded-2xl"><CardContent className="space-y-3 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">사이트 제거</h3>
        {isLoading && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />}
        {canWrite && (
          <Button type="button" size="sm" variant="outline" className="ml-auto h-7 rounded-lg px-2 text-xs text-red-600 hover:text-red-700"
            disabled={!state || !enabled || !state.eligible || !!state.active_run_id} onClick={() => setOpen(true)}>
            <Trash2 className="mr-1 h-3.5 w-3.5" /> 사이트 제거{state && !enabled ? " (준비 중)" : ""}
          </Button>
        )}
      </div>
      {error && !state && <p className="text-sm text-destructive">제거 상태를 불러오지 못했습니다.</p>}
      {disabledText && <p className="rounded-xl bg-muted/60 p-3 text-xs">{disabledText}</p>}
      {!canWrite && <p className="text-xs text-muted-foreground">onboarding 쓰기 권한이 있는 관리자만 제거할 수 있습니다.</p>}
      <p className="text-xs text-muted-foreground">서버 항목을 백업 후 지우고 hcms 의 연결·온보딩·도메인 기록을 정리합니다. 먼저 확인(dry-run)부터 하세요.</p>
      {state?.active_run_id && (
        <p className="text-xs">진행 중인 제거 작업: <Link className="font-mono underline" href={runHref(state.active_run_id)}>{short(state.active_run_id)}</Link></p>
      )}
      {state?.checked_run_id && (
        <p className="text-xs">최근 확인(dry-run) 결과: <Link className="font-mono underline" href={runHref(state.checked_run_id)}>{short(state.checked_run_id)}</Link></p>
      )}
      {canWrite && state && (
        <RemoveDialog open={open} site={run.site} initialDryRun forcedDryRun={state.forced_dry_run}
          onOpenChange={setOpen} onDone={submit} />
      )}
    </CardContent></Card>
  );
}

function ItemList({ items }: { items: unknown[] }) {
  if (!items.length) return <span className="text-muted-foreground">-</span>;
  return (
    <ul className="space-y-0.5">
      {items.map((x, i) => <li key={i} className="break-all font-mono text-xs leading-5">{typeof x === "string" ? x : fmtValue(x)}</li>)}
    </ul>
  );
}

const CS_WOULD: Record<string, string> = {
  deactivate: "비활성(콘텐츠 보관)", skip_disabled: "안 함 — createsite 연동 꺼짐(수동)", skip_no_site: "안 함 — createsite 미등록",
};

function csDone(cs: NonNullable<RemoveResult["hcms_cleanup"]>["createsite"]): string {
  if (!cs) return "없음(연결 없음)";
  if (cs.status === "deactivated") return cs.already ? "이미 비활성" : "비활성 완료";
  if (cs.status === "purged") return "이미 영구 삭제됨";
  if (cs.status === "error") return `실패(${cs.code ?? "?"})${cs.retryable ? " — 다시 시도 가능" : ""}`;
  return CS_WOULD[cs.status] ?? cs.status;
}

/** remove run(done) 결과 — 지운 것·백업 위치·수동으로 남은 일·hcms 정리, 확인 run 이면 [실제로 제거] */
export function SiteRunRemoveResult({ run, canWrite }: { run: SiteRunDetail; canWrite: boolean }) {
  const { state, submit } = useRemove(run);
  const [open, setOpen] = useState(false);
  const res = (run.result ?? {}) as RemoveResult;
  const dryRun = !!run.params?.dry_run;
  const removed = res.removed ?? {};
  const cleanup = res.hcms_cleanup;
  const from = run.params?.from_run_id;
  const canRealRemove = dryRun && canWrite && !!state?.enabled && !!state.eligible && !state.active_run_id && !state.forced_dry_run;
  return (
    <Card className="rounded-2xl border-emerald-200"><CardContent className="space-y-4 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <p className="flex items-center gap-1 text-sm font-semibold text-emerald-700">
          <CheckCircle2 className="h-4 w-4" /> {dryRun ? "확인 완료 (dry-run — 서버는 바꾸지 않음)" : "사이트 제거 완료"}
        </p>
        {from && <span className="text-xs text-muted-foreground">원래 생성 작업 <Link className="font-mono underline" href={runHref(from)}>{short(from)}</Link></span>}
        {dryRun && canWrite && (
          <Button type="button" size="sm" variant="destructive" className="ml-auto rounded-xl" disabled={!canRealRemove} onClick={() => setOpen(true)}>
            <Trash2 className="mr-1 h-4 w-4" /> 실제로 제거
          </Button>
        )}
      </div>
      {dryRun && state && !canRealRemove && canWrite && (
        <p className="rounded-xl bg-muted/60 p-3 text-xs">
          {!state.enabled ? "사이트 제거 기능 준비 중입니다." : state.forced_dry_run ? "서버가 dry-run 모드(ONBOARDING_DRY_RUN)라 실제 제거를 시작할 수 없습니다."
            : state.active_run_id ? "이 사이트에 진행 중인 작업이 있습니다." : state.reason ?? ""}
        </p>
      )}

      <section className="space-y-1">
        <h4 className="text-xs font-semibold">{dryRun ? "지울 대상(확인)" : "지운 것"}</h4>
        <dl className="grid grid-cols-[7rem_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
          {REMOVED_LABELS.map(([k, l]) => (
            <div key={k} className="contents"><dt className="text-muted-foreground">{l}</dt><dd><ItemList items={Array.isArray(removed[k]) ? removed[k] : []} /></dd></div>
          ))}
        </dl>
        {dryRun && <p className="text-xs text-muted-foreground">확인 단계는 하위 명령이 지울 것을 removed 에 담지 않을 수 있습니다 — 출력(아래)에서 대상 목록을 함께 보세요.</p>}
      </section>

      {!!res.backup_dirs?.length && (
        <section className="space-y-1">
          <h4 className="text-xs font-semibold">백업 위치(90일 보관)</h4>
          <ItemList items={res.backup_dirs} />
        </section>
      )}

      {cleanup && (
        <section className="space-y-1">
          <h4 className="text-xs font-semibold">hcms 기록 정리</h4>
          {cleanup.dry_run ? (
            <div className="space-y-0.5 text-xs">
              <p className="text-muted-foreground">{cleanup.note ?? "확인이라 hcms 기록은 바꾸지 않았습니다."} 실제로 지우면:</p>
              <p>연결 해제: {cleanup.would?.service_links?.length ? cleanup.would.service_links.map((l) => l.service).join(", ") : "없음"}</p>
              <p>온보딩 취소: {cleanup.would?.onboarding_id ? `#${cleanup.would.onboarding_id}` : "없음"}</p>
              <p>도메인 비활성: {cleanup.would?.domains?.length ? cleanup.would.domains.map((d) => `#${d.seq}`).join(", ") : "없음"}</p>
              <p>createsite 사이트 비활성: {CS_WOULD[cleanup.would?.createsite ?? ""] ?? "없음(연결 없음)"}</p>
            </div>
          ) : (
            <div className="space-y-0.5 text-xs">
              <p>연결 해제: {cleanup.service_links?.length ? cleanup.service_links.map((l) => l.service).join(", ") : "없음"}</p>
              <p>온보딩 취소: {cleanup.onboarding_cancelled ? `#${cleanup.onboarding_cancelled}` : "없음"}</p>
              <p>도메인 비활성: {cleanup.domains_inactivated?.length ? cleanup.domains_inactivated.map((s) => `#${s}`).join(", ") : "없음"}</p>
              <p>createsite 사이트: {csDone(cleanup.createsite)}</p>
              {!!cleanup.createsite?.left_for_incident_hub?.length && (
                <p className="text-muted-foreground">createsite 가 알려 준 서버 쪽 확인 항목: {cleanup.createsite.left_for_incident_hub.map((x) => x.kind + (x.count !== undefined ? `(${x.count})` : "")).join(", ")}</p>
              )}
              {cleanup.notes?.map((n, i) => <p key={i} className="text-muted-foreground">{n}</p>)}
            </div>
          )}
          {!!cleanup.errors?.length && (
            <div className="space-y-0.5 rounded-xl border border-red-200 bg-red-50 p-2 text-xs text-red-700">
              {cleanup.errors.map((e, i) => <p key={i} className="flex items-center gap-1"><AlertTriangle className="h-3.5 w-3.5" /> {e}</p>)}
            </div>
          )}
        </section>
      )}

      {!!res.manual_left?.length && (
        <section className="space-y-1">
          <h4 className="text-xs font-semibold">수동으로 남은 일</h4>
          <ul className="list-disc space-y-0.5 pl-5 text-xs">{res.manual_left.map((m, i) => <li key={i}>{m}</li>)}</ul>
        </section>
      )}
      {res.site_sync !== undefined && (
        <p className="text-xs text-muted-foreground">sites.yaml 동기화: <Badge variant="outline" className="font-mono">{fmtValue(res.site_sync)}</Badge></p>
      )}

      {dryRun && canWrite && state && (
        <RemoveDialog open={open} site={run.site} initialDryRun={false} forcedDryRun={state.forced_dry_run}
          onOpenChange={setOpen} onDone={submit} />
      )}
    </CardContent></Card>
  );
}
