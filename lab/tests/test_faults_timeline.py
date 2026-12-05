"""第 54 天：lab/helpers/faults_timeline.py 八键时间线构造单测（纯函数）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from lab.helpers.faults_timeline import build_fault_record

INJECTED = datetime(2026, 12, 5, 10, 0, 10, 500000, tzinfo=UTC)
RECOVERED = datetime(2026, 12, 5, 10, 0, 25, 100000, tzinfo=UTC)
VERIFIED = datetime(2026, 12, 5, 10, 0, 33, 400000, tzinfo=UTC)


def test_recovered_ok_record_has_all_eight_keys_explicit() -> None:
    record = build_fault_record(
        strategy="consumer_kill",
        target="brp_t54_consumer",
        injected_at=INJECTED,
        recovered_at=RECOVERED,
        verified_at=VERIFIED,
        recovered=True,
        verified=True,
    )
    assert set(record) == {
        "strategy", "target", "injected_at", "recovered_at",
        "verified_at", "status", "recovery_status", "error",
    }
    assert record["status"] == "recovered"
    assert record["recovery_status"] == "ok"
    assert record["error"] is None
    # 时间戳为 ISO8601 带时区（协议 §2.5.2：Go 侧 RFC3339 须大写 T、+00:00）
    assert record["injected_at"] == "2026-12-05T10:00:10.500000+00:00"
    assert record["recovered_at"] == "2026-12-05T10:00:25.100000+00:00"
    assert record["verified_at"] == "2026-12-05T10:00:33.400000+00:00"


def test_recovered_but_verify_failed() -> None:
    record = build_fault_record(
        strategy="consumer_kill",
        target="brp_t54_consumer",
        injected_at=INJECTED,
        recovered_at=RECOVERED,
        verified_at=None,
        recovered=True,
        verified=False,
    )
    assert record["status"] == "recovered"
    assert record["recovery_status"] == "recovery_failed"
    assert record["verified_at"] is None


def test_still_injected_at_report_time() -> None:
    record = build_fault_record(
        strategy="consumer_kill",
        target="brp_t54_consumer",
        injected_at=INJECTED,
        recovered_at=None,
        verified_at=None,
        recovered=False,
        verified=False,
    )
    assert record["status"] == "injected"
    assert record["recovery_status"] is None
    assert record["recovered_at"] is None and record["verified_at"] is None


def test_inject_failed_record() -> None:
    record = build_fault_record(
        strategy="consumer_kill",
        target="brp_t54_consumer",
        injected_at=None,
        recovered_at=None,
        verified_at=None,
        recovered=False,
        verified=False,
        error="container not running",
    )
    assert record["status"] == "failed"
    assert record["recovery_status"] is None
    assert record["error"] == "container not running"


@pytest.mark.parametrize(
    "kwargs",
    [
        # recovered 但缺 recovered_at：自洽破坏
        {"injected_at": INJECTED, "recovered_at": None, "verified_at": None, "recovered": True, "verified": False},
        # ok 但缺 verified_at：自洽破坏
        {"injected_at": INJECTED, "recovered_at": RECOVERED, "verified_at": None, "recovered": True, "verified": True},
        # 未注入却有恢复时间
        {"injected_at": None, "recovered_at": RECOVERED, "verified_at": None, "recovered": True, "verified": False},
    ],
)
def test_inconsistent_timeline_raises(kwargs: dict) -> None:
    with pytest.raises(ValueError, match="自洽"):
        build_fault_record(strategy="s", target="t", **kwargs)


def test_reversed_timestamps_rejected() -> None:
    with pytest.raises(ValueError, match="先后"):
        build_fault_record(
            strategy="s",
            target="t",
            injected_at=RECOVERED,
            recovered_at=INJECTED,
            verified_at=VERIFIED,
            recovered=True,
            verified=True,
        )
    with pytest.raises(ValueError, match="先后"):
        build_fault_record(
            strategy="s",
            target="t",
            injected_at=INJECTED,
            recovered_at=VERIFIED,
            verified_at=RECOVERED,
            recovered=True,
            verified=True,
        )


def test_naive_datetimes_rejected() -> None:
    naive = datetime(2026, 12, 5, 10, 0, 10)
    with pytest.raises(ValueError, match="时区"):
        build_fault_record(
            strategy="s", target="t",
            injected_at=naive, recovered_at=None, verified_at=None,
            recovered=False, verified=False,
        )


def test_truncated_iso_still_parses_as_rfc3339() -> None:
    """秒级截断形态（timedelta 运算产物）同样合法输出。"""
    record = build_fault_record(
        strategy="s", target="t",
        injected_at=INJECTED, recovered_at=RECOVERED + timedelta(seconds=1),
        verified_at=VERIFIED + timedelta(seconds=1),
        recovered=True, verified=True,
    )
    assert record["recovered_at"] == "2026-12-05T10:00:26.100000+00:00"
