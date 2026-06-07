"""
License Analyzer — derives Morpheus socket licensing requirements
from gathered inventory data (hosts + clusters).

Rules implemented:
  - VMware / Hyper-V / KVM physical hosts     → count physical sockets (maxCores-based estimate if socket field missing)
  - External Kubernetes worker nodes           → 2 sockets per worker
  - Bare-metal hosts                           → count physical sockets
  - Powered-off hosts                          → still counted (license is per socket, not per running VM)
"""

from __future__ import annotations
from typing import Any, Dict, List


# ── SKU catalogue ─────────────────────────────────────────────────────────────
SKUS = [
    {"name": "Enterprise 250-Socket",  "part": "R0W06AAE", "limit": 250,  "tier": "enterprise"},
    {"name": "Enterprise 500-Socket",  "part": "R0W08AAE", "limit": 500,  "tier": "enterprise"},
    {"name": "Enterprise 1000-Socket", "part": "R0W10AAE", "limit": 1000, "tier": "enterprise"},
    {"name": "Enterprise 2500-Socket", "part": "R0W12AAE", "limit": 2500, "tier": "enterprise"},
    {"name": "VM Essentials (HVM)",    "part": "R0W04AAE", "limit": None, "tier": "hvm"},
]

HVM_ELIGIBLE_TYPES = {"vmware", "nutanix", "simplivity", "hpe simplivity"}


def _socket_count(host: dict) -> int:
    """Best-effort socket count for a single host record."""
    # Prefer explicit socket field
    sockets = host.get("sockets") or host.get("numSockets") or host.get("maxSockets")
    if sockets:
        try:
            return int(sockets)
        except (ValueError, TypeError):
            pass
    # Fall back to 2 (dual-socket is the most common server config)
    return 2


def _host_platform(host: dict) -> str:
    """Normalise platform/hypervisor label to lowercase."""
    for field in ("platform", "hypervisor", "computeServerType.name", "serverType"):
        val = host.get(field, "")
        if val:
            return str(val).lower()
    # Try nested
    cst = host.get("computeServerType") or {}
    if isinstance(cst, dict):
        return str(cst.get("name", "")).lower()
    return "unknown"


def _is_kubernetes_worker(host: dict) -> bool:
    stype = str(host.get("serverType", "")).lower()
    cname = str((host.get("computeServerType") or {}).get("name", "")).lower()
    return "kube" in stype or "kubernetes" in stype or "kube" in cname or "worker" in stype


def analyze(data: dict) -> dict:
    """
    Run the full license analysis against gathered inventory data.
    Returns a structured result dict consumed by the API and frontend.
    """
    hosts    = data.get("hosts", [])
    clusters = data.get("clusters", [])

    physical_rows  = []   # {name, zone, platform, sockets, powerState}
    k8s_rows       = []   # {name, zone, workers, lic_sockets, cluster_id}

    # ── Physical hosts ────────────────────────────────────────────────────────
    for h in hosts:
        if _is_kubernetes_worker(h):
            continue  # handled via cluster route

        platform = _host_platform(h)
        sockets  = _socket_count(h)
        zone     = ""
        zone_obj = h.get("zone") or h.get("cloud") or {}
        if isinstance(zone_obj, dict):
            zone = zone_obj.get("name", "")
        else:
            zone = str(zone_obj)

        physical_rows.append({
            "name":       h.get("name", f"host-{h.get('id')}"),
            "zone":       zone,
            "platform":   platform,
            "sockets":    sockets,
            "powerState": str(h.get("powerState", "")).lower(),
            "id":         h.get("id"),
        })

    # ── K8s clusters (external) ───────────────────────────────────────────────
    for c in clusters:
        workers = 0
        # Try various worker count fields
        for field in ("workerCount", "workers", "workerNodes", "nodeCount"):
            val = c.get(field)
            if val is not None:
                try:
                    workers = int(val)
                    break
                except (ValueError, TypeError):
                    pass
        if workers == 0:
            # Count from servers list if embedded
            servers = c.get("servers") or c.get("workers") or []
            if isinstance(servers, list):
                workers = len(servers)

        zone_obj = c.get("zone") or c.get("cloud") or {}
        zone = zone_obj.get("name", "") if isinstance(zone_obj, dict) else str(zone_obj)

        lic_sockets = workers * 2   # Morpheus rule: 2 sockets per external K8s worker

        k8s_rows.append({
            "name":        c.get("name", f"cluster-{c.get('id')}"),
            "zone":        zone,
            "workers":     workers,
            "lic_sockets": lic_sockets,
            "status":      str(c.get("status", "")).lower(),
            "id":          c.get("id"),
        })

    # ── Totals ────────────────────────────────────────────────────────────────
    physical_sockets = sum(r["sockets"] for r in physical_rows)
    k8s_sockets      = sum(r["lic_sockets"] for r in k8s_rows)
    total_sockets    = physical_sockets + k8s_sockets

    powered_off = [r for r in physical_rows if r["powerState"] in ("off", "stopped", "false", "0")]
    powered_off_sockets = sum(r["sockets"] for r in powered_off)

    # Platform breakdown
    platform_breakdown: Dict[str, int] = {}
    for r in physical_rows:
        p = r["platform"] or "unknown"
        platform_breakdown[p] = platform_breakdown.get(p, 0) + r["sockets"]

    # ── SKU recommendation ────────────────────────────────────────────────────
    # Check HVM eligibility: only if ALL clouds are HVM-compatible hypervisors
    unique_platforms = {r["platform"] for r in physical_rows}
    hvm_eligible = len(k8s_rows) == 0 and all(
        any(h in p for h in HVM_ELIGIBLE_TYPES) for p in unique_platforms if p != "unknown"
    ) and len(unique_platforms) > 0

    recommended = None
    alternatives = []

    for sku in SKUS:
        if sku["tier"] == "hvm":
            note = "HCI only — no multi-cloud support"
            eligible = hvm_eligible
            reason = "Eligible" if eligible else "Not eligible — multi-cloud or K8s detected"
            alternatives.append({**sku, "eligible": eligible, "reason": reason, "note": note})
            continue

        limit = sku["limit"]
        if total_sockets <= limit:
            usage_pct = round((total_sockets / limit) * 100, 1)
            headroom  = limit - total_sockets
            if recommended is None:
                recommended = {
                    **sku,
                    "usage_pct": usage_pct,
                    "headroom":  headroom,
                    "total_sockets": total_sockets,
                }
            else:
                alternatives.append({
                    **sku,
                    "eligible": True,
                    "reason": f"Oversized — {headroom} sockets unused",
                    "note": f"{usage_pct}% utilisation",
                })
        else:
            alternatives.append({
                **sku,
                "eligible": False,
                "reason": f"Insufficient — need {total_sockets}, cap is {limit}",
                "note": "",
            })

    # Add HVM to alternatives if not already
    hvm_sku = next(s for s in SKUS if s["tier"] == "hvm")

    return {
        "summary": {
            "total_hosts":           len(hosts),
            "total_physical_hosts":  len(physical_rows),
            "total_k8s_clusters":    len(k8s_rows),
            "total_k8s_workers":     sum(r["workers"] for r in k8s_rows),
            "physical_sockets":      physical_sockets,
            "k8s_sockets":           k8s_sockets,
            "total_sockets":         total_sockets,
            "powered_off_hosts":     len(powered_off),
            "powered_off_sockets":   powered_off_sockets,
            "platform_breakdown":    platform_breakdown,
            "hvm_eligible":          hvm_eligible,
        },
        "physical_rows": physical_rows,
        "k8s_rows":      k8s_rows,
        "recommended":   recommended,
        "alternatives":  alternatives,
    }
