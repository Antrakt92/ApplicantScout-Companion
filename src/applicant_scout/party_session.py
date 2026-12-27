"""GUI-thread Party navigation and local, anonymous pipeline measurements."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from .state import Applicant


@dataclass
class PartySession:
    confirmed: bool = False
    waiting_for_applicants: bool = False
    reveal: bool = False
    waiting_for_group: bool = False

    def cancel(self) -> None:
        self.reveal = self.waiting_for_applicants = False

    def observe(
        self,
        *,
        authoritative: bool,
        applicants_known: bool,
        manual: bool,
        has_applicants: bool,
    ) -> bool:
        if not self.confirmed:
            if not authoritative:
                return False
            self.confirmed = True
        elif not (self.waiting_for_applicants and applicants_known):
            return False
        self.waiting_for_group = False
        self.waiting_for_applicants = False
        if manual:
            return False
        if has_applicants:
            self.waiting_for_applicants = not applicants_known
            return False
        self.reveal = True
        return True


def roster_progress(members: Iterable[Applicant], *, enabled: bool) -> str:
    counts = Counter(m.fetch_status for m in members)
    total = sum(counts.values())
    if not total:
        return "Waiting for a group"
    if not enabled:
        return f"{total} in group · WCL metrics disabled"
    labels = {
        "pending": "queued",
        "loading": "loading",
        "error": "failed",
        "not_found": "not found",
        "restricted": "restricted",
    }
    parts = [f"WCL {counts['ready']}/{total} ready"]
    parts.extend(
        f"{counts[key]} {label}" for key, label in labels.items() if counts[key]
    )
    return " · ".join(parts)


@dataclass
class PipelineTimes:
    shot_to_gui: float | None = None
    stable_wait: float | None = None
    decode_elapsed: float | None = None
    render_start: float | None = None
    render_delay: float | None = None
    network: float | None = None

    def received(self, mtime_ns: int | None, now: float) -> None:
        # File timestamps are wall time, unlike durations inside this process.
        age = now - mtime_ns / 1e9 if mtime_ns else -1
        self.shot_to_gui = age if age >= 0 else None

    def begin_render(self, now: float) -> None:
        if self.render_start is None:
            self.render_delay = None
            self.render_start = now

    def painted(self, now: float) -> None:
        if self.render_start is not None:
            self.render_delay = now - self.render_start
            self.render_start = None

    @staticmethod
    def duration(seconds: float | None) -> str:
        if seconds is None:
            return "—"
        return f"{seconds * 1000:.0f} ms" if seconds < 1 else f"{seconds:.2f} s"

    def summary(self) -> dict[str, str]:
        return {
            "JPG/TGA → decoded QR in UI": self.duration(self.shot_to_gui),
            "Live file wait / decode": (
                f"{self.duration(self.stable_wait)} / {self.duration(self.decode_elapsed)}"
            ),
            "Roster update → first paint": self.duration(self.render_delay),
            "Last WCL request incl. queue": self.duration(self.network),
        }


def describe_rows(members: Iterable[Applicant]) -> str:
    """Group visible, one-based row numbers without exposing names or raw errors."""
    reasons: dict[str, list[str]] = {}
    for number, member in enumerate(members, 1):
        if member.fetch_status == "error":
            reason = {
                "auth": "Check WCL credentials",
                "network": "Network error",
                "rate_limited": "WCL rate limit",
                "server": "WCL server error",
            }.get(member.wcl_error_kind, "WCL request failed")
            if member.error_message == "missing realm":
                reason = "Missing realm"
        else:
            reason = {
                "pending": "Queued",
                "loading": "Loading",
                "ready": "Ready",
                "not_found": "No WCL profile",
                "restricted": "Restricted logs",
            }.get(member.fetch_status, "Unavailable")
        reasons.setdefault(reason, []).append(str(number))
    return (
        "\n".join(f"{key}: {', '.join(values)}" for key, values in reasons.items())
        or "No rows"
    )
