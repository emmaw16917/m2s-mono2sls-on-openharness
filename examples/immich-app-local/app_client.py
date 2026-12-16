"""Exercise Immich through its HTTP API from a private, disposable client."""
import hashlib
import http.client
import io
import json
from pathlib import Path
import secrets
import time
import uuid

FILES = {'cat': 'chelsea.png', 'coffee': 'coffee.png', 'astronaut': 'astronaut.png'}
SEARCH = {'cat': 'a photo of a cat', 'coffee': 'a photo of a cup of coffee',
          'astronaut': 'a photo of an astronaut in a space suit'}
QUEUES = ('metadataExtraction', 'thumbnailGeneration', 'smartSearch', 'faceDetection', 'facialRecognition')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify_config(ml):
    require(ml['enabled'] and ml['urls'] == ['http://gateway:3004'] and not ml['ocr']['enabled'],
            'Expected one generated gateway and no OCR download')
    for key, model in [('clip', 'ViT-B-32__openai'), ('facialRecognition', 'buffalo_s')]:
        require(ml[key].get('enabled') and ml[key].get('modelName') == model, 'Unexpected model: ' + key)
    face = ml['facialRecognition']
    require(face['minFaces'] == 1 and face['minScore'] == .7, 'Unexpected face thresholds')


def top(response, expected):
    items = response['assets']['items']
    require(items and items[0]['id'] == expected, 'Wrong or missing first search result')
    return items[0]['id']


def person_id(faces, people):
    require(set(faces) == set(FILES) and not faces['coffee'] and not faces['cat']
            and len(faces['astronaut']) == 1, 'Unexpected face counts')
    face, = faces['astronaut']
    require(0 <= face['boundingBoxX1'] < face['boundingBoxX2'] <= face['imageWidth']
            and 0 <= face['boundingBoxY1'] < face['boundingBoxY2'] <= face['imageHeight'],
            'Invalid face coordinates')
    require(face.get('person') and people == [face['person']['id']], 'Face missing from people list')
    return face['person']['id']


def queues_idle(rows):
    queues = {item['name']: item for item in rows}
    require(set(QUEUES) <= queues.keys(), 'Incomplete queue list')
    for name in QUEUES:
        require(queues[name]['statistics']['failed'] == 0, 'Failed jobs: ' + name)
    # Immich pauses metadata extraction while importing geodata on a fresh database.
    if any(queues[name]['isPaused'] for name in QUEUES):
        return False
    return not any(queues[name]['statistics'][state] for name in QUEUES for state in ('waiting','active','delayed'))


def multipart(filename, data):
    boundary = 'immich-app-' + uuid.uuid4().hex
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; filename="{filename}"\r\n'
             'Content-Type: image/png\r\n\r\n', data, '\r\n']
    for name in ('fileCreatedAt', 'fileModifiedAt'):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n2024-01-01T00:00:00.000Z\r\n')
    parts.append(f'--{boundary}--\r\n')
    return b''.join(p.encode() if isinstance(p, str) else p for p in parts), 'multipart/form-data; boundary=' + boundary


class Immich:
    def __init__(self):
        self.token = None

    def request(self, path, data=None, *, mime=None, raw=False, method=None):
        conn = http.client.HTTPConnection('app', 2283, timeout=180)
        headers = {}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        if data is not None:
            if mime is None:
                data = json.dumps(data).encode()
            headers['Content-Type'] = mime or 'application/json'
        try:
            conn.request(method or ('GET' if data is None else 'POST'), path, data, headers)
            res = conn.getresponse()
            body = res.read(10_000_001)
            require(200 <= res.status < 300 and len(body) <= 10_000_000,
                    f'{path.split("?")[0]} returned HTTP {res.status}')
            return (res.getheader('Content-Type', ''), body) if raw else json.loads(body)
        finally:
            conn.close()

    def signup(self):
        login = {'email': 'local-test@example.org', 'password': secrets.token_urlsafe(24) + 'Aa2!'}
        self.request('/api/auth/admin-sign-up', {**login, 'name': 'Local Test'})
        self.token = self.request('/api/auth/login', login)['accessToken']
        require(self.token, 'No session for temporary test account')

    def single_person(self):
        # The user's threshold for unnamed people is separate from ML clustering.
        path = '/api/users/me/preferences'
        before = self.request(path)['people'].get('minimumFaces')
        self.request(path, {'people': {'minimumFaces': 1}}, method='PUT')
        after = self.request(path)['people'].get('minimumFaces')
        require(after == 1, 'Temporary user still filters out single-face people')
        return {'before': before, 'after': after}

    def wait(self):
        deadline = time.monotonic() + 220
        stable = 0
        paused = set()
        while time.monotonic() < deadline:
            rows = self.request('/api/queues')
            paused.update(row['name'] for row in rows if row['name'] in QUEUES and row['isPaused'])
            if queues_idle(rows) and self.request('/api/people')['people']:
                stable += 1
                if stable == 3:
                    return [row for row in rows if row['name'] in QUEUES], sorted(paused)
            else:
                stable = 0
            time.sleep(1)
        raise ValueError('No person or unfinished queues: ' + str(
            {row['name']: (row['isPaused'], row['statistics']) for row in rows if row['name'] in QUEUES}))

    def image(self, path):
        from PIL import Image
        mime, body = self.request(path, raw=True)
        require(mime.startswith('image/') and body, 'Expected an image: ' + path)
        with Image.open(io.BytesIO(body)) as image:
            image.load()
            return {'size': list(image.size), 'sha256': hashlib.sha256(body).hexdigest()}


def validate(report):
    require(report['version'] == '3.4.2' and report['web'] and report['login'], 'Wrong app version or login')
    verify_config(report['ml'])
    require(report['visibility']['after'] == 1, 'Incorrect user people threshold')
    require(queues_idle(report['queues']), 'Pending application jobs')
    require(set(report['assets']) == set(FILES) and set(report['search']) == set(FILES), 'Missing samples')
    ids = set()
    for name, item in report['assets'].items():
        ids.add(item['id'])
        require(item['input_sha256'] == item['original_sha256'], 'Original file differs')
        require(report['search'][name]['first'] == item['id'] and report['search'][name]['query'] == SEARCH[name],
                'Unexpected top result')
        require(item['faces'] == int(name == 'astronaut'), 'Unexpected number of faces')
        for variant in ('thumbnail', 'preview'):
            require(min(item[variant]['size']) > 0 and len(item[variant]['sha256']) == 64, 'Missing media')
    require(len(ids) == 3 and report['person']['asset'] == report['assets']['astronaut']['id']
            and report['person']['listed'] and min(report['person']['thumbnail']['size']) > 0,
            'Missing assets or person link')


def main():
    app = Immich()
    mime, html = app.request('/', raw=True)
    require('text/html' in mime and b'immich' in html.lower(), 'Missing Immich web application')
    version = app.request('/api/server/version')
    require([version[k] for k in ('major', 'minor', 'patch')] == [3, 4, 2], 'Unexpected Immich server')
    app.signup()
    visibility = app.single_person()
    ml = app.request('/api/admin/config')['machineLearning']
    verify_config(ml)
    print('Immich web, login and gateway configuration verified', flush=True)
    assets = {}
    for name, filename in FILES.items():
        data = (Path('/client')/filename).read_bytes()
        body, mime = multipart(filename, data)
        response = app.request('/api/assets', body, mime=mime)
        require(response.get('status') == 'created', 'Upload did not create an asset: ' + name)
        assets[name] = {'id': str(uuid.UUID(response['id'])), 'input_sha256': hashlib.sha256(data).hexdigest()}
    print('Three public fixtures uploaded. Waiting for background jobs.', flush=True)
    queues, paused = app.wait()
    faces = {}
    for name, item in assets.items():
        base = '/api/assets/' + item['id']
        _, original = app.request(base + '/original', raw=True)
        item['original_sha256'] = hashlib.sha256(original).hexdigest()
        for variant in ('thumbnail', 'preview'):
            item[variant] = app.image(base + '/thumbnail?size=' + variant)
        faces[name] = app.request('/api/faces?id=' + item['id'])
        item['faces'] = len(faces[name])
    people = app.request('/api/people')['people']
    person = person_id(faces, [p['id'] for p in people])
    linked = {'asset': assets['astronaut']['id'], 'listed': True,
              'thumbnail': app.image('/api/people/' + person + '/thumbnail')}
    print('Originals, thumbnails, previews and person link checked', flush=True)
    search = {}
    for name, query in SEARCH.items():
        response = app.request('/api/search/smart', {'query': query, 'size': 3})
        first = top(response, assets[name]['id'])
        search[name] = {'query': query, 'first': first, 'returned': len(response['assets']['items'])}
    report = {'version': '3.4.2', 'web': True, 'login': True, 'ml': ml, 'assets': assets, 'queues': queues,
              'person': linked, 'search': search, 'startup_pauses': paused, 'visibility': visibility}
    validate(report)
    print('APP_RESULT ' + json.dumps(report), flush=True)


if __name__ == '__main__':
    main()
