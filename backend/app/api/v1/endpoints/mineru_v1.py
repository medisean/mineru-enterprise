"""Stream the version-pinned official API without translating its contract."""
import httpx
from fastapi import APIRouter, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from app.core.config import settings

router = APIRouter(tags=["MinerU V1"])
_HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
                "te", "trailer", "transfer-encoding", "upgrade"}


def forwarding_headers(headers):
    excluded = _HOP_HEADERS | {
        item.strip().lower() for item in headers.get("connection", "").split(",")
    }
    items = headers.multi_items() if isinstance(headers, httpx.Headers) else headers.items()
    return [(k, v) for k, v in items if k.lower() not in excluded]


async def forward(request: Request, path: str):
    client = httpx.AsyncClient(timeout=httpx.Timeout(3600, connect=10), trust_env=False)
    url = httpx.URL(settings.MINERU_V1_URL.rstrip("/") + path).copy_with(
        query=request.url.query.encode("ascii")
    )
    upstream = None
    try:
        upstream_request = client.build_request(
            request.method, url, headers=forwarding_headers(request.headers),
            content=request.stream(),
        )
        upstream = await client.send(upstream_request, stream=True)
    except httpx.HTTPError:
        await client.aclose()
        return JSONResponse(status_code=503, content={"error": {
            "code": "service_unavailable", "message": "Official MinerU API is unavailable"
        }})
    except BaseException:
        await client.aclose()
        raise

    async def close():
        await upstream.aclose()
        await client.aclose()

    async def body():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await close()

    response = StreamingResponse(body(), status_code=upstream.status_code,
                                 background=BackgroundTask(close))
    response.raw_headers = [(k.encode("latin-1"), v.encode("latin-1"))
                            for k, v in forwarding_headers(upstream.headers)]
    return response


@router.get("/v1/openapi.json", include_in_schema=False)
async def official_openapi(request: Request):
    return await forward(request, "/openapi.json")


@router.get("/v1/docs", include_in_schema=False)
async def official_docs():
    return get_swagger_ui_html(openapi_url="/v1/openapi.json", title="MinerU Official V1 API")


@router.api_route("/v1/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                  include_in_schema=False)
async def official_api(request: Request, path: str):
    # Use the original escaped path so filenames/IDs and query parameters are not reinterpreted.
    return await forward(request, request.scope["raw_path"].decode("ascii"))
