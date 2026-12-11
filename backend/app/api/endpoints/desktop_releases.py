"""HCMS 데스크탑 앱(macOS·Windows) 설치·업데이트 파일 제공 — 로그인 없이 연다.

- GET /api/public/desktop/releases: /desktop/download 페이지가 부르는 최신 설치 파일(Apple 칩·Intel 칩 DMG, Windows exe 각 1개, 없으면 null)
- GET /api/public/desktop/files/<이름>: DESKTOP_RELEASE_DIR 의 DMG·zip·exe·blockmap·latest-mac.yml·latest.yml(Windows).
  자동 업데이트(electron-updater generic)의 HCMS_UPDATE_URL 도 이 주소(/api/public/desktop/files)를 쓴다.
  HEAD 도 받는다(링크 점검·다운로드 도구가 먼저 크기를 본다).
파일은 서버에 직접 복사해 올린다(업로드 API 없음). 파일 이름 규칙 밖이거나 폴더 밖은 열지 않는다.
"""
import os
import re
from secrets import token_hex

import anyio
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.core.config import settings

router = APIRouter(prefix="/public/desktop", tags=["desktop-releases"])

_NAME = re.compile(r"^(latest(-mac)?\.yml|HCMS-[0-9A-Za-z.\-]+\.(dmg|zip|exe|zip\.blockmap|dmg\.blockmap|exe\.blockmap))$")
_DMG = re.compile(r"^HCMS-(?P<version>\d+(?:\.\d+)*)(?:[-.][0-9A-Za-z.]+)?-(?P<arch>arm64|x64)(?:-[0-9A-Za-z.]+)?\.dmg$")
_EXE = re.compile(r"^HCMS-Setup-(?P<version>\d+(?:\.\d+)*)\.exe$")  # Windows 는 칩 구분 없이 한 파일
_MEDIA_TYPES = {".dmg": "application/x-apple-diskimage", ".zip": "application/zip", ".exe": "application/vnd.microsoft.portable-executable",
                ".yml": "text/yaml",
                ".blockmap": "application/octet-stream"}


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


@router.get("/releases")
def releases():
    """칩별 최신 DMG + Windows 최신 exe. 브라우저는 Mac 칩 종류를 정확히 알려주지 않아 페이지가 두 버튼을 다 보여 준다."""
    latest: dict[str, dict] = {}
    try:
        names = os.listdir(settings.DESKTOP_RELEASE_DIR)
    except FileNotFoundError:
        names = []
    for name in names:
        m = _DMG.match(name)
        key = m["arch"] if m else "win"
        m = m or _EXE.match(name)
        if not m:
            continue
        cur = latest.get(key)
        if cur and _version_key(cur["version"]) >= _version_key(m["version"]):
            continue
        path = os.path.join(settings.DESKTOP_RELEASE_DIR, name)
        latest[key] = {"name": name, "version": m["version"], "size": os.path.getsize(path),
                             "url": f"/api/public/desktop/files/{name}"}
    return {"arm64": latest.get("arm64"), "x64": latest.get("x64"), "win": latest.get("win")}


class _FileResponse(FileResponse):
    """여러 구간 Range 응답을 규격(RFC 9110 §14.6)대로 보낸다.

    Starlette 0.50 은 multipart 경계를 Content-Range 헤더에 넣고 Content-Type 은 원래 형식 그대로 두며,
    Content-Length 를 실제 본문보다 크게 알린다 → electron-updater 가 차등 다운로드를 포기하고 전체 파일을 받는다
    (데스크탑 앱 요청 2026-10-28). 한 구간 응답은 Starlette 그대로 쓴다."""

    async def _handle_multiple_ranges(self, send, ranges, file_size, send_header_only) -> None:
        boundary = token_hex(13)
        part_type = self.headers["content-type"]
        heads = [(f"--{boundary}\r\nContent-Type: {part_type}\r\n"
                  f"Content-Range: bytes {start}-{end - 1}/{file_size}\r\n\r\n").encode("latin-1")
                 for start, end in ranges]
        tail = f"\r\n--{boundary}--\r\n".encode("latin-1")
        # 구간 사이 CRLF(n-1개) + 각 구간 머리·내용 + 끝 경계
        length = sum(len(h) + end - start for h, (start, end) in zip(heads, ranges)) + 2 * (len(ranges) - 1) + len(tail)
        if "content-range" in self.headers:
            del self.headers["content-range"]
        self.headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        self.headers["content-length"] = str(length)
        await send({"type": "http.response.start", "status": 206, "headers": self.raw_headers})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        async with await anyio.open_file(self.path, mode="rb") as f:
            for i, (head, (start, end)) in enumerate(zip(heads, ranges)):
                await send({"type": "http.response.body", "body": (b"\r\n" if i else b"") + head, "more_body": True})
                await f.seek(start)
                while start < end:
                    chunk = await f.read(min(self.chunk_size, end - start))
                    if not chunk:  # 파일이 줄었다 — 알린 길이를 못 채우므로 끊는다
                        raise RuntimeError("desktop release file shrank during range response")
                    start += len(chunk)
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": tail, "more_body": False})


@router.api_route("/files/{name}", methods=["GET", "HEAD"])
def file(name: str):
    if not _NAME.match(name):
        raise HTTPException(404, "파일이 없습니다.")
    root = os.path.realpath(settings.DESKTOP_RELEASE_DIR)
    path = os.path.realpath(os.path.join(root, name))
    if os.path.dirname(path) != root or not os.path.isfile(path):
        raise HTTPException(404, "파일이 없습니다.")
    ext = ".blockmap" if name.endswith(".blockmap") else os.path.splitext(name)[1]
    # latest-mac.yml·latest.yml 은 바뀌므로 캐시하지 않는다(업데이트 확인이 옛 버전을 보지 않도록)
    headers = {"Cache-Control": "no-cache"} if ext == ".yml" else None
    return _FileResponse(path, media_type=_MEDIA_TYPES[ext], headers=headers,
                        filename=name if ext in (".dmg", ".exe") else None)
