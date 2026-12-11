"use client";
// 새 온보딩 — 업체(필수)·계약(선택)·사이트 정보. 계약 서명으로 자동 생긴 초안이 없을 때 직접 만든다.
import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/common/app-toast";
import { PageTransition } from "@/components/layout/page-transition";
import { Field, selectClass } from "@/components/managed/field";
import { FormSection, useUnsavedGuard } from "@/components/managed/form-kit";
import { OnboardingSiteFields } from "@/components/managed/onboarding-ui";
import { SearchSelect, toCompanyItems } from "@/components/managed/search-select";
import { useNavigationStore } from "@/store/navigation-store";
import { useStaffGet } from "@/lib/staff-ops";
import { useStaffMe } from "@/lib/staff-hooks";
import { useLookupCompanies, type Paged } from "@/lib/staff-maintenance";
import type { ContractListItem } from "@/lib/staff-sales";
import {
  EMPTY_ONBOARDING_FORM, ONBOARDING_QUERY_ROOT, createOnboarding, onboardingError, toOnboardingBody, validateOnboardingForm,
  type OnboardingForm, type OnboardingFormErrors,
} from "@/lib/staff-onboarding";

export default function NewOnboardingPage() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const setPageTitle = useNavigationStore((s) => s.setPageTitle);
  const { data: me } = useStaffMe();
  const canWrite = !!me?.is_admin && !!me?.write_areas.includes("onboarding");
  const [companyId, setCompanyId] = useState<number | undefined>();
  const [contractSeq, setContractSeq] = useState("");
  const [f, setF] = useState<OnboardingForm>(EMPTY_ONBOARDING_FORM);
  const [errors, setErrors] = useState<OnboardingFormErrors>({});
  const [busy, setBusy] = useState(false);
  useEffect(() => { setPageTitle("새 온보딩"); }, [setPageTitle]);
  useUnsavedGuard(!!companyId || f.site_name !== "" || f.memo !== "");

  const { data: companies } = useLookupCompanies();
  const companyItems = useMemo(() => toCompanyItems(companies?.items), [companies]);
  // 계약은 고른 업체 것만(계약서 목록 API 의 company_id 필터)
  const { data: contracts } = useStaffGet<Paged<ContractListItem>>(["contracts", "by-company", companyId], companyId ? "/contracts" : null, { company_id: companyId, per_page: 200 });
  const contractItems = companyId ? contracts?.items ?? [] : [];

  const submit = async () => {
    if (!companyId) { toast("warning", "업체를 고르세요."); return; }
    const e = validateOnboardingForm(f);
    setErrors(e ?? {});
    if (e) { toast("error", "입력값을 확인해 주세요."); return; }
    setBusy(true);
    try {
      const res = await createOnboarding({ ...toOnboardingBody(f), company_id: companyId, contract_seq: contractSeq ? Number(contractSeq) : null });
      queryClient.invalidateQueries({ queryKey: ONBOARDING_QUERY_ROOT });
      setCompanyId(undefined);
      setF(EMPTY_ONBOARDING_FORM);
      toast("success", "온보딩을 만들었습니다.");
      router.push(`/managed/onboarding/${res.id}`);
    } catch (err) {
      toast("error", onboardingError(err, "만들지 못했습니다.").message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <PageTransition>
      <div className="mx-auto max-w-4xl space-y-4">
        {me && !canWrite && (
          <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            관리자이면서 쓰기 영역(onboarding)이 켜진 경우에만 만들 수 있습니다.
          </p>
        )}
        <FormSection title="고객" description="업체는 필수, 계약은 선택입니다. 담당자 등록 단계는 이 업체의 고객 계정으로 판단합니다(초대는 보내지 않음).">
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="업체 *">
              <SearchSelect items={companyItems} value={companyId ? String(companyId) : ""} placeholder="선택" searchPlaceholder="업체명·사업자번호 (초성 가능)"
                onChange={(id) => { setCompanyId(id ? Number(id) : undefined); setContractSeq(""); }} />
            </Field>
            <Field label="계약">
              <select className={selectClass} value={contractSeq} disabled={!companyId} onChange={(e) => setContractSeq(e.target.value)}>
                <option value="">선택 안 함</option>
                {contractItems.map((c) => (
                  <option key={c.seq} value={c.seq}>{[c.contract_number, c.contract_title, c.status_label].filter(Boolean).join(" · ")}</option>
                ))}
              </select>
            </Field>
          </div>
        </FormSection>

        <FormSection title="사이트" description="사이트 준비를 시작할 때 이 값이 미리 채워집니다.">
          <OnboardingSiteFields f={f} onChange={setF} errors={errors} />
        </FormSection>

        <div className="flex items-center justify-end gap-2">
          <Button variant="outline" className="rounded-xl" asChild><Link href="/managed/onboarding">목록</Link></Button>
          <Button className="rounded-xl" disabled={!canWrite || busy} onClick={submit}>
            {busy ? <Loader2 className="mr-1 h-4 w-4 animate-spin" /> : <Plus className="mr-1 h-4 w-4" />} 만들기
          </Button>
        </div>
      </div>
    </PageTransition>
  );
}
