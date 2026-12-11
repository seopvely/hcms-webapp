"use client";
// 고객 온보딩 목록 — 상태 필터·검색(업체·사이트명)·진행률. 계약 서명(갑·쌍방)으로 초안이 자동으로 생긴다.
import { useEffect, useState } from "react";
import Link from "next/link";
import { ClipboardCheck, Plus, Search } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { EmptyState } from "@/components/common/empty-state";
import { TableSkeleton } from "@/components/common/loading-skeleton";
import { PageTransition } from "@/components/layout/page-transition";
import { DataTable } from "@/components/managed/data-table";
import { fmtDateTime } from "@/components/managed/field";
import { LoadFailed } from "@/components/managed/load-failed";
import { PageActions } from "@/components/managed/page-actions";
import { Pager } from "@/components/managed/pager";
import { OnboardingStatusBadge, ProgressBar } from "@/components/managed/onboarding-ui";
import { useNavigationStore } from "@/store/navigation-store";
import { useStaffGet } from "@/lib/staff-ops";
import { useStaffMe } from "@/lib/staff-hooks";
import {
  HOSTING_LABEL, ONBOARDING_STATUS_LABEL, listOf, onboardingListPath, type OnboardingStatus,
} from "@/lib/staff-onboarding";

const SIZE = 30;
const STATUS_FILTERS: OnboardingStatus[] = ["draft", "in_progress", "done", "cancelled"];

export default function OnboardingListPage() {
  const setPageTitle = useNavigationStore((s) => s.setPageTitle);
  const { data: me } = useStaffMe();
  const canWrite = !!me?.is_admin && !!me?.write_areas.includes("onboarding");
  const [params, setParams] = useState<{ status?: OnboardingStatus; q?: string; page: number }>({ page: 1 });
  const [keyword, setKeyword] = useState("");
  const { data, isLoading, error } = useStaffGet<unknown>(["onboarding", "list"], onboardingListPath, { ...params, size: SIZE });
  useEffect(() => { setPageTitle("온보딩"); }, [setPageTitle]);
  const { items: rows, total } = listOf(data);
  const totalPages = Math.max(1, Math.ceil(total / SIZE));

  if (error && !data) return <LoadFailed error={error} />;
  return (
    <PageTransition>
      <div className="space-y-4">
        {me && !canWrite && (
          <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            온보딩 변경은 관리자이면서 쓰기 영역(onboarding)이 켜진 경우에만 할 수 있습니다.
          </p>
        )}
        <p className="text-sm text-muted-foreground">
          고객 사이트마다 14단계 체크리스트입니다. 자동 단계는 계약·사이트 준비·WealthReach 상태에서 바로 계산되고, 수동 단계만 직접 완료합니다.
        </p>
        <PageActions>
          {canWrite && (
            <Button size="sm" className="rounded-xl" asChild>
              <Link href="/managed/onboarding/new"><Plus className="mr-1 h-4 w-4" /> 새 온보딩</Link>
            </Button>
          )}
        </PageActions>
        <div className="flex flex-wrap gap-2">
          <button className={`rounded-full px-3 py-1 text-xs ${!params.status ? "bg-slate-900 text-white" : "bg-muted"}`} onClick={() => setParams({ ...params, page: 1, status: undefined })}>전체</button>
          {STATUS_FILTERS.map((s) => (
            <button key={s} className={`rounded-full px-3 py-1 text-xs ${params.status === s ? "bg-slate-900 text-white" : "bg-muted"}`} onClick={() => setParams({ ...params, page: 1, status: s })}>{ONBOARDING_STATUS_LABEL[s]}</button>
          ))}
        </div>
        <form className="flex max-w-md gap-2" onSubmit={(e) => { e.preventDefault(); setParams({ ...params, page: 1, q: keyword.trim() || undefined }); }}>
          <Input className="rounded-xl" placeholder="업체명·사이트명" value={keyword} onChange={(e) => setKeyword(e.target.value)} />
          <Button type="submit" className="rounded-xl"><Search className="h-4 w-4" /></Button>
        </form>
        {isLoading ? <TableSkeleton /> : !rows.length ? <EmptyState icon={ClipboardCheck} title="온보딩이 없습니다" /> : (
          <>
            <DataTable
              rows={rows}
              rowKey={(r) => r.id}
              rowHref={(r) => `/managed/onboarding/${r.id}`}
              columns={[
                { key: "id", header: "#", hideOnMobile: true, className: "w-14 text-xs tabular-nums text-muted-foreground", cell: (r) => r.id },
                {
                  key: "site", header: "사이트", cell: (r) => (
                    <div className="min-w-0 max-w-[360px]">
                      <p className={`truncate font-medium ${r.site_name ? "" : "text-muted-foreground"}`}>{r.site_name || "(사이트명 미입력)"}</p>
                      <p className="truncate text-xs text-muted-foreground">{r.company_name ?? `업체 #${r.company_id}`}</p>
                    </div>
                  ),
                },
                { key: "hosting", header: "호스팅", hideOnMobile: true, className: "w-24 whitespace-nowrap", cell: (r) => (r.hosting ? HOSTING_LABEL[r.hosting] : "-") },
                { key: "progress", header: "진행", className: "w-40", cell: (r) => <ProgressBar progress={r.progress} /> },
                { key: "status", header: "상태", className: "w-24 whitespace-nowrap", cell: (r) => <OnboardingStatusBadge status={r.status} /> },
                { key: "updated_at", header: "갱신", hideOnMobile: true, className: "w-36 whitespace-nowrap", cell: (r) => fmtDateTime(r.updated_at) },
              ]}
              mobile={(r) => (
                <div className="flex items-center gap-3">
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm font-semibold">{r.site_name || "(사이트명 미입력)"}</p>
                    <p className="truncate text-xs text-muted-foreground">{r.company_name ?? `업체 #${r.company_id}`} · {fmtDateTime(r.updated_at)}</p>
                    <ProgressBar progress={r.progress} />
                  </div>
                  <OnboardingStatusBadge status={r.status} />
                </div>
              )}
            />
            <Pager page={params.page} totalPages={totalPages} total={total} onChange={(page) => setParams((p) => ({ ...p, page }))} />
          </>
        )}
      </div>
    </PageTransition>
  );
}
