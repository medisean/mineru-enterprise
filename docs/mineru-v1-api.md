# MinerU 4.5.6 官方 V1 API

本项目的 `/v1/*` 由固定版本 `mineru==4.5.6` 的官方 `mineru-kit api-server` 实际执行。Enterprise API 只流式转发请求和响应，不重写参数、状态或导出格式。版本依据：[官方发布说明](https://github.com/opendatalab/MinerU/releases/tag/mineru-4.5.6-released)、[官方请求模型](https://github.com/opendatalab/MinerU/blob/mineru-4.5.6-released/mineru/tasks/contracts.py)、[官方 HTTP 路由](https://github.com/opendatalab/MinerU/blob/mineru-4.5.6-released/mineru/tasks/http.py)。

交互文档：`http://localhost:8000/v1/docs`；完整原版 OpenAPI：`http://localhost:8000/v1/openapi.json`。经 Nginx 部署时可用站点域名替换 `http://localhost:8000`。Enterprise 自有接口仍在 `/api/v1/*`。

## 路由

| 方法 | 路径 | 行为 |
|---|---|---|
| GET | `/v1/health` | 版本、就绪状态、来源与格式能力 |
| GET | `/v1/models` | 虚拟模型列表，当前为 `mineru-4.5.6` |
| GET | `/v1/models/{model}` | 单模型信息；未知模型返回 404 |
| GET | `/v1/tiers` | 当前服务实际开放的档位 |
| GET | `/v1/usage` | 用量及限额 |
| POST | `/v1/tasks` | JSON 创建任务，返回 202 和逐文件上传链接 |
| GET | `/v1/tasks/{task_id}` | 查询任务、逐文件状态及结果链接 |
| PUT | `/v1/tasks/{task_id}/uploads/{file_id}` | 按上传描述发送原始字节 |
| POST | `/v1/tasks/{task_id}/cancel` | 取消任务并返回逐文件取消回执 |
| GET | `/v1/files/{file_id}` | 文件信息，包括字节数及过期时间 |
| GET | `/v1/files/{file_id}/content` | 流式下载产物，支持 Range 分段请求 |

## 创建请求的全部参数

`POST /v1/tasks` 只接受 `Content-Type: application/json`，不接受 multipart 表单、URL 查询参数或未定义字段。参数校验错误沿用官方 `{ "error": { "code": "...", "message": "...", "param": "..." } }` 结构；`param` 在适用时返回。

| 参数 | 默认值 / 要求 | 实际行为 |
|---|---|---|
| `files` | 必填，1–100 项数组 | 每个文件独立准备和执行 |
| `tier` | 省略或 null | PDF/图片按服务能力依次选择 standard、basic、flash、advanced；显式值只允许 flash/basic/standard/advanced。原生文档固定使用 flash，与合法的请求档位无关 |
| `ocr_mode` | `auto` | `auto` 自动检测；`txt` 优先使用文本层；`ocr` 使用 OCR 模式。txt 仍可执行官方的局部 OCR 回退，不等于彻底禁用 OCR |
| `page_range` | `""`，全部页 | 从 1 开始，例如 `1-5,8`、`r3-r1`、`all`；非法范围报错 |
| `output_formats` | `["default"]` | 非空数组，可选 default/docx/html/latex；重复项去重 |

每个 `files` 元素的全部参数：

| 参数 | 默认值 / 要求 | 实际行为 |
|---|---|---|
| `file_name` | 必填，1–1024 字符 | 文件逻辑名称，允许中文和空格，不允许路径、冒号或控制字符；由扩展名选择文件解析器 |
| `bytes` | 上传文件必填；URL 来源可省略 | 正整数，严格校验上传/下载大小；字符串数字不接受 |
| `url` | 可省略 | 提供时由服务端下载文件，不返回客户端上传入口。默认只允许 HTTPS，HTTP 需管理员显式开启 |
| `sha256sum` | 可省略 | 64 位小写十六进制 SHA-256，校验源文件；已有匹配缓存时可省去重复上传 |
| `page_range` | 继承任务级值 | 非 null 时覆盖该文件的页码选择 |

任务 ID、文件 ID 由服务端生成。客户端应原样使用返回的 `upload.url`、`upload.headers` 与 `result_url`，不要自行拼装上传/下载路径。上传链接有效期为一小时。`X-MinerU-Task-Lease-Seconds` 可在创建、查询和上传时请求 0–3600 秒的有界结果租约。

## 完整调用示例

以下 Python 示例使用 `httpx`，全程调用本项目对外端口：

```python
import hashlib
import time
from pathlib import Path
import httpx

data = Path("report.pdf").read_bytes()
with httpx.Client(base_url="http://localhost:8000", timeout=120) as client:
    # 若配置了 MINERU_V1_API_KEY，给 client 添加 Authorization: Bearer <key>。
    response = client.post("/v1/tasks", json={
        "files": [{
            "file_name": "report.pdf",
            "bytes": len(data),
            "sha256sum": hashlib.sha256(data).hexdigest(),
        }],
        "tier": "basic",
        "ocr_mode": "auto",
        "page_range": "1-3",
        "output_formats": ["default", "docx"],
    })
    response.raise_for_status()
    task = response.json()
    for item in task["files"]:
        if upload := item.get("upload"):
            response = client.put(upload["url"], headers=upload["headers"], content=data)
            response.raise_for_status()
    while True:
        response = client.get(f"/v1/tasks/{task['task_id']}")
        response.raise_for_status()
        detail = response.json()
        if detail["status"] in {"completed", "partial", "failed", "canceled"}:
            break
        time.sleep(1)
    for item in detail["files"]:
        if item["status"] == "completed":
            response = client.get(item["result_url"])
            response.raise_for_status()
            Path(item["file_id"] + ".zip").write_bytes(response.content)
        else:
            print(item.get("error", item["status"]))
```

`default` 返回官方 ZIP（Markdown、Middle JSON、Structured Content、图片等）；单独的 `docx`/`html` 返回对应文件，`latex` 返回 ZIP；多个格式组合返回 ZIP。Middle JSON 当前为 2.1。任务详情只返回元数据和下载链接，不内嵌结果文件。

## 部署与认证

默认 Compose 启动 `mineru-api` CPU 服务，使用已下载的 ONNX 和 GGUF 权重；先按 README 下载并校验模型，再启动服务。该服务无主机端口，只通过 Enterprise 的 `/v1/*` 访问。模型目录需可写，首次使用会生成 OCR 派生缓存。

GPU 生产覆盖文件将网关指向 `mineru-api-gpu`，使用 Torch/vLLM 模型。仅启用基础文件的 `--profile gpu` 时，需在 `.env` 显式设置 `MINERU_V1_URL=http://mineru-api-gpu:8000`。本地 GPU 队列测试覆盖文件则指向 `mineru-api-local`。

| 环境变量 | 默认值 | 作用 |
|---|---|---|
| `MINERU_V1_URL` | `http://mineru-api:8000` | 网关转发目标，不要指回 Enterprise 本身 |
| `MINERU_V1_TIER` | `advanced` | 服务能力上限，包含较低档位 |
| `MINERU_V1_CONCURRENCY` | `1` | 官方服务并发执行数 |
| `MINERU_PARSE_TIMEOUT_SECONDS` | `1200` | 每文件实际执行超时 |
| `MINERU_API_RETENTION_SECONDS` | `86400` | 终态保留时间；0 关闭定时清理 |
| `MINERU_V1_URL_TIMEOUT` | `60` | URL 下载超时 |
| `MINERU_V1_ALLOW_HTTP_SOURCE` | `false` | 允许明文 HTTP 来源，仅在需要时设置 |
| `MINERU_V1_DISABLE_IMAGE_ANALYSIS` | `false` | 服务级图片分析开关，不是任务请求参数 |
| `MINERU_V1_API_KEY` | 空 | 官方服务固定 Bearer Key；空值采用官方匿名访问行为 |
| `MINERU_ENABLE_VLM_PRELOAD` | `false` | 启动时预加载模型 |

`/v1/*` 使用官方固定 Key 认证，不使用 Enterprise 登录 JWT。网关原样转发 Authorization，不自动注入密钥。health、models、tiers 及官方文档遵循官方公开访问规则。若 Worker 也调用受保护的该服务，需同步配置 `MINERU_API_KEY`。

官方任务在原版内存任务存储中运行，模型可跨任务驻留；上传和产物使用独立 Docker 卷，受官方保留策略管理。服务重启后不能恢复原版内存中的任务记录。它们不进入 Enterprise 的 Celery/S3 任务列表。需要账号隔离、任务历史和 Web UI 的业务继续使用 `/api/v1/tasks/`。

## 旧接口迁移

`/tasks`、`/file_parse`、`/api/v4/*`、`/api/v1/agent/*` 是历史兼容入口，不是新版 `/v1/*` 协议。新增集成请使用新版。

- 新版没有 `language`/`lang_list`、`formula_enable`、`table_enable` 等请求参数；未知字段直接报错。语言及公式、表格能力由官方自动处理。
- 旧入口显式传入非空语言或关闭公式/表格时返回 422，不再静默忽略。省略这些项使用官方自动行为；旧布尔项保留 true 默认值作为迁移兼容值。
- 自有 `parse_options` 仅允许当前实际支持的选项：tier、ocr-mode/ocr_mode、pages/page-range、remote-url/remote_url、api-key/api_key、disable-image-analysis/disable_image_analysis，以及既有 URL 和图片分析别名。不支持的旧选项如 lang/formula/table/device/backend/formats 会校验失败。
- `/tasks` 为异步回执，不接受同步 ZIP/原文响应开关；请用 `/file_parse` 或新版任务下载流程。
- `return_model_output=true` 不再返回空值，而是明确报错；请迁移到 Middle JSON。
- Web UI 已提供四个官方档位，并移除无效的语言、公式和表格控制项。

## 重跑测试

```bash
python -m venv /tmp/mineru-api-tests
/tmp/mineru-api-tests/bin/pip install -r backend/requirements-test.txt
# 单元回归
/tmp/mineru-api-tests/bin/python -m pytest -q backend/tests --ignore=backend/tests/test_native_v1_integration.py
# 真实 HTTP 和模型推理；需要全部档位的模型、可访问 example.com 的 HTTPS 来源测试
MINERU_TEST_BASE_URL=http://localhost:8000 \
  /tmp/mineru-api-tests/bin/python -m pytest -q backend/tests/test_native_v1_integration.py
```

受保护服务可额外设置 `MINERU_TEST_API_KEY`。集成测试检查逐参数非法值、页码选择的真实内容、文件级覆盖、缓存、大小/摘要校验、各档位、OCR 实际模式元数据、所有导出产物、中文名称、HTTPS 来源、Range 下载、取消和用量变化。

URL 来源会拒绝解析到私网、保留或测试网段的域名。本地代理若采用 Fake-IP DNS，需为来源域名提供真实公网 DNS 结果，不能关闭官方地址校验。本次测试对 example.com 使用经公共 DNS 核实的公网解析地址。

本次 ARM64 CPU 验证：23 项单元测试、44 项真实 HTTP/模型集成测试全部通过；Nginx 入口的发现、组合导出、取消流程通过。官方 `mineru-kit parse --remote-url` 客户端实际解析通过；固定 Key 的公开探测、缺失/错误/有效 Key 行为已验证。前端 Standard + 文本层优先 + 指定页码的上传、解析与预览流程通过。GPU 实际推理仍需在 NVIDIA 主机验证。
