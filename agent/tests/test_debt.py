"""第 52 天：recovery/debt.py 清理债务再消费单测（协议 v1.2 §2.7）。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from recovery.debt import settle_cleanup_debts
from recovery.orphan import scan_lab_groups


class FakeControlClient:
    def __init__(
        self,
        debts: list[str] | None = None,
        *,
        ack_error_eids: set[str] | None = None,
        fetch_error: Exception | None = None,
    ) -> None:
        self.debts = debts or []
        self.acks: list[tuple[str, bool, list | None]] = []
        self._ack_error_eids = ack_error_eids or set()
        self._fetch_error = fetch_error

    def get_cleanup_debts(self) -> list[str]:
        if self._fetch_error is not None:
            raise self._fetch_error
        return list(self.debts)

    def send_cleanup_ack(self, eid: str, cleaned: bool, leftovers: list[str] | None = None) -> None:
        self.acks.append((eid, cleaned, leftovers))
        if eid in self._ack_error_eids:
            raise RuntimeError(f"ack down: {eid}")


def fake_docker(groups: list[tuple[str, str]], *, list_error: Exception | None = None):
    def _list(**_kwargs: Any) -> list:
        if list_error is not None:
            raise list_error
        return [
            SimpleNamespace(labels={"brp.task": t, "brp.execution": e, "brp.role": "broker"})
            for t, e in groups
        ]

    # scan 对容器/卷/网络三路调用同一分组规则：卷与网络走 attrs["Labels"]
    def _list_attrs(**_kwargs: Any) -> list:
        if list_error is not None:
            raise list_error
        return [SimpleNamespace(attrs={"Labels": {"brp.task": t, "brp.execution": e}}) for t, e in groups]

    return SimpleNamespace(
        containers=SimpleNamespace(list=_list),
        volumes=SimpleNamespace(list=_list_attrs),
        networks=SimpleNamespace(list=_list_attrs),
    )


EID_A = "11111111-2222-3333-4444-555555555555"
EID_B = "11111111-2222-3333-4444-666666666666"


def test_package_export_identity() -> None:
    import agent.recovery as pkg_recovery
    import agent.recovery.debt as pkg_debt

    assert pkg_recovery.settle_cleanup_debts is pkg_debt.settle_cleanup_debts


def test_scan_lab_groups_returns_pairs() -> None:
    docker = fake_docker([("t1", EID_A), ("t2", EID_B)])
    assert scan_lab_groups(docker) == {("t1", EID_A), ("t2", EID_B)}


def test_settles_only_physically_clean_eids() -> None:
    client = FakeControlClient(debts=[EID_A, EID_B])
    # EID_B 仍有资源残留（清扫失败组）——不 ack
    docker = fake_docker([("t2", EID_B)])

    outcome = settle_cleanup_debts(client, docker)

    assert outcome == {EID_A: "settled", EID_B: "resources_remain"}
    assert client.acks == [(EID_A, True, [])]


def test_no_debts_means_no_acks() -> None:
    client = FakeControlClient(debts=[])
    outcome = settle_cleanup_debts(client, fake_docker([]))
    assert outcome == {}
    assert client.acks == []


def test_fetch_error_skips_reconciliation() -> None:
    client = FakeControlClient(fetch_error=RuntimeError("go down"))
    outcome = settle_cleanup_debts(client, fake_docker([]))
    assert outcome == {}
    assert client.acks == []


def test_scan_error_skips_reconciliation() -> None:
    client = FakeControlClient(debts=[EID_A])
    outcome = settle_cleanup_debts(client, fake_docker([], list_error=RuntimeError("docker down")))
    assert outcome == {}
    assert client.acks == []


def test_ack_failure_continues_to_next_debt() -> None:
    client = FakeControlClient(debts=[EID_A, EID_B], ack_error_eids={EID_A})

    outcome = settle_cleanup_debts(client, fake_docker([]))

    assert outcome == {EID_A: "ack_failed", EID_B: "settled"}
    assert [eid for eid, _, _ in client.acks] == [EID_A, EID_B]
