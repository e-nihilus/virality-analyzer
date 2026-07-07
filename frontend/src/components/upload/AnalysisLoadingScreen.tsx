import { useEffect, useRef, useState } from "react";
import { Sparkles } from "lucide-react";
import { useAnalysisStore } from "../../stores/analysisStore";

// Lightweight rotating hints shown under the stage label so the screen stays
// alive even while a single backend stage runs for a few seconds.
const HINTS = [
  "Crunching pixels…",
  "This usually takes a few seconds",
  "Running models on the GPU",
  "Almost there…",
];

export default function AnalysisLoadingScreen() {
  const target = useAnalysisStore((s) => s.uploadProgress);
  const stage = useAnalysisStore((s) => s.uploadStage) ?? "Preparing analysis";

  // Ease the displayed percentage toward the real (backend-driven) target so
  // the bar never jumps or freezes — precise, but smooth.
  const [display, setDisplay] = useState(0);
  const rafRef = useRef<number | null>(null);
  const targetRef = useRef(target);
  targetRef.current = target;

  useEffect(() => {
    const tick = () => {
      setDisplay((cur) => {
        const goal = targetRef.current;
        const diff = goal - cur;
        if (Math.abs(diff) < 0.3) return goal;
        return cur + diff * 0.08;
      });
      rafRef.current = requestAnimationFrame(tick);
    };
    rafRef.current = requestAnimationFrame(tick);
    return () => {
      if (rafRef.current) cancelAnimationFrame(rafRef.current);
    };
  }, []);

  // Rotate the hint line.
  const [hintIdx, setHintIdx] = useState(0);
  useEffect(() => {
    const id = setInterval(() => setHintIdx((i) => (i + 1) % HINTS.length), 2800);
    return () => clearInterval(id);
  }, []);

  const pct = Math.round(display);

  return (
    <div className="min-h-dvh bg-surface-container-lowest text-on-surface flex items-center justify-center p-6">
      <div className="glass-panel-elevated rounded-2xl px-8 py-10 w-full max-w-md flex flex-col items-center gap-6">
        {/* Brand / orbiting icon */}
        <div className="relative w-16 h-16 flex items-center justify-center">
          <span className="absolute inset-0 rounded-full border border-primary/20" />
          <span className="loader-orbit absolute inset-0 rounded-full border-2 border-transparent border-t-primary border-r-tertiary/60" />
          <Sparkles size={24} className="text-primary pulse-dot" />
        </div>

        <div className="text-center space-y-1">
          <h2 className="text-headline-md text-on-surface">Analyzing your video</h2>
          <p className="text-body-md text-on-surface-variant/70">
            AI is extracting virality signals
          </p>
        </div>

        {/* Progress bar */}
        <div className="w-full space-y-2">
          <div className="relative h-2 w-full rounded-full bg-surface-container-highest overflow-hidden">
            <div
              className="h-full rounded-full bg-gradient-to-r from-primary via-secondary to-tertiary transition-[width] duration-500 ease-out"
              style={{ width: `${Math.max(pct, 2)}%` }}
            >
              {/* Moving sheen so the bar reads as active */}
              <div className="progress-shimmer absolute top-0 h-full w-1/3 bg-gradient-to-r from-transparent via-white/25 to-transparent" />
            </div>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-mono-metric text-on-surface-variant/60">
              {HINTS[hintIdx]}
            </span>
            <span className="text-mono-metric text-primary tabular-nums">{pct}%</span>
          </div>
        </div>

        {/* Current stage message — re-keyed so it fades in on every change */}
        <div className="h-6 flex items-center">
          <p
            key={stage}
            className="stage-fade-in text-body-md text-on-surface flex items-center gap-2"
          >
            <span className="w-1.5 h-1.5 rounded-full bg-tertiary pulse-dot-fast" />
            {stage}
          </p>
        </div>
      </div>
    </div>
  );
}
