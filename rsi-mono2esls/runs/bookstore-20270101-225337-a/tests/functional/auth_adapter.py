"""Credential transport and public account operations; no token signing or decoding."""
import os
from dataclasses import dataclass

from client import eventually, status


@dataclass(frozen=True)
class Credentials:
    headers: dict
    user_id: str = ''
    refresh_token: str = ''


class AuthAdapter:
    MODES = ('custom_jwt', 'cognito', 'api_key', 'session')

    def __init__(self, client, envelopes, mode='custom_jwt'):
        if mode not in self.MODES:
            raise ValueError(f'unsupported auth mode: {mode}')
        self.client, self.envelopes, self.mode = client, envelopes, mode

    def register(self, email, password, name=None):
        body = {'email': email, 'password': password}
        if name is not None:
            body['name'] = name
        return self.client.request('POST', '/api/auth/register', body=body)

    def login(self, email, password):
        path = os.getenv('RSI_AUTH_LOGIN_PATH', '/api/auth/login')
        return self.client.request('POST', path, body={'email': email, 'password': password})

    def refresh(self, token):
        return self.client.request('POST', '/api/auth/refresh', body={'refreshToken': token})

    def bad_request(self, route, body):
        return self.client.request('POST', '/api/auth/' + route, body=body)

    def _bearer(self, response):
        data = self.envelopes.obj(response.data)
        tokens = data.get('AuthenticationResult', data)
        token = tokens.get('accessToken') or tokens.get('AccessToken') or tokens.get('access_token')
        if not isinstance(token, str) or not token:
            raise AssertionError('authentication response lacks an access token')
        user = data.get('user') or {}
        return Credentials({'Authorization': 'Bearer ' + token}, str(user.get('userId', '')),
                           tokens.get('refreshToken') or tokens.get('RefreshToken') or tokens.get('refresh_token', ''))

    def _transport(self, response, api_key=None):
        if self.mode == 'api_key':
            data = self.envelopes.obj(response.data) if response and isinstance(response.data, dict) else {}
            key = api_key or data.get('api_key') or data.get('apiKey') or data.get('ping_key')
            if not key:
                raise AssertionError('no API key issued; provision an identity-specific key')
            return Credentials({os.getenv('RSI_API_KEY_HEADER', 'X-API-Key'): key})
        if self.mode == 'session':
            cookies = [line.split(';', 1)[0] for line in response.headers.get_all('Set-Cookie', [])]
            if not cookies:
                raise AssertionError('session login did not issue a cookie')
            return Credentials({'Cookie': '; '.join(cookies)})
        return self._bearer(response)

    def acquire(self, email, password, *, create=False, existing_ok=False, name=None, response=None, api_key=None):
        """Acquire an actual identity. response is a checked signup/login/refresh response, if already available."""
        if response is not None:
            status(response, (200, 201), 'credentials')
            if response.status == 201 and self.mode in ('cognito', 'session'):
                data = self.envelopes.obj(response.data)
                if not any(key in data for key in ('accessToken', 'access_token', 'AccessToken', 'AuthenticationResult')) and not response.headers.get('Set-Cookie'):
                    response = eventually(lambda: self.login(email, password), lambda r: r.status != 401,
                                          'registered account login visibility')
                    status(response, 200, 'registered account login')
            return self._transport(response, api_key)
        if self.mode == 'api_key' and api_key:
            return self._transport(None, api_key)
        if create and existing_ok:
            response = self.login(email, password)
            if response.status == 200:
                return self._transport(response)
            status(response, 401, 'existing fixture lookup')
        if create:
            response = self.register(email, password, name)
            if response.status == 201:
                data = self.envelopes.obj(response.data)
                if (self.mode == 'api_key' or (self.mode == 'custom_jwt' and data.get('accessToken')) or
                        (self.mode == 'session' and response.headers.get('Set-Cookie'))):
                    return self._transport(response)
            else:
                status(response, (201, 409) if existing_ok else 201, 'register fixture')
            response = eventually(lambda: self.login(email, password), lambda r: r.status != 401,
                                  'fixture login visibility')
        else:
            response = self.login(email, password)
        status(response, 200, 'login fixture')
        return self._transport(response)
