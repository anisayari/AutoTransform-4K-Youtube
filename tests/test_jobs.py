from __future__ import annotations

from threading import Event

import pytest

from thumbnail_studio.services.jobs import JobConflict, TransformJobStore, selected_videos


@pytest.fixture()
def store():
    jobs = TransformJobStore(max_workers=1)
    yield jobs
    jobs._executor.shutdown(wait=True)


def test_request_replay_and_cross_tab_overlap_run_only_once(store):
    started = Event()
    release = Event()
    calls = []

    def run(item, prompt):
        calls.append(item["id"])
        started.set()
        assert release.wait(5)
        return {"videoId": item["id"]}

    request = dict(
        prompt="test", videos=[{"id": "video-a"}], runner=run, request_id="a" * 32
    )
    try:
        job = store.create_transform_job(**request)
        assert started.wait(5)
        repeated = store.create_transform_job(**request)
        assert repeated["jobId"] == job["jobId"]
        with pytest.raises(JobConflict):
            store.create_transform_job(**{**request, "prompt": "new prompt"})
        with pytest.raises(JobConflict):
            store.create_transform_job(**{**request, "request_id": "b" * 32})
    finally:
        release.set()
    store._executor.shutdown(wait=True)
    assert store.create_transform_job(**request)["status"] == "completed"
    assert calls == ["video-a"]


def test_cancellation_keeps_completed_results_and_skips_waiting_videos(store):
    started = Event()
    release = Event()
    calls = []

    def run(item, prompt):
        calls.append(item["id"])
        started.set()
        assert release.wait(5)
        return {"videoId": item["id"]}

    try:
        active = store.create_transform_job(
            prompt="test", videos=[{"id": "current"}, {"id": "next"}], runner=run
        )
        assert started.wait(5)
        queued = store.create_transform_job(prompt="test", videos=[{"id": "later"}], runner=run)
        stopped = store.cancel_job(queued["jobId"])
        assert stopped["status"] == "cancelled"
        assert stopped["completedCount"] == 0
        pending = store.cancel_job(active["jobId"])
        assert pending["cancelRequested"] is True
        assert pending["currentVideoId"] == "current"
    finally:
        release.set()
    store._executor.shutdown(wait=True)
    result = store.cancel_job(active["jobId"])
    assert result["status"] == "cancelled"
    assert result["completedCount"] == result["successCount"] == 1
    assert result["totalCount"] == 2
    assert result["failed"] == []
    assert pending["processed"] == []
    assert result["processed"] == [{"videoId": "current"}]
    assert calls == ["current"]


def test_partial_failure_does_not_break_next_video_or_expose_traceback(store):
    def run(item, prompt):
        if item["id"] == "first":
            error = ValueError("Rejected")
            error.log_details = None
            raise error
        return {"videoId": item["id"]}

    created = store.create_transform_job(
        prompt="test", videos=[{"id": "first"}, {"id": "second"}], runner=run
    )
    store._executor.shutdown(wait=True)
    result = store.get_job(created["jobId"])
    assert result["status"] == "partial"
    assert result["completedCount"] == result["successCount"] + result["failureCount"] == 2
    assert "Rejected" in result["failed"][0]["log"]
    assert "Traceback" not in result["failed"][0]["log"]
    assert store.cancel_job("missing") is None


@pytest.mark.parametrize("selection", [None, [], [None], [{}], [{"id": 8}], [{"id": "A"}, {"id": " A "}]])
def test_bad_selections_are_rejected_before_start(selection):
    with pytest.raises(ValueError):
        selected_videos(selection)
