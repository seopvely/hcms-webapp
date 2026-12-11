"use client";
import { useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { ArrowLeft, Camera, ExternalLink, ImageUp, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { AppAlertDialog } from "@/components/common/app-alert-dialog";
import { AiProgress, useAiJob } from "@/components/managed/ai-assist";
import { useToast } from "@/components/common/app-toast";
import { Field, apiErrorDetail, selectClass } from "@/components/managed/field";
import { type SearchItem, SearchSelect } from "@/components/managed/search-select";
import { staffFileUrl } from "@/lib/staff-maintenance";
import { useStaffMe } from "@/lib/staff-hooks";
import { useStaffGet, useStaffWrite } from "@/lib/staff-ops";
import { useTaxOptions } from "./tax-ui";

type Dict = Record<string, unknown>;
type Kind = "purchases" | "sales";
type Scan = { supplier_name: string; supplier_no: string; issue_date: string; item: string; supply_amount: number; tax_amount: number; total_amount: number };
const digits = (s: string | null | undefined) => (s ?? "").replace(/\D/g, "");
const KEYS: Record<Kind, string[]> = {
  purchases: ["issue_date", "supplier_name", "supplier_no", "client_id", "item", "supply_amount", "tax_amount", "expense_category", "deduction_status", "payment_method", "memo"],
  sales: ["issue_date", "buyer_name", "buyer_no", "client_id", "item", "supply_amount", "tax_amount", "issue_status", "payment_status", "payment_date", "memo"],
};

// 매입/매출 계산서 등록·수정 공용 폼. 합계를 넣으면 공급가 = round(합계/1.1), 세액 = 합계 − 공급가.
export function InvoiceForm({ kind, id, data }: { kind: Kind; id: string; data: Dict | null }) {
  const router = useRouter();
  const { toast } = useToast();
  const { data: me } = useStaffMe();
  const { data: o, refetch: refetchOptions } = useTaxOptions();
  const { data: prefill } = useStaffGet<Dict[]>(["tax", "sales-prefill"], kind === "sales" && !data ? "/tax/sales/prefill-histories" : null);
  const write = useStaffWrite(["tax"]);
  const canWrite = !!me?.write_areas.includes("tax");
  const purchase = kind === "purchases";
  const [v, setV] = useState<Record<string, string>>(() => {
    const out: Record<string, string> = {};
    for (const k of KEYS[kind]) out[k] = data?.[k] == null ? "" : String(data[k]);
    if (!data) Object.assign(out, purchase ? { deduction_status: "review" } : { issue_status: "issued", payment_status: "unpaid" }, { issue_date: new Date().toISOString().slice(0, 10) });
    return out;
  });
  const [source, setSource] = useState("");
  const [total, setTotal] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const set = (k: string, val: string) => setV((x) => ({ ...x, [k]: val }));
  const [picked, setPicked] = useState("");
  // 공급자 선택(cms 의 고객업체·외주업체·자주 쓰는 공급자 탭) — 상호·사업자번호를 채우고, 고객업체면 거래처도 맞춘다
  const pickSupplier = (val: string) => {
    setPicked(val);
    const [src, key] = [val.slice(0, 1), val.slice(2)];
    const hit = src === "s" ? o?.suppliers.find((s) => String(s.id) === key)
      : src === "v" ? o?.vendors[Number(key)]
        : src === "c" ? o?.clients.find((c) => String(c.seq) === key) : undefined;
    if (!hit) return;
    setV((x) => ({ ...x, supplier_name: hit.name, supplier_no: hit.business_number || "", ...(src === "c" ? { client_id: key } : {}) }));
  };
  // 사진 판독(매입) — 값을 칸에 채우고, 사업자번호(숫자만 비교)가 공급자 목록·외주업체·고객업체에 있으면 그 공급자를 고른다.
  // 없으면 공급자 목록 관리로 안내만 한다(자동 등록 안 함). 등록하고 이 화면으로 돌아오면 목록이 다시 불려 자동으로 고른다.
  const scanJob = useAiJob<Scan>();
  const [scan, setScan] = useState<{ name: string; no: string; matched: boolean } | null>(null);
  const cameraRef = useRef<HTMLInputElement>(null);
  const photoRef = useRef<HTMLInputElement>(null);
  const findSupplier = (no: string) => {
    const d = digits(no);
    if (d.length < 10) return "";
    const s = o?.suppliers.find((x) => digits(x.business_number) === d);
    if (s) return `s:${s.id}`;
    const vi = o?.vendors.findIndex((x) => digits(x.business_number) === d) ?? -1;
    if (vi >= 0) return `v:${vi}`;
    const c = o?.clients.find((x) => digits(x.business_number) === d);
    return c ? `c:${c.seq}` : "";
  };
  const applyScan = (r: Scan) => {
    setTotal("");
    setV((x) => ({
      ...x, issue_date: r.issue_date || x.issue_date, item: r.item || x.item,
      ...(r.supply_amount || r.tax_amount ? { supply_amount: String(r.supply_amount), tax_amount: String(r.tax_amount) } : {}),
    }));
    const hit = findSupplier(r.supplier_no);
    if (hit) pickSupplier(hit);
    else {
      setPicked("");
      setV((x) => ({ ...x, supplier_name: r.supplier_name || x.supplier_name, supplier_no: r.supplier_no || x.supplier_no }));
    }
    setScan({ name: r.supplier_name, no: r.supplier_no, matched: !!hit });
  };
  const scanPhoto = (f: File | undefined) => {
    if (!f) return;
    setScan(null);
    setFiles((x) => [...x, f]); // 찍은 사진은 계산서 첨부로도 저장한다
    const fd = new FormData();
    fd.append("image", f);
    scanJob.start("/ai/tax-invoice-scan", fd, applyScan);
  };
  // 목록에 없던 공급자를 다른 탭에서 등록하고 돌아오면 목록을 다시 불러(기본 staleTime 60초라 직접) 자동으로 고른다
  const waiting = !!scan && !scan.matched && digits(scan.no).length >= 10;
  useEffect(() => {
    if (!waiting) return;
    const onFocus = () => { if (document.visibilityState === "visible") refetchOptions(); };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onFocus);
    return () => { window.removeEventListener("focus", onFocus); document.removeEventListener("visibilitychange", onFocus); };
  }, [waiting, refetchOptions]);
  useEffect(() => {
    if (!scan || scan.matched) return;
    const hit = findSupplier(scan.no);
    if (!hit) return;
    pickSupplier(hit);
    setScan({ ...scan, matched: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [o]);
  const supplierItems = useMemo<SearchItem[]>(() => [
    ...(o?.suppliers ?? []).map((s) => ({ value: `s:${s.id}`, label: s.name, sub: s.business_number, group: "자주 쓰는 공급자", rank: s.use_count, hint: `${s.use_count}회` })),
    ...(o?.vendors ?? []).map((s, i) => ({ value: `v:${i}`, label: s.name, sub: s.business_number, group: "외주업체" })),
    ...(o?.clients ?? []).map((c) => ({ value: `c:${c.seq}`, label: c.name, sub: c.business_number, group: "고객업체(거래처도 선택)" })),
  ], [o]);
  const nameKey = purchase ? "supplier_name" : "buyer_name";
  const noKey = purchase ? "supplier_no" : "buyer_no";
  const save = async () => {
    // 빈 값은 전송에서 빠지므로(아래 fd) 필수 칸은 여기서 먼저 알려 준다
    const required: [string, string][] = [["issue_date", "작성일자"], [nameKey, purchase ? "공급자 상호" : "공급받는자 상호"], ["item", "품목"],
      ...(purchase ? [["expense_category", "비용분류"] as [string, string]] : [])];
    const missing = required.filter(([k]) => !v[k].trim()).map(([, label]) => label);
    if (missing.length) {
      toast("warning", `필수 항목을 입력해주세요: ${missing.join(", ")}`);
      return;
    }
    const fd = new FormData();
    Object.entries(v).forEach(([k, val]) => { if (val !== "") fd.append(k, val); });
    if (source) fd.append("source_payment_history_id", source);
    files.forEach((f) => fd.append("attachments", f));
    try {
      if (!data) {
        const r = await write.mutateAsync({ url: `/tax/${kind}`, body: fd });
        (r.budget_warnings ?? []).forEach((w: string) => toast("warning", w));
        toast("success", "등록했습니다.");
        router.replace(`/managed/tax/${kind}/${r.id}`);
      } else {
        const r = await write.mutateAsync({ url: `/tax/${kind}/${id}/update`, body: fd });
        (r.budget_warnings ?? []).forEach((w: string) => toast("warning", w));
        setFiles([]);
        toast("success", "저장했습니다.");
      }
    } catch (err) {
      toast("error", apiErrorDetail(err, "저장에 실패했습니다."));
    }
  };
  const input = (k: string, label: string, type = "text", list?: string) => (
    <Field label={label}><Input className="rounded-xl" type={type} list={list} disabled={!canWrite} value={v[k]} onChange={(e) => set(k, e.target.value)} /></Field>
  );
  const select = (k: string, label: string, opts: [string, string][], empty?: string) => (
    <Field label={label}>
      <select className={selectClass} disabled={!canWrite} value={v[k]} onChange={(e) => set(k, e.target.value)}>
        {empty !== undefined && <option value="">{empty}</option>}{opts.map(([a, b]) => <option key={a} value={a}>{b}</option>)}
      </select>
    </Field>
  );
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        <Button variant="ghost" size="sm" className="rounded-xl" asChild><Link href={`/managed/tax/${kind}`}><ArrowLeft className="mr-1 h-4 w-4" /> 목록</Link></Button>
        <div className="flex-1" />
        {data && canWrite && <Button size="sm" variant="outline" className="rounded-xl text-red-600" onClick={() => setDeleteOpen(true)}><Trash2 className="h-4 w-4" /></Button>}
      </div>
      <Card className="rounded-2xl"><CardContent className="space-y-3 pt-5 pb-5">
        {!purchase && !data && canWrite && (
          <Field label="납부내역에서 가져오기(선택)">
            <select className={selectClass} value={source} onChange={(e) => {
              setSource(e.target.value);
              const h = prefill?.find((x) => String(x.history_id) === e.target.value);
              if (h) setV((x) => ({ ...x, buyer_name: h.buyer_name as string, buyer_no: h.buyer_no as string, client_id: h.client_id ? String(h.client_id) : "",
                item: h.item as string, supply_amount: String(h.supply_amount), tax_amount: String(h.tax_amount), issue_date: (h.date_candidate as string) || x.issue_date }));
            }}>
              <option value="">직접 입력</option>
              {prefill?.map((h) => <option key={h.history_id as number} value={h.history_id as number}>#{h.history_id as number} · {h.buyer_name as string} · {h.item as string} · {Number(h.invoice_amount).toLocaleString()}원 · {(h.date_candidate as string) ?? "-"}</option>)}
            </select>
          </Field>
        )}
        {purchase && canWrite && (
          <div className="space-y-2 rounded-xl border border-dashed border-indigo-200 bg-indigo-50/40 p-3">
            <div className="flex flex-wrap items-center gap-2">
              <Button type="button" size="sm" className="rounded-xl" disabled={scanJob.running} onClick={() => cameraRef.current?.click()}>
                <Camera className="mr-1 h-4 w-4" /> 사진 찍어 채우기
              </Button>
              <Button type="button" size="sm" variant="outline" className="rounded-xl" disabled={scanJob.running} onClick={() => photoRef.current?.click()}>
                <ImageUp className="mr-1 h-4 w-4" /> 사진 파일 선택
              </Button>
              <span className="text-xs text-muted-foreground">AI 가 계산서를 읽어 아래 칸을 채웁니다. 저장 전에 꼭 확인하세요.</span>
              <input ref={cameraRef} type="file" accept="image/*" capture="environment" className="hidden" onChange={(e) => { scanPhoto(e.target.files?.[0]); e.target.value = ""; }} />
              <input ref={photoRef} type="file" accept="image/*,.heic" className="hidden" onChange={(e) => { scanPhoto(e.target.files?.[0]); e.target.value = ""; }} />
            </div>
            <AiProgress running={scanJob.running} elapsed={scanJob.job?.elapsed ?? 0} model={scanJob.job?.model} label="사진을 읽는 중…" hint="보통 10~30초" />
            {scanJob.error && <p className="text-sm text-red-600">{scanJob.error}</p>}
            {scan && (scan.matched ? (
              <p className="text-sm text-emerald-700">사업자번호 {scan.no} 로 공급자 &apos;{v.supplier_name}&apos; 을(를) 선택했습니다.</p>
            ) : (
              <div className="space-y-1 rounded-lg bg-amber-50 px-3 py-2 text-sm text-amber-800">
                <p>
                  {digits(scan.no).length < 10 ? "사진에서 사업자등록번호를 읽지 못했습니다." : `사업자번호 ${scan.no}${scan.name ? `(${scan.name})` : ""} 공급자가 목록에 없습니다.`}
                  {" "}읽은 상호·번호는 칸에 채워 두었습니다.
                </p>
                {digits(scan.no).length >= 10 && (
                  <p className="text-xs">
                    <a className="inline-flex items-center gap-1 font-medium underline" target="_blank" rel="noopener"
                      href={`/managed/settings/suppliers?${new URLSearchParams({ name: scan.name, no: scan.no })}`}>
                      공급자 목록 관리에서 등록 <ExternalLink className="h-3 w-3" />
                    </a>
                    {" "}— 새 탭에서 등록하고 이 화면으로 돌아오면 자동으로 선택됩니다.{" "}
                    <button type="button" className="underline" onClick={() => refetchOptions()}>다시 대조</button>
                  </p>
                )}
              </div>
            ))}
          </div>
        )}
        {purchase && canWrite && (
          <div className="flex flex-wrap items-end gap-2">
            <Field label="공급자 선택" className="min-w-0 flex-1">
              <SearchSelect items={supplierItems} value={picked} onChange={pickSupplier}
                placeholder="검색해서 고르면 상호·사업자등록번호가 채워집니다 (직접 입력도 가능)" searchPlaceholder="상호·사업자번호 검색 (초성 가능: ㅌㅆ)" />
            </Field>
            {me?.is_admin && <Link href="/managed/settings/suppliers" className="pb-2.5 text-xs text-muted-foreground underline">공급자 목록 관리</Link>}
          </div>
        )}
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {input("issue_date", "작성일자 *", "date")}
          {input(nameKey, purchase ? "공급자 상호 *" : "공급받는자 상호 *", "text", purchase ? "supplier-list" : undefined)}
          {input(noKey, "사업자등록번호")}
          {select("client_id", "거래처(업체)", (o?.clients ?? []).map((c) => [String(c.seq), c.name]), "없음")}
          <Field label="품목 *" className="sm:col-span-2"><Input className="rounded-xl" disabled={!canWrite} value={v.item} onChange={(e) => set("item", e.target.value)} /></Field>
          <Field label="합계로 계산"><Input className="rounded-xl" placeholder="부가세 포함 합계" disabled={!canWrite} value={total} onChange={(e) => {
            setTotal(e.target.value);
            const t = Number(e.target.value.replace(/,/g, ""));
            if (t > 0) { const s = Math.round(t / 1.1); setV((x) => ({ ...x, supply_amount: String(s), tax_amount: String(t - s) })); }
          }} /></Field>
          {input("supply_amount", "공급가액")}{input("tax_amount", "세액")}
          {purchase ? (
            <>
              {select("expense_category", "비용분류 *", (o?.categories ?? []).map((c) => [c, c]), "선택")}
              {select("deduction_status", "공제", Object.entries(o?.deduction ?? {}))}
              {select("payment_method", "결제수단", Object.entries(o?.payment_methods ?? {}), "없음")}
            </>
          ) : (
            <>
              {select("issue_status", "발행상태", Object.entries(o?.issue_status ?? {}))}
              {select("payment_status", "입금상태", Object.entries(o?.payment_status ?? {}))}
              {input("payment_date", "입금일", "date")}
            </>
          )}
        </div>
        <datalist id="supplier-list">{[...(o?.suppliers ?? []), ...(o?.vendors ?? [])].map((s, i) => <option key={i} value={s.name}>{s.business_number}</option>)}</datalist>
        <Field label="메모"><Textarea className="rounded-xl" disabled={!canWrite} value={v.memo} onChange={(e) => set("memo", e.target.value)} /></Field>
        <div className="space-y-1 text-sm">
          <p className="font-semibold">첨부</p>
          {((data?.attachments as Dict[] | undefined) ?? []).map((a) => (
            <div key={a.id as number} className="flex items-center gap-2 text-xs">
              <a className="underline" href={staffFileUrl(`/tax/attachments/${a.id}`)}>{a.name as string}</a>
              {canWrite && <button className="text-red-600" onClick={async () => { if (!window.confirm("첨부를 삭제할까요?")) return; try { await write.mutateAsync({ url: `/tax/attachments/${a.id}/delete` }); toast("success", "삭제했습니다."); } catch (err) { toast("error", apiErrorDetail(err, "삭제에 실패했습니다.")); } }}>삭제</button>}
            </div>
          ))}
          {files.map((f, i) => (
            <div key={i} className="flex items-center gap-2 text-xs text-muted-foreground">
              <span>{f.name} (저장하면 첨부)</span>
              <button className="text-red-600" onClick={() => setFiles((x) => x.filter((_, j) => j !== i))}>빼기</button>
            </div>
          ))}
          {canWrite && <input type="file" multiple className="text-xs" onChange={(e) => { const add = Array.from(e.target.files ?? []); setFiles((x) => [...x, ...add]); e.target.value = ""; }} />}
        </div>
        {canWrite && <div className="flex justify-end"><Button className="rounded-xl" onClick={save} disabled={write.isPending}>저장</Button></div>}
      </CardContent></Card>
      <AppAlertDialog open={deleteOpen} onOpenChange={setDeleteOpen} title="세금계산서 삭제" description="목록에서 숨깁니다." confirmText="삭제" variant="destructive"
        onConfirm={async () => { try { await write.mutateAsync({ url: `/tax/${kind}/${id}/delete` }); toast("success", "삭제했습니다."); router.replace(`/managed/tax/${kind}`); } catch (err) { toast("error", apiErrorDetail(err, "삭제에 실패했습니다.")); } }} />
    </div>
  );
}
