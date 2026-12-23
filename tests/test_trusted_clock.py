from __future__ import annotations

import datetime as dt
from email.utils import format_datetime

from trusted_clock import TrustedClock


class FakeResponse:
    def __init__(self, date: str, status: int = 200):
        self.headers = {"Date": date}
        self.status_code = status
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("HTTP failure")

    def close(self):
        self.closed = True


def test_clock_uses_https_date_quorum_and_monotonic_time():
    now = [100.0]
    fixed = dt.datetime(2026, 12, 23, 8, 30, 0, tzinfo=dt.timezone.utc)

    def get(url, **kwargs):
        offset = 1 if "cloudflare" in url else 0
        return FakeResponse(format_datetime(fixed + dt.timedelta(seconds=offset), usegmt=True))

    clock = TrustedClock(
        sources=("https://google.test/", "https://cloudflare.test/"),
        request_get=get,
        monotonic=lambda: now[0],
    )
    assert clock.synchronize() is True
    first = clock.now_utc()
    assert first is not None
    now[0] += 12.5
    second = clock.now_utc()
    assert second is not None
    assert 12.4 <= (second - first).total_seconds() <= 12.6
    assert clock.status()["trusted"] is True


def test_clock_refuses_single_source_and_keeps_unavailable_state():
    def get(url, **kwargs):
        return FakeResponse(format_datetime(dt.datetime(2026, 12, 23, tzinfo=dt.timezone.utc), usegmt=True))

    clock = TrustedClock(sources=("https://one.test/", "https://two.test/"), request_get=lambda url, **kw: (
        get(url) if "one" in url else (_ for _ in ()).throw(RuntimeError("offline"))
    ))
    assert clock.synchronize() is False
    assert clock.now_utc() is None
    assert clock.status()["state"] == "unavailable"


def test_clock_expires_after_holdover_without_using_wall_clock():
    now = [100.0]
    stamp = dt.datetime(2026, 12, 23, tzinfo=dt.timezone.utc)

    def get(url, **kwargs):
        return FakeResponse(format_datetime(stamp, usegmt=True))

    clock = TrustedClock(
        sources=("https://one.test/", "https://two.test/"),
        request_get=get,
        monotonic=lambda: now[0],
        max_holdover_seconds=60,
        refresh_seconds=30,
    )
    assert clock.synchronize()
    now[0] += 61
    assert clock.now_utc() is not None  # monotonic estimate remains available for diagnostics
    assert clock.is_trusted() is False  # but is no longer safe for timestamped writes


def test_clock_resynchronization_never_moves_time_backwards():
    now = [100.0]
    advertised = [dt.datetime(2026, 12, 23, 8, 30, 0, tzinfo=dt.timezone.utc)]

    def get(url, **kwargs):
        return FakeResponse(format_datetime(advertised[0], usegmt=True))

    clock = TrustedClock(
        sources=("https://one.test/", "https://two.test/"),
        request_get=get,
        monotonic=lambda: now[0],
    )
    assert clock.synchronize()
    now[0] += 15
    before = clock.now_utc()
    advertised[0] -= dt.timedelta(seconds=30)  # upstream Date headers lag the current anchor
    assert clock.synchronize()
    after = clock.now_utc()
    assert before is not None and after is not None
    assert after >= before
