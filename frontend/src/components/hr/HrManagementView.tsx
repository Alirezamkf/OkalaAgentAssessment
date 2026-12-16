"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Image from "next/image";
import Link from "next/link";
import { useApp } from "../../context/AppContext";
import {
  changeHrAdminRole,
  createHrAccount as createHrAccountRequest,
  createTechnicalSupportAccount,
  deleteUnattachedProfileImage,
  fetchProfileImage,
  listHrAccounts,
  uploadProfileImage,
  type BackendStaffRole,
  type CreatableHrRole,
  type HrAccountListItem,
} from "../../services/hrAccounts";
import { toFa } from "../../utils/persian";
import { AvatarImg } from "../common/AvatarImg";
import { StaffHeader } from "../common/StaffHeader";

type AccountKind = "HR" | "TechnicalSupport";
type ActiveTab = "accounts" | "create";

interface CreatedAccountNotice {
  id: number;
  firstName: string;
  lastName: string;
  username: string;
  role: BackendStaffRole;
}

const PROFILE_IMAGE_MAX_BYTES = 5 * 1024 * 1024;
const PROFILE_IMAGE_TYPES = ["image/jpeg", "image/png"];
const ACCOUNT_PAGE_SIZE = 25;

const roleLabels: Record<string, string> = {
  HR: "منابع انسانی",
  HRAdmin: "مدیر منابع انسانی",
  HRManagement: "مدیر ارشد منابع انسانی",
  TechnicalSupport: "تیم فنی",
};

function isApiError(error: unknown): error is Error {
  return error instanceof Error;
}

const AuthenticatedProfileAvatar: React.FC<{
  reference: string | null;
  alt: string;
  initials: string;
  className: string;
}> = ({ reference, alt, initials, className }) => {
  const [loadedImage, setLoadedImage] = useState<{
    reference: string;
    url: string;
  }>();

  useEffect(() => {
    if (!reference) {
      return;
    }

    const controller = new AbortController();
    let objectUrl: string | undefined;
    void fetchProfileImage(reference, controller.signal)
      .then((blob) => {
        if (!controller.signal.aborted) {
          objectUrl = URL.createObjectURL(blob);
          setLoadedImage({ reference, url: objectUrl });
        }
      })
      .catch(() => undefined);

    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [reference]);

  return (
    <AvatarImg
      src={loadedImage?.reference === reference ? loadedImage.url : undefined}
      alt={alt}
      initials={initials}
      className={className}
    />
  );
};

export const HrManagementView: React.FC = () => {
  const { currentUser, navigate, logoutStaff, showToast } = useApp();
  const isHrManagement = currentUser?.role === "HRManagement";
  const canManageAccounts = isHrManagement || currentUser?.role === "HRAdmin";

  const [activeTab, setActiveTab] = useState<ActiveTab>("accounts");
  const [searchQuery, setSearchQuery] = useState("");
  const [accountKindFilter, setAccountKindFilter] = useState<
    "all" | AccountKind
  >("all");
  const [sortKey, setSortKey] = useState<"name" | "username">("name");
  const [page, setPage] = useState(1);
  const [accounts, setAccounts] = useState<HrAccountListItem[]>([]);
  const [accountsTotal, setAccountsTotal] = useState(0);
  const [isLoadingAccounts, setIsLoadingAccounts] = useState(true);
  const [accountsError, setAccountsError] = useState<string | null>(null);
  const [confirmTarget, setConfirmTarget] = useState<HrAccountListItem | null>(
    null,
  );
  const [isChangingRole, setIsChangingRole] = useState(false);

  const [accountKind, setAccountKind] = useState<AccountKind>("HR");
  const [newRole, setNewRole] = useState<CreatableHrRole>("HR");
  const [firstName, setFirstName] = useState("");
  const [lastName, setLastName] = useState("");
  const [newUsername, setNewUsername] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [position, setPosition] = useState("");
  const [showNewPassword, setShowNewPassword] = useState(false);
  const [isCreatingAccount, setIsCreatingAccount] = useState(false);
  const [profileImage, setProfileImage] = useState<File | null>(null);
  const [profileImagePreview, setProfileImagePreview] = useState<string | null>(
    null,
  );
  const [createdAccount, setCreatedAccount] =
    useState<CreatedAccountNotice | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  useEffect(
    () => () => {
      if (profileImagePreview) URL.revokeObjectURL(profileImagePreview);
    },
    [profileImagePreview],
  );

  const loadAccounts = useCallback(
    async (signal?: AbortSignal, requestedPage = page): Promise<boolean> => {
      setIsLoadingAccounts(true);
      try {
        const result = await listHrAccounts(
          {
            search: searchQuery.trim() || undefined,
            account_type:
              accountKindFilter === "all" ? undefined : accountKindFilter,
            sort: sortKey,
            page: requestedPage,
            page_size: ACCOUNT_PAGE_SIZE,
          },
          signal,
        );
        setAccounts(result.items);
        setAccountsTotal(result.total);
        setAccountsError(null);
        return true;
      } catch (error) {
        if (!signal?.aborted) {
          const message = isApiError(error)
            ? error.message
            : "دریافت فهرست حساب‌ها ناموفق بود.";
          setAccountsError(message);
        }
        return false;
      } finally {
        if (!signal?.aborted) setIsLoadingAccounts(false);
      }
    },
    [accountKindFilter, page, searchQuery, sortKey],
  );

  useEffect(() => {
    if (!canManageAccounts || activeTab !== "accounts") return;
    const controller = new AbortController();
    const timeout = window.setTimeout(
      () => void loadAccounts(controller.signal),
      searchQuery.trim() ? 250 : 0,
    );
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [activeTab, canManageAccounts, loadAccounts, searchQuery]);

  const displayName = currentUser
    ? `${currentUser.firstName} ${currentUser.lastName}`
    : "";
  const displayRole = currentUser?.roleTitle ?? "";

  const handleProfileImageChange = (
    event: React.ChangeEvent<HTMLInputElement>,
  ) => {
    const file = event.target.files?.[0];
    if (!file) return;

    if (!PROFILE_IMAGE_TYPES.includes(file.type)) {
      showToast("فرمت تصویر باید JPEG یا PNG باشد.", "warning");
      event.target.value = "";
      return;
    }
    if (file.size > PROFILE_IMAGE_MAX_BYTES) {
      showToast("حجم تصویر نباید بیشتر از ۵ مگابایت باشد.", "warning");
      event.target.value = "";
      return;
    }
    setProfileImage(file);
    setProfileImagePreview(URL.createObjectURL(file));
  };

  const clearProfileImage = () => {
    setProfileImage(null);
    setProfileImagePreview(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const generateRandomPassword = () => {
    const chars = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789@#$";
    const randomValues = new Uint32Array(12);
    crypto.getRandomValues(randomValues);
    const password = Array.from(
      randomValues,
      (value) => chars[value % chars.length],
    ).join("");
    setNewPassword(password);
    setShowNewPassword(true);
    showToast("رمز عبور تصادفی تولید شد.", "info");
  };

  const handleCreateSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!canManageAccounts) {
      showToast("شما مجوز ایجاد حساب ندارید.", "error");
      return;
    }
    if (
      !firstName.trim() ||
      !lastName.trim() ||
      !newUsername.trim() ||
      !newPassword.trim() ||
      !position.trim()
    ) {
      showToast("لطفاً همه فیلدهای الزامی را تکمیل کنید.", "warning");
      return;
    }
    if (newPassword.length < 8) {
      showToast("رمز عبور باید حداقل ۸ کاراکتر باشد.", "warning");
      return;
    }
    setIsCreatingAccount(true);
    let uploadedReference: string | undefined;
    try {
      if (profileImage) {
        const uploaded = await uploadProfileImage(profileImage);
        uploadedReference = uploaded.profile_image_reference;
      }
      const requestFields = {
        username: newUsername.trim(),
        password: newPassword,
        first_name: firstName.trim(),
        last_name: lastName.trim(),
        position: position.trim(),
        ...(uploadedReference
          ? { profile_image_reference: uploadedReference }
          : {}),
      };
      const result =
        accountKind === "TechnicalSupport"
          ? await createTechnicalSupportAccount(requestFields)
          : await createHrAccountRequest({
              ...requestFields,
              role: isHrManagement ? newRole : "HR",
            });
      setCreatedAccount({
        id: result.id,
        firstName: firstName.trim(),
        lastName: lastName.trim(),
        username: result.username,
        role: result.role,
      });
      setFirstName("");
      setLastName("");
      setNewUsername("");
      setNewPassword("");
      setPosition("");
      setNewRole("HR");
      clearProfileImage();
      showToast("حساب با موفقیت در Backend ایجاد شد.", "success");
      setPage(1);
      await loadAccounts(undefined, 1);
    } catch (error) {
      if (uploadedReference) {
        try {
          await deleteUnattachedProfileImage(uploadedReference);
        } catch {
          showToast(
            "ساخت حساب ناموفق بود و تصویر بارگذاری‌شده پاک‌سازی نشد.",
            "warning",
          );
        }
      }
      showToast(
        isApiError(error)
          ? `ایجاد حساب ناموفق بود: ${error.message}`
          : "ارتباط با سرویس ایجاد حساب برقرار نشد.",
        "error",
      );
    } finally {
      setIsCreatingAccount(false);
    }
  };

  const handleRoleChange = async () => {
    if (!isHrManagement || !confirmTarget || isChangingRole) return;
    setIsChangingRole(true);
    try {
      const grant = confirmTarget.role !== "HRAdmin";
      await changeHrAdminRole(confirmTarget.id, grant);
      showToast(
        grant
          ? "دسترسی HRAdmin با موفقیت اعطا شد."
          : "دسترسی HRAdmin با موفقیت لغو شد.",
        "success",
      );
      setConfirmTarget(null);
      await loadAccounts();
    } catch (error) {
      showToast(
        isApiError(error)
          ? `تغییر نقش انجام نشد: ${error.message}`
          : "ارتباط با سرویس مدیریت نقش برقرار نشد.",
        "error",
      );
    } finally {
      setIsChangingRole(false);
    }
  };

  return (
    <div className="hr-management">
      <StaffHeader
        title="پنل مدیریت اکالا"
        subtitle="سامانه منابع انسانی و ارزیابی"
        userName={displayName}
        userRole={displayRole}
        userSystemRole={currentUser?.role ?? null}
        profileImage={currentUser?.profileImageReference}
        onLogout={logoutStaff}
        onDashboard={() => navigate("portal-home")}
      />

      <main className="hr-management__main">
        {/* <nav className="mb-6 flex items-center gap-1 overflow-x-auto rounded-xl border border-border-hairline bg-surface-card p-2">
          <button
            type="button"
            onClick={() => navigate("hr-exam", { hrExamSection: "results" })}
            className="whitespace-nowrap rounded-lg px-3 py-2 text-[12px] font-medium text-text-secondary transition-colors hover:bg-surface hover:text-text-main sm:px-3.5 sm:text-[13px]"
          >
            داشبورد ارزیابی
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("accounts")}
            className={`whitespace-nowrap rounded-lg px-3 py-2 text-[12px] font-bold sm:px-3.5 sm:text-[13px] ${
              activeTab === "accounts"
                ? "bg-primary-light text-primary"
                : "text-text-secondary hover:bg-surface hover:text-text-main"
            }`}
          >
            مدیریت حساب‌ها
          </button>
          <button
            type="button"
            onClick={() => setActiveTab("create")}
            className={`whitespace-nowrap rounded-lg px-3 py-2 text-[12px] font-bold sm:px-3.5 sm:text-[13px] ${
              activeTab === "create"
                ? "bg-primary-light text-primary"
                : "text-text-secondary hover:bg-surface hover:text-text-main"
            }`}
          >
            تعریف حساب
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
        </nav> */}

        <section className="hr-management__hero">
          <div className="hr-management__hero-copy">
            <h1 className="hr-management__page-title">مدیریت حساب‌ها</h1>
            <p className="hr-management__page-description">
              مدیریت حساب‌های منابع انسانی و تیم فنی با اعمال سطح دسترسی متناسب
              با نقش شما
            </p>
          </div>
          <div className="hr-management__tab-switcher">
            <button
              type="button"
              onClick={() => setActiveTab("accounts")}
              className={`hr-management__tab ${
                activeTab === "accounts"
                  ? "hr-management__tab--active"
                  : "hr-management__tab--idle"
              }`}
            >
              <span className="material-symbols-outlined hr-management__tab-icon">
                manage_accounts
              </span>
              <span>فهرست حساب‌ها</span>
            </button>
            <Link
              href="/hr/telegram"
              className="hr-management__tab hr-management__tab--idle"
              aria-label="اتصال حساب به تلگرام"
            >
              <span className="material-symbols-outlined hr-management__tab-icon">
                send
              </span>
              <span>اتصال تلگرام</span>
            </Link>
            {canManageAccounts && (
              <button
                type="button"
                onClick={() => {
                  setActiveTab("create");
                  setCreatedAccount(null);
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
                <span>تعریف حساب جدید</span>
              </button>
            )}
          </div>
        </section>

        {!canManageAccounts ? (
          <section className="hr-management__accounts-card" role="alert">
            <p className="hr-management__empty-state">
              نقش شما اجازه دسترسی به مدیریت حساب‌ها را ندارد.
            </p>
          </section>
        ) : activeTab === "accounts" ? (
          <section className="hr-management__accounts-card">
            <div className="hr-management__toolbar">
              <div className="hr-management__filters">
                <div className="hr-management__search-wrap">
                  <span className="material-symbols-outlined hr-management__search-icon">
                    search
                  </span>
                  <input
                    type="search"
                    value={searchQuery}
                    onChange={(event) => {
                      setSearchQuery(event.target.value);
                      setPage(1);
                    }}
                    placeholder="جستجو بر اساس نام، نام کاربری یا سمت..."
                    className="hr-management__search-input"
                    aria-label="جستجو در حساب‌ها"
                  />
                </div>
                <select
                  value={accountKindFilter}
                  onChange={(event) => {
                    setAccountKindFilter(
                      event.target.value as "all" | AccountKind,
                    );
                    setPage(1);
                  }}
                  className="hr-management__sort-select"
                  aria-label="فیلتر نوع حساب"
                >
                  <option value="all">همه انواع حساب</option>
                  <option value="HR">منابع انسانی</option>
                  <option value="TechnicalSupport">تیم فنی</option>
                </select>
                <select
                  value={sortKey}
                  onChange={(event) => {
                    setSortKey(event.target.value as "name" | "username");
                    setPage(1);
                  }}
                  className="hr-management__sort-select"
                  aria-label="مرتب‌سازی حساب‌ها"
                >
                  <option value="name">مرتب‌سازی: نام</option>
                  <option value="username">مرتب‌سازی: نام کاربری</option>
                </select>
              </div>
              <div className="hr-management__account-count">
                <span className="hr-management__account-count-dot" />
                <span className="hr-management__account-count-text">
                  فهرست حساب‌ها
                </span>
              </div>
            </div>

            <div className="hr-management__table-scroll">
              <table className="hr-management__table">
                <thead>
                  <tr className="hr-management__table-heading-row">
                    <th className="hr-management__table-cell--account">
                      نام و نام خانوادگی
                    </th>
                    <th>نام کاربری</th>
                    <th>سمت شغلی</th>
                    <th>نوع حساب و نقش</th>
                    <th className="hr-management__table-cell--actions">
                      عملیات
                    </th>
                  </tr>
                </thead>
                <tbody className="hr-management__table-body">
                  {accounts.map((account) => {
                    const isTechnical = account.role === "TechnicalSupport";
                    const initials = `${account.first_name[0] ?? ""}${account.last_name[0] ?? ""}`;
                    return (
                      <tr
                        key={account.id}
                        className="hr-management__account-row hr-management__account-row--standard"
                      >
                        <td className="hr-management__table-cell hr-management__table-cell--account">
                          <div className="hr-management__account-identity">
                            <AuthenticatedProfileAvatar
                              reference={account.profile_image_reference}
                              alt={`${account.first_name} ${account.last_name}`}
                              initials={initials}
                              className="hr-management__account-avatar"
                            />
                            <p className="hr-management__account-name">
                              {account.first_name} {account.last_name}
                            </p>
                          </div>
                        </td>
                        <td
                          className="hr-management__table-cell hr-management__username"
                          dir="ltr"
                        >
                          {account.username}
                        </td>
                        <td className="hr-management__table-cell hr-management__role-title">
                          {account.position}
                        </td>
                        <td className="hr-management__table-cell">
                          <span className="hr-management__admin-status hr-management__admin-status--standard">
                            {isTechnical ? "تیم فنی" : "منابع انسانی"} —{" "}
                            {roleLabels[account.role]}
                          </span>
                        </td>
                        <td className="hr-management__table-cell hr-management__table-cell--actions">
                          {isHrManagement &&
                            !isTechnical &&
                            !account.is_system_account && (
                              <button
                                type="button"
                                onClick={() => setConfirmTarget(account)}
                                className={`hr-management__permission-button ${
                                  account.role === "HRAdmin"
                                    ? "hr-management__permission-button--revoke"
                                    : "hr-management__permission-button--grant"
                                }`}
                              >
                                <span className="material-symbols-outlined hr-management__action-icon">
                                  {account.role === "HRAdmin"
                                    ? "remove_moderator"
                                    : "add_moderator"}
                                </span>
                                <span>
                                  {account.role === "HRAdmin"
                                    ? "لغو HRAdmin"
                                    : "اعطای HRAdmin"}
                                </span>
                              </button>
                            )}
                          {account.is_system_account && (
                            <span className="hr-management__immutable-status">
                              حساب سیستمی
                            </span>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                  {!isLoadingAccounts && accountsError && (
                    <tr>
                      <td
                        colSpan={5}
                        className="hr-management__empty-state"
                        role="alert"
                      >
                        <span>{accountsError}</span>
                        <button
                          type="button"
                          onClick={() => void loadAccounts()}
                          className="hr-management__list-retry"
                        >
                          تلاش دوباره
                        </button>
                      </td>
                    </tr>
                  )}
                  {isLoadingAccounts && (
                    <tr>
                      <td
                        colSpan={5}
                        className="hr-management__empty-state"
                        aria-live="polite"
                      >
                        در حال دریافت حساب‌ها...
                      </td>
                    </tr>
                  )}
                  {!isLoadingAccounts &&
                    !accountsError &&
                    accounts.length === 0 && (
                      <tr>
                        <td colSpan={5} className="hr-management__empty-state">
                          حسابی مطابق فیلترهای انتخاب‌شده یافت نشد.
                        </td>
                      </tr>
                    )}
                </tbody>
              </table>
            </div>
            <div className="hr-management__pagination">
              <span className="hr-management__pagination-summary">
                {toFa(accountsTotal)} حساب — صفحه {toFa(page)}
              </span>
              <div className="hr-management__pagination-controls">
                <button
                  type="button"
                  disabled={page <= 1 || isLoadingAccounts}
                  onClick={() => setPage((value) => Math.max(1, value - 1))}
                  className="hr-management__page-button hr-management__page-button--idle"
                >
                  قبلی
                </button>
                <button
                  type="button"
                  disabled={
                    page * ACCOUNT_PAGE_SIZE >= accountsTotal ||
                    isLoadingAccounts
                  }
                  onClick={() => setPage((value) => value + 1)}
                  className="hr-management__page-button hr-management__page-button--idle"
                >
                  بعدی
                </button>
              </div>
            </div>
            {isHrManagement && (
              <p className="hr-management__list-note">
                عملیات اعطا یا لغو HRAdmin فقط برای حساب‌های HR فعال است.
              </p>
            )}
          </section>
        ) : (
          <section className="hr-management__create-card">
            <div className="hr-management__create-heading">
              <div className="hr-management__create-icon-box">
                <span className="material-symbols-outlined hr-management__create-icon">
                  person_add
                </span>
              </div>
              <div className="hr-management__create-heading-copy">
                <h2 className="hr-management__create-title">
                  تعریف حساب کاربری جدید
                </h2>
                <p className="hr-management__create-description">
                  اطلاعات حساب را وارد و نوع حساب موردنظر را انتخاب کنید.
                </p>
              </div>
            </div>

            {createdAccount && (
              <div className="hr-management__created-banner" role="status">
                <span className="material-symbols-outlined hr-management__created-icon">
                  check_circle
                </span>
                <div className="hr-management__created-copy">
                  <p className="hr-management__created-title">
                    حساب {createdAccount.firstName} {createdAccount.lastName} با
                    نقش {roleLabels[createdAccount.role]} در Backend ایجاد شد.
                  </p>
                  <p className="hr-management__created-detail">
                    شناسه: {toFa(createdAccount.id)} — نام کاربری:{" "}
                    <span className="hr-management__created-username">
                      {createdAccount.username}
                    </span>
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
                  <label
                    htmlFor="hr-management-account-kind"
                    className="hr-management__field-label"
                  >
                    نوع حساب *
                  </label>
                  <select
                    id="hr-management-account-kind"
                    value={accountKind}
                    onChange={(event) => {
                      setAccountKind(event.target.value as AccountKind);
                      setNewRole("HR");
                    }}
                    className="hr-management__field-input"
                  >
                    <option value="HR">منابع انسانی</option>
                    <option value="TechnicalSupport">تیم فنی</option>
                  </select>
                </div>
                <div>
                  <label
                    htmlFor="hr-management-role"
                    className="hr-management__field-label"
                  >
                    نقش سیستمی
                  </label>
                  {accountKind === "TechnicalSupport" ? (
                    <input
                      id="hr-management-role"
                      value="TechnicalSupport"
                      readOnly
                      className="hr-management__field-input hr-management__field-input--ltr"
                    />
                  ) : isHrManagement ? (
                    <select
                      id="hr-management-role"
                      value={newRole}
                      onChange={(event) =>
                        setNewRole(event.target.value as CreatableHrRole)
                      }
                      className="hr-management__field-input"
                    >
                      <option value="HR">HR — منابع انسانی</option>
                      <option value="HRAdmin">
                        HRAdmin — مدیر منابع انسانی
                      </option>
                    </select>
                  ) : (
                    <input
                      id="hr-management-role"
                      value="HR"
                      readOnly
                      className="hr-management__field-input hr-management__field-input--ltr"
                    />
                  )}
                </div>
              </div>

              <div className="hr-management__create-fields">
                <div>
                  <label
                    htmlFor="hr-management-first-name"
                    className="hr-management__field-label"
                  >
                    نام *
                  </label>
                  <input
                    id="hr-management-first-name"
                    type="text"
                    required
                    maxLength={100}
                    autoComplete="given-name"
                    value={firstName}
                    onChange={(event) => setFirstName(event.target.value)}
                    placeholder="نام"
                    className="hr-management__field-input"
                  />
                </div>
                <div>
                  <label
                    htmlFor="hr-management-last-name"
                    className="hr-management__field-label"
                  >
                    نام خانوادگی *
                  </label>
                  <input
                    id="hr-management-last-name"
                    type="text"
                    required
                    maxLength={100}
                    autoComplete="family-name"
                    value={lastName}
                    onChange={(event) => setLastName(event.target.value)}
                    placeholder="نام خانوادگی"
                    className="hr-management__field-input"
                  />
                </div>
              </div>

              <div className="hr-management__create-fields">
                <div>
                  <label
                    htmlFor="hr-management-username"
                    className="hr-management__field-label"
                  >
                    نام کاربری *
                  </label>
                  <input
                    id="hr-management-username"
                    type="text"
                    dir="ltr"
                    required
                    maxLength={100}
                    autoComplete="off"
                    value={newUsername}
                    onChange={(event) => setNewUsername(event.target.value)}
                    placeholder="username"
                    className="hr-management__field-input hr-management__field-input--ltr"
                  />
                </div>
                <div>
                  <label
                    htmlFor="hr-management-position"
                    className="hr-management__field-label"
                  >
                    سمت شغلی *
                  </label>
                  <input
                    id="hr-management-position"
                    type="text"
                    required
                    maxLength={150}
                    value={position}
                    onChange={(event) => setPosition(event.target.value)}
                    placeholder="مثال: کارشناس منابع انسانی"
                    className="hr-management__field-input"
                  />
                </div>
              </div>

              <div>
                <div className="hr-management__password-heading">
                  <label
                    htmlFor="hr-management-password"
                    className="hr-management__field-label hr-management__field-label--password"
                  >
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
                    id="hr-management-password"
                    type={showNewPassword ? "text" : "password"}
                    dir="ltr"
                    required
                    minLength={8}
                    autoComplete="new-password"
                    value={newPassword}
                    onChange={(event) => setNewPassword(event.target.value)}
                    placeholder="حداقل ۸ کاراکتر"
                    className="hr-management__field-input hr-management__field-input--password"
                  />
                  <button
                    type="button"
                    onClick={() => setShowNewPassword((visible) => !visible)}
                    className="hr-management__password-visibility"
                    aria-label={
                      showNewPassword ? "پنهان کردن رمز" : "نمایش رمز"
                    }
                  >
                    <span className="material-symbols-outlined hr-management__visibility-icon">
                      {showNewPassword ? "visibility_off" : "visibility"}
                    </span>
                  </button>
                </div>
              </div>

              <div className="hr-management__profile-upload">
                <label
                  htmlFor="hr-management-profile-image"
                  className="hr-management__field-label"
                >
                  تصویر پروفایل (اختیاری)
                </label>
                <input
                  ref={fileInputRef}
                  id="hr-management-profile-image"
                  type="file"
                  accept="image/jpeg,image/png"
                  onChange={handleProfileImageChange}
                  className="hr-management__profile-file"
                />
                <p className="hr-management__profile-hint">
                  فرمت‌های JPEG و PNG تا حجم ۵ مگابایت
                </p>
                {profileImage && profileImagePreview && (
                  <div className="hr-management__profile-preview">
                    <Image
                      src={profileImagePreview}
                      alt="پیش‌نمایش تصویر پروفایل انتخاب‌شده"
                      width={72}
                      height={72}
                      unoptimized
                      className="hr-management__profile-preview-image"
                    />
                    <span className="hr-management__profile-file-name">
                      {profileImage.name}
                    </span>
                    <button
                      type="button"
                      onClick={clearProfileImage}
                      className="hr-management__profile-remove"
                    >
                      حذف تصویر
                    </button>
                    <button
                      type="button"
                      onClick={() => fileInputRef.current?.click()}
                      className="hr-management__profile-replace"
                    >
                      جایگزینی
                    </button>
                  </div>
                )}
              </div>

              {profileImage && (
                <p className="hr-management__api-notice" role="status">
                  تصویر پس از اعتبارسنجی سمت سرور بارگذاری می‌شود و فقط
                  reference امن آن به حساب متصل خواهد شد.
                </p>
              )}
              {!isHrManagement && accountKind === "HR" && (
                <p className="hr-management__api-notice" role="status">
                  حساب ایجادشده با نقش HR ثبت می‌شود. اعطای HRAdmin فقط در
                  اختیار HRManagement است.
                </p>
              )}

              <div className="hr-management__form-actions">
                <button
                  type="button"
                  onClick={() => setActiveTab("accounts")}
                  className="hr-management__form-cancel"
                >
                  بازگشت به فهرست
                </button>
                <button
                  type="submit"
                  disabled={isCreatingAccount || !canManageAccounts}
                  className="hr-management__form-submit"
                >
                  <span className="material-symbols-outlined hr-management__submit-icon">
                    check
                  </span>
                  <span>
                    {isCreatingAccount ? "در حال ثبت..." : "ثبت و ایجاد حساب"}
                  </span>
                </button>
              </div>
            </form>
          </section>
        )}
      </main>

      {confirmTarget && (
        <div
          className="hr-management__confirm-overlay"
          onClick={() => setConfirmTarget(null)}
        >
          <div
            className="hr-management__confirm-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="hr-management-confirm-title"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="hr-management__confirm-heading">
              <div
                className={`hr-management__confirm-icon-box ${
                  confirmTarget.role === "HRAdmin"
                    ? "hr-management__confirm-icon-box--revoke"
                    : "hr-management__confirm-icon-box--grant"
                }`}
              >
                <span className="material-symbols-outlined hr-management__confirm-icon">
                  {confirmTarget.role === "HRAdmin"
                    ? "remove_moderator"
                    : "add_moderator"}
                </span>
              </div>
              <div>
                <h2
                  id="hr-management-confirm-title"
                  className="hr-management__confirm-title"
                >
                  {confirmTarget.role === "HRAdmin"
                    ? "لغو دسترسی HRAdmin"
                    : "اعطای دسترسی HRAdmin"}
                </h2>
                <p className="hr-management__confirm-copy">
                  آیا از تغییر نقش{" "}
                  <strong>
                    {confirmTarget.first_name} {confirmTarget.last_name}
                  </strong>{" "}
                  اطمینان دارید؟
                </p>
              </div>
            </div>
            <div className="hr-management__confirm-actions">
              <button
                type="button"
                onClick={() => setConfirmTarget(null)}
                className="hr-management__confirm-cancel"
                disabled={isChangingRole}
              >
                انصراف
              </button>
              <button
                type="button"
                onClick={handleRoleChange}
                className={`hr-management__confirm-submit ${
                  confirmTarget.role === "HRAdmin"
                    ? "hr-management__confirm-submit--revoke"
                    : "hr-management__confirm-submit--grant"
                }`}
                disabled={isChangingRole}
              >
                {isChangingRole ? "در حال ثبت..." : "تأیید"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
