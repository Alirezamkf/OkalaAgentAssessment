import React from 'react';

export interface ToastMessage {
  id: number;
  type: 'info' | 'success' | 'warning' | 'error';
  title: string;
  description?: string;
}

interface ToastProps {
  toasts: ToastMessage[];
  onDismiss: (id: number) => void;
}

export const ToastContainer: React.FC<ToastProps> = ({ toasts, onDismiss }) => {
  if (toasts.length === 0) return null;

  return (
    <div
      aria-live="polite"
      className="fixed bottom-6 left-6 z-[100] flex flex-col gap-3 max-w-md w-[calc(100%-3rem)] pointer-events-none no-print"
    >
      {toasts.map((toast) => {
        const styleMap = {
          success: {
            bg: 'bg-surface-card border border-success/30',
            iconBg: 'bg-success-bg text-success',
            icon: 'check_circle',
          },
          error: {
            bg: 'bg-surface-card border border-error/30',
            iconBg: 'bg-error-container text-error',
            icon: 'error',
          },
          warning: {
            bg: 'bg-surface-card border border-warning/30',
            iconBg: 'bg-warning-bg text-warning',
            icon: 'warning',
          },
          info: {
            bg: 'bg-surface-card border border-info/30',
            iconBg: 'bg-info-bg text-info',
            icon: 'info',
          },
        }[toast.type];

        return (
          <div
            key={toast.id}
            role="status"
            className={`${styleMap.bg} pointer-events-auto rounded-xl shadow-lg p-3.5 flex items-start gap-3 animate-fade-in`}
          >
            <div className={`w-8 h-8 rounded-lg ${styleMap.iconBg} flex items-center justify-center shrink-0`}>
              <span className="material-symbols-outlined text-[20px]">{styleMap.icon}</span>
            </div>
            <div className="flex-1 min-w-0 text-right">
              <p className="text-sm font-semibold text-text-primary">{toast.title}</p>
              {toast.description && (
                <p className="text-xs text-text-secondary mt-0.5 leading-relaxed">{toast.description}</p>
              )}
            </div>
            <button
              type="button"
              onClick={() => onDismiss(toast.id)}
              aria-label="بستن پیام"
              className="text-text-muted hover:text-text-primary p-1 rounded-md transition-colors shrink-0"
            >
              <span className="material-symbols-outlined text-[18px]">close</span>
            </button>
          </div>
        );
      })}
    </div>
  );
};
