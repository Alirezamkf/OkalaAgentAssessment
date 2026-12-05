"use client";

import { useEffect, useRef } from "react";
import { comparisonWords } from "./comparison-content";
import "@/styles/animation-lab/canvas-particles.css";

type Particle = {
  x: number;
  y: number;
  vx: number;
  vy: number;
  radius: number;
};

export default function CanvasParticleAnimation({
  words = comparisonWords,
}: {
  words?: readonly string[];
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    const context = canvas?.getContext("2d");
    const stage = canvas?.parentElement;
    if (!canvas || !context || !stage) return;

    const media = window.matchMedia("(prefers-reduced-motion: reduce)");
    const pointer = { x: -1000, y: -1000 };
    const particles: Particle[] = Array.from({ length: 42 }, (_, index) => ({
      x: ((index * 47 + 13) % 97) / 100,
      y: ((index * 31 + 7) % 93) / 100,
      vx: ((index % 5) - 2) * 0.00012,
      vy: (((index + 2) % 5) - 2) * 0.0001,
      radius: index % 6 === 0 ? 2.2 : 1.3,
    }));
    let frame = 0;
    let width = 0;
    let height = 0;
    let pixelRatio = 1;

    const resize = () => {
      const bounds = stage.getBoundingClientRect();
      width = bounds.width;
      height = bounds.height;
      pixelRatio = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.round(width * pixelRatio);
      canvas.height = Math.round(height * pixelRatio);
      canvas.style.width = `${width}px`;
      canvas.style.height = `${height}px`;
      context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
      draw(false);
    };

    const draw = (animate: boolean) => {
      if (!width || !height) return;
      context.clearRect(0, 0, width, height);
      const points = particles.map((particle) => {
        if (animate && !media.matches) {
          particle.x += particle.vx;
          particle.y += particle.vy;
          if (particle.x < 0.04 || particle.x > 0.96) particle.vx *= -1;
          if (particle.y < 0.05 || particle.y > 0.95) particle.vy *= -1;
          const dx = particle.x * width - pointer.x;
          const dy = particle.y * height - pointer.y;
          const distance = Math.hypot(dx, dy);
          if (distance < 110 && distance > 0) {
            particle.x += (dx / distance) * 0.00055;
            particle.y += (dy / distance) * 0.00055;
          }
        }
        return {
          x: particle.x * width,
          y: particle.y * height,
          radius: particle.radius,
        };
      });

      for (let i = 0; i < points.length; i++) {
        for (let j = i + 1; j < points.length; j++) {
          const dx = points[i].x - points[j].x;
          const dy = points[i].y - points[j].y;
          const distance = Math.hypot(dx, dy);
          if (distance < 145) {
            context.beginPath();
            context.strokeStyle = `rgba(240,20,54,${(1 - distance / 145) * 0.18})`;
            context.lineWidth = 1;
            context.moveTo(points[i].x, points[i].y);
            context.lineTo(points[j].x, points[j].y);
            context.stroke();
          }
        }
      }

      for (const point of points) {
        context.beginPath();
        context.fillStyle = "rgba(240,20,54,.42)";
        context.shadowColor = "rgba(240,20,54,.35)";
        context.shadowBlur = 9;
        context.arc(point.x, point.y, point.radius, 0, Math.PI * 2);
        context.fill();
      }
      context.shadowBlur = 0;
      if (animate && !media.matches)
        frame = window.requestAnimationFrame(() => draw(true));
    };

    const onPointerMove = (event: PointerEvent) => {
      const bounds = canvas.getBoundingClientRect();
      pointer.x = event.clientX - bounds.left;
      pointer.y = event.clientY - bounds.top;
    };
    const onPointerLeave = () => {
      pointer.x = -1000;
      pointer.y = -1000;
    };
    const onMotionChange = () => {
      window.cancelAnimationFrame(frame);
      draw(!media.matches);
    };

    stage.addEventListener("pointermove", onPointerMove, { passive: true });
    stage.addEventListener("pointerleave", onPointerLeave);
    window.addEventListener("resize", resize);
    media.addEventListener("change", onMotionChange);
    resize();
    if (!media.matches) frame = window.requestAnimationFrame(() => draw(true));

    return () => {
      window.cancelAnimationFrame(frame);
      stage.removeEventListener("pointermove", onPointerMove);
      stage.removeEventListener("pointerleave", onPointerLeave);
      window.removeEventListener("resize", resize);
      media.removeEventListener("change", onMotionChange);
    };
  }, []);

  return (
    <div className="canvas-particles" aria-hidden="true">
      <canvas className="canvas-particles__canvas" ref={canvasRef} />
      <div className="canvas-particles__labels">
        {words.map((word, index) => (
          <span
            className={`canvas-particles__word canvas-particles__word--${index + 1}`}
            key={word}
          >
            {word}
          </span>
        ))}
      </div>
    </div>
  );
}
