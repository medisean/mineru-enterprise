import pytest
from pydantic import ValidationError

from app.schemas.schemas import (CreateTaskRequest, ExtractTaskRequest, BatchFileUrlsRequest,
                                 BatchUrlExtractRequest, AgentUrlParseRequest, AgentFileParseRequest)
from app.services.mineru_compat import build_mineru_command


@pytest.mark.parametrize("model,required", [
    (CreateTaskRequest, dict(s3_key="a", original_filename="a.pdf", file_size_bytes=1)),
    (ExtractTaskRequest, dict(url="https://example.com/a.pdf")),
    (BatchFileUrlsRequest, dict(files=[])), (BatchUrlExtractRequest, dict(files=[])),
    (AgentUrlParseRequest, dict(url="https://example.com/a.pdf")),
    (AgentFileParseRequest, dict(file_name="a.pdf")),
])
def test_removed_controls_fail_instead_of_being_ignored(model, required):
    model(**required)
    for invalid in ({"language": "en"}, {"enable_formula": False}, {"enable_table": False}):
        with pytest.raises(ValidationError):
            model(**required, **invalid)


def test_enterprise_options_accept_current_cli_parameters():
    task = CreateTaskRequest(s3_key="a", original_filename="a.pdf", file_size_bytes=1,
                             parse_options={"tier": "advanced", "ocr-mode": "ocr", "pages": "r1",
                                            "disable-image-analysis": True, "remote-url": "http://service:8000",
                                            "api-key": "test-key"})
    command = build_mineru_command("a.pdf", "/tmp/out", backend="basic", parse_options=task.parse_options)
    for option, expected in (("--tier", "advanced"), ("--ocr-mode", "ocr"), ("--pages", "r1"),
                             ("--remote-url", "http://service:8000"), ("--api-key", "test-key")):
        assert command[command.index(option) + 1] == expected
    assert "--disable-image-analysis" in command
    for removed in ("lang", "formula", "table", "backend", "device", "formats", "ocr"):
        with pytest.raises(ValidationError):
            CreateTaskRequest(s3_key="a", original_filename="a.pdf", file_size_bytes=1,
                              parse_options={removed: "x"})
