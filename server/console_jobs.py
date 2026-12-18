"""Async background SSH console job manager with live streaming logs & interrupt."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


@dataclass
class ConsoleJob:
    job_id: str
    command: str
    instance: str
    zone: str
    account: str
    started_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    status: str = "running"  # running | done | error | cancelled
    stdout: str = ""
    stderr: str = ""
    exit_code: Optional[int] = None
    error: Optional[str] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def append_output(self, out: str, err: str) -> None:
        with self._lock:
            if out:
                self.stdout = (self.stdout + out)[-40000:]
            if err:
                self.stderr = (self.stderr + err)[-20000:]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            elapsed = round((self.finished_at or time.monotonic()) - self.started_at, 2)
            return {
                "job_id": self.job_id,
                "command": self.command,
                "instance": self.instance,
                "zone": self.zone,
                "status": self.status,
                "stdout": self.stdout,
                "stderr": self.stderr,
                "exit_code": self.exit_code,
                "error": self.error,
                "elapsed_seconds": elapsed,
            }


class ConsoleJobManager:
    def __init__(self, on_finished: Optional[Callable[[ConsoleJob], None]] = None) -> None:
        self._jobs: dict[str, ConsoleJob] = {}
        self._lock = threading.Lock()
        self._on_finished = on_finished

    def start(
        self,
        command: str,
        instance: str,
        zone: str,
        account: str,
        runner: Callable[[ConsoleJob], dict[str, Any]],
    ) -> ConsoleJob:
        job = ConsoleJob(
            job_id=uuid.uuid4().hex[:12],
            command=command,
            instance=instance,
            zone=zone,
            account=account,
        )
        with self._lock:
            if len(self._jobs) > 40:
                oldest = sorted(self._jobs.values(), key=lambda j: j.started_at)[:-25]
                for old in oldest:
                    self._jobs.pop(old.job_id, None)
            self._jobs[job.job_id] = job

        def _worker() -> None:
            try:
                res = runner(job)
                with job._lock:
                    job.finished_at = time.monotonic()
                    job.exit_code = res.get("exit_code")
                    if res.get("stdout") and not job.stdout:
                        job.stdout = res["stdout"]
                    if res.get("stderr") and not job.stderr:
                        job.stderr = res["stderr"]
                    if res.get("cancelled"):
                        job.status = "cancelled"
                    elif res.get("ok"):
                        job.status = "done"
                    else:
                        job.status = "error"
            except Exception as exc:
                with job._lock:
                    job.finished_at = time.monotonic()
                    job.status = "cancelled" if job.cancel_event.is_set() else "error"
                    job.error = str(exc)
            finally:
                if self._on_finished:
                    try:
                        self._on_finished(job)
                    except Exception:
                        pass

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return job

    def get(self, job_id: str) -> Optional[ConsoleJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def interrupt(self, job_id: str) -> bool:
        job = self.get(job_id)
        if not job or job.status != "running":
            return False
        job.cancel_event.set()
        return True
