"""Lightweight, list-compatible generation output; no scientific imports."""

from contextlib import contextmanager
from contextvars import ContextVar


_JOB_OBSERVER = ContextVar("studio_generation_job_observer", default=None)


@contextmanager
def generation_job_observer(callback):
    """Bind a durable-identity callback to this call, including to_thread workers."""
    token = _JOB_OBSERVER.set(callback)
    try:
        yield
    finally:
        _JOB_OBSERVER.reset(token)


def report_generation_job(*, backend, job_id):
    """Called before transport starts; persistence failure must prevent submission."""
    observer = _JOB_OBSERVER.get()
    if observer is not None:
        observer(backend=backend, job_id=job_id)


class GenerationResult(list):
    """Final design CIFs plus candidate-indexed native x1 trajectory metadata.

    Trajectories contain saved-frame ordinals, not simulation step/time labels.
    Iteration and JSON list serialization retain the original designs-only behavior;
    API adapters must explicitly include ``result.trajectories`` in their envelope.
    """

    def __init__(self, designs, trajectories=None, *, backend=None, job_id=None, evidence=None, metadata=None):
        super().__init__(designs)
        self.trajectories = list(trajectories) if trajectories is not None else []
        self.backend = backend
        self.job_id = job_id
        self.evidence = dict(evidence or {})
        self.metadata = dict(metadata or {})
