import React, { useEffect, useState } from "react";
import {
  EXAM_QUESTIONS,
  formatSecondsToMMSS,
  toPersianDigits,
} from "../../data/seedData";

export type ExamSimState = 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10;

interface ScreenExamWorkspaceProps {
  onJumpToScreen: (screen: "equipment" | "readiness" | "exam") => void;
  onNotify: (
    type: "info" | "success" | "warning" | "error",
    title: string,
    description?: string,
  ) => void;
}

const STATE_BUTTONS: { id: ExamSimState; label: string }[] = [
  { id: 1, label: "۱. عادی (بی‌پاسخ)" },
  { id: 2, label: "۲. ذخیره‌شده" },
  { id: 3, label: "۳. در حال ذخیره" },
  { id: 4, label: "۴. خطای ذخیره" },
  { id: 5, label: "۵. قطعی وب‌کم" },
  { id: 6, label: "۶. قطعی دوگانه" },
  { id: 7, label: "۷. هشدار ۹۰+ ثانیه" },
  { id: 8, label: "۸. خاتمه ۱۲۰+ ثانیه" },
  { id: 9, label: "۹. سؤال آخر و مودال" },
  { id: 10, label: "۱۰. ثبت موفق نهایی" },
];

export const ScreenExamWorkspace: React.FC<ScreenExamWorkspaceProps> = ({
  onJumpToScreen,
  onNotify,
}) => {
  const [simState, setSimState] = useState<ExamSimState>(1);
  const [currentQuestionIndex, setCurrentQuestionIndex] = useState<number>(6); // Question 7 (index 6) default to match Stitch preview, navigates freely 0..19
  const [answers, setAnswers] = useState<Record<number, number>>({});
  const [remainingSeconds, setRemainingSeconds] = useState<number>(
    38 * 60 + 24,
  );
  const [showInstructionsModal, setShowInstructionsModal] = useState(false);
  const [showFinalModal, setShowFinalModal] = useState(false);
  const [isSubmittingFinal, setIsSubmittingFinal] = useState(false);
  const [isReconnecting, setIsReconnecting] = useState(false);
  const [reconnectDone, setReconnectDone] = useState(false);
  const [lastSavedTime, setLastSavedTime] = useState<string>("۱۰:۲۴:۱۸");

  const activeQuestion =
    EXAM_QUESTIONS[currentQuestionIndex] ?? EXAM_QUESTIONS[0];
  const selectedOption = answers[activeQuestion.id] ?? null;

  // Live ticking countdown when exam is in active question states
  useEffect(() => {
    if (simState === 8 || simState === 10) return;
    const interval = setInterval(() => {
      setRemainingSeconds((prev) => (prev > 0 ? prev - 1 : 0));
    }, 1000);
    return () => clearInterval(interval);
  }, [simState]);

  const formatCurrentClock = () => {
    const now = new Date();
    const hh = String(now.getHours()).padStart(2, "0");
    const mm = String(now.getMinutes()).padStart(2, "0");
    const ss = String(now.getSeconds()).padStart(2, "0");
    return toPersianDigits(`${hh}:${mm}:${ss}`);
  };

  const switchExamState = (stateNumber: ExamSimState) => {
    setSimState(stateNumber);
    setShowFinalModal(false);
    setIsReconnecting(false);
    setReconnectDone(false);

    switch (stateNumber) {
      case 1:
        setAnswers((prev) => {
          const copy = { ...prev };
          delete copy[activeQuestion.id];
          return copy;
        });
        break;
      case 2:
      case 3:
      case 4:
      case 5:
      case 6:
      case 7:
        setCurrentQuestionIndex(6); // Question 7
        setAnswers((prev) => ({ ...prev, [EXAM_QUESTIONS[6].id]: 3 }));
        if (stateNumber === 2) setRemainingSeconds(38 * 60 + 24);
        break;
      case 8:
        setRemainingSeconds(0);
        break;
      case 9:
        setCurrentQuestionIndex(19); // Question 20
        setAnswers((prev) => ({ ...prev, [EXAM_QUESTIONS[19].id]: 3 }));
        setRemainingSeconds(4 * 60 + 12);
        setShowFinalModal(true);
        break;
      case 10:
        setRemainingSeconds(0);
        break;
    }
  };

  const handleSelectOption = (optionId: number) => {
    if (
      simState === 5 ||
      simState === 6 ||
      simState === 7 ||
      simState === 8 ||
      simState === 10
    ) {
      return;
    }

    setAnswers((prev) => ({ ...prev, [activeQuestion.id]: optionId }));

    if (simState === 1 || simState === 2 || simState === 9) {
      setSimState(3);
      setTimeout(() => {
        setLastSavedTime(formatCurrentClock());
        setSimState(currentQuestionIndex === EXAM_QUESTIONS.length - 1 ? 9 : 2);
      }, 450);
    }
  };

  const handleNextQuestion = () => {
    if (currentQuestionIndex >= EXAM_QUESTIONS.length - 1) {
      setShowFinalModal(true);
      return;
    }
    const nextIdx = currentQuestionIndex + 1;
    setCurrentQuestionIndex(nextIdx);
    const nextQId = EXAM_QUESTIONS[nextIdx].id;
    const hasAnswer = Boolean(answers[nextQId]);
    setSimState(hasAnswer ? 2 : 1);
  };

  const handleRetrySave = () => {
    setSimState(3);
    setTimeout(() => {
      setLastSavedTime(formatCurrentClock());
      setSimState(2);
      onNotify(
        "success",
        "پاسخ با موفقیت در سرور ذخیره شد",
        "همگام‌سازی پایگاه داده با موفقیت انجام گردید.",
      );
    }, 700);
  };

  const handleReconnect = () => {
    setIsReconnecting(true);
    setTimeout(() => {
      setIsReconnecting(false);
      setReconnectDone(true);
      onNotify(
        "success",
        "اتصال برقرار شد",
        "وب‌کم و اشتراک صفحه مجدداً در وضعیت پایدار قرار گرفتند.",
      );
      setTimeout(() => {
        setReconnectDone(false);
        setSimState(2);
      }, 650);
    }, 1100);
  };

  const handleFinalSubmit = () => {
    setIsSubmittingFinal(true);
    setTimeout(() => {
      setIsSubmittingFinal(false);
      setShowFinalModal(false);
      setSimState(10);
      setRemainingSeconds(0);
      onNotify(
        "success",
        "آزمون با موفقیت ثبت نهایی شد",
        "رسید رسمی شرکت در ارزیابی صادر گردید.",
      );
    }, 1000);
  };

  const isInterruptionState =
    simState === 5 || simState === 6 || simState === 7;
  const isTerminated = simState === 8;
  const isCompleted = simState === 10;
  const isActionLocked =
    simState === 3 || simState === 4 || isInterruptionState;

  const webcamBroken =
    simState === 5 || simState === 6 || simState === 7 || simState === 8;
  const screenBroken = simState === 6 || simState === 8;

  const interruptionConfig =
    simState === 5
      ? {
          elapsedSeconds: 28,
          progressPercent: 23,
          webcamDead: true,
          screenDead: false,
        }
      : simState === 6
        ? {
            elapsedSeconds: 52,
            progressPercent: 43,
            webcamDead: true,
            screenDead: true,
          }
        : {
            elapsedSeconds: 98,
            progressPercent: 81.6,
            webcamDead: true,
            screenDead: false,
          };

  const answeredCount = Object.keys(answers).length;
  const progressPercent = Math.round(
    ((currentQuestionIndex + 1) / EXAM_QUESTIONS.length) * 100,
  );

  return (
    <div className="bg-surface font-sans text-on-surface antialiased min-h-screen flex flex-col justify-between select-none">
      {/* Top Fixed Header */}
      <header className="fixed top-0 inset-x-0 w-full z-50 bg-surface-card/95 backdrop-blur-md shadow-[0_1px_8px_rgba(0,0,0,0.04)]">
        <div className="h-16 w-full px-6 flex items-center justify-between gap-4">
          <div className="flex items-center gap-4 min-w-0">
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="w-9 h-9 rounded-xl bg-primary flex items-center justify-center text-on-primary font-bold text-[20px] shadow-sm shrink-0">
                O
              </div>
              <div className="flex flex-col min-w-0">
                <span className="text-[18px] font-semibold text-on-surface leading-tight truncate">
                  افق کوروش / اکالا
                </span>
                <span className="text-[11px] font-medium text-text-muted truncate">
                  سامانه ارزیابی هوشمند سفیران
                </span>
              </div>
            </div>

            <div className="h-6 w-px bg-surface-container-high mx-1 hidden lg:block" />

            <div className="hidden lg:flex items-center gap-2">
              <span className="text-[15px] font-semibold text-on-surface whitespace-nowrap">
                ارزیابی جامع عملیاتی و تخصصی
              </span>
              <span className="text-[11px] font-medium text-primary whitespace-nowrap">
                · امنیت بالا
              </span>
            </div>
          </div>

          <div className="flex items-center gap-4 shrink-0">
            <div className="hidden xl:flex items-center gap-1 bg-surface-container p-1 rounded-lg">
              <button
                type="button"
                onClick={() => onJumpToScreen("equipment")}
                className="px-2.5 py-1 rounded-md text-xs font-medium text-text-secondary hover:text-text-primary transition-colors whitespace-nowrap"
              >
                ۱. بررسی تجهیزات
              </button>
              <button
                type="button"
                onClick={() => onJumpToScreen("readiness")}
                className="px-2.5 py-1 rounded-md text-xs font-medium text-text-secondary hover:text-text-primary transition-colors whitespace-nowrap"
              >
                ۲. آمادگی آزمون
              </button>
              <button
                type="button"
                onClick={() => onJumpToScreen("exam")}
                className="px-2.5 py-1 rounded-md text-xs font-semibold bg-surface-card text-primary shadow-sm whitespace-nowrap"
              >
                ۳. محیط آزمون
              </button>
            </div>

            {/* Header Countdown */}
            <div
              className={`flex items-center gap-2 px-4 py-1.5 rounded-xl transition-colors ${
                remainingSeconds <= 300 && !isCompleted && !isTerminated
                  ? "bg-warning-bg text-warning"
                  : "bg-surface-container-low text-text-primary"
              }`}
            >
              <span className="material-symbols-outlined text-[20px]">
                timer
              </span>
              <div className="flex flex-col text-left">
                <span
                  className="text-[18px] leading-none font-mono font-bold tracking-wider text-text-primary tabular-nums"
                  dir="ltr"
                >
                  {isCompleted || isTerminated
                    ? "۰۰:۰۰"
                    : formatSecondsToMMSS(remainingSeconds)}
                </span>
                <span className="text-[10px] text-text-muted text-right mt-0.5">
                  زمان باقی‌مانده
                </span>
              </div>
            </div>

            <div className="w-8 h-8 rounded-full bg-primary flex items-center justify-center shrink-0">
              <span className="material-symbols-outlined text-on-primary text-[18px]">
                person
              </span>
            </div>
          </div>
        </div>
      </header>

      {/* Main Content */}
      <main className="w-full pt-16 flex-1 bg-surface flex flex-col">
        <div className="flex flex-col w-full min-w-0" dir="rtl">
          {/* Interactive State Switcher Bar (10 States) */}
          <section className="w-full bg-surface-container-high px-4 py-2 shadow-sm z-30 no-print">
            <div className="max-w-7xl mx-auto flex flex-col xl:flex-row items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 shrink-0">
                <span className="material-symbols-outlined text-[18px] text-primary material-symbols-filled">
                  tune
                </span>
                <span className="text-[13px] font-semibold text-text-primary">
                  شبیه‌ساز وضعیت‌های ۱۰‌گانه آزمون:
                </span>
              </div>
              <div className="flex items-center gap-1.5 overflow-x-auto w-full xl:w-auto pb-1 xl:pb-0 text-nowrap scrollbar-none">
                {STATE_BUTTONS.map((btn) => (
                  <button
                    key={btn.id}
                    type="button"
                    onClick={() => switchExamState(btn.id)}
                    className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition-all cursor-pointer shrink-0 whitespace-nowrap ${
                      simState === btn.id
                        ? "bg-primary text-on-primary shadow-sm"
                        : "bg-surface-card text-text-secondary hover:bg-surface-container-low"
                    }`}
                  >
                    {btn.label}
                  </button>
                ))}
              </div>
            </div>
          </section>

          {/* SUB-HEADER / EXAM META BAR */}
          <section className="w-full bg-surface-card shadow-sm py-2.5 px-6">
            <div className="max-w-7xl mx-auto flex flex-col lg:flex-row items-center justify-between gap-4">
              {/* Right: Title & Exam ID */}
              <div className="flex items-center gap-3 w-full lg:w-auto">
                <div className="w-10 h-10 rounded-xl bg-primary-light text-primary flex items-center justify-center shrink-0">
                  <span className="material-symbols-outlined text-[24px]">
                    assignment_turned_in
                  </span>
                </div>
                <div className="flex flex-col min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <h1 className="text-[18px] font-semibold text-text-primary">
                      سنجش مهارت‌های تخصصی سفیران و سرپرستان عملیات اکالا
                    </h1>
                    <span className="bg-surface-container-high text-text-secondary text-[11px] font-mono px-2 py-0.5 rounded">
                      کد: OKL-TEST-8942
                    </span>
                  </div>
                  <p className="text-[13px] text-text-muted mt-0.5">
                    داوطلب: احمدرضا میرزایی • سطح ارزیابی: عملیاتی پیشرفته
                    لجستیک
                  </p>
                </div>
              </div>

              {/* Center: Controlled Timer Badge */}
              <div className="flex items-center justify-center w-full lg:w-auto">
                <div
                  className={`flex items-center gap-2 px-4 py-1.5 rounded-xl transition-all ${
                    simState === 9
                      ? "bg-warning-bg text-warning"
                      : "bg-surface-container-high text-text-muted"
                  }`}
                >
                  <span className="material-symbols-outlined text-[20px]">
                    schedule
                  </span>
                  <div className="flex flex-col text-right">
                    <span className="text-[11px] text-text-muted">
                      زمان باقی‌مانده (کنترل‌شده توسط سرور)
                    </span>
                    <span
                      className="text-[18px] font-mono font-bold tracking-widest text-text-primary leading-tight text-center tabular-nums"
                      dir="ltr"
                    >
                      {isCompleted || isTerminated
                        ? "۰۰:۰۰"
                        : formatSecondsToMMSS(remainingSeconds)}
                    </span>
                  </div>
                </div>
              </div>

              {/* Left: Device Telemetry & Guidelines Quick Action */}
              <div className="flex flex-wrap items-center justify-between lg:justify-end gap-2 w-full lg:w-auto">
                <div
                  className={`flex items-center gap-1.5 px-2.5 py-1 rounded-md text-[11px] font-medium ${
                    webcamBroken
                      ? "bg-error-container text-error"
                      : "bg-success-bg text-success"
                  }`}
                >
                  <span className="material-symbols-outlined text-[15px]">
                    {webcamBroken ? "videocam_off" : "videocam"}
                  </span>
                  <span>
                    {simState === 8
                      ? "قطع نهایی"
                      : simState === 7
                        ? "قطع بحرانی"
                        : webcamBroken
                          ? "وب‌کم قطع است"
                          : "وب‌کم فعال"}
                  </span>
                </div>

                <div
                  className={`flex items-center gap-1.5 px-2.5 py-1 rounded-md text-[11px] font-medium ${
                    screenBroken
                      ? "bg-error-container text-error"
                      : "bg-success-bg text-success"
                  }`}
                >
                  <span className="material-symbols-outlined text-[15px]">
                    {screenBroken ? "stop_screen_share" : "screen_share"}
                  </span>
                  <span>
                    {simState === 8
                      ? "قطع نهایی"
                      : screenBroken
                        ? "اشتراک قطع"
                        : "اشتراک صفحه فعال"}
                  </span>
                </div>

                <button
                  type="button"
                  onClick={() => setShowInstructionsModal(true)}
                  className="flex items-center gap-1.5 bg-surface-container-high hover:bg-surface-variant text-text-primary px-3 py-1.5 rounded-lg transition-colors text-[13px] font-semibold cursor-pointer whitespace-nowrap"
                >
                  <span className="material-symbols-outlined text-[18px]">
                    help
                  </span>
                  <span className="hidden sm:inline">
                    دستورالعمل آزمون (راهنما)
                  </span>
                  <span className="sm:hidden">راهنما</span>
                </button>
              </div>
            </div>
          </section>

          {/* MAIN EXAM WORKSPACE CONTAINER */}
          <div className="w-full flex-1 max-w-5xl mx-auto px-6 py-6 flex flex-col gap-5">
            {/* DYNAMIC STATUS NOTIFIER */}
            {!isTerminated && !isCompleted && (
              <div className="w-full transition-all">
                {simState === 1 && (
                  <div className="flex items-center justify-between bg-surface-card px-4 py-2.5 rounded-xl shadow-sm text-text-muted text-[13px]">
                    <div className="flex items-center gap-2">
                      <span className="material-symbols-outlined text-[18px] text-text-muted">
                        radio_button_unchecked
                      </span>
                      <span>
                        هیچ گزینه‌ای انتخاب نشده است. لطفاً پاسخ مناسب را مشخص
                        فرمایید.
                      </span>
                    </div>
                    <span className="text-[11px] text-text-muted hidden sm:inline">
                      وضعیت همگام‌سازی: آماده
                    </span>
                  </div>
                )}

                {(simState === 2 || isInterruptionState || simState === 9) && (
                  <div className="flex items-center justify-between bg-success-bg px-4 py-2.5 rounded-xl shadow-sm text-success text-[13px]">
                    <div className="flex items-center gap-2 font-semibold">
                      <span className="material-symbols-outlined text-[20px] text-success material-symbols-filled">
                        check_circle
                      </span>
                      <span>✓ پاسخ در سرور ذخیره شد ({lastSavedTime})</span>
                    </div>
                    <span className="text-[11px] bg-surface-card px-2 py-0.5 rounded text-success hidden sm:inline">
                      تأییدیه هش دیتابیس دریافت شد
                    </span>
                  </div>
                )}

                {simState === 3 && (
                  <div className="flex items-center justify-between bg-info-bg px-4 py-2.5 rounded-xl shadow-sm text-info text-[13px]">
                    <div className="flex items-center gap-2 font-semibold">
                      <svg
                        className="animate-spin h-4 w-4 text-info"
                        fill="none"
                        viewBox="0 0 24 24"
                        xmlns="http://www.w3.org/2000/svg"
                      >
                        <circle
                          className="opacity-25"
                          cx="12"
                          cy="12"
                          r="10"
                          stroke="currentColor"
                          strokeWidth="4"
                        />
                        <path
                          className="opacity-75"
                          fill="currentColor"
                          d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
                        />
                      </svg>
                      <span>در حال ذخیره‌سازی پاسخ در سرور...</span>
                    </div>
                    <span className="text-[11px] text-info hidden sm:inline">
                      لطفاً تا اتمام ذخیره شکیبا باشید
                    </span>
                  </div>
                )}

                {simState === 4 && (
                  <div className="flex flex-col sm:flex-row items-center justify-between bg-error-container text-error px-4 py-2.5 rounded-xl shadow-sm gap-2">
                    <div className="flex items-center gap-2 text-[13px] font-semibold">
                      <span className="material-symbols-outlined text-[22px]">
                        warning
                      </span>
                      <span>
                        خطا در ذخیره پاسخ در سرور. ذخیره موقت در مرورگر حفظ شده
                        است.
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={handleRetrySave}
                      className="bg-error text-on-error hover:bg-primary-hover px-3 py-1 rounded text-[13px] font-semibold flex items-center gap-1 transition-colors shadow-sm cursor-pointer shrink-0"
                    >
                      <span className="material-symbols-outlined text-[16px]">
                        refresh
                      </span>
                      <span>تلاش مجدد</span>
                    </button>
                  </div>
                )}
              </div>
            )}

            {/* STATES 5, 6, 7: CONNECTIVITY INTERRUPTION PANEL */}
            {isInterruptionState && (
              <div className="w-full bg-surface-card rounded-2xl shadow-xl p-6 animate-fade-in">
                <div className="flex flex-col gap-4">
                  <div className="flex items-start gap-4">
                    <div className="w-12 h-12 rounded-2xl bg-error-container text-error flex items-center justify-center shrink-0">
                      <span className="material-symbols-outlined text-[28px]">
                        signal_disconnected
                      </span>
                    </div>
                    <div className="flex flex-col">
                      <h2 className="text-[18px] text-error font-bold leading-snug">
                        آزمون موقتاً متوقف شده است. لطفاً اتصال اینترنت، وب‌کم و
                        اشتراک‌گذاری صفحه را بررسی کنید.
                      </h2>
                      <p className="text-[14px] text-text-secondary mt-1 leading-relaxed">
                        سیستم نظارت هوشمند قطع شدن داده‌های ورودی را شناسایی
                        کرده است. جهت حفظ اصالت آزمون، ارسال پاسخ‌ها موقتاً قفل
                        شده است.
                      </p>
                    </div>
                  </div>

                  {/* Diagnostic Breakdown Grid */}
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-4 mt-1">
                    <div className="bg-surface-container-low p-4 rounded-xl flex items-center justify-between">
                      <div className="flex items-center gap-1.5">
                        <span className="material-symbols-outlined text-success text-[22px]">
                          wifi
                        </span>
                        <span className="text-[13px] font-semibold text-text-primary">
                          اتصال اینترنت:
                        </span>
                      </div>
                      <span className="text-[11px] bg-success-bg text-success px-2 py-0.5 rounded font-semibold">
                        متصل ✓
                      </span>
                    </div>

                    <div
                      className={`p-4 rounded-xl flex items-center justify-between ${
                        interruptionConfig.webcamDead
                          ? "bg-error-container/70"
                          : "bg-surface-container-low"
                      }`}
                    >
                      <div className="flex items-center gap-1.5">
                        <span
                          className={`material-symbols-outlined text-[22px] ${
                            interruptionConfig.webcamDead
                              ? "text-error"
                              : "text-success"
                          }`}
                        >
                          {interruptionConfig.webcamDead
                            ? "videocam_off"
                            : "videocam"}
                        </span>
                        <span className="text-[13px] font-semibold text-text-primary">
                          وضعیت وب‌کم:
                        </span>
                      </div>
                      <span
                        className={`text-[11px] px-2 py-0.5 rounded font-semibold ${
                          interruptionConfig.webcamDead
                            ? "bg-error text-on-error"
                            : "bg-success-bg text-success"
                        }`}
                      >
                        {interruptionConfig.webcamDead ? "قطع شده ✗" : "متصل ✓"}
                      </span>
                    </div>

                    <div
                      className={`p-4 rounded-xl flex items-center justify-between ${
                        interruptionConfig.screenDead
                          ? "bg-error-container/70"
                          : "bg-surface-container-low"
                      }`}
                    >
                      <div className="flex items-center gap-1.5">
                        <span
                          className={`material-symbols-outlined text-[22px] ${
                            interruptionConfig.screenDead
                              ? "text-error"
                              : "text-success"
                          }`}
                        >
                          {interruptionConfig.screenDead
                            ? "stop_screen_share"
                            : "screen_share"}
                        </span>
                        <span className="text-[13px] font-semibold text-text-primary">
                          اشتراک صفحه:
                        </span>
                      </div>
                      <span
                        className={`text-[11px] px-2 py-0.5 rounded font-semibold ${
                          interruptionConfig.screenDead
                            ? "bg-error text-on-error"
                            : "bg-success-bg text-success"
                        }`}
                      >
                        {interruptionConfig.screenDead ? "قطع شده ✗" : "فعال ✓"}
                      </span>
                    </div>
                  </div>

                  {/* Cumulative Interruption Tracker */}
                  <div className="bg-surface-container-low p-4 rounded-xl flex flex-col gap-2">
                    <div className="flex items-center justify-between text-[13px] font-semibold">
                      <span className="text-text-primary">
                        مدت زمان قطعی تجمیعی:{" "}
                        {toPersianDigits(interruptionConfig.elapsedSeconds)}{" "}
                        ثانیه از سقف مجاز ۱۲۰ ثانیه
                      </span>
                      <span
                        className="text-error font-mono font-bold tabular-nums"
                        dir="ltr"
                      >
                        {interruptionConfig.elapsedSeconds}s / 120s
                      </span>
                    </div>
                    <div className="w-full bg-surface-container-high h-3 rounded-full overflow-hidden">
                      <div
                        className={`h-full transition-all duration-300 rounded-full ${
                          interruptionConfig.elapsedSeconds > 90
                            ? "bg-error"
                            : "bg-warning"
                        }`}
                        style={{
                          width: `${interruptionConfig.progressPercent}%`,
                        }}
                      />
                    </div>
                    <p className="text-[13px] text-text-muted mt-1">
                      * مدت زمان آزمون به میزان قطعی رخ داده تمدید می‌گردد. در
                      صورت فراتر رفتن مجموع قطعی از ۱۲۰ ثانیه، آزمون به صورت
                      خودکار متوقف خواهد شد.
                    </p>
                  </div>

                  <div className="flex items-center justify-end gap-2 pt-2">
                    <button
                      type="button"
                      onClick={handleReconnect}
                      disabled={isReconnecting}
                      className="bg-primary hover:bg-primary-hover text-on-primary px-6 py-2.5 rounded-xl text-[15px] font-semibold flex items-center gap-2 shadow-sm transition-all cursor-pointer"
                    >
                      <span
                        className={`material-symbols-outlined text-[20px] ${isReconnecting ? "animate-spin" : ""}`}
                      >
                        sync
                      </span>
                      <span>
                        {reconnectDone
                          ? "اتصال برقرار شد!"
                          : isReconnecting
                            ? "در حال تست وب‌کم و اتصالات..."
                            : "بررسی اتصال و تلاش مجدد"}
                      </span>
                    </button>
                  </div>
                </div>
              </div>
            )}

            {/* MAIN INTERACTIVE QUESTION CARD */}
            {!isTerminated && !isCompleted && (
              <section className="w-full bg-surface-card rounded-2xl shadow-md p-6 flex flex-col gap-6">
                {/* Card Top: Step Counter, Weight & Progress Bar */}
                <div className="flex flex-col gap-3 w-full bg-surface-container-low/50 p-4 rounded-xl">
                  <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3">
                    <div className="flex items-center gap-3">
                      <div className="bg-primary text-on-primary text-[20px] w-11 h-11 rounded-xl flex items-center justify-center font-bold shadow-sm shrink-0 tabular-nums">
                        {toPersianDigits(activeQuestion.id)}
                      </div>
                      <div className="flex flex-col">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="text-[18px] font-semibold text-text-primary">
                            سؤال {toPersianDigits(activeQuestion.id)} از ۲۰
                            {activeQuestion.id === 20 ? " (سؤال پایانی)" : ""}
                          </span>
                          <span className="bg-surface-card px-2 py-0.5 rounded text-text-muted text-[11px]">
                            ضریب وزنی: {toPersianDigits(activeQuestion.weight)}
                          </span>
                        </div>
                        <span className="text-[12px] text-text-muted mt-0.5">
                          مبحث: {activeQuestion.topic}
                        </span>
                      </div>
                    </div>

                    <div className="flex items-center gap-1.5 bg-warning-bg px-3 py-1.5 rounded-lg text-warning shrink-0">
                      <span className="material-symbols-outlined text-[18px]">
                        lock_reset
                      </span>
                      <span className="text-[11px] font-semibold">
                        امکان بازگشت به سؤالات قبلی وجود ندارد
                      </span>
                    </div>
                  </div>

                  {/* Progress Indicator */}
                  <div className="w-full bg-surface-card/90 p-2.5 rounded-lg flex flex-col gap-1.5 border border-border-light shadow-sm">
                    <div className="flex items-center justify-between text-[11px]">
                      <div className="flex items-center gap-1.5 text-text-secondary font-medium">
                        <span className="material-symbols-outlined text-[16px] text-primary">
                          trending_up
                        </span>
                        <span>پیشرفت پاسخ‌دهی به آزمون</span>
                      </div>
                      <div className="flex items-center gap-1.5 font-mono font-bold text-primary tabular-nums">
                        <span dir="ltr">{progressPercent}%</span>
                        <span className="font-sans text-[12px] text-text-muted font-normal">
                          ({toPersianDigits(activeQuestion.id)} از ۲۰ سؤال)
                        </span>
                      </div>
                    </div>
                    <div className="w-full bg-surface-container-high h-2 rounded-full overflow-hidden">
                      <div
                        className="bg-primary h-full rounded-full transition-all duration-300"
                        style={{ width: `${progressPercent}%` }}
                      />
                    </div>
                  </div>
                </div>

                {/* Question Text & Operational Scenario Box */}
                <div className="flex flex-col gap-3">
                  <h2 className="text-[16px] text-text-primary leading-relaxed font-semibold">
                    {activeQuestion.questionText}
                  </h2>

                  <div className="w-full bg-surface-container-low rounded-xl p-4 flex flex-col md:flex-row items-center justify-between gap-4">
                    <div className="flex items-center gap-3">
                      <span className="material-symbols-outlined text-primary text-[28px] shrink-0">
                        flowsheet
                      </span>
                      <div className="flex flex-col">
                        <span className="text-[13px] font-semibold text-text-primary">
                          {activeQuestion.scenarioTitle}
                        </span>
                        <span className="text-[13px] text-text-muted mt-0.5">
                          {activeQuestion.scenarioMeta}
                        </span>
                      </div>
                    </div>

                    <div className="flex items-center gap-3 shrink-0">
                      <div
                        className="text-left font-mono font-bold text-primary text-[18px] tabular-nums"
                        dir="ltr"
                      >
                        {activeQuestion.metricBadge}
                      </div>
                      <svg
                        className="w-24 h-6 text-primary"
                        fill="none"
                        viewBox="0 0 100 24"
                      >
                        <path
                          d={activeQuestion.trendPoints}
                          stroke="currentColor"
                          strokeLinecap="round"
                          strokeWidth="3"
                        />
                        <circle cx="100" cy="2" fill="currentColor" r="3" />
                      </svg>
                    </div>
                  </div>
                </div>

                {/* 4 Answer Options */}
                <div
                  className="flex flex-col gap-2.5"
                  role="radiogroup"
                  aria-label="گزینه‌های پاسخ"
                >
                  {activeQuestion.options.map((option) => {
                    const isSelected = selectedOption === option.id;
                    return (
                      <button
                        key={option.id}
                        type="button"
                        role="radio"
                        aria-checked={isSelected}
                        disabled={isInterruptionState}
                        onClick={() => handleSelectOption(option.id)}
                        className={`group flex items-start gap-4 p-4 rounded-xl text-right transition-all ${
                          isInterruptionState
                            ? "cursor-not-allowed opacity-70"
                            : "cursor-pointer"
                        } ${
                          isSelected
                            ? "bg-primary-light/70 shadow-sm ring-1 ring-primary/25"
                            : "bg-surface-container-low/40 hover:bg-surface-container-low"
                        }`}
                      >
                        <div className="pt-0.5 shrink-0">
                          <div
                            className={`w-5 h-5 rounded-full flex items-center justify-center transition-transform ${
                              isSelected
                                ? "bg-primary shadow-sm"
                                : "bg-surface-card shadow-inner group-hover:scale-105"
                            }`}
                          >
                            <div
                              className={`rounded-full ${
                                isSelected
                                  ? "w-2 h-2 bg-on-primary"
                                  : "w-2.5 h-2.5 bg-transparent"
                              }`}
                            />
                          </div>
                        </div>
                        <div className="flex flex-col flex-1">
                          <span
                            className={`text-[14px] text-text-primary ${
                              isSelected ? "font-semibold" : "font-medium"
                            }`}
                          >
                            {option.label}
                          </span>
                          <span className="text-[12px] text-text-muted mt-0.5">
                            {option.subtitle}
                          </span>
                        </div>
                      </button>
                    );
                  })}
                </div>

                {/* Navigation & Action Footer */}
                <div className="pt-3 flex flex-col sm:flex-row items-center justify-between gap-4 mt-1">
                  <div className="flex items-center gap-2 text-text-muted text-[13px] text-right">
                    <span className="material-symbols-outlined text-[18px] text-text-muted shrink-0">
                      info
                    </span>
                    <span>
                      انتخاب پاسخ اختیاری است؛ می‌توانید بدون انتخاب گزینه به
                      سؤال بعدی بروید.
                    </span>
                  </div>

                  <div className="flex items-center gap-2 w-full sm:w-auto justify-end">
                    <button
                      type="button"
                      disabled={isActionLocked}
                      onClick={handleNextQuestion}
                      className={`w-full sm:w-auto px-6 py-2.5 rounded-xl text-[15px] font-semibold transition-all flex items-center justify-center gap-2 ${
                        isActionLocked
                          ? "bg-surface-container-high text-text-muted cursor-not-allowed"
                          : "bg-primary hover:bg-primary-hover text-on-primary shadow-md cursor-pointer"
                      }`}
                    >
                      <span>
                        {currentQuestionIndex === EXAM_QUESTIONS.length - 1
                          ? "پایان آزمون و ثبت"
                          : "سؤال بعدی"}
                      </span>
                      <span className="material-symbols-outlined text-[20px]">
                        {currentQuestionIndex === EXAM_QUESTIONS.length - 1
                          ? "check_circle"
                          : "arrow_back"}
                      </span>
                    </button>
                  </div>
                </div>
              </section>
            )}

            {/* STATE 8: EXAM TERMINATED */}
            {isTerminated && (
              <div className="w-full bg-surface-card rounded-2xl shadow-xl p-8 flex flex-col items-center text-center gap-6 my-auto animate-fade-in">
                <div className="w-20 h-20 rounded-full bg-error-container text-error flex items-center justify-center shadow-lg">
                  <span className="material-symbols-outlined text-[48px]">
                    fmd_bad
                  </span>
                </div>
                <div className="flex flex-col gap-2 max-w-xl">
                  <h2 className="text-[24px] leading-[34px] text-error font-bold">
                    آزمون به دلیل قطع ضبط و عدم بازیابی در مهلت مجاز خاتمه یافت
                  </h2>
                  <p className="text-[15px] leading-relaxed text-text-secondary mt-1">
                    مجموع زمان قطعی وب‌کم و اشتراک صفحه از سقف مجاز ۱۲۰ ثانیه
                    فراتر رفته است. وضعیت آزمون توسط سرور به پایان‌یافته
                    (Interrupted) تغییر یافت و امکان ثبت پاسخ‌های بعدی وجود
                    ندارد.
                  </p>
                  <div className="bg-surface-container-low p-4 rounded-xl mt-4 flex flex-wrap items-center justify-around gap-3 text-[13px] text-text-muted">
                    <span>
                      کد ارزیابی:{" "}
                      <strong className="text-text-primary font-mono">
                        OKL-TEST-8942
                      </strong>
                    </span>
                    <span>
                      زمان قطعی ثبت‌شده:{" "}
                      <strong className="text-error font-mono">
                        ۱۲۴ ثانیه
                      </strong>
                    </span>
                    <span>
                      پاسخ‌های ثبت‌شده تا قطعی:{" "}
                      <strong className="text-text-primary">
                        {toPersianDigits(Math.max(answeredCount, 6))} از ۲۰
                      </strong>
                    </span>
                  </div>
                </div>
                <div className="flex items-center gap-4">
                  <button
                    type="button"
                    onClick={() => {
                      onNotify(
                        "info",
                        "خروج از نشست آزمون ثبت شد",
                        "به صفحه آمادگی ارزیابی منتقل شدید.",
                      );
                      onJumpToScreen("readiness");
                    }}
                    className="bg-secondary hover:bg-text-primary text-on-secondary px-8 py-2.5 rounded-xl text-[15px] font-semibold transition-all shadow-sm cursor-pointer"
                  >
                    خروج از سامانه
                  </button>
                </div>
              </div>
            )}

            {/* STATE 10: SUCCESSFUL COMPLETION SCREEN */}
            {isCompleted && (
              <div className="w-full bg-surface-card rounded-2xl shadow-xl p-8 flex flex-col items-center text-center gap-6 my-auto animate-fade-in">
                <div className="w-24 h-24 rounded-full bg-success-bg text-success flex items-center justify-center shadow-lg">
                  <span className="material-symbols-outlined text-[56px] material-symbols-filled">
                    check_circle
                  </span>
                </div>
                <div className="flex flex-col gap-2 max-w-2xl">
                  <div className="inline-flex items-center justify-center gap-1.5 bg-success-bg text-success px-4 py-1 rounded-full text-[13px] mx-auto mb-1 font-bold">
                    <span className="material-symbols-outlined text-[16px]">
                      verified
                    </span>
                    <span>وضعیت: پایان‌یافته و تأییدشده</span>
                  </div>
                  <h2 className="text-[32px] leading-[44px] text-text-primary font-bold">
                    آزمون شما با موفقیت ثبت شد
                  </h2>
                  <p className="text-[15px] leading-relaxed text-text-secondary mt-1">
                    داوطلب گرامی، ارزیابی شما با موفقیت به اتمام رسید و تمام
                    داده‌های ثبت‌شده در محیط رمزنگاری‌شده سرور مرکزی ذخیره شد.
                    تیم منابع انسانی و توسعه عملیات اکالا پس از بررسی نتایج
                    تحلیلی و چک‌های امنیتی هوش مصنوعی، مراحل بعدی را از طریق
                    پیامک و تماس تلفنی به اطلاع شما خواهند رساند.
                  </p>
                </div>

                {/* Receipt Meta Box */}
                <div className="w-full max-w-xl bg-surface-container-low rounded-xl p-4 flex flex-col gap-2.5 text-right">
                  <div className="flex items-center justify-between py-1">
                    <span className="text-[13px] text-text-muted">
                      زمان ثبت نهایی:
                    </span>
                    <span className="text-[13px] text-text-primary font-semibold">
                      ۲۸ اردیبهشت ۱۴۰۴ - ساعت {lastSavedTime}
                    </span>
                  </div>
                  <div className="flex items-center justify-between py-1">
                    <span className="text-[13px] text-text-muted">
                      تعداد کل پاسخ‌های ثبت‌شده:
                    </span>
                    <span className="text-[13px] text-text-primary font-semibold">
                      {toPersianDigits(Math.max(answeredCount, 20))} از ۲۰ سؤال
                    </span>
                  </div>
                  <div className="flex items-center justify-between py-1">
                    <span className="text-[13px] text-text-muted">
                      کد رهگیری پرونده:
                    </span>
                    <span
                      className="text-[13px] text-text-primary font-mono font-semibold"
                      dir="ltr"
                    >
                      OKL-TEST-8942-DONE
                    </span>
                  </div>
                </div>

                <div className="flex flex-wrap items-center justify-center gap-3 no-print">
                  <button
                    type="button"
                    onClick={() => window.print()}
                    className="bg-surface-card hover:bg-surface-container-high text-text-primary px-5 py-2.5 rounded-xl text-[15px] font-medium transition-all flex items-center gap-2 shadow-sm border border-border cursor-pointer"
                  >
                    <span className="material-symbols-outlined text-[20px]">
                      print
                    </span>
                    <span>چاپ رسید آزمون</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      onNotify(
                        "success",
                        "خروج امن انجام شد",
                        "جلسه ارزیابی با موفقیت بسته شد.",
                      );
                      onJumpToScreen("equipment");
                    }}
                    className="bg-primary hover:bg-primary-hover text-on-primary px-6 py-2.5 rounded-xl text-[15px] font-semibold transition-all shadow-md cursor-pointer"
                  >
                    خروج امن از سیستم
                  </button>
                </div>
              </div>
            )}
          </div>

          {/* MODAL: INSTRUCTIONS OVERLAY */}
          {showInstructionsModal && (
            <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-inverse-surface/60 backdrop-blur-sm">
              <div className="bg-surface-card w-full max-w-2xl rounded-2xl shadow-2xl p-6 flex flex-col gap-5 relative animate-fade-in">
                <div className="flex items-center justify-between pb-2">
                  <div className="flex items-center gap-2 text-primary">
                    <span className="material-symbols-outlined text-[28px]">
                      menu_book
                    </span>
                    <h2 className="text-[20px] font-bold text-text-primary">
                      دستورالعمل و قوانین شرکت در آزمون اکالا
                    </h2>
                  </div>
                  <button
                    type="button"
                    onClick={() => setShowInstructionsModal(false)}
                    aria-label="بستن راهنما"
                    className="w-8 h-8 rounded-full bg-surface-container-low text-text-muted hover:text-text-primary flex items-center justify-center cursor-pointer"
                  >
                    <span className="material-symbols-outlined text-[20px]">
                      close
                    </span>
                  </button>
                </div>

                <div className="flex flex-col gap-4 max-h-[60vh] overflow-y-auto pl-1">
                  {[
                    {
                      num: "۱",
                      title: "مدت زمان آزمون و پایان خودکار",
                      desc: "آزمون به محض اتمام شمارشگر معکوس (00:00) به صورت خودکار بسته و ثبت خواهد شد. زمان بر روی سرور هماهنگ است.",
                    },
                    {
                      num: "۲",
                      title: "عدم امکان بازگشت به سوالات قبل",
                      desc: "پس از کلیک بر روی «سؤال بعدی»، پاسخ ثبت شده و بازگشت به عقب تحت هیچ شرایطی امکان‌پذیر نخواهد بود.",
                    },
                    {
                      num: "۳",
                      title: "پایش مستمر وب‌کم و تصویر دسکتاپ",
                      desc: "تصویر وب‌کم، حرکت چهره و کل دسکتاپ توسط هوش مصنوعی پردازش می‌گردد. خروج از کادر یا باز کردن تب جدید گزارش می‌شود.",
                    },
                    {
                      num: "۴",
                      title: "سقف مجاز قطعی‌های تجمیعی (حداکثر ۱۲۰ ثانیه)",
                      desc: "در صورت اختلال در وب‌کم یا اشتراک تصویر، حداکثر ۱۲۰ ثانیه فرصت اتصال مجدد وجود دارد و سپس آزمون لغو می‌گردد.",
                    },
                  ].map((item) => (
                    <div key={item.num} className="flex items-start gap-3">
                      <div className="w-7 h-7 rounded-lg bg-primary-light text-primary flex items-center justify-center shrink-0 font-bold">
                        {item.num}
                      </div>
                      <div className="flex flex-col">
                        <span className="text-[15px] font-semibold text-text-primary">
                          {item.title}
                        </span>
                        <span className="text-[13px] text-text-secondary leading-relaxed mt-0.5">
                          {item.desc}
                        </span>
                      </div>
                    </div>
                  ))}
                </div>

                <div className="pt-2 flex items-center justify-end">
                  <button
                    type="button"
                    onClick={() => setShowInstructionsModal(false)}
                    className="bg-primary hover:bg-primary-hover text-on-primary px-6 py-2.5 rounded-xl text-[15px] font-semibold shadow-sm transition-all cursor-pointer"
                  >
                    بستن راهنما و ادامه آزمون
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* MODAL: FINAL SUBMISSION CONFIRMATION (State 9 Modal) */}
          {showFinalModal && (
            <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-inverse-surface/60 backdrop-blur-sm">
              <div className="bg-surface-card w-full max-w-lg rounded-2xl shadow-2xl p-6 flex flex-col gap-5 text-center animate-fade-in">
                <div className="w-16 h-16 rounded-2xl bg-primary-light text-primary flex items-center justify-center mx-auto shadow-sm">
                  <span className="material-symbols-outlined text-[36px]">
                    assignment_turned_in
                  </span>
                </div>
                <div className="flex flex-col gap-1.5">
                  <h3 className="text-[20px] text-text-primary font-bold">
                    تأیید نهایی و ثبت خاتمه آزمون
                  </h3>
                  <p className="text-[14px] text-text-secondary leading-relaxed mt-1">
                    آیا از پایان و ثبت نهایی آزمون اطمینان دارید؟ پس از تأیید،
                    امکان ویرایش هیچ‌یک از پاسخ‌ها وجود ندارد و سامانه آزمون شما
                    را نهایی می‌کند.
                  </p>
                </div>

                <div className="bg-surface-container-low p-4 rounded-xl text-right flex flex-col gap-2 text-[13px]">
                  <div className="flex justify-between">
                    <span className="text-text-muted">
                      وضعیت آخرین سؤال (۲۰):
                    </span>
                    <span className="text-success font-semibold">
                      {answers[20]
                        ? "پاسخ انتخاب و در سرور ذخیره شد"
                        : "ثبت بدون انتخاب گزینه"}
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-text-muted">
                      تعداد کل سؤالات پاسخ‌داده‌شده:
                    </span>
                    <span className="text-text-primary font-semibold tabular-nums">
                      {toPersianDigits(answeredCount)} از ۲۰ سؤال
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-text-muted">مجموع زمان صرف‌شده:</span>
                    <span
                      className="text-text-primary font-mono font-semibold tabular-nums"
                      dir="ltr"
                    >
                      {formatSecondsToMMSS(
                        Math.max(120, 45 * 60 - remainingSeconds),
                      )}
                    </span>
                  </div>
                </div>

                <div className="flex items-center justify-center gap-3 pt-1">
                  <button
                    type="button"
                    disabled={isSubmittingFinal}
                    onClick={() => setShowFinalModal(false)}
                    className="bg-surface-container hover:bg-surface-container-high text-text-primary py-2.5 px-5 rounded-xl text-[15px] font-semibold transition-all cursor-pointer"
                  >
                    بازبینی سؤال آخر
                  </button>
                  <button
                    type="button"
                    disabled={isSubmittingFinal}
                    onClick={handleFinalSubmit}
                    className="bg-primary hover:bg-primary-hover text-on-primary py-2.5 px-6 rounded-xl text-[15px] font-semibold transition-all shadow-md flex items-center justify-center gap-2 flex-1 cursor-pointer"
                  >
                    {isSubmittingFinal ? (
                      <>
                        <span className="material-symbols-outlined text-[18px] animate-spin">
                          refresh
                        </span>
                        <span>در حال ارسال نهایی...</span>
                      </>
                    ) : (
                      <>
                        <span className="material-symbols-outlined text-[18px]">
                          check_circle
                        </span>
                        <span>تأیید و ثبت نهایی آزمون</span>
                      </>
                    )}
                  </button>
                </div>
              </div>
            </div>
          )}
        </div>
      </main>

      {/* Footer */}
      <footer className="w-full bg-surface-card shadow-[0_-1px_8px_rgba(0,0,0,0.03)] py-3 z-40 mt-auto">
        <div className="w-full px-6 flex flex-col sm:flex-row items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-[13px] text-text-muted">
            <span className="material-symbols-outlined text-[16px] text-success">
              verified_user
            </span>
            <span>محیط آزمون تحت پایش امنیتی هوش مصنوعی</span>
          </div>
          <div className="flex items-center gap-1.5 text-[11px] text-text-muted">
            <span className="material-symbols-outlined text-[16px] text-warning">
              lock
            </span>
            <span>
              جابجایی پنجره یا خروج از تمام‌صفحه به منزله تخلف ثبت خواهد شد
            </span>
          </div>
        </div>
      </footer>
    </div>
  );
};
