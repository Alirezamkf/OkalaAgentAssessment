import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useApp } from "../../context/AppContext";
import { QuestionAssistantPanel } from "./QuestionAssistantPanel";
import type { ExamTemplate, TemplateQuestion } from "../../types";
import { toFa } from "../../utils/persian";
import { AuthenticatedQuestionImage } from "../common/AuthenticatedQuestionImage";
import {
  ExamTemplateApiError,
  MAX_OPTIONS,
  MIN_OPTIONS,
  OPTION_TEXT_MAX_LENGTH,
  QUESTION_TEXT_MAX_LENGTH,
  TEMPLATE_NAME_MAX_LENGTH,
  TEMPLATE_PAGE_SIZE,
  createExamTemplate,
  createTemplateQuestion,
  deleteExamTemplate,
  deleteTemplateQuestion,
  fetchQuestionImage,
  listExamTemplates,
  listTemplateQuestions,
  updateExamTemplate,
  updateTemplateQuestion,
  uploadQuestionImage,
  validateQuestionImageFile,
} from "../../services/examTemplates";
import "../../styles/hr/templates.css";

/** One editable option row in the question modal. */
interface OptionDraft {
  /** Stable React key. Never sent to the Backend. */
  key: string;
  option_text: string;
  is_correct: boolean;
}

let optionKeySeed = 0;
const nextOptionKey = () => `opt-${(optionKeySeed += 1)}`;

const emptyOption = (isCorrect: boolean): OptionDraft => ({
  key: nextOptionKey(),
  option_text: "",
  is_correct: isCorrect,
});

/** Two blank options, the Backend minimum, with the first one marked correct. */
const blankOptions = (): OptionDraft[] => [
  emptyOption(true),
  emptyOption(false),
];

const questionImageLoader = (reference: string, signal: AbortSignal) =>
  fetchQuestionImage(reference, signal);

/**
 * HR exam-template management, backed entirely by the real API.
 *
 * Templates and their questions live on the Backend. Nothing here is persisted
 * locally: the list, the counts, the question order, and the image references
 * all come from the API, and every mutation is a request whose failure is shown
 * to the user rather than swallowed.
 *
 * Per Issue #338 a template is a reusable question source, not a snapshot: an
 * in-flight candidate attempt never locks it, because editing a template cannot
 * change a Candidate Snapshot that was already copied at invitation time. The
 * only real restriction is the Backend's `409` when an Exam still references
 * the template being deleted.
 */
export const TemplatesView: React.FC = () => {
  const { showToast } = useApp();

  // ---- Template list -------------------------------------------------------
  const [templates, setTemplates] = useState<ExamTemplate[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [isLoading, setIsLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");

  // ---- Content drawer ------------------------------------------------------
  const [drawerTemplate, setDrawerTemplate] = useState<ExamTemplate | null>(
    null,
  );
  const [drawerQuestions, setDrawerQuestions] = useState<TemplateQuestion[]>(
    [],
  );
  const [isLoadingDrawer, setIsLoadingDrawer] = useState(false);
  const [drawerError, setDrawerError] = useState<string | null>(null);

  // ---- Rename dialog -------------------------------------------------------
  const [renameTarget, setRenameTarget] = useState<ExamTemplate | null>(null);
  const [renameInput, setRenameInput] = useState("");
  const [isRenaming, setIsRenaming] = useState(false);
  const [renameError, setRenameError] = useState<string | null>(null);

  // ---- Delete dialog -------------------------------------------------------
  const [deleteTarget, setDeleteTarget] = useState<ExamTemplate | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);

  // ---- Template editor -----------------------------------------------------
  const [editorMode, setEditorMode] = useState<"create" | "edit" | null>(null);
  const [editingTemplate, setEditingTemplate] = useState<ExamTemplate | null>(
    null,
  );
  const [draftName, setDraftName] = useState("");
  const [draftDescription, setDraftDescription] = useState("");
  const [isSavingTemplate, setIsSavingTemplate] = useState(false);
  const [templateSaveError, setTemplateSaveError] = useState<string | null>(
    null,
  );
  const [editorQuestions, setEditorQuestions] = useState<TemplateQuestion[]>(
    [],
  );
  const [isLoadingQuestions, setIsLoadingQuestions] = useState(false);
  const [questionsError, setQuestionsError] = useState<string | null>(null);
  const [busyQuestionId, setBusyQuestionId] = useState<number | null>(null);

  // ---- Question modal ------------------------------------------------------
  const [questionModal, setQuestionModal] = useState<
    { mode: "create" } | { mode: "edit"; question: TemplateQuestion } | null
  >(null);
  const [qText, setQText] = useState("");
  const [qScore, setQScore] = useState("1");
  const [qOptions, setQOptions] = useState<OptionDraft[]>(blankOptions);
  const [qImageReference, setQImageReference] = useState<string | null>(null);
  const [qImageName, setQImageName] = useState<string | null>(null);
  const [isUploadingImage, setIsUploadingImage] = useState(false);
  const [isSavingQuestion, setIsSavingQuestion] = useState(false);
  const [questionError, setQuestionError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const loadTemplates = useCallback(
    async (targetPage: number, signal?: AbortSignal) => {
      setIsLoading(true);
      setListError(null);
      try {
        const result = await listExamTemplates(
          { page: targetPage, page_size: TEMPLATE_PAGE_SIZE },
          signal,
        );
        setTemplates(result.items);
        setTotal(result.total);
        setPage(result.page);
      } catch (error) {
        if (signal?.aborted) return;
        setListError(
          error instanceof Error
            ? error.message
            : "دریافت فهرست قالب‌ها ناموفق بود.",
        );
      } finally {
        if (!signal?.aborted) setIsLoading(false);
      }
    },
    [],
  );

  useEffect(() => {
    const controller = new AbortController();
    // Deferred like the other HR data views: the fetch starts after the effect
    // body returns, so the loading state is not set during render commit.
    const timeout = window.setTimeout(
      () => void loadTemplates(page, controller.signal),
      0,
    );
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [loadTemplates, page]);

  const filteredTemplates = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    if (!query) return templates;
    return templates.filter(
      (template) =>
        template.name.toLowerCase().includes(query) ||
        (template.description ?? "").toLowerCase().includes(query),
    );
  }, [templates, searchQuery]);

  const stats = useMemo(
    () => ({
      total,
      pageQuestions: templates.reduce(
        (sum, template) => sum + template.question_count,
        0,
      ),
      onPage: templates.length,
    }),
    [templates, total],
  );

  const totalPages = Math.max(1, Math.ceil(total / TEMPLATE_PAGE_SIZE));

  // ---- Drawer --------------------------------------------------------------

  const openDrawer = async (template: ExamTemplate) => {
    setDrawerTemplate(template);
    setDrawerQuestions([]);
    setDrawerError(null);
    setIsLoadingDrawer(true);
    try {
      setDrawerQuestions(await listTemplateQuestions(template.id));
    } catch (error) {
      setDrawerError(
        error instanceof Error
          ? error.message
          : "دریافت سؤالات قالب ناموفق بود.",
      );
    } finally {
      setIsLoadingDrawer(false);
    }
  };

  // ---- Template create / edit ---------------------------------------------

  const openCreateTemplate = () => {
    setEditorMode("create");
    setEditingTemplate(null);
    setDraftName("");
    setDraftDescription("");
    setEditorQuestions([]);
    setTemplateSaveError(null);
    setQuestionsError(null);
  };

  const openEditTemplate = async (template: ExamTemplate) => {
    setEditorMode("edit");
    setEditingTemplate(template);
    setDraftName(template.name);
    setDraftDescription(template.description ?? "");
    setEditorQuestions([]);
    setTemplateSaveError(null);
    setQuestionsError(null);
    setIsLoadingQuestions(true);
    try {
      setEditorQuestions(await listTemplateQuestions(template.id));
    } catch (error) {
      setQuestionsError(
        error instanceof Error
          ? error.message
          : "دریافت سؤالات قالب ناموفق بود.",
      );
    } finally {
      setIsLoadingQuestions(false);
    }
  };

  const refreshEditorQuestions = async (templateId: number) => {
    try {
      setEditorQuestions(await listTemplateQuestions(templateId));
      setQuestionsError(null);
    } catch (error) {
      setQuestionsError(
        error instanceof Error
          ? error.message
          : "دریافت سؤالات قالب ناموفق بود.",
      );
    }
  };

  const handleSaveTemplate = async () => {
    const name = draftName.trim();
    if (!name) {
      setTemplateSaveError("عنوان قالب آزمون الزامی است.");
      return;
    }
    if (name.length > TEMPLATE_NAME_MAX_LENGTH) {
      setTemplateSaveError(
        `عنوان قالب نباید بیشتر از ${toFa(TEMPLATE_NAME_MAX_LENGTH)} نویسه باشد.`,
      );
      return;
    }

    setIsSavingTemplate(true);
    setTemplateSaveError(null);
    const description = draftDescription.trim();
    try {
      if (editorMode === "create") {
        const created = await createExamTemplate({
          name,
          description: description || null,
        });
        showToast(
          `قالب «${created.name}» ایجاد شد. اکنون سؤالات را اضافه کنید.`,
          "success",
        );
        // Stay in the editor on the new template so questions can be added next.
        setEditorMode("edit");
        setEditingTemplate(created);
        setEditorQuestions([]);
        setPage(1);
        await loadTemplates(1);
      } else if (editingTemplate) {
        const updated = await updateExamTemplate(editingTemplate.id, {
          name,
          // An explicit null clears the column; an empty string would be stored
          // as a blank description instead.
          description: description || null,
        });
        setEditingTemplate(updated);
        showToast("تغییرات قالب آزمون ذخیره شد.", "success");
        await loadTemplates(page);
      }
    } catch (error) {
      setTemplateSaveError(
        error instanceof Error ? error.message : "ذخیره قالب آزمون ناموفق بود.",
      );
    } finally {
      setIsSavingTemplate(false);
    }
  };

  // ---- Rename --------------------------------------------------------------

  const handleRename = async () => {
    if (!renameTarget) return;
    const name = renameInput.trim();
    if (!name) {
      setRenameError("عنوان جدید نمی‌تواند خالی باشد.");
      return;
    }
    setIsRenaming(true);
    setRenameError(null);
    try {
      const updated = await updateExamTemplate(renameTarget.id, { name });
      setTemplates((prev) =>
        prev.map((template) =>
          template.id === updated.id ? updated : template,
        ),
      );
      setRenameTarget(null);
      showToast(`نام قالب به «${updated.name}» تغییر یافت.`, "success");
    } catch (error) {
      setRenameError(
        error instanceof Error ? error.message : "تغییر نام ناموفق بود.",
      );
    } finally {
      setIsRenaming(false);
    }
  };

  // ---- Delete --------------------------------------------------------------

  const handleDelete = async () => {
    if (!deleteTarget) return;
    setIsDeleting(true);
    setDeleteError(null);
    try {
      await deleteExamTemplate(deleteTarget.id);
      setDeleteTarget(null);
      showToast("قالب آزمون حذف شد.", "success");
      // Deleting the last row of a page would leave it empty, so step back.
      const nextPage = templates.length === 1 && page > 1 ? page - 1 : page;
      await loadTemplates(nextPage);
    } catch (error) {
      // 409 means an Exam still references this template. The Backend refuses
      // rather than cascading, so the message has to explain what to do.
      setDeleteError(
        error instanceof ExamTemplateApiError && error.status === 409
          ? "این قالب در یک آزمون استفاده شده است. ابتدا آزمون‌های مرتبط را حذف یا به قالب دیگری منتقل کنید."
          : error instanceof Error
            ? error.message
            : "حذف قالب ناموفق بود.",
      );
    } finally {
      setIsDeleting(false);
    }
  };

  // ---- Question modal ------------------------------------------------------

  const openCreateQuestion = () => {
    setQuestionModal({ mode: "create" });
    setQText("");
    setQScore("1");
    setQOptions(blankOptions());
    setQImageReference(null);
    setQImageName(null);
    setQuestionError(null);
  };

  const openEditQuestion = (question: TemplateQuestion) => {
    setQuestionModal({ mode: "edit", question });
    setQText(question.question_text);
    setQScore(String(question.score));
    // Options are ordered by position as the Backend returns them.
    setQOptions(
      question.options
        .slice()
        .sort((a, b) => a.position - b.position)
        .map((option) => ({
          key: nextOptionKey(),
          option_text: option.option_text,
          is_correct: option.is_correct,
        })),
    );
    setQImageReference(question.image_reference);
    setQImageName(null);
    setQuestionError(null);
  };

  const closeQuestionModal = () => {
    if (isSavingQuestion || isUploadingImage) return;
    setQuestionModal(null);
  };

  const handleImageSelected = async (
    event: React.ChangeEvent<HTMLInputElement>,
  ) => {
    const file = event.target.files?.[0];
    // Reset immediately so re-picking the same file fires change again.
    event.target.value = "";
    if (!file) return;

    const preflight = validateQuestionImageFile(file);
    if (preflight) {
      setQuestionError(preflight);
      return;
    }

    setIsUploadingImage(true);
    setQuestionError(null);
    try {
      const uploaded = await uploadQuestionImage(file);
      // Only the opaque reference is kept. The bytes are never inlined, and the
      // preview is re-read through the authenticated image route.
      setQImageReference(uploaded.image_reference);
      setQImageName(file.name);
    } catch (error) {
      setQuestionError(
        error instanceof Error ? error.message : "بارگذاری تصویر ناموفق بود.",
      );
    } finally {
      setIsUploadingImage(false);
    }
  };

  const handleSaveQuestion = async () => {
    if (!editingTemplate) return;

    const text = qText.trim();
    if (!text) {
      setQuestionError("متن صورت سؤال نمی‌تواند خالی باشد.");
      return;
    }
    if (text.length > QUESTION_TEXT_MAX_LENGTH) {
      setQuestionError(
        `متن سؤال نباید بیشتر از ${toFa(QUESTION_TEXT_MAX_LENGTH)} نویسه باشد.`,
      );
      return;
    }
    const score = Number(qScore);
    if (!Number.isSafeInteger(score) || score <= 0) {
      setQuestionError("بارم سؤال باید یک عدد صحیح مثبت باشد.");
      return;
    }
    if (qOptions.length < MIN_OPTIONS || qOptions.length > MAX_OPTIONS) {
      setQuestionError(
        `هر سؤال باید بین ${toFa(MIN_OPTIONS)} تا ${toFa(MAX_OPTIONS)} گزینه داشته باشد.`,
      );
      return;
    }
    if (qOptions.some((option) => !option.option_text.trim())) {
      setQuestionError("متن همه گزینه‌ها را وارد کنید.");
      return;
    }
    if (
      qOptions.some(
        (option) => option.option_text.length > OPTION_TEXT_MAX_LENGTH,
      )
    ) {
      setQuestionError(
        `متن هر گزینه نباید بیشتر از ${toFa(OPTION_TEXT_MAX_LENGTH)} نویسه باشد.`,
      );
      return;
    }
    const correctCount = qOptions.filter((option) => option.is_correct).length;
    if (correctCount !== 1) {
      // The Backend enforces exactly one correct option; a multi-correct payload
      // is rejected outright, so it is caught here before the request.
      setQuestionError("دقیقاً یک گزینه باید به‌عنوان پاسخ صحیح انتخاب شود.");
      return;
    }

    const options = qOptions.map((option, index) => ({
      option_text: option.option_text.trim(),
      position: index + 1,
      is_correct: option.is_correct,
    }));

    setIsSavingQuestion(true);
    setQuestionError(null);
    try {
      if (questionModal?.mode === "edit") {
        const questionId = questionModal.question.id;
        // `options` is supplied, so this is a wholesale replacement of the
        // option collection, which is exactly what the editor shows.
        await updateTemplateQuestion(editingTemplate.id, questionId, {
          question_text: text,
          score,
          image_reference: qImageReference,
          options,
        });
        showToast("سؤال به‌روزرسانی شد.", "success");
      } else {
        // `position` must be unique per template, so a new question goes to the
        // end of the current list.
        const nextPosition =
          editorQuestions.reduce(
            (max, question) => Math.max(max, question.position),
            0,
          ) + 1;
        await createTemplateQuestion(editingTemplate.id, {
          question_text: text,
          score,
          image_reference: qImageReference,
          position: nextPosition,
          options,
        });
        showToast("سؤال جدید به قالب اضافه شد.", "success");
      }
      setQuestionModal(null);
      await refreshEditorQuestions(editingTemplate.id);
      await loadTemplates(page);
    } catch (error) {
      setQuestionError(
        error instanceof Error ? error.message : "ذخیره سؤال ناموفق بود.",
      );
    } finally {
      setIsSavingQuestion(false);
    }
  };

  const handleDeleteQuestion = async (question: TemplateQuestion) => {
    if (!editingTemplate) return;
    setBusyQuestionId(question.id);
    setQuestionsError(null);
    try {
      await deleteTemplateQuestion(editingTemplate.id, question.id);
      showToast("سؤال از قالب حذف شد.", "success");
      await refreshEditorQuestions(editingTemplate.id);
      await loadTemplates(page);
    } catch (error) {
      setQuestionsError(
        error instanceof Error ? error.message : "حذف سؤال ناموفق بود.",
      );
    } finally {
      setBusyQuestionId(null);
    }
  };

  /**
   * Swap a question with its neighbour.
   *
   * `(exam_template_id, position)` is unique on the Backend, so the two rows
   * cannot simply trade values: the first write would collide with the row that
   * still holds the target position. The move therefore parks the moving
   * question on a free high position, moves the neighbour into the vacated slot,
   * then places the moving question in its target slot.
   */
  const handleMoveQuestion = async (index: number, direction: -1 | 1) => {
    if (!editingTemplate) return;
    const targetIndex = index + direction;
    if (targetIndex < 0 || targetIndex >= editorQuestions.length) return;

    const moving = editorQuestions[index];
    const neighbour = editorQuestions[targetIndex];
    const parkingPosition =
      editorQuestions.reduce(
        (max, question) => Math.max(max, question.position),
        0,
      ) + 1;

    setBusyQuestionId(moving.id);
    setQuestionsError(null);
    try {
      await updateTemplateQuestion(editingTemplate.id, moving.id, {
        position: parkingPosition,
      });
      await updateTemplateQuestion(editingTemplate.id, neighbour.id, {
        position: moving.position,
      });
      await updateTemplateQuestion(editingTemplate.id, moving.id, {
        position: neighbour.position,
      });
      await refreshEditorQuestions(editingTemplate.id);
    } catch (error) {
      setQuestionsError(
        error instanceof Error
          ? `جابه‌جایی سؤال ناموفق بود: ${error.message}`
          : "جابه‌جایی سؤال ناموفق بود.",
      );
      // Re-read so the list shows the real persisted order, whatever it is now.
      await refreshEditorQuestions(editingTemplate.id);
    } finally {
      setBusyQuestionId(null);
    }
  };

  const totalEditorScore = editorQuestions.reduce(
    (sum, question) => sum + question.score,
    0,
  );

  return (
    <div className="hr-templates">
      {/* Header & Create Action */}
      <div className="hr-templates__header">
        <div>
          <h1 className="hr-templates__title">مدیریت قالب‌های آزمون</h1>
          {/* <p className="hr-templates__description">
            بانک سؤال تخصصی قابل استفاده مجدد؛ هر قالب منبع سؤال آزمون است و ویرایش آن، آزمون‌های جاری داوطلبان را تغییر نمی‌دهد
          </p> */}
        </div>

        <button
          type="button"
          onClick={openCreateTemplate}
          className="hr-templates__create-button"
        >
          <span className="material-symbols-outlined hr-templates__create-icon">
            add
          </span>
          <span>ایجاد قالب جدید</span>
        </button>
      </div>

      {/* Reusability banner: replaces the old "locked template" claim, which the
          Backend contract does not support. */}
      <div className="hr-templates__stability-banner">
        <span className="material-symbols-outlined hr-templates__stability-icon">
          content_copy
        </span>
        <div>
          <p className="hr-templates__stability-title">
            قالب‌ها قابل استفاده مجدد و بدون قفل هستند
          </p>
          <p className="hr-templates__stability-copy">
            هنگام ساخت دعوت‌نامه، سؤالات قالب در یک نسخه اختصاصی برای همان
            داوطلب کپی می‌شوند. بنابراین ویرایش یا افزودن سؤال در قالب،
            آزمون‌های در جریان را تغییر نمی‌دهد و قالب برای آزمون‌های بعدی آزاد
            است.
          </p>
        </div>
      </div>

      {/* Summary Stat Cards */}
      <div className="hr-templates__stats">
        <div className="hr-templates__stat-card">
          <div>
            <p className="hr-templates__stat-label">کل قالب‌های موجود</p>
            <p className="hr-templates__stat-value hr-templates__stat-value--total">
              {toFa(stats.total)} قالب
            </p>
          </div>
          <div className="hr-templates__stat-icon-box hr-templates__stat-icon-box--total">
            <span className="material-symbols-outlined hr-templates__stat-icon">
              folder_copy
            </span>
          </div>
        </div>

        <div className="hr-templates__stat-card">
          <div>
            <p className="hr-templates__stat-label">
              سؤالات ثبت‌شده در این صفحه
            </p>
            <p className="hr-templates__stat-value hr-templates__stat-value--editable">
              {toFa(stats.pageQuestions)} سؤال
            </p>
          </div>
          <div className="hr-templates__stat-icon-box hr-templates__stat-icon-box--editable">
            <span className="material-symbols-outlined hr-templates__stat-icon">
              quiz
            </span>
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
              placeholder="جستجوی قالب بر اساس نام یا توضیح..."
              className="hr-templates__search-input"
            />
          </div>
          <span className="hr-templates__result-count">
            نمایش {toFa(filteredTemplates.length)} از {toFa(total)} قالب آزمون
          </span>
        </div>

        <div className="hr-templates__table-scroll">
          <table className="hr-templates__table">
            <thead>
              <tr className="hr-templates__table-heading">
                <th className="hr-templates__table-cell hr-templates__table-cell--title">
                  عنوان قالب و توضیح
                </th>
                <th className="hr-templates__table-cell hr-templates__table-cell--center">
                  تعداد سؤال
                </th>
                <th className="hr-templates__table-cell hr-templates__table-cell--center">
                  وضعیت استفاده
                </th>
                <th className="hr-templates__table-cell hr-templates__table-cell--actions">
                  عملیات
                </th>
              </tr>
            </thead>
            <tbody className="hr-templates__table-body">
              {filteredTemplates.map((template) => {
                return (
                  <tr key={template.id} className="hr-templates__table-row">
                    <td className="hr-templates__table-cell hr-templates__table-cell--title">
                      <div className="hr-templates__identity">
                        <div className="hr-templates__template-icon-box">
                          <span className="material-symbols-outlined hr-templates__template-icon">
                            library_books
                          </span>
                        </div>
                        <div>
                          <p className="hr-templates__template-title">
                            {template.name}
                          </p>
                          <div className="hr-templates__template-meta">
                            <span className="hr-templates__template-code">
                              #{toFa(template.id)}
                            </span>
                            <span>•</span>
                            <span>{template.description || "بدون توضیح"}</span>
                          </div>
                        </div>
                      </div>
                    </td>
                    <td className="hr-templates__table-cell hr-templates__table-cell--center hr-templates__table-number">
                      {toFa(template.question_count)} سؤال
                    </td>
                    <td className="hr-templates__table-cell hr-templates__table-cell--center">
                      <span className="hr-templates__status hr-templates__status--editable">
                        <span className="hr-templates__status-dot" />
                        آماده استفاده
                      </span>
                    </td>
                    <td className="hr-templates__table-cell hr-templates__table-cell--actions">
                      <div className="hr-templates__row-actions">
                        <button
                          type="button"
                          onClick={() => void openDrawer(template)}
                          className="hr-templates__row-button hr-templates__row-button--view"
                        >
                          <span className="material-symbols-outlined hr-templates__row-button-icon">
                            visibility
                          </span>
                          <span>مشاهده محتوا</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => void openEditTemplate(template)}
                          className="hr-templates__row-button hr-templates__row-button--edit"
                          title="ویرایش قالب و سؤالات"
                        >
                          <span className="material-symbols-outlined hr-templates__row-button-icon">
                            edit
                          </span>
                          <span>ویرایش</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            setRenameTarget(template);
                            setRenameInput(template.name);
                            setRenameError(null);
                          }}
                          className="hr-templates__row-icon-button hr-templates__row-icon-button--rename"
                          title="تغییر نام قالب"
                        >
                          <span className="material-symbols-outlined hr-templates__row-icon">
                            drive_file_rename_outline
                          </span>
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            setDeleteTarget(template);
                            setDeleteError(null);
                          }}
                          className="hr-templates__row-icon-button hr-templates__row-icon-button--delete"
                          title="حذف قالب"
                        >
                          <span className="material-symbols-outlined hr-templates__row-icon">
                            delete
                          </span>
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}

              {isLoading && (
                <tr>
                  <td
                    colSpan={4}
                    className="hr-management__empty-state"
                    aria-live="polite"
                  >
                    در حال دریافت قالب‌ها...
                  </td>
                </tr>
              )}

              {!isLoading && listError && (
                <tr>
                  <td
                    colSpan={4}
                    className="hr-management__empty-state"
                    role="alert"
                  >
                    <span>{listError}</span>
                    <button
                      type="button"
                      onClick={() => void loadTemplates(page)}
                      className="hr-management__list-retry"
                    >
                      تلاش دوباره
                    </button>
                  </td>
                </tr>
              )}

              {!isLoading && !listError && filteredTemplates.length === 0 && (
                <tr>
                  <td colSpan={4} className="hr-management__empty-state">
                    {templates.length === 0
                      ? "هنوز قالبی ثبت نشده است. با دکمه «ایجاد قالب جدید» شروع کنید."
                      : "قالبی مطابق جستجوی شما یافت نشد."}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        <div className="hr-management__pagination">
          <span className="hr-management__pagination-summary">
            {toFa(total)} قالب — صفحه {toFa(page)} از {toFa(totalPages)}
          </span>
          <div className="hr-management__pagination-controls">
            <button
              type="button"
              disabled={page <= 1 || isLoading}
              onClick={() => setPage((value) => Math.max(1, value - 1))}
              className="hr-management__page-button hr-management__page-button--idle"
            >
              قبلی
            </button>
            <button
              type="button"
              disabled={page >= totalPages || isLoading}
              onClick={() => setPage((value) => value + 1)}
              className="hr-management__page-button hr-management__page-button--idle"
            >
              بعدی
            </button>
          </div>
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
                    library_books
                  </span>
                </div>
                <div>
                  <h3 className="hr-templates__modal-title">
                    {drawerTemplate.name}
                  </h3>
                  <p className="hr-templates__modal-subtitle">
                    #{toFa(drawerTemplate.id)} •{" "}
                    {toFa(drawerTemplate.question_count)} سؤال
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setDrawerTemplate(null)}
                className="hr-templates__close-button"
              >
                <span className="material-symbols-outlined hr-templates__close-icon">
                  close
                </span>
              </button>
            </div>

            <div className="hr-templates__drawer-body">
              {drawerTemplate.description && (
                <div className="hr-templates__distribution-card">
                  <h4 className="hr-templates__section-title">توضیح قالب</h4>
                  <p className="hr-templates__preview-prompt">
                    {drawerTemplate.description}
                  </p>
                </div>
              )}

              <div className="hr-templates__preview-list">
                <h4 className="hr-templates__section-title">
                  پیش‌نمایش سؤالات ثبت‌شده ({toFa(drawerQuestions.length)})
                </h4>

                {isLoadingDrawer && (
                  <p className="hr-management__empty-state" aria-live="polite">
                    در حال دریافت سؤالات...
                  </p>
                )}

                {!isLoadingDrawer && drawerError && (
                  <p className="hr-management__empty-state" role="alert">
                    <span>{drawerError}</span>
                    <button
                      type="button"
                      onClick={() => void openDrawer(drawerTemplate)}
                      className="hr-management__list-retry"
                    >
                      تلاش دوباره
                    </button>
                  </p>
                )}

                {!isLoadingDrawer &&
                  !drawerError &&
                  drawerQuestions.length === 0 && (
                    <p className="hr-management__empty-state">
                      این قالب هنوز سؤالی ندارد.
                    </p>
                  )}

                {!isLoadingDrawer &&
                  drawerQuestions.map((question, index) => (
                    <div
                      key={question.id}
                      className="hr-templates__preview-question"
                    >
                      <div className="hr-templates__preview-question-heading">
                        <span className="hr-templates__preview-topic">
                          سؤال {toFa(index + 1)}
                        </span>
                        <span className="hr-templates__preview-points">
                          {toFa(question.score)} امتیاز
                        </span>
                      </div>
                      <p className="hr-templates__preview-prompt">
                        {question.question_text}
                      </p>
                      {question.image_reference && (
                        <div className="hr-templates__image-preview">
                          <AuthenticatedQuestionImage
                            imageReference={question.image_reference}
                            load={questionImageLoader}
                            alt={`تصویر سؤال ${toFa(index + 1)}`}
                            className="hr-templates__image"
                          />
                        </div>
                      )}
                      <div className="hr-templates__preview-options">
                        {question.options.map((option) => (
                          <div
                            key={option.id}
                            className={`hr-templates__preview-option ${
                              option.is_correct
                                ? "hr-templates__preview-option--correct"
                                : "hr-templates__preview-option--default"
                            }`}
                          >
                            <span>{option.option_text}</span>
                            {option.is_correct && (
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
          onClick={() => !isRenaming && setRenameTarget(null)}
        >
          <div
            className="hr-templates__dialog hr-templates__dialog--compact"
            onClick={(e) => e.stopPropagation()}
          >
            <h3 className="hr-templates__dialog-title">تغییر نام قالب آزمون</h3>
            <input
              type="text"
              value={renameInput}
              maxLength={TEMPLATE_NAME_MAX_LENGTH}
              onChange={(e) => setRenameInput(e.target.value)}
              className="hr-templates__field hr-templates__field--rename"
            />
            {renameError && (
              <p className="hr-management__empty-state" role="alert">
                {renameError}
              </p>
            )}
            <div className="hr-templates__dialog-actions">
              <button
                type="button"
                disabled={isRenaming}
                onClick={() => setRenameTarget(null)}
                className="hr-templates__button hr-templates__button--secondary"
              >
                انصراف
              </button>
              <button
                type="button"
                disabled={isRenaming || !renameInput.trim()}
                onClick={() => void handleRename()}
                className="hr-templates__button hr-templates__button--primary"
              >
                {isRenaming ? "در حال ذخیره..." : "ذخیره نام جدید"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Delete Modal */}
      {deleteTarget && (
        <div
          className="hr-templates__overlay hr-templates__overlay--dialog"
          onClick={() => !isDeleting && setDeleteTarget(null)}
        >
          <div
            className="hr-templates__dialog hr-templates__dialog--compact"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="hr-templates__delete-heading">
              <div className="hr-templates__delete-icon-box">
                <span className="material-symbols-outlined hr-templates__delete-icon">
                  delete_forever
                </span>
              </div>
              <div>
                <h3 className="hr-templates__dialog-title">
                  حذف دائمی قالب آزمون
                </h3>
                <p className="hr-templates__dialog-copy">
                  آیا از حذف قالب{" "}
                  <strong className="hr-templates__emphasis">
                    {deleteTarget.name}
                  </strong>{" "}
                  اطمینان دارید؟ سؤالات این قالب نیز حذف می‌شوند و این عملیات
                  غیرقابل بازگشت است.
                </p>
              </div>
            </div>
            {deleteError && (
              <p className="hr-management__empty-state" role="alert">
                {deleteError}
              </p>
            )}
            <div className="hr-templates__dialog-actions">
              <button
                type="button"
                disabled={isDeleting}
                onClick={() => setDeleteTarget(null)}
                className="hr-templates__button hr-templates__button--secondary"
              >
                انصراف
              </button>
              <button
                type="button"
                disabled={isDeleting}
                onClick={() => void handleDelete()}
                className="hr-templates__button hr-templates__button--danger"
              >
                {isDeleting ? "در حال حذف..." : "تأیید و حذف دائم"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Full Template Editor Modal (Create / Edit) */}
      {editorMode && (
        <div className="hr-templates__overlay hr-templates__overlay--editor">
          <div className="hr-templates__editor-modal">
            <div className="hr-templates__modal-header">
              <div className="hr-templates__modal-heading">
                <div className="hr-templates__modal-icon-box">
                  <span className="material-symbols-outlined hr-templates__modal-icon hr-templates__modal-icon--large">
                    {editorMode === "create" ? "post_add" : "edit_document"}
                  </span>
                </div>
                <div>
                  <h3 className="hr-templates__modal-title hr-templates__modal-title--large">
                    {editorMode === "create"
                      ? "ایجاد قالب آزمون جدید"
                      : "ویرایش قالب آزمون"}
                  </h3>
                  <p className="hr-templates__modal-subtitle">
                    مشخصات قالب و فهرست سؤالات؛ مدت زمان آزمون در مرحله ساخت
                    آزمون تعیین می‌شود
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setEditorMode(null)}
                className="hr-templates__close-button hr-templates__close-button--large"
              >
                <span className="material-symbols-outlined hr-templates__close-icon">
                  close
                </span>
              </button>
            </div>

            <div className="hr-templates__editor-body">
              <div className="hr-templates__form-grid hr-templates__form-grid--two">
                <div>
                  <label className="hr-templates__field-label">
                    عنوان قالب آزمون *
                  </label>
                  <input
                    type="text"
                    value={draftName}
                    maxLength={TEMPLATE_NAME_MAX_LENGTH}
                    onChange={(e) => setDraftName(e.target.value)}
                    placeholder="مثال: توسعه‌دهنده فرانت‌اند (React & Next.js)"
                    className="hr-templates__field hr-templates__field--large"
                  />
                </div>
                <div>
                  <label className="hr-templates__field-label">
                    توضیح قالب (اختیاری)
                  </label>
                  <input
                    type="text"
                    value={draftDescription}
                    onChange={(e) => setDraftDescription(e.target.value)}
                    placeholder="مثال: نسخه ارزیابی React و Next.js"
                    className="hr-templates__field hr-templates__field--large"
                  />
                </div>
              </div>

              {templateSaveError && (
                <p className="hr-management__empty-state" role="alert">
                  {templateSaveError}
                </p>
              )}

              {editorMode === "create" ? (
                <p className="hr-management__empty-state">
                  پس از ذخیره قالب، فهرست سؤالات فعال می‌شود و می‌توانید سؤال
                  اضافه کنید.
                </p>
              ) : (
                <>
                  <div className="hr-templates__scoring-banner">
                    <div className="hr-templates__scoring-copy">
                      <span className="material-symbols-outlined hr-templates__scoring-icon">
                        calculate
                      </span>
                      <span>
                        مجموع بارم سؤالات هنگام محاسبه نمره نهایی از ۱۰۰
                        نرمال‌سازی می‌شود.
                      </span>
                    </div>
                    <span className="hr-templates__scoring-total">
                      تعداد سؤالات: {toFa(editorQuestions.length)} | مجموع بارم
                      فعلی: {toFa(totalEditorScore)} امتیاز
                    </span>
                  </div>

                  <div className="hr-templates__draft-list">
                    <div className="hr-templates__draft-list-heading">
                      <h4 className="hr-templates__draft-list-title">
                        لیست سؤالات قالب
                      </h4>
                      <button
                        type="button"
                        onClick={openCreateQuestion}
                        className="hr-templates__button hr-templates__button--add"
                      >
                        <span className="material-symbols-outlined hr-templates__button-icon">
                          add
                        </span>
                        <span>افزودن سؤال جدید</span>
                      </button>
                    </div>

                    {isLoadingQuestions && (
                      <p
                        className="hr-management__empty-state"
                        aria-live="polite"
                      >
                        در حال دریافت سؤالات...
                      </p>
                    )}

                    {!isLoadingQuestions && questionsError && (
                      <p className="hr-management__empty-state" role="alert">
                        <span>{questionsError}</span>
                        <button
                          type="button"
                          onClick={() =>
                            void refreshEditorQuestions(editingTemplate!.id)
                          }
                          className="hr-management__list-retry"
                        >
                          تلاش دوباره
                        </button>
                      </p>
                    )}

                    {!isLoadingQuestions &&
                      !questionsError &&
                      editorQuestions.length === 0 && (
                        <p className="hr-management__empty-state">
                          این قالب هنوز سؤالی ندارد. با دکمه «افزودن سؤال جدید»
                          شروع کنید.
                        </p>
                      )}

                    {!isLoadingQuestions &&
                      editorQuestions.map((question, index) => (
                        <div
                          key={question.id}
                          className="hr-templates__draft-question"
                        >
                          <div className="hr-templates__draft-question-copy">
                            <div className="hr-templates__draft-question-tags">
                              <span className="hr-templates__question-tag hr-templates__question-tag--number">
                                سؤال {toFa(index + 1)}
                              </span>
                              <span className="hr-templates__question-tag hr-templates__question-tag--points">
                                {toFa(question.score)} امتیاز
                              </span>
                              <span className="hr-templates__question-tag hr-templates__question-tag--topic">
                                {toFa(question.options.length)} گزینه
                              </span>
                              {question.image_reference && (
                                <span className="hr-templates__image-indicator">
                                  <span className="material-symbols-outlined hr-templates__image-indicator-icon">
                                    image
                                  </span>
                                  تصویر ضمیمه
                                </span>
                              )}
                            </div>
                            <p className="hr-templates__draft-prompt">
                              {question.question_text}
                            </p>
                          </div>

                          <div className="hr-templates__draft-actions">
                            <button
                              type="button"
                              onClick={() => void handleMoveQuestion(index, -1)}
                              disabled={
                                index === 0 ||
                                busyQuestionId !== null ||
                                isLoadingQuestions
                              }
                              className="hr-templates__icon-button"
                              title="انتقال به بالا"
                            >
                              <span className="material-symbols-outlined hr-templates__icon-button-icon">
                                arrow_upward
                              </span>
                            </button>
                            <button
                              type="button"
                              onClick={() => void handleMoveQuestion(index, 1)}
                              disabled={
                                index === editorQuestions.length - 1 ||
                                busyQuestionId !== null ||
                                isLoadingQuestions
                              }
                              className="hr-templates__icon-button"
                              title="انتقال به پایین"
                            >
                              <span className="material-symbols-outlined hr-templates__icon-button-icon">
                                arrow_downward
                              </span>
                            </button>
                            <button
                              type="button"
                              onClick={() => openEditQuestion(question)}
                              disabled={busyQuestionId !== null}
                              className="hr-templates__button hr-templates__button--edit-question"
                            >
                              <span className="material-symbols-outlined hr-templates__button-icon">
                                edit
                              </span>
                              <span>ویرایش</span>
                            </button>
                            <button
                              type="button"
                              onClick={() =>
                                void handleDeleteQuestion(question)
                              }
                              disabled={busyQuestionId !== null}
                              className="hr-templates__icon-button hr-templates__icon-button--delete"
                              title="حذف سؤال"
                            >
                              <span className="material-symbols-outlined hr-templates__icon-button-icon">
                                delete
                              </span>
                            </button>
                          </div>
                        </div>
                      ))}
                  </div>
                </>
              )}
            </div>

            <div className="hr-templates__modal-footer">
              <button
                type="button"
                disabled={isSavingTemplate}
                onClick={() => setEditorMode(null)}
                className="hr-templates__button hr-templates__button--secondary"
              >
                بستن
              </button>
              <button
                type="button"
                disabled={isSavingTemplate}
                onClick={() => void handleSaveTemplate()}
                className="hr-templates__button hr-templates__button--primary hr-templates__button--save"
              >
                <span className="material-symbols-outlined hr-templates__button-icon">
                  save
                </span>
                <span>
                  {isSavingTemplate
                    ? "در حال ذخیره..."
                    : editorMode === "create"
                      ? "ذخیره قالب آزمون"
                      : "ذخیره تغییرات قالب"}
                </span>
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Nested Question Edit Modal */}
      {questionModal && (
        <div className="hr-templates__overlay hr-templates__overlay--question">
          <div className="hr-templates__question-modal">
            <div className="hr-templates__modal-header hr-templates__modal-header--question">
              <h3 className="hr-templates__modal-title hr-templates__modal-title--question">
                {questionModal.mode === "create"
                  ? "افزودن سؤال جدید"
                  : "ویرایش جزئیات سؤال"}
              </h3>
              <button
                type="button"
                onClick={closeQuestionModal}
                className="hr-templates__close-button"
              >
                <span className="material-symbols-outlined hr-templates__close-icon">
                  close
                </span>
              </button>
            </div>

            <div className="hr-templates__question-body">
              <div className="hr-templates__form-grid hr-templates__form-grid--question">
                <div className="hr-templates__form-field hr-templates__form-field--wide">
                  <label className="hr-templates__field-label hr-templates__field-label--compact">
                    متن صورت سؤال *
                  </label>
                  <textarea
                    rows={3}
                    value={qText}
                    maxLength={QUESTION_TEXT_MAX_LENGTH}
                    onChange={(e) => setQText(e.target.value)}
                    placeholder="متن کامل سؤال را بنویسید..."
                    className="hr-templates__field hr-templates__field--textarea"
                  />
                </div>
                <div className="hr-templates__question-type-fields">
                  <div>
                    <label className="hr-templates__field-label hr-templates__field-label--compact">
                      بارم سؤال *
                    </label>
                    <input
                      type="number"
                      min={1}
                      step={1}
                      value={qScore}
                      onChange={(e) => setQScore(e.target.value)}
                      className="hr-templates__field hr-templates__field--number"
                    />
                  </div>
                </div>
              </div>

              {/* Image Upload / Preview */}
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
                      <span className="material-symbols-outlined hr-templates__button-icon">
                        upload_file
                      </span>
                      <span>
                        {isUploadingImage
                          ? "در حال بارگذاری..."
                          : "انتخاب تصویر"}
                      </span>
                      <input
                        ref={fileInputRef}
                        type="file"
                        accept="image/png,image/jpeg"
                        onChange={(e) => void handleImageSelected(e)}
                        disabled={isUploadingImage || isSavingQuestion}
                        className="hr-templates__visually-hidden"
                      />
                    </label>
                    {qImageReference && (
                      <button
                        type="button"
                        onClick={() => {
                          setQImageReference(null);
                          setQImageName(null);
                        }}
                        disabled={isUploadingImage || isSavingQuestion}
                        className="hr-templates__remove-image-button"
                      >
                        حذف تصویر
                      </button>
                    )}
                  </div>
                </div>

                {qImageReference && (
                  <div className="hr-templates__image-preview">
                    <AuthenticatedQuestionImage
                      imageReference={qImageReference}
                      load={questionImageLoader}
                      alt="پیش‌نمایش تصویر سؤال"
                      className="hr-templates__image"
                    />
                    <p className="hr-templates__image-caption">
                      {qImageName ?? "تصویر ذخیره‌شده روی سرور"}
                    </p>
                  </div>
                )}
                <p className="hr-templates__image-caption">
                  فقط PNG یا JPEG تا ۵ مگابایت. تصویر روی سرور ذخیره می‌شود و
                  فقط از طریق سرویس احراز‌شده قابل مشاهده است.
                </p>
              </div>

              {/* Answer Options */}
              <div className="hr-templates__answer-options">
                <div className="hr-templates__answer-options-heading">
                  <label className="hr-templates__answer-options-label">
                    گزینه‌های پاسخ (دقیقاً یک گزینه صحیح)
                  </label>
                  {qOptions.length < MAX_OPTIONS && (
                    <button
                      type="button"
                      onClick={() =>
                        setQOptions((prev) => [...prev, emptyOption(false)])
                      }
                      className="hr-templates__add-option-button"
                    >
                      <span className="material-symbols-outlined hr-templates__button-icon">
                        add
                      </span>
                      افزودن گزینه
                    </button>
                  )}
                </div>

                {qOptions.map((option, index) => (
                  <div
                    key={option.key}
                    className={`hr-templates__answer-option ${
                      option.is_correct
                        ? "hr-templates__answer-option--correct"
                        : "hr-templates__answer-option--default"
                    }`}
                  >
                    <input
                      type="radio"
                      name="correct-answer-option"
                      checked={option.is_correct}
                      onChange={() =>
                        // Single-correct only: selecting one clears the rest.
                        setQOptions((prev) =>
                          prev.map((item, i) => ({
                            ...item,
                            is_correct: i === index,
                          })),
                        )
                      }
                      className="hr-templates__answer-selector"
                    />
                    <input
                      type="text"
                      value={option.option_text}
                      maxLength={OPTION_TEXT_MAX_LENGTH}
                      onChange={(e) =>
                        setQOptions((prev) =>
                          prev.map((item, i) =>
                            i === index
                              ? { ...item, option_text: e.target.value }
                              : item,
                          ),
                        )
                      }
                      placeholder={`متن گزینه ${toFa(index + 1)}...`}
                      className="hr-templates__answer-input"
                    />
                    {option.is_correct && (
                      <span className="hr-templates__correct-answer-badge">
                        پاسخ صحیح
                      </span>
                    )}
                    {qOptions.length > MIN_OPTIONS && (
                      <button
                        type="button"
                        onClick={() =>
                          setQOptions((prev) =>
                            prev.filter((_, i) => i !== index),
                          )
                        }
                        className="hr-templates__remove-option-button"
                        title="حذف گزینه"
                      >
                        <span className="material-symbols-outlined hr-templates__icon-button-icon">
                          close
                        </span>
                      </button>
                    )}
                  </div>
                ))}
              </div>

              {questionError && (
                <p className="hr-management__empty-state" role="alert">
                  {questionError}
                </p>
              )}

              {/* HR Question Assistant: text suggestions only; this panel never
                  writes to the question form. It unmounts with the modal, so
                  each modal session starts a fresh conversation. */}
              <QuestionAssistantPanel />
            </div>

            <div className="hr-templates__modal-footer hr-templates__modal-footer--question">
              <button
                type="button"
                disabled={isSavingQuestion || isUploadingImage}
                onClick={closeQuestionModal}
                className="hr-templates__button hr-templates__button--secondary"
              >
                انصراف
              </button>
              <button
                type="button"
                disabled={isSavingQuestion || isUploadingImage}
                onClick={() => void handleSaveQuestion()}
                className="hr-templates__button hr-templates__button--primary"
              >
                {isSavingQuestion ? "در حال ذخیره..." : "ثبت تغییرات سؤال"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
