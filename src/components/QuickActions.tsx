import { Moon, Settings2, Sun } from "lucide-react";
import { useNavigate } from "react-router-dom";

import { PmsSelector } from "@/components/PmsSelector";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useAppStore } from "@/store/app-store";
import { cn } from "@/lib/utils";

/** Toolbar: Settings, PMS selector and dark/light mode. */
export function QuickActions({ className }: { className?: string }) {
  const { settings, updateSettings } = useAppStore();
  const navigate = useNavigate();
  const isDark = settings.theme === "dark";

  return (
    <div className={cn("flex items-center gap-2", className)}>

      <PmsSelector />

      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="outline"
            size="icon"
            aria-label="Toggle dark mode"
            onClick={() => updateSettings({ theme: isDark ? "light" : "dark" })}
          >
            {isDark ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
          </Button>
        </TooltipTrigger>
        <TooltipContent>{isDark ? "Switch to light mode" : "Switch to dark mode"}</TooltipContent>
      </Tooltip>

      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="outline"
            size="icon"
            aria-label="Settings"
            onClick={() => navigate("/app/settings")}
          >
            <Settings2 className="h-4 w-4" />
          </Button>
        </TooltipTrigger>
        <TooltipContent>Settings</TooltipContent>
      </Tooltip>
    </div>
  );
}
