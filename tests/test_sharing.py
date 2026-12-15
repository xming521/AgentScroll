from __future__ import annotations

import json
import sqlite3
import pytest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event

from apscheduler.schedulers.blocking import BlockingScheduler

from agentscroll.config import (
    ScoreOnlySharePolicySettings,
    ShareDeliverySettings,
    ShareDestinationSettings,
    SharePolicySettings,
    SharingSettings,
    WindowSharePolicySettings,
)
from agentscroll.sharing import SendResult, ShareDispatcher
from agentscroll.sharing.dispatcher import _earliest_normal_time
from agentscroll.storage import connect_database, database_transaction


class FakeTransport:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def validate_target(self, target: str) -> None:
        if not target:
            raise ValueError("empty target")

    def send(self, target: str, message: str) -> SendResult:
        self.messages.append((target, message))
        return SendResult("sent", "ok", 1)


def _settings(
    *,
    targets: tuple[str, ...] = ("room-one",),
    policy: SharePolicySettings | None = None,
) -> SharingSettings:
    return SharingSettings(
        enabled=True,
        destinations=tuple(
            ShareDestinationSettings(transport="fake", target=target)
            for target in targets
        ),
        policy=policy
        or SharePolicySettings(
            delivery=ShareDeliverySettings(
                min_interval_minutes=10,
                immediate_score=4.0,
            ),
            window=WindowSharePolicySettings(
                window_minutes=60,
                max_messages_per_window=2,
            )
        ),
    )


def _share(
    score: float,
    index: int,
    *,
    general_score: float | None = None,
    hotlist_title_count: int | None = None,
    hotlist_score: float = 0,
) -> dict[str, object]:
    share: dict[str, object] = {
        "topic_id": f"topic-{index}",
        "title": f"title-{index}",
        "score": score,
        "text": f"message-{index}",
        "url": f"https://example.com/{index}",
        "comment": f"comment-{index}",
        "comment_type": "platform",
    }
    if general_score is not None:
        share["general_score"] = general_score
    if hotlist_title_count is not None:
        share["hotlist_title_count"] = hotlist_title_count
    if hotlist_score:
        share.update(hotlist_score=hotlist_score, relation="new")
    return share


def _jobs(database: Path) -> list[dict[str, object]]:
    connection = connect_database(database)
    try:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM share_jobs ORDER BY destination_id, share_group_id, share_index"
            )
        ]
    finally:
        connection.close()


def _shared_content(database: Path) -> list[dict[str, object]]:
    connection = connect_database(database)
    try:
        return [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM shared_content_review ORDER BY shared_at, job_id"
            )
        ]
    finally:
        connection.close()


def _dispatcher(
    tmp_path: Path,
    current_time,
    *,
    targets=("room-one",),
    policy: SharePolicySettings | None = None,
    transport: FakeTransport | None = None,
    monotonic=None,
    sleep=None,
):
    database = tmp_path / "agentscroll.sqlite3"
    selected_transport = transport or FakeTransport()
    dispatcher = ShareDispatcher(
        _settings(targets=targets, policy=policy),
        transports={"fake": selected_transport},
        database_path=database,
        sharing_output_dir=tmp_path / "sharing",
        now=lambda: current_time[0],
        monotonic=monotonic,
        sleep=sleep,
    )
    scheduler = BlockingScheduler(timezone=timezone.utc)
    dispatcher.attach_scheduler(scheduler)
    return dispatcher, scheduler, database, selected_transport


def test_rolling_window_and_minimum_interval() -> None:
    base = datetime(2026, 8, 31, tzinfo=timezone.utc)
    now = base + timedelta(minutes=58)
    reservations = [base, base + timedelta(minutes=10)]

    first = _earliest_normal_time(
        now=now,
        reservations=reservations,
        window=timedelta(minutes=60),
        limit=2,
        min_interval=timedelta(minutes=10),
    )
    second = _earliest_normal_time(
        now=now,
        reservations=reservations + [first],
        window=timedelta(minutes=60),
        limit=2,
        min_interval=timedelta(minutes=10),
    )

    assert first == base + timedelta(minutes=60)
    assert second == base + timedelta(minutes=70)


def test_batch_is_persisted_and_bounded_without_reading_review_files(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    review_dir = tmp_path / "shares"
    review_dir.mkdir()
    (review_dir / "old_即时分享批次.json").write_text("{}", encoding="utf-8")
    dispatcher, _scheduler, database, _transport = _dispatcher(tmp_path, now)

    result = dispatcher.submit_shares(
        "batch-1",
        now[0],
        [_share(score, index) for index, score in enumerate([4.0, 3.8, 3.5, 3.4])],
    )

    assert result["bypass_scheduled"] == 1
    assert result["normal_scheduled"] == 2
    assert result["dropped"] == 1
    jobs = _jobs(database)
    assert len(jobs) == 4
    assert [job["status"] for job in jobs].count("waiting") == 3
    normal_due = [
        datetime.fromisoformat(str(job["due_at"]))
        for job in jobs
        if not job["bypass"] and job["status"] == "waiting"
    ]
    assert normal_due == [
        now[0],
        now[0] + timedelta(minutes=10),
    ]
    immediate = next(job for job in jobs if job["bypass"])
    assert immediate["due_at"] == now[0].isoformat()


def test_share_jobs_record_why_each_share_was_selected(tmp_path: Path) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    dispatcher, _scheduler, database, _transport = _dispatcher(tmp_path, now)

    dispatcher.submit_shares(
        "batch-1",
        now[0],
        [
            _share(3.5, 0),
            _share(4.0, 1),
            _share(4.0, 2, hotlist_title_count=3, hotlist_score=4),
        ],
    )

    assert [job["share_trigger"] for job in _jobs(database)] == [
        "normal",
        "llm_major",
        "hotlist_title_count",
    ]

    connection = sqlite3.connect(database)
    connection.executescript(
        """
        DROP VIEW shared_content_review;
        CREATE VIEW shared_content_review AS
            SELECT job_id FROM share_jobs WHERE status = 'sent';
        UPDATE share_jobs SET status = 'sent';
        """
    )
    connection.close()

    review = {row["job_id"]: row for row in _shared_content(database)}
    assert {
        job["share_index"]: review[job["job_id"]]["share_trigger"]
        for job in _jobs(database)
    } == {0: "normal", 1: "llm_major", 2: "hotlist_title_count"}
    assert json.loads(review[_jobs(database)[2]["job_id"]]["share_rules"]) == [
        "general_score", "hotlist_title_count"
    ]


@pytest.mark.parametrize("mode", ["window", "score_only"])
@pytest.mark.parametrize("immediate_score", [None, 3.5, 4])
@pytest.mark.parametrize("floor", [3, 3.5, 4])
def test_hotlist_delivery_uses_applied_floor_not_title_count(
    tmp_path: Path, mode: str, immediate_score: float | None, floor: float,
) -> None:
    now = [datetime(2026, 9, 6, tzinfo=timezone.utc)]
    policy = SharePolicySettings.model_validate({
        "mode": mode,
        mode: {"min_score": 3},
        "delivery": {"immediate_score": immediate_score},
    })
    dispatcher, _, database, _ = _dispatcher(tmp_path, now, policy=policy)
    dispatcher.submit_shares("batch", now[0], [
        _share(floor, 0, general_score=2.8, hotlist_title_count=3, hotlist_score=floor),
        _share(3, 1, general_score=3, hotlist_title_count=5),
    ])
    jobs = _jobs(database)
    immediate = immediate_score is not None and floor >= immediate_score
    assert jobs[0]["bypass"] == int(immediate)
    assert jobs[1]["bypass"] == 0
    assert jobs[1]["share_trigger"] == "normal"
    payload = json.loads(jobs[0]["payload_json"])
    assert payload["general_score"] == 2.8
    assert payload["share_rules"] == ["hotlist_title_count"]
    assert payload["hotlist_score"] == floor
    assert payload["delivery_reasons"] == (["hotlist_title_count"] if immediate else [])


@pytest.mark.parametrize("floor", [3, 3.5, 4])
def test_dispatcher_rejects_hotlist_floor_on_update(tmp_path: Path, floor: float) -> None:
    now = [datetime(2026, 9, 6, tzinfo=timezone.utc)]
    dispatcher, _, _, _ = _dispatcher(tmp_path, now)
    share = _share(floor, 0, general_score=2.8, hotlist_score=floor)
    share["relation"] = "update"
    with pytest.raises(ValueError, match="即时分享批次字段错误"):
        dispatcher.submit_shares("batch", now[0], [share])


def test_v1_database_migrates_share_trigger_column(tmp_path: Path) -> None:
    database = tmp_path / "state.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE share_jobs (
            job_id TEXT PRIMARY KEY,
            share_group_id TEXT,
            topic_id TEXT,
            destination_id TEXT,
            transport TEXT,
            target TEXT,
            share_index INTEGER,
            score REAL,
            due_at TEXT,
            expires_at TEXT,
            bypass INTEGER,
            status TEXT,
            reserved_at TEXT,
            finished_at TEXT,
            result_detail TEXT,
            payload_json TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        PRAGMA user_version = 1;
        """
    )
    connection.executemany(
        "INSERT INTO share_jobs(job_id, payload_json) VALUES (?, ?)",
        [
            ("ordinary", '{"general_score":3.5}'),
            ("major", '{"general_score":4}'),
        ],
    )
    connection.commit()
    connection.close()

    migrated = connect_database(database)
    try:
        rows = migrated.execute(
            "SELECT job_id, share_trigger FROM share_jobs ORDER BY job_id"
        ).fetchall()
        version = migrated.execute("PRAGMA user_version").fetchone()[0]
    finally:
        migrated.close()

    assert version == 3
    assert [(row["job_id"], row["share_trigger"]) for row in rows] == [
        ("major", "llm_major"),
        ("ordinary", "normal"),
    ]


def test_window_filters_by_final_score_before_scheduling(tmp_path: Path) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    policy = SharePolicySettings(
        window=WindowSharePolicySettings(min_score=3.3),
        score_only=ScoreOnlySharePolicySettings(min_score=4.0),
    )
    dispatcher, _scheduler, database, _transport = _dispatcher(
        tmp_path, now, policy=policy
    )

    result = dispatcher.submit_shares(
        "batch-1", now[0],
        [_share(3.2, 0), _share(3.3, 1, general_score=3.0), _share(4.0, 2)],
    )

    assert result["dropped"] == 1
    assert result["normal_scheduled"] == 1
    assert result["bypass_scheduled"] == 1
    jobs = _jobs(database)
    assert jobs[0]["result_detail"] == "score_below_threshold"
    assert jobs[1]["status"] == "waiting"
    assert jobs[1]["due_at"] == now[0].isoformat()
    assert jobs[2]["bypass"] == 1


def test_window_rechecks_minimum_score_before_send(tmp_path: Path) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    dispatcher, _scheduler, database, transport = _dispatcher(tmp_path, now)
    dispatcher.submit_shares("batch-1", now[0], [_share(3.2, 0)])
    job = _jobs(database)[0]
    assert job["status"] == "waiting"

    dispatcher.settings.policy.window.min_score = 3.3
    dispatcher._execute_job(str(job["job_id"]))

    assert _jobs(database)[0]["status"] == "dropped"
    assert _jobs(database)[0]["result_detail"] == "score_below_threshold"
    assert transport.messages == []


def test_score_only_sends_every_share_at_or_above_threshold_without_time_limits(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    policy = SharePolicySettings(
        mode="score_only",
        delivery=ShareDeliverySettings(
            min_interval_minutes=10,
            immediate_score=4.0,
        ),
        window=WindowSharePolicySettings(
            window_minutes=60,
            max_messages_per_window=1,
        ),
        score_only=ScoreOnlySharePolicySettings(min_score=3.8),
    )
    dispatcher, _scheduler, database, transport = _dispatcher(
        tmp_path, now, policy=policy
    )

    result = dispatcher.submit_shares(
        "batch-1",
        now[0] - timedelta(hours=2),
        [_share(score, index) for index, score in enumerate([3.9, 3.8, 3.7])],
    )

    assert result == {
        "status": "planned",
        "share_group_id": "batch-1",
        "destination_count": 1,
        "bypass_scheduled": 0,
        "normal_scheduled": 2,
        "dropped": 1,
    }
    jobs = _jobs(database)
    assert [job["status"] for job in jobs] == ["waiting", "waiting", "dropped"]
    assert [job["result_detail"] for job in jobs] == [
        None,
        None,
        "score_below_threshold",
    ]
    assert [job["due_at"] for job in jobs[:2]] == [
        now[0].isoformat(),
        (now[0] + timedelta(minutes=10)).isoformat(),
    ]

    dispatcher._execute_job(str(jobs[0]["job_id"]))
    now[0] += timedelta(minutes=10)
    dispatcher._execute_job(str(jobs[1]["job_id"]))

    assert [job["status"] for job in _jobs(database)] == ["sent", "sent", "dropped"]
    assert transport.messages == [
        ("room-one", "message-0\nhttps://example.com/0"),
        ("room-one", "comment-0"),
        ("room-one", "message-1\nhttps://example.com/1"),
        ("room-one", "comment-1"),
    ]


def test_immediate_share_does_not_consume_ordinary_limits(tmp_path: Path) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    policy = SharePolicySettings(
        delivery=ShareDeliverySettings(
            min_interval_minutes=10,
            immediate_score=4.0,
        ),
        window=WindowSharePolicySettings(
            window_minutes=60,
            max_messages_per_window=1,
        ),
    )
    dispatcher, _scheduler, database, _transport = _dispatcher(
        tmp_path, now, policy=policy
    )
    dispatcher.submit_shares("batch-1", now[0], [_share(4.0, 0)])
    immediate = _jobs(database)[0]
    dispatcher._execute_job(str(immediate["job_id"]))

    result = dispatcher.submit_shares("batch-2", now[0], [_share(3.9, 1)])

    ordinary = _jobs(database)[1]
    assert result["normal_scheduled"] == 1
    assert ordinary["status"] == "waiting"
    assert ordinary["due_at"] == now[0].isoformat()


def test_interest_score_is_eligible_but_does_not_grant_immediate_bypass(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    policy = SharePolicySettings(
        delivery=ShareDeliverySettings(
            min_interval_minutes=10,
            immediate_score=3.5,
        ),
        window=WindowSharePolicySettings(
            window_minutes=60,
            max_messages_per_window=1,
        ),
    )
    dispatcher, _scheduler, database, _transport = _dispatcher(
        tmp_path, now, policy=policy
    )

    result = dispatcher.submit_shares(
        "batch-1",
        now[0],
        [_share(3.9, 0, general_score=2.7)],
    )

    assert result["normal_scheduled"] == 1
    assert result["bypass_scheduled"] == 0
    assert _jobs(database)[0]["bypass"] == 0


def test_same_destination_sends_each_body_and_comment_as_one_group(
    tmp_path: Path,
) -> None:
    class BlockingBodyTransport(FakeTransport):
        def __init__(self) -> None:
            super().__init__()
            self.first_body_started = Event()
            self.release_first_body = Event()
            self.second_body_started = Event()

        def send(self, target: str, message: str) -> SendResult:
            self.messages.append((target, message))
            if message.startswith("message-0\n"):
                self.first_body_started.set()
                self.release_first_body.wait(timeout=2)
            elif message.startswith("message-1\n"):
                self.second_body_started.set()
            return SendResult("sent", "ok", 1)

    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    policy = SharePolicySettings(
        delivery=ShareDeliverySettings(
            min_interval_minutes=10,
            immediate_score=4.0,
            immediate_interval_seconds=0,
        )
    )
    transport = BlockingBodyTransport()
    dispatcher, _scheduler, database, _transport = _dispatcher(
        tmp_path,
        now,
        policy=policy,
        transport=transport,
    )
    dispatcher.submit_shares("batch-1", now[0], [_share(4.0, 0), _share(4.0, 1)])
    jobs = _jobs(database)
    second_worker_started = Event()

    def execute_second() -> None:
        second_worker_started.set()
        dispatcher._execute_job(str(jobs[1]["job_id"]))

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(dispatcher._execute_job, str(jobs[0]["job_id"]))
        assert transport.first_body_started.wait(timeout=1)
        second = executor.submit(execute_second)
        assert second_worker_started.wait(timeout=1)
        try:
            assert not transport.second_body_started.wait(timeout=0.2)
        finally:
            transport.release_first_body.set()
        first.result(timeout=2)
        second.result(timeout=2)

    assert transport.messages == [
        ("room-one", "message-0\nhttps://example.com/0"),
        ("room-one", "comment-0"),
        ("room-one", "message-1\nhttps://example.com/1"),
        ("room-one", "comment-1"),
    ]


def test_immediate_interval_separates_adjacent_immediate_and_ordinary_shares(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    monotonic = [100.0]
    waits: list[float] = []

    def fake_sleep(seconds: float) -> None:
        waits.append(seconds)
        monotonic[0] += seconds

    dispatcher, _scheduler, database, transport = _dispatcher(
        tmp_path,
        now,
        monotonic=lambda: monotonic[0],
        sleep=fake_sleep,
    )
    dispatcher.submit_shares(
        "batch-1",
        now[0],
        [_share(4.0, 0), _share(4.0, 1), _share(3.9, 2)],
    )

    for job in _jobs(database):
        dispatcher._execute_job(str(job["job_id"]))

    assert waits == [3.0, 3.0]
    assert transport.messages == [
        ("room-one", "message-0\nhttps://example.com/0"),
        ("room-one", "comment-0"),
        ("room-one", "message-1\nhttps://example.com/1"),
        ("room-one", "comment-1"),
        ("room-one", "message-2\nhttps://example.com/2"),
        ("room-one", "comment-2"),
    ]


def test_destinations_are_independent_and_new_batch_supersedes_waiting_normal(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    dispatcher, scheduler, database, _transport = _dispatcher(
        tmp_path,
        now,
        targets=("room-one", "room-two"),
    )
    result = dispatcher.submit_shares(
        "batch-1", now[0], [_share(3.9, 0), _share(3.8, 1)]
    )
    assert result["normal_scheduled"] == 4

    now[0] += timedelta(minutes=5)
    result = dispatcher.submit_shares("batch-2", now[0], [_share(3.7, 2)])

    assert result["normal_scheduled"] == 2
    jobs = _jobs(database)
    for destination_id in {str(job["destination_id"]) for job in jobs}:
        destination_jobs = [
            job for job in jobs if job["destination_id"] == destination_id
        ]
        assert sum(job["status"] == "superseded" for job in destination_jobs) == 2
        waiting = [job for job in destination_jobs if job["status"] == "waiting"]
        assert len(waiting) == 1
        assert waiting[0]["share_group_id"] == "batch-2"
    assert len(scheduler.get_jobs()) == 2


def test_dispatcher_sends_frozen_payload_and_records_quota(tmp_path: Path) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    dispatcher, _scheduler, database, transport = _dispatcher(tmp_path, now)
    dispatcher.submit_shares("batch-1", now[0], [_share(3.9, 0)])
    job = _jobs(database)[0]
    assert _shared_content(database) == []

    dispatcher._execute_job(str(job["job_id"]))

    sent = _jobs(database)[0]
    assert sent["status"] == "sent"
    assert sent["reserved_at"] == now[0].isoformat(timespec="seconds")
    assert transport.messages == [
        ("room-one", "message-0\nhttps://example.com/0"),
        ("room-one", "comment-0"),
    ]
    review = _shared_content(database)
    assert len(review) == 1
    assert review[0] == {
        "shared_at": now[0].isoformat(timespec="seconds"),
        "title": "title-0",
        "label": None,
        "share_score": 3.9,
        "share_trigger": "normal",
        "general_share_score": 3.9,
        "interest_share_score": None,
        "hotlist_share_score": None,
        "share_rules": '["general_score"]',
        "delivery_mode": "normal",
        "delivery_reasons": "[]",
        "share_text": "message-0",
        "source_url": "https://example.com/0",
        "comment": "comment-0",
        "comment_type": "platform",
        "source_id": None,
        "comment_id": None,
        "transport": "fake",
        "target": "room-one",
        "destination_id": sent["destination_id"],
        "topic_id": "topic-0",
        "share_group_id": "batch-1",
        "job_id": sent["job_id"],
    }


def test_failed_image_preserves_successful_text_delivery(tmp_path, monkeypatch) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    dispatcher, _scheduler, database, transport = _dispatcher(tmp_path, now)
    image_urls = ["https://images.example.com/photo.jpg"]

    def send_image(target, urls, *, referer, text, comment):
        assert (text, comment) == ("message-0", "comment-0")
        assert (target, urls, referer) == ("room-one", image_urls, "https://example.com/0")
        assert transport.messages == [
            ("room-one", "message-0\nhttps://example.com/0"),
            ("room-one", "comment-0"),
        ]
        return SendResult("failed", "no_usable_image", 0)

    monkeypatch.setattr(transport, "send_image", send_image, raising=False)
    dispatcher.submit_shares("batch-1", now[0], [{**_share(3.9, 0), "image_urls": image_urls}])
    dispatcher._execute_job(str(_jobs(database)[0]["job_id"]))

    job = _jobs(database)[0]
    assert job["status"] == "sent"
    assert job["result_detail"] == "ok:image_failed:no_usable_image"


def test_restart_marks_inflight_as_unknown_without_resending(tmp_path: Path) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    dispatcher, _scheduler, database, _transport = _dispatcher(tmp_path, now)
    dispatcher.submit_shares("batch-1", now[0], [_share(3.9, 0)])
    job = _jobs(database)[0]
    with database_transaction(database, immediate=True) as connection:
        connection.execute(
            """
            UPDATE share_jobs
            SET status = 'inflight', reserved_at = ?, updated_at = ?
            WHERE job_id = ?
            """,
            (now[0].isoformat(), now[0].isoformat(), job["job_id"]),
        )

    restarted = ShareDispatcher(
        _settings(),
        transports={"fake": FakeTransport()},
        database_path=database,
        sharing_output_dir=tmp_path / "sharing",
        now=lambda: now[0],
    )
    restarted.attach_scheduler(BlockingScheduler(timezone=timezone.utc))

    recovered = _jobs(database)[0]
    assert recovered["status"] == "unknown"
    assert recovered["reserved_at"] == now[0].isoformat()


def test_share_group_submission_is_idempotent(tmp_path: Path) -> None:
    now = [datetime(2026, 8, 31, 4, 0, tzinfo=timezone.utc)]
    dispatcher, _scheduler, database, _transport = _dispatcher(tmp_path, now)
    dispatcher.submit_shares("batch-1", now[0], [_share(3.9, 0)])

    result = dispatcher.submit_shares("batch-1", now[0], [_share(3.9, 0)])

    assert result["status"] == "already_processed"
    assert len(_jobs(database)) == 1
