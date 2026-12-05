import { comparisonWords } from "./comparison-content";
import "@/styles/animation-lab/svg-orbital.css";

export default function SvgOrbitalAnimation({
  palette = "okala",
  words = comparisonWords,
}: {
  palette?: "okala" | "management";
  words?: readonly string[];
}) {
  return (
    <div
      className={`svg-orbital${palette === "management" ? " svg-orbital--management" : ""}`}
      aria-hidden="true"
    >
      <svg
        className="svg-orbital__rings"
        viewBox="0 0 800 440"
        preserveAspectRatio="none"
      >
        <ellipse
          className="svg-orbital__ring svg-orbital__ring--one"
          cx="400"
          cy="220"
          rx="265"
          ry="125"
        />
        <ellipse
          className="svg-orbital__ring svg-orbital__ring--two"
          cx="400"
          cy="220"
          rx="210"
          ry="170"
        />
        <ellipse
          className="svg-orbital__ring svg-orbital__ring--three"
          cx="400"
          cy="220"
          rx="150"
          ry="195"
        />
        <path
          className="svg-orbital__connector"
          d="M160 112 310 198M640 112 490 198M160 328 310 242M640 328 490 242"
        />
        <circle className="svg-orbital__star" cx="160" cy="112" r="5" />
        <circle className="svg-orbital__star" cx="640" cy="112" r="5" />
        <circle className="svg-orbital__star" cx="160" cy="328" r="5" />
        <circle className="svg-orbital__star" cx="640" cy="328" r="5" />
      </svg>
      <div className="svg-orbital__labels">
        {words.map((word, index) => (
          <span
            className={`svg-orbital__word svg-orbital__word--${index + 1}`}
            key={word}
          >
            {word}
          </span>
        ))}
      </div>
    </div>
  );
}
