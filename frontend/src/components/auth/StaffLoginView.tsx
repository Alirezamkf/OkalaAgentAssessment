import React, { useEffect, useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { UserRole } from '../../types';
import { formatTimeCountdownFa } from '../../utils/persian';

type LoginPreviewMode = 'default' | 'error' | 'lockout' | 'loading';

export const StaffLoginView: React.FC = () => {
  const { loginStaff } = useApp();
  const [previewMode, setPreviewMode] = useState<LoginPreviewMode>('default');
  const [username, setUsername] = useState('s.hosseini');
  const [password, setPassword] = useState('Okala@2025');
  const [showPassword, setShowPassword] = useState(false);
  const [lockSeconds, setLockSeconds] = useState(54);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState('');

  useEffect(() => {
    if (previewMode !== 'lockout') return;
    const timer = window.setInterval(() => {
      setLockSeconds((prev) => {
        if (prev <= 1) {
          window.clearInterval(timer);
          return 0;
        }
        return prev - 1;
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [previewMode]);

  const handleModeSwitch = (mode: LoginPreviewMode) => {
    if (mode === 'lockout') setLockSeconds(54);
    setPreviewMode(mode);
    setErrorMsg(
      mode === 'error'
        ? 'نام کاربری یا رمز عبور اشتباه است. لطفاً اطلاعات ورودی خود را بررسی کنید.'
        : '',
    );
    setIsSubmitting(mode === 'loading');
  };

  const handleQuickFill = (uname: string, role: UserRole) => {
    setUsername(uname);
    setPassword('Okala@2025');
    setPreviewMode('default');
    setErrorMsg('');
    loginStaff(uname, role);
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (previewMode === 'lockout' && lockSeconds > 0) return;

    if (!username.trim() || !password.trim()) {
      setPreviewMode('error');
      setErrorMsg('لطفاً نام کاربری سازمانی و رمز عبور را کامل وارد نمایید.');
      return;
    }

    setErrorMsg('');
    setIsSubmitting(true);
    setPreviewMode('loading');
    window.setTimeout(() => {
      setIsSubmitting(false);
      setPreviewMode('default');
      loginStaff(username);
    }, 550);
  };

  const isLocked = previewMode === 'lockout' && lockSeconds > 0;
  const loadingState = isSubmitting || previewMode === 'loading';

  return (
    <div className="staff-login">
      {/* Subtle Ambient Background Accents */}
      <div className="staff-login__ambience">
        <div
          className="staff-login__glow staff-login__glow--top"
          style={{ background: 'radial-gradient(circle, #EC1220 0%, transparent 70%)' }}
        />
        <div
          className="staff-login__glow staff-login__glow--bottom"
          style={{ background: 'radial-gradient(circle, #383541 0%, transparent 70%)' }}
        />
      </div>

      {/* State Preview Bar */}
      <div className="staff-login__preview">
        <div className="staff-login__preview-panel">
          <div className="staff-login__preview-row">
            <span className="staff-login__preview-label">حالت‌های صفحه:</span>
            <div className="staff-login__preview-options">
              {(
                [
                  { id: 'default', label: 'پیش‌فرض' },
                  { id: 'error', label: 'خطای ورود' },
                  { id: 'lockout', label: 'مسدودی موقت' },
                  { id: 'loading', label: 'در حال پردازش' },
                ] as const
              ).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => handleModeSwitch(tab.id)}
                  className={`staff-login__mode-button ${
                    previewMode === tab.id
                      ? 'staff-login__mode-button--active'
                      : 'staff-login__mode-button--idle'
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </div>
          </div>
          <div className="staff-login__preview-row staff-login__preview-row--quick-fill">
            <span className="staff-login__preview-label">ورود سریع نقش:</span>
            <div className="staff-login__preview-options">
              <button
                type="button"
                onClick={() => handleQuickFill('s.hosseini', 'HRManagement')}
                className="staff-login__quick-fill staff-login__quick-fill--management"
              >
                HRManagement
              </button>
              <button
                type="button"
                onClick={() => handleQuickFill('m.sadeghi', 'HR')}
                className="staff-login__quick-fill staff-login__quick-fill--hr"
              >
                کارشناس HR
              </button>
              <button
                type="button"
                onClick={() => handleQuickFill('tech_ops_lead', 'TechnicalOps')}
                className="staff-login__quick-fill staff-login__quick-fill--technical"
              >
                TechnicalOps
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Main Centered Auth Card */}
      <main className="staff-login__main">
        <div
          className="staff-login__card"
          style={{
            boxShadow:
              '0 20px 45px -12px rgba(40, 37, 46, 0.08), 0 4px 12px -2px rgba(40, 37, 46, 0.03)',
          }}
        >
          <div className="staff-login__brand-stripe" />

          <div className="staff-login__card-body">
            {/* Brand Identity Header */}
            <div className="staff-login__brand">
              <div className="staff-login__mark-wrap">
                <div className="staff-login__mark">
                  <svg className="staff-login__mark-svg" viewBox="0 0 48 48" fill="none">
                    <rect width="48" height="48" rx="12" fill="#EC1220" />
                    <path
                      d="M15 24C15 19.0294 19.0294 15 24 15C28.9706 15 33 19.0294 33 24C33 28.9706 28.9706 33 24 33C19.0294 33 15 28.9706 15 24Z"
                      stroke="white"
                      strokeWidth="3.5"
                    />
                    <circle cx="24" cy="24" r="3.5" fill="white" />
                    <path
                      d="M32 13L35 16"
                      stroke="white"
                      strokeWidth="3"
                      strokeLinecap="round"
                    />
                  </svg>
                </div>
                <span className="staff-login__brand-tag">
                  اکالا
                </span>
              </div>

              <h1 className="staff-login__title">
                ورود همکاران سامانه ارزیابی
              </h1>
              <p className="staff-login__subtitle">
                درگاه واحد ورود کارکنان منابع انسانی و تیم فنی افق کوروش (اکالا)
              </p>
            </div>

            {/* Lockout State Banner */}
            {isLocked && (
              <div className="staff-login__alert staff-login__alert--lockout">
                <span className="material-symbols-outlined staff-login__icon staff-login__icon--warning">
                  timer_off
                </span>
                <div className="staff-login__alert-content">
                  <h3 className="staff-login__lockout-title">
                    محدودیت امنیتی موقت ورود
                  </h3>
                  <p className="staff-login__lockout-copy">
                    تعداد تلاش‌های ناموفق بیش از حد مجاز بوده است. لطفاً پس از اتمام زمان انتظار مجدداً
                    تلاش کنید.
                  </p>
                  <div className="staff-login__lockout-timer">
                    <span className="material-symbols-outlined staff-login__icon staff-login__icon--small">schedule</span>
                    <span>امکان تلاش مجدد تا:</span>
                    <span className="tabular-nums staff-login__countdown">
                      {formatTimeCountdownFa(lockSeconds)}
                    </span>
                  </div>
                </div>
              </div>
            )}

            {/* Login Error Alert */}
            {previewMode === 'error' && errorMsg && (
              <div className="staff-login__alert staff-login__alert--error">
                <span className="material-symbols-outlined staff-login__icon staff-login__icon--error">
                  error
                </span>
                <p className="staff-login__error-copy">{errorMsg}</p>
              </div>
            )}

            {/* Login Form */}
            <form onSubmit={handleSubmit} className="staff-login__form">
              <div>
                <label
                  htmlFor="staff-username"
                  className="staff-login__field-label"
                >
                  نام کاربری
                </label>
                <div className="staff-login__input-wrap">
                  <span className="material-symbols-outlined staff-login__input-icon">
                    person
                  </span>
                  <input
                    id="staff-username"
                    type="text"
                    value={username}
                    onChange={(e) => setUsername(e.target.value)}
                    disabled={isLocked || loadingState}
                    placeholder="نام کاربری سازمانی (مثال: s.hosseini)"
                    dir="ltr"
                    className={`staff-login__input staff-login__input--username ${
                      previewMode === 'error'
                        ? 'staff-login__input--error'
                        : 'staff-login__input--default'
                    }`}
                  />
                </div>
              </div>

              <div>
                <label
                  htmlFor="staff-password"
                  className="staff-login__field-label"
                >
                  رمز عبور
                </label>
                <div className="staff-login__input-wrap">
                  <span className="material-symbols-outlined staff-login__input-icon">
                    lock
                  </span>
                  <input
                    id="staff-password"
                    type={showPassword ? 'text' : 'password'}
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    disabled={isLocked || loadingState}
                    placeholder="••••••••"
                    dir="ltr"
                    className={`staff-login__input staff-login__input--password ${
                      previewMode === 'error'
                        ? 'staff-login__input--error'
                        : 'staff-login__input--default'
                    }`}
                  />
                  <button
                    type="button"
                    onClick={() => setShowPassword((v) => !v)}
                    className="staff-login__password-toggle"
                    aria-label="نمایش یا مخفی کردن رمز عبور"
                  >
                    <span className="material-symbols-outlined staff-login__icon staff-login__icon--password-toggle">
                      {showPassword ? 'visibility_off' : 'visibility'}
                    </span>
                  </button>
                </div>
              </div>

              {/* Intelligent Routing Info Callout */}
              <div className="staff-login__routing-note">
                <div className="staff-login__routing-icon">
                  <span className="material-symbols-outlined staff-login__icon staff-login__icon--routing">alt_route</span>
                </div>
                <div>
                  <p className="staff-login__routing-title">
                    تشخیص هوشمند نقش و هدایت خودکار
                  </p>
                  <p className="staff-login__routing-copy">
                    پس از احراز هویت، بسته به سطح دسترسی سازمانی به صورت خودکار به{' '}
                    <span className="staff-login__routing-emphasis">درگاه منابع انسانی</span>،{' '}
                    <span className="staff-login__routing-emphasis">محیط آزمون‌ها</span> یا{' '}
                    <span className="staff-login__routing-emphasis">کنسول تیم فنی</span> هدایت می‌شوید.
                  </p>
                </div>
              </div>

              <button
                type="submit"
                disabled={isLocked || loadingState}
                className="staff-login__submit"
              >
                {loadingState ? (
                  <>
                    <span className="staff-login__spinner" />
                    <span>در حال احراز هویت سازمانی...</span>
                  </>
                ) : (
                  <>
                    <span className="material-symbols-outlined staff-login__icon staff-login__icon--submit">login</span>
                    <span>ورود به سامانه</span>
                  </>
                )}
              </button>
            </form>

            {/* Enterprise Security Cards */}
            <div className="staff-login__security-cards">
              <div className="staff-login__security-card">
                <span className="material-symbols-outlined staff-login__icon staff-login__icon--success">
                  verified_user
                </span>
                <div>
                  <p className="staff-login__security-title">ارتباط رمزنگاری‌شده</p>
                  <p className="staff-login__security-detail">TLS 1.3 سازمانی</p>
                </div>
              </div>
              <div className="staff-login__security-card">
                <span className="material-symbols-outlined staff-login__icon staff-login__icon--info">
                  policy
                </span>
                <div>
                  <p className="staff-login__security-title">ممیزی دسترسی</p>
                  <p className="staff-login__security-detail">کنترل نقش (RBAC)</p>
                </div>
              </div>
            </div>
          </div>
        </div>

        {/* IT Support Footer */}
        <div className="staff-login__support-footer">
          <p className="staff-login__support-copy">
            در صورت فراموشی رمز عبور با واحد پشتیبانی فناوری اطلاعات داخلی (داخلی ۲۴۰۰) تماس بگیرید.
          </p>
          <p className="staff-login__copyright">
            © ۱۴۰۳ گروه صنعتی و فروشگاهی افق کوروش — پلتفرم ارزیابی هوشمند اکالا
          </p>
        </div>
      </main>

      <div className="staff-login__bottom-spacer" />
    </div>
  );
};
