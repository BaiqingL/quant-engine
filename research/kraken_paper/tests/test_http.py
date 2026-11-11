from contextlib import nullcontext
import http.client as http_client
from types import SimpleNamespace
from email.message import Message
import unittest

from research.kraken_paper import http


class Response:
    code = 200
    def __init__(self, parts=(b'{}', b''), headers=None, close_error=False):
        self.parts, self.headers = list(parts), headers or {}
        self.close_error = close_error
    def read(self, size):
        part = self.parts.pop(0)
        if isinstance(part, BaseException):
            raise part
        if len(part) > size:
            self.parts.insert(0, part[size:])
        return part[:size]
    def close(self):
        if self.close_error:
            raise OSError('synthetic close')


class HTTPTests(unittest.TestCase):
    def fetch(self, response):
        return http.fetch('time', 22000*86400*http.SECOND,
            clock=lambda: {'wall_ns': 100, 'monotonic_ns': 100}, guard=lambda _end: nullcontext(),
            opener=SimpleNamespace(open=lambda *args, **kw: response))
    def test_success(self):
        result = self.fetch(Response(headers={'Content-Length': '2'}))
        self.assertTrue(result['complete'])
        self.assertEqual(result['raw'], b'{}')
    def test_content_length_rejects_truncated_invalid_and_negative(self):
        for length in ('10', 'oops', '-2', ' 2', '2,2'):
            with self.subTest(length=length):
                result = self.fetch(Response(headers={'Content-Length': length}))
                self.assertFalse(result['complete'])
                self.assertEqual(result['raw'], b'{}')
    def test_close_exception_preserves_raw_failure(self):
        result = self.fetch(Response(close_error=True))
        self.assertFalse(result['complete'])
        self.assertEqual(result['raw'], b'{}')
        self.assertEqual(result['cleanup_failure'], 'OSError')
    def test_duplicate_content_length_is_rejected(self):
        headers = Message()
        headers['Content-Length'] = '10'
        headers['Content-Length'] = '2'
        result = self.fetch(Response(headers=headers))
        self.assertFalse(result['complete'])
        self.assertEqual(result['raw'], b'{}')
    def test_incomplete_read_retains_partial(self):
        result = self.fetch(Response(parts=[b'abc', http_client.IncompleteRead(b'def', 10)]))
        self.assertEqual(result['raw'], b'abcdef')
        self.assertFalse(result['complete'])
    def test_size_cap_preserves_bounded_prefix(self):
        result = self.fetch(Response(parts=[b'x'*524289, b'']))
        self.assertEqual(len(result['raw']), 524288)
        self.assertFalse(result['complete'])
        self.assertEqual(result['failure'], 'body_byte_limit')
    def test_only_registered_urls(self):
        day=22000*86400*http.SECOND
        self.assertEqual(http.request_url('time', day), 'https://api.kraken.com/0/public/Time')
        self.assertTrue(http.request_url('ohlc', day).endswith(str((22000-201)*86400)))
        with self.assertRaises(ValueError):
            http.request_url('account', day)

    def test_content_length_validation_survives_header_projection(self):
        result = http.bounded_get('https://example.org/public', kind='test', retain_headers=('date',),
            clock=lambda: {'wall_ns': 100, 'monotonic_ns': 100}, guard=lambda _end: nullcontext(),
            opener=SimpleNamespace(open=lambda *args, **kw: Response(headers={'Content-Length': '9'})))
        self.assertFalse(result['complete'])
        self.assertEqual(result['failure'], 'content_length_invalid_or_mismatch')
        self.assertNotIn('content-length', result['headers'])


if __name__ == '__main__':
    unittest.main()
