import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { CandidateAssignment, CandidateExamStatus, ExamTemplate } from '../../types';
import { copyToClipboard, toFa } from '../../utils/persian';
import { TEMPLATE_PAGE_SIZE, listExamTemplates } from '../../services/examTemplates';

const STATUS_FILTERS: { id: 'all' | CandidateExamStatus; label: string }[] = [
  { id: 'all', label: 'همه' },
  { id: 'pending', label: 'در انتظار ورود' },
  { id: 'in_progress', label: 'در حال انجام' },
  { id: 'completed', label: 'تکمیل‌شده' },
  { id: 'canceled', label: 'لغوشده' },
];

export const CandidatesView: React.FC = () => {
  const { assignments, createAssignment, cancelAssignment, navigate, showToast } = useApp();

  /**
   * Templates are read from the API here rather than from context: they are the
   * reusable question source an invitation copies from, and the Backend is their
   * only source of truth.
   */
  const [templates, setTemplates] = useState<ExamTemplate[]>([]);
  const [isLoadingTemplates, setIsLoadingTemplates] = useState(true);
  const [templatesError, setTemplatesError] = useState<string | null>(null);

  // Create form state
  const [firstName, setFirstName] = useState('');
  const [lastName, setLastName] = useState('');
  const [phone, setPhone] = useState('');
  const [email, setEmail] = useState('');
  const [selectedTemplateId, setSelectedTemplateId] = useState<number | null>(null);
  const [expiryHours, setExpiryHours] = useState<number>(48);
  // Exam duration is an Exam-creation value, not a template value: the Backend
  // template contract has no duration field. The allowed range is 20 to 25
  // minutes and the default is 25.
  const [customDuration, setCustomDuration] = useState<number>(25);
  const [latestCreated, setLatestCreated] = useState<CandidateAssignment | null>(null);

  // Filters
  const [statusFilter, setStatusFilter] = useState<'all' | CandidateExamStatus>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [cancelTarget, setCancelTarget] = useState<CandidateAssignment | null>(null);

  const loadTemplates = useCallback(async (signal?: AbortSignal) => {
    setIsLoadingTemplates(true);
    setTemplatesError(null);
    try {
      // One page covers the selector: the create form only needs a pickable list,
      // and the Backend caps page_size at 100.
      const result = await listExamTemplates(
        { page: 1, page_size: TEMPLATE_PAGE_SIZE },
        signal,
      );
      if (signal?.aborted) return;
      setTemplates(result.items);
      setSelectedTemplateId((current) => {
        if (current !== null && result.items.some((t) => t.id === current)) return current;
        return result.items[0]?.id ?? null;
      });
    } catch (error) {
      if (signal?.aborted) return;
      setTemplatesError(
        error instanceof Error ? error.message : 'دریافت قالب‌های آزمون ناموفق بود.',
      );
    } finally {
      if (!signal?.aborted) setIsLoadingTemplates(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const timeout = window.setTimeout(
      () => void loadTemplates(controller.signal),
      0,
    );
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [loadTemplates]);

  const selectedTemplate = useMemo(
    () => templates.find((t) => t.id === selectedTemplateId) ?? null,
    [templates, selectedTemplateId],
  );

  const handleTemplateChange = (value: string) => {
    const parsed = Number(value);
    if (Number.isSafeInteger(parsed) && parsed > 0) setSelectedTemplateId(parsed);
  };

  const handleCreateSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!firstName.trim() || !lastName.trim()) {
      showToast('لطفاً نام و نام خانوادگی داوطلب را وارد کنید.', 'warning');
      return;
    }
    if (!phone.trim() && !email.trim()) {
      showToast('وارد کردن شماره تماس یا ایمیل الزامی است.', 'warning');
      return;
    }
    if (!selectedTemplate) {
      showToast('ابتدا یک قالب آزمون انتخاب کنید.', 'warning');
      return;
    }
    if (selectedTemplate.question_count === 0) {
      showToast('قالب انتخاب‌شده سؤالی ندارد. ابتدا سؤالات را در بخش قالب‌ها اضافه کنید.', 'warning');
      return;
    }
    const created = createAssignment({
      candidateName: `${firstName.trim()} ${lastName.trim()}`,
      contact: [phone.trim(), email.trim()].filter(Boolean).join(' / '),
      templateId: selectedTemplate.id,
      templateTitle: selectedTemplate.name,
      templateSubtitle: selectedTemplate.description ?? '',
      questionCount: selectedTemplate.question_count,
      expiryHours,
      durationMinutes: customDuration,
    });
    setLatestCreated(created);
    setFirstName('');
    setLastName('');
    setPhone('');
    setEmail('');
  };

  const handleCopyInvite = async (url: string, name: string) => {
    const ok = await copyToClipboard(url);
    if (ok) {
      showToast(`لینک دعوت اختصاصی ${name} در حافظه کپی شد.`, 'success');
    } else {
      showToast('کپی لینک در مرورگر با خطا مواجه شد.', 'error');
    }
  };

  const filteredAssignments = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return assignments.filter((a) => {
      if (statusFilter !== 'all' && a.status !== statusFilter) return false;
      if (!q) return true;
      return (
        a.candidateName.toLowerCase().includes(q) ||
        a.contact.toLowerCase().includes(q) ||
        a.templateTitle.toLowerCase().includes(q)
      );
    });
  }, [assignments, statusFilter, searchQuery]);

  const counts = useMemo(
    () => ({
      total: assignments.length,
      pendingOrActive: assignments.filter((a) => a.status === 'pending' || a.status === 'in_progress')
        .length,
      completed: assignments.filter((a) => a.status === 'completed').length,
    }),
    [assignments],
  );

  const renderStatusBadge = (status: CandidateExamStatus) => {
    switch (status) {
      case 'pending':
        return (
          <span className="hr-candidates__status hr-candidates__status--pending">
            <span className="hr-candidates__status-dot" />
            در انتظار ورود
          </span>
        );
      case 'in_progress':
        return (
          <span className="hr-candidates__status hr-candidates__status--in-progress">
            <span className="hr-candidates__status-dot hr-candidates__status-dot--pulse" />
            در حال انجام
          </span>
        );
      case 'completed':
        return (
          <span className="hr-candidates__status hr-candidates__status--completed">
            <span className="hr-candidates__status-dot" />
            تکمیل‌شده
          </span>
        );
      case 'canceled':
        return (
          <span className="hr-candidates__status hr-candidates__status--canceled">
            لغوشده
          </span>
        );
    }
  };

  return (
    <div className="hr-candidates">
      {/* Page Title & Snapshot Metrics */}
      <div className="hr-candidates__page-header">
        <div className="hr-candidates__page-heading">
          <h1 className="hr-candidates__page-title">
            مدیریت داوطلب‌ها و صدور لینک آزمون
          </h1>
          <p className="hr-candidates__page-description">
            تخصیص آزمون سفارشی بر اساس قالب‌های استاندارد، ارسال لینک یکتا و پایش وضعیت ورود داوطلبان
          </p>
        </div>

        <div className="hr-candidates__metrics">
          <div className="hr-candidates__metric">
            <p className="hr-candidates__metric-label">کل دعوت‌ها</p>
            <p className="hr-candidates__metric-value tabular-nums">
              {toFa(counts.total)}
            </p>
          </div>
          <div className="hr-candidates__metric">
            <p className="hr-candidates__metric-label">در انتظار / جاری</p>
            <p className="hr-candidates__metric-value hr-candidates__metric-value--warning tabular-nums">
              {toFa(counts.pendingOrActive)}
            </p>
          </div>
          <div className="hr-candidates__metric">
            <p className="hr-candidates__metric-label">تکمیل‌شده</p>
            <p className="hr-candidates__metric-value hr-candidates__metric-value--success tabular-nums">
              {toFa(counts.completed)}
            </p>
          </div>
        </div>
      </div>

      {/* Create Custom Exam Assignment Card */}
      <section className="hr-candidates__create-card">
        <div className="hr-candidates__create-heading">
          <div className="hr-candidates__create-icon-box">
            <span className="material-symbols-outlined hr-candidates__create-icon">add_link</span>
          </div>
          <div>
            <h2 className="hr-candidates__create-title">ایجاد آزمون جدید برای داوطلب</h2>
            <p className="hr-candidates__create-description">
              تعداد سؤالات از قالب مرجع خوانده می‌شود و مدت زمان آزمون قابل تنظیم است.
            </p>
          </div>
        </div>

        <form onSubmit={handleCreateSubmit} className="hr-candidates__create-form">
          <div className="hr-candidates__field">
            <label htmlFor="candidate-first-name" className="hr-candidates__field-label">
              نام *
            </label>
            <input
              type="text"
              id="candidate-first-name"
              autoComplete="given-name"
              required
              value={firstName}
              onChange={(e) => setFirstName(e.target.value)}
              placeholder="نام"
              className="hr-candidates__field-control"
            />
          </div>

          <div className="hr-candidates__field">
            <label htmlFor="candidate-last-name" className="hr-candidates__field-label">
              نام خانوادگی *
            </label>
            <input
              type="text"
              id="candidate-last-name"
              autoComplete="family-name"
              required
              value={lastName}
              onChange={(e) => setLastName(e.target.value)}
              placeholder="نام خانوادگی"
              className="hr-candidates__field-control"
            />
          </div>

          <div className="hr-candidates__field">
            <label htmlFor="candidate-phone" className="hr-candidates__field-label">
              شماره تماس
            </label>
            <input
              type="tel"
              id="candidate-phone"
              autoComplete="tel"
              inputMode="tel"
              dir="ltr"
              value={phone}
              onChange={(e) => setPhone(e.target.value)}
              placeholder="0912..."
              className="hr-candidates__field-control hr-candidates__field-control--ltr"
            />
          </div>

          <div className="hr-candidates__field">
            <label htmlFor="candidate-email" className="hr-candidates__field-label">
              ایمیل
            </label>
            <input
              type="email"
              id="candidate-email"
              autoComplete="email"
              dir="ltr"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="email@example.com"
              className="hr-candidates__field-control hr-candidates__field-control--ltr"
            />
          </div>

          <div className="hr-candidates__field hr-candidates__field--double">
            <label className="hr-candidates__field-label">
              انتخاب قالب آزمون
            </label>
            <select
              value={selectedTemplateId ?? ''}
              onChange={(e) => handleTemplateChange(e.target.value)}
              disabled={isLoadingTemplates || templates.length === 0}
              className="hr-candidates__field-control hr-candidates__field-control--medium"
            >
              {isLoadingTemplates && <option value="">در حال دریافت قالب‌ها...</option>}
              {!isLoadingTemplates && templates.length === 0 && (
                <option value="">قالبی موجود نیست</option>
              )}
              {templates.map((tpl) => (
                <option key={tpl.id} value={tpl.id}>
                  {tpl.name} ({toFa(tpl.question_count)} سؤال)
                </option>
              ))}
            </select>
            {templatesError && (
              <p className="hr-management__empty-state" role="alert">
                <span>{templatesError}</span>
                <button
                  type="button"
                  onClick={() => void loadTemplates()}
                  className="hr-management__list-retry"
                >
                  تلاش دوباره
                </button>
              </p>
            )}
          </div>

          <div>
            <label className="hr-candidates__field-label">
              مهلت اعتبار لینک
            </label>
            <select
              value={expiryHours}
              onChange={(e) => setExpiryHours(Number(e.target.value))}
              className="hr-candidates__field-control"
            >
              <option value={24}>۲۴ ساعت</option>
              <option value={48}>۴۸ ساعت</option>
              <option value={72}>۷۲ ساعت</option>
              <option value={168}>۷ روز</option>
            </select>
          </div>

          <div className="hr-candidates__duration-fields">
            <div>
              <label htmlFor="candidate-duration" className="hr-candidates__field-label hr-candidates__field-label--compact">
                مدت (دقیقه)
              </label>
              <select
                id="candidate-duration"
                value={customDuration}
                onChange={(e) => setCustomDuration(Number(e.target.value))}
                className="hr-candidates__field-control hr-candidates__field-control--compact hr-candidates__field-control--center tabular-nums"
              >
                {[20, 21, 22, 23, 24, 25].map((minutes) => (
                  <option key={minutes} value={minutes}>
                    {toFa(minutes)}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="hr-candidates__field-label hr-candidates__field-label--compact hr-candidates__field-label--muted">
                سؤالات (قالب)
              </label>
              <input
                type="text"
                readOnly
                value={toFa(selectedTemplate?.question_count ?? 0)}
                className="hr-candidates__field-control hr-candidates__field-control--compact hr-candidates__field-control--readonly tabular-nums"
                title="تعداد سؤالات مستقیماً از قالب انتخابی خوانده می‌شود"
              />
            </div>
          </div>

          <div className="hr-candidates__form-footer">
            <span className="hr-candidates__template-note">
              <span className="material-symbols-outlined hr-candidates__template-note-icon">info</span>
              <span>
                قالب انتخاب‌شده: <strong className="hr-candidates__template-note-title">{selectedTemplate?.name ?? '—'}</strong> (
                {toFa(selectedTemplate?.question_count ?? 0)} سؤال استاندارد)
              </span>
            </span>

            <button
              type="submit"
              className="hr-candidates__create-button"
            >
              <span className="material-symbols-outlined hr-candidates__create-button-icon">send</span>
              <span>ایجاد و صدور لینک آزمون</span>
            </button>
          </div>
        </form>

        {/* Newly Created Invite Callout */}
        {latestCreated && (
          <div className="hr-candidates__invite-ready">
            <div className="hr-candidates__invite-ready-copy">
              <span className="material-symbols-outlined hr-candidates__invite-ready-icon">
                check_circle
              </span>
              <div>
                <p className="hr-candidates__invite-ready-title">
                  لینک اختصاصی آزمون برای {latestCreated.candidateName} آماده است:
                </p>
                <p className="hr-candidates__invite-url" dir="ltr">
                  {latestCreated.inviteUrl}
                </p>
              </div>
            </div>
            <div className="hr-candidates__invite-actions">
              <button
                type="button"
                onClick={() => handleCopyInvite(latestCreated.inviteUrl, latestCreated.candidateName)}
                className="hr-candidates__copy-button"
              >
                <span className="material-symbols-outlined hr-candidates__small-action-icon">content_copy</span>
                <span>کپی لینک</span>
              </button>
              <button
                type="button"
                onClick={() =>
                  navigate('candidate', { candidateToken: latestCreated.inviteToken })
                }
                className="hr-candidates__preview-button"
              >
                <span className="material-symbols-outlined hr-candidates__small-action-icon">play_arrow</span>
                <span>اجرا در پورتال داوطلب</span>
              </button>
            </div>
          </div>
        )}
      </section>

      {/* Candidates Table Card */}
      <section className="hr-candidates__table-card">
        <div className="hr-candidates__table-toolbar">
          {/* Status Pills */}
          <div className="hr-candidates__filters">
            {STATUS_FILTERS.map((f) => (
              <button
                key={f.id}
                type="button"
                onClick={() => setStatusFilter(f.id)}
                className={`hr-candidates__filter ${
                  statusFilter === f.id
                    ? 'hr-candidates__filter--active'
                    : 'hr-candidates__filter--idle'
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>

          {/* Search Input */}
          <div className="hr-candidates__search">
            <span className="material-symbols-outlined hr-candidates__search-icon">
              search
            </span>
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="جستجوی داوطلب یا قالب..."
              className="hr-candidates__search-input"
            />
          </div>
        </div>

        <div className="hr-candidates__table-scroll">
          <table className="hr-candidates__table">
            <thead>
              <tr className="hr-candidates__table-heading-row">
                <th className="hr-candidates__table-cell--candidate">داوطلب</th>
                <th>قالب آزمون</th>
                <th className="hr-candidates__table-cell--center">زمان و سؤالات</th>
                <th className="hr-candidates__table-cell--center">مهلت لینک</th>
                <th className="hr-candidates__table-cell--center">وضعیت</th>
                <th className="hr-candidates__table-cell--actions">عملیات</th>
              </tr>
            </thead>
            <tbody className="hr-candidates__table-body">
              {filteredAssignments.map((cand) => {
                const canCancel = cand.status === 'pending' || cand.status === 'in_progress';
                return (
                  <tr key={cand.id} className="hr-candidates__table-row">
                    <td className="hr-candidates__table-cell hr-candidates__table-cell--candidate">
                      <div className="hr-candidates__candidate-identity">
                        <div className="hr-candidates__candidate-avatar">
                          {cand.initials}
                        </div>
                        <div>
                          <p className="hr-candidates__candidate-name">{cand.candidateName}</p>
                          <p className="hr-candidates__candidate-contact" dir="ltr">
                            {cand.contact}
                          </p>
                        </div>
                      </div>
                    </td>
                    <td className="hr-candidates__table-cell">
                      <p className="hr-candidates__template-title">{cand.templateTitle}</p>
                      <p className="hr-candidates__template-subtitle">{cand.templateSubtitle}</p>
                    </td>
                    <td className="hr-candidates__table-cell hr-candidates__table-cell--center">
                      <span className="hr-candidates__duration tabular-nums">
                        {toFa(cand.durationMinutes)} دقیقه / {toFa(cand.questionCount)} سؤال
                      </span>
                    </td>
                    <td className="hr-candidates__table-cell hr-candidates__table-cell--center hr-candidates__expiry tabular-nums">
                      {cand.expiryLabel}
                    </td>
                    <td className="hr-candidates__table-cell hr-candidates__table-cell--center">{renderStatusBadge(cand.status)}</td>
                    <td className="hr-candidates__table-cell hr-candidates__table-cell--actions">
                      <div className="hr-candidates__row-actions">
                        <button
                          type="button"
                          onClick={() => handleCopyInvite(cand.inviteUrl, cand.candidateName)}
                          disabled={cand.status === 'canceled'}
                          className="hr-candidates__row-button hr-candidates__row-button--copy"
                          title="کپی لینک دعوت"
                        >
                          <span className="material-symbols-outlined hr-candidates__row-button-icon">
                            content_copy
                          </span>
                          <span>کپی لینک</span>
                        </button>

                        {cand.status === 'pending' && (
                          <button
                            type="button"
                            onClick={() =>
                              navigate('candidate', { candidateToken: cand.inviteToken })
                            }
                            className="hr-candidates__row-button hr-candidates__row-button--test"
                            title="ورود مستقیم به پورتال داوطلب با این توکن"
                          >
                            <span className="material-symbols-outlined hr-candidates__row-button-icon">
                              open_in_new
                            </span>
                            <span>آزمایش</span>
                          </button>
                        )}

                        <button
                          type="button"
                          onClick={() => setCancelTarget(cand)}
                          disabled={!canCancel}
                          className="hr-candidates__row-button hr-candidates__row-button--cancel"
                        >
                          لغو آزمون
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}

              {filteredAssignments.length === 0 && (
                <tr>
                    <td colSpan={6} className="hr-candidates__empty-state">
                    موردی با فیلترهای انتخابی یافت نشد.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      {/* Cancel Confirmation Modal */}
      {cancelTarget && (
        <div
          className="hr-candidates__cancel-overlay"
          onClick={() => setCancelTarget(null)}
        >
          <div
            className="hr-candidates__cancel-dialog"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="hr-candidates__cancel-heading">
              <div className="hr-candidates__cancel-icon-box">
                <span className="material-symbols-outlined hr-candidates__cancel-icon">cancel</span>
              </div>
              <div>
                <h3 className="hr-candidates__cancel-title">لغو دعوت‌نامه آزمون</h3>
                <p className="hr-candidates__cancel-copy">
                  آیا از لغو آزمون <strong className="hr-candidates__cancel-candidate">{cancelTarget.candidateName}</strong>{' '}
                  برای قالب «{cancelTarget.templateTitle}» اطمینان دارید؟ پس از لغو، لینک دعوت غیرفعال
                  خواهد شد.
                </p>
              </div>
            </div>

            <div className="hr-candidates__cancel-actions">
              <button
                type="button"
                onClick={() => setCancelTarget(null)}
                className="hr-candidates__cancel-dismiss"
              >
                انصراف
              </button>
              <button
                type="button"
                onClick={() => {
                  cancelAssignment(cancelTarget.id);
                  setCancelTarget(null);
                }}
                className="hr-candidates__cancel-confirm"
              >
                تأیید و لغو آزمون
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
