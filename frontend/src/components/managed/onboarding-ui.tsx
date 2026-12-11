"use client";
// 온보딩 화면 공용 조각 — 상태 배지, 진행 막대, 사이트 정보 입력 묶음(생성·수정 공용), 메모 입력 확인 창.
import { useState } from "react";
import { Loader2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Field, selectClass } from "@/components/managed/field";
import {
  ONBOARDING_STATUS_CLASS, ONBOARDING_STATUS_LABEL, STEP_STATUS_CLASS, STEP_STATUS_LABEL, progressPct,
  type OnboardingForm, type OnboardingFormErrors, type OnboardingStatus, type StepStatus,
} from "@/lib/staff-onboarding";

export function OnboardingStatusBadge({ status }: { status: OnboardingStatus }) {
  return <Badge className={ONBOARDING_STATUS_CLASS[status] ?? "bg-muted"}>{ONBOARDING_STATUS_LABEL[status] ?? status}</Badge>;
}

export function StepStatusBadge({ status }: { status: StepStatus }) {
  return <Badge className={`min-w-16 justify-center ${STEP_STATUS_CLASS[status] ?? "bg-muted"}`}>{STEP_STATUS_LABEL[status] ?? status}</Badge>;
}

export function ProgressBar({ progress }: { progress: { done: number; total: number } | undefined }) {
  const pct = progressPct(progress);
  return (
    <div className="flex items-center gap-2">
      <div className="h-1.5 w-24 overflow-hidden rounded-full bg-muted">
        <div className={`h-full rounded-full ${pct >= 100 ? "bg-emerald-500" : "bg-blue-500"}`} style={{ width: `${pct}%` }} />
      </div>
      <span className="text-xs tabular-nums text-muted-foreground">{progress?.done ?? 0}/{progress?.total ?? 0}</span>
    </div>
  );
}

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

/** 사이트명·호스팅·DB 유형·외부 DB(외부 호스팅일 때)·메모. 비밀번호는 받지 않는다 */
export function OnboardingSiteFields({
  f, onChange, errors,
}: {
  f: OnboardingForm;
  onChange: (f: OnboardingForm) => void;
  errors: OnboardingFormErrors;
}) {
  const set = <K extends keyof OnboardingForm>(k: K, v: OnboardingForm[K]) => onChange({ ...f, [k]: v });
  const extDb = f.hosting === "E" && f.db_type !== "none";
  return (
    <div className="space-y-4">
      <div className="grid gap-4 sm:grid-cols-3">
        <Field label="사이트명">
          <Input className="rounded-xl font-mono" placeholder="예: abc.hankyeul.com" autoCapitalize="off" spellCheck={false}
            value={f.site_name} onChange={(e) => set("site_name", e.target.value.trim().toLowerCase())} />
          <Err msg={errors.site_name} />
        </Field>
        {/* 버튼 묶음은 Field(label) 대신 div — label 안 버튼은 캡션 클릭으로 첫 버튼이 눌린다 */}
        <div className="space-y-1 text-sm">
          <span className="text-muted-foreground">호스팅</span>
          <Choice value={f.hosting} onChange={(v) => set("hosting", v)} options={[["I", "내부 web2"], ["E", "외부 서버"]]} />
        </div>
        <Field label="DB 유형">
          <select className={selectClass} value={f.db_type} onChange={(e) => {
            const v = e.target.value as OnboardingForm["db_type"];
            // 외부 DB 포트 기본값을 엔진에 맞춘다(직접 바꾼 값은 둔다)
            onChange({ ...f, db_type: v, ext_db_port: f.ext_db_port === "5432" || f.ext_db_port === "3306" ? (v === "mysql" ? "3306" : "5432") : f.ext_db_port });
          }}>
            <option value="postgresql">PostgreSQL</option>
            <option value="mysql">MySQL</option>
            <option value="none">없음</option>
          </select>
        </Field>
      </div>
      {extDb && (
        <div className="space-y-1">
          <div className="grid gap-3 sm:grid-cols-4">
            <Field label="DB host"><Input className="rounded-xl font-mono" value={f.ext_db_host} onChange={(e) => set("ext_db_host", e.target.value.trim())} /><Err msg={errors.ext_db_host} /></Field>
            <Field label="DB port"><Input className="rounded-xl" inputMode="numeric" value={f.ext_db_port} onChange={(e) => set("ext_db_port", e.target.value.trim())} /><Err msg={errors.ext_db_port} /></Field>
            <Field label="DB 이름"><Input className="rounded-xl font-mono" value={f.ext_db_name} onChange={(e) => set("ext_db_name", e.target.value.trim())} /><Err msg={errors.ext_db_name} /></Field>
            <Field label="DB 계정"><Input className="rounded-xl font-mono" value={f.ext_db_user} onChange={(e) => set("ext_db_user", e.target.value.trim())} /><Err msg={errors.ext_db_user} /></Field>
          </div>
          <p className="text-xs text-muted-foreground">DB 비밀번호는 여기에 저장하지 않습니다. 사이트 준비를 시작할 때 입력합니다.</p>
        </div>
      )}
      <Field label="메모" className="block">
        <Textarea className="min-h-20 rounded-xl" value={f.memo} onChange={(e) => set("memo", e.target.value)} />
        <Err msg={errors.memo} />
      </Field>
    </div>
  );
}

/**
 * 메모(선택)를 받는 확인 창 — 단계 완료·건너뛰기, 온보딩 취소에 쓴다.
 * 닫히면 입력을 지운다(다음 단계에 남지 않게).
 */
export function NoteConfirmDialog({
  open, title, description, noteLabel = "메모(선택)", confirmText, destructive, busy, onClose, onConfirm,
}: {
  open: boolean;
  title: string;
  description: string;
  noteLabel?: string;
  confirmText: string;
  destructive?: boolean;
  busy: boolean;
  onClose: () => void;
  onConfirm: (note: string) => void;
}) {
  const [note, setNote] = useState("");
  const close = () => { if (!busy) { setNote(""); onClose(); } };
  return (
    <Dialog open={open} onOpenChange={(o) => { if (!o) close(); }}>
      <DialogContent className="rounded-2xl sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <Field label={noteLabel} className="block">
          <Textarea className="min-h-20 rounded-xl" maxLength={1000} value={note} onChange={(e) => setNote(e.target.value)} />
        </Field>
        <DialogFooter>
          <Button variant="outline" className="rounded-xl" disabled={busy} onClick={close}>닫기</Button>
          <Button className={`rounded-xl ${destructive ? "bg-red-500 text-white hover:bg-red-600" : ""}`} disabled={busy}
            onClick={() => { onConfirm(note); setNote(""); }}>
            {busy && <Loader2 className="mr-1 h-4 w-4 animate-spin" />} {confirmText}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
