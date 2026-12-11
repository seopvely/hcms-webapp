// FastAPI 입력 검증 오류(422)의 detail 은 문자열이 아니라 객체 배열이다. 화면들은 detail 을 그대로 그리므로
// (React 는 객체를 그리면 화면 전체가 죽는다) axios 응답 단계에서 안내 문장으로 바꾼다.
const FIELD_LABELS: Record<string, string> = {
  issue_date: "작성일자", supplier_name: "공급자 상호", buyer_name: "공급받는자 상호", item: "품목", expense_category: "비용분류",
  title: "제목", content: "내용", name: "이름", email: "이메일", password: "비밀번호", phone: "연락처",
};

type ValidationItem = { loc?: unknown; msg?: unknown };

export function validationMessage(items: unknown[]): string {
  const labels = new Set<string>();
  for (const it of items as (ValidationItem | null)[]) {
    // 서버 검증기가 직접 쓴 한글 문장이 있으면 그걸 보여 준다
    const msg = typeof it?.msg === "string" ? it.msg.replace(/^Value error, /, "") : "";
    if (/[가-힣]/.test(msg)) return msg;
    const key = Array.isArray(it?.loc) ? it.loc[it.loc.length - 1] : undefined;
    if (typeof key === "string" && FIELD_LABELS[key]) labels.add(FIELD_LABELS[key]);
  }
  return labels.size ? `입력값을 확인해주세요: ${[...labels].join(", ")}` : "입력값을 확인해주세요. 빠진 필수 항목이 있을 수 있습니다.";
}

/** axios 오류의 detail 이 배열이면 문장으로 바꾼다(error 를 직접 고친다). */
export function normalizeErrorDetail(error: unknown): void {
  const data = (error as { response?: { data?: { detail?: unknown } } } | null)?.response?.data;
  if (data && typeof data === "object" && Array.isArray(data.detail)) data.detail = validationMessage(data.detail);
}
