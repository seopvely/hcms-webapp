"use client";

// HCMS 데스크탑 앱(macOS·Windows) 설치 페이지 — 로그인 없이 연다.
// 주소(/desktop/download)는 데스크탑 앱 config/domains.json 의 desktop.downloadUrl, public/open.html·desktop-banner.js 의
// DOWNLOAD_URL 과 같아야 한다. 파일은 서버 DESKTOP_RELEASE_DIR 에 올리고 /api/public/desktop/releases 가 칩별 최신 DMG 와 최신 Windows exe 를 알려준다.
import { useEffect, useState, useSyncExternalStore } from "react";
import { Cpu, Download, Laptop } from "lucide-react";
import type { ReactNode } from "react";
import { Card, CardContent } from "@/components/ui/card";

interface DesktopRelease {
  name: string;
  version: string;
  size: number;
  url: string;
}

type Releases = { arm64: DesktopRelease | null; x64: DesktopRelease | null; win: DesktopRelease | null };

function formatSize(bytes: number) {
  return `${(bytes / 1024 / 1024).toFixed(0)}MB`;
}

function DownloadButton({ label, hint, release, loading }: { label: string; hint: string; release: DesktopRelease | null | undefined; loading: boolean }) {
  if (!release) {
    return (
      <div className="rounded-2xl border border-dashed border-slate-300 p-4 text-center">
        <p className="font-semibold text-slate-700">{label}</p>
        <p className="mt-1 text-xs text-muted-foreground">{loading ? "확인 중…" : "설치 파일 준비 중입니다."}</p>
      </div>
    );
  }
  return (
    <a
      href={release.url}
      className="flex items-center gap-3 rounded-2xl bg-gradient-to-r from-[#667eea] to-[#764ba2] p-4 text-white shadow-md transition hover:opacity-90 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#667eea]"
    >
      <Download className="h-6 w-6 flex-none" />
      <span className="min-w-0">
        <span className="block font-semibold">{label}</span>
        <span className="block text-xs text-white/80">
          {hint} · v{release.version} · {formatSize(release.size)}
        </span>
      </span>
    </a>
  );
}

const noSubscribe = () => () => {};

export default function DesktopDownloadPage() {
  const [releases, setReleases] = useState<Releases | null>(null);
  const [failed, setFailed] = useState(false);
  // 서버 렌더는 Mac 순서, 브라우저에서 Windows 면 Windows 버튼을 먼저
  const isWindows = useSyncExternalStore(noSubscribe, () => navigator.userAgent.includes("Windows NT"), () => false);

  useEffect(() => {
    fetch("/api/public/desktop/releases")
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
      .then(setReleases)
      .catch(() => setFailed(true));
  }, []);

  const loading = !releases && !failed;
  const failedNote = failed && <p className="text-sm text-red-600">설치 파일 정보를 불러오지 못했습니다. 잠시 후 다시 열어 주세요.</p>;

  const mac: ReactNode = (
    <section key="mac" className="space-y-3">
      <h2 className="text-base font-semibold">Mac — 칩에 맞는 파일을 받으세요</h2>
      <div className="grid gap-3 sm:grid-cols-2">
        <DownloadButton label="Apple 칩" hint="M1 이후" release={releases?.arm64} loading={loading} />
        <DownloadButton label="Intel 칩" hint="2020년 이전 Mac" release={releases?.x64} loading={loading} />
      </div>
      {failedNote}
      <p className="flex items-start gap-2 text-sm leading-relaxed text-muted-foreground">
        <Cpu className="mt-0.5 h-4 w-4 flex-none" />
        <span>
          칩 종류는 화면 왼쪽 위 <b>Apple 메뉴 → 이 Mac에 관하여</b> 의 <b>칩</b> 항목에서 확인합니다. &quot;Apple M…&quot; 이면 Apple 칩,
          &quot;프로세서 … Intel&quot; 이면 Intel 칩입니다.
        </span>
      </p>
      <ol className="list-decimal space-y-1 pl-5 text-sm leading-relaxed text-muted-foreground">
        <li>받은 DMG 파일을 더블클릭해 엽니다.</li>
        <li>열린 창에서 HCMS 아이콘을 오른쪽 <b>Applications</b> 폴더로 끌어다 놓습니다.</li>
        <li>응용 프로그램 폴더의 HCMS 를 실행하고 로그인합니다.</li>
      </ol>
      <ul className="list-disc space-y-1 pl-5 text-xs leading-relaxed text-muted-foreground">
        <li>Apple 공증을 받은 앱이라 터미널 명령 없이 바로 실행됩니다.</li>
        <li>새 버전은 앱이 자동으로 받아 &quot;재시작하여 업데이트&quot; 를 묻습니다.</li>
        <li>이전 내부 빌드(서명 없음)를 쓰고 있었다면 같은 방법으로 덮어쓰면 됩니다. 처음 한 번 키체인 암호를 물을 수 있습니다.</li>
      </ul>
    </section>
  );

  const windows: ReactNode = (
    <section key="win" className="space-y-3">
      <h2 className="text-base font-semibold">Windows</h2>
      <DownloadButton label="Windows 설치 파일" hint="Windows 10 이상" release={releases?.win} loading={loading} />
      {isWindows && failedNote}
      <ol className="list-decimal space-y-1 pl-5 text-sm leading-relaxed text-muted-foreground">
        <li>브라우저(Edge·Chrome)가 &quot;흔히 다운로드되지 않는 파일&quot; 이라고 하면 <b>유지</b>를 누릅니다.</li>
        <li>받은 파일을 실행합니다. &quot;Windows의 PC 보호&quot; 창이 뜨면 <b>추가 정보 → 실행</b>을 누릅니다.</li>
        <li>관리자 권한 없이 설치가 바로 끝나고 앱이 실행됩니다. 바탕 화면·시작 메뉴에 HCMS 바로가기가 생깁니다.</li>
      </ol>
      <ul className="list-disc space-y-1 pl-5 text-xs leading-relaxed text-muted-foreground">
        <li>코드 서명을 하지 않은 설치 파일이라 위 경고가 나옵니다.</li>
        <li>창을 닫아도 알림 영역(트레이)에 남아 알림을 계속 받습니다. 새 버전은 앱이 자동으로 받습니다.</li>
      </ul>
    </section>
  );

  return (
    <div className="min-h-screen bg-gradient-to-br from-slate-50 via-blue-50 to-indigo-50 p-4">
      <div className="relative mx-auto max-w-xl py-8">
        <Card className="overflow-hidden rounded-3xl border-0 shadow-2xl">
          <div className="bg-gradient-to-r from-[#667eea] to-[#764ba2] px-6 py-10 text-center text-white">
            <div className="mx-auto mb-3 flex h-16 w-16 items-center justify-center rounded-2xl bg-white/20 backdrop-blur-sm">
              <Laptop className="h-8 w-8" />
            </div>
            <h1 className="text-2xl font-bold tracking-tight">HCMS 데스크탑 앱</h1>
            <p className="mt-1 text-sm text-white/80">macOS · Windows · 알림을 받고 연동 사이트를 바로 엽니다</p>
          </div>

          <CardContent className="space-y-8 p-6">{isWindows ? [windows, mac] : [mac, windows]}</CardContent>
        </Card>
      </div>
    </div>
  );
}
