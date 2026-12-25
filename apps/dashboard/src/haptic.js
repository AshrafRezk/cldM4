const REDUCE = "(prefers-reduced-motion: reduce)";

export function prefersReducedMotion() {
  return typeof window !== "undefined" && window.matchMedia(REDUCE).matches;
}

export function haptic(kind = "tap") {
  if (typeof window === "undefined" || prefersReducedMotion()) return;
  const pattern = kind === "success" ? [10, 24, 16] : kind === "warn" ? [18, 32, 18] : kind === "select" ? [6] : [9];
  try {
    navigator.vibrate?.(pattern);
  } catch {
    /* desktop browsers throw or no-op */
  }
}
