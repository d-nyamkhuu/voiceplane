import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { AlertCircle, AlertTriangle, CheckCircle2, Info, X } from "lucide-react";

export type ToastVariant = "success" | "error" | "warning" | "info";

export interface ToastItem {
  id: string;
  variant: ToastVariant;
  title: string;
  description?: string;
}

interface ToastContextValue {
  push: (toast: Omit<ToastItem, "id"> & { durationMs?: number }) => void;
  success: (title: string, description?: string) => void;
  error: (title: string, description?: string) => void;
  warning: (title: string, description?: string) => void;
  info: (title: string, description?: string) => void;
  dismiss: (id: string) => void;
}

const ToastContext = createContext<ToastContextValue | null>(null);

const VARIANT_STYLES: Record<
  ToastVariant,
  { wrap: string; icon: React.ComponentType<{ className?: string }>; iconCls: string }
> = {
  success: {
    wrap: "border-emerald-200 bg-white text-slate-900",
    icon: CheckCircle2,
    iconCls: "text-emerald-600"
  },
  error: {
    wrap: "border-rose-200 bg-white text-slate-900",
    icon: AlertCircle,
    iconCls: "text-rose-600"
  },
  warning: {
    wrap: "border-amber-200 bg-white text-slate-900",
    icon: AlertTriangle,
    iconCls: "text-amber-600"
  },
  info: {
    wrap: "border-indigo-200 bg-white text-slate-900",
    icon: Info,
    iconCls: "text-indigo-600"
  }
};

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const timersRef = useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());

  useEffect(() => {
    const timers = timersRef.current;
    return () => {
      timers.forEach((timer) => clearTimeout(timer));
      timers.clear();
    };
  }, []);

  const dismiss = useCallback((id: string) => {
    const t = timersRef.current.get(id);
    if (t) {
      clearTimeout(t);
      timersRef.current.delete(id);
    }
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const scheduleDismiss = useCallback(
    (id: string, ms: number) => {
      const existing = timersRef.current.get(id);
      if (existing) clearTimeout(existing);
      const timer = setTimeout(() => dismiss(id), ms);
      timersRef.current.set(id, timer);
    },
    [dismiss]
  );

  const push = useCallback(
    ({
      variant,
      title,
      description,
      durationMs
    }: Omit<ToastItem, "id"> & { durationMs?: number }) => {
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      setToasts((prev) => [...prev.slice(-3), { id, variant, title, description }]);
      const ms = durationMs ?? (variant === "error" ? 7000 : 4500);
      if (ms > 0) scheduleDismiss(id, ms);
    },
    [scheduleDismiss]
  );

  const success = useCallback(
    (title: string, description?: string) => push({ variant: "success", title, description }),
    [push]
  );
  const error = useCallback(
    (title: string, description?: string) => push({ variant: "error", title, description }),
    [push]
  );
  const warning = useCallback(
    (title: string, description?: string) => push({ variant: "warning", title, description }),
    [push]
  );
  const info = useCallback(
    (title: string, description?: string) => push({ variant: "info", title, description }),
    [push]
  );

  const contextValue = useMemo(
    () => ({ push, success, error, warning, info, dismiss }),
    [push, success, error, warning, info, dismiss]
  );

  return (
    <ToastContext.Provider value={contextValue}>
      {children}
      <div
        aria-live="polite"
        aria-label="Notifications"
        className="pointer-events-none fixed right-4 bottom-4 z-[70] flex w-full max-w-sm flex-col gap-2.5"
      >
        {toasts.map((t) => {
          const style = VARIANT_STYLES[t.variant];
          const Icon = style.icon;
          return (
            <div
              key={t.id}
              role={t.variant === "error" ? "alert" : "status"}
              onMouseEnter={() => {
                const timer = timersRef.current.get(t.id);
                if (timer) {
                  clearTimeout(timer);
                  timersRef.current.delete(t.id);
                }
              }}
              onMouseLeave={() => scheduleDismiss(t.id, 3000)}
              className={`pointer-events-auto flex items-start gap-3 rounded-xl border p-3.5 shadow-lg ring-1 ring-slate-900/5 transition ${style.wrap}`}
            >
              <Icon className={`mt-0.5 h-4 w-4 shrink-0 ${style.iconCls}`} />
              <div className="min-w-0 flex-1 text-xs">
                <div className="font-semibold text-slate-900">{t.title}</div>
                {t.description && (
                  <p className="mt-0.5 break-words text-slate-600">{t.description}</p>
                )}
              </div>
              <button
                type="button"
                onClick={() => dismiss(t.id)}
                aria-label="Dismiss notification"
                className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          );
        })}
      </div>
    </ToastContext.Provider>
  );
}

export function useToast(): ToastContextValue {
  const ctx = useContext(ToastContext);
  if (!ctx) {
    throw new Error("useToast must be used within ToastProvider");
  }
  return ctx;
}
