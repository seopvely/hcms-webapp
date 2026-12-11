"use client";

import { useState, useEffect, Suspense } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useForm, useWatch } from "react-hook-form";
import { z } from "zod";
import { zodResolver } from "@hookform/resolvers/zod";
import { Building2, User, Lock, Eye, EyeOff, Loader2, Smartphone, ShieldCheck } from "lucide-react";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { cn } from "@/lib/utils";
import { useAuthStore } from "@/store/auth-store";
import axios from "axios";
import api from "@/lib/axios";
import { safeStaffNext } from "@/lib/staff-api";
import { requestAndRegisterPushToken } from "@/hooks/use-push-notifications";

const loginSchema = z.object({
  login_id: z.string().min(2, "아이디를 2자 이상 입력해주세요"),
  password: z.string().min(4, "비밀번호를 4자 이상 입력해주세요"),
});

type LoginForm = z.infer<typeof loginSchema>;

function LoginContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { setUser } = useAuthStore();
  const [showPassword, setShowPassword] = useState(false);
  // 2단계 인증 실패·만료로 돌아온 경우 사유를 보여준다
  const [error, setError] = useState(() => searchParams.get("reason") || "");
  const [platform, setPlatform] = useState<"ios" | "android" | "desktop">("desktop");
  // 이미 로그인된 상태인지 확인하는 동안은 폼 대신 스피너를 보여준다
  const [checkingSession, setCheckingSession] = useState(true);
  // 직원(이메일 아이디)은 기본으로 비밀번호 없이 인증앱 코드만 입력한다. 인증앱 미등록이면 비밀번호로 전환.
  const [staffPasswordLogin, setStaffPasswordLogin] = useState(false);
  const [otpCode, setOtpCode] = useState("");
  const [otpSubmitting, setOtpSubmitting] = useState(false);

  // 이미 로그인한 채로 /login 에 오면 직원은 /managed, 고객은 /dashboard 로 보낸다.
  // 직원 세션은 httpOnly 쿠키라 서버에 물어본다(staffApi 는 401 이면 /login 으로 보내므로 쓰지 않는다).
  useEffect(() => {
    let cancelled = false;
    axios
      .get(`${process.env.NEXT_PUBLIC_API_URL ?? ""}/managed/me`, { withCredentials: true })
      .then(() => {
        if (!cancelled) router.replace(safeStaffNext(searchParams.get("next")));
      })
      .catch(() => {
        if (cancelled) return;
        if (localStorage.getItem("access_token")) {
          router.replace("/dashboard");
        } else {
          setCheckingSession(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [router, searchParams]);

  useEffect(() => {
    const userAgent = navigator.userAgent;
    if (/iPhone|iPad|iPod/i.test(userAgent)) {
      setPlatform("ios");
    } else if (/Android/i.test(userAgent)) {
      setPlatform("android");
    } else {
      setPlatform("desktop");
    }
  }, []);

  const {
    register,
    handleSubmit,
    control,
    trigger,
    getValues,
    formState: { errors, isSubmitting },
  } = useForm<LoginForm>({
    resolver: zodResolver(loginSchema),
  });
  const isStaffId = (useWatch({ control, name: "login_id" }) ?? "").includes("@");
  const otpMode = isStaffId && !staffPasswordLogin;

  const onOtpSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!(await trigger("login_id"))) return;
    try {
      setError("");
      setOtpSubmitting(true);
      await api.post("/auth/staff/otp-login", { login_id: getValues("login_id"), code: otpCode }, { withCredentials: true });
      router.push(safeStaffNext(searchParams.get("next")));
    } catch (err: unknown) {
      const error = err as { response?: { data?: { detail?: string } } };
      setError(error.response?.data?.detail || "로그인에 실패했습니다. 다시 시도해주세요.");
      setOtpCode("");
      setOtpSubmitting(false);
    }
  };

  const onSubmit = async (data: LoginForm) => {
    try {
      setError("");
      // 계정(아이디+비밀번호)만으로 로그인한다. site_key 로 회사를 제한하지 않는다.
      const response = await api.post("/auth/login", data, { withCredentials: true });

      // 직원(이메일 아이디): 세션은 httpOnly 쿠키로 받는다. 2단계 인증 대상이면 코드 입력으로.
      if (response.data.kind === "staff") {
        const next = safeStaffNext(searchParams.get("next"));
        if (response.data.mfa_required) {
          router.push(`/login/2fa?next=${encodeURIComponent(next)}`);
        } else if (response.data.mfa_setup_recommended) {
          router.push(`/managed/mfa-setup?next=${encodeURIComponent(next)}`);
        } else {
          router.push(next);
        }
        return;
      }

      const { access_token, refresh_token, user, is_first_login } = response.data;

      if (is_first_login) {
        // 최초 로그인: 토큰을 임시 저장하고 비밀번호 변경 페이지로 이동
        localStorage.setItem("access_token", access_token);
        localStorage.setItem("refresh_token", refresh_token);
        router.push("/change-password");
        return;
      }

      localStorage.setItem("access_token", access_token);
      localStorage.setItem("refresh_token", refresh_token);
      setUser(user);
      requestAndRegisterPushToken();
      router.push("/dashboard");
    } catch (err: unknown) {
      const error = err as { response?: { data?: { detail?: string } } };
      setError(
        error.response?.data?.detail ||
          "로그인에 실패했습니다. 다시 시도해주세요."
      );
    }
  };

  if (checkingSession) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-slate-50 via-blue-50 to-indigo-50">
        <Loader2 className="h-8 w-8 animate-spin text-indigo-600" />
      </div>
    );
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-slate-50 via-blue-50 to-indigo-50 p-4">
      <div className="absolute inset-0 overflow-hidden pointer-events-none">
        <div className="absolute -top-40 -right-40 h-80 w-80 rounded-full bg-blue-200/30 blur-3xl" />
        <div className="absolute -bottom-40 -left-40 h-80 w-80 rounded-full bg-indigo-200/30 blur-3xl" />
      </div>

      <Card className="relative w-full max-w-md overflow-hidden rounded-3xl border-0 shadow-2xl animate-in fade-in slide-in-from-bottom-6 duration-500">
        <div className="bg-gradient-to-r from-[#667eea] to-[#764ba2] px-6 py-10 text-center text-white">
          <div className="mx-auto mb-3 flex h-16 w-16 items-center justify-center rounded-2xl bg-white/20 backdrop-blur-sm">
            <Building2 className="h-8 w-8" />
          </div>
          <h1 className="text-2xl font-bold tracking-tight">HCMS</h1>
          <p className="mt-1 text-sm text-white/80">고객 포털</p>
        </div>

        <CardContent className="p-6">
          <form onSubmit={otpMode ? onOtpSubmit : handleSubmit(onSubmit)} className="space-y-4">
            {error && (
              <div className="rounded-xl bg-red-50 border border-red-200 px-4 py-3 text-sm text-red-600 animate-in fade-in duration-200">
                {error}
              </div>
            )}

            <div className="space-y-2">
              <label className="text-sm font-medium text-foreground">
                아이디
              </label>
              <div className="relative">
                <User className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
                <Input
                  {...register("login_id")}
                  placeholder="아이디를 입력하세요"
                  className="pl-10 h-12 rounded-xl"
                />
              </div>
              {errors.login_id && (
                <p className="text-xs text-red-500">
                  {errors.login_id.message}
                </p>
              )}
            </div>

            {otpMode ? (
              <div className="space-y-2">
                <label className="text-sm font-medium text-foreground">
                  인증 코드
                </label>
                <div className="relative">
                  <ShieldCheck className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
                  <Input
                    value={otpCode}
                    onChange={(e) => setOtpCode(e.target.value.replace(/\D/g, "").slice(0, 6))}
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    placeholder="인증앱의 6자리 코드"
                    className="pl-10 h-12 rounded-xl font-mono tracking-widest"
                  />
                </div>
                <button
                  type="button"
                  onClick={() => setStaffPasswordLogin(true)}
                  className="text-xs text-muted-foreground hover:text-foreground hover:underline"
                >
                  인증앱을 아직 등록하지 않았다면 비밀번호로 로그인
                </button>
              </div>
            ) : (
              <>
              <div className="space-y-2">
                <label className="text-sm font-medium text-foreground">
                  비밀번호
                </label>
                <div className="relative">
                  <Lock className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
                  <Input
                    {...register("password")}
                    type={showPassword ? "text" : "password"}
                    placeholder="비밀번호를 입력하세요"
                    className="pl-10 pr-10 h-12 rounded-xl"
                  />
                  <button
                    type="button"
                    onClick={() => setShowPassword(!showPassword)}
                    className="absolute right-3 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                  >
                    {showPassword ? (
                      <EyeOff className="h-4 w-4" />
                    ) : (
                      <Eye className="h-4 w-4" />
                    )}
                  </button>
                </div>
                {errors.password && (
                  <p className="text-xs text-red-500">
                    {errors.password.message}
                  </p>
                )}
              </div>
                {staffPasswordLogin && isStaffId && (
                  <button
                    type="button"
                    onClick={() => setStaffPasswordLogin(false)}
                    className="text-xs text-muted-foreground hover:text-foreground hover:underline"
                  >
                    인증 코드로 로그인
                  </button>
                )}
              </>
            )}

            <Button
              type="submit"
              disabled={otpMode ? otpSubmitting || otpCode.length !== 6 : isSubmitting}
              className={cn(
                "w-full h-12 rounded-xl text-base font-semibold",
                "bg-gradient-to-r from-[#667eea] to-[#764ba2] hover:from-[#5a6fd6] hover:to-[#6a4192]",
                "shadow-lg shadow-indigo-500/25 transition-all hover:shadow-xl hover:shadow-indigo-500/30"
              )}
            >
              {isSubmitting || otpSubmitting ? (
                <Loader2 className="h-5 w-5 animate-spin" />
              ) : (
                "로그인"
              )}
            </Button>
          </form>

          {/* Mobile App Download Section */}
          <div className="mt-4">
            <div className="relative">
              <div className="absolute inset-0 flex items-center">
                <div className="w-full border-t border-gray-200" />
              </div>
              <div className="relative flex justify-center text-xs">
                <span className="bg-white px-2 text-muted-foreground">앱 다운로드</span>
              </div>
            </div>

            <div className="mt-4 flex justify-center gap-2">
              {platform === "ios" && (
                <a
                  href="https://apps.apple.com/kr/app/hankyeul-cms/id6759609176"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-2 px-4 py-2 rounded-xl border border-gray-200 text-sm text-muted-foreground hover:text-foreground hover:border-indigo-300 hover:bg-indigo-50/50 transition-all"
                >
                  <Smartphone className="h-4 w-4" />
                  <span>App Store에서 다운로드</span>
                </a>
              )}

              {platform === "android" && (
                <a
                  href="https://play.google.com/store/apps/details?id=com.hcms2.app"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-2 px-4 py-2 rounded-xl border border-gray-200 text-sm text-muted-foreground hover:text-foreground hover:border-indigo-300 hover:bg-indigo-50/50 transition-all"
                >
                  <Smartphone className="h-4 w-4" />
                  <span>Google Play에서 다운로드</span>
                </a>
              )}

              {platform === "desktop" && (
                <>
                  <a
                    href="https://apps.apple.com/kr/app/hankyeul-cms/id6759609176"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-2 px-3 py-2 rounded-xl border border-gray-200 text-xs text-muted-foreground hover:text-foreground hover:border-indigo-300 hover:bg-indigo-50/50 transition-all"
                  >
                    <Smartphone className="h-3.5 w-3.5" />
                    <span>App Store</span>
                  </a>
                  <a
                    href="https://play.google.com/store/apps/details?id=com.hcms2.app"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inline-flex items-center gap-2 px-3 py-2 rounded-xl border border-gray-200 text-xs text-muted-foreground hover:text-foreground hover:border-indigo-300 hover:bg-indigo-50/50 transition-all"
                  >
                    <Smartphone className="h-3.5 w-3.5" />
                    <span>Google Play</span>
                  </a>
                </>
              )}
            </div>
          </div>

          <div className="mt-6 text-center">
            <div className="flex items-center justify-center gap-2 text-xs">
              <Link href="/terms" className="text-muted-foreground hover:text-foreground hover:underline transition-colors">
                이용약관
              </Link>
              <span className="text-muted-foreground">|</span>
              <Link href="/privacy" className="text-muted-foreground hover:text-foreground hover:underline transition-colors">
                개인정보처리방침
              </Link>
            </div>
            <p className="mt-2 text-xs text-muted-foreground">
              문의사항이 있으시면 관리자에게 연락해주세요.
            </p>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}

export default function LoginPage() {
  return (
    <Suspense fallback={
      <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-slate-50 via-blue-50 to-indigo-50">
        <Loader2 className="h-8 w-8 animate-spin text-indigo-600" />
      </div>
    }>
      <LoginContent />
    </Suspense>
  );
}

