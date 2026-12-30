"""A fake Uniview device (NVR or camera): HTTP Digest authentication and the LAPI envelope, on 127.0.0.1.

    fake = FakeLapi(); await fake.start()
    client = LapiClient("127.0.0.1", "admin", "secret", fake.port)

`fake.store` maps a path (without the query) to the `Data` of a GET; a PUT replaces the entry, so a test can
read back what the client wrote. A value may also be a callable `(request, body) -> Data` for interfaces that
depend on the query. Unknown paths answer ResponseCode 4 "Not Supported", like a real device. Like a real
NVR it answers HTTP 599 to requests that arrive while another is being served.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Callable

from aiohttp import web

REALM = "fake-unv"
NONCE = "0123456789abcdef"


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


class FakeLapi:
    def __init__(self, user: str = "admin", password: str = "secret", reject_overlap: bool = False) -> None:
        self.user = user
        self.password = password
        self.reject_overlap = reject_overlap
        self.store: dict[str, Any] = {}
        self.requests: list[tuple[str, str, Any]] = []  # (method, path with query, body)
        self.fail_599 = 0  # the next N requests are answered with 599
        self.delay = 0.0
        self.max_inflight = 0
        self._inflight = 0
        self._runner: web.AppRunner | None = None
        self.port = 0

    async def start(self, host: str = "127.0.0.1") -> "FakeLapi":
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        return self

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    # -- digest ------------------------------------------------------------------------------------------

    def _authorized(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Digest "):
            return False
        params = {k: v1 or v2 for k, v1, v2 in re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]+))', header)}
        if params.get("username") != self.user or params.get("nonce") != NONCE:
            return False
        ha1 = _md5(f"{self.user}:{REALM}:{self.password}")
        ha2 = _md5(f"{request.method}:{params.get('uri')}")
        if params.get("qop") == "auth":
            expected = _md5(f"{ha1}:{NONCE}:{params['nc']}:{params['cnonce']}:auth:{ha2}")
        else:
            expected = _md5(f"{ha1}:{NONCE}:{ha2}")
        return params.get("response") == expected

    # -- envelope ----------------------------------------------------------------------------------------

    @staticmethod
    def _envelope(path: str, data: Any = None, code: int = 0, text: str = "Succeed") -> web.Response:
        body = {"Response": {"ResponseURL": path, "ResponseCode": code, "ResponseString": text, "StatusCode": 0,
                             "Data": "null" if data is None else data}}
        return web.json_response(body)

    async def _handle(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.Response(status=401, headers={
                "WWW-Authenticate": f'Digest realm="{REALM}", nonce="{NONCE}", qop="auth", algorithm="MD5"'})
        self._inflight += 1
        self.max_inflight = max(self.max_inflight, self._inflight)
        try:
            if self.fail_599 > 0 or (self.reject_overlap and self._inflight > 1):
                self.fail_599 = max(0, self.fail_599 - 1)
                return web.Response(status=599, reason="OK")
            if self.delay:
                await asyncio.sleep(self.delay)
            raw = await request.read()
            body = json.loads(raw) if raw else None
            self.requests.append((request.method, request.path_qs, body))
            path = request.path
            if request.method == "GET" or path in self.store and callable(self.store[path]):
                if path not in self.store:
                    return self._envelope(request.path_qs, code=4, text="Not Supported")
                value = self.store[path]
                result = value(request, body) if callable(value) else value
                if isinstance(result, bytes):  # a snapshot is the JPEG itself, not an envelope
                    return web.Response(body=result, content_type="image/jpeg")
                return self._envelope(request.path_qs, result)
            if request.method in ("PUT", "POST", "DELETE"):
                if path not in self.store:
                    return self._envelope(request.path_qs, code=4, text="Not Supported")
                if request.method == "PUT":
                    self.store[path] = body
                return self._envelope(request.path_qs)
            return self._envelope(request.path_qs, code=4, text="Not Supported")
        finally:
            self._inflight -= 1


def nvr_store(fixture: dict[str, Any]) -> dict[str, Any]:
    """The store of a fake NVR from tests/fixtures/nvr.json ({path-with-query: {code, data}})."""
    store: dict[str, Any] = {}
    for key, answer in fixture.items():
        if answer.get("code") == 0:
            store[key.split("?")[0]] = answer["data"]
    return store
