#!/bin/bash
# root 로 한 번 실행: sudo bash /home/hcms/hcms-customer-app/ops/install-root.sh   (서비스를 재시작하지 않는다)
# 되돌리기: 아래 두 파일을 지우고 systemctl daemon-reload
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "sudo 로 실행하세요." >&2; exit 1; }

# 1) OS 자동 업데이트 뒤 needrestart 가 hcms 를 재시작하지 않게
cat > /etc/needrestart/conf.d/hcms.conf <<'C'
$nrconf{override_rc}->{qr(^hcms-(frontend|backend)\.service$)} = 0;
C

# 2) 서비스 시작 때 매번 빌드하지 않게 (빌드는 ops/restart.sh 가 한다)
mkdir -p /etc/systemd/system/hcms-frontend.service.d
cat > /etc/systemd/system/hcms-frontend.service.d/no-build.conf <<'C'
[Service]
ExecStartPre=
ExecStartPre=/home/hcms/hcms-customer-app/ops/frontend-prestart.sh
C
systemctl daemon-reload
systemctl show hcms-frontend.service -p ExecStartPre
echo "설치 완료"
