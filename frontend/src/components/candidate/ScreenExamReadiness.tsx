import React, { useState } from 'react';

export type ReadinessScenario = 'ready' | 'loading' | 'error';

interface ScreenExamReadinessProps {
  onBackToEquipment: () => void;
  onStartExam: () => void;
  onJumpToScreen: (screen: 'equipment' | 'readiness' | 'exam') => void;
  onNotify: (type: 'info' | 'success' | 'warning' | 'error', title: string, description?: string) => void;
}

export const ScreenExamReadiness: React.FC<ScreenExamReadinessProps> = ({
  onBackToEquipment,
  onStartExam,
  onJumpToScreen,
  onNotify,
}) => {
  const [scenario, setScenario] = useState<ReadinessScenario>('ready');
  const [pledgeAccepted, setPledgeAccepted] = useState(true);

  const handleStartClick = () => {
    if (!pledgeAccepted) {
      onNotify(
        'warning',
        'تایید قوانین و ضوابط الزامی است',
        'لطفاً پیش از شروع آزمون، چک‌باکس موافقت با قوانین و پایش تصویری را علامت بزنید.'
      );
      return;
    }

    setScenario('loading');
    setTimeout(() => {
      setScenario('ready');
      onNotify('success', 'نشست امن آزمون ایجاد شد', 'در حال انتقال به محیط پاسخ‌گویی به سؤالات...');
      onStartExam();
    }, 1400);
  };

  const handleRetryConnect = () => {
    setScenario('loading');
    setTimeout(() => {
      setScenario('ready');
      onNotify('success', 'اتصال با سرور مرکزی برقرار شد', 'اکنون می‌توانید آزمون را آغاز کنید.');
    }, 1000);
  };

  return (
    <div className="bg-surface text-on-surface min-h-screen flex flex-col">
      {/* Header */}
      <header className="fixed top-0 w-full z-50 bg-surface-card/90 backdrop-blur-xl shadow-[0_1px_8px_rgba(0,0,0,0.04)]">
        <div className="h-16 w-full max-w-7xl mx-auto px-6 flex items-center justify-between gap-4">
          <div className="flex items-center gap-2.5">
            <div className="w-9 h-9 rounded-xl bg-primary flex items-center justify-center shadow-[0_2px_8px_rgba(187,0,37,0.2)] shrink-0">
              <span className="material-symbols-outlined text-on-primary text-[22px]">local_mall</span>
            </div>
            <div className="flex flex-col">
              <span className="text-[20px] font-semibold text-primary tracking-tight leading-none">اُکالا</span>
              <span className="text-[11px] font-medium text-text-muted leading-tight mt-0.5">
                سامانه ارزیابی عملیاتی
              </span>
            </div>
          </div>

          <div className="flex items-center gap-3 shrink-0">
            <div className="hidden md:flex items-center gap-1 bg-surface-container p-1 rounded-lg">
              <button
                type="button"
                onClick={() => onJumpToScreen('equipment')}
                className="px-2.5 py-1 rounded-md text-xs font-medium text-text-secondary hover:text-text-primary transition-colors whitespace-nowrap"
              >
                ۱. بررسی تجهیزات
              </button>
              <button
                type="button"
                onClick={() => onJumpToScreen('readiness')}
                className="px-2.5 py-1 rounded-md text-xs font-semibold bg-surface-card text-primary shadow-sm whitespace-nowrap"
              >
                ۲. آمادگی آزمون
              </button>
              <button
                type="button"
                onClick={() => onJumpToScreen('exam')}
                className="px-2.5 py-1 rounded-md text-xs font-medium text-text-secondary hover:text-text-primary transition-colors whitespace-nowrap"
              >
                ۳. محیط آزمون
              </button>
            </div>

            <div className="flex items-center gap-1.5 px-3 py-1 bg-success-bg rounded-full text-success">
              <span className="material-symbols-outlined text-[16px]">lock</span>
              <span className="text-[11px] font-medium whitespace-nowrap">ارتباط امن ۲۵۶ بیتی SSL</span>
            </div>
          </div>
        </div>
      </header>

      {/* Main */}
      <main className="w-full pt-16 flex-1 flex flex-col justify-center items-center px-6 py-8 bg-surface">
        <div className="flex flex-col w-full max-w-5xl mx-auto space-y-6 text-right">
          {/* Interactive Scenario Controller Bar */}
          <aside
            aria-label="شبیه‌ساز وضعیت سیستم"
            className="bg-surface-container-high rounded-xl p-2 shadow-sm flex flex-wrap items-center justify-between gap-2"
          >
            <div className="flex items-center gap-1.5 px-2 text-text-secondary text-[13px] font-semibold">
              <span className="material-symbols-outlined text-[18px] text-tertiary">tune</span>
              <span>پیش‌نمایش سناریوهای بارگذاری و آغاز آزمون:</span>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                onClick={() => setScenario('ready')}
                className={`px-3.5 py-1.5 rounded-lg text-[13px] font-semibold transition-all duration-200 cursor-pointer whitespace-nowrap ${
                  scenario === 'ready'
                    ? 'bg-surface-card text-primary shadow-sm ring-2 ring-primary/20'
                    : 'text-text-muted hover:text-text-primary'
                }`}
              >
                ۱. آماده شروع (پیش‌فرض)
              </button>
              <button
                type="button"
                onClick={() => setScenario('loading')}
                className={`px-3.5 py-1.5 rounded-lg text-[13px] font-semibold transition-all duration-200 cursor-pointer whitespace-nowrap ${
                  scenario === 'loading'
                    ? 'bg-surface-card text-primary shadow-sm ring-2 ring-primary/20'
                    : 'text-text-muted hover:text-text-primary'
                }`}
              >
                ۲. در حال پردازش سرور
              </button>
              <button
                type="button"
                onClick={() => setScenario('error')}
                className={`px-3.5 py-1.5 rounded-lg text-[13px] font-semibold transition-all duration-200 cursor-pointer whitespace-nowrap ${
                  scenario === 'error'
                    ? 'bg-surface-card text-error shadow-sm ring-2 ring-error/20'
                    : 'text-text-muted hover:text-error'
                }`}
              >
                ۳. خطای سرور
              </button>
            </div>
          </aside>

          {/* Stepper (Step 4 of 4: Final Step) */}
          <section className="bg-surface-card rounded-xl p-4 shadow-sm">
            <div className="grid grid-cols-1 md:grid-cols-4 gap-4 relative">
              <div className="flex items-center gap-2.5">
                <div className="w-8 h-8 rounded-full bg-success text-on-primary flex items-center justify-center shrink-0 shadow-sm">
                  <span className="material-symbols-outlined text-[18px]">check</span>
                </div>
                <div className="flex flex-col min-w-0">
                  <span className="text-[11px] text-text-muted">مرحله ۱</span>
                  <span className="text-[13px] font-semibold text-text-primary truncate">تأیید هویت</span>
                </div>
              </div>

              <div className="flex items-center gap-2.5">
                <div className="w-8 h-8 rounded-full bg-success text-on-primary flex items-center justify-center shrink-0 shadow-sm">
                  <span className="material-symbols-outlined text-[18px]">check</span>
                </div>
                <div className="flex flex-col min-w-0">
                  <span className="text-[11px] text-text-muted">مرحله ۲</span>
                  <span className="text-[13px] font-semibold text-text-primary truncate">رضایت‌نامه امنیتی</span>
                </div>
              </div>

              <button
                type="button"
                onClick={onBackToEquipment}
                className="flex items-center gap-2.5 text-right hover:bg-surface rounded-lg p-1 -m-1 transition-colors cursor-pointer"
              >
                <div className="w-8 h-8 rounded-full bg-success text-on-primary flex items-center justify-center shrink-0 shadow-sm">
                  <span className="material-symbols-outlined text-[18px]">check</span>
                </div>
                <div className="flex flex-col min-w-0">
                  <span className="text-[11px] text-text-muted">مرحله ۳</span>
                  <span className="text-[13px] font-semibold text-text-primary truncate">بررسی تجهیزات</span>
                </div>
              </button>

              <div className="flex items-center gap-2.5 bg-primary-light px-3 py-1.5 rounded-lg">
                <div className="w-8 h-8 rounded-full bg-primary text-on-primary flex items-center justify-center shrink-0 shadow-sm">
                  <span className="material-symbols-outlined text-[18px]">flag</span>
                </div>
                <div className="flex flex-col min-w-0">
                  <span className="text-[11px] text-primary font-bold">مرحله ۴ از ۴ (گام نهایی)</span>
                  <span className="text-[13px] text-primary font-bold truncate">آمادگی شروع آزمون</span>
                </div>
              </div>
            </div>
          </section>

          {/* Server Feedback Error Alert */}
          {scenario === 'error' && (
            <div className="bg-error-container text-on-error-container rounded-xl p-4 shadow-sm animate-fade-in">
              <div className="flex items-start gap-3">
                <span className="material-symbols-outlined text-error text-[24px] mt-0.5 shrink-0">error</span>
                <div className="flex-1">
                  <h3 className="text-[16px] font-bold mb-1">خطا در برقراری اتصال با سرور مرکزی آزمون</h3>
                  <p className="text-[13px] opacity-90 leading-relaxed">
                    سامانه موفق به ایجاد نشست امن آزمون نشد (کد خطا:{' '}
                    <span className="font-mono" dir="ltr">
                      ERR_CONN_TIMEOUT_504
                    </span>
                    ). داده‌های احراز هویت و پایش تجهیزات شما محفوظ است. لطفاً وضعیت شبکه خود را بررسی نموده و مجدداً
                    روی دکمه شروع آزمون کلیک فرمایید.
                  </p>
                  <button
                    type="button"
                    onClick={handleRetryConnect}
                    className="mt-3 px-4 py-1.5 bg-primary text-on-primary rounded-lg text-[13px] font-semibold shadow-sm hover:bg-primary-hover transition-colors cursor-pointer"
                  >
                    تلاش مجدد اتصال
                  </button>
                </div>
              </div>
            </div>
          )}

          {/* Page Heading & Subtitle */}
          <section className="space-y-2">
            <div className="flex items-center gap-2.5">
              <div className="w-10 h-10 rounded-xl bg-primary-light text-primary flex items-center justify-center shrink-0">
                <span className="material-symbols-outlined text-[24px]">verified</span>
              </div>
              <h1 className="text-[24px] leading-[34px] font-bold text-text-primary">آمادگی شروع آزمون</h1>
            </div>
            <p className="text-[14px] leading-[22px] text-text-secondary max-w-4xl">
              داوطلب گرامی، تمامی مراحل پیش‌نیاز (احراز هویت، رضایت‌نامه و بررسی سلامت تجهیزات) با موفقیت به پایان رسید.
              لطفاً اطلاعات و ضوابط زیر را با دقت مرور کرده و آزمون را آغاز نمایید.
            </p>
          </section>

          {/* Section C: Compact Readiness Recap */}
          <section className="bg-surface-card rounded-xl p-4 shadow-sm">
            <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
              <div className="flex items-center gap-2 text-text-secondary">
                <span className="material-symbols-outlined text-success text-[20px]">task_alt</span>
                <span className="text-[13px] font-bold">وضعیت تجهیزات و پایش:</span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <div className="flex items-center gap-1.5 bg-success-bg text-success px-3 py-1 rounded-md text-[11px] font-medium">
                  <span className="material-symbols-outlined text-[16px]">videocam</span>
                  <span>دوربین (Webcam): فعال و تأییدشده ✓</span>
                </div>
                <div className="flex items-center gap-1.5 bg-success-bg text-success px-3 py-1 rounded-md text-[11px] font-medium">
                  <span className="material-symbols-outlined text-[16px]">screen_share</span>
                  <span>اشتراک صفحه (Screen Share): فعال و متصل ✓</span>
                </div>
                <div className="flex items-center gap-1.5 bg-success-bg text-success px-3 py-1 rounded-md text-[11px] font-medium">
                  <span className="material-symbols-outlined text-[16px]">badge</span>
                  <span>هویت: احراز هویت موفق ✓</span>
                </div>
              </div>
            </div>
          </section>

          {/* Grid: Section A (Specifications) & Section B (Rules) */}
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
            {/* Section A: Specifications (5 cols) */}
            <section className="lg:col-span-5 bg-surface-card rounded-xl p-6 shadow-sm space-y-4">
              <div className="flex items-center justify-between pb-2 gap-2">
                <h2 className="text-[16px] font-semibold text-text-primary flex items-center gap-1.5">
                  <span className="material-symbols-outlined text-primary text-[20px]">analytics</span>
                  <span>مدت زمان آزمون و ساختار ارزیابی</span>
                </h2>
                <span className="text-[11px] font-medium text-primary shrink-0">رسمی · غیرقابل ویرایش</span>
              </div>

              {/* Allocated Duration Hero Unit */}
              <div className="bg-gradient-to-br from-primary-light/80 via-primary-light/40 to-surface-card rounded-xl p-4 text-center space-y-1.5 relative overflow-hidden">
                <div className="absolute -top-4 -right-4 w-16 h-16 bg-primary/10 rounded-full blur-xl pointer-events-none" />
                <span className="text-[11px] text-text-muted block">زمان تخصیص‌یافته رسمی</span>
                <div className="flex items-center justify-center gap-2 text-primary">
                  <span className="material-symbols-outlined text-[32px]">schedule</span>
                  <span className="text-[32px] leading-[44px] font-bold tracking-tight tabular-nums">۴۵ دقیقه</span>
                </div>
                <p className="text-[11px] text-text-secondary">
                  مدت زمان محاسبه‌شده از زمان تایید نهایی آغاز ارزیابی
                </p>
              </div>

              {/* Exam Metadata Key-Values */}
              <div className="space-y-2.5 bg-surface-container-low rounded-xl p-4">
                <div className="flex items-center justify-between py-1 text-text-secondary">
                  <span className="flex items-center gap-1.5 text-[13px] font-semibold">
                    <span className="material-symbols-outlined text-[18px] text-text-muted">quiz</span>
                    <span>تعداد سؤالات:</span>
                  </span>
                  <span className="text-[15px] text-text-primary font-bold">۲۰ سؤال تخصصی و تحلیلی</span>
                </div>
                <div className="flex items-center justify-between py-1 text-text-secondary">
                  <span className="flex items-center gap-1.5 text-[13px] font-semibold">
                    <span className="material-symbols-outlined text-[18px] text-text-muted">tag</span>
                    <span>کد پیگیری آزمون:</span>
                  </span>
                  <span className="text-[13px] text-text-primary font-bold tracking-wider font-mono" dir="ltr">
                    OKL-TEST-8942
                  </span>
                </div>
                <div className="flex items-center justify-between py-1 text-text-secondary">
                  <span className="flex items-center gap-1.5 text-[13px] font-semibold">
                    <span className="material-symbols-outlined text-[18px] text-text-muted">domain_verification</span>
                    <span>پایش جلسه:</span>
                  </span>
                  <span className="text-[13px] text-success font-semibold">پایش همزمان وب‌کم و تصویر دسکتاپ</span>
                </div>
              </div>

              {/* Test Title Metadata Box */}
              <div className="bg-surface rounded-xl p-3 text-text-secondary">
                <span className="text-[11px] text-text-muted block mb-1">عنوان آزمون تخصصی:</span>
                <span className="text-[13px] text-text-primary font-semibold leading-relaxed">
                  سنجش مهارت‌های تخصصی سفیران و سرپرستان عملیات اُکالا
                </span>
              </div>

              {/* Important Immediate Notice */}
              <div className="flex items-start gap-2 p-3 bg-warning-bg rounded-lg text-text-secondary">
                <span className="material-symbols-outlined text-warning text-[20px] shrink-0 mt-0.5">info</span>
                <p className="text-[11px] leading-relaxed">
                  <strong>توجه مهم:</strong> زمان‌سنج آزمون بلافاصله پس از فشردن دکمه تأیید و پاسخ مثبت سرور آغاز خواهد
                  شد و امکان مکث یا توقف موقت زمان‌سنج وجود ندارد.
                </p>
              </div>
            </section>

            {/* Section B: Rules & Guidelines (7 cols) */}
            <section className="lg:col-span-7 bg-surface-card rounded-xl p-6 shadow-sm space-y-4">
              <div className="flex items-center justify-between pb-2 gap-2">
                <h2 className="text-[16px] font-semibold text-text-primary flex items-center gap-1.5">
                  <span className="material-symbols-outlined text-primary text-[20px]">menu_book</span>
                  <span>راهنمای شرکت در جلسه آزمون و ضوابط اجرایی</span>
                </h2>
                <span className="text-[11px] text-text-muted shrink-0">نسخه دستورالعمل: ۱۴۰۳/۱۱</span>
              </div>

              <div className="space-y-3">
                {[
                  {
                    icon: 'timer',
                    title: '۱. ثبت زمان برخط (Real-Time Countdown)',
                    body: 'زمان آزمون به صورت معکوس در بالای صفحه آزمون نمایش داده می‌شود و با پایان زمان، پاسخ‌ها به صورت خودکار ذخیره و ارسال می‌گردند.',
                  },
                  {
                    icon: 'visibility',
                    title: '۲. پایش هوشمند تجهیزات',
                    body: 'وب‌کم و اشتراک‌گذاری صفحه‌نمایش شما از لحظه شروع رسمی آزمون تا پایان پاسخ‌دهی پایش خواهند شد. لطفاً در طول آزمون از جابه‌جایی تب‌ها یا بستن پنجره اشتراک خودداری فرمایید.',
                  },
                  {
                    icon: 'sync_alt',
                    title: '۳. ناوبری بین سؤالات',
                    body: 'در محیط آزمون پاسخ هر سؤال پس از انتخاب به صورت آنی روی سرور ذخیره می‌شود. لطفاً پیش از تأیید و عبور به سؤال بعدی از گزینه انتخابی خود اطمینان حاصل کنید.',
                  },
                  {
                    icon: 'wifi_tethering',
                    title: '۴. پایداری اتصال اینترنت',
                    body: 'در صورت قطعی لحظه‌ای اینترنت، اتصال مجدد با حفظ سوابق پاسخ‌ها در محدوده زمانی آزمون امکان‌پذیر خواهد بود. سامانه آخرین وضعیت گزینه‌ها را در سرور ذخیره نموده است.',
                  },
                ].map((rule) => (
                  <div
                    key={rule.title}
                    className="flex items-start gap-3 p-2.5 rounded-lg hover:bg-surface transition-colors"
                  >
                    <div className="w-8 h-8 rounded-full bg-primary-light text-primary flex items-center justify-center shrink-0 mt-0.5">
                      <span className="material-symbols-outlined text-[18px]">{rule.icon}</span>
                    </div>
                    <div className="space-y-1">
                      <h3 className="text-[13px] text-text-primary font-bold">{rule.title}</h3>
                      <p className="text-[13px] text-text-secondary leading-relaxed">{rule.body}</p>
                    </div>
                  </div>
                ))}
              </div>

              {/* Integrity Pledge Checklist */}
              <div className="bg-surface-container-low rounded-xl p-4 flex items-center gap-3 mt-4">
                <input
                  id="pledge-agree"
                  type="checkbox"
                  checked={pledgeAccepted}
                  onChange={(e) => setPledgeAccepted(e.target.checked)}
                  className="w-4 h-4 rounded text-primary accent-primary cursor-pointer shrink-0"
                />
                <label htmlFor="pledge-agree" className="text-[12px] text-text-secondary cursor-pointer select-none">
                  کلیه قوانین و ضوابط اجرایی آزمون را خوانده و با نظارت تصویری هوشمند در طول زمان آزمون موافقم.
                </label>
              </div>
            </section>
          </div>

          {/* Section D: Start Confirmation Card */}
          <section className="bg-surface-card rounded-xl p-6 shadow-md space-y-4">
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
              <button
                type="button"
                onClick={onBackToEquipment}
                className="inline-flex items-center justify-center gap-1.5 px-4 py-2.5 rounded-lg text-[13px] font-semibold text-text-secondary bg-surface hover:bg-surface-container transition-colors cursor-pointer"
              >
                <span className="material-symbols-outlined text-[18px] rotate-180">arrow_back</span>
                <span>بازگشت به بررسی تجهیزات</span>
              </button>

              <div className="flex flex-col sm:items-end gap-2">
                {scenario === 'loading' ? (
                  <button
                    type="button"
                    disabled
                    className="inline-flex items-center justify-center gap-2 px-8 py-3 rounded-lg text-[16px] font-bold text-on-primary bg-primary/75 cursor-not-allowed w-full sm:w-auto"
                  >
                    <svg
                      className="animate-spin h-5 w-5 text-on-primary"
                      fill="none"
                      viewBox="0 0 24 24"
                      xmlns="http://www.w3.org/2000/svg"
                    >
                      <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                      <path
                        className="opacity-75"
                        fill="currentColor"
                        d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"
                      />
                    </svg>
                    <span>در حال برقراری ارتباط با سرور و آغاز آزمون...</span>
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={handleStartClick}
                    className="inline-flex items-center justify-center gap-2 px-8 py-3 rounded-lg text-[16px] font-bold text-on-primary bg-primary hover:bg-primary-hover active:scale-[0.99] transition-all shadow-md hover:shadow-lg w-full sm:w-auto cursor-pointer"
                  >
                    <span>تأیید و شروع آزمون</span>
                    <span className="material-symbols-outlined text-[22px]">arrow_back</span>
                  </button>
                )}
              </div>
            </div>

            <div className="pt-1 text-text-muted text-[11px] flex items-center justify-center sm:justify-start gap-1.5">
              <span className="material-symbols-outlined text-[16px] text-text-muted shrink-0">lock_clock</span>
              <span>
                با کلیک بر روی دکمه فوق، درخواست آغاز رسمی آزمون به سرور ارسال شده، تایمر معکوس شروع و ضبط وب‌کم و صفحه
                آغاز می‌گردد.
              </span>
            </div>
          </section>

          {/* Footer Notice */}
          <footer className="pt-2 pb-4 text-center space-y-1.5 text-text-muted text-[11px]">
            <div className="flex items-center justify-center gap-1.5">
              <span className="material-symbols-outlined text-[16px] text-success">verified_user</span>
              <span>کلیه فعالیت‌های این نشست در سامانه نظارت هوشمند اُکالا ثبت و رمزنگاری می‌شود.</span>
            </div>
            <p>© ۱۴۰۴ سامانه ارزیابی عملیاتی اُکالا | کلیه حقوق محفوظ است.</p>
          </footer>
        </div>
      </main>
    </div>
  );
};
