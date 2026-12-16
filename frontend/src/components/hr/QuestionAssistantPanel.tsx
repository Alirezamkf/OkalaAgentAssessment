import React, { useEffect, useRef, useState } from 'react';
import {
  QuestionAssistantError,
  sendQuestionAssistantMessage,
  type QuestionAssistantTurn,
} from '../../services/questionAssistant';
import '../../styles/hr/questionAssistant.css';

/** The exact out-of-scope guardrail response defined by the product spec. */
const GUARDRAIL_RESPONSE = 'سؤال نامرتبط';

/** History limits mirrored from the Backend schema so the UI fails softly. */
const MAX_HISTORY_MESSAGES = 24;
const MAX_MESSAGE_LENGTH = 8000;

interface ChatMessage {
  id: string;
  sender: 'user' | 'assistant';
  text: string;
  isGuardrailRefusal?: boolean;
  /** Local-only messages (welcome, errors, notices) are never sent back. */
  excludeFromHistory?: boolean;
}

const initialMessages: ChatMessage[] = [
  {
    id: 'init-1',
    sender: 'assistant',
    text:
      'سلام! من دستیار طراحی سؤالات ارزیابی هستم. می‌توانم سؤال جدید بسازم، گزینه‌ها را پیشنهاد کنم، سؤال‌های موجود را بازنویسی کنم یا سطح دشواری و لحن آن‌ها را تنظیم کنم. هر متن مفید را خودتان در فرم سؤال کپی کنید.',
    excludeFromHistory: true,
  },
];

function chatErrorMessage(error: unknown): string {
  if (!(error instanceof QuestionAssistantError)) {
    return 'ارتباط با دستیار برقرار نشد. لطفاً دوباره تلاش کنید.';
  }
  switch (error.kind) {
    case 'authentication':
      return 'نشست شما معتبر نیست. لطفاً دوباره وارد سامانه شوید.';
    case 'invalid-request':
      return 'پیام ارسال‌شده معتبر نیست یا گفت‌وگو بیش از حد طولانی شده است.';
    case 'timeout':
      return 'پاسخ‌گویی بیش از حد طول کشید. لطفاً دوباره تلاش کنید.';
    case 'network':
      return 'ارتباط با سرور برقرار نشد. وضعیت شبکه را بررسی کنید.';
    case 'service':
      return 'دستیار هوشمند فعلاً قادر به پاسخ‌گویی نیست. لطفاً دوباره تلاش کنید.';
  }
}

/**
 * Conversational HR question-design assistant, embedded inside the existing
 * question creation/editing modal of the exam templates page.
 *
 * The conversation lives only in this component's state: it is sent with every
 * request and is cleared when the modal unmounts (the parent renders this
 * component only while the question modal is open). Suggestions are text only;
 * this component never writes to the question form.
 */
export const QuestionAssistantPanel: React.FC = () => {
  const [messages, setMessages] = useState<ChatMessage[]>(initialMessages);
  const [chatInput, setChatInput] = useState('');
  const [isSendingChat, setIsSendingChat] = useState(false);
  const sendingChatRef = useRef(false);
  const nextChatMessageId = useRef(1);
  const logRef = useRef<HTMLDivElement | null>(null);

  // Keep the newest message visible as the conversation grows.
  useEffect(() => {
    const log = logRef.current;
    if (log) log.scrollTop = log.scrollHeight;
  }, [messages, isSendingChat]);

  const handleSend = async () => {
    const text = chatInput.trim();
    if (!text || sendingChatRef.current) return;
    if (text.length > MAX_MESSAGE_LENGTH) {
      setMessages((prev) => [
        ...prev,
        {
          id: 'e-' + nextChatMessageId.current++,
          sender: 'assistant',
          text: 'پیام بیش از حد طولانی است. لطفاً پیام را کوتاه‌تر کنید.',
          excludeFromHistory: true,
        },
      ]);
      return;
    }

    sendingChatRef.current = true;
    setIsSendingChat(true);
    const userMessage: ChatMessage = {
      id: 'u-' + nextChatMessageId.current++,
      sender: 'user',
      text,
    };
    setChatInput('');
    const nextMessages = [...messages, userMessage];
    setMessages(nextMessages);

    try {
      // Conversation history travels with the request; nothing is stored.
      const history: QuestionAssistantTurn[] = nextMessages
        .filter((message) => !message.excludeFromHistory)
        .map((message) => ({
          role: message.sender,
          content: message.text,
        }));
      const answer = await sendQuestionAssistantMessage(history);
      setMessages((prev) => [
        ...prev,
        {
          id: 'a-' + nextChatMessageId.current++,
          sender: 'assistant',
          text: answer,
          isGuardrailRefusal: answer.trim() === GUARDRAIL_RESPONSE,
        },
      ]);
    } catch (error) {
      setMessages((prev) => [
        ...prev,
        {
          id: 'a-' + nextChatMessageId.current++,
          sender: 'assistant',
          text: chatErrorMessage(error),
          excludeFromHistory: true,
        },
      ]);
    } finally {
      sendingChatRef.current = false;
      setIsSendingChat(false);
    }
  };

  return (
    <section className="qa-panel" aria-label="دستیار طراحی سؤال">
      <div className="qa-panel__header">
        <div className="qa-panel__brand">
          <div className="qa-panel__icon-box">
            <span className="material-symbols-outlined qa-panel__icon">psychology</span>
          </div>
          <div>
            <h4 className="qa-panel__title">دستیار طراحی سؤال</h4>
            <p className="qa-panel__description">
              تولید، بازنویسی و بهبود سؤال. پاسخ‌ها فقط پیشنهاد متنی هستند؛ کپی را خودتان در فرم انجام دهید.
            </p>
          </div>
        </div>
        <span className="qa-panel__badge">
          <span className="material-symbols-outlined qa-panel__badge-icon">policy</span>
          فقط پیشنهاد متنی
        </span>
      </div>

      <div ref={logRef} className="qa-panel__chat-log" aria-busy={isSendingChat}>
        {messages.map((msg) => (
          <div
            key={msg.id}
            className={`qa-panel__chat-message ${
              msg.sender === 'user' ? 'qa-panel__chat-message--user' : 'qa-panel__chat-message--assistant'
            }`}
          >
            <div
              className={`qa-panel__chat-bubble ${
                msg.sender === 'user'
                  ? 'qa-panel__chat-bubble--user'
                  : msg.isGuardrailRefusal
                    ? 'qa-panel__chat-bubble--refusal'
                    : 'qa-panel__chat-bubble--assistant'
              }`}
            >
              {msg.text}
            </div>
          </div>
        ))}
        {isSendingChat && (
          <div className="qa-panel__chat-message qa-panel__chat-message--assistant" aria-live="polite">
            <div className="qa-panel__chat-bubble qa-panel__chat-bubble--assistant">
              در حال دریافت پاسخ...
            </div>
          </div>
        )}
      </div>

      {/* History size guard: warn softly before the Backend rejects an oversized conversation. */}
      {messages.filter((message) => !message.excludeFromHistory).length >= MAX_HISTORY_MESSAGES &&
        !isSendingChat && (
        <p className="qa-panel__limit-notice" role="status">
          گفت‌وگو به بیشترین طول مجاز رسیده است. با بستن پنجره سؤال، گفت‌وگوی تازه‌ای آغاز می‌شود.
        </p>
      )}

      <form
        className="qa-panel__chat-form"
        onSubmit={(event) => {
          event.preventDefault();
          void handleSend();
        }}
      >
        <input
          type="text"
          value={chatInput}
          onChange={(event) => setChatInput(event.target.value)}
          maxLength={MAX_MESSAGE_LENGTH}
          placeholder="مثلاً: یک سؤال منطقی سخت با چهار گزینه بساز..."
          className="qa-panel__chat-input"
          disabled={isSendingChat}
        />
        <button
          type="submit"
          disabled={isSendingChat || !chatInput.trim()}
          className="qa-panel__chat-submit"
        >
          <span className="material-symbols-outlined qa-panel__chat-submit-icon">send</span>
          <span>ارسال</span>
        </button>
      </form>
    </section>
  );
};