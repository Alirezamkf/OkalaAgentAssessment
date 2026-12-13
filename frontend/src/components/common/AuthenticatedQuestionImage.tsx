import React, { useEffect, useState } from 'react';

/**
 * Renders a question image that can only be read through an authenticated
 * request.
 *
 * Both question-image routes require a credential (a staff bearer token for HR,
 * an invitation token for a candidate), so a plain `<img src="/api/v1/...">`
 * cannot work: the browser would send no credential. This component fetches the
 * bytes through the caller-supplied loader, turns the Blob into an object URL,
 * and revokes that URL on unmount or when the reference changes.
 *
 * A missing or refused image renders a quiet inline notice instead of a broken
 * image icon, because the Backend reports "missing" and "not yours" identically
 * and the UI must not imply which one happened.
 */

export interface AuthenticatedQuestionImageProps {
  /** Opaque Backend image reference. `null` renders nothing. */
  imageReference: string | null;
  /** Loads the bytes. Must be stable enough not to re-fetch on every render. */
  load: (reference: string, signal: AbortSignal) => Promise<Blob>;
  alt: string;
  className?: string;
  /** Shown while the bytes are being fetched. */
  loadingLabel?: string;
  /** Shown when the image cannot be loaded. */
  unavailableLabel?: string;
}

export const AuthenticatedQuestionImage: React.FC<AuthenticatedQuestionImageProps> = ({
  imageReference,
  load,
  alt,
  className,
  loadingLabel = 'در حال دریافت تصویر...',
  unavailableLabel = 'تصویر این سؤال در دسترس نیست.',
}) => {
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!imageReference) {
      // Deferred for the same reason as the fetch below: no setState during the
      // effect body. The component renders nothing without a reference anyway.
      const reset = window.setTimeout(() => {
        setObjectUrl(null);
        setFailed(false);
        setIsLoading(false);
      }, 0);
      return () => window.clearTimeout(reset);
    }

    const controller = new AbortController();
    let createdUrl: string | null = null;
    let cancelled = false;

    // Deferred so the loading state is not set synchronously inside the effect.
    const timeout = window.setTimeout(() => {
      setIsLoading(true);
      setFailed(false);
      setObjectUrl(null);

      load(imageReference, controller.signal)
        .then((blob) => {
          if (cancelled) return;
          createdUrl = URL.createObjectURL(blob);
          setObjectUrl(createdUrl);
        })
        .catch(() => {
          if (cancelled) return;
          setFailed(true);
        })
        .finally(() => {
          if (cancelled) return;
          setIsLoading(false);
        });
    }, 0);

    return () => {
      cancelled = true;
      window.clearTimeout(timeout);
      controller.abort();
      if (createdUrl) URL.revokeObjectURL(createdUrl);
    };
  }, [imageReference, load]);

  if (!imageReference) return null;

  if (isLoading) {
    return (
      <p className="question-image-state" role="status" aria-live="polite">
        {loadingLabel}
      </p>
    );
  }

  if (failed || !objectUrl) {
    return (
      <p className="question-image-state question-image-state--error" role="alert">
        {unavailableLabel}
      </p>
    );
  }

  return <img src={objectUrl} alt={alt} className={className} />;
};
