from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4


TERMINAL_JOB_STATUSES = {"completed", "partial", "failed", "cancelled"}
logger = logging.getLogger(__name__)


class JobConflict(ValueError):
    """A request ID was reused for other work, or an active video overlaps."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_failure_log(exc: Exception) -> str:
    details = str(getattr(exc, "log_details", "") or "").strip()
    sections = ["Summary", str(exc)]
    if details:
        sections.extend(["", "Context", details])
    # Tracebacks belong in the local server log, not the browser response.
    return "\n".join(sections)


def selected_videos(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValueError("Select at least one video to transform.")
    videos = []
    ids = set()
    for item in value:
        video_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(video_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", video_id.strip()):
            raise ValueError("A selected video has no valid ID.")
        video_id = video_id.strip()
        if video_id in ids:
            raise ValueError("Each video can be selected only once.")
        ids.add(video_id)
        videos.append({**item, "id": video_id})
    return videos


class TransformJobStore:
    def __init__(self, *, max_workers: int | None = None) -> None:
        worker_count = max_workers or max(1, int(os.getenv("TRANSFORM_JOB_WORKERS", "2")))
        self._executor = ThreadPoolExecutor(
            max_workers=worker_count,
            thread_name_prefix="thumbnail-transform",
        )
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def create_transform_job(
        self,
        *,
        prompt: str,
        videos: list[dict[str, Any]],
        runner: Callable[[dict[str, Any], str], dict[str, Any]],
        request_id: str | None = None,
    ) -> dict[str, Any]:
        videos = selected_videos(videos)
        if request_id is not None and (
            not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id)
        ):
            raise ValueError("Invalid request ID.")
        job_id = request_id or uuid4().hex
        fingerprint = hashlib.sha256(json.dumps([prompt, videos], sort_keys=True).encode()).hexdigest()
        video_ids = [item["id"] for item in videos]
        snapshot = {
            "jobId": job_id,
            "fingerprint": fingerprint,
            "status": "queued",
            "message": f"Queued {len(videos)} thumbnail transform(s).",
            "videoIds": video_ids,
            "cancelRequested": False,
            "currentVideoId": None,
            "currentVideoTitle": None,
            "totalCount": len(videos),
            "completedCount": 0,
            "successCount": 0,
            "failureCount": 0,
            "processed": [],
            "failed": [],
            "createdAt": utc_now_iso(),
            "updatedAt": utc_now_iso(),
        }

        # Reserve all targets before a worker can start or a second tab can
        # submit the same paid work. Only the worker invokes the runner.
        with self._lock:
            previous = self._jobs.get(job_id)
            if previous is not None:
                if previous["fingerprint"] != fingerprint:
                    raise JobConflict("This request ID belongs to another selection.")
                return copy.deepcopy(previous)
            targets = set(video_ids)
            for other in self._jobs.values():
                if other["status"] not in TERMINAL_JOB_STATUSES and targets.intersection(other["videoIds"]):
                    raise JobConflict("A selected video is already being processed.")
            self._jobs[job_id] = snapshot
            try:
                self._executor.submit(self._run_job, job_id, prompt, videos, runner)
            except RuntimeError:
                del self._jobs[job_id]
                raise
            return copy.deepcopy(snapshot)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return copy.deepcopy(self._jobs.get(job_id))

    @staticmethod
    def _stop(job: dict[str, Any]) -> None:
        if job["status"] in TERMINAL_JOB_STATUSES:
            return
        job["cancelRequested"] = True
        job["updatedAt"] = utc_now_iso()
        if job["currentVideoId"]:
            job["message"] = "Finishing the current video. No other videos will start."
        else:
            job["status"] = "cancelled"
            skipped = job["totalCount"] - job["completedCount"]
            job["message"] = f"Stopped. Skipped {skipped} video(s)."

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                self._stop(job)
            return copy.deepcopy(job)

    def cancel_pending(self) -> None:
        # The local application has one YouTube connection for all jobs.
        with self._lock:
            for job in self._jobs.values():
                self._stop(job)

    def _run_job(
        self,
        job_id: str,
        prompt: str,
        videos: list[dict[str, Any]],
        runner: Callable[[dict[str, Any], str], dict[str, Any]],
    ) -> None:
        for index, item in enumerate(videos, start=1):
            video_id = item["id"]
            with self._lock:
                job = self._jobs[job_id]
                if job["cancelRequested"]:
                    return
                job.update(
                    status="running",
                    currentVideoId=video_id,
                    currentVideoTitle=str(item.get("title", "")).strip() or None,
                    message=f"Processing {index} of {len(videos)}.",
                    updatedAt=utc_now_iso(),
                )

            try:
                result = runner(item, prompt)
                collection = "processed"
            except Exception as exc:  # noqa: BLE001
                logger.exception("Async transform job failed job_id=%s video_id=%s", job_id, video_id)
                result = {"videoId": video_id, "message": str(exc), "log": format_failure_log(exc)}
                collection = "failed"

            # Store a complete snapshot under the same lock as stop requests.
            # A stopped batch reports real results only, never fake failures.
            with self._lock:
                job[collection].append(result)
                successes = len(job["processed"])
                failures = len(job["failed"])
                job.update(
                    currentVideoId=None,
                    currentVideoTitle=None,
                    completedCount=successes + failures,
                    successCount=successes,
                    failureCount=failures,
                    updatedAt=utc_now_iso(),
                )
                if index == len(videos):
                    if successes and failures:
                        job.update(status="partial", message=f"{successes} thumbnails uploaded, {failures} failed.")
                    elif successes:
                        job.update(status="completed", message=f"{successes} thumbnails uploaded to YouTube.")
                    else:
                        job.update(status="failed", message="No selected thumbnail could be updated.")
                elif job["cancelRequested"]:
                    self._stop(job)
                    return
