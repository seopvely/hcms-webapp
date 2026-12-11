"use client";
// 사이트 준비(provision_run) 목록 — 최근 50건(사이트 필터 시 그 사이트들의 최근 50건). 진행 중인 작업이 있으면 10초마다 다시 읽는다.
// 같은 사이트의 작업(생성·접속 테스트·키 설치·제거 등)은 한 줄로 묶고, 누르면 아코디언으로 작업 목록이 펼쳐진다.
import { useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { ChevronRight, Loader2, Plus, Search, Server, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { EmptyState } from "@/components/common/empty-state";
import { TableSkeleton } from "@/components/common/loading-skeleton";
import { PageTransition } from "@/components/layout/page-transition";
import { fmtDateTime } from "@/components/managed/field";
import { LoadFailed } from "@/components/managed/load-failed";
import { PageActions } from "@/components/managed/page-actions";
import { useNavigationStore } from "@/store/navigation-store";
import { useStaffGet } from "@/lib/staff-ops";
import { useStaffMe } from "@/lib/staff-hooks";
import { StatusBadge } from "@/components/managed/site-run-ui";
import { MODE_LABEL, TARGET_LABEL, isActive, unwrap, type SiteRunListItem } from "@/lib/staff-site-runs";

// 목록 응답은 배열 또는 {items}(감싼 {ok, data} 포함) 어느 쪽이든 받는다
function listItems(v: unknown): SiteRunListItem[] {
  const d = unwrap<unknown>(v);
  if (Array.isArray(d)) return d as SiteRunListItem[];
  return ((d as { items?: SiteRunListItem[] } | undefined)?.items ?? []);
}

interface SiteGroup {
  site: string;
  runs: SiteRunListItem[]; // 최근 갱신 순
  latest: SiteRunListItem;
  active: boolean;
  removed: boolean;
}

/** 사이트별로 묶는다 — 그룹 순서·그룹 안 순서 모두 최근 갱신 순 */
function groupBySite(rows: SiteRunListItem[]): SiteGroup[] {
  const byTime = [...rows].sort((a, b) => (b.updated_at ?? "").localeCompare(a.updated_at ?? ""));
  const map = new Map<string, SiteRunListItem[]>();
  for (const r of byTime) {
    const list = map.get(r.site);
    if (list) list.push(r);
    else map.set(r.site, [r]);
  }
  return [...map.entries()].map(([site, runs]) => ({
    site, runs, latest: runs[0],
    active: runs.some((r) => isActive(r.status)),
    removed: runs.some((r) => !!r.removed_by_run_id),
  }));
}

function RunBadges({ r }: { r: SiteRunListItem }) {
  return (
    <>
      {r.dry_run && <Badge variant="outline" className="border-violet-300 text-violet-700">dry-run</Badge>}
      {r.removed_by_run_id && <Badge variant="outline" className="border-zinc-400 text-zinc-600">제거됨</Badge>}
    </>
  );
}

function RunRow({ r }: { r: SiteRunListItem }) {
  return (
    <li>
      <Link href={`/managed/site-runs/${r.id}`}
        className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5 pl-11 pr-4 text-sm hover:bg-muted/40 md:flex-nowrap">
        <span className="w-32 shrink-0 whitespace-nowrap">
          {MODE_LABEL[r.mode] ?? r.mode}{r.preflight_only && <Badge variant="outline" className="ml-1">접속 테스트</Badge>}
        </span>
        <span className="hidden w-14 shrink-0 text-muted-foreground md:inline">{TARGET_LABEL[r.target] ?? r.target}</span>
        <span className="inline-flex shrink-0 items-center gap-1"><StatusBadge status={r.status} /><RunBadges r={r} /></span>
        <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-muted-foreground">{r.id}</span>
        <span className="hidden w-16 shrink-0 text-right tabular-nums text-muted-foreground md:inline">
          {r.last_completed_step >= 0 ? `${r.last_completed_step}단계` : "-"}
        </span>
        <span className="shrink-0 whitespace-nowrap text-xs text-muted-foreground">{fmtDateTime(r.updated_at)}</span>
      </Link>
    </li>
  );
}

export default function SiteRunsPage() {
  const setPageTitle = useNavigationStore((s) => s.setPageTitle);
  const { data: me } = useStaffMe();
  const canWrite = !!me?.is_admin && !!me?.write_areas.includes("onboarding");
  // 사이트 필터 — 입력은 0.3초 뒤 서버 조회(site 부분 일치)에 반영한다
  const [siteInput, setSiteInput] = useState("");
  const [siteFilter, setSiteFilter] = useState("");
  useEffect(() => {
    const t = setTimeout(() => setSiteFilter(siteInput.trim()), 300);
    return () => clearTimeout(t);
  }, [siteInput]);
  const { data, isLoading, error } = useStaffGet<unknown>(["site-runs", "list"], "/site-runs", siteFilter ? { site: siteFilter } : undefined, {
    refetchInterval: (d) => (listItems(d).some((r) => isActive(r.status)) ? 10_000 : false),
  });
  useEffect(() => { setPageTitle("사이트 준비"); }, [setPageTitle]);
  const rows = listItems(data);
  const groups = useMemo(() => groupBySite(rows), [rows]);
  // 자동완성 목록 — 필터 없는 최근 목록(위 조회와 같은 캐시 키라 필터가 없을 땐 추가 요청이 없다)의 사이트 이름
  const { data: allData } = useStaffGet<unknown>(["site-runs", "list"], "/site-runs");
  const knownSites = useMemo(() => [...new Set(listItems(allData).map((r) => r.site))].sort(), [allData]);
  const [open, setOpen] = useState<Set<string>>(new Set());
  const toggle = (site: string) => setOpen((prev) => {
    const next = new Set(prev);
    if (next.has(site)) next.delete(site);
    else next.add(site);
    return next;
  });

  // 폴링 중 일시 오류는 마지막 목록을 유지한다
  if (error && !data) return <LoadFailed error={error} />;
  return (
    <PageTransition>
      <div className="space-y-4">
        {me && !canWrite && (
          <p className="rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            사이트 준비는 관리자이면서 쓰기 영역(onboarding)이 켜진 경우에만 실행할 수 있습니다.
          </p>
        )}
        <p className="text-sm text-muted-foreground">
          새 고객 사이트의 서버 계정·DB·nginx·DNS·인증서를 차례로 만듭니다. 진행 상황은 각 작업을 눌러 확인합니다.
        </p>
        <PageActions>
          {canWrite && (
            <Button size="sm" className="rounded-xl" asChild>
              <Link href="/managed/site-runs/new"><Plus className="mr-1 h-4 w-4" /> 새 사이트 준비</Link>
            </Button>
          )}
        </PageActions>
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative w-full max-w-xs">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
            <Input value={siteInput} onChange={(e) => setSiteInput(e.target.value)} list="site-run-sites"
              placeholder="사이트로 필터 (예: example.com)" aria-label="사이트 필터" className="rounded-xl pl-9 pr-8" />
            {siteInput && (
              <button type="button" onClick={() => setSiteInput("")} aria-label="필터 지우기"
                className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-1 text-muted-foreground hover:bg-muted">
                <X className="h-3.5 w-3.5" />
              </button>
            )}
            <datalist id="site-run-sites">
              {knownSites.map((x) => <option key={x} value={x} />)}
            </datalist>
          </div>
          {siteFilter && <span className="text-xs text-muted-foreground">사이트 {groups.length}개 · 작업 {rows.length}건</span>}
        </div>
        {isLoading ? <TableSkeleton /> : !rows.length ? (
          <EmptyState icon={Server} title={siteFilter ? `'${siteFilter}' 에 맞는 사이트 준비 기록이 없습니다` : "사이트 준비 기록이 없습니다"} />
        ) : (
          <Card className="overflow-hidden rounded-2xl">
            <ul className="divide-y">
              {groups.map((g) => {
                const expanded = open.has(g.site);
                return (
                  <li key={g.site}>
                    <button type="button" aria-expanded={expanded} onClick={() => toggle(g.site)}
                      className="flex w-full items-center gap-3 px-4 py-3 text-left hover:bg-muted/40">
                      <ChevronRight className={`h-4 w-4 shrink-0 text-muted-foreground transition-transform ${expanded ? "rotate-90" : ""}`} />
                      <div className="min-w-0 flex-1">
                        <p className="flex items-center gap-2 truncate text-sm font-semibold">
                          <span className="truncate">{g.site}</span>
                          <Badge variant="secondary" className="shrink-0">{g.runs.length}건</Badge>
                          {g.active && <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-muted-foreground" />}
                        </p>
                        <p className="truncate text-xs text-muted-foreground">
                          최근: {MODE_LABEL[g.latest.mode] ?? g.latest.mode}{g.latest.preflight_only ? "(접속 테스트)" : ""} · {TARGET_LABEL[g.latest.target] ?? g.latest.target} · {fmtDateTime(g.latest.updated_at)}
                        </p>
                      </div>
                      <span className="inline-flex shrink-0 items-center gap-1">
                        {g.removed && <Badge variant="outline" className="border-zinc-400 text-zinc-600">제거됨</Badge>}
                        <StatusBadge status={g.latest.status} />
                      </span>
                    </button>
                    {expanded && (
                      <ul className="divide-y border-t bg-muted/20">
                        {g.runs.map((r) => <RunRow key={r.id} r={r} />)}
                      </ul>
                    )}
                  </li>
                );
              })}
            </ul>
          </Card>
        )}
      </div>
    </PageTransition>
  );
}
