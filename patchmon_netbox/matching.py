"""Match PatchMon hosts to NetBox objects by exact friendly_name; detect name mismatches via IP."""
from __future__ import annotations

from dataclasses import dataclass

from .netbox import NetBox, Target


@dataclass
class MatchResult:
    status: str  # "matched" | "unmatched" | "name_mismatch"
    target: Target | None = None
    candidate: Target | None = None  # NetBox object found by IP when the name didn't match

    def report_entry(self, host: dict) -> dict:
        entry = {
            "id": host.get("id"),
            "friendly_name": host.get("friendly_name"),
            "hostname": host.get("hostname"),
            "ip": host.get("ip"),
            "status": self.status,
        }
        if self.candidate is not None:
            entry["netbox_candidate"] = self.candidate.obj.name
            entry["netbox_candidate_type"] = self.candidate.kind
            entry["netbox_candidate_url"] = getattr(self.candidate.obj, "display_url", None) or getattr(
                self.candidate.obj, "url", None
            )
        return entry


def match_host(nb: NetBox, host: dict) -> MatchResult:
    target = nb.find_by_name(host.get("friendly_name") or "")
    if target:
        return MatchResult("matched", target=target)
    # Never update on a mismatch - only report it.
    candidate = nb.find_owner_by_ip(host.get("ip") or "")
    if candidate:
        return MatchResult("name_mismatch", candidate=candidate)
    return MatchResult("unmatched")
