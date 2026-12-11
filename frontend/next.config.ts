import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import type { NextConfig } from "next";

// 운영 빌드 폴더: ops/restart.sh 가 HCMS_DIST_DIR 에 빌드한 뒤 .active-dist 를 바꿔 전환한다. 없으면 .next
const activeDistFile = join(process.cwd(), ".active-dist");
const distDir =
  process.env.HCMS_DIST_DIR ||
  (existsSync(activeDistFile) && readFileSync(activeDistFile, "utf8").trim()) ||
  ".next";

const nextConfig: NextConfig = {
  ...(process.env.CAPACITOR_BUILD === 'true'
    ? { output: 'export' }
    : { distDir }),

  // cms(/managed) 옛 경로 → hcms 새 경로. 메일·북마크 링크 호환(SPEC 부록A). 정적 export(앱) 빌드에서는 무시된다.
  async redirects() {
    return [
      // AI 개발팀 구독 고객 화면 폐기(SPEC 05 §7.7 — FDE 로 대체)
      { source: "/ai-dev-subscription/:path*", destination: "/dashboard", permanent: false },
      { source: "/managed/main", destination: "/managed", permanent: false },
      { source: "/managed/managelist", destination: "/managed/maintenance", permanent: false },
      { source: "/managed/managelist_detail/:id", destination: "/managed/maintenance/:id", permanent: false },
      { source: "/managed/managelist_register", destination: "/managed/maintenance/new", permanent: false },
      { source: "/managed/maintenance-schedule", destination: "/managed/maintenance/schedule", permanent: false },
      { source: "/managed/pointdeduct", destination: "/managed/points", permanent: false },
      { source: "/managed/point-guide", destination: "/managed/points/guide", permanent: false },
      { source: "/managed/history", destination: "/managed/maintenance/comments", permanent: false },
      { source: "/managed/agent", destination: "/managed/staff", permanent: false },
      { source: "/managed/oneperone", destination: "/managed/inquiries", permanent: false },
      { source: "/managed/inquiry_list", destination: "/managed/inquiries", permanent: false },
      { source: "/managed/inquiry_detail/:id", destination: "/managed/inquiries/:id", permanent: false },
      { source: "/managed/inditask", destination: "/managed/tasks", permanent: false },
      { source: "/managed/inditask_detail/:id", destination: "/managed/tasks/:id", permanent: false },
      { source: "/managed/inditask_register", destination: "/managed/tasks/new", permanent: false },
      { source: "/managed/custom", destination: "/managed/accounts", permanent: false },
      { source: "/managed/projectmanage", destination: "/managed/projects", permanent: false },
      { source: "/managed/projectmanage/calendar", destination: "/managed/projects/calendar", permanent: false },
      { source: "/managed/processlist", destination: "/managed/projects?phase=active", permanent: false },
      { source: "/managed/project_update/:id", destination: "/managed/projects/:id", permanent: false },
      { source: "/managed/process_view/:id", destination: "/managed/projects/:id", permanent: false },
      { source: "/managed/project_register", destination: "/managed/projects/new", permanent: false },
      { source: "/managed/domain", destination: "/managed/domains", permanent: false },
      { source: "/managed/domain_register", destination: "/managed/domains/new", permanent: false },
      { source: "/managed/domain_update/:id(\\d+)/:company(\\d+)", destination: "/managed/domains/:id", permanent: false },
      { source: "/managed/domain_update/:id(\\d+)", destination: "/managed/domains/:id", permanent: false },
      { source: "/managed/domain_extend/:id(\\d+)/:company(\\d+)", destination: "/managed/domains/:id", permanent: false },
      { source: "/managed/domain_extend/:id(\\d+)", destination: "/managed/domains/:id", permanent: false },
      { source: "/managed/outsourcing/vendor", destination: "/managed/outsourcing/vendors", permanent: false },
      { source: "/managed/estimate", destination: "/managed/estimates", permanent: false },
      { source: "/managed/estimate-new", destination: "/managed/estimates", permanent: false },
      { source: "/managed/estimate/dashboard", destination: "/managed/estimates/dashboard", permanent: false },
      { source: "/managed/estimate/:id(\\d+)", destination: "/managed/estimates/:id", permanent: false },
      { source: "/managed/estimate-new/:id(\\d+)", destination: "/managed/estimates/:id", permanent: false },
      { source: "/managed/contract", destination: "/managed/contracts", permanent: false },
      { source: "/managed/contract/:id(\\d+)", destination: "/managed/contracts/:id", permanent: false },
      { source: "/managed/contract/view/:token", destination: "/contract-sign?token=:token", permanent: false },
      { source: "/managed/contract/sign/:token", destination: "/contract-sign?token=:token", permanent: false },
      { source: "/managed/suppliermanage", destination: "/managed/accounts", permanent: false },
      { source: "/managed/dev-subscription", destination: "/managed/subscriptions/dev", permanent: false },
      { source: "/managed/dev-subscription/register", destination: "/managed/subscriptions/dev/new", permanent: false },
      { source: "/managed/dev-subscription/requests", destination: "/managed/subscriptions/dev/requests", permanent: false },
      { source: "/managed/dev-subscription/:id(\\d+)", destination: "/managed/subscriptions/dev/:id", permanent: false },
      { source: "/managed/dev-subscription/:id(\\d+)/update", destination: "/managed/subscriptions/dev/:id", permanent: false },
      { source: "/managed/maint-subscription", destination: "/managed/subscriptions/maint", permanent: false },
      { source: "/managed/maint-subscription/requests", destination: "/managed/subscriptions/maint/requests", permanent: false },
      { source: "/managed/maint-subscription/:id(\\d+)", destination: "/managed/subscriptions/maint/:id", permanent: false },
      { source: "/managed/maint-subscription/:id(\\d+)/update", destination: "/managed/subscriptions/maint/:id", permanent: false },
      { source: "/managed/alarm", destination: "/managed/alarms", permanent: false },
      { source: "/managed/alarm/create", destination: "/managed/alarms/new", permanent: false },
      { source: "/managed/alarm/history", destination: "/managed/alarms/history", permanent: false },
      { source: "/managed/alarm/:id(\\d+)", destination: "/managed/alarms/:id", permanent: false },
      { source: "/managed/alarm/:id(\\d+)/update", destination: "/managed/alarms/:id", permanent: false },
      { source: "/managed/meeting", destination: "/managed/meetings", permanent: false },
      { source: "/managed/meeting/calendar", destination: "/managed/meetings/calendar", permanent: false },
      { source: "/managed/meeting/create", destination: "/managed/meetings/new", permanent: false },
      { source: "/managed/meeting/:id(\\d+)", destination: "/managed/meetings/:id", permanent: false },
      { source: "/managed/meeting/:id(\\d+)/update", destination: "/managed/meetings/:id", permanent: false },
      { source: "/managed/meeting/:id(\\d+)/record-result", destination: "/managed/meetings/:id", permanent: false },
      { source: "/managed/todo", destination: "/managed/todos", permanent: false },
      { source: "/managed/todo/kanban", destination: "/managed/todos/kanban", permanent: false },
      { source: "/managed/todo/calendar", destination: "/managed/todos/calendar", permanent: false },
      { source: "/managed/todo/create", destination: "/managed/todos/new", permanent: false },
      { source: "/managed/todo/:id(\\d+)", destination: "/managed/todos/:id", permanent: false },
      { source: "/managed/todo/:id(\\d+)/update", destination: "/managed/todos/:id", permanent: false },
      { source: "/managed/tax/purchase", destination: "/managed/tax/purchases", permanent: false },
      { source: "/managed/tax/purchase/:id(\\d+)", destination: "/managed/tax/purchases/:id", permanent: false },
      { source: "/managed/tax/purchase/create", destination: "/managed/tax/purchases/new", permanent: false },
      { source: "/managed/tax/purchase/:id(\\d+)/edit", destination: "/managed/tax/purchases/:id", permanent: false },
      { source: "/managed/tax/sales/create", destination: "/managed/tax/sales/new", permanent: false },
      { source: "/managed/tax/sales/:id(\\d+)/edit", destination: "/managed/tax/sales/:id", permanent: false },
      { source: "/managed/prepayment", destination: "/managed/billing/payments", permanent: false },
      { source: "/managed/prepayment/register", destination: "/managed/billing/payments/new", permanent: false },
      { source: "/managed/prepayment/update/:id", destination: "/managed/billing/payments/:id", permanent: false },
      { source: "/managed/paymenthistory", destination: "/managed/billing/history", permanent: false },
      { source: "/managed/paymenthistory/register", destination: "/managed/billing/history/new", permanent: false },
      { source: "/managed/paymenthistory/update/:id", destination: "/managed/billing/history/:id", permanent: false },
      { source: "/managed/payment-alarm", destination: "/managed/billing/alarms", permanent: false },
      { source: "/managed/payment-alarm/create", destination: "/managed/billing/alarms/new", permanent: false },
      { source: "/managed/payment-alarm/calendar", destination: "/managed/billing/alarms/calendar", permanent: false },
      { source: "/managed/payment-alarm/history", destination: "/managed/billing/alarms/history", permanent: false },
      { source: "/managed/payment-alarm/:id(\\d+)", destination: "/managed/billing/alarms/:id", permanent: false },
      { source: "/managed/payment-alarm/:id(\\d+)/update", destination: "/managed/billing/alarms/:id", permanent: false },
      { source: "/managed/monthly-revenue", destination: "/managed/billing/revenue", permanent: false },
      { source: "/managed/sales-plan", destination: "/managed/billing/sales-plan", permanent: false },
      { source: "/managed/suppliermanage/:id", destination: "/managed/accounts/:id", permanent: false },
      { source: "/managed/reference-sites/:rest+", destination: "/managed/reference-sites", permanent: false },
      // 부록A 보완(SPEC 감사 #44~47): 수정·하위 화면 옛 경로
      { source: "/managed/managelist_update/:id(\\d+)", destination: "/managed/maintenance/:id", permanent: false },
      { source: "/managed/history_detail/:id(\\d+)", destination: "/managed/maintenance/:id", permanent: false },
      { source: "/managed/oneperone_detail/:id(\\d+)", destination: "/managed/inquiries/:id", permanent: false },
      { source: "/managed/inditask_update/:id(\\d+)", destination: "/managed/tasks/:id", permanent: false },
      { source: "/managed/point-guide/download/:file", destination: "/managed/points/guide", permanent: false },
      { source: "/managed/custom_update/:id(\\d+)/:company(\\d+)", destination: "/managed/accounts/:company", permanent: false },
      { source: "/managed/supplier_register", destination: "/managed/accounts", permanent: false }, // 목록의 "업체 등록"
      { source: "/managed/news/register", destination: "/managed/news/new", permanent: false },
      { source: "/managed/news/detail/:id(\\d+)", destination: "/managed/news/:id", permanent: false },
      { source: "/managed/news/update/:id(\\d+)", destination: "/managed/news/:id", permanent: false },
      { source: "/managed/project-board/register", destination: "/managed/project-board/new", permanent: false },
      { source: "/managed/project-board/update/:id(\\d+)", destination: "/managed/project-board/:id", permanent: false },
      { source: "/managed/project-board/:id(\\d+)/reply", destination: "/managed/project-board/:id", permanent: false },
      { source: "/managed/sales/register", destination: "/managed/sales/new", permanent: false },
      { source: "/managed/sales/:id(\\d+)/update", destination: "/managed/sales/:id", permanent: false },
      { source: "/managed/estimate/create", destination: "/managed/estimates", permanent: false },
      { source: "/managed/estimate/:id(\\d+)/edit", destination: "/managed/estimates/:id", permanent: false },
      { source: "/managed/estimate/:id(\\d+)/pdf", destination: "/managed/estimates/:id", permanent: false },
      { source: "/managed/contract/register", destination: "/managed/contracts/new", permanent: false },
      { source: "/managed/contract/create/:estimate(\\d+)", destination: "/managed/contracts/new?estimate=:estimate", permanent: false },
      { source: "/managed/contract/:id(\\d+)/edit", destination: "/managed/contracts/:id", permanent: false },
      { source: "/managed/contract/:id(\\d+)/preview", destination: "/managed/contracts/:id", permanent: false },
      // 고객 메일의 옛 견적 토큰 링크 → 문서 토큰 화면(토큰 24시간)
      { source: "/managed/estimate/:id(\\d+)/approve/:token", destination: "/estimate-auth?estimate_id=:id&token=:token&action=approve", permanent: false },
      { source: "/managed/estimate/:id(\\d+)/reject/:token", destination: "/estimate-auth?estimate_id=:id&token=:token&action=reject", permanent: false },
      { source: "/managed/estimate/:id(\\d+)/pdf/:token", destination: "/estimate-auth?estimate_id=:id&token=:token", permanent: false },
      { source: "/customer/estimate/:id(\\d+)/revision/:token", destination: "/estimate-auth?estimate_id=:id&token=:token&action=revision", permanent: false },
    ];
  },

  // /open: 메일 링크의 "앱에서 열기" 중계 페이지(public/open.html — 데스크탑 앱 저장소에서 받은 파일, 로그인 없이 연다). 운영에서도 쓴다.
  // /api: dev 전용 — 운영은 nginx 가 /api 를 백엔드로 직접 보낸다. 백엔드 라우터가 /api prefix 를 가지므로 경로를 그대로 넘긴다.
  async rewrites() {
    return [
      { source: '/open', destination: '/open.html' },
      {
        source: '/api/:path*',
        destination: 'http://127.0.0.1:9011/api/:path*',
      },
    ];
  },
};

export default nextConfig;
