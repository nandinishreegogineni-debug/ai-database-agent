"""Application-level access control: only registered users can use the agent.

Users live in config/users.json (scrypt-hashed passwords). Roles:
  analyst - ask questions in English, tune SQL, browse schema, own history, chat (data tools only)
  dba     - everything above + workload analysis, health checks, chat with DBA tools, everyone's history
Tokens are HMAC-SHA256 signed and expire (TOKEN_TTL_S).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

ROLE_PERMISSIONS = {
    "analyst": {"ask", "tune", "schema", "history:own", "chat"},
    "dba": {"ask", "tune", "schema", "history:own", "history:all", "chat", "chat:dba", "workload", "health"},
}


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=len(expected))
        return hmac.compare_digest(dk, expected)
    except (ValueError, TypeError):
        return False


class UserStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"users": []}
        return json.loads(self.path.read_text())

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def get(self, username: str) -> dict | None:
        for u in self._load()["users"]:
            if u["username"] == username:
                return u
        return None

    def list(self) -> list[dict]:
        return [{k: v for k, v in u.items() if k != "password_hash"} for u in self._load()["users"]]

    def upsert(self, username: str, password: str, role: str, pii_access: bool = False, active: bool = True) -> None:
        if role not in ROLE_PERMISSIONS:
            raise ValueError(f"role must be one of {sorted(ROLE_PERMISSIONS)}")
        if len(password) < 10:
            raise ValueError("password must be at least 10 characters")
        with self._lock:
            data = self._load()
            data["users"] = [u for u in data["users"] if u["username"] != username]
            data["users"].append({"username": username, "password_hash": hash_password(password), "role": role,
                                  "pii_access": pii_access, "active": active})
            self._save(data)

    def set_active(self, username: str, active: bool) -> None:
        with self._lock:
            data = self._load()
            for u in data["users"]:
                if u["username"] == username:
                    u["active"] = active
            self._save(data)

    def authenticate(self, username: str, password: str) -> dict | None:
        u = self.get(username)
        if not u or not u.get("active", True):
            hash_password(password)  # constant-ish time
            return None
        return u if verify_password(password, u["password_hash"]) else None


class TokenSigner:
    def __init__(self, secret: str, ttl_s: int):
        self.key = hashlib.sha256(secret.encode()).digest()
        self.ttl = ttl_s

    def issue(self, user: dict) -> str:
        payload = {"u": user["username"], "r": user["role"], "p": bool(user.get("pii_access")),
                   "exp": int(time.time()) + self.ttl}
        body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        sig = base64.urlsafe_b64encode(hmac.new(self.key, body.encode(), hashlib.sha256).digest()).decode().rstrip("=")
        return f"{body}.{sig}"

    def verify(self, token: str) -> dict | None:
        try:
            body, sig = token.split(".")
            good = base64.urlsafe_b64encode(hmac.new(self.key, body.encode(), hashlib.sha256).digest()).decode().rstrip("=")
            if not hmac.compare_digest(sig, good):
                return None
            payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            if payload["exp"] < time.time():
                return None
            return {"username": payload["u"], "role": payload["r"], "pii_access": payload["p"]}
        except (ValueError, KeyError, json.JSONDecodeError):
            return None


class RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            q = self.hits[key]
            while q and q[0] < now - 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            return True


def can(user: dict, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(user.get("role", ""), set())
