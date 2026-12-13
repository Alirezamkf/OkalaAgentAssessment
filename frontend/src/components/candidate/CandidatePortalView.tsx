import React, { useEffect, useMemo, useState } from 'react';
import Image from 'next/image';
import okalaLogo from '../../app/okala-logo.svg';
import { useApp } from '../../context/AppContext';
import type { ExamAttempt } from '../../types';
import { formatTimeCountdownFa, toFa } from '../../utils/persian';
import '@/styles/candidate/portal.css';

type CandidateLoginPreview =
  | 'both'
  | 'phone_only'
  | 'email_only'
  | 'validation_error'
  | 'lockout'
  | 'expired'
  | 'cancelled'
  | 'unsupported_browser';

type CandidateStep = 'login' | 'consent' | 'equipment' | 'exam' | 'submitted';

export const CandidatePortalView: React.FC = () => {
  const {
    assignments,
    templates,
    activeCandidateToken,
    submitCandidateAttempt,
    navigate,
    showToast,
  } = useApp();

  const activeAssignment = useMemo(
    () =>
      assignments.find((a) => a.inviteToken === activeCandidateToken) ??
      assignments.find((a) => a.status === 'pending') ??
      assignments[0],
    [assignments, activeCandidateToken],
  );

  const activeTemplate = useMemo(
    () => templates.find((t) => t.id === activeAssignment?.templateId) ?? templates[2] ?? templates[0],
    [templates, activeAssignment],
  );

  const [step, setStep] = useState<CandidateStep>('login');
  const [loginMode, setLoginMode] = useState<CandidateLoginPreview>('both');
  const [phone, setPhone] = useState('09123456789');
  const [email, setEmail] = useState(activeAssignment?.contact ?? 'amir.rezaei@example.com');
  const [previousAssignment, setPreviousAssignment] = useState(activeAssignment);
  if (activeAssignment !== previousAssignment) {
    setPreviousAssignment(activeAssignment);
    if (activeAssignment?.contact && activeAssignment.contact.includes('@')) {
      setEmail(activeAssignment.contact);
    }
  }
  const [lockSeconds, setLockSeconds] = useState(54);
  const [consentAgreed, setConsentAgreed] = useState(true);

  // Equipment Check State
  const [camReady, setCamReady] = useState(true);
  const [micReady, setMicReady] = useState(true);
  const [screenReady, setScreenReady] = useState(false);

  // Exam Runner State
  const examDurationSeconds =
    (activeAssignment?.durationMinutes ?? activeTemplate?.durationMinutes ?? 25) * 60;
  const [examSecondsLeft, setExamSecondsLeft] = useState(examDurationSeconds);
  const [examTimerSource, setExamTimerSource] = useState({ step, activeAssignment, activeTemplate });
  if (
    examTimerSource.step !== step ||
    examTimerSource.activeAssignment !== activeAssignment ||
    examTimerSource.activeTemplate !== activeTemplate
  ) {
    setExamTimerSource({ step, activeAssignment, activeTemplate });
    if (step === 'exam') setExamSecondsLeft(examDurationSeconds);
  }
  const [currentQIdx, setCurrentQIdx] = useState(0);
  const [answers, setAnswers] = useState<Record<string, string[]>>({});
  const [tabExitCount, setTabExitCount] = useState(0);
  const [copyCount, setCopyCount] = useState(0);
  const [submittedAttempt, setSubmittedAttempt] = useState<ExamAttempt | null>(null);

  useEffect(() => {
    if (loginMode !== 'lockout') return;
    const id = window.setInterval(() => {
      setLockSeconds((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);
    return () => window.clearInterval(id);
  }, [loginMode]);

  useEffect(() => {
    if (step !== 'exam') return;
    const id = window.setInterval(() => {
      setExamSecondsLeft((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);

    const handleVis = () => {
      if (document.hidden) {
        setTabExitCount((c) => c + 1);
      }
    };
    const handleCopy = () => {
      setCopyCount((c) => c + 1);
    };
    document.addEventListener('visibilitychange', handleVis);
    document.addEventListener('copy', handleCopy);

    return () => {
      window.clearInterval(id);
      document.removeEventListener('visibilitychange', handleVis);
      document.removeEventListener('copy', handleCopy);
    };
  }, [step]);

  const handleLoginModeChange = (mode: CandidateLoginPreview) => {
    if (mode === 'lockout') setLockSeconds(54);
    setLoginMode(mode);
  };

  const handleLoginSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (loginMode === 'lockout' && lockSeconds > 0) return;
    if (loginMode !== 'phone_only' && !email.includes('@')) {
      setLoginMode('validation_error');
      return;
    }
    if (loginMode !== 'email_only' && phone.trim().length < 10) {
      setLoginMode('validation_error');
      return;
    }
    setStep('consent');
  };

  const handleFinishExam = () => {
    const questions = activeTemplate?.questions ?? [];
    let earned = 0;
    let maxPts = 0;
    questions.forEach((q) => {
      maxPts += q.points;
      const chosen = answers[q.id] ?? [];
      const correctIds = q.options.filter((o) => o.isCorrect).map((o) => o.id);
      const isMatch =
        chosen.length === correctIds.length && chosen.every((id) => correctIds.includes(id));
      if (isMatch) earned += q.points;
    });
    const score = maxPts > 0 ? Math.round((earned / maxPts) * 100) : 85;
    const totalDur = activeAssignment?.durationMinutes ?? activeTemplate?.durationMinutes ?? 25;
    const elapsedMin = Math.max(1, Math.round((totalDur * 60 - examSecondsLeft) / 60));

    const attempt = submitCandidateAttempt({
      assignmentToken: activeAssignment?.inviteToken,
      candidateName: activeAssignment?.candidateName ?? 'داوطلب مهمان',
      templateId: activeTemplate?.id ?? 'react',
      score,
      durationMinutes: elapsedMin,
      tabExitCount,
      copyCount,
    });
    setSubmittedAttempt(attempt);
    setStep('submitted');
  };

  const renderStepper = (currentIndex: 1 | 2 | 3 | 4) => {
    const steps = [
      { idx: 1, label: 'احراز هویت' },
      { idx: 2, label: 'رضایت‌نامه' },
      { idx: 3, label: 'بررسی تجهیزات' },
      { idx: 4, label: 'آزمون آنلاین' },
    ];
    return (
      <div className="w-full max-w-3xl mx-auto mb-8">
        <div className="grid grid-cols-4 gap-2 sm:gap-4">
          {steps.map((s) => {
            const done = s.idx < currentIndex;
            const active = s.idx === currentIndex;
            return (
              <div key={s.idx} className="flex flex-col items-center text-center gap-1.5">
                <div
                  className={`w-8 h-8 rounded-full flex items-center justify-center text-[12px] font-bold transition-colors ${
                    done
                      ? 'bg-success text-white'
                      : active
                        ? 'bg-primary text-white ring-4 ring-primary/15'
                        : 'bg-white border border-border-hairline text-text-muted'
                  }`}
                >
                  {done ? (
                    <span className="material-symbols-outlined text-[16px]">check</span>
                  ) : (
                    toFa(s.idx)
                  )}
                </div>
                <span
                  className={`text-[11.5px] font-bold ${
                    active ? 'text-text-main' : done ? 'text-success' : 'text-text-muted'
                  }`}
                >
                  {s.label}
                </span>
              </div>
            );
          })}
        </div>
      </div>
    );
  };

  return (
    <div className="candidate-portal min-h-screen bg-surface text-text-main flex flex-col">
      {/* Top Portal Bar */}
      <header className="candidate-header h-16 bg-surface-card border-b border-border-hairline px-4 sm:px-8 flex items-center justify-between">
        <div className="flex items-center gap-3">
          <Image
            src={okalaLogo}
            alt="اکالا"
            width={76}
            height={48}
            priority
            className="candidate-brand-logo"
          />
          <div>
            <span className="text-[14.5px] font-extrabold text-text-main block leading-tight">
              پورتال آزمون آنلاین اکالا
            </span>
            <span className="text-[11px] text-text-muted">
              {activeAssignment?.templateTitle ?? activeTemplate?.title}
            </span>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          {step === 'exam' && (
            <div className="px-3.5 py-1.5 rounded-xl bg-primary-light border border-primary/20 text-primary font-extrabold text-[14px] tabular-nums flex items-center gap-1.5">
              <span className="material-symbols-outlined text-[18px]">timer</span>
              <span>{formatTimeCountdownFa(examSecondsLeft)}</span>
            </div>
          )}
          <button
            type="button"
            onClick={() => navigate('hr-exam', { hrExamSection: 'candidates' })}
            className="h-9 px-3 rounded-lg border border-border-hairline bg-surface hover:bg-white text-[12px] font-semibold text-text-secondary whitespace-nowrap"
          >
            خروج به پنل HR
          </button>
        </div>
      </header>

      <main className="candidate-main flex-1 w-full max-w-4xl mx-auto px-4 sm:px-6 py-8">
        {/* STEP 1: CANDIDATE LOGIN (8 States) */}
        {step === 'login' && (
          <div className="space-y-5 max-w-lg mx-auto">
            {renderStepper(1)}
            {/* 8-State Preview Bar */}
            <div className="bg-surface-card border border-border-hairline rounded-2xl p-2.5 shadow-xs space-y-2">
              <p className="text-[11px] font-bold text-text-muted px-1">
                پیش‌نمایش ۸ وضعیت ورود داوطلب:
              </p>
              <div className="flex flex-wrap gap-1">
                {(
                  [
                    { id: 'both', label: 'موبایل + ایمیل' },
                    { id: 'phone_only', label: 'فقط موبایل' },
                    { id: 'email_only', label: 'فقط ایمیل' },
                    { id: 'validation_error', label: 'خطای اعتبارسنجی' },
                    { id: 'lockout', label: 'مسدودی ۵۴ ثانیه' },
                    { id: 'expired', label: 'منقضی‌شده' },
                    { id: 'cancelled', label: 'لغوشده' },
                    { id: 'unsupported_browser', label: 'مرورگر نامعتبر' },
                  ] as const
                ).map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => handleLoginModeChange(m.id)}
                    className={`px-2 py-1 rounded-lg text-[11px] font-semibold transition-colors ${
                      loginMode === m.id
                        ? 'candidate-preview-active text-white'
                        : 'bg-surface text-text-secondary hover:text-text-main'
                    }`}
                  >
                    {m.label}
                  </button>
                ))}
              </div>
            </div>

            <div className="bg-surface-card rounded-[20px] border border-border-hairline shadow-lg p-6 sm:p-8">
              {loginMode === 'expired' ? (
                <div className="text-center py-6 space-y-4">
                  <div className="w-16 h-16 rounded-2xl bg-warning-light text-warning flex items-center justify-center mx-auto">
                    <span className="material-symbols-outlined text-[34px]">link_off</span>
                  </div>
                  <h2 className="text-[20px] font-extrabold text-text-main">
                    لینک دعوت آزمون منقضی شده است
                  </h2>
                  <p className="text-[13px] text-text-secondary leading-relaxed">
                    مهلت اعتبار لینک اختصاصی شما به پایان رسیده است. لطفاً برای دریافت لینک جدید با واحد جذب منابع انسانی اکالا تماس بگیرید.
                  </p>
                </div>
              ) : loginMode === 'cancelled' ? (
                <div className="text-center py-6 space-y-4">
                  <div className="w-16 h-16 rounded-2xl candidate-state-error text-error flex items-center justify-center mx-auto">
                    <span className="material-symbols-outlined text-[34px]">block</span>
                  </div>
                  <h2 className="text-[20px] font-extrabold text-text-main">
                    این آزمون لغو شده است
                  </h2>
                  <p className="text-[13px] text-text-secondary leading-relaxed">
                    نشست ارزیابی توسط کارشناس منابع انسانی لغو گردیده و امکان ورود مجدد با این توکن وجود ندارد.
                  </p>
                </div>
              ) : loginMode === 'unsupported_browser' ? (
                <div className="text-center py-6 space-y-4">
                  <div className="w-16 h-16 rounded-2xl bg-info-light text-info flex items-center justify-center mx-auto">
                    <span className="material-symbols-outlined text-[34px]">browser_not_supported</span>
                  </div>
                  <h2 className="text-[20px] font-extrabold text-text-main">
                    مرورگر فعلی پشتیبانی نمی‌شود
                  </h2>
                  <p className="text-[13px] text-text-secondary leading-relaxed">
                    برای دسترسی به وب‌کم، میکروفون و اشتراک‌گذاری صفحه، لطفاً از آخرین نسخه Google Chrome یا Microsoft Edge روی دسکتاپ استفاده نمایید.
                  </p>
                </div>
              ) : (
                <>
                  <div className="text-center mb-6">
                    <span className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full bg-primary-light text-primary text-[11.5px] font-bold mb-3">
                      <span className="material-symbols-outlined text-[15px]">verified_user</span>
                      دعوت‌نامه معتبر: {activeAssignment?.candidateName ?? 'داوطلب گرامی'}
                    </span>
                    <h1 className="text-[22px] font-extrabold text-text-main mb-1">
                      ورود به آزمون تخصصی اکالا
                    </h1>
                    <p className="text-[13px] text-text-secondary">
                      {activeTemplate?.title} • مدت زمان:{' '}
                      {toFa(activeAssignment?.durationMinutes ?? activeTemplate?.durationMinutes ?? 25)}{' '}
                      دقیقه
                    </p>
                  </div>

                  {loginMode === 'lockout' && lockSeconds > 0 && (
                    <div className="candidate-state-warning mb-5 border border-warning/30 rounded-xl p-3.5 text-[12.5px] flex items-center justify-between">
                      <span>تلاش ناموفق بیش از حد؛ زمان انتظار:</span>
                      <span className="font-extrabold text-primary tabular-nums">
                        {formatTimeCountdownFa(lockSeconds)}
                      </span>
                    </div>
                  )}

                  {loginMode === 'validation_error' && (
                    <div className="candidate-state-error mb-5 border border-error/25 rounded-xl p-3.5 text-[12.5px] text-error font-medium">
                      شماره همراه یا ایمیل وارد شده با اطلاعات ثبت‌شده در دعوت‌نامه مطابقت ندارد.
                    </div>
                  )}

                  <form onSubmit={handleLoginSubmit} className="space-y-4">
                    {loginMode !== 'email_only' && (
                      <div>
                        <label className="block text-[12.5px] font-semibold text-text-main mb-1.5">
                          شماره تلفن همراه
                        </label>
                        <input
                          type="tel"
                          dir="ltr"
                          value={phone}
                          onChange={(e) => setPhone(e.target.value)}
                          className="w-full h-11 px-4 rounded-xl border border-border-hairline bg-surface text-left font-mono text-[14px] focus:bg-white focus:outline-none focus:border-primary"
                        />
                      </div>
                    )}

                    {loginMode !== 'phone_only' && (
                      <div>
                        <label className="block text-[12.5px] font-semibold text-text-main mb-1.5">
                          آدرس ایمیل
                        </label>
                        <input
                          type="email"
                          dir="ltr"
                          value={email}
                          onChange={(e) => setEmail(e.target.value)}
                          className="w-full h-11 px-4 rounded-xl border border-border-hairline bg-surface text-left font-mono text-[14px] focus:bg-white focus:outline-none focus:border-primary"
                        />
                      </div>
                    )}

                    <button
                      type="submit"
                      disabled={loginMode === 'lockout' && lockSeconds > 0}
                      className="w-full h-11 rounded-xl bg-primary hover:bg-primary-hover text-white font-bold text-[14px] shadow-sm transition-colors disabled:opacity-50"
                    >
                      تأیید و ورود به مرحله بعد
                    </button>
                  </form>
                </>
              )}
            </div>
          </div>
        )}

        {/* STEP 2: CONSENT */}
        {step === 'consent' && (
          <div>
            {renderStepper(2)}
            <div className="bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-6 sm:p-8 space-y-6">
              <div className="text-center max-w-xl mx-auto">
                <h1 className="text-[22px] font-extrabold text-text-main mb-1.5">
                  رضایت‌نامه شرکت در آزمون و نظارت هوشمند
                </h1>
                <p className="text-[13px] text-text-secondary">
                  لطفاً پیش از بررسی تجهیزات و شروع آزمون، موارد زیر را با دقت مطالعه و تأیید فرمایید.
                </p>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div className="bg-surface rounded-2xl p-5 border border-border-hairline space-y-3">
                  <div className="flex items-center gap-2 text-primary font-bold text-[14px]">
                    <span className="material-symbols-outlined text-[20px]">visibility</span>
                    <span>موارد تحت پایش در طول آزمون</span>
                  </div>
                  <ul className="text-[12.5px] text-text-secondary space-y-2 list-disc pr-5 leading-relaxed">
                    <li>ثبت تصویر وب‌کم و صدای محیط جهت تأیید اصالت شرکت‌کننده</li>
                    <li>اشتراک‌گذاری صفحه نمایش (Screen Share) در طول جلسه</li>
                    <li>ثبت رخدادهای خروج از تب آزمون و جلوگیری از کپی/پیست متن سؤالات</li>
                  </ul>
                </div>

                <div className="bg-surface rounded-2xl p-5 border border-border-hairline space-y-3">
                  <div className="flex items-center gap-2 text-text-main font-bold text-[14px]">
                    <span className="material-symbols-outlined text-[20px]">rule</span>
                    <span>شرایط و قوانین جلسه ارزیابی</span>
                  </div>
                  <ul className="text-[12.5px] text-text-secondary space-y-2 list-disc pr-5 leading-relaxed">
                    <li>حضور فردی در محیط آرام و بدون حضور شخص ثالث</li>
                    <li>عدم استفاده از ابزارهای هوش مصنوعی، گوشی یا منابع جانبی</li>
                    <li>در صورت قطع موقت اینترنت، تا بازه مجاز امکان ورود مجدد وجود دارد</li>
                  </ul>
                </div>
              </div>

              <div className="bg-info-light/80 border border-info/25 rounded-xl p-4 flex items-start gap-3 text-[12.5px] text-text-main">
                <span className="material-symbols-outlined text-info text-[20px] shrink-0 mt-0.5">
                  shield_lock
                </span>
                <span>
                  اطمینان از حفظ حریم خصوصی: داده‌های تصویری شما صرفاً جهت ارزیابی همین فرصت شغلی در زیرساخت امن اکالا نگهداری شده و پس از اتمام فرآیند استخدام به‌صورت خودکار پاک‌سازی می‌شوند.
                </span>
              </div>

              <label className="flex items-center gap-3 p-4 rounded-xl border border-border-hairline bg-surface cursor-pointer">
                <input
                  type="checkbox"
                  checked={consentAgreed}
                  onChange={(e) => setConsentAgreed(e.target.checked)}
                  className="w-4 h-4 accent-primary"
                />
                <span className="text-[13px] font-bold text-text-main">
                  تمامی شرایط نظارتی و قوانین فوق را مطالعه کرده و با شروع آزمون موافقم.
                </span>
              </label>

              <div className="flex items-center justify-between pt-2">
                <button
                  type="button"
                  onClick={() => setStep('login')}
                  className="h-11 px-5 rounded-xl border border-border-hairline text-text-secondary font-semibold text-[13px]"
                >
                  بازگشت
                </button>
                <button
                  type="button"
                  disabled={!consentAgreed}
                  onClick={() => setStep('equipment')}
                  className="h-11 px-6 rounded-xl bg-primary hover:bg-primary-hover text-white font-bold text-[13.5px] disabled:opacity-50"
                >
                  موافقم و ادامه می‌دهم
                </button>
              </div>
            </div>
          </div>
        )}

        {/* STEP 3: EQUIPMENT CHECK */}
        {step === 'equipment' && (
          <div>
            {renderStepper(3)}
            <div className="bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-6 sm:p-8 space-y-6 max-w-2xl mx-auto">
              <div className="text-center">
                <h1 className="text-[21px] font-extrabold text-text-main mb-1">
                  بررسی آمادگی تجهیزات و دسترسی مرورگر
                </h1>
                <p className="text-[13px] text-text-secondary">
                  پیش از آغاز شمارش معکوس، وضعیت دوربین، میکروفون و اشتراک صفحه را تأیید کنید.
                </p>
              </div>

              <div className="space-y-3">
                {[
                  {
                    label: 'دسترسی به وب‌کم (Webcam)',
                    ready: camReady,
                    toggle: () => setCamReady((v) => !v),
                    icon: 'videocam',
                  },
                  {
                    label: 'دسترسی به میکروفون (Microphone)',
                    ready: micReady,
                    toggle: () => setMicReady((v) => !v),
                    icon: 'mic',
                  },
                  {
                    label: 'تأیید اشتراک‌گذاری صفحه نمایش (Screen Share)',
                    ready: screenReady,
                    toggle: () => setScreenReady((v) => !v),
                    icon: 'screen_share',
                  },
                ].map((item) => (
                  <div
                    key={item.label}
                    className="p-4 rounded-xl border border-border-hairline bg-surface flex items-center justify-between gap-3"
                  >
                    <div className="flex items-center gap-3">
                      <span className="material-symbols-outlined text-[22px] text-text-main">
                        {item.icon}
                      </span>
                      <span className="text-[13.5px] font-bold text-text-main">{item.label}</span>
                    </div>
                    <button
                      type="button"
                      onClick={item.toggle}
                      className={`h-8 px-3 rounded-lg text-[12px] font-bold transition-colors ${
                        item.ready
                          ? 'bg-success-light text-success'
                          : 'bg-white border border-border-hairline text-text-main hover:border-primary'
                      }`}
                    >
                      {item.ready ? 'تأیید شده ✓' : 'تست و فعال‌سازی'}
                    </button>
                  </div>
                ))}
              </div>

              <div className="flex items-center justify-between pt-2">
                <button
                  type="button"
                  onClick={() => {
                    setCamReady(true);
                    setMicReady(true);
                    setScreenReady(true);
                    showToast('تمامی تجهیزات آماده شروع آزمون هستند.', 'success');
                  }}
                  className="h-10 px-4 rounded-xl bg-info-light text-info font-bold text-[12.5px]"
                >
                  تأیید خودکار همه موارد
                </button>
                <button
                  type="button"
                  disabled={!camReady || !micReady || !screenReady}
                  onClick={() => setStep('exam')}
                  className="h-11 px-6 rounded-xl bg-primary hover:bg-primary-hover text-white font-bold text-[13.5px] disabled:opacity-50"
                >
                  شروع رسمی آزمون
                </button>
              </div>
            </div>
          </div>
        )}

        {/* STEP 4: TIMED EXAM RUNNER */}
        {step === 'exam' && activeTemplate && (
          <div>
            {renderStepper(4)}
            <div className="candidate-exam-card bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-6 sm:p-8 space-y-6">
              <div className="flex flex-wrap items-center justify-between gap-2 pb-4 border-b border-border-hairline">
                <span className="text-[13px] font-bold text-primary">
                  سؤال {toFa(currentQIdx + 1)} از {toFa(activeTemplate.questions.length)}
                </span>
                <div className="flex items-center gap-2 text-[12px] text-text-muted">
                  <span className="inline-flex items-center gap-1 text-success font-bold">
                    <span className="w-2 h-2 rounded-full bg-success animate-pulse" />
                    پایش فعال است
                  </span>
                  <span>•</span>
                  <span className="tabular-nums">خروج تب: {toFa(tabExitCount)}</span>
                </div>
              </div>

              {activeTemplate.questions[currentQIdx] && (
                <div className="space-y-4">
                  <span className="inline-block px-2.5 py-1 rounded-md bg-surface text-[12px] font-bold text-text-secondary">
                    {activeTemplate.questions[currentQIdx].topic}
                  </span>
                  <p className="candidate-question-prompt text-[15.5px] font-bold text-text-main leading-relaxed">
                    {activeTemplate.questions[currentQIdx].prompt}
                  </p>

                  <div className="space-y-2.5 pt-2">
                    {activeTemplate.questions[currentQIdx].options.map((opt) => {
                      const qId = activeTemplate.questions[currentQIdx].id;
                      const selected = (answers[qId] ?? []).includes(opt.id);
                      return (
                        <button
                          key={opt.id}
                          type="button"
                          onClick={() => setAnswers((prev) => ({ ...prev, [qId]: [opt.id] }))}
                          className={`candidate-answer-option w-full text-right p-4 rounded-xl border transition-all flex items-center gap-3 text-[13.5px] ${
                            selected
                              ? 'bg-primary-light/50 border-primary font-bold text-text-main'
                              : 'bg-surface border-border-hairline hover:bg-white text-text-secondary'
                          }`}
                        >
                          <span
                            className={`w-4 h-4 rounded-full border-2 shrink-0 ${
                              selected ? 'border-primary bg-primary' : 'border-text-muted'
                            }`}
                          />
                          <span>{opt.text}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              <div className="flex items-center justify-between pt-4 border-t border-border-hairline">
                <button
                  type="button"
                  disabled={currentQIdx === 0}
                  onClick={() => setCurrentQIdx((i) => Math.max(0, i - 1))}
                  className="h-10 px-4 rounded-xl border border-border-hairline text-text-secondary font-semibold text-[13px] disabled:opacity-40"
                >
                  سؤال قبلی
                </button>

                {currentQIdx < activeTemplate.questions.length - 1 ? (
                  <button
                    type="button"
                    onClick={() => setCurrentQIdx((i) => i + 1)}
                    className="h-10 px-5 rounded-xl bg-text-main text-white font-bold text-[13px]"
                  >
                    سؤال بعدی
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={handleFinishExam}
                    className="h-10 px-6 rounded-xl bg-success hover:bg-success/90 text-white font-bold text-[13.5px] shadow-sm"
                  >
                    ثبت قطعی و اتمام آزمون
                  </button>
                )}
              </div>
            </div>
          </div>
        )}

        {/* STEP 5: SUBMITTED CONFIRMATION */}
        {step === 'submitted' && (
          <div className="max-w-lg mx-auto bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-8 text-center space-y-4">
            <div className="w-16 h-16 rounded-2xl bg-success-light text-success flex items-center justify-center mx-auto">
              <span className="material-symbols-outlined text-[36px]">task_alt</span>
            </div>
            <h2 className="text-[22px] font-extrabold text-text-main">
              پاسخنامه شما با موفقیت ثبت شد
            </h2>
            <p className="text-[13.5px] text-text-secondary leading-relaxed">
              کد پیگیری نشست: <strong className="font-mono text-text-main">{submittedAttempt?.id}</strong>
              <br />
              نتیجه و گزارش نظارتی شما هم‌اکنون در پنل نتایج منابع انسانی در دسترس است.
            </p>
            <div className="pt-2 flex flex-wrap justify-center gap-3">
              <button
                type="button"
                onClick={() => navigate('hr-exam', { hrExamSection: 'results' })}
                className="h-10 px-5 rounded-xl bg-primary text-white text-[13px] font-bold"
              >
                مشاهده در بخش نتایج HR
              </button>
              <button
                type="button"
                onClick={() => setStep('login')}
                className="h-10 px-4 rounded-xl border border-border-hairline text-text-secondary text-[13px] font-semibold"
              >
                شروع مجدد پورتال داوطلب
              </button>
            </div>
          </div>
        )}
      </main>
    </div>
  );
};
