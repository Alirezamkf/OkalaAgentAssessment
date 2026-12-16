"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { authenticatedApiRequest } from "@/lib/staffAuth";

type LinkStatus = "loading" | "linked" | "unlinked" | "error";
type ChallengeDiagnostic = {
  httpStatus: number;
  exists: boolean | null;
  ttlSeconds: number | null;
  error: string | null;
};

export default function HrTelegramPage() {
  const [status, setStatus] = useState<LinkStatus>("loading");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [correlationId, setCorrelationId] = useState("");
  const [diagnostic, setDiagnostic] = useState<ChallengeDiagnostic | null>(null);
  const [diagnosticBusy, setDiagnosticBusy] = useState(false);

  const refresh = useCallback(async () => {
    try {
      const response = await authenticatedApiRequest("/api/v1/telegram/link", {
        cache: "no-store",
      });
      if (!response.ok) throw new Error("status");
      const payload = (await response.json()) as { linked?: boolean };
      setStatus(payload.linked ? "linked" : "unlinked");
    } catch {
      setStatus("error");
    }
  }, []);

  useEffect(() => {
    let active = true;
    authenticatedApiRequest("/api/v1/telegram/link", { cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) throw new Error("status");
        return (await response.json()) as { linked?: boolean };
      })
      .then((payload) => {
        if (active) setStatus(payload.linked ? "linked" : "unlinked");
      })
      .catch(() => {
        if (active) setStatus("error");
      });
    return () => {
      active = false;
    };
  }, []);

  async function confirmLink(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setMessage("");
    try {
      const response = await authenticatedApiRequest("/api/v1/telegram/confirm", {
        method: "POST",
        headers: { "Content-Type": "application/json", ...(correlationId ? { "X-Correlation-ID": correlationId } : {}) },
        body: JSON.stringify({ code }),
      });
      if (!response.ok) {
        if (response.status === 401) {
          setMessage("نشست HR منقضی یا از دست رفته است؛ دوباره وارد شوید.");
          return;
        }
        setMessage(response.status === 400
          ? "کد نامعتبر یا منقضی شده است. از ربات کد تازه بگیرید."
          : "اتصال انجام نشد. لطفاً دوباره تلاش کنید.");
        return;
      }
      const returnedCorrelationId = response.headers.get("X-Correlation-ID");
      if (returnedCorrelationId) setCorrelationId(returnedCorrelationId);
      setCode("");
      setMessage("حساب تلگرام با موفقیت متصل شد.");
      await refresh();
    } catch {
      setMessage("ارتباط با سرور برقرار نشد.");
    } finally {
      setBusy(false);
    }
  }

  async function checkChallenge() {
    setDiagnosticBusy(true);
    setDiagnostic(null);
    try {
      const response = await authenticatedApiRequest("/api/v1/telegram/diagnostic/challenge", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(correlationId ? { "X-Correlation-ID": correlationId } : {}),
        },
        body: JSON.stringify({ code }),
        cache: "no-store",
      });

      let payload: { exists?: unknown; ttl_seconds?: unknown; detail?: unknown } = {};
      try {
        payload = await response.json();
      } catch {
        // Keep the HTTP status visible when the server does not return JSON.
      }

      const statusError = response.status === 401
        ? "نشست HR معتبر نیست یا منقضی شده است؛ دوباره وارد شوید."
        : response.status === 400
          ? "کد باید دقیقاً شش رقم باشد."
          : response.status === 503
            ? "سرویس تشخیص یا Redis در دسترس نیست؛ بعداً دوباره تلاش کنید."
            : !response.ok
              ? (typeof payload.detail === "string" ? payload.detail : "بررسی کد ناموفق بود.")
              : null;

      setDiagnostic({
        httpStatus: response.status,
        exists: typeof payload.exists === "boolean" ? payload.exists : null,
        ttlSeconds: typeof payload.ttl_seconds === "number" ? payload.ttl_seconds : null,
        error: statusError,
      });
    } catch {
      setDiagnostic({
        httpStatus: 0,
        exists: null,
        ttlSeconds: null,
        error: "ارتباط با سرور برقرار نشد.",
      });
    } finally {
      setDiagnosticBusy(false);
    }
  }

  async function unlink() {
    setBusy(true);
    setMessage("");
    try {
      const response = await authenticatedApiRequest("/api/v1/telegram/link", {
        method: "DELETE",
      });
      if (!response.ok) throw new Error("unlink");
      setMessage("اتصال تلگرام لغو شد.");
      await refresh();
    } catch {
      setMessage("لغو اتصال انجام نشد. دوباره تلاش کنید.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="mx-auto w-full max-w-3xl p-6" dir="rtl">
      <div className="mb-6 flex items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold">اتصال تلگرام به حساب اکالا</h1>
          <p className="mt-2 text-sm text-gray-600">
            ابتدا در ربات Okala دستور /link را بفرستید و کد شش‌رقمی را اینجا وارد کنید.
          </p>
        </div>
        <Link className="text-sm underline" href="/hr/management">بازگشت</Link>
      </div>

      <section className="rounded-xl border border-gray-200 p-5">
        <p className="mb-4" role="status">
          وضعیت: {status === "loading" ? "در حال بررسی..." :
            status === "linked" ? "متصل" :
            status === "unlinked" ? "متصل نیست" : "خطا در دریافت وضعیت"}
        </p>

        {status !== "linked" && (
          <form onSubmit={confirmLink} className="flex flex-col gap-3 sm:flex-row">
            <label className="sr-only" htmlFor="telegram-pairing-code">کد اتصال</label>
            <input
              id="telegram-pairing-code"
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="[0-9]{6}"
              maxLength={6}
              required
              value={code}
              onChange={(event) => setCode(event.target.value.replace(/[^0-9]/g, ""))}
              placeholder="کد شش‌رقمی"
              className="min-w-0 flex-1 rounded-lg border border-gray-300 px-4 py-3"
            />
            <input aria-label="شناسه پیگیری" value={correlationId} onChange={(event) => setCorrelationId(event.target.value.trim())} placeholder="شناسه پیگیری (اختیاری)" className="min-w-0 flex-1 rounded-lg border border-gray-300 px-4 py-3" />
            <button
              type="submit"
              disabled={busy || code.length !== 6}
              className="rounded-lg bg-slate-900 px-5 py-3 text-white disabled:opacity-50"
            >
              {busy ? "در حال انجام..." : "تأیید اتصال"}
            </button>
            <button
              type="button"
              onClick={() => void checkChallenge()}
              disabled={busy || diagnosticBusy || code.length !== 6}
              className="rounded-lg border border-slate-400 px-5 py-3 text-slate-800 disabled:opacity-50"
            >
              {diagnosticBusy ? "در حال بررسی..." : "بررسی وضعیت کد"}
            </button>
          </form>
        )}

        {diagnostic && (
          <div className="mt-4 rounded-lg border border-gray-200 bg-gray-50 p-4 text-sm" role="status" aria-live="polite">
            <p>HTTP status: {diagnostic.httpStatus || "بدون پاسخ"}</p>
            <p>exists: {diagnostic.exists === null ? "—" : diagnostic.exists ? "true" : "false"}</p>
            <p>ttl_seconds: {diagnostic.ttlSeconds ?? "—"}</p>
            {diagnostic.error && <p className="mt-2 text-red-700">خطا: {diagnostic.error}</p>}
          </div>
        )}

        {status === "linked" && (
          <button
            type="button"
            onClick={() => void unlink()}
            disabled={busy}
            className="rounded-lg border border-red-300 px-5 py-3 text-red-700 disabled:opacity-50"
          >
            لغو اتصال تلگرام
          </button>
        )}
        {message && <p className="mt-4 text-sm" role="status">{message}</p>}
      </section>
      <p className="mt-4 text-xs text-gray-500">
        کد اتصال پنج دقیقه اعتبار دارد و فقط یک‌بار قابل استفاده است. رمز عبور خود را در تلگرام ارسال نکنید.
      </p>
    </main>
  );
}
