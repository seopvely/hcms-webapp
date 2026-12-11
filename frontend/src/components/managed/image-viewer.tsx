"use client";
import { useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { Download, Loader2, X } from "lucide-react";
import { downloadBlob } from "@/lib/download";

// HEIC 는 아이폰 밖 브라우저가 못 그려서 빼고 예전처럼 내려받게 둔다
export const isImageFile = (name: string) => /\.(jpe?g|png|gif|webp|bmp)$/i.test(name);

const API = `${process.env.NEXT_PUBLIC_API_URL ?? "/api"}/managed/`;
const NOT_FILE = /\/(pdf|ics|google-calendar)(\?|$)|\.zip(\?|$)/; // 이미지일 리 없는 직원 API 링크
const HAS_EXT = /\.[a-z0-9]{2,5}$/i;
const VIEWABLE = /^image\/(jpeg|png|gif|webp|bmp)/;

/**
 * 직원 화면 전체의 첨부 링크(`/api/managed/...`) 클릭을 한곳에서 받아 이미지면 ImageViewer 로 연다(layout 에 한 번 둔다).
 * 파일명(data-name → title → 링크 글자)이 이미지 확장자면 바로, 다른 확장자면 원래대로 내려받고,
 * 파일명이 없는 링크("첨부"·"사업자등록증" 등)는 응답 머리의 Content-Type 만 보고(본문은 끊음) 정한다.
 * 뷰어를 거치지 않으려면 링크에 download 또는 data-no-viewer 를 단다.
 */
export function StaffImageLinks() {
  const [viewing, setViewing] = useState<{ src: string; name: string } | null>(null);
  const close = useCallback(() => setViewing(null), []);
  useEffect(() => {
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = (e.target as Element | null)?.closest?.("a");
      if (!a || a.hasAttribute("download") || a.dataset.noViewer !== undefined) return;
      const href = a.getAttribute("href") ?? "";
      if (!href.startsWith(API) || NOT_FILE.test(href)) return;
      const name = (a.dataset.name || a.title || a.textContent || "").trim();
      if (isImageFile(name)) {
        e.preventDefault();
        setViewing({ src: href, name });
        return;
      }
      if (HAS_EXT.test(name) || a.target === "_blank") return;
      e.preventDefault();
      const ctl = new AbortController();
      fetch(href, { credentials: "same-origin", signal: ctl.signal })
        .then((r) => {
          const type = r.headers.get("content-type") ?? "";
          ctl.abort();
          if (r.ok && VIEWABLE.test(type)) setViewing({ src: href, name: name || "첨부 이미지" });
          else window.location.href = href;
        })
        .catch(() => { window.location.href = href; });
    };
    document.addEventListener("click", onClick);
    return () => document.removeEventListener("click", onClick);
  }, []);
  return viewing ? <ImageViewer src={viewing.src} name={viewing.name} onClose={close} /> : null;
}

/**
 * 첨부 이미지 화면 안 보기. 다운로드 링크(Content-Disposition: attachment)를 그대로 열면 아이폰 앱이 자체 미리보기로 띄우는데,
 * 그 화면의 닫기(X)가 상태바·헤더에 걸려 눌리지 않는다 → 이미지는 여기서 보여 주고, 닫기는 safe-area 아래에 둔다.
 * 다운로드는 링크로 열지 않고 받아서 downloadBlob 으로 넘긴다(앱은 공유 시트, 브라우저는 a[download]) — 같은 미리보기로 가지 않는다.
 * PageTransition 의 transform 안에서도 화면 전체를 덮도록 body 로 portal 한다.
 */
export function ImageViewer({ src, name, onClose }: { src: string; name: string; onClose: () => void }) {
  const [saving, setSaving] = useState(false);
  const save = async () => {
    setSaving(true);
    try {
      const r = await fetch(src, { credentials: "same-origin" });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const blob = await r.blob();
      const ext = blob.type.split("/")[1]?.replace("jpeg", "jpg");
      await downloadBlob(blob, HAS_EXT.test(name) || !ext ? name : `${name}.${ext}`);
    } catch (e) {
      window.alert(e instanceof Error && !e.message.startsWith("HTTP") ? e.message : "이미지를 내려받지 못했습니다.");
    } finally {
      setSaving(false);
    }
  };
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    window.addEventListener("keydown", onKey);
    return () => { document.body.style.overflow = overflow; window.removeEventListener("keydown", onKey); };
  }, [onClose]);
  return createPortal(
    <div role="dialog" aria-modal="true" aria-label={name} className="fixed inset-0 z-[90] flex flex-col bg-black/90" onClick={onClose}>
      <div className="flex shrink-0 items-center gap-2 px-3 pb-2 pt-[calc(0.75rem+env(safe-area-inset-top))] text-white" onClick={(e) => e.stopPropagation()}>
        <p className="min-w-0 flex-1 truncate text-sm">{name}</p>
        <button type="button" onClick={save} disabled={saving} className="flex h-11 w-11 items-center justify-center rounded-full bg-white/20 disabled:opacity-60" title="다운로드" aria-label="다운로드">
          {saving ? <Loader2 className="h-5 w-5 animate-spin" /> : <Download className="h-5 w-5" />}
        </button>
        <button type="button" onClick={onClose} className="flex h-11 w-11 items-center justify-center rounded-full bg-white/20" title="닫기" aria-label="닫기"><X className="h-6 w-6" /></button>
      </div>
      <div className="flex min-h-0 flex-1 items-center justify-center p-3 pb-[calc(0.75rem+env(safe-area-inset-bottom))]">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={src} alt={name} className="max-h-full max-w-full object-contain" onClick={(e) => e.stopPropagation()} />
      </div>
    </div>,
    document.body,
  );
}
