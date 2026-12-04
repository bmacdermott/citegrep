"""Identifier splitting: the FTS ``terms`` column lets multi-word queries
reach CamelCase / acronym / snake_case / kebab-case names, while ``content``
stays verbatim and exact symbol lookups keep ranking first.

The fixture mirrors the httpx layout that exposed the problem: ``basic auth
header`` used to miss ``BasicAuth`` and ``gzip decoder`` missed
``GZipDecoder``; ``_urls.py`` carries an ``https://user:pass@`` docstring
example that used to get the whole file dropped by the secret filter.
"""

import os
import shutil
import sqlite3
import tempfile
import unittest

from _support import build, write

from citegrep.chunker import identifier_terms, split_identifier
from citegrep.search import run_search

AUTH_PY = '''\
import base64
import typing


class Auth:
    """Base class for all authentication schemes."""

    def auth_flow(self, request):
        yield request


class BasicAuth(Auth):
    """Uses HTTP Basic authentication with a (username, password) pair."""

    def __init__(self, username, password):
        self._auth_header = self._build_auth_header(username, password)

    def auth_flow(self, request):
        request.headers["Authorization"] = self._auth_header
        yield request

    def _build_auth_header(self, username, password):
        userpass = b":".join((username, password))
        token = base64.b64encode(userpass).decode()
        return f"Basic {token}"


class NetRCAuth(Auth):
    """Use a 'netrc' file to lookup basic auth credentials based on the url host."""

    def auth_flow(self, request):
        auth_info = self._netrc_info.authenticators(request.url.host)
        yield request
'''

DECODERS_PY = '''\
import zlib


class ContentDecoder:
    def decode(self, data):
        raise NotImplementedError()


class IdentityDecoder(ContentDecoder):
    def decode(self, data):
        return data


class GZipDecoder(ContentDecoder):
    """Handle 'gzip' encoding."""

    def __init__(self):
        self.decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)

    def decode(self, data):
        return self.decompressor.decompress(data)
'''

MODELS_PY = '''\
class Response:
    def iter_text(self):
        decoder = TextDecoder(encoding=self.encoding or "utf-8")
        for chunk in self.iter_bytes():
            yield decoder.decode(chunk)

    def iter_bytes(self):
        # Content decoding (gzip, deflate, br) happens in the decoder.
        yield self.content
'''

TRANSPORT_PY = '''\
class BaseTransport:
    def handle_request(self, request):
        raise NotImplementedError()


class HTTPTransport(BaseTransport):
    def __init__(self, verify=True, http2=False):
        self._pool = None

    def handle_request(self, request):
        return self._pool.handle_request(request)


class AsyncHTTPTransport(BaseTransport):
    async def handle_async_request(self, request):
        return await self._pool.handle_async_request(request)
'''

URLS_PY = '''\
class URL:
    """
    url = httpx.URL("HTTPS://jo%40email.com''' + ''':a%20secret@müller.de:1234/pa%20th?search=ab")
    """

    def __init__(self, url=""):
        self._uri_reference = url

    def copy_with(self, **kwargs):
        return URL(self._uri_reference)


class QueryParams:
    def __init__(self, *args, **kwargs):
        self._dict = {}
'''

CLIENT_PY = '''\
class BaseClient:
    def _merge_url(self, url):
        merge_url = URL(url)
        return merge_url.copy_with(raw_path=b"/")

    def _redirect_url(self, request, response):
        location = response.headers["Location"]
        url = URL(location)
        return url.copy_with(fragment=None)
'''

FILES = {
    "httpx/_auth.py": AUTH_PY,
    "httpx/_decoders.py": DECODERS_PY,
    "httpx/_models.py": MODELS_PY,
    "httpx/_transports/default.py": TRANSPORT_PY,
    "httpx/_urls.py": URLS_PY,
    "httpx/_client.py": CLIENT_PY,
    "docs/auth.md": "# Authentication\n\nPass a tuple to use basic auth: the header is set for you.\n",
}


def search(db, query, **extra):
    code, payload = run_search(db, {"query": query, **extra})
    assert code == 200, payload
    return payload["results"]


class SplitIdentifierTest(unittest.TestCase):
    def test_splits(self):
        cases = {
            "BasicAuth": ["basic", "auth"],
            "HTTPTransport": ["http", "transport"],
            "GZipDecoder": ["g", "gzip", "zip", "decoder"],
            "async_pre_call_hook": ["async", "pre", "call", "hook"],
            "repo-index-server": ["repo", "index", "server"],
            "RepoIndex.query": ["repo", "index", "query"],
            "base64Encode": ["base64", "encode"],
            "HTTP2Connection": ["http2", "connection"],
            "IOError": ["io", "error"],
        }
        for token, parts in cases.items():
            with self.subTest(token=token):
                self.assertEqual(split_identifier(token), parts)

    def test_identifier_terms_skips_single_words(self):
        self.assertEqual(identifier_terms("URL sha256 decode 1.2 end."), "")
        self.assertEqual(
            identifier_terms("class BasicAuth(Auth): x = _auth_header"),
            "basic auth auth header",
        )


class IdentifierSearchTest(unittest.TestCase):
    """Built on the httpx-shaped fixture instead of the shared one."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix="citegrep-ident-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        repo = os.path.join(cls.tmp, "httpx")
        for rel, text in FILES.items():
            write(repo, rel, text)
        cls.db = os.path.join(cls.tmp, "index.db")
        code, summary = build(repo, cls.db)
        assert code == 0, summary
        cls.summary = summary

    def test_http_example_url_file_is_indexed(self):
        self.assertEqual(self.summary["filters"]["filtered_secret"], 0)
        self.assertEqual(self.summary["filters"]["filtered_secret_files"], [])

    def test_basic_auth_header_finds_BasicAuth(self):
        hits = search(self.db, "basic auth header")
        # docs/auth.md says "basic auth ... header" in plain words and may
        # outrank the code (BM25 favours short chunks); that is a fair hit.
        # BasicAuth must be in the top 3 and be the best code hit.
        top3 = [h["symbol"] for h in hits[:3]]
        self.assertTrue(any(s.startswith("BasicAuth") for s in top3), top3)
        code_hits = [h for h in hits if h["path"].endswith(".py")]
        self.assertTrue(code_hits[0]["symbol"].startswith("BasicAuth"), code_hits[0])
        self.assertEqual(code_hits[0]["path"], "httpx/_auth.py")

    def test_gzip_decoder_finds_GZipDecoder(self):
        hits = search(self.db, "gzip decoder")
        self.assertTrue(hits, "no results")
        self.assertTrue(hits[0]["symbol"].startswith("GZipDecoder"), hits[0])

    def test_http_transport_phrase(self):
        hits = search(self.db, "http transport")
        self.assertTrue(hits[0]["symbol"].startswith("HTTPTransport"), hits[0])

    def test_exact_symbol_HTTPTransport_ranks_first(self):
        top = search(self.db, "HTTPTransport")[0]
        self.assertEqual((top["symbol"], top["match"]), ("HTTPTransport", "symbol"))
        self.assertEqual(top["path"], "httpx/_transports/default.py")

    def test_exact_symbol_URL_copy_with_ranks_first(self):
        top = search(self.db, "URL.copy_with")[0]
        self.assertEqual((top["symbol"], top["match"]), ("URL.copy_with", "symbol"))
        self.assertEqual(top["path"], "httpx/_urls.py")

    def test_exact_symbol_QueryParams_ranks_first(self):
        top = search(self.db, "QueryParams")[0]
        self.assertEqual((top["symbol"], top["match"]), ("QueryParams", "symbol"))

    def test_snippets_are_verbatim(self):
        conn = sqlite3.connect(self.db)
        try:
            for path, content in conn.execute("SELECT path, content FROM fts"):
                with self.subTest(path=path):
                    self.assertIn(content, FILES[path])
        finally:
            conn.close()
        for hit in search(self.db, "basic auth header"):
            body = "\n".join(line.split("| ", 1)[1] for line in hit["snippet"].split("\n")
                             if "| " in line and not line.endswith("| …"))
            for line in body.split("\n"):
                self.assertIn(line, FILES[hit["path"]])

    def test_terms_column_does_not_widen_metadata(self):
        # branch / revision values never match through content or terms.
        self.assertEqual(search(self.db, "untracked"), [])


if __name__ == "__main__":
    unittest.main()
