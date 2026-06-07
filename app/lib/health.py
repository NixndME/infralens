"""
Health Analyzer — scans gathered inventory for issues and produces
a structured findings list with severity levels.

Severity levels: critical, warning, info, passed
"""

from __future__ import annotations
from typing import Any, Dict, List


def _pct(used: Any, total: Any) -> float | None:
    try:
        u, t = float(used), float(total)
        if t <= 0:
            return None
        return round((u / t) * 100, 1)
    except (TypeError, ValueError):
        return None


def _bytes_to_gb(b: Any) -> float:
    try:
        return round(float(b) / (1024 ** 3), 1)
    except (TypeError, ValueError):
        return 0.0


def analyze(data: dict) -> dict:
    findings  = []
    passed    = []
    cloud_health = []

    # ── Clouds ────────────────────────────────────────────────────────────────
    clouds = data.get("clouds", [])
    error_clouds  = [c for c in clouds if str(c.get("status", "")).lower() not in ("ok", "syncing", "warning")]
    warn_clouds   = [c for c in clouds if str(c.get("status", "")).lower() == "warning"]

    if error_clouds:
        findings.append({
            "severity": "critical",
            "title":    f"{len(error_clouds)} cloud{'s' if len(error_clouds)>1 else ''} in error state",
            "desc":     "Provisioning and management will fail for: " +
                        ", ".join(f"\"{c.get('name')}\"" for c in error_clouds[:3]) +
                        ("..." if len(error_clouds) > 3 else "") +
                        ". Restore the cloud connection immediately.",
            "resource": "clouds",
            "ids":      [c.get("id") for c in error_clouds],
        })
    if warn_clouds:
        findings.append({
            "severity": "warning",
            "title":    f"{len(warn_clouds)} cloud{'s' if len(warn_clouds)>1 else ''} in warning state",
            "desc":     "These clouds are reachable but reporting warnings. Review cloud connectivity and credentials.",
            "resource": "clouds",
            "ids":      [c.get("id") for c in warn_clouds],
        })
    if not error_clouds and not warn_clouds and clouds:
        passed.append({"title": f"All {len(clouds)} cloud{'s' if len(clouds)>1 else ''} healthy"})

    # Per-cloud health stats
    for c in clouds:
        stats = c.get("stats") or {}
        sc    = stats.get("serverCounts") or {}
        cpu_usage = _pct(stats.get("cpuUsage"), 100)
        mem_pct   = _pct(stats.get("usedMemory"), stats.get("maxMemory")) if stats.get("maxMemory") else None
        ds_pct    = None  # datastore rolled up separately

        status = str(c.get("status", "ok")).lower()
        health_status = "ok" if status in ("ok", "syncing") else ("warning" if status == "warning" else "error")

        cloud_health.append({
            "id":       c.get("id"),
            "name":     c.get("name", "Unknown"),
            "type":     (c.get("zoneType") or {}).get("name", "Unknown") if isinstance(c.get("zoneType"), dict) else str(c.get("zoneType", "")),
            "status":   health_status,
            "servers":  c.get("serverCount", 0),
            "cpu_pct":  cpu_usage,
            "mem_pct":  mem_pct,
        })

    # ── Datastores ────────────────────────────────────────────────────────────
    datastores = data.get("datastores", [])
    ds_critical, ds_warning = [], []
    for ds in datastores:
        free  = ds.get("freeSpace") or ds.get("freeSizeBytes") or 0
        total = ds.get("capacity")  or ds.get("totalSizeBytes") or 0
        used_pct = _pct(total - float(free or 0), total) if total else None
        if used_pct is not None:
            if used_pct >= 90:
                ds_critical.append({"name": ds.get("name"), "pct": used_pct})
            elif used_pct >= 75:
                ds_warning.append({"name": ds.get("name"), "pct": used_pct})

    if ds_critical:
        names = ", ".join(f"{d['name']} ({d['pct']}%)" for d in ds_critical[:3])
        findings.append({
            "severity": "critical",
            "title":    f"{len(ds_critical)} datastore{'s' if len(ds_critical)>1 else ''} above 90% capacity",
            "desc":     f"{names}. Risk of provisioning failures and potential data loss.",
            "resource": "datastores",
            "ids":      [],
        })
    if ds_warning:
        names = ", ".join(f"{d['name']} ({d['pct']}%)" for d in ds_warning[:3])
        findings.append({
            "severity": "warning",
            "title":    f"{len(ds_warning)} datastore{'s' if len(ds_warning)>1 else ''} above 75% capacity",
            "desc":     f"{names}. Monitor closely and plan capacity expansion.",
            "resource": "datastores",
            "ids":      [],
        })
    if not ds_critical and not ds_warning and datastores:
        passed.append({"title": f"All {len(datastores)} datastores within capacity thresholds"})

    # ── Hosts ─────────────────────────────────────────────────────────────────
    hosts = data.get("hosts", [])
    high_mem_hosts = []
    powered_off    = []

    for h in hosts:
        ps = str(h.get("powerState", "")).lower()
        if ps in ("off", "stopped", "false", "0"):
            powered_off.append(h.get("name", str(h.get("id", ""))))

        stats   = h.get("stats") or {}
        used_m  = stats.get("usedMemory")  or h.get("usedMemory")
        max_m   = stats.get("maxMemory")   or h.get("maxMemory")
        mem_pct = _pct(used_m, max_m)
        if mem_pct is not None and mem_pct >= 85:
            high_mem_hosts.append({
                "name": h.get("name", str(h.get("id", ""))),
                "pct":  mem_pct,
            })

    if high_mem_hosts:
        names = ", ".join(f"{h['name']} ({h['pct']}%)" for h in high_mem_hosts[:4])
        findings.append({
            "severity": "warning",
            "title":    f"{len(high_mem_hosts)} host{'s' if len(high_mem_hosts)>1 else ''} with RAM above 85%",
            "desc":     f"{names}. New VM placements may degrade performance or fail.",
            "resource": "hosts",
            "ids":      [],
        })
    else:
        if hosts:
            passed.append({"title": "No hosts with high memory pressure"})

    if powered_off:
        findings.append({
            "severity": "warning",
            "title":    f"{len(powered_off)} powered-off host{'s' if len(powered_off)>1 else ''} counting toward license",
            "desc":     "Powered-off hosts still consume Morpheus socket licenses. "
                        "Decommission unused hosts to recover license headroom.",
            "resource": "hosts",
            "ids":      [],
        })

    # ── Instances ─────────────────────────────────────────────────────────────
    instances = data.get("instances", [])
    no_ip = []
    for inst in instances:
        containers = inst.get("containers") or []
        has_ip = False
        if isinstance(containers, list):
            for ct in containers:
                if isinstance(ct, dict) and ct.get("ip"):
                    has_ip = True
                    break
        if not has_ip:
            # Also check direct IP fields
            if inst.get("ip") or inst.get("ipAddress"):
                has_ip = True
        if not has_ip:
            no_ip.append(inst.get("name", str(inst.get("id", ""))))

    if no_ip:
        findings.append({
            "severity": "warning",
            "title":    f"{len(no_ip)} instance{'s' if len(no_ip)>1 else ''} with no recorded IP address",
            "desc":     "These instances exist in Morpheus but have no container IP. "
                        "Likely indicates a networking or first-boot provisioning issue.",
            "resource": "instances",
            "ids":      [],
        })
    else:
        if instances:
            passed.append({"title": "All instances have IP addresses recorded"})

    # Instance status breakdown
    running = len([i for i in instances if str(i.get("status", "")).lower() == "running"])
    stopped = len([i for i in instances if str(i.get("status", "")).lower() in ("stopped", "off")])

    # ── Virtual Images ────────────────────────────────────────────────────────
    images = data.get("virtualimages", [])
    bad_images = [i for i in images if str(i.get("status", "")).lower() in ("inactive", "failed", "error")]
    if bad_images:
        findings.append({
            "severity": "info",
            "title":    f"{len(bad_images)} virtual image{'s' if len(bad_images)>1 else ''} with inactive or failed status",
            "desc":     "These images may be mid-upload or corrupted. Verify before using in provisioning templates.",
            "resource": "virtualimages",
            "ids":      [i.get("id") for i in bad_images],
        })

    # ── Clusters ─────────────────────────────────────────────────────────────
    clusters = data.get("clusters", [])
    bad_clusters = [c for c in clusters if str(c.get("status", "")).lower() not in ("ok", "running", "active", "healthy", "provisioned")]
    if bad_clusters:
        findings.append({
            "severity": "warning",
            "title":    f"{len(bad_clusters)} Kubernetes cluster{'s' if len(bad_clusters)>1 else ''} not in healthy state",
            "desc":     "Review cluster connectivity. Worker nodes may be unavailable.",
            "resource": "clusters",
            "ids":      [c.get("id") for c in bad_clusters],
        })
    elif clusters:
        passed.append({"title": f"All {len(clusters)} Kubernetes cluster{'s' if len(clusters)>1 else ''} healthy"})

    # ── Score ─────────────────────────────────────────────────────────────────
    critical_count = len([f for f in findings if f["severity"] == "critical"])
    warning_count  = len([f for f in findings if f["severity"] == "warning"])
    info_count     = len([f for f in findings if f["severity"] == "info"])

    # Simple weighted score: start at 100, deduct per finding
    score = 100
    score -= critical_count * 20
    score -= warning_count  * 7
    score -= info_count     * 2
    score = max(0, min(100, score))

    # Sort findings: critical first, then warning, info
    sev_order = {"critical": 0, "warning": 1, "info": 2, "passed": 3}
    findings.sort(key=lambda f: sev_order.get(f["severity"], 99))

    return {
        "score":          score,
        "critical_count": critical_count,
        "warning_count":  warning_count,
        "info_count":     info_count,
        "passed_count":   len(passed),
        "findings":       findings,
        "passed":         passed,
        "cloud_health":   cloud_health,
        "instance_stats": {
            "total":   len(instances),
            "running": running,
            "stopped": stopped,
            "no_ip":   len(no_ip),
        },
        "datastore_stats": {
            "total":    len(datastores),
            "critical": len(ds_critical),
            "warning":  len(ds_warning),
            "ok":       len(datastores) - len(ds_critical) - len(ds_warning),
        },
        "host_stats": {
            "total":       len(hosts),
            "powered_off": len(powered_off),
            "high_mem":    len(high_mem_hosts),
        },
    }
