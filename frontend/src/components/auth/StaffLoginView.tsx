import React, { useState } from "react";
import Image from "next/image";
import { useApp } from "../../context/AppContext";
import { StaffLoginError } from "../../lib/staffAuth";
import okalaLoginIcon from "../../app/okala-logo.svg";

export const StaffLoginView: React.FC = () => {
  const { loginStaff } = useApp();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [hasError, setHasError] = useState(false);
  const [errorMsg, setErrorMsg] = useState("");

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!username.trim() || !password) {
      setHasError(true);
      setErrorMsg("لطفاً نام کاربری سازمانی و رمز عبور را کامل وارد نمایید.");
      return;
    }

    setHasError(false);
    setErrorMsg("");
    setIsSubmitting(true);
    try {
      await loginStaff(username.trim(), password);
    } catch (error) {
      setHasError(true);
      if (error instanceof StaffLoginError) {
        switch (error.kind) {
          case "credentials":
            setErrorMsg(
              "نام کاربری یا رمز عبور اشتباه است. لطفاً اطلاعات ورودی خود را بررسی کنید.",
            );
            break;
          case "unsupported-role":
            setErrorMsg("نقش کاربری معتبر نیست و امکان ورود وجود ندارد.");
            break;
          case "network":
            setErrorMsg("ارتباط با سامانه برقرار نشد. لطفاً دوباره تلاش کنید.");
            break;
          default:
            setErrorMsg("ورود در حال حاضر امکان‌پذیر نیست. لطفاً بعداً تلاش کنید.");
        }
      } else {
        setErrorMsg("ورود در حال حاضر امکان‌پذیر نیست. لطفاً بعداً تلاش کنید.");
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  const loadingState = isSubmitting;

  return (
    <div className="staff-login">
      {/* Subtle Ambient Background Accents */}
      <div className="staff-login__ambience">
        <div
          className="staff-login__glow staff-login__glow--top"
          style={{
            background: "radial-gradient(circle, #EC1220 0%, transparent 70%)",
          }}
        />
        <div
          className="staff-login__glow staff-login__glow--bottom"
          style={{
            background: "radial-gradient(circle, #383541 0%, transparent 70%)",
          }}
        />
      </div>

      {/* Main Centered Auth Card */}
      <main className="staff-login__main">
        <div
          className="staff-login__card"
          style={{
            boxShadow:
              "0 20px 45px -12px rgba(40, 37, 46, 0.08), 0 4px 12px -2px rgba(40, 37, 46, 0.03)",
          }}
        >
          <div className="staff-login__brand-stripe" />

          <div className="staff-login__card-body">
            {/* Brand Identity Header */}
            <div className="staff-login__brand">
              <div className="staff-login__mark-wrap">
                <Image
                  className="staff-login__mark"
                  src={okalaLoginIcon}
                  alt="Okala"
                  width={64}
                  height={64}
                  style={{ objectFit: "contain" }}
                />
                {/* <span className="staff-login__brand-tag">
                  اکالا
                </span> */}
              </div>

              <h1 className="staff-login__title">
                ورود به پنل مدیریت و پشتیبانی
              </h1>
              <p className="staff-login__subtitle">
                درگاه واحد ورود کارکنان منابع انسانی و تیم فنی افق کوروش (اکالا)
              </p>
            </div>

            {/* Login Error Alert */}
            {hasError && errorMsg && (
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
                    onChange={(e) => {
                      setUsername(e.target.value);
                      setHasError(false);
                      setErrorMsg("");
                    }}
                    disabled={loadingState}
                    placeholder="نام کاربری سازمانی (مثال: s.hosseini)"
                    dir="ltr"
                    className={`staff-login__input staff-login__input--username ${
                      hasError
                        ? "staff-login__input--error"
                        : "staff-login__input--default"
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
                    type={showPassword ? "text" : "password"}
                    value={password}
                    onChange={(e) => {
                      setPassword(e.target.value);
                      setHasError(false);
                      setErrorMsg("");
                    }}
                    disabled={loadingState}
                    placeholder="••••••••"
                    dir="ltr"
                    className={`staff-login__input staff-login__input--password ${
                      hasError
                        ? "staff-login__input--error"
                        : "staff-login__input--default"
                    }`}
                  />
                  <button
                    type="button"
                    onClick={() => setShowPassword((v) => !v)}
                    className="staff-login__password-toggle"
                    aria-label="نمایش یا مخفی کردن رمز عبور"
                  >
                    <span className="material-symbols-outlined staff-login__icon staff-login__icon--password-toggle">
                      {showPassword ? "visibility_off" : "visibility"}
                    </span>
                  </button>
                </div>
              </div>

              {/* Intelligent Routing Info Callout */}
              {/* <div className="staff-login__routing-note">
                <div className="staff-login__routing-icon">
                  <span className="material-symbols-outlined staff-login__icon staff-login__icon--routing">
                    alt_route
                  </span>
                </div>
                <div>
                  <p className="staff-login__routing-title">
                    تشخیص هوشمند نقش و هدایت خودکار
                  </p>
                  <p className="staff-login__routing-copy">
                    پس از احراز هویت، بسته به سطح دسترسی سازمانی به صورت خودکار
                    به{" "}
                    <span className="staff-login__routing-emphasis">
                      درگاه منابع انسانی
                    </span>
                    ،{" "}
                    <span className="staff-login__routing-emphasis">
                      محیط آزمون‌ها
                    </span>{" "}
                    یا{" "}
                    <span className="staff-login__routing-emphasis">
                      کنسول تیم فنی
                    </span>{" "}
                    هدایت می‌شوید.
                  </p>
                </div>
              </div> */}

              <button
                type="submit"
                disabled={loadingState}
                className="staff-login__submit"
              >
                {loadingState ? (
                  <>
                    <span className="staff-login__spinner" />
                    <span>در حال احراز هویت سازمانی...</span>
                  </>
                ) : (
                  <>
                    <span className="material-symbols-outlined staff-login__icon staff-login__icon--submit">
                      login
                    </span>
                    <span>ورود به سامانه</span>
                  </>
                )}
              </button>
            </form>

            {/* Enterprise Security Cards */}
            {/* <div className="staff-login__security-cards">
              <div className="staff-login__security-card">
                <span className="material-symbols-outlined staff-login__icon staff-login__icon--success">
                  verified_user
                </span>
                <div>
                  <p className="staff-login__security-title">
                    ارتباط رمزنگاری‌شده
                  </p>
                  <p className="staff-login__security-detail">
                    TLS 1.3 سازمانی
                  </p>
                </div>
              </div>
              <div className="staff-login__security-card">
                <span className="material-symbols-outlined staff-login__icon staff-login__icon--info">
                  policy
                </span>
                <div>
                  <p className="staff-login__security-title">ممیزی دسترسی</p>
                  <p className="staff-login__security-detail">
                    کنترل نقش (RBAC)
                  </p>
                </div>
              </div>
            </div> */}
          </div>
        </div>

        {/* IT Support Footer */}
        <div className="staff-login__support-footer">
          <p className="staff-login__support-copy">
            در صورت فراموشی رمز عبور با واحد پشتیبانی فناوری اطلاعات تماس
            بگیرید.
          </p>
        </div>
      </main>

      <div className="staff-login__bottom-spacer" />
    </div>
  );
};
