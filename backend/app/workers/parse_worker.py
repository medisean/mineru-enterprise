"""
Celery worker — MinerU document parsing tasks.
"""
import os
import io
import shlex
import zipfile
import signal
import tempfile
import time
import shutil
import structlog
from datetime import datetime, timezone
from pathlib import Path
from celery import Celery

from app.services.markdown_utils import convert_html_tables_to_markdown
from app.services.official_result_exports import (
    ensure_full_result_zip,
    normalize_extra_formats,
    render_extra_format_files,
)
from app.services.mineru_compat import (
    build_mineru_command,
    extract_mineru_zip,
    is_transient_derived_ocr_model_error,
)
from app.services.preview_alignment import build_page_map_file

from app.core.config import settings
from app.core.schema_compat import try_ensure_sync_schema_compat

logger = structlog.get_logger(__name__)

IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "tiff"}

celery_app = Celery(
    "mineru_worker",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_routes={
        "app.workers.parse_worker.parse_document_cpu": {"queue": "parse_cpu"},
        "app.workers.parse_worker.parse_document_gpu": {"queue": "parse_gpu"},
        "app.workers.parse_worker.prepare_office_preview": {"queue": "preview"},
        "app.workers.webhook_worker.deliver_webhook": {"queue": "webhook"},
    },
)


# ── Reusable DB engine for Celery worker ─────────────────────────────────
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from celery.signals import worker_process_init

_sync_db_url = settings.DATABASE_URL.replace("+asyncpg", "+psycopg2")
_engine = create_engine(
    _sync_db_url,
    pool_size=5,
    max_overflow=3,
    pool_pre_ping=True,
    pool_recycle=1800,
)
_SessionFactory = sessionmaker(_engine)


def _ensure_worker_schema_compat(source: str = "parse_worker") -> None:
    try_ensure_sync_schema_compat(_engine, source=source)


_ensure_worker_schema_compat("parse_worker_import")


@worker_process_init.connect
def _on_worker_process_init(**_kwargs):
    _ensure_worker_schema_compat("worker_process_init")


def _run_parse(self, task_id: str, input_s3_key: str, output_s3_prefix: str, config: dict):
    """Shared parsing logic used by both CPU and GPU task variants."""
    import subprocess, threading

    # Use the module-level engine/session factory (connection pool is reused)
    _ensure_worker_schema_compat("parse_task_start")
    Session = _SessionFactory
    run_attempt = int(config.get("run_attempt") or 0)
    tmp_path = None

    def is_terminal_status(status) -> bool:
        from app.models.models import TaskStatus
        return status in {TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.CANCELLED}

    def update_task_status(status, progress=None, error=None, output_prefix=None):
        with Session() as session:
            from app.models.models import ParseTask, TaskStatus
            task = session.get(ParseTask, task_id)
            if task and task.run_attempt == run_attempt:
                if status == "processing" and is_terminal_status(task.status):
                    return False
                task.status = TaskStatus(status)
                if progress is not None:
                    task.progress = progress
                if error:
                    task.error_message = error
                if output_prefix:
                    task.output_s3_prefix = output_prefix
                if status == "processing":
                    now = datetime.now(timezone.utc)
                    if task.started_at is None:
                        task.started_at = now
                    task.last_heartbeat_at = now
                elif status in ("success", "failed"):
                    task.completed_at = datetime.now(timezone.utc)
                    task.last_heartbeat_at = None
                session.commit()

                # Fire webhook callback on terminal states
                if status in ("success", "failed") and task.callback_url:
                    try:
                        from app.workers.webhook_worker import dispatch_webhook
                        dispatch_webhook(
                            task_id=task_id,
                            callback_url=task.callback_url,
                            callback_seed=task.callback_seed or "",
                            status=status,
                            user_id=task.user_id,
                            data_id=task.data_id,
                            progress=task.progress,
                            error_message=task.error_message,
                            output_s3_prefix=task.output_s3_prefix,
                            created_at=task.created_at.isoformat() if task.created_at else None,
                            completed_at=task.completed_at.isoformat() if task.completed_at else None,
                        )
                    except Exception as e:
                        logger.warning("Failed to dispatch webhook", task_id=task_id, error=str(e))
                return True
            return False

    def task_can_run():
        with Session() as session:
            from app.models.models import ParseTask
            task = session.get(ParseTask, task_id)
            return bool(task and task.run_attempt == run_attempt and not is_terminal_status(task.status))

    def heartbeat(progress=None):
        with Session() as session:
            from app.models.models import ParseTask, TaskStatus
            task = session.get(ParseTask, task_id)
            if not task or task.run_attempt != run_attempt:
                return False
            if is_terminal_status(task.status):
                return False
            if task.status != TaskStatus.PROCESSING:
                task.status = TaskStatus.PROCESSING
            if progress is not None:
                task.progress = progress
            task.last_heartbeat_at = datetime.now(timezone.utc)
            session.commit()
            return True

    def terminate_process(process):
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=10)
        except Exception:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except Exception:
                pass

    try:
        if not task_can_run():
            return {"status": "cancelled", "output_prefix": output_s3_prefix, "files": []}
        if not update_task_status("processing", progress=5):
            return {"status": "cancelled", "output_prefix": output_s3_prefix, "files": []}
        self.update_state(state="PROGRESS", meta={"progress": 5, "message": "Downloading file"})

        from app.services.storage import storage_service

        # Download input from S3
        file_bytes = storage_service.download_bytes(input_s3_key)
        update_task_status("processing", progress=20)
        self.update_state(state="PROGRESS", meta={"progress": 20, "message": "File downloaded, parsing..."})

        # Write to temp file
        suffix = "." + input_s3_key.rsplit(".", 1)[-1].lower()
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(file_bytes)
            tmp_path = tmp.name

        # Enforce the documented page limits for PDF inputs while keeping the
        # check streaming-friendly. Agent tasks use the lightweight 20-page
        # limit; precision/official tasks use the 200-page limit.
        task_username = None
        with Session() as session:
            from app.models.models import ParseTask, User
            task_record = session.get(ParseTask, task_id)
            if task_record:
                owner = session.get(User, task_record.user_id)
                task_username = owner.username if owner else None
        page_count = _pdf_page_count(tmp_path) if suffix == ".pdf" else None
        if page_count is not None:
            page_limit = (
                settings.AGENT_MAX_PAGE_COUNT
                if task_username == "agent_system"
                else settings.OFFICIAL_MAX_PAGE_COUNT
            )
            if page_count > page_limit:
                raise RuntimeError(
                    f"File page count exceeds the {page_limit}-page limit"
                )

        # Build the MinerU 4.x stateless CLI command with the full Enterprise
        # parameter set. The old 3.x flags are intentionally not emitted.
        backend = config.get("backend") or settings.MINERU_BACKEND
        is_ocr = config.get("is_ocr")
        page_ranges = config.get("page_ranges")
        parse_options = config.get("parse_options") or {}
        image_analysis = _parse_bool_option(
            parse_options.get("image-analysis", config.get("image_analysis")),
            settings.MINERU_DEFAULT_IMAGE_ANALYSIS,
        )
        extra_formats = normalize_extra_formats(config.get("extra_formats"), config.get("output_format"))
        server_url = (
            config.get("server_url")
            or parse_options.get("url")
            or parse_options.get("server-url")
        )
        api_url = (
            config.get("api_url")
            or parse_options.get("api-url")
            or settings.MINERU_API_URL
            or settings.MINERU_SERVER_URL
        )
        api_key = parse_options.get("api-key") or parse_options.get("api_key") or settings.MINERU_API_KEY

        with tempfile.TemporaryDirectory() as output_dir:
            cmd = build_mineru_command(
                tmp_path,
                output_dir,
                backend=str(backend or ""),
                default_backend=settings.MINERU_API_DEFAULT_BACKEND,
                is_ocr=is_ocr,
                page_ranges=page_ranges,
                image_analysis=image_analysis,
                api_url=api_url or server_url,
                api_key=api_key,
                parse_options=parse_options,
            )

            update_task_status("processing", progress=30)
            self.update_state(state="PROGRESS", meta={"progress": 30, "message": "Running MinerU parser..."})

            log_cmd = list(cmd)
            if "--api-key" in log_cmd:
                key_index = log_cmd.index("--api-key") + 1
                if key_index < len(log_cmd):
                    log_cmd[key_index] = "<redacted>"
            logger.info("MinerU command", cmd=shlex.join(log_cmd), task_id=task_id)

            def run_parse_command():
                process = subprocess.Popen(
                    cmd,
                    start_new_session=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                previous_signal_handlers = {}

                def handle_parse_signal(signum, _frame):
                    terminate_process(process)
                    raise RuntimeError(f"Parse task terminated by signal {signum}")

                for signum in (signal.SIGTERM, signal.SIGINT):
                    previous_signal_handlers[signum] = signal.getsignal(signum)
                    signal.signal(signum, handle_parse_signal)

                stdout_lines: list[str] = []
                stderr_lines: list[str] = []

                def stream_process_output(pipe, target: list[str], stream_name: str):
                    if pipe is None:
                        return
                    try:
                        for line in iter(pipe.readline, ""):
                            target.append(line)
                            text = line.rstrip()
                            if text:
                                log = logger.warning if stream_name == "stderr" else logger.info
                                log("MinerU output", task_id=task_id, stream=stream_name, output=text)
                    finally:
                        try:
                            pipe.close()
                        except Exception:
                            pass

                stdout_thread = threading.Thread(
                    target=stream_process_output,
                    args=(process.stdout, stdout_lines, "stdout"),
                    daemon=True,
                )
                stderr_thread = threading.Thread(
                    target=stream_process_output,
                    args=(process.stderr, stderr_lines, "stderr"),
                    daemon=True,
                )
                stdout_thread.start()
                stderr_thread.start()

                stdout, stderr = "", ""
                started = time.monotonic()
                last_heartbeat = 0.0
                parse_timeout_seconds = max(int(settings.MINERU_PARSE_TIMEOUT_SECONDS), 30)
                try:
                    while True:
                        if process.poll() is not None:
                            break
                        now_monotonic = time.monotonic()
                        if now_monotonic - started > parse_timeout_seconds:
                            terminate_process(process)
                            raise TimeoutError(f"MinerU parsing timed out after {parse_timeout_seconds} seconds")
                        if now_monotonic - last_heartbeat >= settings.TASK_HEARTBEAT_INTERVAL_SECONDS:
                            if not heartbeat(progress=30):
                                terminate_process(process)
                                raise RuntimeError("Parse task was stopped or superseded")
                            last_heartbeat = now_monotonic
                        time.sleep(1)
                finally:
                    stdout_thread.join(timeout=5)
                    stderr_thread.join(timeout=5)
                    stdout = "".join(stdout_lines)
                    stderr = "".join(stderr_lines)
                    for signum, previous_handler in previous_signal_handlers.items():
                        signal.signal(signum, previous_handler)

                return process.returncode, stdout, stderr

            for command_attempt in range(2):
                returncode, stdout, stderr = run_parse_command()
                if stdout:
                    logger.info("MinerU stdout", task_id=task_id, output=_summarize_process_output(stdout))
                if stderr:
                    logger.warning("MinerU stderr", task_id=task_id, output=_summarize_process_output(stderr))
                if returncode == 0:
                    break
                if (
                    command_attempt == 0
                    and is_transient_derived_ocr_model_error(stderr)
                    and task_can_run()
                ):
                    logger.warning("Retrying after generated OCR model became visible", task_id=task_id)
                    for entry in Path(output_dir).iterdir():
                        if entry.is_dir():
                            shutil.rmtree(entry)
                        else:
                            entry.unlink()
                    time.sleep(1)
                    continue
                raise RuntimeError(
                    f"MinerU error (exit {returncode}): "
                    f"{_summarize_process_output(stderr, head=2400, tail=3600)}"
                )

            extract_mineru_zip(output_dir, Path(input_s3_key).stem)

            # MinerU's official HTML contract exposes the extracted page as
            # main.html. The 4.x local CLI returns the common Markdown/JSON
            # archive, so preserve a stable HTML entry for HTML callers too.
            if Path(input_s3_key).suffix.lower() in {".html", ".htm"}:
                shutil.copyfile(tmp_path, os.path.join(output_dir, "main.html"))

            update_task_status("processing", progress=80)
            self.update_state(state="PROGRESS", meta={"progress": 80, "message": "Uploading results"})

            # Upload all output files to S3
            uploaded_files = []
            page_map_uploaded = False
            for root, dirs, files in os.walk(output_dir):
                for fname in files:
                    fpath = os.path.join(root, fname)
                    rel = os.path.relpath(fpath, output_dir)
                    s3_key = f"{output_s3_prefix}/{rel}"
                    content_type = _guess_content_type(fname)

                    # Post-process .md files: convert HTML tables to Markdown tables
                    # MinerU outputs raw HTML tables in Markdown for all backends
                    if fname.endswith(".md"):
                        with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                            raw = f.read()
                        converted = convert_html_tables_to_markdown(raw)
                        if not page_map_uploaded:
                            page_map_path = build_page_map_file(output_dir, converted)
                            if page_map_path:
                                storage_service.upload_bytes(
                                    f"{output_s3_prefix}/_preview/page_map.json",
                                    Path(page_map_path).read_bytes(),
                                    "application/json",
                                )
                                uploaded_files.append(f"{output_s3_prefix}/_preview/page_map.json")
                                page_map_uploaded = True
                        for extra_path, extra_content_type in render_extra_format_files(converted, fpath, extra_formats):
                            rel = os.path.relpath(extra_path, output_dir)
                            extra_s3_key = f"{output_s3_prefix}/{rel}"
                            with open(extra_path, "rb") as extra_file:
                                storage_service.upload_bytes(extra_s3_key, extra_file.read(), extra_content_type)
                            uploaded_files.append(extra_s3_key)
                        storage_service.upload_bytes(s3_key, converted.encode("utf-8"), content_type)
                    else:
                        with open(fpath, "rb") as f:
                            storage_service.upload_bytes(s3_key, f.read(), content_type)
                    uploaded_files.append(s3_key)

            # The Office preview runs in a separate queue and may finish before
            # or after parsing. Rebuild the archive here so a completed parse
            # always includes the preview when it is already available.
            full_zip_key = ensure_full_result_zip(storage_service, output_s3_prefix, force=True)
            if full_zip_key:
                uploaded_files.append(full_zip_key)
                uploaded_files.extend(
                    upload_missing_images_from_zip(storage_service, full_zip_key, output_s3_prefix)
                )

        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        update_task_status("success", progress=100, output_prefix=output_s3_prefix)
        self.update_state(state="SUCCESS", meta={"progress": 100, "files": uploaded_files})
        return {"status": "success", "output_prefix": output_s3_prefix, "files": uploaded_files}

    except Exception as exc:
        logger.error("Parse task failed", task_id=task_id, error=str(exc))
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        with Session() as session:
            from app.models.models import ParseTask, TaskStatus
            task = session.get(ParseTask, task_id)
            if not task or task.run_attempt != run_attempt or is_terminal_status(task.status):
                return {"status": "cancelled", "output_prefix": output_s3_prefix, "files": []}
        update_task_status("failed", error=str(exc))
        raise exc


def _guess_content_type(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    types = {
        "md": "text/markdown",
        "json": "application/json",
        "html": "text/html",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
        "bmp": "image/bmp",
        "webp": "image/webp",
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "latex": "application/x-latex",
        "tex": "application/x-latex",
    }
    return types.get(ext, "application/octet-stream")


def upload_missing_images_from_zip(storage_service, zip_key: str, output_s3_prefix: str) -> list[str]:
    uploaded: list[str] = []
    try:
        zip_data = storage_service.download_bytes(zip_key)
    except Exception as e:
        logger.warning("Failed to download result zip for image sync", zip_key=zip_key, error=str(e))
        return uploaded

    try:
        with zipfile.ZipFile(io.BytesIO(zip_data)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = info.filename.lstrip("/")
                ext = rel.rsplit(".", 1)[-1].lower() if "." in rel else ""
                if ext not in IMAGE_EXTENSIONS:
                    continue
                s3_key = f"{output_s3_prefix.rstrip('/')}/{rel}"
                storage_service.upload_bytes(s3_key, zf.read(info), _guess_content_type(rel))
                uploaded.append(s3_key)
    except Exception as e:
        logger.warning("Failed to sync images from result zip", zip_key=zip_key, error=str(e))
    return uploaded


def _summarize_process_output(value: str, head: int = 3000, tail: int = 5000) -> str:
    """Keep both ends of long subprocess logs so traceback root causes survive."""
    text = value or ""
    limit = head + tail
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:head]}\n... <omitted {omitted} chars> ...\n{text[-tail:]}"


def _parse_bool_option(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _get_office_extension(s3_key: str) -> str | None:
    """Return the office extension if the file is an Office document, else None."""
    ext = s3_key.rsplit(".", 1)[-1].lower() if "." in s3_key else ""
    office_exts = {"doc", "docx", "ppt", "pptx", "xls", "xlsx"}
    return ext if ext in office_exts else None


def _office_pdf_filter(office_ext: str | None) -> str:
    filters = {
        "doc": "pdf:writer_pdf_Export",
        "pptx": "pdf:impress_pdf_Export",
        "ppt": "pdf:impress_pdf_Export",
        "docx": "pdf:writer_pdf_Export",
        "xls": "pdf:calc_pdf_Export",
        "xlsx": "pdf:calc_pdf_Export",
    }
    return filters.get((office_ext or "").lower(), "pdf")


def _convert_office_to_pdf(input_path: str, office_ext: str | None = None) -> str | None:
    """Convert an Office file to PDF using LibreOffice headless. Returns the PDF path or None."""
    import subprocess
    output_dir = tempfile.mkdtemp()
    user_profile_dir = tempfile.mkdtemp()
    home_dir = tempfile.mkdtemp()
    runtime_dir = tempfile.mkdtemp()
    pdf_path = None
    binaries = [b for b in ("libreoffice", "soffice") if shutil.which(b)]
    if not binaries:
        logger.warning("LibreOffice conversion unavailable: libreoffice/soffice not found")
        shutil.rmtree(output_dir, ignore_errors=True)
        shutil.rmtree(user_profile_dir, ignore_errors=True)
        shutil.rmtree(home_dir, ignore_errors=True)
        shutil.rmtree(runtime_dir, ignore_errors=True)
        return None

    try:
        os.chmod(runtime_dir, 0o700)
        env = os.environ.copy()
        env.update({
            "HOME": home_dir,
            "XDG_CACHE_HOME": os.path.join(home_dir, ".cache"),
            "XDG_CONFIG_HOME": os.path.join(home_dir, ".config"),
            "XDG_RUNTIME_DIR": runtime_dir,
            "SAL_USE_VCLPLUGIN": "svp",
            "JAVA_TOOL_OPTIONS": "-Djava.awt.headless=true",
        })
        convert_to = _office_pdf_filter(office_ext)
        last_stderr = ""
        for binary in binaries:
            result = subprocess.run(
                [
                    binary,
                    "--headless",
                    "--invisible",
                    "--nologo",
                    "--nofirststartwizard",
                    "--nodefault",
                    "--nolockcheck",
                    "--norestore",
                    f"-env:UserInstallation={Path(user_profile_dir).as_uri()}",
                    "--convert-to", convert_to,
                    "--outdir", output_dir,
                    input_path,
                ],
                capture_output=True,
                text=True,
                timeout=180,
                env=env,
            )
            last_stderr = result.stderr or result.stdout or ""
            if result.returncode == 0:
                break
        else:
            logger.info("LibreOffice preview conversion failed", stderr=_first_log_line(last_stderr))
            return None

        # Find the generated PDF
        for fname in os.listdir(output_dir):
            if fname.lower().endswith(".pdf"):
                pdf_path = os.path.join(output_dir, fname)
                return pdf_path
        logger.info("LibreOffice preview conversion produced no PDF", output_dir=output_dir)
        return None
    except Exception as e:
        logger.info("LibreOffice preview conversion exception", error=str(e))
        return None
    finally:
        shutil.rmtree(user_profile_dir, ignore_errors=True)
        shutil.rmtree(home_dir, ignore_errors=True)
        shutil.rmtree(runtime_dir, ignore_errors=True)
        if pdf_path is None:
            shutil.rmtree(output_dir, ignore_errors=True)


def _first_log_line(value: str, limit: int = 240) -> str:
    line = (value or "").strip().splitlines()
    return (line[0] if line else "")[:limit]


def _pdf_page_count(input_path: str) -> int | None:
    """Read a PDF page count without loading the document into Python memory."""
    import subprocess

    try:
        result = subprocess.run(
            ["pdfinfo", input_path],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.lower().startswith("pages:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                return None
    return None


@celery_app.task(
    bind=True,
    name="app.workers.parse_worker.prepare_office_preview",
    max_retries=0,
    soft_time_limit=300,
)
def prepare_office_preview(self, task_id: str, input_s3_key: str, output_s3_prefix: str) -> dict:
    """Convert Office input to a PDF on the independent preview queue."""
    from app.services.storage import storage_service

    office_ext = _get_office_extension(input_s3_key)
    if not office_ext:
        return {"status": "skipped", "output_prefix": output_s3_prefix}

    tmp_path = None
    pdf_path = None
    try:
        file_bytes = storage_service.download_bytes(input_s3_key)
        suffix = "." + input_s3_key.rsplit(".", 1)[-1].lower()
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(file_bytes)
            tmp_path = tmp.name

        pdf_path = _convert_office_to_pdf(tmp_path, office_ext)
        if not pdf_path or not os.path.exists(pdf_path):
            logger.info("Office PDF preview unavailable; parse result is unaffected", task_id=task_id)
            return {"status": "unavailable", "output_prefix": output_s3_prefix}

        preview_s3_key = f"{output_s3_prefix}/_preview/source_preview.pdf"
        with open(pdf_path, "rb") as pdf_file:
            storage_service.upload_bytes(preview_s3_key, pdf_file.read(), "application/pdf")

        # Parsing may already have completed and created full.zip. Rebuild it
        # after the preview upload; if parsing is still running, its own final
        # rebuild will include all parser outputs as well.
        ensure_full_result_zip(storage_service, output_s3_prefix, force=True)
        logger.info("Office→PDF preview generated in parallel", task_id=task_id)
        return {
            "status": "success",
            "output_prefix": output_s3_prefix,
            "preview_s3_key": preview_s3_key,
        }
    except Exception as exc:
        logger.info("Office PDF preview failed; parse result is unaffected", task_id=task_id, error=str(exc))
        return {"status": "failed", "output_prefix": output_s3_prefix, "error": str(exc)}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        if pdf_path and os.path.exists(pdf_path):
            pdf_dir = os.path.dirname(pdf_path)
            os.unlink(pdf_path)
            shutil.rmtree(pdf_dir, ignore_errors=True)


# ── CPU task entry point ───────────────────────────────────────────────────
@celery_app.task(
    bind=True,
    name="app.workers.parse_worker.parse_document_cpu",
    max_retries=0,
    soft_time_limit=3600,
)
def parse_document_cpu(self, task_id: str, input_s3_key: str, output_s3_prefix: str, config: dict):
    """Parse task dispatched to CPU worker queue."""
    config["device"] = "cpu"
    return _run_parse(self, task_id, input_s3_key, output_s3_prefix, config)


# ── GPU task entry point ───────────────────────────────────────────────────
@celery_app.task(
    bind=True,
    name="app.workers.parse_worker.parse_document_gpu",
    max_retries=0,
    soft_time_limit=3600,
)
def parse_document_gpu(self, task_id: str, input_s3_key: str, output_s3_prefix: str, config: dict):
    """Parse task dispatched to GPU worker queue."""
    config["device"] = config.get("device", "cuda")
    return _run_parse(self, task_id, input_s3_key, output_s3_prefix, config)


def dispatch_parse_task(task_id: str, input_s3_key: str, output_s3_prefix: str, config: dict) -> str:
    """Dispatch a parse task to the appropriate queue based on device / environment.

    Routing logic:
      - If config specifies device=cuda/mps → parse_gpu queue
      - If config specifies device=cpu       → parse_cpu queue
      - If FORCE_GPU_QUEUE=true (env var)     → parse_gpu queue (production mode)
      - Otherwise                            → parse_cpu queue (default / dev)
    """
    if _get_office_extension(input_s3_key):
        prepare_office_preview.apply_async(
            args=[task_id, input_s3_key, output_s3_prefix],
            queue="preview",
        )

    force_gpu = os.environ.get("FORCE_GPU_QUEUE", "").lower() in ("1", "true", "yes")
    device = config.get("device", settings.MINERU_DEVICE)

    if force_gpu or device in ("cuda", "mps"):
        result = parse_document_gpu.apply_async(
            args=[task_id, input_s3_key, output_s3_prefix, config],
            queue="parse_gpu",
        )
    else:
        result = parse_document_cpu.apply_async(
            args=[task_id, input_s3_key, output_s3_prefix, config],
            queue="parse_cpu",
        )

    return result.id
