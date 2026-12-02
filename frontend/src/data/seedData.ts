import type {
  CandidateAssignment,
  DiagnosticEventItem,
  ExamAttempt,
  ExamReportSummary,
  ExamTemplate,
  HrAccount,
  OperationalErrorItem,
  TechnicalLogItem,
  TechServiceInfo,
} from "../types";

export const INITIAL_HR_ACCOUNTS: HrAccount[] = [
  {
    id: "hr-1",
    firstName: "سارا",
    lastName: "حسینی",
    username: "s.hosseini",
    roleTitle: "مدیر ارشد منابع انسانی",
    avatarUrl:
      "https://lh3.googleusercontent.com/aida-public/AB6AXuAAed1RaorEKWlxavvKPPfNUuZ6NaZfFabirlI7tGFc485VT5PaoAfRPfzhezl4wN8uGwxyQFP7ip89-u2ciWr3pHDF9FOPCVUPdpR7hbX9DVm4pGfk_6pYcyM_3NEa04yrS2t2WCFqKSAK4G5ZfeY5VioKgUI3UiF8JaR_D2AIZ-lWNkuq6ZIMtN1Wc9HJGz7DaZzyJzpno6RnwCG70illc3ISfmOskkEp3uavG-M",
    isImmutableRoot: true,
    isAdmin: true,
    createdAt: 1,
  },
  {
    id: "hr-2",
    firstName: "علیرضا",
    lastName: "شریفی",
    username: "a.sharifi",
    roleTitle: "کارشناس ارشد جذب و ارزیابی",
    avatarUrl:
      "https://lh3.googleusercontent.com/aida-public/AB6AXuBPzlMAUO_8dGvLOZ9BOfFcQVFrY4O_8Jjn06tn0FR7r_aE0u6PANvw4cjt_zgev1Hh4a-Av3f69eEoW7DdEwtWv0TbN7iS4cUmLVUMv966bIOhFejj6r7wLXmbcXXamOrSQIem5bOSHt2Z5ARrdG6riGchxVvLqP7RVO-vR2rRkvhqSNmi92FtlgflWnkyDfikG1VkgO26s0bvXq0PMBNQ_pgjLR50SiM98SYIt4g",
    isAdmin: true,
    createdAt: 2,
  },
  {
    id: "hr-3",
    firstName: "مریم",
    lastName: "صادقی",
    username: "m.sadeghi",
    roleTitle: "کارشناس سنجش شایستگی",
    avatarUrl:
      "https://lh3.googleusercontent.com/aida-public/AB6AXuANNhbMs22vjuEnkvsdjC0-29rJDYrBDTiQm0pz10H0ieYvpA41pmRDDomS1lfBxqtfFHE8INvpVJpqXAybsxlsAdgL44Ohc7zIYLHPsdW3PrxIcMGFmZ407T_350x7ZMmhO4W-Y8-wt8Xni4lHigQC3PNj659U4avPSJ19de1v1Tzeqcm7wewKkxU1y1OKL79sEqDHrbcqyyXAoxfnsi1M-y1XJPNk5ts9MlOV6PY",
    isAdmin: false,
    createdAt: 3,
  },
  {
    id: "hr-4",
    firstName: "کامران",
    lastName: "پارسا",
    username: "k.parsa",
    roleTitle: "مسئول هماهنگی آزمون‌ها",
    avatarUrl:
      "https://lh3.googleusercontent.com/aida-public/AB6AXuCJyXPW2Ie2_xRKi5_GvJxMgVT1EpltUxAIpOUylMSIrll-3q4V-New79Gegk8UaAfv8_sumCZVSX_eU8Ejpdmm7tTRXfA0CMw7t6Uj-c0w7uhaUZrz5k2uMG7uYnSMr6veD515OZkfQ5M_K45J8Yy_iPesTL2VUDfYHqM2ST1nWKZfOJSZwEJN5o3aqGwaLYy7nDGXqTOc78Ii0KYBsC6mYa-tAWKQTw2FwA3s6-U",
    isAdmin: true,
    createdAt: 4,
  },
  {
    id: "hr-5",
    firstName: "نیلوفر",
    lastName: "افشار",
    username: "n.afshar",
    roleTitle: "کارشناس مصاحبه‌های فنی",
    avatarUrl:
      "https://lh3.googleusercontent.com/aida-public/AB6AXuBsv1rsPaMZrCym0LHIpKBLCD8JnJ_hM6r5hNsg7DGQsPRmjF0gV2m5fGRre134-JGA0MuKjMBH13HNW3bOYVq4ZxgIqOYcjCA84ZlNhqdYEwOZ2cwqYqXIbMm4Q15wauqmgAvZr3LbwLFI-XRvDE_Xyjs23wVFvaHhMFjnxuCuauP3FuPahjvPqeE2tOinC6y5h_I0mUKjqclSbBdZvsZSWeIopZbvilV8sFicUmY",
    isAdmin: false,
    createdAt: 5,
  },
  {
    id: "hr-6",
    firstName: "بهروز",
    lastName: "یوسفی",
    username: "b.yousefi",
    roleTitle: "کارشناس ارزیابی سازمانی",
    avatarUrl:
      "https://lh3.googleusercontent.com/aida-public/AB6AXuCu9c9W61zGHVPlfpFr09yrMZzlAzC9qnFElPvh42aCudz_ghGKdaitqZcVHqwjwFfsCnz0Bg3abjTj1GZaywVLPb67APSfAVAT2hvZ3oYacE8-Be274S46PZavVfsDYabL6tx21EI37e65khiZT3UwdcCwfXTXow509El_3JfbagoUf6pipVgeQ8uKyp8YZ52uPM8Y9XgQoAAQ4Mo0xpJ_zMjQf_GIOxxh92TaW9Q",
    isAdmin: false,
    createdAt: 6,
  },
];

export const INITIAL_TEMPLATES: ExamTemplate[] = [
  {
    id: "backend",
    code: "TMP-۸۰۲۱",
    title: "توسعه‌دهنده بک‌اند ارشد (Python/Django)",
    subtitle: "نسخه ارزیابی Python/Django",
    icon: "code",
    durationMinutes: 60,
    questionCount: 25,
    topicDistribution: [
      { label: "مفاهیم تخصصی و کدنویسی", percentage: 50, count: 13 },
      { label: "مهارت حل مسئله و معماری", percentage: 30, count: 7 },
      { label: "دانش تست و خطایابی", percentage: 20, count: 5 },
    ],
    questions: [
      {
        id: "q-be-1",
        topic: "بهینه‌سازی کوئری در Django ORM",
        points: 25,
        type: "single",
        prompt:
          "در یک سرویس پرترافیک سفارش‌گیری اکالا، برای جلوگیری از خطای N+1 هنگام واکشی فهرست سفارش‌ها به همراه اقلام هر سفارش (رابطه ForeignKey معکوس) کدام متد مناسب‌تر است؟",
        options: [
          {
            id: "opt-1",
            text: "استفاده از prefetch_related برای رابطه چند-به-یک و یک-به-چند",
            isCorrect: true,
          },
          {
            id: "opt-2",
            text: "استفاده از select_related روی کوئری پایه به تنهایی",
            isCorrect: false,
          },
          {
            id: "opt-3",
            text: "اجرای حلقه for روی کوئری‌ست همراه با cache_page",
            isCorrect: false,
          },
          {
            id: "opt-4",
            text: "تبدیل کوئری به raw SQL بدون ایندکس‌گذاری",
            isCorrect: false,
          },
        ],
        explanation:
          "prefetch_related یک کوئری جداگانه با IN اجرا کرده و در پایتون داده‌ها را نگاشت می‌دهد.",
      },
      {
        id: "q-be-2",
        topic: "مدیریت همزمانی و تراکنش‌های دیتابیس",
        points: 25,
        type: "single",
        prompt:
          "برای جلوگیری از Race Condition هنگام کسر موجودی انبار در دو درخواست همزمان PostgreSQL، کدام رویکرد استانداردتر است؟",
        options: [
          {
            id: "opt-1",
            text: "استفاده از transaction.atomic به همراه select_for_update()",
            isCorrect: true,
          },
          {
            id: "opt-2",
            text: "افزایش timeout اتصال پایگاه داده در تنظیمات WSGI",
            isCorrect: false,
          },
          {
            id: "opt-3",
            text: "استفاده از متغیرهای سراسری درون حافظه پایتون",
            isCorrect: false,
          },
        ],
        explanation:
          "select_for_update قفل سطح ردیف (Row-Level Lock) تا پایان تراکنش ایجاد می‌کند.",
      },
    ],
  },
  {
    id: "bi",
    code: "TMP-۸۰۲۲",
    title: "کارشناس هوش تجاری و داده (BI & SQL)",
    subtitle: "تحلیل SQL و داشبوردها",
    icon: "database",
    durationMinutes: 45,
    questionCount: 20,
    topicDistribution: [
      {
        label: "کوئری‌های تحلیلی و Window Functions",
        percentage: 55,
        count: 11,
      },
      { label: "مدل‌سازی انبار داده (Star Schema)", percentage: 25, count: 5 },
      { label: "طراحی شاخص‌های کلیدی عملکرد (KPI)", percentage: 20, count: 4 },
    ],
    questions: [
      {
        id: "q-bi-1",
        topic: "توابع پنجره‌ای در SQL",
        points: 25,
        type: "single",
        prompt:
          "برای رتبه‌بندی فروشگاه‌های افق کوروش بر اساس فروش ماهانه بدون ایجاد فاصله در شمارنده رتبه‌ها هنگام برابری مقادیر، کدام تابع باید استفاده شود؟",
        options: [
          {
            id: "opt-1",
            text: "DENSE_RANK() OVER (ORDER BY monthly_sales DESC)",
            isCorrect: true,
          },
          {
            id: "opt-2",
            text: "RANK() OVER (ORDER BY monthly_sales DESC)",
            isCorrect: false,
          },
          {
            id: "opt-3",
            text: "ROW_NUMBER() OVER (ORDER BY monthly_sales DESC)",
            isCorrect: false,
          },
          {
            id: "opt-4",
            text: "NTILE(10) OVER (ORDER BY monthly_sales DESC)",
            isCorrect: false,
          },
        ],
        explanation:
          "DENSE_RANK در مقادیر برابر رتبه یکسان می‌دهد و عدد بعدی را بدون پرش ادامه می‌دهد.",
      },
    ],
  },
  {
    id: "react",
    code: "TMP-۸۰۲۳",
    title: "توسعه‌دهنده فرانت‌اند (React & Next.js)",
    subtitle: "Next.js و TypeScript",
    icon: "web",
    durationMinutes: 25,
    questionCount: 2,
    topicDistribution: [
      { label: "مفاهیم تخصصی و کدنویسی", percentage: 50, count: 15 },
      { label: "مهارت حل مسئله و معماری", percentage: 30, count: 9 },
      { label: "دانش تست و خطایابی", percentage: 20, count: 6 },
    ],
    questions: [
      {
        id: "q-fe-1",
        topic: "ارزیابی معماری و جریان داده",
        points: 25,
        type: "single",
        prompt:
          "در معماری Next.js App Router مطابق نمودار زیر، کامپوننت‌های Server Components به‌طور پیش‌فرض چه تاثیری بر حجم باندل جاوااسکریپت ارسالی به مرورگر دارند؟",
        imageName: "nextjs-app-router-server-client-flow.png",
        imageSize: "۲۴۰ کیلوبایت",
        options: [
          {
            id: "opt-1",
            text: "کد آن‌ها در سمت سرور اجرا شده و در کلاینت هیچ حجمی به باندل جاوااسکریپت اضافه نمی‌کنند.",
            isCorrect: true,
          },
          {
            id: "opt-2",
            text: "تمامی کدهای کامپوننت سرور به همراه هوک‌های وضعیت به باندل کلاینت ترنسپایل می‌شوند.",
            isCorrect: false,
          },
          {
            id: "opt-3",
            text: "باعث افزایش حجم باندل به دلیل اضافه شدن لایبرری‌های رندر سمت سرور به مرورگر می‌شوند.",
            isCorrect: false,
          },
          {
            id: "opt-4",
            text: "تنها در صورتی که کامپوننت کلاینت درون آن‌ها ایمپورت نشود تاثیری ندارند.",
            isCorrect: false,
          },
        ],
        explanation:
          "کامپوننت‌های Server Components کدهای کامپوننت و لایبرری‌های جانبی را در سرور کامپایل و رندر کرده و خروجی استریم‌شده به کلاینت بدون فایل جاوااسکریپت اضافی ارسال می‌شود.",
      },
      {
        id: "q-fe-2",
        topic: "مدیریت وضعیت سراسری و چرخه رندر در React",
        points: 25,
        type: "single",
        prompt:
          "بهترین الگو جهت جلوگیری از ایجاد Race Condition در هوک سفارشی useDebouncedSearch هنگام پاسخ‌دهی ناهمگام سرور چیست؟",
        options: [
          {
            id: "opt-1",
            text: "به‌کارگیری AbortController در تابع پاکسازی (Cleanup) هوک useEffect برای لغو درخواست‌های قدیمی",
            isCorrect: true,
          },
          {
            id: "opt-2",
            text: "افزایش تاخیر تایمر debounce به بالای ۳ ثانیه",
            isCorrect: false,
          },
          {
            id: "opt-3",
            text: "ذخیره کل پاسخ‌ها داخل localStorage مرورگر",
            isCorrect: false,
          },
        ],
        explanation:
          "AbortController و پرچم ignore در cleanup مانع به‌روزرسانی state توسط پاسخ‌های منقضی‌شده می‌شود.",
      },
    ],
  },
  {
    id: "ui",
    code: "TMP-۸۰۲۴",
    title: "طراح ارشد رابط کاربری (UI/UX)",
    subtitle: "طراحی محصول و سامانه طراحی",
    icon: "design_services",
    durationMinutes: 50,
    questionCount: 18,
    topicDistribution: [
      { label: "سیستم طراحی و توکن‌های بصری", percentage: 45, count: 8 },
      { label: "تحقیق کاربر و جریان‌های تعاملی", percentage: 35, count: 6 },
      { label: "دسترس‌پذیری و کنتراست (WCAG)", percentage: 20, count: 4 },
    ],
    questions: [
      {
        id: "q-ui-1",
        topic: "دسترس‌پذیری و استاندارد WCAG AA",
        points: 20,
        type: "single",
        prompt:
          "حداقل نسبت کنتراست مجاز برای متن‌های عادی (Body Text) جهت رعایت استاندارد WCAG 2.1 سطح AA کدام است؟",
        options: [
          { id: "opt-1", text: "۴.۵ به ۱ (4.5:1)", isCorrect: true },
          { id: "opt-2", text: "۲.۱ به ۱ (2.1:1)", isCorrect: false },
          { id: "opt-3", text: "۳.۰ به ۱ (3.0:1)", isCorrect: false },
          { id: "opt-4", text: "۷.۵ به ۱ (7.5:1)", isCorrect: false },
        ],
        explanation: "نسبت ۴.۵:۱ حداقل استاندارد AA برای متن‌های عادی است.",
      },
    ],
  },
  {
    id: "qa",
    code: "TMP-۸۰۲۵",
    title: "مهندس تست و تضمین کیفیت (QA & Automation)",
    subtitle: "تست خودکار و عملکردی",
    icon: "fact_check",
    durationMinutes: 60,
    questionCount: 25,
    topicDistribution: [
      { label: "اتوماسیون تست E2E (Playwright)", percentage: 50, count: 13 },
      { label: "تست API و قراردادها", percentage: 30, count: 7 },
      { label: "تست بار و پایداری", percentage: 20, count: 5 },
    ],
    questions: [
      {
        id: "q-qa-1",
        topic: "مدیریت Flaky Tests در CI/CD",
        points: 20,
        type: "single",
        prompt:
          "مهم‌ترین دلیل ناپایداری (Flakiness) در تست‌های End-to-End و بهترین راهکار رفع آن کدام است؟",
        options: [
          {
            id: "opt-1",
            text: "وابستگی به تاخیر ثابت (Hard Wait)؛ جایگزینی با Auto-waiting و Assertionهای مبتنی بر وضعیت DOM",
            isCorrect: true,
          },
          {
            id: "opt-2",
            text: "افزایش sleep ثابت به ۱۰ ثانیه در همه تست‌ها",
            isCorrect: false,
          },
          {
            id: "opt-3",
            text: "غیرفعال‌سازی اجرای موازی در کل خط لوله CI",
            isCorrect: false,
          },
        ],
        explanation:
          "انتظار هوشمند مبتنی بر وضعیت واقعی المان یا شبکه پایداری تست را تضمین می‌کند.",
      },
    ],
  },
];

export const INITIAL_CANDIDATE_ASSIGNMENTS: CandidateAssignment[] = [
  {
    id: "cand-1",
    candidateName: "امیرحسین رضایی",
    contact: "amir.rezaei@example.com",
    initials: "ار",
    templateId: "backend",
    templateTitle: "توسعه‌دهنده بک‌اند ارشد",
    templateSubtitle: "نسخه ارزیابی Python/Django",
    expiryHours: 48,
    expiryLabel: "۴۸ ساعت مانده",
    durationMinutes: 60,
    questionCount: 25,
    status: "pending",
    inviteToken: "c91a-rezaei-8419",
    inviteUrl: "https://okala.ir/exam/inv/c91a-rezaei-8419",
  },
  {
    id: "cand-2",
    candidateName: "مهسا کریمی",
    contact: "m.karimi@domain.ir",
    initials: "مک",
    templateId: "bi",
    templateTitle: "کارشناس هوش تجاری و داده",
    templateSubtitle: "تحلیل SQL و داشبوردها",
    expiryHours: 12,
    expiryLabel: "۱۲ ساعت مانده",
    durationMinutes: 45,
    questionCount: 20,
    status: "in_progress",
    inviteToken: "b77x-karimi-9102",
    inviteUrl: "https://okala.ir/exam/inv/b77x-karimi-9102",
  },
  {
    id: "cand-3",
    candidateName: "پویا فرهادی",
    contact: "p.farhadi@email.com",
    initials: "پف",
    templateId: "ui",
    templateTitle: "طراح ارشد رابط کاربری",
    templateSubtitle: "طراحی محصول و سامانه طراحی",
    expiryHours: 0,
    expiryLabel: "منقضی‌شده",
    durationMinutes: 50,
    questionCount: 18,
    status: "completed",
    inviteToken: "p91f-farhadi-3320",
    inviteUrl: "https://okala.ir/exam/inv/p91f-farhadi-3320",
  },
  {
    id: "cand-4",
    candidateName: "نیلوفر احمدی",
    contact: "n.ahmadi@okala.com",
    initials: "نا",
    templateId: "qa",
    templateTitle: "مهندس تست و تضمین کیفیت",
    templateSubtitle: "تست خودکار و عملکردی",
    expiryHours: 0,
    expiryLabel: "—",
    durationMinutes: 60,
    questionCount: 25,
    status: "canceled",
    inviteToken: "n22a-ahmadi-4100",
    inviteUrl: "https://okala.ir/exam/inv/n22a-ahmadi-4100",
  },
  {
    id: "cand-5",
    candidateName: "سهراب حسینی",
    contact: "s.hosseini@gmail.com",
    initials: "سح",
    templateId: "react",
    templateTitle: "توسعه‌دهنده فرانت‌اند (React)",
    templateSubtitle: "Next.js و TypeScript",
    expiryHours: 72,
    expiryLabel: "۷۲ ساعت مانده",
    durationMinutes: 75,
    questionCount: 30,
    status: "pending",
    inviteToken: "d44p-hosseini-2031",
    inviteUrl: "https://okala.ir/exam/inv/d44p-hosseini-2031",
  },
];

export const INITIAL_EXAM_REPORTS: ExamReportSummary[] = [
  {
    id: "rep-ops",
    templateCode: "OKL-EXM-۴۰۳۲",
    title: "آزمون جامع مهارت‌های تخصصی سرپرستان عملیات و لجستیک",
    icon: "local_shipping",
    statusBadge: "پایان‌یافته",
    totalAttempts: 35,
    avgScore: 76.4,
    incompleteCount: 3,
    inProgressCount: 0,
    successCount: 24,
    criticalCount: 3,
  },
  {
    id: "rep-react",
    templateCode: "EXP-REACT-2024",
    title: "آزمون مهارت سنجی React & Next.js",
    icon: "terminal",
    statusBadge: "در حال اجرا",
    totalAttempts: 18,
    avgScore: 76.5,
    incompleteCount: 1,
    inProgressCount: 2,
    successCount: 15,
    criticalCount: 1,
  },
  {
    id: "rep-qa",
    templateCode: "EXP-QA-501",
    title: "آزمون مهندس تست و تضمین کیفیت (QA & Automation)",
    icon: "rule",
    statusBadge: "فعال",
    totalAttempts: 14,
    avgScore: 68.2,
    incompleteCount: 0,
    inProgressCount: 3,
    successCount: 11,
    criticalCount: 0,
  },
  {
    id: "rep-bi",
    templateCode: "EXP-BI-103",
    title: "آزمون کارشناس داده، هوش تجاری و تحلیل SQL",
    icon: "analytics",
    statusBadge: "فعال",
    totalAttempts: 16,
    avgScore: 71.0,
    incompleteCount: 1,
    inProgressCount: 3,
    successCount: 12,
    criticalCount: 1,
  },
];

const DEFAULT_TIMELINE: ExamAttempt["events"] = [
  {
    id: 1,
    time: "۱۰:۰۰:۱۲",
    eventType: "شروع آزمون و تأیید هویت",
    severity: "عادی",
    duration: "—",
    description: "احراز هویت وب‌کم و دسترسی به میکروفون با موفقیت انجام شد",
  },
  {
    id: 2,
    time: "۱۰:۱۲:۱۴",
    eventType: "خروج از کادر آزمون (Tab Switch)",
    severity: "هشدار",
    duration: "۸ ثانیه",
    description: "داوطلب پنجره مرورگر را کوچک یا جابه‌جا کرده است",
  },
  {
    id: 3,
    time: "۱۰:۱۲:۲۲",
    eventType: "بازگشت به تب آزمون",
    severity: "عادی",
    duration: "—",
    description: "بازگشت فوکوس به صفحه آزمون و ادامه پاسخ‌دهی",
  },
  {
    id: 4,
    time: "۱۰:۲۱:۰۵",
    eventType: "تلاش برای کپی کردن متن سؤال",
    severity: "هشدار",
    duration: "—",
    description:
      "استفاده از کلید ترکیبی Ctrl+C؛ با هشدار خودکار سامانه مسدود گردید",
  },
  {
    id: 5,
    time: "۱۰:۲۸:۰۵",
    eventType: "خروج از کادر آزمون (Tab Switch)",
    severity: "هشدار",
    duration: "۱۰ ثانیه",
    description:
      "فوکوس صفحه تغییر یافت، داوطلب بدون باز کردن تب نامتعارف بازگشت",
  },
  {
    id: 6,
    time: "۱۰:۴۵:۳۸",
    eventType: "پایان و تحویل نهایی آزمون",
    severity: "عادی",
    duration: "—",
    description: "ثبت قطعی پاسخنامه با موفقیت در پایگاه داده سرور مرکزی اکالا",
  },
];

export const INITIAL_ATTEMPTS: ExamAttempt[] = [
  {
    id: "ATT-94821",
    code: "۴۸۲۱",
    examId: "rep-ops",
    candidateName: "امیرحسین رضایی",
    initials: "ار",
    status: "ثبت‌شده",
    startTime: "۱۴۰۳/۰۲/۲۸ - ۱۰:۰۰",
    endTime: "۱۴۰۳/۰۲/۲۸ - ۱۰:۴۵",
    netDurationMinutes: 45,
    score: 88,
    recordingStatus: "کامل",
    recordingDetail: "ضبط کامل (۴۵ دقیقه)",
    eventsCount: 14,
    tabExitCount: 2,
    tabReturnCount: 2,
    copyCount: 1,
    pasteCount: 0,
    idleSeconds: 45,
    aiConfidence: 92,
    aiSummary:
      "داوطلب در دقایق ۱۲:۱۴ و ۲۸:۰۵ به مدت کوتاه (مجموعاً کمتر از ۱۸ ثانیه) از برگه آزمون جابه‌جا شده است. تلاش برای رونوشت برداری (Copy) در سؤال شماره ۲۱ با هشدار بلافاصله متوقف شده و تکرار نشده است. هیچ نشانه‌ای از حضور شخص ثالث، تجهیزات غیرمجاز یا قطع غیرمنتظره مشاهده نشد. آزمون معتبر و نمره قابل استناد تشخیص داده می‌شود.",
    hrDecision: "پذیرفته‌شده",
    hrNote: "تأیید اولیه جهت مصاحبه فنی مرحله دوم",
    events: DEFAULT_TIMELINE,
  },
  {
    id: "ATT-94859",
    code: "۴۸۵۹",
    examId: "rep-ops",
    candidateName: "سارا محمدی",
    initials: "سم",
    status: "ثبت‌شده",
    startTime: "۱۴۰۳/۰۲/۲۸ - ۰۹:۳۰",
    endTime: "۱۴۰۳/۰۲/۲۸ - ۱۰:۱۲",
    netDurationMinutes: 42,
    score: 94,
    recordingStatus: "کامل",
    recordingDetail: "ضبط کامل (۴۲ دقیقه)",
    eventsCount: 14,
    tabExitCount: 1,
    tabReturnCount: 1,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 18,
    aiConfidence: 97,
    aiSummary:
      "عملکرد داوطلب با پایداری کامل دوربین و اشتراک صفحه همراه بوده و تنها یک جابه‌جایی ۱ ثانیه‌ای ناشی از اعلان سیستم‌عامل ثبت شده است.",
    hrDecision: "پذیرفته‌شده",
    events: DEFAULT_TIMELINE.slice(0, 3),
  },
  {
    id: "ATT-94834",
    code: "۴۸۳۴",
    examId: "rep-ops",
    candidateName: "محمدرضا کریمی",
    initials: "مک",
    status: "اتمام زمان",
    startTime: "۱۴۰۳/۰۲/۲۸ - ۱۱:۰۰",
    endTime: "۱۴۰۳/۰۲/۲۸ - ۱۲:۰۰",
    netDurationMinutes: 60,
    score: 67,
    recordingStatus: "ناقص",
    recordingDetail: "وقفه کوتاه مدیا",
    eventsCount: 9,
    tabExitCount: 3,
    tabReturnCount: 3,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 95,
    aiConfidence: 74,
    aiSummary:
      "اتمام خودکار آزمون پس از پایان ۶۰ دقیقه. در دقیقه ۴۸ افت پهنای باند باعث وقفه ۶ ثانیه‌ای استریم تصویر شد.",
    hrDecision: "نیازمند بررسی",
    events: DEFAULT_TIMELINE.slice(0, 4),
  },
  {
    id: "ATT-94872",
    code: "۴۸۷۲",
    examId: "rep-ops",
    candidateName: "نیلوفر احمدی",
    initials: "نا",
    status: "قطع‌شده",
    startTime: "۱۴۰۳/۰۲/۲۸ - ۱۰:۱۵",
    endTime: "—",
    netDurationMinutes: null,
    score: null,
    recordingStatus: "ناقص",
    recordingDetail: "قطع اتصال در دقیقه ۱۴",
    eventsCount: 6,
    tabExitCount: 1,
    tabReturnCount: 0,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 120,
    aiConfidence: 55,
    aiSummary:
      "نشست به دلیل قطع اتصال اینترنت کاربر بسته شد و اتصال مجدد در مهلت قانونی برقرار نگردید.",
    hrDecision: "نامشخص",
    events: DEFAULT_TIMELINE.slice(0, 2),
  },
  {
    id: "ATT-94810",
    code: "۴۸۱۰",
    examId: "rep-ops",
    candidateName: "پویا مرادی",
    initials: "پم",
    status: "ثبت‌شده",
    startTime: "۱۴۰۳/۰۲/۲۸ - ۰۸:۴۵",
    endTime: "۱۴۰۳/۰۲/۲۸ - ۰۹:۳۰",
    netDurationMinutes: 45,
    score: 42,
    recordingStatus: "کامل",
    recordingDetail: "ضبط کامل (۴۵ دقیقه)",
    eventsCount: 3,
    tabExitCount: 0,
    tabReturnCount: 0,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 60,
    aiConfidence: 95,
    aiSummary:
      "جلسه بدون تخلف نظارتی تکمیل شد؛ نمره کسب‌شده پایین‌تر از حدنصاب ۷۰ است.",
    hrDecision: "ردشده",
    events: [DEFAULT_TIMELINE[0], DEFAULT_TIMELINE[5]],
  },
  {
    id: "ATT-94895",
    code: "۴۸۹۵",
    examId: "rep-ops",
    candidateName: "الهام جعفری",
    initials: "اج",
    status: "شروع‌نشده",
    startTime: "—",
    endTime: "—",
    netDurationMinutes: null,
    score: null,
    recordingStatus: "ندارد",
    recordingDetail: "ندارد",
    eventsCount: 0,
    tabExitCount: 0,
    tabReturnCount: 0,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 0,
    aiConfidence: 100,
    aiSummary: "داوطلب هنوز وارد لینک دعوت نشده است.",
    hrDecision: "نامشخص",
    events: [],
  },
  {
    id: "ATT-94844",
    code: "۴۸۴۴",
    examId: "rep-ops",
    candidateName: "حسین شریفی",
    initials: "حش",
    status: "لغوشده",
    startTime: "۱۴۰۳/۰۲/۲۸ - ۰۹:۰۰",
    endTime: "—",
    netDurationMinutes: null,
    score: null,
    recordingStatus: "ندارد",
    recordingDetail: "ندارد",
    eventsCount: 1,
    tabExitCount: 0,
    tabReturnCount: 0,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 0,
    aiConfidence: 100,
    aiSummary: "آزمون پیش از ثبت نهایی توسط کارشناس جذب لغو گردیده است.",
    hrDecision: "نامشخص",
    events: [],
  },
  {
    id: "ATT-94863",
    code: "۴۸۶۳",
    examId: "rep-ops",
    candidateName: "مهدی کاظمی",
    initials: "مک",
    status: "ثبت‌شده",
    startTime: "۱۴۰۳/۰۲/۲۸ - ۱۰:۳۰",
    endTime: "۱۴۰۳/۰۲/۲۸ - ۱۱:۱۸",
    netDurationMinutes: 48,
    score: 79,
    recordingStatus: "کامل",
    recordingDetail: "ضبط کامل (۴۸ دقیقه)",
    eventsCount: 5,
    tabExitCount: 1,
    tabReturnCount: 1,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 30,
    aiConfidence: 89,
    aiSummary:
      "نمره بالاتر از حدنصاب؛ یک خروج کوتاه از فوکوس مرورگر نیازمند تأیید نهایی کارشناس است.",
    hrDecision: "نیازمند بررسی",
    events: DEFAULT_TIMELINE.slice(0, 3),
  },
  // React exam attempts (matching Section C of Results)
  {
    id: "ATT-89210",
    code: "۸۹۲۱",
    examId: "rep-react",
    candidateName: "پویا فرهادی",
    initials: "پ‌ف",
    status: "ثبت‌شده",
    startTime: "۱۴۰۳/۰۸/۲۴ - ۱۱:۰۲",
    endTime: "۱۴۰۳/۰۸/۲۴ - ساعت ۱۱:۴۵",
    netDurationMinutes: 43,
    score: 82,
    recordingStatus: "کامل",
    recordingDetail: "ضبط کامل (۴۳ دقیقه)",
    eventsCount: 0,
    tabExitCount: 0,
    tabReturnCount: 0,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 12,
    aiConfidence: 99,
    aiSummary: "جلسه بدون هیچ رخداد نظارتی با موفقیت تکمیل شد.",
    hrDecision: "پذیرفته‌شده",
    events: [DEFAULT_TIMELINE[0], DEFAULT_TIMELINE[5]],
  },
  {
    id: "ATT-89218",
    code: "۸۹۲۲",
    examId: "rep-react",
    candidateName: "علیرضا محمدی",
    initials: "ع‌م",
    status: "ثبت‌شده",
    startTime: "۱۴۰۳/۰۸/۲۴ - ۱۳:۲۴",
    endTime: "۱۴۰۳/۰۸/۲۴ - ساعت ۱۴:۰۲",
    netDurationMinutes: 38,
    score: 95,
    recordingStatus: "کامل",
    recordingDetail: "ضبط کامل (۳۸ دقیقه)",
    eventsCount: 0,
    tabExitCount: 0,
    tabReturnCount: 0,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 8,
    aiConfidence: 99,
    aiSummary: "بالاترین نمره آزمون React & Next.js بدون هیچ رخداد نظارتی.",
    hrDecision: "پذیرفته‌شده",
    events: [DEFAULT_TIMELINE[0], DEFAULT_TIMELINE[5]],
  },
  {
    id: "ATT-89194",
    code: "۸۹۱۹",
    examId: "rep-react",
    candidateName: "سهراب حسینی",
    initials: "س‌ح",
    status: "قطع‌شده",
    startTime: "۱۴۰۳/۰۸/۲۳ - ۱۵:۴۰",
    endTime: "۱۴۰۳/۰۸/۲۳ - ساعت ۱۶:۲۰",
    netDurationMinutes: 12,
    score: 40,
    recordingStatus: "ناقص",
    recordingDetail: "قطع استریم در دقیقه ۱۲",
    eventsCount: 3,
    tabExitCount: 3,
    tabReturnCount: 2,
    copyCount: 1,
    pasteCount: 0,
    idleSeconds: 110,
    aiConfidence: 42,
    aiSummary:
      "۳ بار خروج از فوکوس مرورگر و قطع استریم ویدیو در دقیقه ۱۲ ثبت شده است.",
    hrDecision: "نیازمند بررسی",
    events: DEFAULT_TIMELINE.slice(0, 4),
  },
  // QA exam attempt
  {
    id: "ATT-77312",
    code: "۷۷۳۱",
    examId: "rep-qa",
    candidateName: "نیلوفر رضایی",
    initials: "ن‌ر",
    status: "ثبت‌شده",
    startTime: "۱۴۰۳/۰۸/۲۲ - ۱۱:۲۰",
    endTime: "۱۴۰۳/۰۸/۲۲ - ساعت ۱۲:۱۵",
    netDurationMinutes: 55,
    score: 78,
    recordingStatus: "کامل",
    recordingDetail: "ضبط کامل",
    eventsCount: 0,
    tabExitCount: 0,
    tabReturnCount: 0,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 20,
    aiConfidence: 96,
    aiSummary: "ارزیابی با کیفیت مطلوب و بدون رخداد نظارتی تکمیل شد.",
    hrDecision: "پذیرفته‌شده",
    events: [DEFAULT_TIMELINE[0], DEFAULT_TIMELINE[5]],
  },
  // BI exam attempt
  {
    id: "ATT-90321",
    code: "۹۰۳۲",
    examId: "rep-bi",
    candidateName: "مهسا کیانی",
    initials: "م‌ک",
    status: "ثبت‌شده",
    startTime: "۱۴۰۳/۰۸/۲۱ - ۰۸:۴۵",
    endTime: "۱۴۰۳/۰۸/۲۱ - ساعت ۰۹:۳۰",
    netDurationMinutes: 45,
    score: 88,
    recordingStatus: "کامل",
    recordingDetail: "ضبط کامل",
    eventsCount: 0,
    tabExitCount: 0,
    tabReturnCount: 0,
    copyCount: 0,
    pasteCount: 0,
    idleSeconds: 14,
    aiConfidence: 98,
    aiSummary: "پاسخ‌دهی دقیق و بدون رخداد نظارتی.",
    hrDecision: "پذیرفته‌شده",
    events: [DEFAULT_TIMELINE[0], DEFAULT_TIMELINE[5]],
  },
];

export const INITIAL_TECH_SERVICES: TechServiceInfo[] = [
  {
    id: "frontend",
    name: "Frontend Web Client",
    faTitle: "سرویس پرتال وب و رابط کاربری",
    version: "نسخه ۲.۴.۱",
    description:
      "پورتال وب داوطلبان و پنل‌های مدیریتی، بارگذاری کامل استتیک‌ها و رندرینگ کلاینت",
    icon: "devices",
    runtimeLabel: "SSR & Static Edge Runtime",
    status: "healthy",
    statusText: "سالم",
    subtext: "زمان پاسخ‌دهی پایدار، نسخه ۲.۴.۱",
    metric1Label: "زمان پاسخ‌دهی (Latency):",
    metric1Value: "۴۲ میلی‌ثانیه",
    metric2Label: "آخرین چک:",
    metric2Value: "۱۰:۴۵:۰۵",
    metric3Label: "وضعیت استتیک:",
    metric3Value: "موفق (Edge CDN)",
    podName: "frontend-edge-pool-02",
    dependencies: [
      {
        title: "اتصال به Edge CDN Assets",
        channel: "HTTPS / HTTP3",
        status: "فعال",
        statusTone: "success",
        latency: "Latency: ۱۲ms",
        fillPct: 99,
      },
      {
        title: "اتصال به Core Backend API",
        channel: "REST Gateway",
        status: "پایدار",
        statusTone: "success",
        latency: "Latency: ۲۸ms",
        fillPct: 96,
      },
      {
        title: "استریم MediaRecorder Bridge",
        channel: "WebRTC Signal",
        status: "عادی",
        statusTone: "success",
        latency: "Latency: ۱۹ms",
        fillPct: 94,
      },
    ],
    recentHealthErrors: [
      {
        time: "۱۰:۰۸:۵۰",
        badge: "ChunkLoadRetry",
        badgeTone: "warning",
        message: "تلاش مجدد دریافت باندل استاتیک کلاینت",
        source: "cdn.okala.ir/runtime.js",
        reaction: "بازیابی خودکار کلاینت موفق",
        reactionTone: "info",
      },
    ],
  },
  {
    id: "backend",
    name: "Backend API (Core)",
    faTitle: "هسته مرکزی سرویس‌های سازمانی",
    version: "نسخه ۳.۱.۰",
    description:
      "سرویس مرکزی احراز هویت، وب‌سوکت‌ها و پایپ‌لاین انتشار رویدادهای سامانه",
    icon: "dns",
    runtimeLabel: "REST & Internal RPC",
    status: "healthy",
    statusText: "سالم",
    subtext: "سرویس‌های هسته و وب‌سوکت در دسترس",
    metric1Label: "زمان پاسخ‌دهی (Latency):",
    metric1Value: "۶۸ میلی‌ثانیه",
    metric2Label: "آخرین چک:",
    metric2Value: "۱۰:۴۵:۱۰",
    metric3Label: "اتصالات وب‌سوکت:",
    metric3Value: "۱,۲۲۰ فعال",
    podName: "core-api-cluster-01",
    dependencies: [
      {
        title: "اتصال به PostgreSQL Cluster",
        channel: "PgBouncer Pool",
        status: "پایدار",
        statusTone: "success",
        latency: "Latency: ۹ms",
        fillPct: 98,
      },
      {
        title: "اتصال به Redis Session Store",
        channel: "Cluster TLS",
        status: "فعال",
        statusTone: "success",
        latency: "Latency: ۴ms",
        fillPct: 99,
      },
      {
        title: "گیت‌وی Agent Dispatcher",
        channel: "Internal gRPC",
        status: "تراکم کم",
        statusTone: "success",
        latency: "Latency: ۲۴ms",
        fillPct: 90,
      },
    ],
    recentHealthErrors: [
      {
        time: "۱۰:۳۶:۱۴",
        badge: "WS Handshake 400",
        badgeTone: "error",
        message: "خطای دست‌دادن مجدد نشست وب‌سوکت",
        source: "wss-gateway-ingress-02",
        reaction: "در حال پیگیری تیم شبکه",
        reactionTone: "warning",
      },
    ],
  },
  {
    id: "agent",
    name: "Agent Service",
    faTitle: "موتور محاسباتی ایجنت",
    version: "هوش مصنوعی",
    description:
      "موتور پردازش ارزیابی هوشمند و تحلیل رخدادهای غیرهمگام پایپ‌لاین مصاحبه",
    icon: "smart_toy",
    runtimeLabel: "Sandbox & Dispatcher",
    status: "warning",
    statusText: "با مشکل / هشدار",
    subtext: "تأخیر در پردازش کدهای تحلیلی (Warning: response lag)",
    metric1Label: "زمان پاسخ‌دهی (Lag):",
    metric1Value: "۱,۸۵۰ میلی‌ثانیه",
    metric2Label: "آخرین چک:",
    metric2Value: "۱۰:۴۴:۵۵",
    metric3Label: "صف کاری (Queue):",
    metric3Value: "۳۲ پردازش در انتظار",
    podName: "ai-worker-pool-04",
    dependencies: [
      {
        title: "اتصال به Core Backend API",
        channel: "کانال ارتباطی gRPC",
        status: "فعال",
        statusTone: "success",
        latency: "Latency: ۱۵ms",
        fillPct: 95,
      },
      {
        title: "اتصال به دیتابیس PostgreSQL",
        channel: "Pool Connection",
        status: "پایدار",
        statusTone: "success",
        latency: "Latency: ۸ms",
        fillPct: 98,
      },
      {
        title: "صف پیام رویدادها (Redis MQ)",
        channel: "Queue Dispatcher",
        status: "تراکم متوسط",
        statusTone: "warning",
        latency: "۳۲ رویداد در صف",
        fillPct: 65,
      },
    ],
    recentHealthErrors: [
      {
        time: "۱۰:۴۲:۱۵",
        badge: "Gateway Timeout 504",
        badgeTone: "error",
        message: "تأخیر پاسخ‌دهی ماژول استنتاج",
        source: "Node.js worker-pool #4",
        reaction: "تلاش مجدد خودکار فعال (Retry ۵۰۰ms)",
        reactionTone: "warning",
      },
      {
        time: "۱۰:۳۵:۴۰",
        badge: "High Latency Advisory",
        badgeTone: "warning",
        message: "افزایش زمان پاسخ‌دهی به بیش از ۱۵۰۰ میلی‌ثانیه",
        source: "evaluation-dispatch-queue",
        reaction: "در حال پایش و افزایش ظرفیت موقت کارگرها",
        reactionTone: "info",
      },
    ],
  },
  {
    id: "database",
    name: "PostgreSQL Cluster",
    faTitle: "پایگاه داده اصلی تراکنش‌ها",
    version: "کلاستر ذخیره‌سازی",
    description:
      "کلاستر اصلی داده‌های ساختاریافته به همراه Redis Cache برای مدیریت داده‌ها",
    icon: "database",
    runtimeLabel: "R/W Connection Pool",
    status: "healthy",
    statusText: "سالم",
    subtext: "اتصال فعال کلاستر Postgres و ردیس",
    metric1Label: "زمان پاسخ‌دهی (Ping):",
    metric1Value: "۱۲ میلی‌ثانیه",
    metric2Label: "آخرین چک:",
    metric2Value: "۱۰:۴۵:۱۲",
    metric3Label: "استخر اتصالات:",
    metric3Value: "۴۸ از ۲۰۰ اتصال فعال",
    podName: "pg-primary-ha-01",
    dependencies: [
      {
        title: "Primary Write Node",
        channel: "NVMe RAID Pool",
        status: "سالم",
        statusTone: "success",
        latency: "Latency: ۵ms",
        fillPct: 99,
      },
      {
        title: "Read Replica Sync",
        channel: "Streaming WAL",
        status: "همگام",
        statusTone: "success",
        latency: "Lag: ۰ms",
        fillPct: 100,
      },
      {
        title: "PgBouncer Connection Pool",
        channel: "Transaction Mode",
        status: "آزاد",
        statusTone: "success",
        latency: "۲۴٪ ظرفیت",
        fillPct: 76,
      },
    ],
    recentHealthErrors: [
      {
        time: "۰۹:۵۲:۱۱",
        badge: "Pool Exhaustion Transient",
        badgeTone: "warning",
        message: "اشباع لحظه‌ای استخر اتصالات و بازیابی خودکار",
        source: "pgbouncer-main-01",
        reaction: "رفع خودکار در ۸۰۰ میلی‌ثانیه",
        reactionTone: "info",
      },
    ],
  },
];

export const INITIAL_OPERATIONAL_ERRORS: OperationalErrorItem[] = [
  {
    id: "EVT-98421",
    time: "۱۰:۴۱:۳۲",
    service: "Agent Service",
    serviceKey: "Agent Service",
    severity: "Critical",
    title: "Timeout in analysis dispatch loop",
    status: "در انتظار بررسی",
    fullService: "Agent Service (Node.js runtime v20)",
    timestampFull: "۱۴۰۳/۰۲/۲۸ - ۱۰:۴۱:۳۲",
    statusLine: "Status: 504 Gateway Timeout",
    stackTrace: `Error: ETIMEDOUT connect 10.0.4.15:8080
    at Socket.<anonymous> (/app/dist/workers/agent-dispatch.js:142:19)
    at Object.onceWrapper (events.js:421:28)
    at Socket.emit (events.js:315:20) {
  code: 'ETIMEDOUT',
  status: 504,
  context: 'dispatch_evaluation_stream'
}`,
    maskedIp: "۱۹۲.۱۶۸.۱.***",
    maskedSession: "sess-8942-***",
    retries: "۳ بار (با وقفه نمایی ۵۰۰ms)",
  },
  {
    id: "EVT-98418",
    time: "۱۰:۳۶:۱۴",
    service: "Core Backend",
    serviceKey: "Backend",
    severity: "Error",
    title: "WebSocket handshake failure on reconnect",
    status: "در حال پیگیری",
    fullService: "Core Backend Gateway",
    timestampFull: "۱۴۰۳/۰۲/۲۸ - ۱۰:۳۶:۱۴",
    statusLine: "Status: 400 Bad Request",
    stackTrace: `WebSocketHandshakeError: 400 Bad Request
    at verifyClientHandshake (/backend/src/ws/gateway.ts:88:14)
    at emitConnectionError (/backend/node_modules/ws/index.js:210) {
  reason: 'Invalid re-connect session state payload'
}`,
    maskedIp: "۱۹۲.۱۶۸.۱.***",
    maskedSession: "sess-8491-***",
    retries: "۲ بار",
  },
  {
    id: "EVT-98390",
    time: "۱۰:۰۸:۵۰",
    service: "Frontend Client",
    serviceKey: "Frontend",
    severity: "Warning",
    title: "ChunkLoadError in candidate runtime worker",
    status: "رفع‌شده",
    fullService: "Frontend Client Runtime",
    timestampFull: "۱۴۰۳/۰۲/۲۸ - ۱۰:۰۸:۵۰",
    statusLine: "Status: Asset Retry Recovered",
    stackTrace: `ChunkLoadError: Loading chunk 412 failed.
(missing: https://cdn.okala.ir/assets/runtime.412.esm.js)
    at __webpack_require__.f.j (runtime.bundle.js:102)`,
    maskedIp: "۱۷۲.۱۶.۰.***",
    maskedSession: "sess-3312-***",
    retries: "۱ بار (بارگذاری موفق ثانویه)",
  },
  {
    id: "EVT-98354",
    time: "۰۹:۵۲:۱۱",
    service: "Database Cluster",
    serviceKey: "Database",
    severity: "Error",
    title: "Connection pool exhaustion transient",
    status: "رفع‌شده",
    fullService: "Database Cluster (PostgreSQL)",
    timestampFull: "۱۴۰۳/۰۲/۲۸ - ۰۹:۵۲:۱۱",
    statusLine: "Status: SQLSTATE 53300",
    stackTrace: `error: remaining connection slots are reserved for non-replication superuser connections
    at Connection.parseE (/node_modules/pg/lib/connection.js:614:13) {
  severity: 'FATAL',
  code: '53300'
}`,
    maskedIp: "۱۰.۰.۴.***",
    maskedSession: "sess-global-***",
    retries: "حل‌شده به شکل خودکار توسط PgBouncer",
  },
];

export const INITIAL_DIAGNOSTIC_EVENTS: DiagnosticEventItem[] = [
  {
    id: "COR-84219",
    corrId: "COR-84219-AGNT-TRC",
    time: "۱۰:۴۲:۱۵",
    dayLabel: "امروز",
    timestampFull: "1403/02/28 - 10:42:15.240",
    service: "Agent Service",
    serviceKey: "agent",
    serviceIcon: "psychology",
    serviceRuntime: "Agent Service (Node.js v20 / worker-4)",
    eventType: "خطای سرویس (Service error)",
    eventTypeKey: "error",
    severity: "Critical",
    severityFa: "بحرانی (Critical)",
    summaryTitle: "خطای مهلت زمانی اتصال به کارگزار در گیت‌وی ۵۰۴",
    summaryMono: "upstream timeout after 15000ms via gateway:8080",
    errorCode: "ETIMEDOUT (HTTP 504 Gateway Timeout)",
    investigationStatus: "در انتظار بررسی تیم پشتیبانی فنی",
    trace: `[2024-05-18T10:42:15.240Z] [CRITICAL] [PID:41890] [worker-4] [trace: COR-84219-AGNT-TRC]
Gateway upstream socket initiation to http://internal-agent-evaluator:8080/stream
Error: ETIMEDOUT (Connection timed out after 15000ms)
    at Timeout._onTimeout (/app/node_modules/undici/lib/client.js:1248:15)
    at listOnTimeout (node:internal/timers:573:17)
    at process.processTimers (node:internal/timers:514:7) {
  code: 'ETIMEDOUT',
  status: 504,
  socketPath: null,
  remoteAddress: '***.192.168.1',
  clientSession: '***-sess-8942',
  anonymizedScope: 'technical_layer_evaluation_runtime',
  pipelineState: 'RECORDING_PIPELINE_ACTIVE_RETRY'
}
[AUDIT] Masked trace complete. No candidate PII or evaluation scoring payload loaded in trace scope.`,
  },
  {
    id: "COR-73190",
    corrId: "COR-73190-NET-WSS",
    time: "۱۰:۳۸:۰۲",
    dayLabel: "امروز",
    timestampFull: "1403/02/28 - 10:38:02.109",
    service: "Backend",
    serviceKey: "backend",
    serviceIcon: "dns",
    serviceRuntime: "Backend Core (Go v1.22 / gateway-ingress)",
    eventType: "قطع اتصال شبکه (Network)",
    eventTypeKey: "network",
    severity: "Error",
    severityFa: "خطا (Error)",
    summaryTitle: "بازنشانی دست‌دادن اتصال وب‌سوکت کلاینت",
    summaryMono: "ECONNRESET in wss-socket handshake bridge",
    errorCode: "ECONNRESET (WebSocket handshake aborted)",
    investigationStatus: "در حال پیگیری تیم فنی",
    trace: `[2024-05-18T10:38:02.109Z] [ERROR] [ingress-net-02] [trace: COR-73190-NET-WSS]
Client abrupt connection drop during TLS session negotiation
read: connection reset by peer
  masked_remote_ip: '***.172.20.4'
  session_tunnel: '***-wss-channel-18'
  retry_count: 3
  status: 'ABORTED_BY_FIREWALL_HEURISTICS'`,
  },
  {
    id: "COR-62041",
    corrId: "COR-62041-FE-MEDIA",
    time: "۱۰:۳۱:۱۴",
    dayLabel: "امروز",
    timestampFull: "1403/02/28 - 10:31:14.882",
    service: "Frontend",
    serviceKey: "frontend",
    serviceIcon: "desktop_windows",
    serviceRuntime: "Frontend Web (Chromium MediaPipeline)",
    eventType: "وقفه در ضبط (Recording)",
    eventTypeKey: "record",
    severity: "Warning",
    severityFa: "هشدار (Warning)",
    summaryTitle: "افت فریم غیرمجاز یا وقفه در استریم مدیا پایپ",
    summaryMono: "MediaRecorder frame drop delta > 850ms",
    errorCode: "MEDIA_DELTA_DROP (Dropped frames threshold exceeded)",
    investigationStatus: "در انتظار بررسی تیم پشتیبانی فنی",
    trace: `[2024-05-18T10:31:14.882Z] [WARN] [media-pipe] [trace: COR-62041-FE-MEDIA]
MediaRecorder chunk delta exceeded threshold (850ms)
  device_profile: 'Chrome 124 / Desktop Linux'
  masked_session: '***-sess-6103'
  recovery: 'BITRATE_SCALED_DOWN_360P'`,
  },
  {
    id: "COR-51108",
    corrId: "COR-51108-PG-POOL",
    time: "۱۰:۲۵:۴۴",
    dayLabel: "امروز",
    timestampFull: "1403/02/28 - 10:25:44.015",
    service: "PostgreSQL",
    serviceKey: "postgres",
    serviceIcon: "database",
    serviceRuntime: "PostgreSQL Cluster (v16 / PgBouncer)",
    eventType: "تغییر وضعیت سرویس (Status)",
    eventTypeKey: "status",
    severity: "Info",
    severityFa: "اطلاعات (Info)",
    summaryTitle: "بازیابی موفق استخر اتصالات کلاستر داده",
    summaryMono: "pgpool pool-active replenished [count=50]",
    errorCode: "POOL_REPLENISHED (Healthy State Restored)",
    investigationStatus: "بررسی شد و رفع گردید",
    trace: `[2024-05-18T10:25:44.015Z] [INFO] [pgpool-ha] [trace: COR-51108-PG-POOL]
Connection pool replenished to 50 active slots across primary & replica
  replication_lag_ms: 0
  active_transactions: 14`,
  },
  {
    id: "COR-49812",
    corrId: "COR-49812-FE-CHUNK",
    time: "۱۰:۱۰:۱۹",
    dayLabel: "امروز",
    timestampFull: "1403/02/28 - 10:10:19.512",
    service: "Frontend",
    serviceKey: "frontend",
    serviceIcon: "desktop_windows",
    serviceRuntime: "Frontend Web (Edge CDN Loader)",
    eventType: "خطای سرویس (Service error)",
    eventTypeKey: "error",
    severity: "Warning",
    severityFa: "هشدار (Warning)",
    summaryTitle: "تلاش مجدد برای دریافت بسته‌های استاتیک باندل",
    summaryMono: "chunk-fetch retry attempt 2/3 for vendor.js",
    errorCode: "CHUNK_RETRY_OK (Recovered on Attempt 2)",
    investigationStatus: "بررسی شد و رفع گردید",
    trace: `[2024-05-18T10:10:19.512Z] [WARN] [cdn-edge] [trace: COR-49812-FE-CHUNK]
Asset vendor.js fetch retry 2/3 succeeded from Tehran Edge PoP
  edge_pop: 'THR-01'
  cache_status: 'HIT'`,
  },
];

export const INITIAL_TECHNICAL_LOGS: TechnicalLogItem[] = [
  {
    id: "LOG-77201",
    time: "۱۰:۴۳:۰۱",
    service: "Frontend",
    event: "TabHidden",
    eventFa: "تغییر فوکوس تب",
    severity: "Warning",
    status: "ثبت موفق",
    details: "visibilityState changed to hidden; blurred at document level",
    maskedSession: "sess-8491-***",
    maskedIp: "192.168.1.***",
  },
  {
    id: "LOG-77198",
    time: "۱۰:۴۲:۴۵",
    service: "Frontend",
    event: "CameraStopped",
    eventFa: "قطع وب‌کم",
    severity: "Error",
    status: "نیازمند تحلیل",
    details: "MediaStreamTrack ended unexpectedly; hardware stream lost",
    maskedSession: "sess-8491-***",
    maskedIp: "192.168.1.***",
  },
  {
    id: "LOG-77189",
    time: "۱۰:۴۰:۱۲",
    service: "Frontend",
    event: "ScreenShareStopped",
    eventFa: "توقف اسکرین",
    severity: "Warning",
    status: "ثبت موفق",
    details: "getDisplayMedia track status inactive by user or system",
    maskedSession: "sess-3312-***",
    maskedIp: "10.20.4.***",
  },
  {
    id: "LOG-77164",
    time: "۱۰:۳۵:۵۰",
    service: "Frontend",
    event: "CopyAttempt",
    eventFa: "تلاش برای کپی",
    severity: "Warning",
    status: "ثبت موفق",
    details:
      "Clipboard copy event intercepted by DOM handler (payload length: 48 bytes)",
    maskedSession: "sess-9904-***",
    maskedIp: "172.16.0.***",
  },
  {
    id: "LOG-77160",
    time: "۱۰:۳۵:۵۵",
    service: "Frontend",
    event: "PasteAttempt",
    eventFa: "تلاش برای پیست",
    severity: "Warning",
    status: "ثبت موفق",
    details: "Clipboard paste blocked by evaluation sandbox security rule",
    maskedSession: "sess-9904-***",
    maskedIp: "172.16.0.***",
  },
  {
    id: "LOG-77140",
    time: "۱۰:۳۰:۱۰",
    service: "Backend",
    event: "Reentered",
    eventFa: "ورود مجدد پس از قطع",
    severity: "Info",
    status: "ثبت موفق",
    details: "Candidate reconnect token validated; re-entered session pipeline",
    maskedSession: "sess-1209-***",
    maskedIp: "192.168.1.***",
  },
  {
    id: "LOG-77112",
    time: "۱۰:۲۲:۴۰",
    service: "Backend",
    event: "ConcurrentSessionBlocked",
    eventFa: "مسدودسازی نشست همزمان",
    severity: "Error",
    status: "نیازمند تحلیل",
    details: "Second WebSocket connection rejected for active candidate token",
    maskedSession: "sess-5541-***",
    maskedIp: "10.200.1.***",
  },
  {
    id: "LOG-77095",
    time: "۱۰:۱۵:۰۳",
    service: "Frontend",
    event: "Idle",
    eventFa: "عدم تعامل کلاینت",
    severity: "Warning",
    status: "ثبت موفق",
    details: "No DOM interaction / mouse movement detected for > 120s",
    maskedSession: "sess-6710-***",
    maskedIp: "192.168.1.***",
  },
  {
    id: "LOG-77080",
    time: "۱۰:۰۹:۱۸",
    service: "Backend",
    event: "NetworkDisconnected",
    eventFa: "قطع سوکت کلاینت",
    severity: "Error",
    status: "نیازمند تحلیل",
    details: "Socket ping timeout after 15000ms; transport closed abnormally",
    maskedSession: "sess-8491-***",
    maskedIp: "192.168.1.***",
  },
  {
    id: "LOG-77074",
    time: "۱۰:۱۰:۰۵",
    service: "Backend",
    event: "NetworkRestored",
    eventFa: "بازیابی موفق نشست",
    severity: "Info",
    status: "ثبت موفق",
    details: "Transport re-established via fast-path reconnection handshake",
    maskedSession: "sess-8491-***",
    maskedIp: "192.168.1.***",
  },
  {
    id: "LOG-77012",
    time: "۰۹:۴۵:۰۰",
    service: "Media Router",
    event: "RecordingGap",
    eventFa: "شکاف در استریم مدیا",
    severity: "Warning",
    status: "ثبت موفق",
    details: "Audio chunk gap detected (1,400ms delta between frames)",
    maskedSession: "sess-9821-***",
    maskedIp: "10.150.3.***",
  },
];

export interface QuestionOption {
  id: number;
  label: string;
  subtitle: string;
}

export interface ExamQuestion {
  id: number;
  weight: number;
  topic: string;
  questionText: string;
  scenarioTitle: string;
  scenarioMeta: string;
  metricBadge: string;
  trendPoints: string;
  options: QuestionOption[];
}

export function toPersianDigits(input: number | string): string {
  const persianDigits = ["۰", "۱", "۲", "۳", "۴", "۵", "۶", "۷", "۸", "۹"];
  return String(input).replace(/\d/g, (digit) => persianDigits[Number(digit)]);
}

export function formatSecondsToMMSS(totalSeconds: number): string {
  const safeSeconds = Math.max(0, Math.floor(totalSeconds));
  const mins = Math.floor(safeSeconds / 60);
  const secs = safeSeconds % 60;
  const padded = `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  return toPersianDigits(padded);
}

export const EXAM_QUESTIONS: ExamQuestion[] = [
  {
    id: 1,
    weight: 1,
    topic: "استانداردهای آماده‌سازی سبد سفارش در فروشگاه",
    questionText:
      "هنگام دریافت هم‌زمان دو سفارش فوری (Quick Commerce) با اقلام یخچالی و خشک در شعبه، اولویت چیدمان و بسته‌بندی در باکس عایق باید بر چه اساسی انجام شود؟",
    scenarioTitle: "شاخص کنترل کیفیت بسته‌بندی فروشگاه شماره ۱۸ (سعادت‌آباد)",
    scenarioMeta:
      "سقف زمان آماده‌سازی هدف: ۶ دقیقه • دمای استاندارد زنجیره سرد: ۲ تا ۴ درجه",
    metricBadge: "SLA 6m",
    trendPoints: "M0 18 L25 14 L50 15 L75 9 L100 5",
    options: [
      {
        id: 1,
        label:
          "الف) تفکیک کامل اقلام منجمد و یخچالی در محفظه عایق همراه با ژل سرد و ثبت وزن نهایی پیش از تحویل به سفیر",
        subtitle:
          "حفظ دمای ایمن و جلوگیری از میعان رطوبت روی بسته‌بندی‌های کاغذی",
      },
      {
        id: 2,
        label:
          "ب) قرار دادن تمام اقلام در یک کیسه مشترک برای کاهش زمان جمع‌آوری قفسه",
        subtitle: "سرعت بالا بدون رعایت تفکیک حرارتی اقلام حساس",
      },
      {
        id: 3,
        label:
          "ج) تحویل اقلام خشک به سفیر اول و ارسال اقلام یخچالی در نوبت بعدی",
        subtitle: "ایجاد مغایرت در فاکتور مشتری و افزایش هزینه ارسال",
      },
      {
        id: 4,
        label:
          "د) انتظار تا تکمیل ظرفیت ناوگان و خروج هم‌زمان هر دو سفارش با یک بسته‌بندی مشترک",
        subtitle: "ریسک جابه‌جایی اقلام میان دو فاکتور مختلف",
      },
    ],
  },
  {
    id: 2,
    weight: 2,
    topic: "مدیریت کسری موجودی و جایگزینی هوشمند کالا",
    questionText:
      "در صورتی که یکی از اقلام اصلی سفارش مشتری در لحظه جمع‌آوری در قفسه فروشگاه ناموجود باشد، بهترین پروتکل عملیاتی برای حفظ رضایت مشتری و جلوگیری از تأخیر چیست؟",
    scenarioTitle: "گزارش مغایرت موجودی لحظه‌ای (Real-time Stock Drift)",
    scenarioMeta:
      "میانگین نرخ جایگزینی موفق در شبکه اکالا: ۹۱.۴٪ • پنجره تماس با مشتری: ۹۰ ثانیه",
    metricBadge: "91.4% Match",
    trendPoints: "M0 16 L25 13 L50 10 L75 6 L100 4",
    options: [
      {
        id: 1,
        label: "الف) حذف خودکار کالا بدون اطلاع‌رسانی و ارسال مابقی فاکتور",
        subtitle: "افزایش نرخ نارضایتی و لغو سفارش در لحظه تحویل",
      },
      {
        id: 2,
        label:
          "ب) بررسی انبار پشتیبان در ۵۰ ثانیه، پیشنهاد کالای هم‌وزن و هم‌برند با تماس کوتاه و ثبت تأیید سیستمی",
        subtitle: "مطابق دستورالعمل استاندارد عملیات جایگزینی اکالا",
      },
      {
        id: 3,
        label:
          "ج) جایگزینی سلیقه‌ای با کالای گران‌تر بدون هماهنگی تلفنی با مشتری",
        subtitle: "مغایرت مالی در تسویه کیف پول و عدم رضایت خریدار",
      },
      {
        id: 4,
        label: "د) تعلیق سفارش به مدت ۴۵ دقیقه تا زمان شارژ مجدد انبار مرکزی",
        subtitle: "نقض تعهد زمان تحویل فوری و انباشت صف سفارش‌ها",
      },
    ],
  },
  {
    id: 3,
    weight: 1,
    topic: "ایمنی ناوگان و کنترل پیش از حرکت",
    questionText:
      "کدام مورد در چک‌لیست روزانه آغاز شیفت سفیران موتوری اکالا پیش از دریافت نخستین مرسوله، از نظر ایمنی و پایداری باکس حمل الزامی است؟",
    scenarioTitle: "پایش ناوگان پیش از اعزام (Pre-Shift Fleet Inspection)",
    scenarioMeta: "پوشش ۵۴۰ سفیر فعال منطقه‌ای • شاخص ایمنی ناوگان: ۹۸.۲٪",
    metricBadge: "98.2% Safe",
    trendPoints: "M0 19 L25 16 L50 12 L75 7 L100 3",
    options: [
      {
        id: 1,
        label:
          "الف) کنترل قفل باکس عایق، سلامت چراغ‌ها، شارژ بالای ۸۰٪ گوشی عملیاتی و همگام‌سازی GPS",
        subtitle: "تضمین پایداری ردیابی زنده و امنیت مرسوله‌ها در طول مسیر",
      },
      {
        id: 2,
        label:
          "ب) صرفاً ثبت ورود در اپلیکیشن بدون بررسی فیزیکی باکس و باتری دستگاه",
        subtitle: "احتمال قطع ردیابی در میانه مسیرهای طولانی",
      },
      {
        id: 3,
        label:
          "ج) غیرفعال کردن موقعیت‌یاب در زمان ترافیک برای ذخیره مصرف باتری",
        subtitle: "مغایر با پروتکل پایش آنلاین تخصیص سفارش",
      },
      {
        id: 4,
        label:
          "د) تحویل گرفتن مرسوله‌های سنگین بدون بسته شدن کامل قفل ایمنی ترکبند",
        subtitle: "ریسک آسیب به کالاهای شکستنی و ایمنی راکب",
      },
    ],
  },
  {
    id: 4,
    weight: 2,
    topic: "مدیریت تحویل در محل و پرداخت‌های ترکیبی",
    questionText:
      "اگر مشتری هنگام تحویل سفارش ادعا کند مبلغ فاکتور از طریق درگاه آنلاین کسر شده اما در پنل سفیر وضعیت «پرداخت در محل» ثبت شده باشد، اقدام صحیح چیست؟",
    scenarioTitle: "درخواست پشتیبانی لحظه‌ای تسویه (COD Reconciliation)",
    scenarioMeta:
      "زمان پاسخ‌گویی مرکز تماس عملیات: زیر ۴۰ ثانیه • سطح دسترسی: سرپرست شیفت",
    metricBadge: "40s Resp",
    trendPoints: "M0 17 L25 15 L50 11 L75 8 L100 5",
    options: [
      {
        id: 1,
        label: "الف) دریافت مجدد وجه نقدی از مشتری به صورت اجباری و بستن سفارش",
        subtitle: "ایجاد شکایت مالی و کسر امتیاز کیفی شعبه",
      },
      {
        id: 2,
        label: "ب) بازگرداندن کل سفارش به فروشگاه بدون استعلام وضعیت تراکنش",
        subtitle: "تحمیل هزینه لجستیک برگشتی و نارضایتی مشتری",
      },
      {
        id: 3,
        label:
          "ج) استعلام آنی کد پیگیری تراکنش از پشتیبانی عملیات، تطبیق وضعیت تسویه و تحویل با ثبت کد تأیید",
        subtitle: "پروتکل رسمی پیشگیری از پرداخت مضاعف و حفظ اعتماد مشتری",
      },
      {
        id: 4,
        label: "د) تحویل کالا و تسویه شخصی بدون ثبت گزارش در سامانه مالی",
        subtitle: "مغایرت حسابداری در تراز پایان روز شعبه",
      },
    ],
  },
  {
    id: 5,
    weight: 2,
    topic: "اولویت‌بندی سفارش‌های VIP و زمان‌بندی‌شده",
    questionText:
      "در بازه اوج سفارش‌های عصرگاهی (۱۷ تا ۲۰)، هم‌زمان ۳ سفارش زمان‌بندی‌شده (Scheduled) و ۵ سفارش فوری در صف پردازش هستند. سرپرست عملیات چگونه صف را مدیریت می‌کند؟",
    scenarioTitle: "توزیع بار پردازش هاب مرکزی (Peak Load Balancing)",
    scenarioMeta:
      "نسبت سفارش‌های زمان‌بندی‌شده: ۳۸٪ • پنجره تحویل مجاز: ±۱۰ دقیقه",
    metricBadge: "±10m Window",
    trendPoints: "M0 20 L25 14 L50 11 L75 7 L100 3",
    options: [
      {
        id: 1,
        label:
          "الف) پردازش پیشینی سفارش‌های زمان‌بندی‌شده ۲۰ دقیقه قبل از پنجره تحویل و اجرای موازی سفارش‌های فوری",
        subtitle: "تضمین عدم تأخیر در هر دو دسته بدون ایجاد گلوگاه در صندوق",
      },
      {
        id: 2,
        label:
          "ب) توقف کامل سفارش‌های فوری تا اتمام همه سفارش‌های زمان‌بندی‌شده روز",
        subtitle: "افزایش شدید زمان انتظار مشتریان فوری",
      },
      {
        id: 3,
        label: "ج) واگذاری اولویت‌بندی به انتخاب تصادفی جمع‌آورندگان فروشگاه",
        subtitle: "فقدان کنترل مرکزی و از دست رفتن SLA",
      },
      {
        id: 4,
        label:
          "د) انتقال تمامی سفارش‌های زمان‌بندی‌شده به بازه زمانی شبانه بدون هماهنگی",
        subtitle: "لغو خودکار سفارش و جریمه عملیاتی",
      },
    ],
  },
  {
    id: 6,
    weight: 2,
    topic: "تحلیل عملکرد شاخص‌های کلیدی (KPI) شعب",
    questionText:
      "اگر در یک فروشگاه زنجیره‌ای، شاخص «زمان تحویل درب منزل» مطلوب است اما «زمان آماده‌سازی در فروشگاه (Picking Time)» ۴۰٪ بالاتر از میانگین باشد، گلوگاه اصلی کجاست؟",
    scenarioTitle: "داشبورد تحلیل بهره‌وری داخلی فروشگاه‌های افق کوروش",
    scenarioMeta:
      "میانگین زمان جمع‌آوری استاندارد: ۴.۵ دقیقه • وضعیت فعلی شعبه: ۶.۳ دقیقه",
    metricBadge: "+40% Pick",
    trendPoints: "M0 19 L25 17 L50 14 L75 11 L100 6",
    options: [
      {
        id: 1,
        label: "الف) کمبود تعداد سفیران موتوری در خیابان‌های منتهی به شعبه",
        subtitle:
          "بر خلاف داده فعلی که سرعت تحویل در مسیر را مطلوب نشان می‌دهد",
      },
      {
        id: 2,
        label:
          "ب) چیدمان غیراصولی قفسه‌ها، نبود خط‌مشی مسیر کوتاه جمع‌آوری یا تأخیر در تأیید صندوق اختصاصی اکالا",
        subtitle: "نیاز به بازنگری جریان کار داخل فروشگاه (In-Store Workflow)",
      },
      {
        id: 3,
        label: "ج) نرخ ترافیک شهری در مسیرهای فرعی منطقه",
        subtitle:
          "ترافیک بر زمان سفر سفیر اثر می‌گذارد نه بر زمان جمع‌آوری قفسه",
      },
      {
        id: 4,
        label: "د) کیفیت پایین باکس‌های حمل موتوری",
        subtitle: "بی‌ارتباط با سرعت پیداکردن کالا در سالن فروش",
      },
    ],
  },
  {
    id: 7,
    weight: 2,
    topic: "تحلیل و بهینه‌سازی مسیرهای هم‌راستا در توزیع تندمصرف",
    questionText:
      "در سناریویی که ناوگان توزیع با افزایش ناگهانی ۳۵ درصدی سفارش‌های همزمان در ساعات اوج مواجه می‌شود، کدام رویکرد تخصیص دینامیک سفیران بالاترین بهره‌وری زمانی و کمترین نرخ تأخیر تحویل (SLA) را تضمین می‌کند؟",
    scenarioTitle: "داده‌های لجستیکی جاری هاب شماره ۴ (غرب تهران)",
    scenarioMeta:
      "نرخ سفارش: ۱۸۴ مرسوله در ساعت • تعداد ناوگان فعال: ۲۲ سفیر موتوری",
    metricBadge: "+35% Surge",
    trendPoints: "M0 20 L25 18 L50 12 L75 8 L100 2",
    options: [
      {
        id: 1,
        label:
          "الف) بازتوزیع دسته‌ای بر مبنای تراکم جغرافیایی شعاعی و اولویت سفارش‌های منجمد",
        subtitle: "دسته‌بندی مرسوله‌های زنجیره سرد با شعاع حداکثر ۱.۵ کیلومتر",
      },
      {
        id: 2,
        label:
          "ب) تخصیص تک‌سفارشی نقطه‌ای بر مبنای نزدیک‌ترین سفیر آماده به مبدأ انبار",
        subtitle: "روش سنتی FIFO بدون در نظر گرفتن خوشه‌بندی جغرافیایی",
      },
      {
        id: 3,
        label:
          "ج) ترکیب بافرهای توزیع منطقه‌ای با الگوریتم زمان سفر متغیر در ترافیک شهری",
        subtitle:
          "رویکرد پیشنهادی برای هاب‌های با تراکم متغیر بر مبنای نقشه‌های ترافیکی زنده",
      },
      {
        id: 4,
        label:
          "د) ایجاد صف ثابت توزیع در هاب مرکزی و هدایت سفیران پس از بازگشت کامل",
        subtitle: "روش متمرکز با تأخیر در بازتخصیص ناوگان در مسیر",
      },
    ],
  },
  {
    id: 8,
    weight: 1,
    topic: "کنترل کیفی مرسوله‌های حساس و شکستنی",
    questionText:
      "در بسته‌بندی بطری‌های شیشه‌ای و تخم‌مرغ در کنار بطری‌های آب‌معدنی ۶ عددی، استاندارد ایمنی چیدمان در باکس سفیر چگونه تعریف می‌شود؟",
    scenarioTitle: "پروتکل سلامت فیزیکی مرسوله (Damage Prevention)",
    scenarioMeta: "شاخص آسیب فیزیکی مجاز: زیر ۰.۱۵٪ کل مرسوله‌ها",
    metricBadge: "<0.15% Dmg",
    trendPoints: "M0 16 L25 14 L50 11 L75 7 L100 4",
    options: [
      {
        id: 1,
        label:
          "الف) قرارگیری اقلام سنگین در کف باکس، استفاده از جداکننده ضربه‌گیر و تثبیت اقلام شکستنی در لایه بالایی",
        subtitle: "جلوگیری از له‌شدگی در ترمزهای ناگهانی و دست‌اندازها",
      },
      {
        id: 2,
        label: "ب) قرار دادن تخم‌مرغ در کف باکس به منظور ثبات بیشتر وزن",
        subtitle: "باعث شکستن و آلودگی سایر اقلام فاکتور می‌شود",
      },
      {
        id: 3,
        label: "ج) آویزان کردن کیسه‌های شکستنی از دستگیره فرمان موتور",
        subtitle: "خطر بالای تصادف و نقض استاندارد حمل حرفه‌ای",
      },
      {
        id: 4,
        label: "د) چیدمان فشرده بدون فضای حائل میان بطری‌های شیشه‌ای",
        subtitle: "برخورد مستقیم شیشه‌ها در لرزش جاده",
      },
    ],
  },
  {
    id: 9,
    weight: 2,
    topic: "مدیریت بحران در قطعی شبکه فروشگاه",
    questionText:
      "چنانچه اینترنت فیبر نوری یکی از شعب پرتردد به مدت ۱۵ دقیقه قطع شود و ۵ سفارش در حال ارسال باشند، نخستین اقدام سرپرست عملیات شعبه چیست؟",
    scenarioTitle: "پروتکل تداوم کسب‌وکار (BCP) در شعب عملیاتی",
    scenarioMeta:
      "میانگین سفارش در صف شعبه: ۱۲ مرسوله • پشتیبان شبکه: مودم سیم‌کارتی LTE",
    metricBadge: "BCP Active",
    trendPoints: "M0 18 L25 15 L50 13 L75 9 L100 5",
    options: [
      {
        id: 1,
        label:
          "الف) فعال‌سازی فوری اینترنت پشتیبان (Failover LTE)، هماهنگی با دیسپچ مرکزی برای توقف موقت سفارش جدید تا پایداری اتصال",
        subtitle:
          "جلوگیری از ثبت سفارش‌های معلق و تکمیل تحویل سفارش‌های در جریان",
      },
      {
        id: 2,
        label: "ب) خاموش کردن کامل سیستم‌های صندوق تا رفع قطعی توسط مخابرات",
        subtitle: "از دست رفتن سفارش‌های در جریان و ثبت جریمه",
      },
      {
        id: 3,
        label:
          "ج) اعزام سفیران بدون ثبت کد تحویل و نگهداری برگه کاغذی برای روز بعد",
        subtitle: "عدم همگام‌سازی موجودی و ریسک خطای مالی",
      },
      {
        id: 4,
        label: "د) لغو یک‌طرفه تمامی ۵ سفارش در حال ارسال",
        subtitle: "آسیب جدی به تجربه مشتری و شاخص تکمیل سفارش",
      },
    ],
  },
  {
    id: 10,
    weight: 2,
    topic: "کد تحویل امن (OTP) و احراز گیرنده",
    questionText:
      "مشتری درخواست دارد مرسوله را در غیاب خود به نگهبان ساختمان تحویل دهید و کد تحویل (OTP) را ارائه نمی‌دهد. رویه مجاز چیست؟",
    scenarioTitle: "ممیزی امنیت تحویل مرسوله‌های با ارزش بالا",
    scenarioMeta: "نرخ موفقیت تحویل امن با کد تأیید: ۹۹.۶٪",
    metricBadge: "OTP Verify",
    trendPoints: "M0 19 L25 15 L50 12 L75 6 L100 3",
    options: [
      {
        id: 1,
        label: "الف) رها کردن مرسوله در لابی و بستن دستی سفارش در سیستم",
        subtitle: "ریسک مفقودی کالا و مسئولیت مستقیم سفیر",
      },
      {
        id: 2,
        label:
          "ب) تماس مستقیم با شماره ثبت‌شده مشتری، ثبت رضایت ضبط‌شده در پشتیبانی و تایید کد ارسال‌شده به مالک سفارش",
        subtitle: "تضمین مستندسازی تحویل و پیشگیری از اختلاف بعدی",
      },
      {
        id: 3,
        label: "ج) دریافت امضای دستی روی برگه کاغذی از فرد رهگذر",
        subtitle: "فاقد اعتبار سیستمی در سامانه پایش تحویل",
      },
      {
        id: 4,
        label: "د) بازگشت بدون تماس با مشتری یا مرکز پشتیبانی",
        subtitle: "کاهش نرخ تحویل موفق در نخستین مراجعه",
      },
    ],
  },
  {
    id: 11,
    weight: 2,
    topic: "تحلیل ظرفیت هاب و خوشه‌بندی مناطق",
    questionText:
      "در طراحی محدوده پوشش یک دارک‌استور جدید اکالا، کدام عامل بیشترین تأثیر را بر کاهش هزینه لجستیک به ازای هر سفارش (Cost per Order) دارد؟",
    scenarioTitle: "مدل‌سازی شعاع عملیاتی دارک‌استورهای شهری",
    scenarioMeta:
      "شعاع بهینه استاندارد: ۲.۸ کیلومتر • میانگین چرخه رفت‌وبرگشت: ۲۴ دقیقه",
    metricBadge: "2.8km Radius",
    trendPoints: "M0 17 L25 14 L50 10 L75 7 L100 3",
    options: [
      {
        id: 1,
        label:
          "الف) تراکم سفارش هم‌زمان در شعاع بهینه و امکان ادغام دو سفارش هم‌مسیر (Batching)",
        subtitle: "افزایش بهره‌وری هر کیلومتر پیمایش سفیر",
      },
      {
        id: 2,
        label: "ب) گسترش شعاع پوشش به ۱۰ کیلومتر برای جذب سفارش‌های پراکنده",
        subtitle: "افزایش شدید زمان سفر و هزینه استهلاک ناوگان",
      },
      {
        id: 3,
        label: "ج) استفاده از خودروی ون برای تمام سفارش‌های زیر ۵ کیلوگرم",
        subtitle: "کاهش مانورپذیری در ترافیک و افزایش هزینه سوخت",
      },
      {
        id: 4,
        label: "د) حذف شیفت‌های کم‌تردد و تجمیع همه سفارش‌ها در ساعت ۲۱",
        subtitle: "مغایر با ماهیت تحویل سریع خواربار",
      },
    ],
  },
  {
    id: 12,
    weight: 1,
    topic: "بهداشت و نگهداری تجهیزات زنجیره سرد",
    questionText:
      "دوره استاندارد شستشو و ضدعفونی باکس‌های حرارتی حمل اقلام پروتئینی و لبنی و بررسی سلامت درزگیرهای آن‌ها چگونه باید اجرا شود؟",
    scenarioTitle: "ممیزی بهداشت انبار و ناوگان افق کوروش",
    scenarioMeta: "استاندارد کنترل کیفیت: ممیزی روزانه + ضدعفونی دوره‌ای",
    metricBadge: "HACCP Std",
    trendPoints: "M0 18 L25 16 L50 12 L75 8 L100 5",
    options: [
      {
        id: 1,
        label:
          "الف) بازبینی روزانه پیش از شیفت، نظافت فوری پس از هر نشت احتمالی و ضدعفونی کامل در پایان هفته با ثبت چک‌لیست",
        subtitle: "حفظ سلامت مواد غذایی و پیشگیری از انتقال بو",
      },
      {
        id: 2,
        label: "ب) شستشوی سالانه هم‌زمان با تعویض ناوگان",
        subtitle: "مغایر با اصول اولیه بهداشت زنجیره غذایی",
      },
      {
        id: 3,
        label: "ج) عدم نیاز به نظافت در صورت استفاده از نایلون فروشگاهی",
        subtitle: "نفوذ رطوبت و آلودگی در کف باکس",
      },
      {
        id: 4,
        label: "د) استفاده از شوینده‌های صنعتی بودار بدون آبکشی پیش از بارگیری",
        subtitle: "تغییر طعم و بوی اقلام تازه و لبنی",
      },
    ],
  },
  {
    id: 13,
    weight: 2,
    topic: "کنترل مرجوعی و ممیزی کالا در محل",
    questionText:
      "اگر مشتری هنگام تحویل متوجه آسیب‌دیدگی یکی از ۶ قلم سفارش شود و درخواست مرجوعی همان یک قلم را داشته باشد، فرآیند دقیق سیستمی چیست؟",
    scenarioTitle: "مدیریت مرجوعی جزئی در لحظه تحویل (Partial Return)",
    scenarioMeta: "نرخ مرجوعی کل شبکه: ۱.۱٪ • زمان اصلاح فاکتور آنلاین: آنی",
    metricBadge: "1.1% Return",
    trendPoints: "M0 17 L25 13 L50 11 L75 8 L100 4",
    options: [
      {
        id: 1,
        label:
          "الف) ثبت مرجوعی جزئی برای همان ردیف کالا در اپلیکیشن سفیر، عودت خودکار مبلغ به کیف پول مشتری و تحویل ۵ قلم سالم",
        subtitle: "حفظ رضایت مشتری و ثبت دقیق کسری در موجودی برگشتی شعبه",
      },
      {
        id: 2,
        label: "ب) اجبار مشتری به مرجوع کردن کل سفارش یا پذیرش کالای آسیب‌دیده",
        subtitle: "تجربه کاربری نامطلوب و از دست رفتن فروش ۵ قلم دیگر",
      },
      {
        id: 3,
        label: "ج) پرداخت نقدی خسارت از جیب سفیر بدون ثبت در سامانه",
        subtitle: "عدم ردیابی علت آسیب‌دیدگی و خطای حسابداری",
      },
      {
        id: 4,
        label: "د) تحویل سفارش کامل و موکول کردن پیگیری به تماس هفته آینده",
        subtitle: "کاهش اعتماد مشتری به پشتیبانی لحظه‌ای",
      },
    ],
  },
  {
    id: 14,
    weight: 2,
    topic: "بهینه‌سازی مصرف ناوگان در شرایط جوی نامساعد",
    questionText:
      "در روزهای بارانی و برفی که زمان سفر ناوگان ۳۵٪ افزایش می‌یابد و تقاضا بالا می‌رود، سرپرست منطقه چه تنظیماتی را در پنل عملیات پیشنهاد می‌کند؟",
    scenarioTitle: "شبیه‌سازی عملیات شرایط جوی نامساعد (Weather Surge)",
    scenarioMeta: "ضریب تعدیل زمان سفر: ۱.۳۵x • هدف: حفظ پایداری نرخ تکمیل",
    metricBadge: "1.35x Factor",
    trendPoints: "M0 20 L25 16 L50 14 L75 9 L100 4",
    options: [
      {
        id: 1,
        label:
          "الف) به‌روزرسانی پویای زمان تحویل تخمینی (ETA)، محدودسازی موقت شعاع سفارش‌های غیرفوری و فعال‌سازی پاداش انگیزشی ناوگان",
        subtitle: "مدیریت صادقانه انتظار مشتری و حفظ حضور سفیران فعال",
      },
      {
        id: 2,
        label:
          "ب) نمایش همان زمان تحویل ۲۰ دقیقه‌ای روزهای عادی برای جذب سفارش بیشتر",
        subtitle: "تضمین تأخیر سیستماتیک و موج لغو سفارش‌ها",
      },
      {
        id: 3,
        label: "ج) توقف کامل فعالیت تمام شعب در نخستین بارش خفیف",
        subtitle: "از دست رفتن فرصت فروش در اوج تقاضای خانوار",
      },
      {
        id: 4,
        label:
          "د) افزایش سقف تعداد سفارش هر سفیر به ۶ مرسوله هم‌زمان بدون باکس",
        subtitle: "خیس شدن اقلام و آسیب به ناوگان",
      },
    ],
  },
  {
    id: 15,
    weight: 1,
    topic: "ارتباط حرفه‌ای و آداب تحویل درب منزل",
    questionText:
      "در زمان مراجعه سفیر به واحد مشتری در مجتمع‌های مسکونی، رعایت کدام اصل رفتاری بیشترین تأثیر را در امتیاز نظرسنجی پس از تحویل دارد؟",
    scenarioTitle: "شاخص تجربه مشتری در نقطه تماس نهایی (CSAT)",
    scenarioMeta:
      "میانگین امتیاز رضایت هدف: ۴.۸۵ از ۵ • وزن نظرسنجی در ارزیابی: ۳۰٪",
    metricBadge: "4.85 / 5.0",
    trendPoints: "M0 19 L25 15 L50 11 L75 6 L100 3",
    options: [
      {
        id: 1,
        label:
          "الف) پوشش مرتب با لباس فرم، احوال‌پرسی محترمانه، تحویل بسته با دو دست و تأیید سلامت اقلام پیش از خداحافظی",
        subtitle: "نمایندگی حرفه‌ای از برند افق کوروش و اُکالا در خانه مشتری",
      },
      {
        id: 2,
        label:
          "ب) زنگ زدن مکرر آیفون و درخواست از مشتری برای پایین آمدن به پارکینگ در تمام شرایط",
        subtitle: "مغایر با استاندارد تحویل درب واحد",
      },
      {
        id: 3,
        label:
          "ج) درخواست مستقیم ثبت امتیاز ۵ ستاره با اصرار در مقابل درب منزل",
        subtitle: "ایجاد حس ناخوشایند برای مشتری و خلاف دستورالعمل",
      },
      {
        id: 4,
        label: "د) قرار دادن کیسه روی زمین بدون اطلاع و ترک فوری محل",
        subtitle: "کاهش شدید حس امنیت و کیفیت خدمات",
      },
    ],
  },
  {
    id: 16,
    weight: 2,
    topic: "پایش لحظه‌ای انحراف مسیر (Route Deviation)",
    questionText:
      "سیستم پایش هوشمند هشدار می‌دهد که یک سفیر پس از دریافت مرسوله زنجیره سرد به مدت ۱۲ دقیقه در نقطه‌ای خارج از مسیر بهینه متوقف شده است. اقدام فوری چیست؟",
    scenarioTitle: "هشدار تله‌متری و ردیابی ناوگان فعال",
    scenarioMeta:
      "آستانه هشدار توقف غیرعادی: ۵ دقیقه • وضعیت مرسوله: زنجیره سرد حساس",
    metricBadge: "12m Stop",
    trendPoints: "M0 16 L25 15 L50 12 L75 7 L100 3",
    options: [
      {
        id: 1,
        label:
          "الف) تماس فوری ناظر شیفت برای بررسی وضعیت ایمنی سفیر (خرابی موتور یا حادثه) و در صورت لزوم اعزام سفیر جایگزین",
        subtitle: "حمایت از سفیر در شرایط اضطراری و نجات مرسوله پیش از افت دما",
      },
      {
        id: 2,
        label: "ب) انتظار تا پایان شیفت و کسر جریمه خودکار بدون پرس‌وجو",
        subtitle: "از دست رفتن مرسوله مشتری و بی‌توجهی به ایمنی همکار",
      },
      {
        id: 3,
        label: "ج) لغو سفارش مشتری به صورت خودکار بدون اطلاع به سفیر",
        subtitle: "سرگردانی سفیر با بار در مسیر",
      },
      {
        id: 4,
        label: "د) نادیده گرفتن هشدار تا رسیدن به ۳۰ دقیقه توقف",
        subtitle: "خراب شدن کامل اقلام منجمد و یخچالی",
      },
    ],
  },
  {
    id: 17,
    weight: 2,
    topic: "تعامل بین‌واحدی فروشگاه و تیم جمع‌آوری",
    questionText:
      "در شعبه‌ای که خریداران حضوری و جمع‌آورندگان آنلاین هم‌زمان از صندوق‌ها استفاده می‌کنند، چگونه می‌توان زمان انتظار صندوق را به حداقل رساند؟",
    scenarioTitle:
      "بهینه‌سازی جریان خروج سفارش‌های آنلاین در فروشگاه‌های پرمراجع",
    scenarioMeta: "نسبت سفارش آنلاین به حضوری: ۴۲٪ در ساعات اوج",
    metricBadge: "42% Online",
    trendPoints: "M0 19 L25 16 L50 12 L75 8 L100 4",
    options: [
      {
        id: 1,
        label:
          "الف) تخصیص لاین صندوق سریع اختصاصی یا اسکنر همراه (Handheld POS) برای ثبت آنی فاکتورهای اکالا",
        subtitle: "جلوگیری از تداخل صف مشتریان حضوری و تاخیر ارسال",
      },
      {
        id: 2,
        label: "ب) ایستادن جمع‌آورندگان در انتهای صف معمولی مشتریان حضوری",
        subtitle: "اتلاف ۱۵ تا ۲۰ دقیقه‌ای در هر سفارش",
      },
      {
        id: 3,
        label: "ج) ثبت فاکتور در پایان روز کاری پس از بستن درهای فروشگاه",
        subtitle: "عدم همگام‌سازی موجودی لحظه‌ای و خطای مالی",
      },
      {
        id: 4,
        label: "د) توقف پذیرش مشتریان حضوری هنگام دریافت سفارش آنلاین",
        subtitle: "کاهش فروش فیزیکی فروشگاه",
      },
    ],
  },
  {
    id: 18,
    weight: 2,
    topic: "تحلیل داده‌های لغو سفارش (Cancellation Root Cause)",
    questionText:
      "بررسی هفتگی نشان می‌دهد ۶۵٪ لغو سفارش‌ها در یک منطقه مربوط به بازه زمانی ۱۵ تا ۳۰ دقیقه پس از ثبت است و دلیل اصلی «تأخیر در تخصیص سفیر» بوده است. راهکار ساختاری کدام است؟",
    scenarioTitle: "تحلیل ریشه‌ای نرخ لغو سفارش منطقه ۲",
    scenarioMeta: "سهم تأخیر تخصیص از کل لغوها: ۶۵٪ • هدف کاهش ماهانه: ۴۰٪-",
    metricBadge: "-40% Cancel",
    trendPoints: "M0 18 L25 14 L50 10 L75 6 L100 3",
    options: [
      {
        id: 1,
        label:
          "الف) بازنگری برنامه شیفت سفیران متناسب با منحنی تقاضای ساعتی، جابه‌جایی ناوگان بین هاب‌های همجوار و مشوق‌های ساعتی هدفمند",
        subtitle: "تطبیق عرضه ناوگان با تقاضای واقعی پیش از ایجاد صف",
      },
      {
        id: 2,
        label: "ب) غیرفعال کردن گزینه لغو سفارش در اپلیکیشن مشتری",
        subtitle: "افزایش شدید شکایات و کاهش وفاداری برند",
      },
      {
        id: 3,
        label: "ج) کاهش کیفیت بسته‌بندی برای صرفه‌جویی زمانی ۱ دقیقه‌ای",
        subtitle: "بی‌تأثیر بر مشکل کمبود سفیر آماده",
      },
      {
        id: 4,
        label: "د) ارسال پیامک عذرخواهی بدون تغییر در ظرفیت ناوگان",
        subtitle: "تداوم مشکل عملیاتی در هفته‌های آینده",
      },
    ],
  },
  {
    id: 19,
    weight: 2,
    topic: "امنیت اطلاعات و حفظ حریم خصوصی مشتریان",
    questionText:
      "پس از اتمام تحویل سفارش، در خصوص شماره تماس، آدرس دقیق و محتوای فاکتور مشتری در دستگاه همراه سفیر چه الزامی برقرار است؟",
    scenarioTitle:
      "الزامات انطباق امنیتی و حفاظت از داده‌های شخصی (Data Privacy)",
    scenarioMeta:
      "ممیزی امنیت اطلاعات ISO 27001 • پوشش ارتباطی: شماره تماس امن (Masked)",
    metricBadge: "Masked Call",
    trendPoints: "M0 17 L25 15 L50 11 L75 7 L100 4",
    options: [
      {
        id: 1,
        label:
          "الف) تماس صرفاً از بستر شماره امن (Masked Call) درون‌برنامه‌ای و عدم ذخیره‌سازی یا اشتراک‌گذاری هرگونه اطلاعات مشتری",
        subtitle: "الزام قطعی حفظ حریم خصوصی و محرمانگی داده‌های کاربران",
      },
      {
        id: 2,
        label:
          "ب) ذخیره شماره مشتریان ثابت در مخاطبین شخصی برای تسریع تحویل بعدی",
        subtitle: "نقض صریح قوانین حفاظت از داده‌ها",
      },
      {
        id: 3,
        label: "ج) ارسال تصویر قبض و آدرس مشتری در گروه‌های پیام‌رسان غیررسمی",
        subtitle: "تخلف امنیتی و افشای اطلاعات شخصی",
      },
      {
        id: 4,
        label: "د) تماس مجدد با مشتری پس از شیفت کاری برای پیگیری شخصی",
        subtitle: "مغایر با ضوابط اخلاقی و حرفه‌ای سازمان",
      },
    ],
  },
  {
    id: 20,
    weight: 3,
    topic: "تصمیم‌گیری جامع سرپرستی در شرایط بحران چندگانه",
    questionText:
      "در آخرین ساعت شیفت شبانه، هاب شما با ۳ چالش هم‌زمان روبه‌روست: ۱) اوج ناگهانی سفارش‌ها، ۲) از کار افتادن موقت یکی از فریزرهای ذخیره و ۳) غیبت ناگهانی ۲ سفیر. اولین تصمیم راهبردی و اولویت‌بندی‌شده سرپرست کدام است؟",
    scenarioTitle: "ارزیابی نهایی فرماندهی عملیات و مدیریت هم‌زمان بحران",
    scenarioMeta:
      "سطح تصمیم‌گیری: سرپرست ارشد عملیات • ضریب وزنی سؤال: ۳ (حداکثر)",
    metricBadge: "Weight 3x",
    trendPoints: "M0 20 L25 17 L50 13 L75 7 L100 2",
    options: [
      {
        id: 1,
        label:
          "الف) انتقال فوری موجودی منجمد به فریزر پشتیبان، تعدیل موقت ظرفیت پذیرش و بازتوزیع سفیران هاب مجاور هم‌زمان با هماهنگی پشتیبانی",
        subtitle:
          "حفظ سلامت کالا، جلوگیری از افت SLA و کنترل یکپارچه صف سفارش‌ها",
      },
      {
        id: 2,
        label:
          "ب) پذیرش نامحدود تمام سفارش‌ها و امید به بهبود شرایط تا نیمه‌شب",
        subtitle: "فساد کالاهای منجمد و تأخیر سنگین در تمامی سفارش‌ها",
      },
      {
        id: 3,
        label: "ج) ترک هاب برای خرید قطعات فریزر بدون تعیین جانشین",
        subtitle: "رها شدن مدیریت عملیات در لحظه بحران",
      },
      {
        id: 4,
        label: "د) بستن یک‌طرفه سامانه بدون گزارش‌دهی به مدیر منطقه و تیم فنی",
        subtitle: "ایجاد وقفه غیرمجاز در پوشش شبکه منطقه‌ای",
      },
    ],
  },
];
