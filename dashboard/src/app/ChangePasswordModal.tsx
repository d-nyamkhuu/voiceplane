import React, { useState } from "react";
import { api, formatApiError } from "../api/client";
import { useToast } from "../components/Toast";
import { Modal } from "../components/ui";

export function ChangePasswordModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const toast = useToast();
  const [curPw, setCurPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [pwMsg, setPwMsg] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  // Clear both plaintext passwords and any stale error whenever the modal closes.
  function close() {
    if (submitting) return;
    setCurPw("");
    setNewPw("");
    setPwMsg(null);
    onClose();
  }

  async function handleChangePassword(e: React.FormEvent) {
    e.preventDefault();
    if (submitting) return;
    setSubmitting(true);
    setPwMsg(null);
    try {
      await api.changePassword(curPw, newPw);
      setCurPw("");
      setNewPw("");
      onClose();
      toast.success("Password updated", "Your account password has been changed.");
    } catch (err) {
      setPwMsg(formatApiError(err));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Modal
      open={open}
      title="Change Password"
      onClose={close}
      maxWidth="max-w-sm"
      footer={
        <>
          <button
            type="button"
            onClick={close}
            disabled={submitting}
            className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="submit"
            form="change-pw-form"
            disabled={submitting}
            className="rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
          >
            {submitting ? "Updating..." : "Update Password"}
          </button>
        </>
      }
    >
      <form id="change-pw-form" onSubmit={handleChangePassword} className="space-y-3.5">
        {pwMsg && (
          <div className="rounded-lg border border-rose-200 bg-rose-50 p-2.5 text-xs text-rose-700">
            {pwMsg}
          </div>
        )}
        <label className="block text-xs">
          <span className="font-medium text-slate-700">Current password</span>
          <input
            type="password"
            value={curPw}
            onChange={(e) => setCurPw(e.target.value)}
            required
            className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
          />
        </label>
        <label className="block text-xs">
          <span className="font-medium text-slate-700">New password (min 12 chars)</span>
          <input
            type="password"
            minLength={12}
            value={newPw}
            onChange={(e) => setNewPw(e.target.value)}
            required
            className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
          />
        </label>
      </form>
    </Modal>
  );
}
