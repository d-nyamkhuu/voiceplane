import { useCallback, useState } from "react";

/**
 * Copy text to the clipboard and flag `copied` for `resetMs` (for a
 * "Copy" -> "Copied" button). Clipboard failures are ignored.
 */
export function useCopyFeedback(resetMs = 1600) {
  const [copied, setCopied] = useState(false);

  const copy = useCallback(
    async (text: string) => {
      try {
        await navigator.clipboard.writeText(text);
        setCopied(true);
        setTimeout(() => setCopied(false), resetMs);
      } catch {
        // clipboard unavailable
      }
    },
    [resetMs]
  );

  const reset = useCallback(() => setCopied(false), []);

  return { copied, copy, reset };
}
