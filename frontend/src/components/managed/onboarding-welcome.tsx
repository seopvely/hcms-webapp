"use client";
// 온보딩 13단계 통합 안내 메일 다이얼로그(JOB-2026-10-26-003). hcms 고객 포털·WealthReach·TI 링크(또는 로그인 주소)를 메일 1통으로.
// 수신자(업체 담당자) 선택 → 서버 미리보기(외부 호출·발급 없음)로 서비스별 예정을 보여 주고, 제외 사유가 있는 서비스는 고를 수 없다.
// 확인 뒤 발송하면 서버가 다시 판정하고 그 순간 링크를 새로 발급한다 — WealthReach·TI 의 이전 링크는 바로 쓸 수 없게 된다.
// 링크는 이 화면·응답에 오지 않는다(메일 본문에만). 오류는 서버 한국어 문구(어느 단계에서 왜 멈췄는지)를 그대로 보여 준다.
import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2, Mail } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { AppAlertDialog } from "@/components/common/app-alert-dialog";
import { fmtDateTime } from "@/components/managed/field";
import { useStaffGet } from "@/lib/staff-ops";
import { runError, unwrap } from "@/lib/staff-site-runs";
import {
  ONBOARDING_QUERY_ROOT, sendWelcomeMail, welcomePreviewKey, welcomePreviewPath,
  type WelcomePreview, type WelcomeSendResult, type WelcomeServiceKey, type WelcomeServicePlan,
} from "@/lib/staff-onboarding";

const MODE_CLASS: Record<WelcomeServicePlan["mode"], string> = {
  link: "bg-blue-100 text-blue-700",
  login: "bg-emerald-100 text-emerald-700",
  excluded: "bg-zinc-100 text-zinc-500",
};

export function WelcomeMailDialog({ onboardingId, onClose, onSent }: {
  onboardingId: number;
  onClose: () => void;
  onSent: (d: WelcomeSendResult) => void;
}) {
  const queryClient = useQueryClient();
  const [managerSeq, setManagerSeq] = useState<number | null>(null);
  const { data: raw, isLoading, error, isFetching } = useStaffGet<unknown>(welcomePreviewKey(onboardingId, managerSeq), welcomePreviewPath(onboardingId, managerSeq));
  const pv = unwrap<WelcomePreview | undefined>(raw);
  const [picked, setPicked] = useState<Set<WelcomeServiceKey>>(new Set());
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failMsg, setFailMsg] = useState<string | null>(null);

  // 미리보기가 바뀌면(수신자 변경) 보낼 수 있는 서비스를 모두 고른 상태로 되돌린다
  const pvKey = pv ? `${pv.manager_seq}:${pv.services.map((s) => `${s.key}=${s.mode}`).join(",")}` : "";
  useEffect(() => {
    if (pv) setPicked(new Set(pv.services.filter((s) => s.mode !== "excluded").map((s) => s.key)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pvKey]);

  // 수신자를 바꾼 직후엔 keepPreviousData 로 앞 수신자의 미리보기가 남아 있다 — 새 미리보기가 올 때까지 보내지 않는다
  const stale = !!pv && managerSeq !== null && pv.manager_seq !== managerSeq;
  const selected = stale ? null : pv?.manager_seq ?? null;
  const shownSeq = managerSeq ?? pv?.manager_seq ?? null;  // select 표시값(고른 사람 그대로)
  const recipient = pv?.recipients.find((r) => r.manager_seq === selected) ?? null;
  const chosen = (pv?.services ?? []).filter((s) => picked.has(s.key) && s.mode !== "excluded");
  const reissues = chosen.filter((s) => s.mode === "link" && (s.key === "wealthreach" || s.key === "crawling")).map((s) => s.label);
  const canSend = !!pv && !stale && !isFetching && !!selected && !!recipient?.email_ok && chosen.length > 0 && !pv.cancelled && !busy;
  const loadErr = error && (!pv || stale) ? runError(error, "미리보기를 불러오지 못했습니다.").message : null;

  const toggle = (key: WelcomeServiceKey, on: boolean) => setPicked((p) => {
    const n = new Set(p);
    if (on) n.add(key); else n.delete(key);
    return n;
  });
  const submit = async () => {
    if (!canSend || !selected) return;
    setBusy(true);
    setFailMsg(null);
    try {
      onSent(await sendWelcomeMail(onboardingId, selected, chosen.map((s) => s.key)));
    } catch (err) {
      setFailMsg(runError(err, "안내 메일을 보내지 못했습니다. 다시 누르면 모든 링크를 새로 발급합니다.").message);
      // 실패해도 서버는 연결 행 상태(last_error·설정 여부 등)를 저장했다 — 미리보기·상세를 다시 읽는다
      queryClient.invalidateQueries({ queryKey: ONBOARDING_QUERY_ROOT });
    } finally {
      setBusy(false);
      queryClient.invalidateQueries({ queryKey: ["staff", "site-runs"] });  // 사이트 run 화면의 서비스별 상태
    }
  };

  return (
    <Dialog open onOpenChange={(o) => { if (!o && !busy) onClose(); }}>
      <DialogContent className="max-h-[90vh] overflow-y-auto rounded-2xl sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>통합 안내 메일</DialogTitle>
          <DialogDescription>사이트 주소와 서비스별 비밀번호 설정·초대 링크(이미 쓰는 서비스는 로그인 주소)를 메일 1통으로 보냅니다.</DialogDescription>
        </DialogHeader>

        {isLoading && !pv && <p className="flex items-center gap-1 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" /> 불러오는 중</p>}
        {loadErr && <p className="text-sm text-destructive">{loadErr}</p>}

        {pv && (
          <div className="space-y-4">
            <dl className="grid grid-cols-[5.5rem_minmax(0,1fr)] gap-x-3 gap-y-1 text-sm">
              <dt className="text-muted-foreground">사이트</dt><dd className="break-all font-mono text-xs leading-5">{pv.site_url ?? "-"}</dd>
              {pv.last_sent && <><dt className="text-muted-foreground">지난 발송</dt><dd className="text-xs leading-5">{fmtDateTime(pv.last_sent.done_at)} · {pv.last_sent.note}</dd></>}
            </dl>

            <label className="block space-y-1 text-sm">
              <span className="text-muted-foreground">받는 사람(업체 담당자)</span>
              <select className="h-9 w-full rounded-xl border bg-background px-3 text-sm" disabled={busy || !pv.recipients.length}
                value={shownSeq ?? ""} onChange={(e) => setManagerSeq(Number(e.target.value) || null)}>
                {!pv.recipients.length && <option value="">이메일이 있는 담당자가 없습니다</option>}
                {pv.recipients.map((r) => (
                  <option key={r.manager_seq} value={r.manager_seq}>
                    {r.name ?? r.login_id ?? `#${r.manager_seq}`} · {r.email}{r.email_ok ? "" : " (형식 오류)"}
                  </option>
                ))}
              </select>
            </label>

            <ul className="space-y-2">
              {stale && !loadErr && <p className="text-xs text-muted-foreground">고른 담당자 기준으로 다시 확인하는 중…</p>}
            {!stale && pv.services.map((s) => {
                const off = s.mode === "excluded";
                return (
                  <li key={s.key} className={`flex items-start gap-3 rounded-xl border p-3 ${off ? "opacity-70" : ""}`}>
                    <Checkbox className="mt-0.5" checked={!off && picked.has(s.key)} disabled={off || busy}
                      onCheckedChange={(v) => toggle(s.key, v === true)} aria-label={s.label} />
                    <div className="min-w-0 flex-1 space-y-0.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-medium">{s.label}</span>
                        <Badge variant="outline" className={`border-0 text-[11px] ${MODE_CLASS[s.mode]}`}>{off ? "제외" : s.mode_label}</Badge>
                      </div>
                      {s.reason && <p className="text-xs text-muted-foreground">{s.reason}</p>}
                    </div>
                  </li>
                );
              })}
            </ul>
            {isFetching && !stale && <p className="text-xs text-muted-foreground">다시 확인하는 중…</p>}
            {pv.cancelled && <p className="text-xs text-destructive">취소된 온보딩이라 보낼 수 없습니다.</p>}

            <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800">
              보내는 순간 고른 서비스의 링크를 모두 새로 발급합니다. 보내는 순간 WealthReach·TI 의 이전 링크는 바로 쓸 수 없게 됩니다
              (이전에 보낸 링크는 쓸 수 없게 될 수 있음). 중간에 실패하면 메일은 보내지 않고, 다시 누르면 모든 링크를 새로 발급합니다.
            </p>
            {failMsg && <p className="rounded-xl border border-red-200 bg-red-50 p-3 text-xs text-red-700">{failMsg}</p>}
          </div>
        )}

        <DialogFooter>
          <Button variant="outline" className="rounded-xl" disabled={busy} onClick={onClose}>닫기</Button>
          <Button className="rounded-xl" disabled={!canSend} onClick={() => setConfirmOpen(true)}>
            {busy ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Mail className="mr-1 h-4 w-4" />} 보내기
          </Button>
        </DialogFooter>
      </DialogContent>

      <AppAlertDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title="통합 안내 메일 보내기"
        description={`${recipient?.email ?? "담당자"} 에게 ${chosen.map((s) => s.label).join(", ")} 안내를 보냅니다.`
          + (reissues.length ? ` 보내는 순간 ${reissues.join("·")} 의 이전 링크는 바로 쓸 수 없게 됩니다.` : "")}
        confirmText="보내기"
        cancelText="닫기"
        onConfirm={() => { setConfirmOpen(false); submit(); }}
      />
    </Dialog>
  );
}
