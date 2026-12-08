import unittest

from race_cas_state import Conflict, OutcomeUnknown, UnsafeState
from race_s3_cas import S3CAS


class S3TransportTests(unittest.TestCase):
    def setUp(self):
        self.store = S3CAS('https://example.invalid', 'bucket',
                           'ci-isolated-race-admission/test', 'region', 'key', 'secret')

    def test_new_object_is_created_conditionally(self):
        calls = []
        self.store._request = lambda *args: (calls.append(args) or (200, None, b''))
        self.store.write(b'{}', None)
        self.assertEqual(calls[0][2], ('if-none-match', '*'))

    def test_update_uses_exact_etag(self):
        calls = []
        self.store._request = lambda *args: (calls.append(args) or (200, None, b''))
        self.store.write(b'{}', '"etag"')
        self.assertEqual(calls[0][2], ('if-match', '"etag"'))

    def test_conflicts_and_unconfirmed_writes_fail_closed(self):
        for status in (409, 412):
            self.store._request = lambda *args, status=status: (status, None, b'')
            with self.subTest(status=status), self.assertRaises(Conflict):
                self.store.write(b'{}', '"etag"')
        self.store._request = lambda *args: (503, None, b'')
        with self.assertRaises(OutcomeUnknown):
            self.store.write(b'{}', '"etag"')

    def test_read_requires_etag(self):
        self.store._request = lambda *args: (200, None, b'{}')
        with self.assertRaises(UnsafeState):
            self.store.read()

    def test_rejects_http_and_unapproved_prefix(self):
        for endpoint, key in (('http://example.invalid', 'ci-isolated-race-admission/test'),
                              ('https://example.invalid', 'other-key')):
            with self.subTest(endpoint=endpoint, key=key), self.assertRaises(ValueError):
                S3CAS(endpoint, 'bucket', key, 'region', 'key', 'secret')


if __name__ == '__main__':
    unittest.main()
