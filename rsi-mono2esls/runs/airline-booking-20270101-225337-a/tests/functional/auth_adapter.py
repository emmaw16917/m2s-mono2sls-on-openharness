"""Acquire normal application credentials; never mint tokens or read JWT signing keys."""
import os
from dataclasses import dataclass
from http.cookies import SimpleCookie
from envelope_adapter import at_path


@dataclass(frozen=True)
class Identity:
    sub: str
    headers: dict
    login_status: int
    user: dict


class AuthAdapter:
    MODES = ('custom_jwt', 'cognito', 'api_key', 'session')

    def __init__(self, send, envelope, mode='custom_jwt'):
        if mode not in self.MODES:
            raise ValueError(f'unknown auth mode: {mode}')
        self.send, self.envelope, self.mode = send, envelope, mode
        self.login_path = os.getenv('RSI_AUTH_LOGIN_PATH', '/auth/login')
        self.register_path = os.getenv('RSI_AUTH_REGISTER_PATH', '/auth/register')

    @staticmethod
    def password_body(credentials):
        return {k: credentials[k] for k in ('email', 'password')}

    def register_body(self, credentials):
        body = self.password_body(credentials)
        if credentials.get('sub'):
            body['userId'] = credentials['sub']
        return body

    def register(self, credentials, status=201):
        return self.send('POST', self.register_path, self.register_body(credentials), status=status)

    def login(self, credentials, status=200, headers=None):
        return self.send('POST', self.login_path, self.password_body(credentials), headers=headers, status=status)

    def acquire(self, credentials, response=None):
        """Compatibility modes use explicitly issued credentials or the target's login broker."""
        if self.mode == 'api_key':
            key = credentials.get('api_key') or credentials.get('ping_key')
            if not (key and credentials.get('sub')):
                raise ValueError('API key mode requires a per-fixture key and subject in keys_file')
            return Identity(credentials['sub'], {os.getenv('RSI_API_KEY_HEADER', 'X-API-Key'): key}, 0, {})
        if self.mode == 'cognito' and credentials.get('access_token'):
            if not credentials.get('sub'):
                raise ValueError('issued token requires a fixture subject')
            return Identity(credentials['sub'], {'Authorization': 'Bearer ' + credentials['access_token']}, 0, {})
        if response is None:
            response = self.login(credentials)
        obj = self.envelope.object(response.body)
        user = obj.get('user') or {}
        sub = user.get('sub') or obj.get('sub') or credentials.get('sub')
        if not sub or (credentials.get('sub') and sub != credentials['sub']):
            raise AssertionError('login returned an unexpected/missing subject')
        if self.mode == 'session':
            cookies = SimpleCookie()
            for value in response.headers.get_all('Set-Cookie', []):
                cookies.load(value)
            if not cookies:
                raise AssertionError('session broker did not issue a cookie')
            headers = {'Cookie': '; '.join(f'{k}={v.coded_value}' for k, v in cookies.items())}
            if credentials.get('csrf_token'):
                headers['X-CSRF-Token'] = credentials['csrf_token']
        else:
            default_path = 'AuthenticationResult.AccessToken' if self.mode == 'cognito' and 'AuthenticationResult' in obj else 'access_token'
            token = at_path(obj, os.getenv('RSI_AUTH_TOKEN_LOCATION', default_path))
            if not isinstance(token, str) or not token:
                raise AssertionError('login did not issue a token')
            headers = {'Authorization': 'Bearer ' + token}
        return Identity(sub, headers, response.status, user)
