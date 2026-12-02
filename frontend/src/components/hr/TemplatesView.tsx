import React, { useMemo, useState } from 'react';
import { useApp } from '../../context/AppContext';
import type { ExamTemplate, TemplateQuestion } from '../../types';
import { toFa } from '../../utils/persian';
import '../../styles/hr/templates.css';

export const TemplatesView: React.FC = () => {
  const {
    templates,
    isTemplateLocked,
    createTemplate,
    updateTemplate,
    renameTemplate,
    deleteTemplate,
    showToast,
  } = useApp();

  const [searchQuery, setSearchQuery] = useState('');

  // Slide-over drawer for Viewing Content
  const [drawerTemplate, setDrawerTemplate] = useState<ExamTemplate | null>(null);

  // Rename Modal
  const [renameTarget, setRenameTarget] = useState<ExamTemplate | null>(null);
  const [renameInput, setRenameInput] = useState('');

  // Delete Modal
  const [deleteTarget, setDeleteTarget] = useState<ExamTemplate | null>(null);

  // Template Editor Modal (Create or Edit)
  const [editorMode, setEditorMode] = useState<'create' | 'edit' | null>(null);
  const [editingTemplateId, setEditingTemplateId] = useState<string | null>(null);
  const [draftTitle, setDraftTitle] = useState('');
  const [draftSubtitle, setDraftSubtitle] = useState('');
  const [draftDuration, setDraftDuration] = useState(25);
  const [draftIcon, setDraftIcon] = useState('web');
  const [draftQuestions, setDraftQuestions] = useState<TemplateQuestion[]>([]);

  // Nested Question Edit Modal
  const [questionModalIndex, setQuestionModalIndex] = useState<number | 'new' | null>(null);
  const [qTopic, setQTopic] = useState('');
  const [qPoints, setQPoints] = useState(25);
  const [qType, setQType] = useState<'single' | 'multi'>('single');
  const [qPrompt, setQPrompt] = useState('');
  const [qImageName, setQImageName] = useState<string | undefined>(undefined);
  const [qImageSize, setQImageSize] = useState<string | undefined>(undefined);
  const [qImageDataUrl, setQImageDataUrl] = useState<string | undefined>(undefined);
  const [qOptions, setQOptions] = useState<{ id: string; text: string; isCorrect: boolean }[]>([]);
  const [qExplanation, setQExplanation] = useState('');

  const filteredTemplates = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return templates;
    return templates.filter(
      (t) =>
        t.title.toLowerCase().includes(q) ||
        t.subtitle.toLowerCase().includes(q) ||
        t.code.toLowerCase().includes(q),
    );
  }, [templates, searchQuery]);

  const stats = useMemo(() => {
    const lockedCount = templates.filter((t) => isTemplateLocked(t.id)).length;
    return {
      total: templates.length,
      locked: lockedCount,
      editable: templates.length - lockedCount,
    };
  }, [templates, isTemplateLocked]);

  const openCreateTemplate = () => {
    setEditorMode('create');
    setEditingTemplateId(null);
    setDraftTitle('');
    setDraftSubtitle('ارزیابی تخصصی فنی');
    setDraftDuration(25);
    setDraftIcon('code');
    setDraftQuestions([
      {
        id: `q-${Date.now()}`,
        topic: 'مفاهیم پایه و معماری',
        points: 25,
        type: 'single',
        prompt: 'صورت سؤال نمونه را در این بخش بنویسید...',
        options: [
          { id: 'o1', text: 'گزینه اول (صحیح)', isCorrect: true },
          { id: 'o2', text: 'گزینه دوم', isCorrect: false },
        ],
        explanation: '',
      },
    ]);
  };

  const openEditTemplate = (tpl: ExamTemplate) => {
    if (isTemplateLocked(tpl.id)) {
      showToast('این قالب به دلیل آزمون در جریان موقتاً قفل شده است.', 'warning');
      return;
    }
    setEditorMode('edit');
    setEditingTemplateId(tpl.id);
    setDraftTitle(tpl.title);
    setDraftSubtitle(tpl.subtitle);
    setDraftDuration(tpl.durationMinutes);
    setDraftIcon(tpl.icon);
    setDraftQuestions(
      tpl.questions.map((q) => ({
        ...q,
        options: q.options.map((o) => ({ ...o })),
      })),
    );
  };

  const handleSaveTemplateEditor = () => {
    if (!draftTitle.trim()) {
      showToast('عنوان قالب آزمون الزامی است.', 'warning');
      return;
    }
    if (draftQuestions.length === 0) {
      showToast('قالب باید حداقل یک سؤال داشته باشد.', 'warning');
      return;
    }

    if (editorMode === 'create') {
      createTemplate({
        title: draftTitle.trim(),
        subtitle: draftSubtitle.trim() || 'قالب ارزیابی سفارشی',
        icon: draftIcon,
        durationMinutes: draftDuration,
        questionCount: draftQuestions.length,
        questions: draftQuestions,
        topicDistribution: [
          { label: 'مفاهیم تخصصی', percentage: 60, count: Math.max(1, Math.ceil(draftQuestions.length * 0.6)) },
          { label: 'حل مسئله', percentage: 40, count: Math.max(1, Math.floor(draftQuestions.length * 0.4)) },
        ],
      });
    } else if (editorMode === 'edit' && editingTemplateId) {
      updateTemplate(editingTemplateId, {
        title: draftTitle.trim(),
        subtitle: draftSubtitle.trim(),
        icon: draftIcon,
        durationMinutes: draftDuration,
        questions: draftQuestions,
        questionCount: draftQuestions.length,
      });
    }
    setEditorMode(null);
  };

  const openQuestionModal = (idx: number | 'new') => {
    setQuestionModalIndex(idx);
    if (idx === 'new') {
      setQTopic('ارزیابی مهارت تخصصی');
      setQPoints(25);
      setQType('single');
      setQPrompt('');
      setQImageName(undefined);
      setQImageSize(undefined);
      setQImageDataUrl(undefined);
      setQOptions([
        { id: `opt-${Date.now()}-1`, text: '', isCorrect: true },
        { id: `opt-${Date.now()}-2`, text: '', isCorrect: false },
      ]);
      setQExplanation('');
    } else {
      const q = draftQuestions[idx];
      setQTopic(q.topic);
      setQPoints(q.points);
      setQType(q.type);
      setQPrompt(q.prompt);
      setQImageName(q.imageName);
      setQImageSize(q.imageSize);
      setQImageDataUrl(q.imageDataUrl);
      setQOptions(q.options.map((o) => ({ ...o })));
      setQExplanation(q.explanation ?? '');
    }
  };

  const handleQuestionImageUpload = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setQImageName(file.name);
    setQImageSize(`${toFa(Math.max(1, Math.round(file.size / 1024)))} کیلوبایت`);
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === 'string') {
        setQImageDataUrl(reader.result);
      }
    };
    reader.readAsDataURL(file);
  };

  const handleSaveQuestionModal = () => {
    if (!qPrompt.trim()) {
      showToast('متن صورت سؤال نمی‌تواند خالی باشد.', 'warning');
      return;
    }
    if (qOptions.some((o) => !o.text.trim())) {
      showToast('متن همه گزینه‌ها را وارد نمایید.', 'warning');
      return;
    }
    if (!qOptions.some((o) => o.isCorrect)) {
      showToast('حداقل یک گزینه باید به‌عنوان پاسخ صحیح انتخاب شود.', 'warning');
      return;
    }

    const updatedQ: TemplateQuestion = {
      id:
        questionModalIndex === 'new'
          ? `q-${Date.now()}`
          : draftQuestions[questionModalIndex!].id,
      topic: qTopic.trim() || 'موضوع عمومی',
      points: Number(qPoints) || 20,
      type: qType,
      prompt: qPrompt.trim(),
      imageName: qImageName,
      imageSize: qImageSize,
      imageDataUrl: qImageDataUrl,
      options: qOptions,
      explanation: qExplanation.trim(),
    };

    if (questionModalIndex === 'new') {
      setDraftQuestions((prev) => [...prev, updatedQ]);
    } else if (questionModalIndex !== null) {
      setDraftQuestions((prev) =>
        prev.map((item, i) => (i === questionModalIndex ? updatedQ : item)),
      );
    }
    setQuestionModalIndex(null);
  };

  const moveDraftQuestion = (index: number, direction: -1 | 1) => {
    const nextIdx = index + direction;
    if (nextIdx < 0 || nextIdx >= draftQuestions.length) return;
    setDraftQuestions((prev) => {
      const copy = [...prev];
      const temp = copy[index];
      copy[index] = copy[nextIdx];
      copy[nextIdx] = temp;
      return copy;
    });
  };

  const totalDraftPoints = draftQuestions.reduce((sum, q) => sum + q.points, 0);

  return (
    <div className="hr-templates">
      {/* Header & Create Action */}
      <div className="hr-templates__header">
        <div>
          <h1 className="hr-templates__title">
            مدیریت قالب‌های آزمون
          </h1>
          <p className="hr-templates__description">
            طراحی بانک سؤال تخصصی، تنظیم زمان‌بندی استاندارد و کنترل قفل یکپارچگی آزمون‌های جاری
          </p>
        </div>

        <button
          type="button"
          onClick={openCreateTemplate}
          className="hr-templates__create-button"
        >
          <span className="material-symbols-outlined hr-templates__create-icon">add</span>
          <span>ایجاد قالب جدید</span>
        </button>
      </div>

      {/* Technical Stability Banner */}
      <div className="hr-templates__stability-banner">
        <span className="material-symbols-outlined hr-templates__stability-icon">
          shield_lock
        </span>
        <div>
          <p className="hr-templates__stability-title">
            مکانیزم محافظت از یکپارچگی آزمون‌های فعال
          </p>
          <p className="hr-templates__stability-copy">
            قالب‌هایی که در حال حاضر دارای آزمون فعال («در حال انجام») هستند به‌صورت خودکار قفل می‌شوند تا تغییر سؤال یا بارم‌بندی موجب اختلال در کارنامه داوطلبان نشود.
          </p>
        </div>
      </div>

      {/* 3 Summary Stat Cards */}
      <div className="hr-templates__stats">
        <div className="hr-templates__stat-card">
          <div>
            <p className="hr-templates__stat-label">کل قالب‌های موجود</p>
            <p className="hr-templates__stat-value hr-templates__stat-value--total">
              {toFa(stats.total)} قالب
            </p>
          </div>
          <div className="hr-templates__stat-icon-box hr-templates__stat-icon-box--total">
            <span className="material-symbols-outlined hr-templates__stat-icon">folder_copy</span>
          </div>
        </div>

        <div className="hr-templates__stat-card">
          <div>
            <p className="hr-templates__stat-label">آماده ویرایش</p>
            <p className="hr-templates__stat-value hr-templates__stat-value--editable">
              {toFa(stats.editable)} قالب
            </p>
          </div>
          <div className="hr-templates__stat-icon-box hr-templates__stat-icon-box--editable">
            <span className="material-symbols-outlined hr-templates__stat-icon">edit_note</span>
          </div>
        </div>

        <div className="hr-templates__stat-card">
          <div>
            <p className="hr-templates__stat-label">قفل‌شده (آزمون جاری)</p>
            <p className="hr-templates__stat-value hr-templates__stat-value--locked">
              {toFa(stats.locked)} قالب
            </p>
          </div>
          <div className="hr-templates__stat-icon-box hr-templates__stat-icon-box--locked">
            <span className="material-symbols-outlined hr-templates__stat-icon">lock</span>
          </div>
        </div>
      </div>

      {/* Templates Table Card */}
      <section className="hr-templates__table-card">
        <div className="hr-templates__toolbar">
          <div className="hr-templates__search-wrap">
            <span className="material-symbols-outlined hr-templates__search-icon">
              search
            </span>
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="جستجوی قالب بر اساس نام یا کد..."
              className="hr-templates__search-input"
            />
          </div>
          <span className="hr-templates__result-count">
            نمایش {toFa(filteredTemplates.length)} قالب آزمون
          </span>
        </div>

        <div className="hr-templates__table-scroll">
          <table className="hr-templates__table">
            <thead>
              <tr className="hr-templates__table-heading">
                <th className="hr-templates__table-cell hr-templates__table-cell--title">عنوان قالب و کد مرجع</th>
                <th className="hr-templates__table-cell hr-templates__table-cell--center">مدت زمان</th>
                <th className="hr-templates__table-cell hr-templates__table-cell--center">تعداد سؤال</th>
                <th className="hr-templates__table-cell hr-templates__table-cell--center">وضعیت ویرایش</th>
                <th className="hr-templates__table-cell hr-templates__table-cell--actions">عملیات</th>
              </tr>
            </thead>
            <tbody className="hr-templates__table-body">
              {filteredTemplates.map((tpl) => {
                const locked = isTemplateLocked(tpl.id);
                return (
                  <tr key={tpl.id} className="hr-templates__table-row">
                    <td className="hr-templates__table-cell hr-templates__table-cell--title">
                      <div className="hr-templates__identity">
                        <div className="hr-templates__template-icon-box">
                          <span className="material-symbols-outlined hr-templates__template-icon">{tpl.icon}</span>
                        </div>
                        <div>
                          <p className="hr-templates__template-title">{tpl.title}</p>
                          <div className="hr-templates__template-meta">
                            <span className="hr-templates__template-code">{tpl.code}</span>
                            <span>•</span>
                            <span>{tpl.subtitle}</span>
                          </div>
                        </div>
                      </div>
                    </td>
                    <td className="hr-templates__table-cell hr-templates__table-cell--center hr-templates__table-number">
                      {toFa(tpl.durationMinutes)} دقیقه
                    </td>
                    <td className="hr-templates__table-cell hr-templates__table-cell--center hr-templates__table-number">
                      {toFa(tpl.questionCount)} سؤال
                    </td>
                    <td className="hr-templates__table-cell hr-templates__table-cell--center">
                      {locked ? (
                        <span className="hr-templates__status hr-templates__status--locked">
                          <span className="material-symbols-outlined hr-templates__status-icon">lock</span>
                          غیرقابل ویرایش (آزمون فعال در جریان)
                        </span>
                      ) : (
                        <span className="hr-templates__status hr-templates__status--editable">
                          <span className="hr-templates__status-dot" />
                          آماده ویرایش
                        </span>
                      )}
                    </td>
                    <td className="hr-templates__table-cell hr-templates__table-cell--actions">
                      <div className="hr-templates__row-actions">
                        <button
                          type="button"
                          onClick={() => setDrawerTemplate(tpl)}
                          className="hr-templates__row-button hr-templates__row-button--view"
                        >
                          <span className="material-symbols-outlined hr-templates__row-button-icon">visibility</span>
                          <span>مشاهده محتوا</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => openEditTemplate(tpl)}
                          disabled={locked}
                          className="hr-templates__row-button hr-templates__row-button--edit"
                          title={locked ? 'قالب دارای آزمون فعال غیرقابل ویرایش است' : 'ویرایش سؤالات'}
                        >
                          <span className="material-symbols-outlined hr-templates__row-button-icon">edit</span>
                          <span>ویرایش</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            if (locked) return;
                            setRenameTarget(tpl);
                            setRenameInput(tpl.title);
                          }}
                          disabled={locked}
                          className="hr-templates__row-icon-button hr-templates__row-icon-button--rename"
                          title="تغییر نام قالب"
                        >
                          <span className="material-symbols-outlined hr-templates__row-icon">
                            drive_file_rename_outline
                          </span>
                        </button>
                        <button
                          type="button"
                          onClick={() => !locked && setDeleteTarget(tpl)}
                          disabled={locked}
                          className="hr-templates__row-icon-button hr-templates__row-icon-button--delete"
                          title="حذف قالب"
                        >
                          <span className="material-symbols-outlined hr-templates__row-icon">delete</span>
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>

      {/* Content View Slide-Over Drawer */}
      {drawerTemplate && (
        <div
          className="hr-templates__overlay hr-templates__overlay--drawer"
          onClick={() => setDrawerTemplate(null)}
        >
          <div
            className="hr-templates__drawer"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="hr-templates__modal-header">
              <div className="hr-templates__modal-heading">
                <div className="hr-templates__modal-icon-box">
                  <span className="material-symbols-outlined hr-templates__modal-icon">
                    {drawerTemplate.icon}
                  </span>
                </div>
                <div>
                  <h3 className="hr-templates__modal-title">{drawerTemplate.title}</h3>
                  <p className="hr-templates__modal-subtitle">
                    {drawerTemplate.code} • {toFa(drawerTemplate.durationMinutes)} دقیقه •{' '}
                    {toFa(drawerTemplate.questionCount)} سؤال
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setDrawerTemplate(null)}
                className="hr-templates__close-button"
              >
                <span className="material-symbols-outlined hr-templates__close-icon">close</span>
              </button>
            </div>

            <div className="hr-templates__drawer-body">
              {/* Topic Distribution */}
              <div className="hr-templates__distribution-card">
                <h4 className="hr-templates__section-title">
                  توزیع سرفصل‌های ارزیابی
                </h4>
                <div className="hr-templates__distribution-list">
                  {drawerTemplate.topicDistribution.map((item) => (
                    <div key={item.label}>
                      <div className="hr-templates__distribution-heading">
                        <span className="hr-templates__distribution-label">{item.label}</span>
                        <span className="hr-templates__distribution-value">
                          {toFa(item.percentage)}٪ ({toFa(item.count)} سؤال)
                        </span>
                      </div>
                      <div className="hr-templates__distribution-track">
                        <div
                          className={`hr-templates__distribution-fill hr-templates__distribution-fill--${item.percentage}`}
                          aria-valuenow={item.percentage}
                          aria-valuemin={0}
                          aria-valuemax={100}
                          role="progressbar"
                        />
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              {/* Questions List */}
              <div className="hr-templates__preview-list">
                <h4 className="hr-templates__section-title">
                  پیش‌نمایش سؤالات ثبت‌شده ({toFa(drawerTemplate.questions.length)})
                </h4>
                {drawerTemplate.questions.map((q, idx) => (
                  <div
                    key={q.id}
                    className="hr-templates__preview-question"
                  >
                    <div className="hr-templates__preview-question-heading">
                      <span className="hr-templates__preview-topic">
                        سؤال {toFa(idx + 1)} • {q.topic}
                      </span>
                      <span className="hr-templates__preview-points">
                        {toFa(q.points)} امتیاز
                      </span>
                    </div>
                    <p className="hr-templates__preview-prompt">
                      {q.prompt}
                    </p>
                    <div className="hr-templates__preview-options">
                      {q.options.map((opt) => (
                        <div
                          key={opt.id}
                          className={`hr-templates__preview-option ${
                            opt.isCorrect
                              ? 'hr-templates__preview-option--correct'
                              : 'hr-templates__preview-option--default'
                          }`}
                        >
                          <span>{opt.text}</span>
                          {opt.isCorrect && (
                            <span className="material-symbols-outlined hr-templates__preview-correct-icon">
                              check_circle
                            </span>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Rename Modal */}
      {renameTarget && (
        <div
          className="hr-templates__overlay hr-templates__overlay--dialog"
          onClick={() => setRenameTarget(null)}
        >
          <div
            className="hr-templates__dialog hr-templates__dialog--compact"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="hr-templates__dialog-title">تغییر نام قالب آزمون</h3>
            <input
              type="text"
              value={renameInput}
              onChange={(e) => setRenameInput(e.target.value)}
              className="hr-templates__field hr-templates__field--rename"
            />
            <div className="hr-templates__dialog-actions">
              <button
                type="button"
                onClick={() => setRenameTarget(null)}
                className="hr-templates__button hr-templates__button--secondary"
              >
                انصراف
              </button>
              <button
                type="button"
                onClick={() => {
                  if (!renameInput.trim()) return;
                  renameTemplate(renameTarget.id, renameInput);
                  setRenameTarget(null);
                }}
                className="hr-templates__button hr-templates__button--primary"
              >
                ذخیره نام جدید
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Delete Modal */}
      {deleteTarget && (
        <div
          className="hr-templates__overlay hr-templates__overlay--dialog"
          onClick={() => setDeleteTarget(null)}
        >
          <div
            className="hr-templates__dialog hr-templates__dialog--compact"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="hr-templates__delete-heading">
              <div className="hr-templates__delete-icon-box">
                <span className="material-symbols-outlined hr-templates__delete-icon">delete_forever</span>
              </div>
              <div>
                <h3 className="hr-templates__dialog-title">حذف دائمی قالب آزمون</h3>
                <p className="hr-templates__dialog-copy">
                  آیا از حذف قالب <strong className="hr-templates__emphasis">{deleteTarget.title}</strong>{' '}
                  اطمینان دارید؟ این عملیات غیرقابل بازگشت است.
                </p>
              </div>
            </div>
            <div className="hr-templates__dialog-actions">
              <button
                type="button"
                onClick={() => setDeleteTarget(null)}
                className="hr-templates__button hr-templates__button--secondary"
              >
                انصراف
              </button>
              <button
                type="button"
                onClick={() => {
                  deleteTemplate(deleteTarget.id);
                  setDeleteTarget(null);
                }}
                className="hr-templates__button hr-templates__button--danger"
              >
                تأیید و حذف دائم
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Full Template Editor Modal (Create / Edit) */}
      {editorMode && (
        <div className="hr-templates__overlay hr-templates__overlay--editor">
          <div className="hr-templates__editor-modal">
            {/* Modal Header */}
            <div className="hr-templates__modal-header">
              <div className="hr-templates__modal-heading">
                <div className="hr-templates__modal-icon-box">
                  <span className="material-symbols-outlined hr-templates__modal-icon hr-templates__modal-icon--large">
                    {editorMode === 'create' ? 'post_add' : 'edit_document'}
                  </span>
                </div>
                <div>
                  <h3 className="hr-templates__modal-title hr-templates__modal-title--large">
                    {editorMode === 'create' ? 'ایجاد قالب آزمون جدید' : 'ویرایش قالب آزمون'}
                  </h3>
                  <p className="hr-templates__modal-subtitle">
                    تنظیم مشخصات قالب، مدت زمان استاندارد و مدیریت لیست سؤالات
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setEditorMode(null)}
                className="hr-templates__close-button hr-templates__close-button--large"
              >
                <span className="material-symbols-outlined hr-templates__close-icon">close</span>
              </button>
            </div>

            {/* Modal Body */}
            <div className="hr-templates__editor-body">
              <div className="hr-templates__form-grid hr-templates__form-grid--three">
                <div className="hr-templates__form-field hr-templates__form-field--wide">
                  <label className="hr-templates__field-label">
                    عنوان قالب آزمون *
                  </label>
                  <input
                    type="text"
                    value={draftTitle}
                    onChange={(e) => setDraftTitle(e.target.value)}
                    placeholder="مثال: توسعه‌دهنده فرانت‌اند (React & Next.js)"
                    className="hr-templates__field hr-templates__field--large"
                  />
                </div>
                <div>
                  <label className="hr-templates__field-label">
                    مدت زمان استاندارد (دقیقه)
                  </label>
                  <select
                    value={draftDuration}
                    onChange={(e) => setDraftDuration(Number(e.target.value))}
                    className="hr-templates__field hr-templates__field--large"
                  >
                    <option value={20}>۲۰ دقیقه (سریع)</option>
                    <option value={25}>۲۵ دقیقه (استاندارد)</option>
                    <option value={45}>۴۵ دقیقه</option>
                    <option value={60}>۶۰ دقیقه</option>
                  </select>
                </div>
              </div>

              <div className="hr-templates__form-grid hr-templates__form-grid--two">
                <div>
                  <label className="hr-templates__field-label">
                    توضیح کوتاه / زیرعنوان
                  </label>
                  <input
                    type="text"
                    value={draftSubtitle}
                    onChange={(e) => setDraftSubtitle(e.target.value)}
                    className="hr-templates__field"
                  />
                </div>
                <div>
                  <label className="hr-templates__field-label">
                    آیکون دسته‌بندی
                  </label>
                  <select
                    value={draftIcon}
                    onChange={(e) => setDraftIcon(e.target.value)}
                    className="hr-templates__field"
                  >
                    <option value="code">توسعه نرم‌افزار (Code)</option>
                    <option value="web">وب و فرانت‌اند (Web)</option>
                    <option value="database">داده و SQL (Database)</option>
                    <option value="design_services">طراحی محصول (Design)</option>
                    <option value="fact_check">تضمین کیفیت (QA)</option>
                  </select>
                </div>
              </div>

              {/* Scoring Rules Banner */}
              <div className="hr-templates__scoring-banner">
                <div className="hr-templates__scoring-copy">
                  <span className="material-symbols-outlined hr-templates__scoring-icon">
                    calculate
                  </span>
                  <span>
                    مجموع امتیاز سؤالات به‌طور خودکار در محاسبه نمره نهایی از ۱۰۰ نرمال‌سازی می‌شود.
                  </span>
                </div>
                <span className="hr-templates__scoring-total">
                  تعداد سؤالات: {toFa(draftQuestions.length)} | مجموع بارم فعلی:{' '}
                  {toFa(totalDraftPoints)} امتیاز
                </span>
              </div>

              {/* Questions Summary List */}
              <div className="hr-templates__draft-list">
                <div className="hr-templates__draft-list-heading">
                  <h4 className="hr-templates__draft-list-title">لیست سؤالات قالب</h4>
                  <button
                    type="button"
                    onClick={() => openQuestionModal('new')}
                    className="hr-templates__button hr-templates__button--add"
                  >
                    <span className="material-symbols-outlined hr-templates__button-icon">add</span>
                    <span>افزودن سؤال جدید</span>
                  </button>
                </div>

                {draftQuestions.map((q, idx) => (
                  <div
                    key={q.id}
                    className="hr-templates__draft-question"
                  >
                    <div className="hr-templates__draft-question-copy">
                      <div className="hr-templates__draft-question-tags">
                        <span className="hr-templates__question-tag hr-templates__question-tag--number">
                          سؤال {toFa(idx + 1)}
                        </span>
                        <span className="hr-templates__question-tag hr-templates__question-tag--topic">
                          {q.topic}
                        </span>
                        <span className="hr-templates__question-tag hr-templates__question-tag--points">
                          {toFa(q.points)} امتیاز
                        </span>
                        {q.imageName && (
                          <span className="hr-templates__image-indicator">
                            <span className="material-symbols-outlined hr-templates__image-indicator-icon">image</span>
                            تصویر ضمیمه
                          </span>
                        )}
                      </div>
                      <p className="hr-templates__draft-prompt">
                        {q.prompt}
                      </p>
                    </div>

                    <div className="hr-templates__draft-actions">
                      <button
                        type="button"
                        onClick={() => moveDraftQuestion(idx, -1)}
                        disabled={idx === 0}
                        className="hr-templates__icon-button"
                        title="انتقال به بالا"
                      >
                        <span className="material-symbols-outlined hr-templates__icon-button-icon">arrow_upward</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => moveDraftQuestion(idx, 1)}
                        disabled={idx === draftQuestions.length - 1}
                        className="hr-templates__icon-button"
                        title="انتقال به پایین"
                      >
                        <span className="material-symbols-outlined hr-templates__icon-button-icon">arrow_downward</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => openQuestionModal(idx)}
                        className="hr-templates__button hr-templates__button--edit-question"
                      >
                        <span className="material-symbols-outlined hr-templates__button-icon">edit</span>
                        <span>ویرایش</span>
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          setDraftQuestions((prev) => prev.filter((_, i) => i !== idx))
                        }
                        className="hr-templates__icon-button hr-templates__icon-button--delete"
                        title="حذف سؤال"
                      >
                        <span className="material-symbols-outlined hr-templates__icon-button-icon">delete</span>
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </div>

            {/* Modal Footer */}
            <div className="hr-templates__modal-footer">
              <button
                type="button"
                onClick={() => setEditorMode(null)}
                className="hr-templates__button hr-templates__button--secondary"
              >
                انصراف
              </button>
              <button
                type="button"
                onClick={handleSaveTemplateEditor}
                className="hr-templates__button hr-templates__button--primary hr-templates__button--save"
              >
                <span className="material-symbols-outlined hr-templates__button-icon">save</span>
                <span>ذخیره قالب آزمون</span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Nested Question Edit Modal */}
      {questionModalIndex !== null && (
        <div className="hr-templates__overlay hr-templates__overlay--question">
          <div className="hr-templates__question-modal">
            <div className="hr-templates__modal-header hr-templates__modal-header--question">
              <h3 className="hr-templates__modal-title hr-templates__modal-title--question">
                {questionModalIndex === 'new' ? 'افزودن سؤال جدید' : 'ویرایش جزئیات سؤال'}
              </h3>
              <button
                type="button"
                onClick={() => setQuestionModalIndex(null)}
                className="hr-templates__close-button"
              >
                <span className="material-symbols-outlined hr-templates__close-icon">close</span>
              </button>
            </div>

            <div className="hr-templates__question-body">
              <div className="hr-templates__form-grid hr-templates__form-grid--question">
                <div className="hr-templates__form-field hr-templates__form-field--wide">
                  <label className="hr-templates__field-label hr-templates__field-label--compact">
                    موضوع / سرفصل سؤال
                  </label>
                  <input
                    type="text"
                    value={qTopic}
                    onChange={(e) => setQTopic(e.target.value)}
                    className="hr-templates__field"
                  />
                </div>
                <div className="hr-templates__question-type-fields">
                  <div>
                    <label className="hr-templates__field-label hr-templates__field-label--compact">
                      امتیاز
                    </label>
                    <input
                      type="number"
                      min={1}
                      max={100}
                      value={qPoints}
                      onChange={(e) => setQPoints(Number(e.target.value))}
                      className="hr-templates__field hr-templates__field--number"
                    />
                  </div>
                  <div>
                    <label className="hr-templates__field-label hr-templates__field-label--compact">
                      نوع پاسخ
                    </label>
                    <select
                      value={qType}
                      onChange={(e) => setQType(e.target.value as 'single' | 'multi')}
                      className="hr-templates__field hr-templates__field--select-compact"
                    >
                      <option value="single">تک‌گزینه‌ای</option>
                      <option value="multi">چندگزینه‌ای</option>
                    </select>
                  </div>
                </div>
              </div>

              <div>
                <label className="hr-templates__field-label hr-templates__field-label--compact">
                  متن صورت سؤال *
                </label>
                <textarea
                  rows={3}
                  value={qPrompt}
                  onChange={(e) => setQPrompt(e.target.value)}
                  placeholder="متن کامل سؤال را بنویسید..."
                  className="hr-templates__field hr-templates__field--textarea"
                />
              </div>

              {/* Image Upload / Diagram Preview */}
              <div className="hr-templates__image-card">
                <div className="hr-templates__image-toolbar">
                  <span className="hr-templates__image-title">
                    <span className="material-symbols-outlined hr-templates__image-title-icon">
                      image
                    </span>
                    تصویر یا دیاگرام کمکی سؤال (اختیاری)
                  </span>
                  <div className="hr-templates__image-actions">
                    <label className="hr-templates__upload-button">
                      <span className="material-symbols-outlined hr-templates__button-icon">upload_file</span>
                      <span>انتخاب تصویر</span>
                      <input
                        type="file"
                        accept="image/*"
                        onChange={handleQuestionImageUpload}
                        className="hr-templates__visually-hidden"
                      />
                    </label>
                    {qImageName && (
                      <button
                        type="button"
                        onClick={() => {
                          setQImageName(undefined);
                          setQImageSize(undefined);
                          setQImageDataUrl(undefined);
                        }}
                        className="hr-templates__remove-image-button"
                      >
                        حذف تصویر
                      </button>
                    )}
                  </div>
                </div>

                {qImageName && (
                  <div className="hr-templates__image-preview">
                    {qImageDataUrl ? (
                      <img
                        src={qImageDataUrl}
                        alt={qImageName}
                        className="hr-templates__image"
                      />
                    ) : (
                      <svg className="hr-templates__image-placeholder" viewBox="0 0 460 120" fill="none">
                        <rect width="460" height="120" rx="10" fill="#F7F7F9" />
                        <rect
                          x="24"
                          y="34"
                          width="115"
                          height="52"
                          rx="8"
                          fill="#FFFFFF"
                          stroke="#383541"
                          strokeWidth="1.5"
                        />
                        <text x="81" y="64" textAnchor="middle" fill="#28252E" fontSize="11" fontWeight="bold">
                          Server Component
                        </text>
                        <path
                          d="M145 60H195"
                          stroke="#EC1220"
                          strokeWidth="2"
                          strokeDasharray="4 3"
                        />
                        <rect
                          x="200"
                          y="34"
                          width="115"
                          height="52"
                          rx="8"
                          fill="#FFF5F5"
                          stroke="#EC1220"
                          strokeWidth="1.5"
                        />
                        <text x="257" y="64" textAnchor="middle" fill="#EC1220" fontSize="11" fontWeight="bold">
                          RSC Stream Payload
                        </text>
                        <path d="M320 60H365" stroke="#18A566" strokeWidth="2" />
                        <rect
                          x="370"
                          y="34"
                          width="70"
                          height="52"
                          rx="8"
                          fill="#E8FBF0"
                          stroke="#18A566"
                          strokeWidth="1.5"
                        />
                        <text x="405" y="64" textAnchor="middle" fill="#18A566" fontSize="11" fontWeight="bold">
                          Client DOM
                        </text>
                      </svg>
                    )}
                    <p className="hr-templates__image-caption">
                      {qImageName} {qImageSize ? `(${qImageSize})` : ''}
                    </p>
                  </div>
                )}
              </div>

              {/* Answer Options */}
              <div className="hr-templates__answer-options">
                <div className="hr-templates__answer-options-heading">
                  <label className="hr-templates__answer-options-label">
                    گزینه‌های پاسخ (گزینه صحیح را انتخاب کنید)
                  </label>
                  {qOptions.length < 6 && (
                    <button
                      type="button"
                      onClick={() =>
                        setQOptions((prev) => [
                          ...prev,
                          { id: `opt-${Date.now()}`, text: '', isCorrect: false },
                        ])
                      }
                      className="hr-templates__add-option-button"
                    >
                      <span className="material-symbols-outlined hr-templates__button-icon">add</span>
                      افزودن گزینه
                    </button>
                  )}
                </div>

                {qOptions.map((opt, idx) => (
                  <div
                    key={opt.id}
                    className={`hr-templates__answer-option ${
                      opt.isCorrect
                        ? 'hr-templates__answer-option--correct'
                        : 'hr-templates__answer-option--default'
                    }`}
                  >
                    <input
                      type={qType === 'single' ? 'radio' : 'checkbox'}
                      name="correct-answer-option"
                      checked={opt.isCorrect}
                      onChange={() => {
                        if (qType === 'single') {
                          setQOptions((prev) =>
                            prev.map((o, i) => ({ ...o, isCorrect: i === idx })),
                          );
                        } else {
                          setQOptions((prev) =>
                            prev.map((o, i) =>
                              i === idx ? { ...o, isCorrect: !o.isCorrect } : o,
                            ),
                          );
                        }
                      }}
                      className="hr-templates__answer-selector"
                    />
                    <input
                      type="text"
                      value={opt.text}
                      onChange={(e) =>
                        setQOptions((prev) =>
                          prev.map((o, i) => (i === idx ? { ...o, text: e.target.value } : o)),
                        )
                      }
                      placeholder={`متن گزینه ${toFa(idx + 1)}...`}
                      className="hr-templates__answer-input"
                    />
                    {opt.isCorrect && (
                      <span className="hr-templates__correct-answer-badge">
                        پاسخ صحیح
                      </span>
                    )}
                    {qOptions.length > 2 && (
                      <button
                        type="button"
                        onClick={() =>
                          setQOptions((prev) => prev.filter((_, i) => i !== idx))
                        }
                        className="hr-templates__remove-option-button"
                      >
                        <span className="material-symbols-outlined hr-templates__icon-button-icon">close</span>
                      </button>
                    )}
                  </div>
                ))}
              </div>

              <div>
                <label className="hr-templates__field-label hr-templates__field-label--compact">
                  توضیح کلید پاسخ (اختیاری)
                </label>
                <textarea
                  rows={2}
                  value={qExplanation}
                  onChange={(e) => setQExplanation(e.target.value)}
                  placeholder="توضیح تحلیلی علت درستی پاسخ صحیح..."
                  className="hr-templates__field hr-templates__field--textarea hr-templates__field--explanation"
                />
              </div>
            </div>

            <div className="hr-templates__modal-footer hr-templates__modal-footer--question">
              <button
                type="button"
                onClick={() => setQuestionModalIndex(null)}
                className="hr-templates__button hr-templates__button--secondary"
              >
                انصراف
              </button>
              <button
                type="button"
                onClick={handleSaveQuestionModal}
                className="hr-templates__button hr-templates__button--primary"
              >
                ثبت تغییرات سؤال
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
