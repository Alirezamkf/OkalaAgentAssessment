/**
 * Pure decisions for candidate re-entry / refresh (Issue #147).
 *
 * The Backend is authoritative for attempt state, session ownership, the
 * server deadline, recording recovery, and the attempt-wide 120-second
 * interruption budget. The Frontend never calculates or exposes that budget;
 * it only reads the Backend's confirmation and the three required signals.
 */

/**
 * Whether the candidate may interact with the assessment right now.
 *
 * Interaction requires the Backend's confirmation AND all three signals
 * (Internet, webcam, screen sharing) to be healthy. While a resume is still
 * in progress the assessment stays paused even if a heartbeat already reports
 * permission, until the candidate completes recovery.
 */
export function isAssessmentInteractionAllowed(state) {
  if (!state) return false;
  return Boolean(
    state.backendPermitted &&
      state.internetAvailable &&
      state.webcamReady &&
      state.screenReady &&
      !state.resuming,
  );
}

/**
 * Candidate-facing copy for a terminal attempt state.
 *
 * Deliberately carries no question, option, answer, score, or attempt
 * identifier: a terminal page only explains that the attempt ended.
 */
export function terminalStateCopy(status) {
  switch (status) {
    case 'Interrupted':
      return {
        title: 'آزمون به دلیل قطع ضبط متوقف شد',
        description:
          'ضبط وب‌کم یا اشتراک صفحه در بازه مجاز بازیابی نشد و این تلاش پایان یافت. پاسخ‌های ذخیره‌شده نزد منابع انسانی محفوظ است.',
      };
    case 'Timed Out':
      return {
        title: 'زمان آزمون به پایان رسید',
        description:
          'مهلت این تلاش به پایان رسیده و امکان ادامه وجود ندارد. پاسخ‌های ذخیره‌شده نزد منابع انسانی محفوظ است.',
      };
    case 'Submitted':
      return {
        title: 'این آزمون قبلاً ثبت نهایی شده است',
        description: 'پاسخ‌نامه شما پیش‌تر ثبت شده و امکان ورود مجدد وجود ندارد.',
      };
    case 'Cancelled':
      return {
        title: 'این آزمون لغو شده است',
        description: 'این تلاش توسط منابع انسانی لغو شده و امکان ادامه وجود ندارد.',
      };
    case 'Expired':
      return {
        title: 'مهلت این آزمون به پایان رسیده است',
        description: 'زمان مجاز این تلاش سپری شده و امکان ادامه وجود ندارد.',
      };
    default:
      return {
        title: 'این آزمون به پایان رسیده است',
        description:
          'این تلاش دیگر قابل ادامه نیست. برای پیگیری نتیجه با مسئول آزمون تماس بگیرید.',
      };
  }
}
