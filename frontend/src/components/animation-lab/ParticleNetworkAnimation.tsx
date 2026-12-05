"use client";

import { useRef, type PointerEvent as ReactPointerEvent } from "react";
import { comparisonWords } from "../portal/comparison-content";
import "@/styles/animation-lab/particle-network.css";

const nodes = [
  [8, 22],
  [19, 58],
  [27, 14],
  [34, 78],
  [42, 34],
  [49, 66],
  [57, 17],
  [64, 48],
  [73, 27],
  [80, 69],
  [91, 39],
  [14, 82],
  [89, 13],
  [37, 48],
  [69, 84],
  [53, 88],
] as const;
const edges = [
  [0, 2],
  [0, 1],
  [1, 3],
  [1, 4],
  [2, 4],
  [2, 6],
  [3, 5],
  [3, 11],
  [4, 5],
  [4, 7],
  [4, 13],
  [5, 7],
  [5, 14],
  [6, 7],
  [6, 8],
  [6, 12],
  [7, 8],
  [7, 9],
  [8, 10],
  [8, 12],
  [9, 10],
  [9, 14],
  [10, 12],
  [11, 13],
  [13, 5],
  [14, 15],
] as const;

export default function ParticleNetworkAnimation() {
  const field = useRef<SVGSVGElement>(null);
  const updatePointer = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!field.current) return;
    const bounds = event.currentTarget.getBoundingClientRect();
    field.current.style.setProperty(
      "--pointer-x",
      `${((event.clientX - bounds.left) / bounds.width - 0.5) * 22}px`,
    );
    field.current.style.setProperty(
      "--pointer-y",
      `${((event.clientY - bounds.top) / bounds.height - 0.5) * 18}px`,
    );
  };

  return (
    <div
      className="particle-network"
      onPointerMove={updatePointer}
      onPointerLeave={() => {
        field.current?.style.setProperty("--pointer-x", "0px");
        field.current?.style.setProperty("--pointer-y", "0px");
      }}
    >
      <svg
        ref={field}
        className="particle-network__field"
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        aria-hidden="true"
      >
        {edges.map(([from, to], index) => (
          <line
            key={`e${index}`}
            className="particle-network__edge"
            x1={nodes[from][0]}
            y1={nodes[from][1]}
            x2={nodes[to][0]}
            y2={nodes[to][1]}
          />
        ))}
        {nodes.map(([cx, cy], index) => (
          <circle
            key={`n${index}`}
            className={`particle-network__node${index % 4 === 0 ? " particle-network__node--bright" : ""}`}
            cx={cx}
            cy={cy}
            r={index % 4 === 0 ? 1.15 : 0.7}
          />
        ))}
      </svg>
      <div className="particle-network__labels">
        {comparisonWords.map((word, index) => (
          <span
            className={`particle-network__word particle-network__word--${index + 1}`}
            key={word}
          >
            {word}
          </span>
        ))}
      </div>
    </div>
  );
}
