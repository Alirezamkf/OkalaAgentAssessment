import React, { useMemo, useState } from "react";
import { useApp } from "../../context/AppContext";
import type { HrAccount } from "../../types";
import { toFa } from "../../utils/persian";
import { AvatarImg } from "../common/AvatarImg";
import { StaffHeader } from "../common/StaffHeader";

export const HrManagementView: React.FC = () => {
  const {
    currentUser,
    hrAccounts,
    navigate,
    logoutStaff,
    toggleHrAdmin,
    createHrAccount,
    showToast,
  } = useApp();

  const [activeTab, setActiveTab] = useState<"admins" | "create">("admins");
  const [searchQuery, setSearchQuery] = useState("");
  const [sortKey, setSortKey] = useState<"newest" | "name" | "username">(
    "newest",
  );
  const [currentPage, setCurrentPage] = useState(1);

  // Modal state for Grant/Revoke HRAdmin
  const [confirmTarget, setConfirmTarget] = useState<HrAccount | null>(null);

  // Create HR form state
  const [firstName, setFirstName] = useState("");
  const [lastName, setLastName] = useState("");
  const [newUsername, setNewUsername] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [roleTitle, setRoleTitle] = useState("کارشناس منابع انسانی");
  const [showNewPwd, setShowNewPwd] = useState(false);
  const [createdBanner, setCreatedBanner] = useState<HrAccount | null>(null);

  const filteredAccounts = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    const list = hrAccounts.filter((acc) => {
      if (!q) return true;
      const fullName = `${acc.firstName} ${acc.lastName}`.toLowerCase();
      return (
        fullName.includes(q) ||
        acc.username.toLowerCase().includes(q) ||
        acc.roleTitle.toLowerCase().includes(q)
      );
    });

    return [...list].sort((a, b) => {
      if (a.isImmutableRoot) return -1;
      if (b.isImmutableRoot) return 1;
      if (sortKey === "name") {
        return `${a.firstName} ${a.lastName}`.localeCompare(
          `${b.firstName} ${b.lastName}`,
          "fa",
        );
      }
      if (sortKey === "username") {
        return a.username.localeCompare(b.username, "en");
      }
      return b.createdAt - a.createdAt;
    });
  }, [hrAccounts, searchQuery, sortKey]);

  const totalDisplayCount = 18 + hrAccounts.length;

  const generateRandomPassword = () => {
    const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789@#$";
    let pwd = "Okl@";
    for (let i = 0; i < 8; i++) {
      pwd += chars.charAt(Math.floor(Math.random() * chars.length));
    }
    setNewPassword(pwd);
    setShowNewPwd(true);
    showToast("رمز عبور تصادفی امن تولید شد.", "info");
  };

  const handleCreateSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (
      !firstName.trim() ||
      !lastName.trim() ||
      !newUsername.trim() ||
      !newPassword.trim()
    ) {
      showToast("لطفاً تمامی فیلدهای الزامی را تکمیل نمایید.", "warning");
      return;
    }
    const created = createHrAccount({
      firstName,
      lastName,
      username: newUsername,
      roleTitle,
    });
    setCreatedBanner(created);
    setFirstName("");
    setLastName("");
    setNewUsername("");
    setNewPassword("");
  };

  const displayName = currentUser
    ? `${currentUser.firstName} ${currentUser.lastName}`
    : "سارا حسینی";
  const displayRole =
    currentUser?.role === "HRManagement"
      ? "مدیر ارشد منابع انسانی"
      : (currentUser?.roleTitle ?? "مدیر ارشد منابع انسانی");

  return (
    <div className="hr-management">
      <StaffHeader
        title="پنل مدیریت اکالا"
        subtitle="سامانه منابع انسانی و ارزیابی"
        userName={displayName}
        userRole={displayRole}
        profileImage={currentUser?.profileImageReference}
        onLogout={logoutStaff}
      />

      {/* Main Content */}
      <main className="hr-management__main">
        <nav className="mb-6 flex items-center gap-1 overflow-x-auto rounded-xl border border-border-hairline bg-surface-card p-2">
          <button
            type="button"
            onClick={() => navigate("hr-exam", { hrExamSection: "results" })}
            className="whitespace-nowrap rounded-lg px-3 py-2 text-[12px] font-medium text-text-secondary transition-colors hover:bg-surface hover:text-text-main sm:px-3.5 sm:text-[13px]"
          >
            داشبورد ارزیابی
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("admins")}
            className="whitespace-nowrap rounded-lg bg-primary-light px-3 py-2 text-[12px] font-bold text-primary sm:px-3.5 sm:text-[13px]"
          >
            ارزیابان
          </button>
          <button
            type="button"
            onClick={() => navigate("hr-exam", { hrExamSection: "templates" })}
            className="whitespace-nowrap rounded-lg px-3 py-2 text-[12px] font-medium text-text-secondary transition-colors hover:bg-surface hover:text-text-main sm:px-3.5 sm:text-[13px]"
          >
            شاخص‌ها و فرم‌ها
          </button>
          <button
            type="button"
            onClick={() =>
              navigate("hr-exam", { hrExamSection: "exam-report" })
            }
            className="whitespace-nowrap rounded-lg px-3 py-2 text-[12px] font-medium text-text-secondary transition-colors hover:bg-surface hover:text-text-main sm:px-3.5 sm:text-[13px]"
          >
            گزارش‌های عملکرد
          </button>
          <button
            type="button"
            onClick={() => navigate("portal-home")}
            className="mr-auto inline-flex items-center gap-1 whitespace-nowrap rounded-lg px-3 py-2 text-[12px] font-medium text-text-secondary transition-colors hover:bg-surface hover:text-text-main sm:px-3.5 sm:text-[13px]"
          >
            <span className="material-symbols-outlined text-[16px]">home</span>
            <span>بازگشت به صفحه اصلی</span>
          </button>
        </nav>

        {/* Hero Banner */}
        <section className="hr-management__hero">
          <div className="hr-management__hero-copy">
            <h1 className="hr-management__page-title">مدیریت حساب‌های HR</h1>
            <p className="hr-management__page-description">
              تعریف کارشناسان جدید منابع انسانی و مدیریت دسترسی ادمین (HRAdmin)
              جهت تعریف آزمون و بررسی گزارش‌ها
            </p>
          </div>

          {/* Tab Switcher */}
          <div className="hr-management__tab-switcher">
            <button
              type="button"
              onClick={() => setActiveTab("admins")}
              className={`hr-management__tab ${
                activeTab === "admins"
                  ? "hr-management__tab--active"
                  : "hr-management__tab--idle"
              }`}
            >
              <span className="material-symbols-outlined hr-management__tab-icon">
                admin_panel_settings
              </span>
              <span>مدیریت ادمین</span>
            </button>
            <button
              type="button"
              onClick={() => {
                setActiveTab("create");
                setCreatedBanner(null);
              }}
              className={`hr-management__tab ${
                activeTab === "create"
                  ? "hr-management__tab--active"
                  : "hr-management__tab--idle"
              }`}
            >
              <span className="material-symbols-outlined hr-management__tab-icon">
                person_add
              </span>
              <span>تعریف HR</span>
            </button>
          </div>
        </section>

        {/* Tab 1: Admin Management */}
        {activeTab === "admins" && (
          <section className="hr-management__accounts-card">
            {/* Toolbar */}
            <div className="hr-management__toolbar">
              <div className="hr-management__filters">
                <div className="hr-management__search-wrap">
                  <span className="material-symbols-outlined hr-management__search-icon">
                    search
                  </span>
                  <input
                    type="text"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="جستجو بر اساس نام یا نام کاربری..."
                    className="hr-management__search-input"
                  />
                </div>

                <select
                  value={sortKey}
                  onChange={(e) =>
                    setSortKey(e.target.value as "newest" | "name" | "username")
                  }
                  className="hr-management__sort-select"
                >
                  <option value="newest">مرتب‌سازی: جدیدترین</option>
                  <option value="name">مرتب‌سازی: نام (الف-ی)</option>
                  <option value="username">مرتب‌سازی: نام کاربری (A-Z)</option>
                </select>
              </div>

              <div className="hr-management__account-count">
                <span className="hr-management__account-count-dot" />
                <span className="hr-management__account-count-text tabular-nums">
                  {toFa(totalDisplayCount)} حساب فعال HR
                </span>
              </div>
            </div>

            {/* Table */}
            <div className="hr-management__table-scroll">
              <table className="hr-management__table">
                <thead>
                  <tr className="hr-management__table-heading-row">
                    <th className="hr-management__table-cell--account">
                      نام و نام خانوادگی
                    </th>
                    <th>نام کاربری</th>
                    <th>سمت سازمانی</th>
                    <th className="hr-management__table-cell--center">
                      وضعیت دسترسی ادمین
                    </th>
                    <th className="hr-management__table-cell--actions">
                      عملیات دسترسی
                    </th>
                  </tr>
                </thead>
                <tbody className="hr-management__table-body">
                  {filteredAccounts.map((acc) => {
                    const initials = `${acc.firstName[0] ?? ""}${acc.lastName[0] ?? ""}`;
                    return (
                      <tr
                        key={acc.id}
                        className={`hr-management__account-row ${
                          acc.isImmutableRoot
                            ? "hr-management__account-row--root"
                            : "hr-management__account-row--standard"
                        }`}
                      >
                        <td className="hr-management__table-cell hr-management__table-cell--account">
                          <div className="hr-management__account-identity">
                            <AvatarImg
                              src={acc.avatarUrl}
                              alt={`${acc.firstName} ${acc.lastName}`}
                              initials={initials}
                              className="hr-management__account-avatar"
                            />
                            <div>
                              <p className="hr-management__account-name">
                                {acc.firstName} {acc.lastName}
                              </p>
                              {acc.isImmutableRoot && (
                                <span className="hr-management__immutable-badge">
                                  مدیر ارشد سیستم
                                </span>
                              )}
                            </div>
                          </div>
                        </td>
                        <td
                          className="hr-management__table-cell hr-management__username"
                          dir="ltr"
                        >
                          {acc.username}
                        </td>
                        <td className="hr-management__table-cell hr-management__role-title">
                          {acc.roleTitle}
                        </td>
                        <td className="hr-management__table-cell hr-management__table-cell--center">
                          {acc.isAdmin ? (
                            <span className="hr-management__admin-status hr-management__admin-status--enabled">
                              <span className="hr-management__status-dot" />
                              دارای دسترسی HRAdmin
                            </span>
                          ) : (
                            <span className="hr-management__admin-status hr-management__admin-status--standard">
                              کاربر عادی HR
                            </span>
                          )}
                        </td>
                        <td className="hr-management__table-cell hr-management__table-cell--actions">
                          {acc.isImmutableRoot ? (
                            <span className="hr-management__immutable-status">
                              <span className="material-symbols-outlined hr-management__action-icon">
                                lock
                              </span>
                              ریشه غیرقابل تغییر (حفظ همیشگی)
                            </span>
                          ) : acc.isAdmin ? (
                            <button
                              type="button"
                              onClick={() => setConfirmTarget(acc)}
                              className="hr-management__permission-button hr-management__permission-button--revoke"
                            >
                              <span className="material-symbols-outlined hr-management__action-icon">
                                remove_moderator
                              </span>
                              <span>لغو دسترسی HRAdmin</span>
                            </button>
                          ) : (
                            <button
                              type="button"
                              onClick={() => setConfirmTarget(acc)}
                              className="hr-management__permission-button hr-management__permission-button--grant"
                            >
                              <span className="material-symbols-outlined hr-management__action-icon">
                                add_moderator
                              </span>
                              <span>اعطای دسترسی HRAdmin</span>
                            </button>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                  {filteredAccounts.length === 0 && (
                    <tr>
                      <td colSpan={5} className="hr-management__empty-state">
                        هیچ کاربری مطابق با جستجوی شما یافت نشد.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>

            {/* Pagination Footer */}
            <div className="hr-management__pagination">
              <span className="hr-management__pagination-summary">
                نمایش ۱ تا {toFa(filteredAccounts.length)} از{" "}
                {toFa(totalDisplayCount)} کاربر فعال
              </span>
              <div className="hr-management__pagination-controls">
                {[1, 2, 3].map((p) => (
                  <button
                    key={p}
                    type="button"
                    onClick={() => setCurrentPage(p)}
                    className={`hr-management__page-button tabular-nums ${
                      currentPage === p
                        ? "hr-management__page-button--active"
                        : "hr-management__page-button--idle"
                    }`}
                  >
                    {toFa(p)}
                  </button>
                ))}
              </div>
            </div>
          </section>
        )}

        {/* Tab 2: Create HR User */}
        {activeTab === "create" && (
          <section className="hr-management__create-card">
            <div className="hr-management__create-heading">
              <div className="hr-management__create-icon-box">
                <span className="material-symbols-outlined hr-management__create-icon">
                  person_add
                </span>
              </div>
              <div className="hr-management__create-heading-copy">
                <h2 className="hr-management__create-title">
                  تعریف حساب کاربری جدید HR
                </h2>
                <p className="hr-management__create-description">
                  حساب‌های جدید به‌صورت پیش‌فرض با سطح دسترسی استاندارد منابع
                  انسانی ایجاد می‌شوند.
                </p>
              </div>
            </div>

            {createdBanner && (
              <div className="hr-management__created-banner">
                <span className="material-symbols-outlined hr-management__created-icon">
                  check_circle
                </span>
                <div className="hr-management__created-copy">
                  <p className="hr-management__created-title">
                    حساب کاربری {createdBanner.firstName}{" "}
                    {createdBanner.lastName} با موفقیت ایجاد شد.
                  </p>
                  <p className="hr-management__created-detail">
                    نام کاربری:{" "}
                    <span className="hr-management__created-username">
                      {createdBanner.username}
                    </span>{" "}
                    — می‌توانید از تب «مدیریت ادمین» وضعیت دسترسی ادمین را برای
                    این کاربر تنظیم کنید.
                  </p>
                </div>
              </div>
            )}

            <form
              onSubmit={handleCreateSubmit}
              className="hr-management__create-form"
            >
              <div className="hr-management__create-fields">
                <div>
                  <label className="hr-management__field-label">نام *</label>
                  <input
                    type="text"
                    value={firstName}
                    onChange={(e) => setFirstName(e.target.value)}
                    placeholder="مثال: آرمان"
                    className="hr-management__field-input"
                  />
                </div>
                <div>
                  <label className="hr-management__field-label">
                    نام خانوادگی *
                  </label>
                  <input
                    type="text"
                    value={lastName}
                    onChange={(e) => setLastName(e.target.value)}
                    placeholder="مثال: کریمی"
                    className="hr-management__field-input"
                  />
                </div>
              </div>

              <div className="hr-management__create-fields">
                <div>
                  <label className="hr-management__field-label">
                    نام کاربری سازمانی *
                  </label>
                  <input
                    type="text"
                    dir="ltr"
                    value={newUsername}
                    onChange={(e) => setNewUsername(e.target.value)}
                    placeholder="a.karimi"
                    className="hr-management__field-input hr-management__field-input--ltr"
                  />
                </div>
                <div>
                  <label className="hr-management__field-label">
                    عنوان شغلی
                  </label>
                  <input
                    type="text"
                    value={roleTitle}
                    onChange={(e) => setRoleTitle(e.target.value)}
                    placeholder="کارشناس منابع انسانی"
                    className="hr-management__field-input"
                  />
                </div>
              </div>

              <div>
                <div className="hr-management__password-heading">
                  <label className="hr-management__field-label hr-management__field-label--password">
                    رمز عبور اولیه *
                  </label>
                  <button
                    type="button"
                    onClick={generateRandomPassword}
                    className="hr-management__generate-password"
                  >
                    <span className="material-symbols-outlined hr-management__generate-password-icon">
                      password
                    </span>
                    <span>تولید رمز تصادفی</span>
                  </button>
                </div>
                <div className="hr-management__password-wrap">
                  <input
                    type={showNewPwd ? "text" : "password"}
                    dir="ltr"
                    value={newPassword}
                    onChange={(e) => setNewPassword(e.target.value)}
                    placeholder="حداقل ۸ کاراکتر ترکیبی"
                    className="hr-management__field-input hr-management__field-input--password"
                  />
                  <button
                    type="button"
                    onClick={() => setShowNewPwd((v) => !v)}
                    className="hr-management__password-visibility"
                  >
                    <span className="material-symbols-outlined hr-management__visibility-icon">
                      {showNewPwd ? "visibility_off" : "visibility"}
                    </span>
                  </button>
                </div>
              </div>

              <div className="hr-management__form-actions">
                <button
                  type="button"
                  onClick={() => setActiveTab("admins")}
                  className="hr-management__form-cancel"
                >
                  بازگشت به لیست
                </button>
                <button type="submit" className="hr-management__form-submit">
                  <span className="material-symbols-outlined hr-management__submit-icon">
                    check
                  </span>
                  <span>ثبت و ایجاد حساب کاربری</span>
                </button>
              </div>
            </form>
          </section>
        )}
      </main>

      {/* Grant / Revoke Confirmation Modal */}
      {confirmTarget && (
        <div
          className="hr-management__confirm-overlay"
          onClick={() => setConfirmTarget(null)}
        >
          <div
            className="hr-management__confirm-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="hr-management__confirm-heading">
              <div
                className={`hr-management__confirm-icon-box ${
                  confirmTarget.isAdmin
                    ? "hr-management__confirm-icon-box--revoke"
                    : "hr-management__confirm-icon-box--grant"
                }`}
              >
                <span className="material-symbols-outlined hr-management__confirm-icon">
                  {confirmTarget.isAdmin ? "remove_moderator" : "add_moderator"}
                </span>
              </div>
              <div>
                <h3 className="hr-management__confirm-title">
                  {confirmTarget.isAdmin
                    ? "لغو دسترسی HRAdmin"
                    : "اعطای دسترسی HRAdmin"}
                </h3>
                <p className="hr-management__confirm-copy">
                  آیا از {confirmTarget.isAdmin ? "لغو" : "اعطای"} سطح دسترسی{" "}
                  <span className="hr-management__confirm-emphasis">
                    HRAdmin
                  </span>{" "}
                  برای کاربر{" "}
                  <span className="hr-management__confirm-emphasis">
                    {confirmTarget.firstName} {confirmTarget.lastName}
                  </span>{" "}
                  اطمینان دارید؟
                </p>
              </div>
            </div>

            <div className="hr-management__confirm-actions">
              <button
                type="button"
                onClick={() => setConfirmTarget(null)}
                className="hr-management__confirm-cancel"
              >
                انصراف
              </button>
              <button
                type="button"
                onClick={() => {
                  toggleHrAdmin(confirmTarget.id);
                  setConfirmTarget(null);
                }}
                className={`hr-management__confirm-submit ${
                  confirmTarget.isAdmin
                    ? "hr-management__confirm-submit--revoke"
                    : "hr-management__confirm-submit--grant"
                }`}
              >
                {confirmTarget.isAdmin
                  ? "تأیید و لغو دسترسی"
                  : "تأیید و اعطای دسترسی"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
