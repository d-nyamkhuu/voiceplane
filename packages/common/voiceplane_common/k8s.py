"""Kubernetes API helpers shared by the operator and the gateway.

Requires ``kubernetes-asyncio`` (the ``k8s`` extra). Nothing else in this package imports this
module, so the runner and CLI do not need that dependency.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from kubernetes_asyncio.client.exceptions import ApiException


@contextmanager
def ignore_404() -> Iterator[None]:
    """Swallow an ``ApiException`` with status 404 (object already gone); re-raise anything else.

    The rest of the ``with`` body is skipped on a 404, like an ``except`` that passes.
    """
    try:
        yield
    except ApiException as exc:
        if exc.status != 404:
            raise
