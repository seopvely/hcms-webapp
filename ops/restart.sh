#!/bin/bash
# HCMS 배포: 프론트엔드를 쓰지 않는 쪽 폴더(.next-a/.next-b)에 먼저 빌드하고, 성공했을 때만 전환·재시작한다.
# 빌드·백엔드 점검이 실패하면 운영은 그대로 둔다. 새 화면이 뜨지 않으면 이전 빌드로 되돌린다.
set -euo pipefail
APP=/home/hcms/hcms-customer-app
FE=$APP/frontend
NODE_BIN=/home/hcms/.nvm/versions/node/v22.23.4/bin

exec 9>/home/hcms/.hcms-restart.lock
flock -w 300 9 || { echo "다른 배포가 진행 중입니다." >&2; exit 1; }

# systemd 설정(ops/install-root.sh) 적용 전이면 유닛이 직접 빌드하므로 예전 방식대로
if systemctl show hcms-frontend.service -p ExecStartPre | grep -q "npm run build"; then
  sudo systemctl restart hcms-frontend.service
  sudo systemctl restart hcms-backend.service
  exit
fi

cd "$APP/backend"
venv/bin/python -c "import app.main" || { echo "백엔드 점검 실패 - 재시작하지 않음" >&2; exit 1; }

cd "$FE"
export PATH=$NODE_BIN:$PATH NODE_ENV=production
cur=$(cat .active-dist 2>/dev/null || echo .next)
if [ "$cur" = .next-a ]; then new=.next-b; else new=.next-a; fi
rm -rf "$new"
# 지난 빌드의 라우트 타입이 남아 있으면 삭제된 페이지를 참조해 타입 검사가 깨진다(실행에는 쓰이지 않음)
rm -rf .next/types .next-a/types .next-b/types
HCMS_DIST_DIR=$new npm run build || { echo "프론트엔드 빌드 실패 - 재시작하지 않음" >&2; exit 1; }
[ -f "$new/BUILD_ID" ] || { echo "빌드 결과 없음 - 재시작하지 않음" >&2; exit 1; }

switch() { echo "$1" > .active-dist.tmp && mv .active-dist.tmp .active-dist; }
healthy() {
  for _ in $(seq 1 30); do
    if [ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$1")" = 200 ]; then return 0; fi
    sleep 1
  done
  return 1
}

switch "$new"
rc=0
sudo systemctl restart hcms-frontend.service || rc=$?
if [ $rc -ne 0 ] || ! healthy http://127.0.0.1:8011/login; then
  echo "새 프론트엔드가 뜨지 않아 $cur 로 되돌립니다." >&2
  switch "$cur"
  sudo systemctl restart hcms-frontend.service
  exit 1
fi
sudo systemctl restart hcms-backend.service
healthy http://127.0.0.1:9011/api/health || { echo "백엔드 응답 없음" >&2; exit 1; }
echo "배포 완료 ($new)"
