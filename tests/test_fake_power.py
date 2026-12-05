import pytest

from minihci.driver.base import DomainSpec, DriverError, PowerState
from minihci.driver.fake import FakeDriver

A, B = "fake://a", "fake://b"
BMC = "ipmi://bmc-a"


def make() -> FakeDriver:
    d = FakeDriver()
    d.add_host(A, 8, 16384)
    d.add_host(B, 8, 16384)
    d.create_disk_overlay("/b", "/b")
    d.create_disk_overlay("/b", "/v.qcow2")
    d.define_domain(A, DomainSpec(name="v", vcpus=1, mem_mb=128, disk_path="/v.qcow2"))
    d.start_domain(A, "v")
    return d


def test_power_off_idempotent():
    d = make()
    d.power_off(BMC, A)
    d.power_off(BMC, A)
    assert d.power_status(BMC, A) == PowerState.OFF


def test_power_status_unknown_when_bmc_down():
    d = make()
    d.fake_bmc_down(BMC)
    assert d.power_status(BMC, A) == PowerState.UNKNOWN
    d.fake_bmc_up(BMC)
    assert d.power_status(BMC, A) == PowerState.ON


def test_power_off_raises_when_bmc_down():
    from minihci.driver.base import HostUnreachable

    d = make()
    d.fake_bmc_down(BMC)
    with pytest.raises(HostUnreachable):
        d.power_off(BMC, A)
    assert d.power_status("ipmi://other", A) == PowerState.ON


def test_partition_keeps_domain_running():
    d = make()
    d.partition_host(A)
    assert d.ping(A) is False
    assert d.running_copies("v") == [A]
    d.heal_host(A)
    assert d.ping(A) is True


def test_power_off_partitioned_host_stops_copies():
    d = make()
    d.partition_host(A)
    d.power_off(BMC, A)
    assert d.running_copies("v") == []


def test_injected_power_off_failure():
    d = make()
    d.fail["power_off"] = 1
    with pytest.raises(DriverError, match="injected"):
        d.power_off(BMC, A)
    d.power_off(BMC, A)
