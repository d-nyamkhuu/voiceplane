"""Conditional pod-state transitions: the pod's state label is the pool's only record.

Every pool transition (claim, release, reuse, drain, scale-down) is one JSON Patch whose
first operations ``test`` what the writer expects (the state label, and for session-owned
transitions the session label). If another writer moved the pod first, the API server
rejects the whole patch with 422 and nothing changes. See docs/design/pool-state-in-kubernetes.md.
"""

from __future__ import annotations

from typing import Any

from voiceplane_common.constants import LABEL_REVISION, LABEL_SESSION_ID, LABEL_STATE, PodState

SAFE_TO_EVICT_ANNOTATION = "cluster-autoscaler.kubernetes.io/safe-to-evict"


def json_pointer(key: str) -> str:
    """Escape one JSON Pointer path segment (RFC 6901)."""
    return key.replace("~", "~0").replace("/", "~1")


def label_path(key: str) -> str:
    return f"/metadata/labels/{json_pointer(key)}"


def annotation_path(key: str) -> str:
    return f"/metadata/annotations/{json_pointer(key)}"


def transition_ops(
    expected: PodState,
    new: PodState,
    *,
    expect_session: str | None = None,
    expect_revision: str | None = None,
    set_labels: dict[str, str] | None = None,
    remove_labels: tuple[str, ...] = (),
    set_annotations: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """JSON Patch moving a pod ``expected`` -> ``new``, applied only if the tests still hold.

    Pods are created with both ``labels`` and ``annotations`` maps, so ``add`` (which also
    replaces an existing key) never fails on a missing parent. ``remove_labels`` must only
    name labels the tests guarantee exist (e.g. the session label after ``expect_session``).
    """
    ops: list[dict[str, Any]] = [
        {"op": "test", "path": label_path(LABEL_STATE), "value": expected.value}
    ]
    if expect_session is not None:
        ops.append({"op": "test", "path": label_path(LABEL_SESSION_ID), "value": expect_session})
    if expect_revision is not None:
        ops.append({"op": "test", "path": label_path(LABEL_REVISION), "value": expect_revision})
    ops.append({"op": "replace", "path": label_path(LABEL_STATE), "value": new.value})
    for key, value in (set_labels or {}).items():
        ops.append({"op": "add", "path": label_path(key), "value": value})
    for key in remove_labels:
        ops.append({"op": "remove", "path": label_path(key)})
    for key, value in (set_annotations or {}).items():
        ops.append({"op": "add", "path": annotation_path(key), "value": value})
    return ops


def is_test_failure(status: int | None, message: str) -> bool:
    """True if a PATCH was rejected because a ``test`` op no longer held (a lost race).

    The API server answers every JSON Patch apply error with 422, a failed ``test`` as well
    as a structurally bad patch; only the message tells them apart. A bad patch is a bug and
    must not be mistaken for "another writer won".
    """
    if status != 422:
        return False
    text = (message or "").lower()
    # evanphx/json-patch (used by the API server): "testing value <path> failed: test failed",
    # or "test operation does not apply: is missing path" when the tested path has no parent.
    return (
        "test failed" in text
        or ("testing value" in text and "failed" in text)
        or "test operation does not apply" in text
    )
