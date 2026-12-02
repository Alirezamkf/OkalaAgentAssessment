import React, { useEffect, useRef, useState } from 'react';
import candidatePortrait from '../../assets/images/candidate_webcam_portrait_1795960082310.jpg';

export type EquipmentSimState = 'all-ready' | 'cam-error' | 'screen-error' | 'permission-denied';

interface ScreenEquipmentCheckProps {
  onNextStep: () => void;
  onJumpToScreen: (screen: 'equipment' | 'readiness' | 'exam') => void;
  onNotify: (type: 'info' | 'success' | 'warning' | 'error', title: string, description?: string) => void;
}

const CANDIDATE_PORTRAIT_URL = candidatePortrait.src;

export const ScreenEquipmentCheck: React.FC<ScreenEquipmentCheckProps> = ({
  onNextStep,
  onJumpToScreen,
  onNotify,
}) => {
  const [simState, setSimState] = useState<EquipmentSimState>('all-ready');
  const [imgFailed, setImgFailed] = useState(false);
  const [liveCamStream, setLiveCamStream] = useState<MediaStream | null>(null);
  const [liveScreenStream, setLiveScreenStream] = useState<MediaStream | null>(null);
  const [isTestingCam, setIsTestingCam] = useState(false);
  const [isTestingScreen, setIsTestingScreen] = useState(false);

  const videoRef = useRef<HTMLVideoElement | null>(null);
  const screenVideoRef = useRef<HTMLVideoElement | null>(null);

  useEffect(() => {
    if (videoRef.current && liveCamStream) {
      videoRef.current.srcObject = liveCamStream;
    }
  }, [liveCamStream]);

  useEffect(() => {
    if (screenVideoRef.current && liveScreenStream) {
      screenVideoRef.current.srcObject = liveScreenStream;
    }
  }, [liveScreenStream]);

  useEffect(() => {
    return () => {
      liveCamStream?.getTracks().forEach((t) => t.stop());
      liveScreenStream?.getTracks().forEach((t) => t.stop());
    };
  }, [liveCamStream, liveScreenStream]);

  const camReady = simState === 'all-ready' || simState === 'screen-error';
  const screenReady = simState === 'all-ready' || simState === 'cam-error';
  const bothReady = camReady && screenReady;

  const handleRetryCamera = async () => {
    setIsTestingCam(true);
    try {
      if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
        const stream = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
        liveCamStream?.getTracks().forEach((t) => t.stop());
        setLiveCamStream(stream);
        setSimState(screenReady ? 'all-ready' : 'screen-error');
        onNotify('success', 'دوربین واقعی متصل شد', 'جریان تصویر زنده وب‌کم با موفقیت تأیید گردید.');
      } else {
        setSimState(screenReady ? 'all-ready' : 'screen-error');
        onNotify('success', 'وضعیت دوربین تأیید شد', 'پایش تصویر وب‌کم در وضعیت آماده قرار گرفت.');
      }
    } catch {
      setSimState(screenReady ? 'all-ready' : 'screen-error');
      onNotify(
        'info',
        'حالت شبیه‌سازی دوربین فعال شد',
        'دسترسی سخت‌افزاری در این مرورگر مسدود بود؛ تصویر پیش‌نمایش استاندارد جایگزین شد.'
      );
    } finally {
      setIsTestingCam(false);
    }
  };

  const handleStartScreenShare = async () => {
    setIsTestingScreen(true);
    try {
      if (navigator.mediaDevices && navigator.mediaDevices.getDisplayMedia) {
        const stream = await navigator.mediaDevices.getDisplayMedia({ video: true });
        liveScreenStream?.getTracks().forEach((t) => t.stop());
        setLiveScreenStream(stream);
        stream.getVideoTracks()[0]?.addEventListener('ended', () => {
          setLiveScreenStream(null);
        });
        setSimState(camReady ? 'all-ready' : 'cam-error');
        onNotify('success', 'اشتراک صفحه‌نمایش فعال شد', 'تصویر دسکتاپ شما با موفقیت متصل گردید.');
      } else {
        setSimState(camReady ? 'all-ready' : 'cam-error');
        onNotify('success', 'اشتراک صفحه تأیید شد', 'جریان تصویر دسکتاپ در وضعیت آماده قرار گرفت.');
      }
    } catch {
      setSimState(camReady ? 'all-ready' : 'cam-error');
      onNotify(
        'info',
        'پیش‌نمایش استاندارد اشتراک صفحه فعال شد',
        'شبیه‌ساز محیط اشتراک صفحه تمام‌صفحه آماده ارزیابی است.'
      );
    } finally {
      setIsTestingScreen(false);
    }
  };

  const handleSimulationSelect = (state: EquipmentSimState) => {
    setSimState(state);
    if (state === 'cam-error' || state === 'permission-denied') {
      liveCamStream?.getTracks().forEach((t) => t.stop());
      setLiveCamStream(null);
    }
    if (state === 'screen-error' || state === 'permission-denied') {
      liveScreenStream?.getTracks().forEach((t) => t.stop());
      setLiveScreenStream(null);
    }
  };

  return (
    <div className="bg-surface text-on-surface min-h-screen flex flex-col justify-between">
      {/* Header */}
      <header className="w-full bg-surface-container-lowest/85 backdrop-blur-xl shadow-[0_1px_8px_rgba(0,0,0,0.04)] sticky top-0 z-50">
        <div className="h-16 max-w-7xl mx-auto px-6 flex items-center justify-between gap-4">
          <div className="flex items-center gap-3 min-w-0">
            <div className="w-9 h-9 rounded-xl bg-primary flex items-center justify-center text-on-primary shadow-sm shrink-0">
              <span className="material-symbols-outlined text-[20px]">verified_user</span>
            </div>
            <div className="flex flex-col text-right min-w-0">
              <span className="text-[16px] font-semibold text-on-surface leading-tight truncate">
                افق کوروش | اکالا
              </span>
              <span className="text-[11px] font-medium text-on-surface-variant truncate">
                سامانه ارزیابی داوطلبان عملیاتی
              </span>
            </div>
          </div>

          <div className="flex items-center gap-3 shrink-0">
            <div className="hidden md:flex items-center gap-1 bg-surface-container p-1 rounded-lg">
              <button
                type="button"
                onClick={() => onJumpToScreen('equipment')}
                className="px-2.5 py-1 rounded-md text-xs font-semibold bg-surface-card text-primary shadow-sm whitespace-nowrap"
              >
                ۱. بررسی تجهیزات
              </button>
              <button
                type="button"
                onClick={() => onJumpToScreen('readiness')}
                className="px-2.5 py-1 rounded-md text-xs font-medium text-text-secondary hover:text-text-primary transition-colors whitespace-nowrap"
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

            <div className="flex items-center gap-2 bg-success-bg px-3.5 py-1 rounded-full border border-success/20 shrink-0">
              <span className="material-symbols-outlined text-success text-[16px]">lock</span>
              <span className="text-[11px] font-medium text-success whitespace-nowrap">
                ارتباط امن و پایش لحظه‌ای
              </span>
            </div>
          </div>
        </div>
      </header>

      {/* Main Content */}
      <main className="flex-1 w-full max-w-5xl mx-auto px-6 py-8 flex flex-col justify-center items-center">
        <div className="flex flex-col w-full">
          {/* Interactive State Reviewer Bar */}
          <div className="w-full bg-surface-container rounded-xl p-2.5 mb-6 flex flex-wrap items-center justify-between gap-2 shadow-sm">
            <div className="flex items-center gap-2 px-2">
              <span className="material-symbols-outlined text-primary text-[20px]">tune</span>
              <span className="text-[13px] font-semibold text-on-surface">
                حالت‌های پیش‌نمایش ناظر آزمون (شبیه‌ساز وضعیت سیستم):
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {(
                [
                  { id: 'all-ready', label: '۱. هر دو مؤلفه آماده (پیش‌فرض)' },
                  { id: 'cam-error', label: '۲. خطای وب‌کم' },
                  { id: 'screen-error', label: '۳. عدم اشتراک صفحه' },
                  { id: 'permission-denied', label: '۴. لغو مجوز توسط کاربر' },
                ] as const
              ).map((item) => (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => handleSimulationSelect(item.id)}
                  className={`px-3.5 py-1.5 rounded-lg text-[11px] font-medium transition-all whitespace-nowrap cursor-pointer ${
                    simState === item.id
                      ? 'bg-primary text-on-primary shadow-sm'
                      : 'bg-surface-container-lowest text-text-secondary hover:bg-primary-light hover:text-primary'
                  }`}
                >
                  {item.label}
                </button>
              ))}
            </div>
          </div>

          {/* Candidate Journey Stepper (Step 3 of 4) */}
          <div className="w-full bg-surface-card rounded-xl p-4 mb-6 shadow-sm">
            <div className="grid grid-cols-4 gap-2 relative">
              {/* Step 1 */}
              <div className="flex items-center gap-2">
                <div className="w-8 h-8 rounded-full bg-success text-on-primary flex items-center justify-center shrink-0">
                  <span className="material-symbols-outlined text-[18px]">check</span>
                </div>
                <div className="hidden sm:flex flex-col min-w-0">
                  <span className="text-[11px] text-success font-semibold">مرحله ۱: تکمیل شد</span>
                  <span className="text-[15px] font-semibold text-text-primary truncate">تأیید هویت</span>
                </div>
              </div>

              {/* Step 2 */}
              <div className="flex items-center gap-2">
                <div className="w-8 h-8 rounded-full bg-success text-on-primary flex items-center justify-center shrink-0">
                  <span className="material-symbols-outlined text-[18px]">check</span>
                </div>
                <div className="hidden sm:flex flex-col min-w-0">
                  <span className="text-[11px] text-success font-semibold">مرحله ۲: تکمیل شد</span>
                  <span className="text-[15px] font-semibold text-text-primary truncate">رضایت‌نامه امنیتی</span>
                </div>
              </div>

              {/* Step 3 (Active) */}
              <div className="flex items-center gap-2 relative">
                <div className="w-8 h-8 rounded-full bg-primary text-on-primary flex items-center justify-center shrink-0 shadow-sm ring-4 ring-primary/20">
                  <span className="text-[13px] font-semibold tabular-nums">۳</span>
                </div>
                <div className="flex flex-col min-w-0">
                  <span className="text-[11px] text-primary font-bold">مرحله ۳ از ۴ (جاری)</span>
                  <span className="text-[15px] font-bold text-primary truncate">بررسی تجهیزات</span>
                </div>
              </div>

              {/* Step 4 */}
              <button
                type="button"
                onClick={() => {
                  if (bothReady) onNextStep();
                  else
                    onNotify(
                      'warning',
                      'تجهیزات آماده نیستند',
                      'برای رفتن به مرحله ۴، ابتدا وضعیت وب‌کم و اشتراک صفحه را تأیید کنید.'
                    );
                }}
                className={`flex items-center gap-2 text-right transition-opacity ${
                  bothReady ? 'opacity-80 hover:opacity-100 cursor-pointer' : 'opacity-50 cursor-not-allowed'
                }`}
              >
                <div className="w-8 h-8 rounded-full bg-surface-container text-text-muted flex items-center justify-center shrink-0">
                  <span className="text-[13px] font-semibold tabular-nums">۴</span>
                </div>
                <div className="hidden sm:flex flex-col min-w-0">
                  <span className="text-[11px] text-text-muted">مرحله نهایی</span>
                  <span className="text-[15px] font-semibold text-text-muted truncate">شروع آزمون</span>
                </div>
              </button>
            </div>
          </div>

          {/* Header & Instructions */}
          <div className="w-full flex flex-col items-start gap-1.5 mb-6">
            <div className="flex items-center gap-2">
              <span className="material-symbols-outlined text-primary text-[28px]">hardware</span>
              <h1 className="text-[24px] leading-[34px] text-text-primary font-bold">
                بررسی تجهیزات قبل از آزمون
              </h1>
            </div>
            <p className="text-[14px] leading-[22px] text-text-secondary">
              داوطلب گرامی، برای تضمین کیفیت ارزیابی لطفاً عملکرد وب‌کم و دسترسی اشتراک صفحه‌نمایش را بررسی و تأیید
              نمایید. ادامه فرآیند منوط به تایید اتصال هر دو مؤلفه به صورت همزمان می‌باشد.
            </p>
          </div>

          {/* 2-Column Preflight Modules Grid */}
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6 w-full mb-6 items-stretch">
            {/* Module A: Webcam Check */}
            <div className="bg-surface-card rounded-xl p-4 lg:p-6 shadow-sm flex flex-col justify-between">
              <div>
                {/* Module Header */}
                <div className="flex items-center justify-between mb-4 gap-2">
                  <div className="flex items-center gap-2.5 min-w-0">
                    <div className="w-9 h-9 rounded-xl bg-primary-light text-primary flex items-center justify-center shrink-0">
                      <span className="material-symbols-outlined text-[22px]">videocam</span>
                    </div>
                    <div className="flex flex-col min-w-0">
                      <span className="text-[16px] font-semibold text-text-primary truncate">
                        بررسی وب‌کم (Webcam)
                      </span>
                      <span className="text-[11px] font-medium text-text-muted">احراز هویت پیوسته چهره</span>
                    </div>
                  </div>
                  <span className="text-[11px] font-medium text-text-muted shrink-0">مستقل از صفحه</span>
                </div>

                {/* Video Frame Viewfinder */}
                <div className="relative w-full aspect-video rounded-xl overflow-hidden bg-inverse-surface shadow-inner flex items-center justify-center mb-4">
                  {camReady ? (
                    <div className="absolute inset-0 w-full h-full flex items-center justify-center">
                      {liveCamStream ? (
                        <video
                          ref={videoRef}
                          autoPlay
                          playsInline
                          muted
                          className="w-full h-full object-cover scale-x-[-1]"
                        />
                      ) : !imgFailed ? (
                        <img
                          src={CANDIDATE_PORTRAIT_URL}
                          alt="نمای دوربین داوطلب آماده ارزیابی در محیط کار آرام"
                          referrerPolicy="no-referrer"
                          onError={() => setImgFailed(true)}
                          className="w-full h-full object-cover"
                        />
                      ) : (
                        <div className="w-full h-full bg-gradient-to-br from-slate-800 via-slate-900 to-slate-950 flex flex-col items-center justify-center text-white/80 gap-2">
                          <span className="material-symbols-outlined text-[48px]">person</span>
                          <span className="text-xs">پیش‌نمایش دوربین داوطلب</span>
                        </div>
                      )}

                      {/* Silhouette and Framing Corners */}
                      <div className="absolute inset-0 pointer-events-none p-4 flex flex-col justify-between">
                        <div className="flex justify-between w-full">
                          <div className="w-6 h-6 border-t-2 border-r-2 border-success rounded-tr" />
                          <div className="w-6 h-6 border-t-2 border-l-2 border-success rounded-tl" />
                        </div>
                        <div className="self-center w-36 h-44 sm:w-40 sm:h-48 border-2 border-dashed border-success/70 rounded-full flex items-center justify-center">
                          <span className="text-[11px] font-medium text-success bg-inverse-surface/75 px-2.5 py-0.5 rounded-md">
                            محل قرارگیری چهره
                          </span>
                        </div>
                        <div className="flex justify-between w-full">
                          <div className="w-6 h-6 border-b-2 border-r-2 border-success rounded-br" />
                          <div className="w-6 h-6 border-b-2 border-l-2 border-success rounded-bl" />
                        </div>
                      </div>

                      {/* Bottom Live Badge Overlay */}
                      <div className="absolute bottom-3 inset-x-3 bg-inverse-surface/90 backdrop-blur-md rounded-lg px-3 py-1.5 flex items-center justify-between text-on-primary">
                        <div className="flex items-center gap-1.5">
                          <span className="material-symbols-outlined text-success text-[16px]">sensors</span>
                          <span className="text-[11px] font-medium">
                            {liveCamStream ? 'وب‌کم واقعی متصل است' : 'دسترسی دوربین فعال است'}
                          </span>
                        </div>
                        <span className="text-[11px] text-surface-container-highest font-mono" dir="ltr">
                          HD Web Camera (720p)
                        </span>
                      </div>
                    </div>
                  ) : (
                    <div className="absolute inset-0 w-full h-full bg-inverse-surface/95 flex flex-col items-center justify-center p-4 text-center">
                      <div className="w-12 h-12 rounded-full bg-error-container text-error flex items-center justify-center mb-2.5">
                        <span className="material-symbols-outlined text-[28px]">videocam_off</span>
                      </div>
                      <span className="text-[16px] text-on-error font-bold mb-1">دسترسی به دوربین مسدود است</span>
                      <p className="text-[13px] text-surface-dim max-w-xs mb-4 leading-relaxed">
                        {simState === 'permission-denied'
                          ? 'مجوز دسترسی توسط کاربر لغو شده است. لطفاً دسترسی دوربین را از نوار آدرس مرورگر فعال نمایید.'
                          : 'مرورگر شما مجوز اتصال به وب‌کم را رد کرده یا دستگاه توسط برنامه دیگری در حال استفاده است.'}
                      </p>
                      <button
                        type="button"
                        onClick={handleRetryCamera}
                        disabled={isTestingCam}
                        className="px-4 py-1.5 rounded-lg bg-primary hover:bg-primary-hover text-on-primary text-[13px] font-semibold flex items-center gap-1.5 shadow-sm transition-colors cursor-pointer"
                      >
                        <span className={`material-symbols-outlined text-[18px] ${isTestingCam ? 'animate-spin' : ''}`}>
                          refresh
                        </span>
                        <span>تلاش مجدد و صدور مجوز</span>
                      </button>
                    </div>
                  )}
                </div>

                {/* Camera Status Indicators */}
                <div className="flex flex-col gap-1.5 mb-4">
                  <div className="flex items-center justify-between py-1.5 bg-surface rounded-lg px-3">
                    <span className="text-[13px] text-text-secondary">مجوز دسترسی مرورگر:</span>
                    {camReady ? (
                      <span className="text-[11px] font-medium text-success bg-success-bg px-2.5 py-0.5 rounded-md flex items-center gap-1">
                        <span className="material-symbols-outlined text-[14px]">check_circle</span>
                        <span>تأیید شد (فعال)</span>
                      </span>
                    ) : (
                      <span className="text-[11px] font-medium text-error bg-error-container/40 px-2.5 py-0.5 rounded-md flex items-center gap-1">
                        <span className="material-symbols-outlined text-[14px]">
                          {simState === 'permission-denied' ? 'block' : 'cancel'}
                        </span>
                        <span>{simState === 'permission-denied' ? 'مجوز لغو شده' : 'خطا در دسترسی'}</span>
                      </span>
                    )}
                  </div>
                  <div className="flex items-center justify-between py-1.5 bg-surface rounded-lg px-3">
                    <span className="text-[13px] text-text-secondary">کیفیت تصویر ارسالی:</span>
                    <span className="text-[11px] font-medium text-text-primary tabular-nums">
                      {camReady ? '۷۲۰p استاندارد / ۳۰ فریم' : 'بدون سیگنال ورودی'}
                    </span>
                  </div>
                </div>
              </div>

              {/* Camera Action Controls */}
              <div className="pt-2 flex items-center gap-2">
                <button
                  type="button"
                  onClick={handleRetryCamera}
                  disabled={isTestingCam}
                  className="w-full py-2.5 px-4 bg-surface-container hover:bg-surface-container-high text-text-primary text-[13px] font-semibold rounded-lg flex items-center justify-center gap-1.5 transition-colors cursor-pointer"
                >
                  <span className={`material-symbols-outlined text-[18px] ${isTestingCam ? 'animate-spin' : ''}`}>
                    cameraswitch
                  </span>
                  <span>{isTestingCam ? 'در حال بررسی دوربین...' : 'تغییر دوربین / تست مجدد'}</span>
                </button>
              </div>
            </div>

            {/* Module B: Screen Sharing Check */}
            <div className="bg-surface-card rounded-xl p-4 lg:p-6 shadow-sm flex flex-col justify-between">
              <div>
                {/* Module Header */}
                <div className="flex items-center justify-between mb-4 gap-2">
                  <div className="flex items-center gap-2.5 min-w-0">
                    <div className="w-9 h-9 rounded-xl bg-info-bg text-info flex items-center justify-center shrink-0">
                      <span className="material-symbols-outlined text-[22px]">screen_share</span>
                    </div>
                    <div className="flex flex-col min-w-0">
                      <span className="text-[16px] font-semibold text-text-primary truncate">
                        اشتراک صفحه‌نمایش (Screen Sharing)
                      </span>
                      <span className="text-[11px] font-medium text-text-muted">نظارت بر محیط کاربری داوطلب</span>
                    </div>
                  </div>
                  <span className="text-[11px] font-medium text-text-muted shrink-0">مستقل از وب‌کم</span>
                </div>

                {/* Screen Share Viewport Container */}
                <div className="relative w-full aspect-video rounded-xl overflow-hidden bg-inverse-surface shadow-inner flex items-center justify-center mb-4">
                  {screenReady ? (
                    <div className="absolute inset-0 w-full h-full flex flex-col items-center justify-center bg-slate-900">
                      {liveScreenStream ? (
                        <video ref={screenVideoRef} autoPlay playsInline muted className="w-full h-full object-cover" />
                      ) : (
                        <div className="w-full h-full p-2.5 bg-gradient-to-tr from-slate-900 via-slate-800 to-slate-900 flex flex-col justify-between relative overflow-hidden">
                          {/* Simulated Window Mockup */}
                          <div className="w-4/5 h-3/4 mx-auto mt-2 bg-surface-card/95 rounded-lg shadow-2xl p-2.5 flex flex-col gap-1.5 opacity-95">
                            <div className="flex items-center justify-between pb-1.5 border-b border-border-light">
                              <div className="flex items-center gap-1.5">
                                <span className="w-2 h-2 rounded-full bg-error" />
                                <span className="w-2 h-2 rounded-full bg-warning" />
                                <span className="w-2 h-2 rounded-full bg-success" />
                              </div>
                              <span className="text-[10px] font-mono text-text-muted" dir="ltr">
                                Okala Assessment Portal - Candidate #8491
                              </span>
                            </div>
                            <div className="flex-1 bg-surface rounded p-2.5 flex flex-col gap-1.5">
                              <div className="w-2/3 h-2 bg-surface-container-high rounded" />
                              <div className="w-1/2 h-2 bg-surface-container rounded" />
                              <div className="mt-2 grid grid-cols-3 gap-1.5">
                                <div className="h-9 bg-surface-container-high rounded" />
                                <div className="h-9 bg-surface-container rounded" />
                                <div className="h-9 bg-surface-container rounded" />
                              </div>
                            </div>
                          </div>

                          <div className="absolute inset-0 flex items-center justify-center pointer-events-none opacity-15">
                            <span className="material-symbols-outlined text-[72px] text-on-primary">desktop_windows</span>
                          </div>

                          {/* Bottom Screen Info Overlay */}
                          <div className="relative bg-inverse-surface/90 backdrop-blur-md rounded-lg px-3 py-1.5 flex items-center justify-between text-on-primary z-10">
                            <div className="flex items-center gap-1.5">
                              <span className="material-symbols-outlined text-success text-[16px]">cast_connected</span>
                              <span className="text-[11px] font-medium">
                                صفحه‌نمایش با موفقیت به اشتراک گذاشته شد
                              </span>
                            </div>
                            <span className="text-[11px] text-surface-container-highest">تمام صفحه (فعال)</span>
                          </div>
                        </div>
                      )}
                    </div>
                  ) : (
                    <div className="absolute inset-0 w-full h-full bg-inverse-surface/95 flex flex-col items-center justify-center p-4 text-center">
                      <div className="w-12 h-12 rounded-full bg-warning-bg text-warning flex items-center justify-center mb-2.5">
                        <span className="material-symbols-outlined text-[28px]">stop_screen_share</span>
                      </div>
                      <span className="text-[16px] text-on-primary font-bold mb-1">
                        صفحه‌نمایش به اشتراک گذاشته نشده است
                      </span>
                      <p className="text-[13px] text-surface-dim max-w-xs mb-4 leading-relaxed">
                        برای آغاز آزمون باید کل صفحه‌نمایش (Entire Screen) خود را با سامانه به اشتراک بگذارید.
                      </p>
                      <button
                        type="button"
                        onClick={handleStartScreenShare}
                        disabled={isTestingScreen}
                        className="px-4 py-1.5 rounded-lg bg-primary hover:bg-primary-hover text-on-primary text-[13px] font-semibold flex items-center gap-1.5 shadow-sm transition-colors cursor-pointer"
                      >
                        <span className="material-symbols-outlined text-[18px]">screen_share</span>
                        <span>شروع اشتراک‌گذاری کل صفحه</span>
                      </button>
                    </div>
                  )}
                </div>

                {/* Screen Status Indicators */}
                <div className="flex flex-col gap-1.5 mb-4">
                  <div className="flex items-center justify-between py-1.5 bg-surface rounded-lg px-3">
                    <span className="text-[13px] text-text-secondary">وضعیت استریم صفحه:</span>
                    {screenReady ? (
                      <span className="text-[11px] font-medium text-success bg-success-bg px-2.5 py-0.5 rounded-md flex items-center gap-1">
                        <span className="material-symbols-outlined text-[14px]">check_circle</span>
                        <span>تأیید شد (فعال)</span>
                      </span>
                    ) : simState === 'permission-denied' ? (
                      <span className="text-[11px] font-medium text-error bg-error-container/40 px-2.5 py-0.5 rounded-md flex items-center gap-1">
                        <span className="material-symbols-outlined text-[14px]">block</span>
                        <span>اشتراک لغو شد</span>
                      </span>
                    ) : (
                      <span className="text-[11px] font-medium text-warning bg-warning-bg px-2.5 py-0.5 rounded-md flex items-center gap-1">
                        <span className="material-symbols-outlined text-[14px]">hourglass_empty</span>
                        <span>در انتظار اشتراک</span>
                      </span>
                    )}
                  </div>
                  <div className="flex items-center justify-between py-1.5 bg-surface rounded-lg px-3">
                    <span className="text-[13px] text-text-secondary">محدوده اشتراک انتخابی:</span>
                    <span className="text-[11px] font-medium text-text-primary">
                      {screenReady ? 'تمام صفحه (کل دسکتاپ)' : 'انتخاب نشده'}
                    </span>
                  </div>
                </div>
              </div>

              {/* Screen Action Controls */}
              <div className="pt-2 flex items-center gap-2">
                <button
                  type="button"
                  onClick={handleStartScreenShare}
                  disabled={isTestingScreen}
                  className="w-full py-2.5 px-4 bg-surface-container hover:bg-surface-container-high text-text-primary text-[13px] font-semibold rounded-lg flex items-center justify-center gap-1.5 transition-colors cursor-pointer"
                >
                  <span className="material-symbols-outlined text-[18px]">cast_connected</span>
                  <span>{isTestingScreen ? 'در حال اتصال صفحه...' : 'تغییر پنجره / شروع مجدد اشتراک'}</span>
                </button>
              </div>
            </div>
          </div>

          {/* Unified Readiness & Validation Summary Card */}
          <div className="w-full bg-surface-card rounded-xl p-4 lg:p-6 shadow-sm flex flex-col gap-4">
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-3 border-b border-surface-container-highest">
              <div className="flex items-center gap-2">
                <span className="material-symbols-outlined text-primary text-[22px]">checklist</span>
                <span className="text-[16px] text-text-primary font-bold">خلاصه وضعیت آمادگی نهایی تجهیزات</span>
              </div>
              <div className="flex flex-wrap items-center gap-4">
                <div className="flex items-center gap-1.5">
                  <span
                    className={`material-symbols-outlined text-[18px] ${
                      camReady ? 'text-success' : 'text-error'
                    }`}
                  >
                    {camReady ? 'check_circle' : simState === 'permission-denied' ? 'block' : 'cancel'}
                  </span>
                  <span className={`text-[12px] font-medium ${camReady ? 'text-text-secondary' : 'text-error'}`}>
                    {camReady ? 'وب‌کم: متصل و مجاز' : 'وب‌کم: ناموفق'}
                  </span>
                </div>
                <div className="flex items-center gap-1.5">
                  <span
                    className={`material-symbols-outlined text-[18px] ${
                      screenReady
                        ? 'text-success'
                        : simState === 'permission-denied'
                        ? 'text-error'
                        : 'text-warning'
                    }`}
                  >
                    {screenReady
                      ? 'check_circle'
                      : simState === 'permission-denied'
                      ? 'block'
                      : 'hourglass_empty'}
                  </span>
                  <span
                    className={`text-[12px] font-medium ${
                      screenReady
                        ? 'text-text-secondary'
                        : simState === 'permission-denied'
                        ? 'text-error'
                        : 'text-warning'
                    }`}
                  >
                    {screenReady ? 'اشتراک صفحه: فعال' : 'اشتراک صفحه: غیرفعال'}
                  </span>
                </div>
              </div>
            </div>

            {/* Security & Privacy Reassurance Notice Banner */}
            <div className="w-full bg-info-bg/50 rounded-xl p-4 flex items-start gap-3">
              <div className="w-8 h-8 rounded-lg bg-info-bg text-info flex items-center justify-center shrink-0 mt-0.5">
                <span className="material-symbols-outlined text-[20px]">privacy_tip</span>
              </div>
              <div className="flex flex-col gap-1">
                <span className="text-[13px] text-text-primary font-bold">توجه مهم و الزامات امنیتی آزمون:</span>
                <p className="text-[13px] text-text-secondary leading-relaxed">
                  در این مرحله هیچ‌گونه ضبطی آغاز نمی‌شود، تایمر آزمون کاملاً غیرفعال است و هیچ سوالی نمایش داده
                  نخواهد شد. همچنین دسترسی به میکروفون درخواست نمی‌شود. ضبط وب‌کم و تصویر تنها پس از فشردن دکمه رسمی
                  ورود به آزمون در گام بعد آغاز خواهد شد.
                </p>
              </div>
            </div>

            {/* Main Navigation Actions Bar */}
            <div className="flex flex-col sm:flex-row items-center justify-between gap-4 pt-1">
              <button
                type="button"
                onClick={() =>
                  onNotify(
                    'info',
                    'مرحله ۲ (رضایت‌نامه امنیتی) پیش‌تر تأیید شده است',
                    'احراز هویت و امضای دیجیتال رضایت‌نامه شما در سیستم ثبت گردیده است.'
                  )
                }
                className="w-full sm:w-auto px-6 py-2.5 rounded-lg bg-surface-container hover:bg-surface-container-high text-text-primary text-[13px] font-semibold flex items-center justify-center gap-1.5 transition-colors cursor-pointer"
              >
                <span className="material-symbols-outlined text-[18px]">arrow_forward</span>
                <span>بازگشت به مرحله قبل (رضایت‌نامه)</span>
              </button>

              <div className="flex flex-col sm:items-end w-full sm:w-auto gap-1.5">
                <button
                  type="button"
                  disabled={!bothReady}
                  onClick={onNextStep}
                  className={`w-full sm:w-auto px-8 py-3 rounded-lg text-[16px] font-semibold flex items-center justify-center gap-2 transition-all ${
                    bothReady
                      ? 'bg-primary hover:bg-primary-hover text-on-primary shadow-md active:scale-[0.98] cursor-pointer'
                      : 'bg-surface-container-high text-text-muted cursor-not-allowed opacity-70'
                  }`}
                >
                  <span>ادامه و ورود به مرحله بعد</span>
                  <span className="material-symbols-outlined text-[20px]">arrow_back</span>
                </button>
                <span
                  className={`text-[11px] text-center sm:text-left ${
                    bothReady ? 'text-success' : simState === 'screen-error' ? 'text-warning' : 'text-error'
                  }`}
                >
                  {bothReady
                    ? 'هر دو مؤلفه تأیید شده‌اند. آماده ورود به مرحله آزمون.'
                    : simState === 'cam-error'
                    ? 'برای فعال شدن دکمه، ابتدا خطای وب‌کم را رفع نمایید.'
                    : simState === 'screen-error'
                    ? 'برای فعال شدن دکمه، لطفاً صفحه نمایش خود را به اشتراک بگذارید.'
                    : 'مجوزهای لازم جهت سنجش امن برقرار نیست. لطفاً تنظیمات مرورگر را بررسی نمایید.'}
                </span>
              </div>
            </div>
          </div>
        </div>
      </main>

      {/* Footer */}
      <footer className="w-full bg-surface-container-lowest shadow-[0_-1px_6px_rgba(0,0,0,0.02)] py-5 mt-auto">
        <div className="max-w-7xl mx-auto px-6 flex flex-col sm:flex-row items-center justify-between gap-3">
          <div className="flex items-center gap-2 text-on-surface-variant text-[13px] font-medium">
            <span className="material-symbols-outlined text-[18px] text-tertiary">security</span>
            <span>محیط ارزیابی دارای گواهی رمزنگاری ۲۵۶ بیتی SSL فعال می‌باشد</span>
          </div>
          <div className="text-[11px] text-on-surface-variant">
            © ۲۰۲۵ گروه صنعتی گلرنگ - فروشگاه‌های زنجیره‌ای افق کوروش (اکالا). کلیه حقوق محفوظ است.
          </div>
        </div>
      </footer>
    </div>
  );
};
