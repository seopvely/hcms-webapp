#!/bin/sh
# hcms-frontend ExecStartPre: 빌드 결과가 있으면 그대로 시작하고, 없을 때만 빌드한다.
cd /home/hcms/hcms-customer-app/frontend || exit 1
d=$(cat .active-dist 2>/dev/null || echo .next)
[ -f "$d/BUILD_ID" ] || exec npm run build
