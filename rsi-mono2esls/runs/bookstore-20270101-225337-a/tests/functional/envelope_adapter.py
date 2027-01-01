"""Native Bookstore JSON, or explicitly configured dotted response locations."""
import json
import os


def location(data, path):
    for key in path.removeprefix('$.').split('.') if path and path != '$' else ():
        if not isinstance(data, dict) or key not in data:
            raise AssertionError(f'missing response location: {path}')
        data = data[key]
    return data


class EnvelopeAdapter:
    def __init__(self, mode='native'):
        if mode == 'configured':
            mode = os.environ.get('RSI_ENVELOPE_JSON', '')
            if not mode:
                raise ValueError('configured envelope requires RSI_ENVELOPE_JSON')
        config = {} if mode == 'native' else json.loads(mode)
        if not isinstance(config, dict) or not all(isinstance(v, str) for v in config.values()):
            raise ValueError('envelope mode must be native or a JSON object of dotted locations')
        self.list_location = config.get('listLocation', '')
        self.object_location = config.get('objectLocation', '')
        self.error_location = config.get('errorLocation', '')

    def listing(self, data):
        value = location(data, self.list_location)
        if not isinstance(value, list):
            raise AssertionError('expected a JSON list')
        return value

    def obj(self, data):
        value = location(data, self.object_location)
        if not isinstance(value, dict):
            raise AssertionError('expected a JSON object')
        return value

    def error(self, data):
        value = location(data, self.error_location)
        if not self.error_location:
            value = (value.get('error') or value.get('errors') or value.get('message') or value.get('detail')
                     if isinstance(value, dict) else None)
        if not ((isinstance(value, str) and value.strip()) or (isinstance(value, (list, dict)) and value)):
            raise AssertionError('expected a nonempty structured error')
        return value
