import React, { useEffect, useState } from "react";
import { authenticatedApiRequest } from "../../lib/staffAuth";
import type { UserRole } from "../../types";

interface StaffHeaderProps {
  title: string;
  subtitle: string;
  userName: string;
  userRole: string;
  userSystemRole: UserRole | null;
  profileImage?: string | null;
  onLogout: () => void;
  onDashboard: () => void;
}

export const StaffHeader: React.FC<StaffHeaderProps> = ({
  title,
  subtitle,
  userName,
  userRole,
  userSystemRole,
  profileImage,
  onLogout,
  onDashboard,
}) => {
  const [profileImageState, setProfileImageState] = useState<{
    source: string | null;
    url: string | null;
    failed: boolean;
  }>({ source: null, url: null, failed: false });

  useEffect(() => {
    const controller = new AbortController();
    let objectUrl: string | null = null;

    if (profileImage) {
      authenticatedApiRequest(
        `/api/v1/hr/profile-images/${encodeURIComponent(profileImage)}`,
        { signal: controller.signal },
      )
        .then(async (response) => {
          const contentType = response.headers.get("content-type");
          if (
            !response.ok ||
            (contentType !== "image/png" && contentType !== "image/jpeg")
          ) {
            throw new Error("Profile image could not be loaded");
          }
          const imageBlob = await response.blob();
          if (!controller.signal.aborted) {
            objectUrl = URL.createObjectURL(imageBlob);
            setProfileImageState({ source: profileImage, url: objectUrl, failed: false });
          }
        })
        .catch(() => {
          if (!controller.signal.aborted) {
            setProfileImageState({ source: profileImage, url: null, failed: true });
          }
        });
    }

    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [profileImage]);

  const currentProfileImage = profileImageState.source === (profileImage ?? null)
    ? profileImageState
    : null;
  const profileImageUrl = currentProfileImage?.url ?? null;
  const profileImageFailed = currentProfileImage?.failed ?? false;

  const initials = userName
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((part) => part[0])
    .join("") || "?";

  return (
    <header className="staff-header">
      <div className="staff-header__inner">
        <div className="staff-header__user">
          {profileImageUrl && !profileImageFailed ? (
            <img
              src={profileImageUrl}
              alt={userName}
              className="staff-header__avatar"
              onError={() => {
                setProfileImageState((current) =>
                  current.source === profileImage
                    ? { ...current, failed: true }
                    : current,
                );
              }}
            />
          ) : (
            <span className="staff-header__avatar staff-header__avatar--fallback" aria-label={userName}>
              {initials}
            </span>
          )}
          <div className="staff-header__user-copy">
            <span className="staff-header__user-name" title={userName}>{userName}</span>
            <span className="staff-header__user-role" title={userRole}>{userRole}</span>
          </div>
        </div>

        <div className="staff-header__center">
          {(userSystemRole === "HRManagement" || userSystemRole === "HRAdmin") && (
            <button
              type="button"
              onClick={onDashboard}
              aria-label={"\u062F\u0627\u0634\u0628\u0648\u0631\u062F"}
              data-tooltip={"\u062F\u0627\u0634\u0628\u0648\u0631\u062F"}
              className="staff-header__dashboard staff-header__tooltip"
            >
              <svg aria-hidden="true" viewBox="0 0 24 24" fill="none">
                <path
                  d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1V10Z"
                  stroke="currentColor"
                  strokeWidth="1.7"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
              </svg>
            </button>
          )}
        </div>

        <div className="staff-header__page">
          <div className="staff-header__page-copy">
            <span className="staff-header__title" title={title}>{title}</span>
            <span className="staff-header__subtitle" title={subtitle}>{subtitle}</span>
          </div>
          <button
            type="button"
            onClick={onLogout}
            className="w-9 h-9 rounded-full bg-surface hover:bg-primary-light hover:text-primary border border-border-hairline flex items-center justify-center text-text-secondary transition-colors staff-header__tooltip"
            data-tooltip={"\u062E\u0631\u0648\u062C \u0627\u0632 \u062D\u0633\u0627\u0628"}
          >
            <span className="material-symbols-outlined text-[19px]">logout</span>
          </button>
        </div>
      </div>
    </header>
  );
};
