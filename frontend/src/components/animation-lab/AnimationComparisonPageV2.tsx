import type { ReactNode } from "react";
import Link from "next/link";
import "@/styles/animation-lab/comparison.css";
import { comparisonWords } from "../portal/comparison-content";

export default function AnimationComparisonPage({
  animation,
}: {
  animation: ReactNode;
}) {
  return (
    <main className="animation-lab-v2" dir="rtl" lang="fa">
      <Link className="animation-lab-v2__back" href="/hr/dashboard">
        بازگشت به داشبورد
      </Link>
      <header className="animation-lab-v2__header">
        <span>آزمایشگاه انیمیشن</span>
        <h1>سامانهٔ ارزیابی هوشمند اکالا</h1>
        <p>مدیریت استعداد، آزمون هوشمند و تحلیل عملکرد</p>
      </header>
      <section
        className="animation-lab-v2__stage"
        aria-label="مفاهیم ارزیابی هوشمند"
      >
        {animation}
        <div
          className="animation-lab-v2__center"
          aria-label="اکالا، ارزیابی هوشمند"
        >
          <strong>اکالا</strong>
          <span>ارزیابی هوشمند</span>
        </div>
      </section>
      <footer className="animation-lab-v2__footer">
        <strong>مدیریت استعداد · آزمون · تحلیل</strong>
        <span>نمونهٔ نمایشی با اعداد فارسی: ۱۲۳۴۵</span>
      </footer>
    </main>
  );
}
