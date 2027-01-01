"""Read response envelopes without changing the business payload contract."""
import json
import os
import re


def at_path(value, path):
    if not path or path == "$":
        return value
    for token in re.findall(r"[^.\[\]]+", path.removeprefix("$.")):
        if isinstance(value, list):
            value = value[int(token)]
        else:
            value = value[token]
    return value


class EnvelopeAdapter:
    def __init__(self, mode=None):
        self.mode = mode or os.getenv("RSI_ENVELOPE_MODE", "native")
        if self.mode not in {"native", "configured"}:
            raise ValueError("envelope mode must be native or configured")
        self.config = json.loads(os.getenv("RSI_ENVELOPE_CONFIG_JSON", "{}"))
        if self.mode == "configured" and not self.config:
            raise ValueError("configured envelope requires RSI_ENVELOPE_CONFIG_JSON")

    def _read(self, response, kind, route, default):
        settings = self.config.get(route, {})
        path = settings.get(kind, self.config.get(kind, default))
        try:
            return at_path(response.data, path)
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise AssertionError(f"{route}: response missing {kind} at {path!r}") from exc

    def items(self, response, route):
        value = self._read(response, "listLocation", route, "products")
        if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
            raise AssertionError(f"{route}: expected a list of objects")
        return value

    def obj(self, response, route):
        default = {"product_detail": "product", "error": ""}.get(route, "")
        value = self._read(response, "objectLocation", route, default)
        if not isinstance(value, dict):
            raise AssertionError(f"{route}: expected a JSON object")
        return value

    def error(self, response):
        fields = self.obj(response, "error")
        msg = fields.get(self.config.get("errorField", "message"))
        if not isinstance(msg, str) or not msg.strip():
            raise AssertionError("expected non-empty structured error message")
        return msg
