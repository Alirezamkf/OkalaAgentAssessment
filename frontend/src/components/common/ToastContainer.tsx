import React from 'react';
import { useApp } from '../../context/AppContext';

export const ToastContainer: React.FC = () => {
  const { toasts, dismissToast } = useApp();

  if (toasts.length === 0) return null;

  return (
    <div className="common-toast-stack">
      {toasts.map((toast) => {
        const iconName =
          toast.tone === 'warning'
            ? 'warning'
            : toast.tone === 'error'
              ? 'error'
              : toast.tone === 'info'
                ? 'info'
                : 'check_circle';
        const iconTone =
          toast.tone === 'warning'
            ? 'common-toast__icon--warning'
            : toast.tone === 'error'
              ? 'common-toast__icon--error'
              : toast.tone === 'info'
                ? 'common-toast__icon--info'
                : 'common-toast__icon--success';

        return (
          <div
            key={toast.id}
            className="common-toast"
          >
            <span className={`material-symbols-outlined common-toast__icon ${iconTone}`}>{iconName}</span>
            <span className="common-toast__message">{toast.message}</span>
            <button
              type="button"
              onClick={() => dismissToast(toast.id)}
              className="common-toast__dismiss"
              aria-label="بستن اعلان"
            >
              <span className="material-symbols-outlined common-toast__dismiss-icon">close</span>
            </button>
          </div>
        );
      })}
    </div>
  );
};
