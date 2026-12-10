"""S3-compatible compare-and-swap transport for a shared coordinator.

An administrator must provision a dedicated object prefix and least-privilege
credentials before deployment. This is not wired into production workflows.
"""
import datetime
import hashlib
import hmac
import urllib.error
import urllib.parse
import urllib.request

from race_cas_state import Conflict, OutcomeUnknown, UnsafeState


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _sign(key, value):
    return hmac.new(key, value.encode(), hashlib.sha256).digest()


PRODUCTION_LEDGER_KEY = 'ci-coverage-race-admission/v1/ledger'


class S3CAS:
    def __init__(self, endpoint, bucket, key, region, access_key, secret_key, *, scope='isolated'):
        if not all(isinstance(v, str) and v for v in (endpoint, bucket, key, region, access_key, secret_key)):
            raise ValueError('missing S3 configuration')
        parsed = urllib.parse.urlsplit(endpoint if '://' in endpoint else 'https://' + endpoint)
        if parsed.scheme != 'https' or not parsed.netloc or parsed.query or parsed.fragment or parsed.username:
            raise ValueError('S3 endpoint must be HTTPS with no credentials, query, or fragment')
        if (scope == 'isolated' and key.startswith('ci-isolated-race-admission/')
                and '..' not in key.split('/')):
            pass
        elif scope == 'production' and key == PRODUCTION_LEDGER_KEY:
            pass
        else:
            raise ValueError('coordinator key outside approved scope')
        self.host = parsed.netloc
        self.path = parsed.path.rstrip('/') + '/' + urllib.parse.quote(bucket, safe='') + '/' + urllib.parse.quote(key, safe='/')
        self.url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, self.path, '', ''))
        self.region, self.access_key, self.secret_key = region, access_key, secret_key
        self.opener = urllib.request.build_opener(_NoRedirect())

    def _request(self, method, body=b'', condition=None):
        now = datetime.datetime.now(datetime.timezone.utc)
        timestamp, date = now.strftime('%Y%m%dT%H%M%SZ'), now.strftime('%Y%m%d')
        payload_hash = hashlib.sha256(body).hexdigest()
        headers = {'host': self.host, 'x-amz-content-sha256': payload_hash, 'x-amz-date': timestamp}
        if condition:
            headers[condition[0]] = condition[1]
        names = ';'.join(sorted(headers))
        canonical_headers = ''.join(k + ':' + headers[k].strip() + '\n' for k in sorted(headers))
        canonical = '\n'.join((method, self.path, '', canonical_headers, names, payload_hash))
        scope = '/'.join((date, self.region, 's3', 'aws4_request'))
        text = '\n'.join(('AWS4-HMAC-SHA256', timestamp, scope, hashlib.sha256(canonical.encode()).hexdigest()))
        signing_key = _sign(_sign(_sign(_sign(('AWS4' + self.secret_key).encode(), date), self.region), 's3'), 'aws4_request')
        signature = hmac.new(signing_key, text.encode(), hashlib.sha256).hexdigest()
        headers['authorization'] = ('AWS4-HMAC-SHA256 Credential=' + self.access_key + '/' + scope
                                    + ', SignedHeaders=' + names + ', Signature=' + signature)
        req = urllib.request.Request(self.url, data=body if method == 'PUT' else None, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=15) as response:
                return response.status, response.headers.get('ETag'), response.read(1024 * 1024 + 1)
        except urllib.error.HTTPError as error:
            return error.code, None, b''
        except Exception as error:
            # A PUT might have committed before its response was lost.
            raise OutcomeUnknown('S3 request outcome unknown') from error

    def read(self):
        status, etag, data = self._request('GET')
        if status == 404:
            return None, None
        if status != 200 or not etag or len(data) > 1024 * 1024:
            raise UnsafeState('cannot read a bounded state object and ETag')
        return data, etag

    def write(self, data, expected_etag):
        if not isinstance(data, bytes) or len(data) > 1024 * 1024:
            raise ValueError('invalid state data')
        condition = ('if-match', expected_etag) if expected_etag is not None else ('if-none-match', '*')
        status, _, _ = self._request('PUT', data, condition)
        if status in (409, 412):
            raise Conflict('conditional write conflict')
        if status not in (200, 201):
            raise OutcomeUnknown('S3 write not confirmed')
