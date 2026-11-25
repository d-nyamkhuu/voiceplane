import { useCallback, useEffect, useRef, useState, type DependencyList } from "react";
import { formatApiError } from "../api/client";

/**
 * Load-on-mount data for a CRUD page.
 *
 * - `loading` is true only until the first load settles; `reload()` never
 *   flips it back, so pages don't flash a skeleton after create/delete.
 * - A failed load keeps the previous `data`; `error` is cleared on success.
 * - `reload()` never throws, so it is safe to `await` inside a mutation's try.
 * - `error`/`setError` are shared with the page's own forms.
 * - The fetcher is read through a ref; pass `deps` for values that should
 *   trigger a refetch when they change.
 */
export function useResource<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  initial: T,
  deps: DependencyList = []
) {
  const [data, setData] = useState<T>(initial);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const reqIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  const reload = useCallback(async () => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++reqIdRef.current;
    try {
      const result = await fetcherRef.current(controller.signal);
      if (reqId !== reqIdRef.current || controller.signal.aborted) return;
      setData(result);
      setError(null);
    } catch (err) {
      if (
        reqId !== reqIdRef.current ||
        controller.signal.aborted ||
        (err instanceof DOMException && err.name === "AbortError")
      ) {
        return;
      }
      setError(formatApiError(err));
    } finally {
      if (reqId === reqIdRef.current) {
        setLoading(false);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  useEffect(() => {
    void reload();
    return () => {
      abortRef.current?.abort();
      reqIdRef.current += 1;
    };
  }, [reload]);

  return { data, loading, error, setError, reload };
}
