"""Network-verified UTC clock independent of the host wall clock.

A small quorum of HTTPS Date headers establishes an anchor. After that, time is
advanced with ``time.monotonic()`` so changing Windows' clock or a timezone does
not move sensor timestamps, online deadlines, or audit schedules.

A newly started process without a trusted network time source deliberately
cannot persist timestamped sensor samples. There is no safe way to infer the
calendar date while offline after a reboot.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

import requests

UTC = dt.timezone.utc

DEFAULT_TIME_SOURCES = (
    "https://www.google.com/generate_204",
    "https://www.cloudflare.com/cdn-cgi/trace",
    "https://api.github.com/zen",
    "https://www.microsoft.com/robots.txt",
)


class TrustedClock:
    """A UTC clock disciplined by multiple independently hosted HTTPS servers."""

    def __init__(
        self,
        sources: tuple[str, ...] = DEFAULT_TIME_SOURCES,
        *,
        required_sources: int = 2,
        agreement_seconds: float = 12.0,
        refresh_seconds: int = 300,
        max_holdover_seconds: int = 24 * 60 * 60,
        request_get: Callable[..., Any] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sources = tuple(dict.fromkeys(str(url) for url in sources if str(url).startswith("https://")))
        self.required_sources = max(2, int(required_sources))
        self.agreement_seconds = max(1.0, float(agreement_seconds))
        self.refresh_seconds = max(30, int(refresh_seconds))
        self.max_holdover_seconds = max(self.refresh_seconds * 2, int(max_holdover_seconds))
        self._request_get = request_get or requests.get
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._anchor_utc: dt.datetime | None = None
        self._anchor_monotonic: float | None = None
        self._last_sync_monotonic: float | None = None
        self._last_sync_sources: tuple[str, ...] = ()
        self._last_sync_rtt_ms: float | None = None
        self._last_error: str | None = "Network time has not been verified yet"
        self._sync_count = 0

    @staticmethod
    def parse_http_date(value: str | None) -> dt.datetime:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("time source did not return an HTTP Date header")
        parsed = email.utils.parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def _probe(self, url: str) -> tuple[float, str, float]:
        started = self._monotonic()
        response = self._request_get(
            url,
            headers={
                "Cache-Control": "no-cache, no-store, max-age=0",
                "Pragma": "no-cache",
                "User-Agent": "PySmartHome-PC/5.0 trusted-clock",
            },
            timeout=(2.0, 4.0),
            stream=True,
        )
        try:
            response.raise_for_status()
            server_time = self.parse_http_date(response.headers.get("Date"))
            finished = self._monotonic()
            rtt = max(0.0, finished - started)
            # The Date header has one-second precision. Midpoint compensation
            # avoids systematically underestimating time by network latency.
            epoch = server_time.timestamp() + (rtt / 2.0)
            return epoch, url, rtt
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()

    def synchronize(self) -> bool:
        """Synchronize only when at least two HTTPS sources agree on UTC."""
        if len(self.sources) < self.required_sources:
            with self._lock:
                self._last_error = "Not enough configured HTTPS time sources for quorum"
            return False

        results: list[tuple[float, str, float]] = []
        errors: list[str] = []
        with ThreadPoolExecutor(max_workers=min(4, len(self.sources))) as pool:
            futures = {pool.submit(self._probe, url): url for url in self.sources}
            for future in as_completed(futures):
                try:
                    results.append(future.result())
                except Exception as exc:  # each source is independent
                    errors.append(f"{futures[future].split('/')[2]}: {type(exc).__name__}")

        results.sort(key=lambda item: item[0])
        best_cluster: list[tuple[float, str, float]] = []
        for start_index in range(len(results)):
            cluster: list[tuple[float, str, float]] = []
            for item in results[start_index:]:
                if item[0] - results[start_index][0] <= self.agreement_seconds:
                    cluster.append(item)
                else:
                    break
            if len(cluster) > len(best_cluster):
                best_cluster = cluster

        if len(best_cluster) < self.required_sources:
            detail = "; ".join(errors[:3]) or "available servers did not agree"
            with self._lock:
                self._last_error = f"Trusted time quorum unavailable ({len(results)}/{len(self.sources)} replies): {detail}"
            return False

        epoch = statistics.median(item[0] for item in best_cluster)
        anchor = dt.datetime.fromtimestamp(epoch, UTC)
        anchor_mono = self._monotonic()
        with self._lock:
            # Never step the disciplined clock backwards. A small negative
            # refresh delta is normal because HTTP Date has one-second precision.
            if self._anchor_utc is not None and self._anchor_monotonic is not None:
                previous_now = self._anchor_utc + dt.timedelta(seconds=max(0.0, anchor_mono - self._anchor_monotonic))
                if anchor < previous_now:
                    anchor = previous_now
            self._anchor_utc = anchor
            self._anchor_monotonic = anchor_mono
            self._last_sync_monotonic = anchor_mono
            self._last_sync_sources = tuple(item[1].split("/")[2] for item in best_cluster)
            self._last_sync_rtt_ms = round(statistics.median(item[2] for item in best_cluster) * 1000, 1)
            self._last_error = None
            self._sync_count += 1
        return True

    def now_utc(self) -> dt.datetime | None:
        """Return anchored UTC advanced by monotonic elapsed time, or None."""
        with self._lock:
            anchor = self._anchor_utc
            anchor_mono = self._anchor_monotonic
        if anchor is None or anchor_mono is None:
            return None
        elapsed = max(0.0, self._monotonic() - anchor_mono)
        return anchor + dt.timedelta(seconds=elapsed)

    def now_iran(self) -> dt.datetime | None:
        value = self.now_utc()
        if value is None:
            return None
        iran_tz = dt.timezone(dt.timedelta(hours=3, minutes=30), "Asia/Tehran")
        return value.astimezone(iran_tz)

    def is_trusted(self) -> bool:
        with self._lock:
            last_sync = self._last_sync_monotonic
        if last_sync is None:
            return False
        return max(0.0, self._monotonic() - last_sync) <= self.max_holdover_seconds

    def seconds_since_sync(self) -> float | None:
        with self._lock:
            last_sync = self._last_sync_monotonic
        if last_sync is None:
            return None
        return max(0.0, self._monotonic() - last_sync)

    def status(self) -> dict[str, Any]:
        age = self.seconds_since_sync()
        now = self.now_utc()
        trusted = age is not None and age <= self.max_holdover_seconds
        if age is None:
            state = "unavailable"
        elif not trusted:
            state = "expired"
        elif age <= self.refresh_seconds * 2:
            state = "synchronized"
        else:
            state = "holdover"
        with self._lock:
            sources = list(self._last_sync_sources)
            error = self._last_error
            rtt = self._last_sync_rtt_ms
            count = self._sync_count
        return {
            "state": state,
            "trusted": trusted,
            "source": "HTTPS Date quorum",
            "sources": sources,
            "required_sources": self.required_sources,
            "last_sync_at": self._anchor_utc.isoformat().replace("+00:00", "Z") if self._anchor_utc else None,
            "age_seconds": round(age, 1) if age is not None else None,
            "max_holdover_seconds": self.max_holdover_seconds,
            "round_trip_ms": rtt,
            "sync_count": count,
            "server_time_utc": now.isoformat(timespec="milliseconds").replace("+00:00", "Z") if now else None,
            "error": error,
        }
