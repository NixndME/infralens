"""
MorpheusGatherer — async, fully paginated inventory collector.

Fixes over the original tkinter tool:
  - Full pagination on ALL endpoints (no 200-host cap)
  - Instances and Apps paginated
  - Hosts includes powered-off VMs and bare-metal
  - Session-isolated (one gatherer per browser tab)
  - Real-time SSE progress events
"""

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger("infralens.gather")

# ── Resource catalogue ────────────────────────────────────────────────────────
# Each entry: (key, display_name, endpoint, list_key, needs_detail, detail_endpoint, detail_key)
# needs_detail=True → fetch /endpoint/<id> for each item to get full fields

PAGINATED_RESOURCES = [
    ("clouds",        "Clouds",        "/api/zones",                    "zones",          True,  "/api/zones/{id}",          "zone",    {}),
    ("cloudtypes",    "Cloud Types",   "/api/cloud-types",              "cloudTypes",     False, None,                       None,    {}),
    ("groups",        "Groups",        "/api/groups",                   "groups",         False, None,                       None,    {}),
    ("networks",      "Networks",      "/api/networks",                 "networks",       False, None,                       None,    {}),
    ("virtualimages", "Virtual Images","/api/virtual-images",           "virtualImages",  False, None,                       None,    {"filterType": "All"}),
    ("serviceplans",  "Service Plans", "/api/service-plans",            "servicePlans",   False, None,                       None,    {}),
    ("layouts",       "Layouts",       "/api/library/layouts",          "instanceTypeLayouts", False, None,                  None,    {}),
    ("instancetypes", "Instance Types","/api/library/instance-types",   "instanceTypes",  False, None,                       None,    {}),
    ("clusters",      "Clusters",      "/api/clusters",                 "clusters",       False, None,                       None,    {}),
    ("hosts",         "Hosts",         "/api/servers",                  "servers",        True,  "/api/servers/{id}",        "server",    {}),
    ("instances",     "Instances",     "/api/instances",                "instances",      True,  "/api/instances/{id}",      "instance",    {}),
    ("apps",          "Apps",          "/api/apps",                     "apps",           False, None,                       None,    {}),
    ("datastores",    "Datastores",    "/api/data-stores",              "datastores",     True,  "/api/data-stores/{id}",    "datastore",    {}),
    ("storagevolumes","Storage Volumes","/api/storage-volumes",         "storageVolumes", True,  "/api/storage-volumes/{id}","storageVolume",    {}),
    ("networkgroups",  "Network Groups",  "/api/networks/groups",          "networkGroups",  False, None,                       None,    {}),
    ("networkdomains", "Network Domains", "/api/networks/domains",         "networkDomains", False, None,                       None,    {}),
]

NON_PAGINATED_RESOURCES = []  # All resources are now fully paginated

ALL_RESOURCE_KEYS = (
    [r[0] for r in PAGINATED_RESOURCES] +
    [r[0] for r in NON_PAGINATED_RESOURCES]
)

PAGE_SIZE = 500   # Records per page
DETAIL_CONCURRENCY = 10  # Max parallel detail fetches per resource

# Per-resource caps — prevents memory exhaustion on large/unusual environments.
RESOURCE_CAPS = {
    "serviceplans":  2000,
    "layouts":       2000,
    "virtualimages": 2000,
    "instancetypes": 1000,
    "networks":      2000,
    "instances":     5000,
    "hosts":         5000,
    "storagevolumes":3000,
    "datastores":    1000,
    "apps":          2000,
}
DEFAULT_CAP = 5000

RAM_WARN_PCT = 75
RAM_STOP_PCT = 90


def _get_memory_usage():
    """
    Returns (used_mb, total_mb, used_pct) from /proc/meminfo (Linux/Docker).
    Returns (None, None, None) on non-Linux — check skipped silently.
    """
    try:
        mem = {}
        with open('/proc/meminfo') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    mem[parts[0].rstrip(':')] = int(parts[1])
        total = mem.get('MemTotal', 0)
        avail = mem.get('MemAvailable', 0)
        used  = total - avail
        pct   = round(used / total * 100, 1) if total else 0
        return round(used / 1024), round(total / 1024), pct
    except Exception:
        return None, None, None


class MorpheusGatherer:
    def __init__(
        self,
        base_url: str,
        token: str,
        verify_ssl: bool,
        session_id: str,
        store,
        resources: Optional[List[str]] = None,
    ):
        self.base_url   = base_url.rstrip("/")
        self.token      = token
        self.verify_ssl = verify_ssl
        self.session_id = session_id
        self.store      = store
        self.resources  = set(resources) if resources else set(ALL_RESOURCE_KEYS)
        self.headers    = {
            "Authorization": f"Bearer {token}",
            "Content-Type":  "application/json",
        }

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _emit(self, message: str, progress: float, event_type: str = "progress"):
        self.store.push_event(self.session_id, {
            "type":     event_type,
            "message":  message,
            "progress": round(progress, 1),
        })
        logger.info("[%s] %.0f%%  %s", self.session_id[:8], progress, message)

    def _emit_error(self, message: str):
        self.store.push_event(self.session_id, {
            "type":     "error",
            "message":  message,
            "progress": -1,
        })
        logger.error("[%s] ERROR: %s", self.session_id[:8], message)

    def _check_memory(self, after: str) -> bool:
        """
        Check RAM after storing each resource.
        Only emits events when thresholds are crossed — silent otherwise.
        Returns False if RAM is critical and gather should stop.
        """
        used_mb, total_mb, pct = _get_memory_usage()
        if pct is None:
            return True  # non-Linux dev machine, skip

        if pct >= RAM_STOP_PCT:
            self.store.push_event(self.session_id, {
                "type":     "memory_critical",
                "message":  (
                    f"⛔ Memory critical — {used_mb}MB of {total_mb}MB used ({pct}%). "
                    f"Gather stopped after {after} to protect system stability. "
                    f"Download what is collected so far, or run InfraLens on a machine with more RAM."
                ),
                "progress": -1,
                "used_mb": used_mb, "total_mb": total_mb, "used_pct": pct,
            })
            logger.warning("[%s] RAM CRITICAL %.1f%% — stopping", self.session_id[:8], pct)
            return False

        if pct >= RAM_WARN_PCT:
            self.store.push_event(self.session_id, {
                "type":     "memory_warning",
                "message":  (
                    f"⚠ Memory pressure — {used_mb}MB of {total_mb}MB used ({pct}%). "
                    f"Gather continuing but monitor closely."
                ),
                "progress": -1,
                "used_mb": used_mb, "total_mb": total_mb, "used_pct": pct,
            })
            logger.warning("[%s] RAM WARNING %.1f%%", self.session_id[:8], pct)

        return True

    # ── HTTP helpers ──────────────────────────────────────────────────────────

    async def _get(self, client: httpx.AsyncClient, path: str, params: dict = None) -> dict:
        url = f"{self.base_url}{path}"
        r = await client.get(url, headers=self.headers, params=params, timeout=30)
        r.raise_for_status()
        return r.json()

    async def _paginate(self, client: httpx.AsyncClient, endpoint: str, list_key: str, resource_key: str = "", extra_params: dict = None) -> List[dict]:
        """Fetch all pages from a paginated Morpheus endpoint, respecting per-resource caps."""
        cap     = RESOURCE_CAPS.get(resource_key, DEFAULT_CAP)
        results = []
        offset  = 0
        base_params = {"max": PAGE_SIZE, "offset": offset}
        if extra_params:
            base_params.update(extra_params)
        while True:
            params = {**base_params, "offset": offset}
            data  = await self._get(client, endpoint, params)
            items = data.get(list_key, [])
            results.extend(items)
            total = int(data.get("meta", {}).get("total", len(results)))
            offset += len(items)
            if offset >= total or not items:
                break
            if len(results) >= cap:
                self._emit(f"⚠ {resource_key}: capped at {cap} records (total reported: {total})", -1, "progress")
                break
        return results[:cap]

    async def _fetch_detail(self, client: httpx.AsyncClient, endpoint_tpl: str, item_id: Any, detail_key: str) -> dict:
        try:
            path = endpoint_tpl.replace("{id}", str(item_id))
            data = await self._get(client, path)
            return data.get(detail_key, {})
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                logger.debug("Detail 404 for id=%s — skipping", item_id)
            else:
                logger.warning("Detail fetch failed for id=%s: %s", item_id, e)
            return {}
        except Exception as e:
            logger.warning("Detail fetch failed for id=%s: %s", item_id, e)
            return {}

    async def _enrich_with_details(
        self,
        client: httpx.AsyncClient,
        items: List[dict],
        endpoint_tpl: str,
        detail_key: str,
    ) -> List[dict]:
        """Concurrently fetch detail records and merge into base items."""
        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)

        async def fetch_one(item):
            async with sem:
                item_id = item.get("id")
                if item_id is None:
                    return item
                detail = await self._fetch_detail(client, endpoint_tpl, item_id, detail_key)
                if detail:
                    merged = {**item, **detail}
                    return merged
                return item

        return await asyncio.gather(*[fetch_one(i) for i in items])

    # ── Main run ──────────────────────────────────────────────────────────────

    async def run(self):
        try:
            await self._run_inner()
        except Exception as e:
            self._emit_error(f"Fatal error: {str(e)}")
            logger.exception("Gatherer crashed for session %s", self.session_id)
            self.store.set_done(self.session_id, error=str(e))

    async def _run_inner(self):
        total_resources = len(
            [r for r in PAGINATED_RESOURCES    if r[0] in self.resources] +
            [r for r in NON_PAGINATED_RESOURCES if r[0] in self.resources]
        )
        completed = 0

        async with httpx.AsyncClient(
            verify=self.verify_ssl,
            timeout=httpx.Timeout(connect=10, read=60, write=30, pool=10),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        ) as client:

            # ── Non-paginated resources ───────────────────────────────────────
            for key, name, endpoint, list_key in NON_PAGINATED_RESOURCES:
                if key not in self.resources:
                    continue
                progress = (completed / total_resources) * 100
                self._emit(f"Fetching {name}...", progress)
                try:
                    data  = await self._get(client, endpoint)
                    items = data.get(list_key, [])
                    self.store.set_data(self.session_id, key, items)
                    self._emit(f"✓ {name}: {len(items)} records", progress + 1)
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 404:
                        self._emit(f"⚠ {name}: not available on this appliance (404) — skipping", -1, "progress")
                    else:
                        self._emit_error(f"✗ {name}: {e}")
                    self.store.set_data(self.session_id, key, [])
                except Exception as e:
                    self._emit_error(f"✗ {name}: {e}")
                    self.store.set_data(self.session_id, key, [])
                completed += 1
                if not self._check_memory(name):
                    self.store.set_done(self.session_id)
                    return

            # ── Paginated resources ───────────────────────────────────────────
            for key, name, endpoint, list_key, needs_detail, detail_ep, detail_key, extra_params in PAGINATED_RESOURCES:
                if key not in self.resources:
                    continue

                progress = (completed / total_resources) * 100
                self._emit(f"Fetching {name}...", progress)

                try:
                    items = await self._paginate(client, endpoint, list_key, key, extra_params)

                    self._emit(f"Fetched {len(items)} {name} records", progress + 0.5)

                    if needs_detail and items and detail_ep:
                        self._emit(f"Enriching {name} details ({len(items)} items)...", progress + 1)
                        items = await self._enrich_with_details(client, items, detail_ep, detail_key)

                    self.store.set_data(self.session_id, key, items)
                    self._emit(f"✓ {name}: {len(items)} records", progress + 2)

                except Exception as e:
                    self._emit_error(f"✗ {name}: {e}")
                    self.store.set_data(self.session_id, key, [])

                completed += 1
                if not self._check_memory(name):
                    self.store.set_done(self.session_id)
                    return

        # ── Done ─────────────────────────────────────────────────────────────
        self._emit("✓ All data gathered. Ready to download.", 100, event_type="done")
        self.store.set_done(self.session_id)
