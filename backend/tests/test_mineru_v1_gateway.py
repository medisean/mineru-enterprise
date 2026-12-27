import asyncio
import os

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import Headers

os.environ.setdefault("DEBUG", "true")
from app.api.v1.endpoints import mineru_v1


def test_hop_headers_and_repeated_headers():
    headers = httpx.Headers([("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"),
                             ("Connection", "x-private"), ("x-private", "secret")])
    assert mineru_v1.forwarding_headers(headers) == [("set-cookie", "a=1"), ("set-cookie", "b=2")]
    assert mineru_v1.forwarding_headers(Headers({"Range": "bytes=0-15"})) == [("range", "bytes=0-15")]


def test_streaming_proxy_preserves_contract(monkeypatch):
    async def run():
        received = {}

        async def handle(request):
            received.update(method=request.method, url=str(request.url),
                            headers=request.headers, body=await request.aread())
            class Body(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b"document-bytes"
            return httpx.Response(206, stream=Body(), headers={
                "Content-Range": "bytes 0-13/100", "Content-Disposition": "attachment; filename=test.zip",
                "Connection": "x-private", "x-private": "drop-me",
            })

        real_client = httpx.AsyncClient
        monkeypatch.setattr(mineru_v1.httpx, "AsyncClient", lambda **kwargs:
                            real_client(transport=httpx.MockTransport(handle)))
        app = FastAPI()
        app.include_router(mineru_v1.router)
        async with real_client(transport=httpx.ASGITransport(app), base_url="http://public:8080") as client:
            response = await client.put("/v1/tasks/job/uploads/file%20id?x=a%2Bb", content=b"input-pdf",
                                        headers={"Authorization": "Bearer test-key", "Range": "bytes=0-13"})
        assert response.status_code == 206
        assert response.content == b"document-bytes"
        assert response.headers["content-range"] == "bytes 0-13/100"
        assert "x-private" not in response.headers
        assert received["body"] == b"input-pdf"
        assert received["method"] == "PUT"
        assert received["url"].endswith("/v1/tasks/job/uploads/file%20id?x=a%2Bb")
        assert received["headers"]["host"] == "public:8080"
        assert received["headers"]["authorization"] == "Bearer test-key"
        assert received["headers"]["range"] == "bytes=0-13"
    asyncio.run(run())


def test_unavailable_upstream_returns_structured_error(monkeypatch):
    async def run():
        async def fail(request):
            raise httpx.ConnectError("unavailable", request=request)
        real_client = httpx.AsyncClient
        monkeypatch.setattr(mineru_v1.httpx, "AsyncClient", lambda **kwargs:
                            real_client(transport=httpx.MockTransport(fail)))
        app = FastAPI()
        app.include_router(mineru_v1.router)
        async with real_client(transport=httpx.ASGITransport(app), base_url="http://test") as client:
            response = await client.get("/v1/health")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "service_unavailable"
    asyncio.run(run())
