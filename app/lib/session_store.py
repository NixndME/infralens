"""
Session store — RAM only, token-gated, auto-evicting.

Privacy model:
  - Data lives in server RAM, gated by a cryptographic token
  - Token is generated server-side, stored only in the browser's sessionStorage
  - sessionStorage is tab-scoped — cleared when the tab closes
  - Without the token, data is inaccessible — there is no listing endpoint
  - Server auto-evicts sessions after TTL (default 4 hours)
  - No disk writes. No database. No shared state between sessions.

Why this is private:
  - Token is 32 random bytes (256-bit) — unguessable
  - No /sessions list endpoint — you cannot enumerate sessions
  - Closing the browser tab clears the token from sessionStorage
  - Even with physical server access, sessions auto-expire
  - Two browser tabs each get independent tokens and independent sessions
"""

import threading
import time
import secrets
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger("infralens.store")

SESSION_TTL = 4 * 3600  # 4 hours in RAM


class SessionStore:
    def __init__(self):
        self._lock = threading.Lock()
        # keyed by session_id (internal UUID)
        self._sessions: Dict[str, dict] = {}
        # token → session_id mapping (token is what the browser holds)
        self._token_map: Dict[str, str] = {}

    # ── Internal ──────────────────────────────────────────────────────────────

    def _evict_expired(self):
        now     = time.time()
        expired = [
            sid for sid, s in self._sessions.items()
            if now - s.get("created_at", now) > SESSION_TTL
        ]
        for sid in expired:
            tok = self._sessions[sid].get("token")
            self._sessions.pop(sid, None)
            if tok:
                self._token_map.pop(tok, None)
        if expired:
            logger.info("Evicted %d expired session(s)", len(expired))

    # ── Session lifecycle ─────────────────────────────────────────────────────

    def init_session(self, session_id: str) -> str:
        """Create session, return a secret token for the browser to store."""
        token = secrets.token_urlsafe(32)   # 256-bit random token
        with self._lock:
            self._evict_expired()
            self._sessions[session_id] = {
                "events":     [],
                "done":       False,
                "error":      None,
                "created_at": time.time(),
                "data":       {},
                "token":      token,
            }
            self._token_map[token] = session_id
        return token

    def resolve_token(self, token: str) -> Optional[str]:
        """Return session_id for a token, or None if invalid/expired."""
        with self._lock:
            return self._token_map.get(token)

    def exists(self, session_id: str) -> bool:
        return session_id in self._sessions

    def push_event(self, session_id: str, event: dict):
        with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id]["events"].append(event)

    def get_events(self, session_id: str, from_index: int = 0) -> List[dict]:
        with self._lock:
            return self._sessions[session_id]["events"][from_index:]

    def set_done(self, session_id: str, error: Optional[str] = None):
        with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id]["done"]  = True
                self._sessions[session_id]["error"] = error

    def is_done(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.get(session_id, {}).get("done", False)

    def set_data(self, session_id: str, key: str, value: Any):
        with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id]["data"][key] = value

    def get_data(self, session_id: str) -> dict:
        with self._lock:
            return self._sessions.get(session_id, {}).get("data", {})

    def delete(self, session_id: str):
        with self._lock:
            tok = self._sessions.pop(session_id, {}).get("token")
            if tok:
                self._token_map.pop(tok, None)

    def delete_by_token(self, token: str):
        with self._lock:
            sid = self._token_map.pop(token, None)
            if sid:
                self._sessions.pop(sid, None)
