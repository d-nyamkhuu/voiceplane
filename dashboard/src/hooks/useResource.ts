import { useCallback, useEffect, useRef, useState } from "react";
import { formatApiError } from "../api/client";

/**
 * Load-on-mount data for a CRUD page.
 *
 * - `loading` is true only until the first load settles; `reload()` never
 *   flips it back, so pages don't flash a skeleton after create/delete.
 * - A failed load keeps the previous `data`; `error` is cleared on success.
 * - `reload()` never throws, so it is safe to `await` inside a mutation's try.
 * - `error`/`setError` are shared with the page's own forms.
 * - The fetcher is read through a ref; pass `reloadKey` when a value change
 *   should trigger a fresh load.
 */
export function useResource<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  initial: T,
  reloadKey?: string | number | boolean
) {
  const [data, setData] = useState<T>(initial);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const fetcherRef = useRef(fetcher);
  useEffect(() => {
    fetcherRef.current = fetcher;
  });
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
  }, []);

  useEffect(() => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++reqIdRef.current;
    void reloadKey;
    void fetcherRef
      .current(controller.signal)
      .then((result) => {
        if (reqId !== reqIdRef.current || controller.signal.aborted) return;
        setData(result);
        setError(null);
      })
      .catch((err) => {
        if (
          reqId !== reqIdRef.current ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setError(formatApiError(err));
      })
      .finally(() => {
        if (reqId === reqIdRef.current) {
          setLoading(false);
        }
      });
    return () => {
      controller.abort();
      reqIdRef.current += 1;
    };
  }, [reloadKey]);

  return { data, loading, error, setError, reload };
}
