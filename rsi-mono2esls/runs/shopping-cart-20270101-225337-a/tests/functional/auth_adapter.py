"""Public login/registration plus a pluggable test principal provider.

The provider is an evaluator-owned IdP adapter, never an application backdoor.
No server JWT signing secrets or DB access are used by the HTTP oracle.
"""
from dataclasses import dataclass
from importlib import import_module
import json
import os
import secrets
from time import monotonic, sleep
from uuid import uuid4

from http_client import response_cookies

MODES = ("custom_jwt", "cognito", "api_key", "session")


@dataclass(frozen=True)
class Principal:
    headers: dict
    user_id: str | None = None
    username: str | None = None


class AuthAdapter:
    def __init__(self, client, envelope, mode=None):
        self.client = client
        self.envelope = envelope
        self.mode = mode or os.getenv("RSI_AUTH_MODE", "custom_jwt")
        if self.mode not in MODES:
            raise ValueError(f"unknown auth mode {self.mode}")
        self.config = json.loads(os.getenv("RSI_AUTH_CONFIG_JSON", "{}"))
        self.provider = None
        if hook := self.config.get("provider"):
            module, function = hook.split(":", 1)
            self.provider = getattr(import_module(module), function)
        self.register_path = self.config.get("registerPath", "/auth/register")
        self.login_path = self.config.get("loginPath", "/auth/login")

    @staticmethod
    def credentials(prefix="rsi-functional-"):
        return {"username": prefix + uuid4().hex, "password": "Rsi-A2!" + secrets.token_urlsafe(15)}

    def register(self, body, expect=201):
        return self.client.call("POST", self.register_path, body=body, expect=expect, endpoint="POST /auth/register")

    def login(self, body, expect=200):
        return self.client.call("POST", self.login_path, body=body, expect=expect, endpoint="POST /auth/login")

    def acquire(self, credentials=None, *, create=True, password=None):
        credentials = self.credentials() if credentials is None else dict(credentials)
        if password is not None:
            credentials["password"] = password
        if self.provider:
            record = self.provider(self.client, credentials, create=create, mode=self.mode)
            principal = Principal(dict(record["headers"]), record.get("user_id"), credentials.get("username"))
            if not principal.headers:
                raise AssertionError("provider returned no credentials")
            return principal
        created_id = None
        if create:
            created = self.register(credentials)
            created_id = self.envelope.obj(created, "register").get(self.config.get("registerIdField", "userId"))
            if self.mode == "custom_jwt" and (not isinstance(created_id, str) or not created_id):
                raise AssertionError("registration did not return a userId")
        # DynamoDB user lookups in the monolith are eventually consistent after registration.
        # Retry only the read-side authentication request for a user we just registered.
        deadline = monotonic() + 5.0
        while True:
            response = self.login(credentials, expect=(200, 401) if create else 200)
            if response.status == 200:
                break
            if monotonic() >= deadline:
                raise AssertionError("newly registered user could not sign in before the visibility deadline")
            sleep(0.15)
        data = {} if self.mode == "session" and not isinstance(response.data, dict) else self.envelope.obj(response, "login")
        user_id = data.get(self.config.get("idField", "userId"))
        if created_id is not None and user_id != created_id:
            raise AssertionError("registered and authenticated user ID differ")
        if self.mode in ("custom_jwt", "cognito"):
            token = data.get(self.config.get("tokenField", "token" if self.mode == "custom_jwt" else "access_token"))
            if not isinstance(token, str) or len(token.split(".")) != 3:
                raise AssertionError("login did not issue a JWT")
            if self.mode == "custom_jwt" and data.get("username") != credentials["username"]:
                raise AssertionError("login returned a different username")
            headers = {"Authorization": "Bearer " + token}
        elif self.mode == "api_key":
            key = data.get(self.config.get("keyField", "api_key"))
            if not isinstance(key, str) or not key:
                raise AssertionError("login did not issue an API key")
            headers = {self.config.get("headerName", "X-API-Key"): key}
        else:
            jar = response_cookies(response)
            name = self.config.get("cookieName", "session")
            if name not in jar or not jar[name].value:
                raise AssertionError("login did not issue a session cookie")
            headers = {"Cookie": f"{name}={jar[name].coded_value}"}
        return Principal(headers, user_id, credentials.get("username"))

    def invalid_headers(self):
        if self.mode in ("custom_jwt", "cognito"):
            return {"Authorization": "Bearer not-a-token"}
        if self.mode == "api_key":
            return {self.config.get("headerName", "X-API-Key"): "not-an-issued-test-key"}
        return {"Cookie": f"{self.config.get('cookieName', 'session')}=not-a-session"}
