"""Standalone background worker package for scheduled backend processing.

Two workers live here, each a separate process with its own enable flag:

* ``app.worker.retention_worker`` processes assessment retention (Issue #193).
* ``app.worker.assessment_timeout_worker`` processes expired recording
  interruptions and assessment timeouts on a schedule (Issue #139).

Neither runs inside the FastAPI request lifecycle: running a scheduler there
would create one scheduler per API replica.
"""
