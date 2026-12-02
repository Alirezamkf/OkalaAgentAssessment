import React, { useState } from 'react';

interface AvatarImgProps {
  src?: string;
  alt: string;
  initials: string;
  className?: string;
  fallbackClassName?: string;
}

export const AvatarImg: React.FC<AvatarImgProps> = ({
  src,
  alt,
  initials,
  className = '',
  fallbackClassName = '',
}) => {
  const [failed, setFailed] = useState(false);

  if (!src || failed) {
    return (
      <div className={`common-avatar__fallback ${fallbackClassName}`} title={alt}>
        {initials}
      </div>
    );
  }

  return (
    <img
      src={src}
      alt={alt}
      referrerPolicy="no-referrer"
      onError={() => setFailed(true)}
      className={`common-avatar__image ${className}`}
    />
  );
};
