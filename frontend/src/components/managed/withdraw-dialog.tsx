"use client";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { useToast } from "@/components/common/app-toast";
import { Field, apiErrorDetail, selectClass } from "@/components/managed/field";
import { useSalesMutation, useWithdrawInfo } from "@/lib/staff-sales";

/** 계약 철회: 계약서 기준(contracts) 또는 계약서 없이 전환된 견적 기준(estimates). */
export function WithdrawDialog({ target, seq, onClose }: { target: "contracts" | "estimates"; seq: number; onClose: () => void }) {
  const { toast } = useToast();
  const { data } = useWithdrawInfo(seq, true, target);
  const mutate = useSalesMutation();
  const [reason, setReason] = useState("");
  const [action, setAction] = useState("stop");
  const [password, setPassword] = useState("");
  const [agree, setAgree] = useState(false);
  const run = async () => {
    try {
      const res = await mutate.mutateAsync({ url: `/${target}/${seq}/withdraw`, body: { password, reason, project_action: action } });
      toast("success", `계약 철회: ${res.done.join(", ")}`);
      if (res.skipped?.length) toast("warning", `결제 완료 항목은 보존: ${res.skipped.join(", ")}`);
      onClose();
    } catch (err) {
      toast("error", apiErrorDetail(err, "철회에 실패했습니다."));
    }
  };
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="rounded-2xl sm:max-w-md">
        <DialogHeader><DialogTitle>계약 철회</DialogTitle></DialogHeader>
        {!data ? <p className="text-sm">불러오는 중…</p> : (
          <div className="space-y-3 text-sm">
            <p>프로젝트 #{data.project_id} {data.project_title}</p>
            <p className="text-muted-foreground">회수: 납부 {data.payment_count}건(결제완료 {data.paid_payment_count}건은 보존) · 충전 포인트 {data.point_count}건 {data.point_total}P · 연결 구독</p>
            {data.blockers && Object.keys(data.blockers).length > 0 && <p className="text-amber-700">연결 데이터: {Object.entries(data.blockers).map(([k, v]) => `${k} ${v}`).join(", ")} — 프로젝트는 중지만 가능</p>}
            <Field label="프로젝트 처리">
              <select className={selectClass} value={action} onChange={(e) => setAction(e.target.value)}>
                <option value="stop">중지 처리</option>
                <option value="delete" disabled={!data.can_delete_project}>삭제</option>
              </select>
            </Field>
            <Input className="rounded-xl" placeholder="철회 사유" value={reason} onChange={(e) => setReason(e.target.value)} />
            <Input type="password" autoComplete="current-password" className="rounded-xl" placeholder="본인 비밀번호" value={password} onChange={(e) => setPassword(e.target.value)} />
            <label className="flex items-center gap-2"><Checkbox checked={agree} onCheckedChange={(v) => setAgree(v === true)} /> 위 내용을 회수·정리합니다</label>
          </div>
        )}
        <DialogFooter><Button className="rounded-xl" variant="destructive" disabled={!agree || !password || mutate.isPending} onClick={run}>철회</Button></DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
