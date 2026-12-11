"use client";
// 사이트 준비 화면 공용 조각 — 상태 배지, 비밀번호 입력 묶음.
// 비밀번호는 부모 컴포넌트 상태로만 들고 있다가 제출 뒤 EMPTY_SECRETS 로 지운다(캐시·저장소·로그 금지).
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Field } from "@/components/managed/field";
import { STATUS_CLASS, STATUS_LABEL, type RunStatus, type SiteRunSecrets } from "@/lib/staff-site-runs";

export function StatusBadge({ status }: { status: RunStatus }) {
  return <Badge className={STATUS_CLASS[status] ?? "bg-muted"}>{STATUS_LABEL[status] ?? status}</Badge>;
}

export function SecretInput({ value, onChange, placeholder }: { value: string; onChange: (v: string) => void; placeholder?: string }) {
  return (
    <Input
      type="password"
      autoComplete="new-password"
      autoCorrect="off"
      autoCapitalize="off"
      spellCheck={false}
      data-lpignore="true"
      className="rounded-xl"
      placeholder={placeholder}
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  );
}

/** 외부 서버(ext_*) 또는 가져올 원본(src_*) 비밀번호 입력 */
export function SecretFields({
  kind, secrets, onChange, withDb, withLogin = true,
}: {
  kind: "ext" | "src";
  secrets: SiteRunSecrets;
  onChange: (s: SiteRunSecrets) => void;
  withDb: boolean;
  /** false = 맥미니가 아는 서버(로그인·sudo 비밀번호는 맥미니가 읽음, JOB-2026-11-05-009) */
  withLogin?: boolean;
}) {
  const k = (name: "login" | "sudo" | "db") => `${kind}_${name}_pass` as keyof SiteRunSecrets;
  const set = (name: "login" | "sudo" | "db") => (v: string) => onChange({ ...secrets, [k(name)]: v });
  return (
    <div className="grid gap-3 sm:grid-cols-3">
      {withLogin && <Field label="로그인 비밀번호"><SecretInput value={secrets[k("login")]} onChange={set("login")} /></Field>}
      {withLogin && <Field label="sudo 비밀번호(선택)"><SecretInput value={secrets[k("sudo")]} onChange={set("sudo")} placeholder="필요할 때만" /></Field>}
      {withDb && <Field label="DB 비밀번호"><SecretInput value={secrets[k("db")]} onChange={set("db")} /></Field>}
    </div>
  );
}
