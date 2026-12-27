"""Real model/HTTP checks. Run with MINERU_TEST_BASE_URL=http://localhost:8000.

The server must advertise all four tiers and have the ONNX/GGUF models downloaded.
No mocked parser is used: assertions examine downloaded document contents.
"""
import hashlib
import io
import json
import os
import time
from zipfile import ZipFile

import httpx
import pytest

BASE = os.getenv("MINERU_TEST_BASE_URL")
pytestmark = pytest.mark.skipif(not BASE, reason="Set MINERU_TEST_BASE_URL for real inference tests")


@pytest.fixture(scope="module")
def client():
    headers = {}
    if os.getenv("MINERU_TEST_API_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["MINERU_TEST_API_KEY"]
    with httpx.Client(base_url=BASE or "http://localhost:8000", headers=headers, timeout=90) as c:
        yield c


@pytest.fixture(scope="module")
def pdf():
    from reportlab.pdfgen.canvas import Canvas
    out = io.BytesIO()
    canvas = Canvas(out)
    for number in range(1, 4):
        canvas.drawString(72, 740, f"Native API page marker PAGE_{number}")
        canvas.drawString(72, 700, "MinerU official protocol integration test")
        canvas.showPage()
    canvas.save()
    return out.getvalue()


def create(client, pdf, **options):
    files = options.pop("files", [{"file_name": "three-pages.pdf", "bytes": len(pdf)}])
    response = client.post("/v1/tasks", json={"files": files, **options})
    assert response.status_code == 202, response.text
    return response.json()


def upload(client, created, data):
    for item in created["files"]:
        if "upload" in item:
            link = item["upload"]
            assert link["url"].startswith(str(client.base_url).rstrip("/")), link
            response = client.put(link["url"], content=data, headers=link["headers"])
            assert response.status_code == 200, response.text


def finish(client, created):
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        response = client.get("/v1/tasks/" + created["task_id"])
        assert response.status_code == 200, response.text
        task = response.json()
        if task["status"] in {"completed", "failed", "partial", "canceled"}:
            assert task["status"] == "completed", task
            return task
        time.sleep(1)
    pytest.fail(f"Task timed out: {created['task_id']}")


def result(client, task, index=0):
    item = task["files"][index]
    response = client.get(item["result_url"])
    assert response.status_code == 200, response.text
    archive = ZipFile(io.BytesIO(response.content))
    assert archive.testzip() is None
    return archive


def markdown(archive):
    return "\n".join(archive.read(n).decode() for n in archive.namelist() if n.endswith(".md")).replace("\\_", "_")


def test_discovery_and_openapi(client):
    assert client.get("/v1/health").json()["version"] == "4.5.6"
    assert {t["id"] for t in client.get("/v1/tiers").json()["data"]} == {"flash", "basic", "standard", "advanced"}
    models = client.get("/v1/models").json()["data"]
    assert models[0]["id"] == "mineru-4.5.6"
    assert client.get("/v1/models/" + models[0]["id"]).json() == models[0]
    assert client.get("/v1/models/unknown").status_code == 404
    schema = client.get("/v1/openapi.json").json()
    assert set(schema["paths"]) == {
        "/v1/health", "/v1/models", "/v1/models/{model}", "/v1/tiers",
        "/v1/usage", "/v1/tasks", "/v1/tasks/{task_id}",
        "/v1/tasks/{task_id}/uploads/{file_id}", "/v1/tasks/{task_id}/cancel",
        "/v1/files/{file_id}", "/v1/files/{file_id}/content",
    }
    assert client.get("/v1/docs").status_code == 200
    for path in ("/v1/tasks/missing", "/v1/files/missing", "/v1/files/missing/content"):
        response = client.get(path)
        assert response.status_code == 404
        assert set(response.json()) == {"error"}


@pytest.mark.parametrize("field,value", [
    ("tier", "unknown"), ("ocr_mode", "unknown"), ("page_range", "0"),
    ("output_formats", []), ("output_formats", ["pdf"]),
    ("language", "en"), ("formula_enable", False), ("table_enable", False),
    ("backend", "pipeline"), ("image_analysis", True), ("server_url", "http://localhost"),
    ("parse_method", "ocr"), ("return_md", True),
])
def test_invalid_or_removed_task_parameters(client, pdf, field, value):
    response = client.post("/v1/tasks", json={
        "files": [{"file_name": "test.pdf", "bytes": len(pdf)}], field: value,
    })
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"]


@pytest.mark.parametrize("item", [
    {}, {"file_name": "../bad.pdf", "bytes": 1}, {"file_name": "bad.pdf"},
    {"file_name": "a.pdf", "bytes": 0}, {"file_name": "a.pdf", "bytes": "1"},
    {"file_name": "a.pdf", "bytes": 1, "sha256sum": "wrong"},
    {"file_name": "a.pdf", "url": "not a URL"},
    {"file_name": "a.pdf", "bytes": 1, "page_range": "0"},
    {"file_name": "a.pdf", "bytes": 1, "file_id": "client-id"},
])
def test_invalid_file_parameters(client, item):
    response = client.post("/v1/tasks", json={"files": [item]})
    assert response.status_code == 400, response.text
    assert "error" in response.json()


def test_strict_submission_transport(client, pdf):
    for response in (
        client.post("/v1/tasks?tier=flash", json={"files": [{"file_name": "a.pdf", "bytes": len(pdf)}]}),
        client.post("/v1/tasks", data={"files": "[]"}),
        client.post("/v1/tasks", content=b"{", headers={"Content-Type": "application/json"}),
        client.post("/v1/tasks", json={"files": []}),
    ):
        assert response.status_code in {400, 415}, response.text
        assert "error" in response.json()


@pytest.mark.parametrize("tier", ["flash", "basic", "standard", "advanced"])
def test_tier_and_real_page_selection(client, pdf, tier):
    created = create(client, pdf, tier=tier, ocr_mode="auto", page_range="2", output_formats=["default"])
    upload(client, created, pdf)
    task = finish(client, created)
    assert task["files"][0]["parse"]["tier"] == tier
    assert task["files"][0]["parse"]["parser_version"] == "4.5.6"
    text = markdown(result(client, task))
    assert "PAGE_2" in text
    assert "PAGE_1" not in text and "PAGE_3" not in text


def test_each_file_range_overrides_default_and_sha_cache(client, pdf):
    checksum = hashlib.sha256(pdf).hexdigest()
    created = create(client, pdf, tier="flash", page_range="1", files=[
        {"file_name": "中文 空格.pdf", "bytes": len(pdf), "sha256sum": checksum, "page_range": "r1"},
        {"file_name": "first.pdf", "bytes": len(pdf), "sha256sum": checksum},
    ])
    upload(client, created, pdf)
    task = finish(client, created)
    assert task["progress"] == {"completed": 2, "failed": 0, "total": 2}
    assert task["files"][0]["file_name"] == "中文 空格.pdf"
    last, first = markdown(result(client, task, 0)), markdown(result(client, task, 1))
    assert "PAGE_3" in last and "PAGE_1" not in last
    assert "PAGE_1" in first and "PAGE_3" not in first
    cached = create(client, pdf, tier="flash", files=[
        {"file_name": "cached.pdf", "bytes": len(pdf), "sha256sum": checksum}
    ])
    assert "upload" not in cached["files"][0], cached
    cached_archive = result(client, finish(client, cached))
    # Repeated running headers can be omitted from Markdown by the renderer.
    assert len(json.loads(cached_archive.read("middle_json.json"))["pages"]) == 3


@pytest.mark.parametrize("mode", ["auto", "txt", "ocr"])
def test_ocr_mode_on_image_only_pdf(client, mode):
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new("RGB", (1200, 500), "white")
    ImageDraw.Draw(image).text((80, 150), "SCAN MODE CHECK 456", font=ImageFont.load_default(size=55), fill="black")
    out = io.BytesIO()
    image.save(out, format="PDF", resolution=120)
    data = out.getvalue()
    created = create(client, data, tier="basic", ocr_mode=mode)
    upload(client, created, data)
    archive = result(client, finish(client, created))
    text = markdown(archive)
    middle = json.loads(archive.read("middle_json.json"))
    # Actual analyzer metadata, not the submitted request: txt can still use
    # upstream's regional OCR fallback when no usable text layer exists.
    assert middle["extensions"]["mineru"]["parse_mode"] == ("ocr" if mode == "auto" else mode)
    assert "SCAN MODE CHECK" in text, text


@pytest.mark.parametrize("format", ["default", "docx", "html", "latex"])
def test_native_output_format_artifacts(client, pdf, format):
    created = create(client, pdf, tier="flash", page_range="1", output_formats=[format])
    upload(client, created, pdf)
    task = finish(client, created)
    assert task["output_formats"] == [format]
    item = task["files"][0]
    response = client.get(item["result_url"])
    assert response.status_code == 200
    metadata = client.get("/v1/files/" + item["file_id"])
    assert metadata.status_code == 200
    assert metadata.json()["bytes"] == len(response.content)
    assert metadata.json()["purpose"] == "parse_output"
    if format == "docx":
        archive = ZipFile(io.BytesIO(response.content))
        assert b"PAGE_1" in archive.read("word/document.xml")
    elif format == "html":
        assert "PAGE_1" in response.text and "<" in response.text
    else:
        archive = ZipFile(io.BytesIO(response.content))
        assert archive.testzip() is None
        if format == "default":
            assert "PAGE_1" in markdown(archive)
            middle = next(n for n in archive.namelist() if n.endswith("middle_json.json"))
            assert json.loads(archive.read(middle))["schema_version"] == "2.1"
        else:
            assert any(n.endswith(".tex") for n in archive.namelist())
    partial = client.get(item["result_url"], headers={"Range": "bytes=0-15"})
    assert partial.status_code == 206
    assert partial.content == response.content[:16]


def test_combined_formats_deduplicate_and_usage(client, pdf):
    before = client.get("/v1/usage").json()
    created = create(client, pdf, tier="flash", page_range="1,3", output_formats=["default", "html", "docx", "latex", "html"])
    upload(client, created, pdf)
    task = finish(client, created)
    assert task["output_formats"] == ["default", "html", "docx", "latex"]
    archive = result(client, task)
    names = archive.namelist()
    for extension in (".md", ".html", ".docx", ".tex"):
        assert any(n.endswith(extension) for n in names), names
    after = client.get("/v1/usage").json()
    assert after["current"]["files_processed"] > before["current"]["files_processed"]


def test_cancel_waiting_upload_and_lease_header(client, pdf):
    created = create(client, pdf, tier="flash")
    path = "/v1/tasks/" + created["task_id"]
    assert client.get(path, headers={"X-MinerU-Task-Lease-Seconds": "60"}).status_code == 200
    assert client.get(path, headers={"X-MinerU-Task-Lease-Seconds": "3601"}).status_code == 400
    canceled = client.post(path + "/cancel")
    assert canceled.status_code == 200
    assert canceled.json()["status"] == "canceled"
    assert canceled.json()["files"][0]["status"] == "canceled"


@pytest.mark.parametrize("with_metadata", [False, True])
def test_https_url_source_and_native_document_flash(client, with_metadata):
    url = os.getenv("MINERU_TEST_SOURCE_URL", "https://example.com/")
    item = {"file_name": "source.html", "url": url}
    if with_metadata:
        source = httpx.get(url, follow_redirects=True, timeout=60)
        source.raise_for_status()
        item.update(bytes=len(source.content), sha256sum=hashlib.sha256(source.content).hexdigest())
    created = create(client, b"", files=[item], tier="advanced")
    assert "upload" not in created["files"][0]
    task = finish(client, created)
    assert task["files"][0]["parse"]["tier"] == "flash"
    assert "Example Domain" in markdown(result(client, task))
    assert task["files"][0]["bytes"] > 0


@pytest.mark.parametrize("metadata", ["bytes", "sha256sum"])
def test_upload_metadata_mismatch_is_rejected(client, pdf, metadata):
    item = {"file_name": "mismatch.pdf", "bytes": len(pdf)}
    if metadata == "bytes":
        item["bytes"] += 1
    else:
        item["sha256sum"] = "0" * 64
    created = create(client, pdf, tier="flash", files=[item])
    link = created["files"][0]["upload"]
    response = client.put(link["url"], content=pdf, headers=link["headers"])
    assert response.status_code == 400, response.text
    assert "error" in response.json()


def test_defaults_null_tier_and_all_pages(client, pdf):
    created = create(client, pdf, tier=None, page_range="all", files=[
        {"file_name": "defaults.pdf", "bytes": len(pdf), "page_range": None}
    ])
    upload(client, created, pdf)
    task = finish(client, created)
    assert task["files"][0]["parse"]["tier"] == "standard"
    assert task["output_formats"] == ["default"]
    assert len(json.loads(result(client, task).read("middle_json.json"))["pages"]) == 3


def test_manifest_file_count_limit(client):
    response = client.post("/v1/tasks", json={"files": [{"file_name": "a.pdf", "bytes": 1}] * 101})
    assert response.status_code == 400
    assert "error" in response.json()
