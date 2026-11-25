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
export function useResource<T>(fetcher: () => Promise<T>, initial: T, deps: DependencyList = []) {
  const [data, setData] = useState<T>(initial);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  const reload = useCallback(async () => {
    try {
      setData(await fetcherRef.current());
      setError(null);
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  useEffect(() => {
    void reload();
  }, [reload]);

  return { data, loading, error, setError, reload };
}
