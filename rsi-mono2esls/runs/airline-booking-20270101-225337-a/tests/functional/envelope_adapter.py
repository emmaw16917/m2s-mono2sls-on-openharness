"""Thin extraction only; no route/status normalization."""
import json


def at_path(value, path):
    for key in (path or '').removeprefix('$').strip('.').split('.'):
        if key:
            value = value[int(key)] if isinstance(value, list) else value[key]
    return value


class EnvelopeAdapter:
    def __init__(self, mode='native'):
        self.locations = {} if mode in ('native', 'auto') else json.loads(mode)
        if not isinstance(self.locations, dict) or any(
            k not in ('listLocation', 'objectLocation') or not isinstance(v, str)
            for k, v in self.locations.items()
        ):
            raise ValueError('envelope mode: native/auto or JSON with listLocation/objectLocation')

    def object(self, payload):
        obj = at_path(payload, self.locations.get('objectLocation'))
        if not isinstance(obj, dict):
            raise AssertionError('expected a JSON object')
        return obj

    def items(self, payload, native_key):
        if 'listLocation' in self.locations:
            root = at_path(payload, self.locations['listLocation'])
        else:
            root = self.object(payload)
        if isinstance(root, dict):
            root = root.get(native_key)
        if not isinstance(root, list) or any(not isinstance(item, dict) for item in root):
            raise AssertionError(f'expected JSON object list for {native_key}')
        return root

    def error(self, payload):
        if not isinstance(payload, dict) or not any(payload.get(k) for k in ('error', 'message', 'detail', 'errors')):
            raise AssertionError('expected a nonempty structured error field')
