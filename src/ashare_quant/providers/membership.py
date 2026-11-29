"""Shared formal point-in-time membership query for demand and research scripts."""

import re

from ashare_quant.core.validation import require


def member_codes(release, kind, group, *, day, at):
    # Import lazily so older ashare-data deployments keep their existing APIs.
    try:
        from ashare_data.product.membership import ReleasedMembership
    except ImportError as exc:
        raise ValueError("AQUANT_MEMBERSHIP_UNAVAILABLE: upgrade ashare-data") from exc

    if kind == "csi_index":
        lookup = re.fullmatch(r"([0-9]{6})(?:\.(?:XSHG|XSHE))?", str(group))
    else:
        lookup = re.fullmatch(r"([0-9]{6}\.SI)", str(group))
    require(lookup is not None, "AQUANT_MEMBERSHIP_GROUP: use a CSI index or qualified SW code")
    result = ReleasedMembership.from_release(release).snapshot(kind, lookup[1], date=day, as_of=at)
    require(
        result["status"] == "received",
        "AQUANT_MEMBERSHIP_UNAVAILABLE:%s:%s:%s" % (lookup[1], day, result["status"]),
    )
    return [r["security"] for r in result["members"]], {
        k: result[k]
        for k in ("kind", "group", "date", "snapshot_sha256", "release_id", "manifest_sha256",
                  "observed_at", "available_at", "effective_from", "effective_through")
    }
