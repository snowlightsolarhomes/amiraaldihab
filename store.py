"""Persistence for the Vercel deployment.

One tiny interface, two backends:

  * RedisStore - Upstash Redis over their HTTP REST API. The Vercel
    Marketplace integration adds UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN
    to the project automatically, so no secrets live in the code.
  * FileStore  - JSON files on disk. Used for local development / E2E tests
    and as a safe fallback when Redis is not configured, so the site never
    hard-fails.
"""
import json
import os
import re
import threading
import urllib.request


class RedisStore:
    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.token = token

    def _cmd(self, *parts):
        body = json.dumps(list(parts)).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.token,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if "error" in data and data["error"]:
            raise RuntimeError(str(data["error"]))
        return data.get("result")

    def get(self, key):
        v = self._cmd("GET", key)
        return None if v is None else str(v)

    def set(self, key, value, nx=False):
        args = ["SET", key, value]
        if nx:
            args.append("NX")
        return self._cmd(*args) == "OK"

    def delete(self, key):
        self._cmd("DEL", key)

    def exists(self, key):
        return int(self._cmd("EXISTS", key) or 0) > 0

    def sadd(self, key, member):
        """True when the member was newly added (mirrors UNIQUE constraint)."""
        return int(self._cmd("SADD", key, member) or 0) > 0

    def rpush(self, key, value):
        self._cmd("RPUSH", key, value)

    def lrange(self, key, start=0, stop=-1):
        return list(self._cmd("LRANGE", key, start, stop) or [])


class FileStore:
    def __init__(self, root):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, key):
        safe = re.sub(r"[^A-Za-z0-9_.:-]", "_", key)
        return os.path.join(self.root, safe + ".json")

    @staticmethod
    def _load_list(raw):
        try:
            val = json.loads(raw)
            return val if isinstance(val, list) else []
        except Exception:
            return []

    def get(self, key):
        with self._lock:
            p = self._path(key)
            if not os.path.isfile(p):
                return None
            with open(p, "r", encoding="utf-8") as f:
                return f.read()

    def set(self, key, value, nx=False):
        with self._lock:
            p = self._path(key)
            if nx and os.path.isfile(p):
                return False
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(str(value))
            os.replace(tmp, p)
            return True

    def delete(self, key):
        with self._lock:
            p = self._path(key)
            if os.path.isfile(p):
                os.remove(p)

    def exists(self, key):
        with self._lock:
            return os.path.isfile(self._path(key))

    def sadd(self, key, member):
        with self._lock:
            p = self._path(key)
            members = []
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    members = self._load_list(f.read())
            if member in members:
                return False
            members.append(member)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(members, f)
            os.replace(tmp, p)
            return True

    def rpush(self, key, value):
        with self._lock:
            p = self._path(key)
            items = []
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    items = self._load_list(f.read())
            items.append(value)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(items, f)
            os.replace(tmp, p)

    def lrange(self, key, start=0, stop=-1):
        with self._lock:
            p = self._path(key)
            items = []
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    items = self._load_list(f.read())
        if stop == -1:
            return items[start:]
        return items[start:stop + 1]


_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                # Upstash names from the Marketplace integration; the Vercel KV-style
                # names (KV_REST_API_*) are what this project actually has set.
                url = (os.environ.get("UPSTASH_REDIS_REST_URL")
                       or os.environ.get("KV_REST_API_URL") or "").strip()
                token = (os.environ.get("UPSTASH_REDIS_REST_TOKEN")
                         or os.environ.get("KV_REST_API_TOKEN") or "").strip()
                if url and token:
                    _store = RedisStore(url, token)
                else:
                    # On Vercel the app folder is read-only; only /tmp is writable.
                    default = "/tmp/amira-data" if os.environ.get("VERCEL") else os.path.join(
                        os.path.dirname(os.path.abspath(__file__)), "data"
                    )
                    root = os.environ.get("AMIRA_DATA_DIR") or default
                    _store = FileStore(root)
    return _store
