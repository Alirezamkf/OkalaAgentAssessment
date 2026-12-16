/* eslint-disable react-hooks/refs -- MediaRecorder refs are read only by event handlers/effects. */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Image from 'next/image';
import okalaLogo from '../../app/okala-logo.svg';
import { useApp } from '../../context/AppContext';
import type { ExamAttempt } from '../../types';
import { formatTimeCountdownFa, toFa } from '../../utils/persian';
import { AuthenticatedQuestionImage } from '../common/AuthenticatedQuestionImage';
import { fetchCandidateQuestionImage } from '../../services/candidateQuestionImages';
import {
  USABLE_INVITATION_OUTCOME,
  describeUnusableOutcome,
  validateCandidateInvitation,
  submitCandidateConsent,
  getCandidateSession,
  prepareCandidateAssessment,
  verifyCandidateIdentity,
  initializeCandidateRecording,
  startCandidateRecordingSource,
  uploadCandidateRecordingChunk,
  finalizeCandidateRecording,
  startCandidateAssessment,
  heartbeatCandidateAssessment,
  saveCandidateAnswer,
  nextCandidateQuestion,
  getCandidateReview,
  submitCandidateAssessment,
  reenterCandidateAssessment,
  saveCandidateSession,
} from '../../services/candidate';
import type { InvitationValidation } from '../../services/candidate';
import { isBackendTerminalOutcome, secondsUntilBackendDeadline } from './recoveryExpiry.mjs';
import { isAssessmentInteractionAllowed, terminalStateCopy } from './reentryState.mjs';
import '@/styles/candidate/portal.css';

type CandidateLoginPreview =
  | 'both'
  | 'phone_only'
  | 'email_only'
  | 'validation_error'
  | 'lockout'
  | 'expired'
  | 'cancelled'
  | 'unsupported_browser';

type CandidateStep = 'login' | 'consent' | 'equipment' | 'exam' | 'submitted' | 'terminal';

/**
 * One question as the candidate API delivers it.
 *
 * Deliberately mirrors `CandidateQuestion` in
 * `backend/app/schemas/candidate_question.py`: there is no score, no
 * correctness flag, and no answer key, because the Backend never sends them.
 * `selected_option_id` is the candidate's own saved choice, not an answer.
 */
interface CandidateQuestionView {
  id: number;
  question_text: string;
  image_reference: string | null;
  position: number;
  selected_option_id: number | null;
  options: { id: number; option_text: string; position: number }[];
}

/** Invitation token only: the request body is `{"token": ...}` and nothing else. */
async function fetchCurrentQuestion(
  token: string,
  session: { session_id: string; session_generation: number },
  signal: AbortSignal,
): Promise<CandidateQuestionView> {
  const response = await fetch('/api/v1/candidates/current-question', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token, ...session }),
    cache: 'no-store',
    signal,
  });
  if (!response.ok) {
    throw new Error(
      response.status === 404
        ? 'سؤال جاری در دسترس نیست.'
        : `دریافت سؤال با خطای ${response.status} مواجه شد.`,
    );
  }
  return (await response.json()) as CandidateQuestionView;
}

export const CandidatePortalView: React.FC = () => {
  const { activeCandidateToken, submitCandidateAttempt, navigate, showToast } = useApp();

  // The invitation token is the only credential a candidate has, and it arrives
  // in the invitation link. Tokens are opaque credentials and are sent exactly
  // as received; there is no local assignment fallback.
  const invitationToken = activeCandidateToken ?? '';
  const [sessionGenerationOverride, setSessionGenerationOverride] = useState<{
    token: string;
    generation: number;
  } | null>(null);
  const candidateSession = useMemo(() => {
    if (!invitationToken) return null;
    const stored = getCandidateSession(invitationToken);
    return sessionGenerationOverride?.token === invitationToken
      ? { ...stored, session_generation: sessionGenerationOverride.generation }
      : stored;
  }, [invitationToken, sessionGenerationOverride]);

  const [step, setStep] = useState<CandidateStep>('login');
  const [loginMode, setLoginMode] = useState<CandidateLoginPreview>('both');
  const [phone, setPhone] = useState('');
  const [email, setEmail] = useState('');
  const [phoneRegion] = useState('IR');
  const [lockSeconds, setLockSeconds] = useState(54);
  const [consentAgreed, setConsentAgreed] = useState(true);
  const [isSubmittingConsent, setIsSubmittingConsent] = useState(false);
  const [consentError, setConsentError] = useState<string | null>(null);

  // What the Backend says about this invitation: exam name and duration come
  // from the exam, not from any template, and never from seed data.
  const [invitation, setInvitation] = useState<InvitationValidation | null>(null);
  const [invitationTokenForState, setInvitationTokenForState] = useState<string | null>(null);
  const [invitationError, setInvitationError] = useState<string | null>(null);
  const [identityVerified, setIdentityVerified] = useState(false);
  const [identityError, setIdentityError] = useState<string | null>(null);
  const [isVerifyingIdentity, setIsVerifyingIdentity] = useState(false);

  const usableInvitation =
    invitationTokenForState === invitationToken ? invitation : null;
  const isValidatingInvitation =
    Boolean(invitationToken) && invitationTokenForState !== invitationToken;
  const effectiveInvitationError = !invitationToken
    ? 'دعوت‌نامه آزمون در دسترس نیست.'
    : invitationTokenForState === invitationToken
      ? invitationError
      : null;
  const examTitle = usableInvitation?.exam_name ?? 'قالب آزمون اختصاصی';
  const examDurationMinutes = usableInvitation?.exam_duration_minutes ?? 25;
  const invitationProblem = effectiveInvitationError;

  // Equipment Check State
  const [camReady, setCamReady] = useState(false);
  const [micReady, setMicReady] = useState(true);
  const [screenReady, setScreenReady] = useState(false);
  const [recordingBusy, setRecordingBusy] = useState(false);
  const recorderRefs = useRef<Partial<Record<'webcam' | 'screen', MediaRecorder>>>({});
  const streamRefs = useRef<Partial<Record<'webcam' | 'screen', MediaStream>>>({});
  const chunkRefs = useRef<Partial<Record<'webcam' | 'screen', number>>>({});
  const uploadChains = useRef<Partial<Record<'webcam' | 'screen', Promise<void>>>>({});
  const completionStarted = useRef(false);
  const [recordingFinalizeWarning, setRecordingFinalizeWarning] = useState<string | null>(null);

  // Exam Runner State. Duration belongs to the exam, not to a template, and the
  // allowed range is 20 to 25 minutes with 25 as the default.
  const examDurationSeconds = examDurationMinutes * 60;
  const [examSecondsLeft, setExamSecondsLeft] = useState(examDurationSeconds);
  const [isResuming, setIsResuming] = useState(false);
  const [interactionPermitted, setInteractionPermitted] = useState(false);
  const [internetAvailable, setInternetAvailable] = useState(true);
  const [terminalStatus, setTerminalStatus] = useState<string | null>(null);
  const [recoveryExpiryBlocked, setRecoveryExpiryBlocked] = useState(false);
  const recoveryExpiryCheckStarted = useRef(false);
  const recoveryExpiryAbort = useRef<AbortController | null>(null);
  const componentMounted = useRef(true);
  const terminalConfirmed = useRef(false);
  const [currentQIdx, setCurrentQIdx] = useState(0);
  const [answers, setAnswers] = useState<Record<number, number>>({});
  const [isSavingAnswer, setIsSavingAnswer] = useState(false);
  const [answerSaveFailed, setAnswerSaveFailed] = useState(false);
  const [isNavigating, setIsNavigating] = useState(false);
  const [review, setReview] = useState<{ total_questions: number; answered_questions: number; unanswered_questions: number } | null>(null);
  const answerSaveChain = useRef(Promise.resolve());
  const latestAnswerRequest = useRef(0);
  const [isSubmittingAssessment, setIsSubmittingAssessment] = useState(false);
  const [tabExitCount, setTabExitCount] = useState(0);
  const [copyCount, setCopyCount] = useState(0);
  const [submittedAttempt, setSubmittedAttempt] = useState<ExamAttempt | null>(null);

  useEffect(() => {
    componentMounted.current = true;
    return () => {
      componentMounted.current = false;
      recoveryExpiryAbort.current?.abort();
    };
  }, []);

  // Live question, fetched from the candidate API once the attempt is running.
  const [currentQuestion, setCurrentQuestion] = useState<CandidateQuestionView | null>(null);
  const [isLoadingQuestion, setIsLoadingQuestion] = useState(false);
  const [questionError, setQuestionError] = useState<string | null>(null);

  // The Backend's confirmation plus the three required signals (Internet,
  // webcam, screen sharing) gate every assessment action. The attempt-wide
  // 120-second interruption budget is enforced by the Backend only; nothing
  // here calculates or displays it.
  const interactionAllowed = isAssessmentInteractionAllowed({
    backendPermitted: interactionPermitted,
    internetAvailable,
    webcamReady: camReady,
    screenReady,
    resuming: isResuming,
  });
  const terminalCopy = terminalStateCopy(terminalStatus);

  // What the Backend says about this invitation: exam name and duration come
  // from the exam, not from any template, and never from seed data.
  useEffect(() => {
    if (!invitationToken) {

      return;
    }
    const controller = new AbortController();
    const timeout = window.setTimeout(() => {
      validateCandidateInvitation(invitationToken, controller.signal)
        .then((result) => {
          if (controller.signal.aborted) return;
          if (result.outcome === 'Terminal Attempt') {
            setInvitation(result);
            setInvitationTokenForState(invitationToken);
            setInvitationError(null);
            setTerminalStatus('Terminal Attempt');
            setStep('terminal');
          } else if (result.outcome === 'Eligible' || result.outcome === 'In Progress') {
            setInvitation(result);
            setInvitationTokenForState(invitationToken);
            setInvitationError(
              result.outcome === USABLE_INVITATION_OUTCOME || result.outcome === 'In Progress'
                ? null
                : describeUnusableOutcome(result.outcome),
            );
          } else {
            setInvitation(null);
            setInvitationTokenForState(invitationToken);
            setInvitationError(describeUnusableOutcome(result.outcome));
          }
        })
        .catch((error: unknown) => {
          if (controller.signal.aborted) return;
          setInvitationError(
            error instanceof Error ? error.message : 'بررسی دعوت‌نامه ناموفق بود.',
          );
        });
    }, 0);
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [invitationToken]);

  const loadCurrentQuestion = useCallback(
    async (signal?: AbortSignal) => {
      if (!invitationToken) {
        setQuestionError('توکن دعوت‌نامه در دسترس نیست.');
        return;
      }
      setIsLoadingQuestion(true);
      setQuestionError(null);
      try {
        const session = candidateSession;
        if (!session) return;
        const question = await fetchCurrentQuestion(invitationToken, session, signal ?? new AbortController().signal);
        if (signal?.aborted) return;
        setCurrentQuestion(question);
        // Resume from the candidate's own persisted selection, if any.
        if (question.selected_option_id !== null) {
          setAnswers((prev) => ({ ...prev, [question.id]: question.selected_option_id! }));
        }
      } catch (error) {
        if (signal?.aborted) return;
        setQuestionError(
          error instanceof Error ? error.message : 'دریافت سؤال ناموفق بود.',
        );
      } finally {
        if (!signal?.aborted) setIsLoadingQuestion(false);
      }
    },
    [invitationToken, candidateSession],
  );

  useEffect(() => {
    if (step !== 'exam') return;
    const controller = new AbortController();
    const timeout = window.setTimeout(
      () => void loadCurrentQuestion(controller.signal),
      0,
    );
    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [step, loadCurrentQuestion]);

  const candidateImageLoader = useCallback(
    (reference: string, signal: AbortSignal) =>
      candidateSession
        ? fetchCandidateQuestionImage(invitationToken, reference, candidateSession, signal)
        : Promise.reject(new Error('Candidate session is unavailable')),
    [invitationToken, candidateSession],
  );

  useEffect(() => {
    if (loginMode !== 'lockout') return;
    const id = window.setInterval(() => {
      setLockSeconds((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);
    return () => window.clearInterval(id);
  }, [loginMode]);

  useEffect(() => {
    if (step !== 'consent' && step !== 'equipment' && step !== 'exam') return;
    if (!candidateSession || !invitationToken) return;
    const heartbeat = () => {
      void heartbeatCandidateAssessment(invitationToken, candidateSession).then((response) => {
        setInternetAvailable(true);
        setInteractionPermitted(response.interaction_permitted);
      }).catch(() => {
        // A failed heartbeat is an Internet signal, reported separately from
        // recording state. Keep ownership during short network interruptions;
        // the server lease expires only after several missed heartbeats.
        setInternetAvailable(false);
      });
    };
    const handleOnline = () => setInternetAvailable(true);
    const handleOffline = () => setInternetAvailable(false);
    window.addEventListener('online', handleOnline);
    window.addEventListener('offline', handleOffline);
    heartbeat();
    const heartbeatId = window.setInterval(heartbeat, 15_000);
    return () => {
      window.clearInterval(heartbeatId);
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('offline', handleOffline);
    };
  }, [step, invitationToken, candidateSession]);

  useEffect(() => {
    if (step !== 'exam' && !(step === 'equipment' && isResuming)) return;
    const id = window.setInterval(() => {
      setExamSecondsLeft((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);

    const handleVis = () => {
      if (document.hidden) {
        setTabExitCount((c) => c + 1);
      }
    };
    const handleCopy = () => {
      setCopyCount((c) => c + 1);
    };
    document.addEventListener('visibilitychange', handleVis);
    document.addEventListener('copy', handleCopy);

    return () => {
      window.clearInterval(id);
      document.removeEventListener('visibilitychange', handleVis);
      document.removeEventListener('copy', handleCopy);
    };
  }, [step, isResuming]);

  const handleLoginModeChange = (mode: CandidateLoginPreview) => {
    if (mode === 'lockout') setLockSeconds(54);
    setLoginMode(mode);
  };

  const handleLoginSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (isValidatingInvitation || !usableInvitation || effectiveInvitationError) {
      showToast(effectiveInvitationError ?? 'در حال بررسی دعوت‌نامه هستیم.', 'error');
      return;
    }
    setIdentityError(null);
    setIsVerifyingIdentity(true);
    void verifyCandidateIdentity({
      token: invitationToken,
      ...(email.trim() ? { email: email.trim() } : {}),
      ...(phone.trim() ? { phone: phone.trim(), phone_region: phoneRegion } : {}),
    })
      .then((result) => {
        if (result.outcome !== 'Verified') {
          setIdentityVerified(false);
          setIdentityError('اطلاعات واردشده با دعوت‌نامه مطابقت ندارد.');
          return;
        }
        setIdentityVerified(true);
        setIdentityError(null);
        const session = candidateSession ?? getCandidateSession(invitationToken);
        return reenterCandidateAssessment(invitationToken, session).then((state) => {
          if (state.session_generation !== null) {
            const updatedSession = {
              ...session,
              session_generation: state.session_generation,
            };
            saveCandidateSession(invitationToken, updatedSession);
            setSessionGenerationOverride({
              token: invitationToken,
              generation: state.session_generation,
            });
          }
          if (state.outcome === 'Session Active') {
            setIdentityVerified(false);
            setIdentityError('این آزمون در مرورگر دیگری فعال است. پس از پایان نشست قبلی دوباره تلاش کنید.');
            return;
          }
          if (state.outcome === 'Terminal') {
            // Terminal outcomes carry no question, answer, or permission. The
            // persisted status (e.g. Interrupted, Timed Out) selects the copy.
            terminalConfirmed.current = true;
            setInteractionPermitted(false);
            setCurrentQuestion(null);
            setTerminalStatus(state.status);
            setStep('terminal');
            return;
          }
          if (state.outcome === 'Resumed') {
            recoveryExpiryCheckStarted.current = false;
            terminalConfirmed.current = false;
            setRecoveryExpiryBlocked(false);
            setCamReady(false);
            setScreenReady(false);
            setIsResuming(true);
            setInteractionPermitted(false);
            // Remaining time comes only from the Backend; it is never reset.
            setExamSecondsLeft(state.remaining_seconds);
            // Internet is reported separately from recording state.
            setInternetAvailable(state.connectivity?.internet_available ?? true);
            if (state.current_question) {
              const question = state.current_question as unknown as CandidateQuestionView;
              setCurrentQuestion(question);
              setCurrentQIdx(Math.max(0, question.position - 1));
              if (question.selected_option_id !== null) {
                setAnswers((previous) => ({ ...previous, [question.id]: question.selected_option_id! }));
              }
            }
            // A reloaded browser must ask for fresh capture permissions and
            // create new MediaStream/MediaRecorder instances before resuming.
            setCamReady(false);
            setScreenReady(false);
            setMicReady(true);
            setStep('equipment');
            return;
          }
          setStep('consent');
        });
      })
      .catch((error: unknown) => {
        setIdentityVerified(false);
        setIdentityError(error instanceof Error ? error.message : 'احراز هویت ناموفق بود.');
      })
      .finally(() => setIsVerifyingIdentity(false));
  };

  const handleConsentSubmit = () => {
    if (
      !consentAgreed ||
      !identityVerified ||
      !usableInvitation ||
      invitationTokenForState !== invitationToken ||
      isSubmittingConsent
    ) {
      return;
    }

    setConsentError(null);
    setIsSubmittingConsent(true);
    void submitCandidateConsent(invitationToken)
      .then(async (response) => {
        if (response.accepted !== true) {
          setConsentError('رضایت‌نامه برای این دعوت‌نامه تأیید نشد.');
          return;
        }
        const session = candidateSession ?? getCandidateSession(invitationToken);
        await prepareCandidateAssessment(invitationToken, session);
        setStep('equipment');
      })
      .catch((error: unknown) => {
        setConsentError(error instanceof Error ? error.message : 'ثبت رضایت‌نامه ناموفق بود.');
      })
      .finally(() => setIsSubmittingConsent(false));

  };

  const startRealSource = async (source: 'webcam' | 'screen') => {
    if (terminalConfirmed.current || !invitationToken || !candidateSession || recorderRefs.current[source]) return;
    const stream = source === 'webcam'
      ? await navigator.mediaDevices.getUserMedia({ video: true, audio: false })
      : await navigator.mediaDevices.getDisplayMedia({ video: true });
    if (terminalConfirmed.current) {
      stream.getTracks().forEach((track) => track.stop());
      return;
    }
    streamRefs.current[source] = stream;
    await initializeCandidateRecording(invitationToken, candidateSession, source);
    if (terminalConfirmed.current) {
      stream.getTracks().forEach((track) => track.stop());
      streamRefs.current[source] = undefined;
      return;
    }
    await startCandidateRecordingSource(invitationToken, candidateSession, source, isResuming);
    if (terminalConfirmed.current) {
      stream.getTracks().forEach((track) => track.stop());
      streamRefs.current[source] = undefined;
      return;
    }
    const mimeType = ['video/webm;codecs=vp8', 'video/webm'].find((type) => MediaRecorder.isTypeSupported(type));
    if (!mimeType) throw new Error('این مرورگر از ضبط ویدیو پشتیبانی نمی‌کند.');
    const recorder = new MediaRecorder(stream, { mimeType });
    recorderRefs.current[source] = recorder;
    chunkRefs.current[source] = 0;
    recorder.ondataavailable = (event) => {
      if (!event.data.size) return;
      const index = chunkRefs.current[source] ?? 0;
      chunkRefs.current[source] = index + 1;
      const upload = (uploadChains.current[source] ?? Promise.resolve())
        .then(() => uploadCandidateRecordingChunk(invitationToken, candidateSession, source, index, event.data))
        .then(() => { if (source === 'webcam') setCamReady(true); else setScreenReady(true); });
      // The chain is awaited later at finalization, so its rejection is
      // handled there. Attaching a no-op handler here keeps the failure from
      // surfacing as an unhandled rejection in the meantime; the promise still
      // rejects for the finalization await.
      const chain = upload.then(() => undefined);
      void chain.catch(() => undefined);
      uploadChains.current[source] = chain;
      void upload.catch(() => {
          recorder.stop();
          showToast('ارسال جریان ضبط انجام نشد.', 'error');
          if (source === 'webcam') setCamReady(false); else setScreenReady(false);
        });
    };
    recorder.onerror = () => {
      if (source === 'webcam') setCamReady(false); else setScreenReady(false);
      showToast('ضبط این منبع آغاز نشد.', 'error');
    };
    stream.getVideoTracks()[0]?.addEventListener('ended', () => {
      if (source === 'webcam') setCamReady(false); else setScreenReady(false);
    });
    recorder.start(1000);
  };

  const handleStartRecordingAndExam = async () => {
    if (terminalConfirmed.current || recoveryExpiryBlocked || recordingBusy || !candidateSession || !invitationToken || !camReady || !screenReady) return;
    setRecordingBusy(true);
    try {
      const start = isResuming ? null : await startCandidateAssessment(invitationToken, candidateSession);
      if (terminalConfirmed.current || recoveryExpiryBlocked) return;
      if (isResuming || start?.outcome === 'Resumed') {
        const recovery = await heartbeatCandidateAssessment(invitationToken, candidateSession);
        if (terminalConfirmed.current || recoveryExpiryBlocked) return;
        if (!recovery.interaction_permitted) {
          throw new Error('بازیابی دوربین و اشتراک صفحه هنوز از سوی سامانه تأیید نشده است.');
        }
        setInteractionPermitted(true);
        setIsResuming(false);
        if (start) {
          setExamSecondsLeft(Math.max(0, Math.ceil((Date.parse(start.deadline_at) - Date.now()) / 1000)));
        }
      } else {
        if (!start) return;
        setExamSecondsLeft(Math.max(0, Math.ceil((Date.parse(start.deadline_at) - Date.now()) / 1000)));
        setInteractionPermitted(true);
      }
      setStep('exam');
    } catch (error) {
      showToast(error instanceof Error ? error.message : 'آزمون هنوز آماده شروع نیست.', 'error');
    } finally { setRecordingBusy(false); }
  };

  const queueAnswerSave = (optionId: number) => {
    if (!interactionAllowed || !candidateSession || !invitationToken) return;
    const requestId = ++latestAnswerRequest.current;
    setIsSavingAnswer(true);
    setAnswerSaveFailed(false);
    answerSaveChain.current = answerSaveChain.current
      .then(() => saveCandidateAnswer(invitationToken, candidateSession, { selected_option_id: optionId }))
      .then(() => {
        if (requestId === latestAnswerRequest.current) setIsSavingAnswer(false);
      })
      .catch(() => {
        if (requestId === latestAnswerRequest.current) {
          setIsSavingAnswer(false);
          setAnswerSaveFailed(true);
          showToast('ذخیره پاسخ انجام نشد.', 'error');
        }
      });
  };

  const handleNextQuestion = async () => {
    if (!interactionAllowed || isNavigating || isSavingAnswer || !candidateSession || !invitationToken) return;
    setIsNavigating(true);
    try {
      await answerSaveChain.current;
      const result = await nextCandidateQuestion(invitationToken, candidateSession);
      setCurrentQIdx(Math.max(0, result.position - 1));
      setCurrentQuestion(result.question as CandidateQuestionView);
      setQuestionError(null);
    } catch (error) {
      showToast(error instanceof Error ? error.message : 'رفتن به سؤال بعدی انجام نشد.', 'error');
    } finally { setIsNavigating(false); }
  };

  const loadReview = async () => {
    if (!interactionAllowed || !candidateSession || !invitationToken) return;
    try { setReview(await getCandidateReview(invitationToken, candidateSession)); }
    catch { showToast('مرور پاسخ‌ها در دسترس نیست.', 'error'); }
  };

  useEffect(() => () => {
    (['webcam', 'screen'] as const).forEach((source) => {
      recorderRefs.current[source]?.stop();
      streamRefs.current[source]?.getTracks().forEach((track) => track.stop());
      recorderRefs.current[source] = undefined;
      streamRefs.current[source] = undefined;
    });
  }, []);

  const finalizeRecordings = async () => {
    const failures: string[] = [];
    for (const source of ['webcam', 'screen'] as const) {
      try {
        const recorder = recorderRefs.current[source];
        if (recorder && recorder.state !== 'inactive') {
          // Stop the recorder and wait for its stop event, which the
          // specification dispatches after the final `dataavailable`. The wait
          // is bounded: a recorder that never fires `stop` must not hang
          // completion, because recording storage is never a prerequisite for
          // submitting the assessment.
          await new Promise<void>((resolve) => {
            const previous = recorder.onstop;
            const timer = window.setTimeout(resolve, 3000);
            recorder.onstop = (event) => {
              window.clearTimeout(timer);
              previous?.call(recorder, event);
              resolve();
            };
            recorder.stop();
          });
        }
        await (uploadChains.current[source] ?? Promise.resolve());
        if (!invitationToken || !candidateSession) throw new Error('missing session');
        await finalizeCandidateRecording(invitationToken, candidateSession, source);
      } catch {
        failures.push(source);
      } finally {
        streamRefs.current[source]?.getTracks().forEach((track) => track.stop());
      }
    }
    if (failures.length) setRecordingFinalizeWarning('ضبط یکی از منابع به‌طور کامل ذخیره نشد.');
  };

  const handleFinishExam = async () => {
    if (completionStarted.current || !interactionAllowed) return;
    completionStarted.current = true;
    setIsSubmittingAssessment(true);
    await answerSaveChain.current;
    if (answerSaveFailed || !interactionAllowed || !candidateSession || !invitationToken) {
      setIsSubmittingAssessment(false);
      showToast('ابتدا پاسخ‌های ذخیره‌نشده را اصلاح کنید.', 'error');
      completionStarted.current = false;
      return;
    }
    // Recording finalization runs before submission: the chunk and finalize
    // endpoints only accept a live attempt, so once the attempt is Submitted
    // the last chunk and the finalize call would both be refused.
    await finalizeRecordings();
    try {
      await submitCandidateAssessment(invitationToken, candidateSession);
    } catch (error) {
      completionStarted.current = false;
      setIsSubmittingAssessment(false);
      showToast(error instanceof Error ? error.message : 'ثبت نهایی آزمون انجام نشد.', 'error');
      return;
    }
    // The candidate never receives the answer key, so no score is computed here.
    // Scoring is the Backend's job; this records the attempt's own observable
    // facts (elapsed time and proctoring counters) for the HR results view.
    const totalDur = examDurationMinutes;
    const elapsedMin = Math.max(1, Math.round((totalDur * 60 - examSecondsLeft) / 60));

    const attempt = submitCandidateAttempt({
      assignmentToken: invitationToken || undefined,
      candidateName: invitation?.exam_name ?? 'داوطلب مهمان',
      templateId: 0,
      durationMinutes: elapsedMin,
      tabExitCount,
      copyCount,
    });
    setSubmittedAttempt(attempt);
    setIsSubmittingAssessment(false);
    setStep('submitted');
  };

  useEffect(() => {
    if (step === 'exam' && examSecondsLeft === 0) {
      const timer = window.setTimeout(() => void handleFinishExam(), 0);
      return () => window.clearTimeout(timer);
    }
    return undefined;
    // Completion is guarded by completionStarted, so the timer cannot duplicate explicit submission.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, examSecondsLeft]);

  useEffect(() => {
    if (step !== 'equipment' || !isResuming || examSecondsLeft !== 0 || recoveryExpiryCheckStarted.current) return;
    recoveryExpiryCheckStarted.current = true;
    setRecoveryExpiryBlocked(true);
    const controller = new AbortController();
    recoveryExpiryAbort.current = controller;
    void validateCandidateInvitation(invitationToken, controller.signal)
      .then((result) => {
        if (controller.signal.aborted || !componentMounted.current) return;
        if (!isBackendTerminalOutcome(result.outcome)) {
          const remaining = secondsUntilBackendDeadline(result.attempt_deadline_at);
          if (remaining === null) return;
          setExamSecondsLeft(remaining);
          recoveryExpiryCheckStarted.current = false;
          setRecoveryExpiryBlocked(false);
          return;
        }
        terminalConfirmed.current = true;
        setInteractionPermitted(false);
        setCurrentQuestion(null);
        setTerminalStatus(result.outcome);
        (['webcam', 'screen'] as const).forEach((source) => {
          const recorder = recorderRefs.current[source];
          if (recorder && recorder.state !== 'inactive') recorder.stop();
          streamRefs.current[source]?.getTracks().forEach((track) => track.stop());
          recorderRefs.current[source] = undefined;
          streamRefs.current[source] = undefined;
        });
        setCamReady(false);
        setScreenReady(false);
        setStep('terminal');
      })
      .catch(() => {
        // Keep the candidate blocked on equipment; do not infer terminal state from a network failure.
      });
    return () => controller.abort();
    // This is a one-shot check for this resumed attempt; it must not poll.
  }, [step, isResuming, examSecondsLeft, invitationToken]);

  const renderStepper = (currentIndex: 1 | 2 | 3 | 4) => {
    const steps = [
      { idx: 1, label: 'احراز هویت' },
      { idx: 2, label: 'رضایت‌نامه' },
      { idx: 3, label: 'بررسی تجهیزات' },
      { idx: 4, label: 'آزمون آنلاین' },
    ];
    return (
      <div className="w-full max-w-3xl mx-auto mb-8">
        <div className="grid grid-cols-4 gap-2 sm:gap-4">
          {steps.map((s) => {
            const done = s.idx < currentIndex;
            const active = s.idx === currentIndex;
            return (
              <div key={s.idx} className="flex flex-col items-center text-center gap-1.5">
                <div
                  className={`w-8 h-8 rounded-full flex items-center justify-center text-[12px] font-bold transition-colors ${
                    done
                      ? 'bg-success text-white'
                      : active
                        ? 'bg-primary text-white ring-4 ring-primary/15'
                        : 'bg-white border border-border-hairline text-text-muted'
                  }`}
                >
                  {done ? (
                    <span className="material-symbols-outlined text-[16px]">check</span>
                  ) : (
                    toFa(s.idx)
                  )}
                </div>
                <span
                  className={`text-[11.5px] font-bold ${
                    active ? 'text-text-main' : done ? 'text-success' : 'text-text-muted'
                  }`}
                >
                  {s.label}
                </span>
              </div>
            );
          })}
        </div>
      </div>
    );
  };

  return (
    <div className="candidate-portal min-h-screen bg-surface text-text-main flex flex-col">
      {/* Top Portal Bar */}
      <header className="candidate-header h-16 bg-surface-card border-b border-border-hairline px-4 sm:px-8 flex items-center justify-between">
        <div className="flex items-center gap-3">
          <Image
            src={okalaLogo}
            alt="اکالا"
            width={76}
            height={48}
            priority
            className="candidate-brand-logo"
          />
          <div>
            <span className="text-[14.5px] font-extrabold text-text-main block leading-tight">
              پورتال آزمون آنلاین اکالا
            </span>
            <span className="text-[11px] text-text-muted">
              {examTitle}
            </span>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          {step === 'exam' && (
            <div className="px-3.5 py-1.5 rounded-xl bg-primary-light border border-primary/20 text-primary font-extrabold text-[14px] tabular-nums flex items-center gap-1.5">
              <span className="material-symbols-outlined text-[18px]">timer</span>
              <span>{formatTimeCountdownFa(examSecondsLeft)}</span>
            </div>
          )}
          <button
            type="button"
            onClick={() => navigate('hr-exam', { hrExamSection: 'candidates' })}
            className="h-9 px-3 rounded-lg border border-border-hairline bg-surface hover:bg-white text-[12px] font-semibold text-text-secondary whitespace-nowrap"
          >
            خروج به پنل HR
          </button>
        </div>
      </header>

      <main className="candidate-main flex-1 w-full max-w-4xl mx-auto px-4 sm:px-6 py-8">
        {/* STEP 1: CANDIDATE LOGIN (8 States) */}
        {step === 'login' && (
          <div className="space-y-5 max-w-lg mx-auto">
            {renderStepper(1)}
            {/* 8-State Preview Bar */}
            <div className="bg-surface-card border border-border-hairline rounded-2xl p-2.5 shadow-xs space-y-2">
              <p className="text-[11px] font-bold text-text-muted px-1">
                پیش‌نمایش ۸ وضعیت ورود داوطلب:
              </p>
              <div className="flex flex-wrap gap-1">
                {(
                  [
                    { id: 'both', label: 'موبایل + ایمیل' },
                    { id: 'phone_only', label: 'فقط موبایل' },
                    { id: 'email_only', label: 'فقط ایمیل' },
                    { id: 'validation_error', label: 'خطای اعتبارسنجی' },
                    { id: 'lockout', label: 'مسدودی ۵۴ ثانیه' },
                    { id: 'expired', label: 'منقضی‌شده' },
                    { id: 'cancelled', label: 'لغوشده' },
                    { id: 'unsupported_browser', label: 'مرورگر نامعتبر' },
                  ] as const
                ).map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => handleLoginModeChange(m.id)}
                    className={`px-2 py-1 rounded-lg text-[11px] font-semibold transition-colors ${
                      loginMode === m.id
                        ? 'candidate-preview-active text-white'
                        : 'bg-surface text-text-secondary hover:text-text-main'
                    }`}
                  >
                    {m.label}
                  </button>
                ))}
              </div>
            </div>

            <div className="bg-surface-card rounded-[20px] border border-border-hairline shadow-lg p-6 sm:p-8">
              {loginMode === 'expired' ? (
                <div className="text-center py-6 space-y-4">
                  <div className="w-16 h-16 rounded-2xl bg-warning-light text-warning flex items-center justify-center mx-auto">
                    <span className="material-symbols-outlined text-[34px]">link_off</span>
                  </div>
                  <h2 className="text-[20px] font-extrabold text-text-main">
                    لینک دعوت آزمون منقضی شده است
                  </h2>
                  <p className="text-[13px] text-text-secondary leading-relaxed">
                    مهلت اعتبار لینک اختصاصی شما به پایان رسیده است. لطفاً برای دریافت لینک جدید با واحد جذب منابع انسانی اکالا تماس بگیرید.
                  </p>
                </div>
              ) : loginMode === 'cancelled' ? (
                <div className="text-center py-6 space-y-4">
                  <div className="w-16 h-16 rounded-2xl candidate-state-error text-error flex items-center justify-center mx-auto">
                    <span className="material-symbols-outlined text-[34px]">block</span>
                  </div>
                  <h2 className="text-[20px] font-extrabold text-text-main">
                    این آزمون لغو شده است
                  </h2>
                  <p className="text-[13px] text-text-secondary leading-relaxed">
                    نشست ارزیابی توسط کارشناس منابع انسانی لغو گردیده و امکان ورود مجدد با این توکن وجود ندارد.
                  </p>
                </div>
              ) : loginMode === 'unsupported_browser' ? (
                <div className="text-center py-6 space-y-4">
                  <div className="w-16 h-16 rounded-2xl bg-info-light text-info flex items-center justify-center mx-auto">
                    <span className="material-symbols-outlined text-[34px]">browser_not_supported</span>
                  </div>
                  <h2 className="text-[20px] font-extrabold text-text-main">
                    مرورگر فعلی پشتیبانی نمی‌شود
                  </h2>
                  <p className="text-[13px] text-text-secondary leading-relaxed">
                    برای دسترسی به وب‌کم، میکروفون و اشتراک‌گذاری صفحه، لطفاً از آخرین نسخه Google Chrome یا Microsoft Edge روی دسکتاپ استفاده نمایید.
                  </p>
                </div>
              ) : (
                <>
                  <div className="text-center mb-6">
                    <span
                      className={`inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-[11.5px] font-bold mb-3 ${
                        invitationProblem
                          ? 'candidate-state-error border border-error/25 text-error'
                          : 'bg-primary-light text-primary'
                      }`}
                    >
                      <span className="material-symbols-outlined text-[15px]">
                        {invitationProblem ? 'error' : 'verified_user'}
                      </span>
                      {invitationProblem
                        ? 'دعوت‌نامه معتبر نیست'
                        : `دعوت‌نامه معتبر: ${invitation?.exam_name ?? 'داوطلب گرامی'}`}
                      دعوت‌نامه معتبر
                    </span>
                    <h1 className="text-[22px] font-extrabold text-text-main mb-1">
                      ورود به آزمون تخصصی اکالا
                    </h1>
                    <p className="text-[13px] text-text-secondary">
                      {examTitle} • مدت زمان:{' '}
                      {toFa(examDurationMinutes)}{' '}
                      دقیقه
                    </p>
                  </div>

                  {invitationProblem && (
                    <div
                      className="candidate-state-error mb-5 border border-error/25 rounded-xl p-3.5 text-[12.5px] text-error font-medium"
                      role="alert"
                    >
                      {invitationProblem} برای دریافت دعوت‌نامه معتبر با منابع انسانی تماس بگیرید.
                    </div>
                  )}

                  {loginMode === 'lockout' && lockSeconds > 0 && (
                    <div className="candidate-state-warning mb-5 border border-warning/30 rounded-xl p-3.5 text-[12.5px] flex items-center justify-between">
                      <span>تلاش ناموفق بیش از حد؛ زمان انتظار:</span>
                      <span className="font-extrabold text-primary tabular-nums">
                        {formatTimeCountdownFa(lockSeconds)}
                      </span>
                    </div>
                  )}

                  {loginMode === 'validation_error' && (
                    <div className="candidate-state-error mb-5 border border-error/25 rounded-xl p-3.5 text-[12.5px] text-error font-medium">
                      شماره همراه یا ایمیل وارد شده با اطلاعات ثبت‌شده در دعوت‌نامه مطابقت ندارد.
                    </div>
                  )}

                  {effectiveInvitationError && (
                    <div className="candidate-state-error mb-5 border border-error/25 rounded-xl p-3.5 text-[12.5px] text-error font-medium">
                      {effectiveInvitationError}
                    </div>
                  )}

                  {identityError && (
                    <div className="candidate-state-error mb-5 border border-error/25 rounded-xl p-3.5 text-[12.5px] text-error font-medium">
                      {identityError}
                    </div>
                  )}

                  <form onSubmit={handleLoginSubmit} className="space-y-4">
                    {loginMode !== 'email_only' && (
                      <div>
                        <label className="block text-[12.5px] font-semibold text-text-main mb-1.5">
                          شماره تلفن همراه
                        </label>
                        <input
                          type="tel"
                          dir="ltr"
                          value={phone}
                          onChange={(e) => setPhone(e.target.value)}
                          className="w-full h-11 px-4 rounded-xl border border-border-hairline bg-surface text-left font-mono text-[14px] focus:bg-white focus:outline-none focus:border-primary"
                        />
                      </div>
                    )}

                    {loginMode !== 'phone_only' && (
                      <div>
                        <label className="block text-[12.5px] font-semibold text-text-main mb-1.5">
                          آدرس ایمیل
                        </label>
                        <input
                          type="email"
                          dir="ltr"
                          value={email}
                          onChange={(e) => setEmail(e.target.value)}
                          className="w-full h-11 px-4 rounded-xl border border-border-hairline bg-surface text-left font-mono text-[14px] focus:bg-white focus:outline-none focus:border-primary"
                        />
                      </div>
                    )}

                    <button
                      type="submit"
                      disabled={isValidatingInvitation || isVerifyingIdentity || !usableInvitation || Boolean(effectiveInvitationError) || (loginMode === 'lockout' && lockSeconds > 0)}
                      className="w-full h-11 rounded-xl bg-primary hover:bg-primary-hover text-white font-bold text-[14px] shadow-sm transition-colors disabled:opacity-50"
                    >
                      تأیید و ورود به مرحله بعد
                    </button>
                  </form>
                </>
              )}
            </div>
          </div>
        )}

        {/* STEP 2: CONSENT */}
        {step === 'consent' && (
          <div>
            {renderStepper(2)}
            <div className="bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-6 sm:p-8 space-y-6">
              <div className="text-center max-w-xl mx-auto">
                <h1 className="text-[22px] font-extrabold text-text-main mb-1.5">
                  رضایت‌نامه شرکت در آزمون و نظارت هوشمند
                </h1>
                <p className="text-[13px] text-text-secondary">
                  لطفاً پیش از بررسی تجهیزات و شروع آزمون، موارد زیر را با دقت مطالعه و تأیید فرمایید.
                </p>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <div className="bg-surface rounded-2xl p-5 border border-border-hairline space-y-3">
                  <div className="flex items-center gap-2 text-primary font-bold text-[14px]">
                    <span className="material-symbols-outlined text-[20px]">visibility</span>
                    <span>موارد تحت پایش در طول آزمون</span>
                  </div>
                  <ul className="text-[12.5px] text-text-secondary space-y-2 list-disc pr-5 leading-relaxed">
                    <li>ثبت تصویر وب‌کم و صدای محیط جهت تأیید اصالت شرکت‌کننده</li>
                    <li>اشتراک‌گذاری صفحه نمایش (Screen Share) در طول جلسه</li>
                  </ul>
                </div>

                <div className="bg-surface rounded-2xl p-5 border border-border-hairline space-y-3">
                  <div className="flex items-center gap-2 text-text-main font-bold text-[14px]">
                    <span className="material-symbols-outlined text-[20px]">rule</span>
                    <span>شرایط و قوانین جلسه ارزیابی</span>
                  </div>
                  <ul className="text-[12.5px] text-text-secondary space-y-2 list-disc pr-5 leading-relaxed">
                    <li>حضور فردی در محیط آرام و بدون حضور شخص ثالث</li>
                    <li>در صورت قطع موقت اینترنت، تا بازه مجاز امکان ورود مجدد وجود دارد</li>
                  </ul>
                </div>
              </div>

              <div className="bg-info-light/80 border border-info/25 rounded-xl p-4 flex items-start gap-3 text-[12.5px] text-text-main">
                <span className="material-symbols-outlined text-info text-[20px] shrink-0 mt-0.5">
                  shield_lock
                </span>
                <span>
                  اطمینان از حفظ حریم خصوصی: داده‌های تصویری شما صرفاً جهت ارزیابی همین فرصت شغلی در زیرساخت امن اکالا نگهداری شده و پس از اتمام فرآیند استخدام به‌صورت خودکار پاک‌سازی می‌شوند.
                </span>
              </div>

              <label className="flex items-center gap-3 p-4 rounded-xl border border-border-hairline bg-surface cursor-pointer">
                <input
                  type="checkbox"
                  checked={consentAgreed}
                  onChange={(e) => setConsentAgreed(e.target.checked)}
                  className="w-4 h-4 accent-primary"
                />
                <span className="text-[13px] font-bold text-text-main">
                  تمامی شرایط نظارتی و قوانین فوق را مطالعه کرده و با شروع آزمون موافقم.
                </span>
              </label>

              {consentError && (
                <div className="candidate-state-error border border-error/25 rounded-xl p-3.5 text-[12.5px] text-error font-medium">
                  {consentError}
                </div>
              )}

              <div className="flex items-center justify-between pt-2">
                <button
                  type="button"
                  onClick={() => setStep('login')}
                  className="h-11 px-5 rounded-xl border border-border-hairline text-text-secondary font-semibold text-[13px]"
                >
                  بازگشت
                </button>
                <button
                  type="button"
                  disabled={
                    !consentAgreed ||
                    !identityVerified ||
                    !usableInvitation ||
                    invitationTokenForState !== invitationToken ||
                    isSubmittingConsent
                  }
                  onClick={handleConsentSubmit}
                  className="h-11 px-6 rounded-xl bg-primary hover:bg-primary-hover text-white font-bold text-[13.5px] disabled:opacity-50"
                >
                  موافقم و ادامه می‌دهم
                </button>
              </div>
            </div>
          </div>
        )}

        {/* STEP 3: EQUIPMENT CHECK */}
        {step === 'equipment' && (
          <div>
            {renderStepper(3)}
            <div className="bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-6 sm:p-8 space-y-6 max-w-2xl mx-auto">
              <div className="text-center">
                <h1 className="text-[21px] font-extrabold text-text-main mb-1">
                  بررسی آمادگی تجهیزات و دسترسی مرورگر
                </h1>
                <p className="text-[13px] text-text-secondary">
                  پیش از آغاز شمارش معکوس، وضعیت دوربین، میکروفون و اشتراک صفحه را تأیید کنید.
                </p>
              </div>

              <div className="space-y-3">
                {[
                  {
                    label: 'دسترسی به وب‌کم (Webcam)',
                    ready: camReady,
                    toggle: () => void startRealSource('webcam'),
                    icon: 'videocam',
                  },
                  {
                    label: 'دسترسی به میکروفون (Microphone)',
                    ready: micReady,
                    toggle: () => setMicReady((v) => !v),
                    icon: 'mic',
                  },
                  {
                    label: 'تأیید اشتراک‌گذاری صفحه نمایش (Screen Share)',
                    ready: screenReady,
                    toggle: () => void startRealSource('screen'),
                    icon: 'screen_share',
                  },
                ].map((item) => (
                  <div
                    key={item.label}
                    className="p-4 rounded-xl border border-border-hairline bg-surface flex items-center justify-between gap-3"
                  >
                    <div className="flex items-center gap-3">
                      <span className="material-symbols-outlined text-[22px] text-text-main">
                        {item.icon}
                      </span>
                      <span className="text-[13.5px] font-bold text-text-main">{item.label}</span>
                    </div>
                    <button
                      type="button"
                      onClick={item.toggle}
                      className={`h-8 px-3 rounded-lg text-[12px] font-bold transition-colors ${
                        item.ready
                          ? 'bg-success-light text-success'
                          : 'bg-white border border-border-hairline text-text-main hover:border-primary'
                      }`}
                    >
                      {item.ready ? 'تأیید شده ✓' : 'تست و فعال‌سازی'}
                    </button>
                  </div>
                ))}
              </div>

              <div className="flex items-center justify-between pt-2">
                <button
                  type="button"
                  onClick={() => {
                    void Promise.all([startRealSource('webcam'), startRealSource('screen')]);
                    showToast('تمامی تجهیزات آماده شروع آزمون هستند.', 'success');
                  }}
                  className="h-10 px-4 rounded-xl bg-info-light text-info font-bold text-[12.5px]"
                >
                  تأیید خودکار همه موارد
                </button>
                <button
                  type="button"
                  disabled={!camReady || !micReady || !screenReady}
                  onClick={() => void handleStartRecordingAndExam()}
                  className="h-11 px-6 rounded-xl bg-primary hover:bg-primary-hover text-white font-bold text-[13.5px] disabled:opacity-50"
                >
                  شروع رسمی آزمون
                </button>
              </div>
            </div>
          </div>
        )}

        {/* STEP 4: TIMED EXAM RUNNER */}
        {step === 'exam' && (
          <div>
            {renderStepper(4)}
            <div className="candidate-exam-card bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-6 sm:p-8 space-y-6">
              <div className="flex flex-wrap items-center justify-between gap-2 pb-4 border-b border-border-hairline">
                <span className="text-[13px] font-bold text-primary">
                  سؤال {toFa(currentQIdx + 1)}
                </span>
                <div className="flex items-center gap-2 text-[12px] text-text-muted">
                  <span className="inline-flex items-center gap-1 text-success font-bold">
                    <span className="w-2 h-2 rounded-full bg-success animate-pulse" />
                    پایش فعال است
                  </span>
                  <span>•</span>
                  <span className="tabular-nums">خروج تب: {toFa(tabExitCount)}</span>
                </div>
              </div>

              {/* Persistent three-signal status area: Internet, webcam and screen
                  sharing are reported separately. Interaction stays disabled
                  until all three are healthy and the Backend confirms. */}
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2" role="status" aria-live="polite">
                {[
                  { key: 'internet', label: 'اینترنت', healthy: internetAvailable, icon: 'wifi' },
                  { key: 'webcam', label: 'وب‌کم', healthy: camReady, icon: 'videocam' },
                  { key: 'screen', label: 'اشتراک صفحه', healthy: screenReady, icon: 'screen_share' },
                ].map((signal) => (
                  <div
                    key={signal.key}
                    className={`flex items-center justify-between gap-2 rounded-xl border px-3 py-2 text-[12px] font-bold ${
                      signal.healthy
                        ? 'border-success/30 bg-success-light text-success'
                        : 'border-error/30 bg-error-light text-error'
                    }`}
                  >
                    <span className="inline-flex items-center gap-1.5">
                      <span className="material-symbols-outlined text-[16px]">{signal.icon}</span>
                      {signal.label}
                    </span>
                    <span>{signal.healthy ? 'سالم' : 'قطع'}</span>
                  </div>
                ))}
              </div>

              {!interactionAllowed && (
                <div
                  role="alert"
                  className="rounded-xl border border-warning/30 bg-warning-light px-4 py-3 text-[12.5px] font-bold text-warning"
                >
                  آزمون موقتاً متوقف است. تعامل با سؤال تا سالم‌شدن اینترنت، وب‌کم و اشتراک صفحه و تأیید سامانه غیرفعال است.
                </div>
              )}

              {isLoadingQuestion && (
                <p className="text-[13px] text-text-muted" role="status" aria-live="polite">
                  در حال دریافت سؤال...
                </p>
              )}

              {!isLoadingQuestion && questionError && (
                <div role="alert" className="space-y-2">
                  <p className="text-[13px] text-danger">{questionError}</p>
                  <button
                    type="button"
                    onClick={() => void loadCurrentQuestion()}
                    className="h-9 px-4 rounded-xl border border-border-hairline text-[12.5px] font-semibold text-text-secondary"
                  >
                    تلاش دوباره
                  </button>
                </div>
              )}

              {!isLoadingQuestion && !questionError && currentQuestion && (
                <div className="space-y-4">
                  <p className="candidate-question-prompt text-[15.5px] font-bold text-text-main leading-relaxed">
                    {currentQuestion.question_text}
                  </p>

                  {/* The image is fetched with the invitation token in the body,
                      never as a public URL, and only while the attempt runs. */}
                  {currentQuestion.image_reference && (
                    <div className="candidate-question-image">
                      <AuthenticatedQuestionImage
                        imageReference={currentQuestion.image_reference}
                        load={candidateImageLoader}
                        alt="تصویر سؤال"
                        className="candidate-question-image__img"
                      />
                    </div>
                  )}

                  <div className="space-y-2.5 pt-2">
                    {currentQuestion.options.map((option) => {
                      const selected = answers[currentQuestion.id] === option.id;
                      return (
                        <button
                          key={option.id}
                          type="button"
                          disabled={!interactionAllowed || isSubmittingAssessment}
                          onClick={() =>
                            (() => {
                              setAnswers((prev) => ({ ...prev, [currentQuestion.id]: option.id }));
                              queueAnswerSave(option.id);
                            })()
                          }
                          className={`candidate-answer-option w-full text-right p-4 rounded-xl border transition-all flex items-center gap-3 text-[13.5px] ${
                            selected
                              ? 'bg-primary-light/50 border-primary font-bold text-text-main'
                              : 'bg-surface border-border-hairline hover:bg-white text-text-secondary'
                          }`}
                        >
                          <span
                            className={`w-4 h-4 rounded-full border-2 shrink-0 ${
                              selected ? 'border-primary bg-primary' : 'border-text-muted'
                            }`}
                          />
                          <span>{option.option_text}</span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              <div className="flex items-center justify-between pt-4 border-t border-border-hairline">
                <button
                  type="button"
                  disabled={!interactionAllowed || currentQIdx === 0}
                  onClick={() => setCurrentQIdx((i) => Math.max(0, i - 1))}
                  className="h-10 px-4 rounded-xl border border-border-hairline text-text-secondary font-semibold text-[13px] disabled:opacity-40"
                >
                  سؤال قبلی
                </button>

                <button
                  type="button"
                  disabled={!interactionAllowed || isNavigating || isSavingAnswer || isSubmittingAssessment}
                  onClick={() => void handleNextQuestion()}
                  className="h-10 px-4 rounded-xl border border-primary text-primary font-semibold text-[13px] disabled:opacity-40"
                >
                  سؤال بعدی
                </button>

                <button
                  type="button"
                  onClick={handleFinishExam}
                  disabled={!interactionAllowed || isLoadingQuestion || isSavingAnswer || isSubmittingAssessment}
                  className="h-10 px-6 rounded-xl bg-success hover:bg-success/90 text-white font-bold text-[13.5px] shadow-sm disabled:opacity-40"
                >
                  ثبت قطعی و اتمام آزمون
                </button>
              </div>
              <button type="button" onClick={() => void loadReview()} className="text-[12px] text-primary font-semibold">
                مرور پاسخ‌های ثبت‌شده
              </button>
              {review && <p className="text-[12px] text-text-secondary">{review.answered_questions} پاسخ ثبت شده، {review.unanswered_questions} بدون پاسخ</p>}
            </div>
          </div>
        )}

        {step === 'terminal' && (
          <div className="max-w-lg mx-auto bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-8 text-center space-y-4">
            <h2 className="text-[22px] font-extrabold text-text-main">{terminalCopy.title}</h2>
            <p className="text-[13.5px] text-text-secondary leading-relaxed">
              {terminalCopy.description}
            </p>
          </div>
        )}

        {/* STEP 5: SUBMITTED CONFIRMATION */}
        {step === 'submitted' && (
          <div className="max-w-lg mx-auto bg-surface-card rounded-[20px] border border-border-hairline shadow-sm p-8 text-center space-y-4">
            <div className="w-16 h-16 rounded-2xl bg-success-light text-success flex items-center justify-center mx-auto">
              <span className="material-symbols-outlined text-[36px]">task_alt</span>
            </div>
            <h2 className="text-[22px] font-extrabold text-text-main">
              پاسخنامه شما با موفقیت ثبت شد
            </h2>
            <p className="text-[13.5px] text-text-secondary leading-relaxed">
              کد پیگیری نشست: <strong className="font-mono text-text-main">{submittedAttempt?.id}</strong>
              <br />
              نتیجه و گزارش نظارتی شما هم‌اکنون در پنل نتایج منابع انسانی در دسترس است.
            </p>
            {recordingFinalizeWarning && (
              <p className="text-[12.5px] text-warning font-semibold">{recordingFinalizeWarning}</p>
            )}
            <div className="pt-2 flex flex-wrap justify-center gap-3">
              <button
                type="button"
                onClick={() => navigate('hr-exam', { hrExamSection: 'results' })}
                className="h-10 px-5 rounded-xl bg-primary text-white text-[13px] font-bold"
              >
                مشاهده در بخش نتایج HR
              </button>
              <button
                type="button"
                onClick={() => setStep('login')}
                className="h-10 px-4 rounded-xl border border-border-hairline text-text-secondary text-[13px] font-semibold"
              >
                شروع مجدد پورتال داوطلب
              </button>
            </div>
          </div>
        )}
      </main>
    </div>
  );
};
