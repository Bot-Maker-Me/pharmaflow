import { AlertTriangle, CheckCircle2, XCircle } from "lucide-react";

import { LEVEL_STYLES, formatPercent } from "@/lib/confidence";
import { cn } from "@/lib/utils";
import type { ConfidenceLevel } from "@/lib/types";

export function LevelIcon({ level, className }: { level: ConfidenceLevel; className?: string }) {
  const Icon = level === "high" ? CheckCircle2 : level === "medium" ? AlertTriangle : XCircle;
  return <Icon className={cn("h-4 w-4 shrink-0", LEVEL_STYLES[level].text, className)} />;
}

export function ScoreChip({
  level,
  score,
  className,
}: {
  level: ConfidenceLevel;
  score: number;
  className?: string;
}) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-semibold tabular-nums",
        LEVEL_STYLES[level].chip,
        className,
      )}
    >
      {formatPercent(score)}
    </span>
  );
}
