from __future__ import annotations

import copy
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from . import config


class ImmichError(RuntimeError):
    pass


class ImmichClient:
    def __init__(self, base_url: str, email: str | None = None, password: str | None = None, timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.email = email
        self.password = password
        self.timeout = timeout
        self.token: str | None = None
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json"})

    # ---- auth ---------------------------------------------------------
    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _request(self, method: str, path: str, *, retries: int = 4, timeout: float | None = None, **kwargs) -> requests.Response:
        last: Exception | None = None
        for attempt in range(retries):
            try:
                resp = self.s.request(method, self._url(path), headers=self._auth_headers(), timeout=timeout or self.timeout, **kwargs)
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(min(2 ** attempt, 15))
                    continue
                return resp
            except requests.RequestException as exc:
                last = exc
                time.sleep(min(2 ** attempt, 15))
        raise ImmichError(f"{method} {path} failed after {retries} tries: {last}")

    def sign_up_admin(self) -> dict[str, Any]:
        if not self.email or not self.password:
            raise ImmichError("admin email/password required")
        resp = self._request(
            "POST",
            "/api/auth/admin-sign-up",
            json={"email": self.email, "password": self.password, "name": "M2S Admin"},
            retries=1,
        )
        if resp.status_code in (200, 201):
            data = resp.json()
            self.token = data.get("accessToken") or data.get("access_token")
            if self.token:
                return data
        return self.login()

    def login(self) -> dict[str, Any]:
        if not self.email or not self.password:
            raise ImmichError("admin email/password required")
        resp = self._request(
            "POST", "/api/auth/login", json={"email": self.email, "password": self.password}, retries=3
        )
        if resp.status_code != 201 and resp.status_code != 200:
            raise ImmichError(f"login failed: {resp.status_code} {resp.text[:300]}")
        data = resp.json()
        self.token = data.get("accessToken") or data.get("access_token")
        if not self.token:
            raise ImmichError(f"login returned no access token: {data}")
        return data

    def ensure_login(self) -> None:
        if not self.token:
            self.sign_up_admin()

    # ---- basic --------------------------------------------------------
    def about(self) -> dict[str, Any]:
        resp = self._request("GET", "/api/server/about", retries=2)
        if resp.status_code != 200:
            raise ImmichError(f"about failed: {resp.status_code} {resp.text[:200]}")
        return resp.json()

    def ping(self) -> bool:
        resp = self._request("GET", "/api/server/ping", retries=2)
        return resp.status_code == 200

    def get_queues(self) -> list[dict[str, Any]]:
        self.ensure_login()
        resp = self._request("GET", "/api/queues", retries=2)
        if resp.status_code != 200:
            raise ImmichError(f"queues failed: {resp.status_code} {resp.text[:300]}")
        data = resp.json()
        return data if isinstance(data, list) else data.get("queues", [])

    def queue_map(self) -> dict[str, dict[str, Any]]:
        return {q["name"]: q for q in self.get_queues()}

    def set_queue_paused(self, name: str, paused: bool) -> None:
        resp = self._request("PUT", f"/api/queues/{name}", json={"isPaused": paused}, retries=2)
        if resp.status_code not in (200, 204):
            raise ImmichError(f"pause {name} failed: {resp.status_code} {resp.text[:200]}")

    def pause_queues(self, names: list[str]) -> None:
        for n in names:
            self.set_queue_paused(n, True)

    def resume_queues(self, names: list[str]) -> None:
        for n in names:
            self.set_queue_paused(n, False)

    def run_job(self, name: str, force: bool = True) -> None:
        resp = self._request("PUT", f"/api/jobs/{name}", json={"command": "start", "force": force}, retries=2)
        if resp.status_code not in (200, 201, 204):
            raise ImmichError(f"run job {name} failed: {resp.status_code} {resp.text[:300]}")

    # ---- system config ------------------------------------------------
    def get_system_config(self) -> dict[str, Any]:
        self.ensure_login()
        resp = self._request("GET", "/api/system-config", retries=2)
        if resp.status_code != 200:
            raise ImmichError(f"system-config GET failed: {resp.status_code} {resp.text[:300]}")
        return resp.json()

    def put_system_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        resp = self._request("PUT", "/api/system-config", json=cfg, retries=2)
        if resp.status_code not in (200, 201):
            raise ImmichError(f"system-config PUT failed: {resp.status_code} {resp.text[:500]}")
        return resp.json()

    @staticmethod
    def _set_path(obj: dict[str, Any], dotted: str, value: Any) -> None:
        cur = obj
        parts = dotted.split(".")
        for part in parts[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                cur[part] = nxt
            cur = nxt
        cur[parts[-1]] = value

    def update_config(self, values: dict[str, Any]) -> dict[str, Any]:
        cfg = copy.deepcopy(self.get_system_config())
        for key, value in values.items():
            self._set_path(cfg, key, value)
        return self.put_system_config(cfg)

    def set_ml_url(self, url: str) -> None:
        cfg = self.get_system_config()
        ml = cfg.get("machineLearning") or {}
        if "urls" in ml or "url" not in ml:
            self.update_config({"machineLearning.urls": [url]})
        else:
            self.update_config({"machineLearning.url": url})

    def set_job_concurrency(self) -> None:
        values = {f"job.{name}.concurrency": n for name, n in config.JOB_CONCURRENCY.items()}
        self.update_config(values)

    def set_ml_models(self) -> None:
        # buffalo_s is smaller than buffalo_l; the account Lambda cap is 3008 MB.
        self.update_config({"machineLearning.facialRecognition.modelName": "buffalo_s"})

    # ---- upload -------------------------------------------------------
    @staticmethod
    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    def upload_asset(self, path: Path, device_id: str = "m2s-immich-demo") -> tuple[int, str]:
        if path.stat().st_size > config.MAX_IMAGE_BYTES:
            return 0, f"skip-too-large:{path.name}"
        stamp = path.stat().st_mtime
        data = {
            "filename": path.name,
            "fileCreatedAt": self._iso(stamp),
            "fileModifiedAt": self._iso(stamp),
            "isFavorite": "false",
        }
        with path.open("rb") as fh:
            files = {"assetData": (path.name, fh, "image/jpeg")}
            resp = self._request("POST", "/api/assets", data=data, files=files, retries=3, timeout=180)
        if resp.status_code in (200, 201):
            return 1, ""
        if resp.status_code == 409:
            return 0, "duplicate"
        return 0, f"{resp.status_code}:{resp.text[:200]}"

    def upload_dir(self, paths: list[Path], workers: int = 8) -> dict[str, Any]:
        self.ensure_login()
        ok = 0
        errors: list[str] = []
        started = time.time()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self.upload_asset, p): p for p in paths}
            for i, fut in enumerate(as_completed(futures), 1):
                try:
                    n, err = fut.result()
                    ok += n
                    if err and not err.startswith("skip-too-large"):
                        errors.append(f"{futures[fut].name}: {err}")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{futures[fut].name}: {type(exc).__name__}: {exc}")
                if i % 100 == 0:
                    print(f"uploaded {i}/{len(paths)} ok={ok} errors={len(errors)}", flush=True)
        return {
            "requested": len(paths),
            "uploaded": ok,
            "errors": errors[:100],
            "error_count": len(errors),
            "seconds": round(time.time() - started, 3),
        }

    # ---- queues / completion ------------------------------------------
    @staticmethod
    def _queued(stats: dict[str, Any]) -> int:
        return int(stats.get("active", 0)) + int(stats.get("waiting", 0)) + int(stats.get("delayed", 0))

    def wait_drain(
        self,
        names: list[str],
        *,
        timeout_s: int = 3600,
        settle_polls: int = 3,
        interval_s: float = 5.0,
        sample_path: Path | None = None,
        raise_on_failed: bool = True,
    ) -> dict[str, Any]:
        started = time.time()
        samples: list[dict[str, Any]] = []
        settle = 0
        last_failed = 0
        while time.time() - started < timeout_s:
            qs = self.queue_map()
            missing = [n for n in names if n not in qs]
            if missing:
                raise ImmichError(f"queues not found: {missing}; available={sorted(qs)}")
            row = {
                "t": round(time.time() - started, 1),
                **{
                    n: {
                        "active": qs.get(n, {}).get("statistics", {}).get("active", 0),
                        "waiting": qs.get(n, {}).get("statistics", {}).get("waiting", 0),
                        "delayed": qs.get(n, {}).get("statistics", {}).get("delayed", 0),
                        "failed": qs.get(n, {}).get("statistics", {}).get("failed", 0),
                        "paused": qs.get(n, {}).get("isPaused", False),
                    }
                    for n in names
                },
            }
            samples.append(row)
            if sample_path:
                with sample_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row) + "\n")
            total_queued = sum(self._queued(row[n]) for n in names)
            failed = sum(int(row[n]["failed"]) for n in names)
            last_failed = failed
            if total_queued == 0 and (failed == 0 or not raise_on_failed):
                settle += 1
                if settle >= settle_polls:
                    return {
                        "seconds": round(time.time() - started, 3),
                        "failed": failed,
                        "samples": len(samples),
                        "last": row,
                    }
            else:
                settle = 0
            if failed and raise_on_failed:
                raise ImmichError(f"ML queues have failed jobs: {failed}")
            time.sleep(interval_s)
        raise ImmichError(f"queue drain timeout after {timeout_s}s; last failed={last_failed}")

    # ---- verification -------------------------------------------------
    def smart_search(self, query: str) -> dict[str, Any]:
        resp = self._request(
            "POST", "/api/search/smart", json={"query": query, "page": 1, "size": 10}, retries=2
        )
        if resp.status_code != 200:
            return {"ok": False, "status": resp.status_code, "error": resp.text[:200]}
        return {"ok": True, "data": resp.json()}
