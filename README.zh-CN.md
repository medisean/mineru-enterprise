# MinerU Enterprise

[English](README.md) | **简体中文**

基于 [MinerU](https://github.com/opendatalab/MinerU) 解析内核的自托管文档处理平台。项目将解析能力接入账号、任务队列、对象存储和管理界面，适合需要多人使用、留存结果并自行管理文件的场景。本项目由社区独立维护，不属于 MinerU 官方仓库。

![上传、解析和预览流程示意](docs/assets/workflow.gif)

> GIF 为根据当前界面绘制的流程示意，使用虚构文件；实际运行画面与任务耗时取决于部署环境。

## 当前能力

- **解析任务**：PDF、常见图片和 Office 文件上传，Celery + Redis 异步处理，支持批量创建、状态查询、取消、重试和结果下载。
- **解析内核**：CPU 与 GPU Worker 均固定依赖 MinerU **4.5.6**。后端接受 `flash`、`basic`、`standard`、`advanced`，并映射旧名称 `pipeline`、`hybrid`、`vlm`。
- **结果查看**：任务详情提供源文件与 Markdown 对照预览、复制和下载；后台还提供任务记录与统计。
- **身份与存储**：本地账号、OIDC、LDAP、企业微信、钉钉；预签名 URL 直传 S3 兼容存储。本地 Compose 使用兼容 MinIO 的 Silo。
- **部署**：Docker Compose 编排 Next.js、FastAPI、PostgreSQL、Redis、MinIO、Nginx 和 Worker；可选 NVIDIA GPU 服务。

## 与官方 MinerU 4.5.6 对比

这里的“官方”指 [opendatalab/MinerU 4.5.6 开源版](https://github.com/opendatalab/MinerU/tree/mineru-4.5.6-released)，不是 MinerU 云服务。官方 4.x 本身已有 WebUI、自托管 V1 API、批量解析和 Docker 部署；本项目侧重多人任务管理与对象存储集成。对比依据：[官方 4.5.6 README](https://github.com/opendatalab/MinerU/blob/mineru-4.5.6-released/README.md)、[4.5.6 发布说明](https://github.com/opendatalab/MinerU/releases/tag/mineru-4.5.6-released)。

MinerU 4.5.6 将 Middle JSON 升至 2.1，视觉块的顶层坐标现在可包含关联的题注和脚注。本项目通过同版本的 `mineru-kit parse` 客户端进行远程解析，并保留官方结果文件。

| 能力 | 官方 MinerU 4.5.6 | 本项目 |
|---|---|---|
| 解析内核 | 官方 4.5.6 | Worker 使用同版本的 `mineru-kit parse` |
| 输入 | PDF、图片、Office、OpenDocument、RTF、EPUB、OFD、HTML/MHTML、CSV/TSV 等 | Web 上传：PDF、图片、DOCX、PPTX、XLSX；后端还接受旧 Office 格式和 HTML。MHTML、EPUB、OFD、CSV/TSV 等尚未接入上传入口 |
| 解析档位 | `flash` / `basic` / `standard` / `advanced` | 后端接受四档；当前 Web 界面提供 Pipeline（映射 `basic`）和 VLM（映射 `advanced`）。Office/HTML 在 Worker 中使用 `flash` |
| 输出 | 统一文档模型，按接口导出 Markdown、HTML、LaTeX、DOCX、EPUB、PDF、结构化内容等 | 任务保存 MinerU 解析结果并提供 Markdown/JSON；可从 Markdown 生成简易 HTML、DOCX、LaTeX，保真度不等同于官方对应渲染器 |
| WebUI | 官方 Gradio WebUI | Next.js 上传、任务列表、源文件与结果对照预览、管理页面 |
| API | 官方 `/v1/*` 解析服务、SDK、Router | `/v1/*` 由同版本官方 API 原样执行；另有自有 `/api/v1/*` 和历史兼容入口 |
| 本地文档库 | 搜索、缓存、页/块定位与继续阅读 | 尚未接入官方 doclib；以任务和结果文件为中心 |
| 多人协作 | 官方开源 CLI、服务和 WebUI | 账号、角色、管理后台、API Token、可选 SSO 与组织数据模型 |
| 任务与存储 | 官方无状态批处理、V1 作业与本地文档库 | Celery 队列、任务历史、WebSocket 进度、S3 兼容对象存储 |
| 部署 | 官方提供本地运行与 Docker 方案 | Compose 部署完整应用栈，可选 CPU/GPU Worker |

**参数边界**：当前 Worker 会将档位、OCR 模式、PDF 页码范围和图像分析选项传给 MinerU 4.5 CLI。前端和 API 仍接收语言、公式、表格开关，但这些字段目前没有映射到 4.5 CLI 的独立参数；请勿将它们视为已生效的解析控制项。

## 快速开始

### 1. 克隆并配置

```bash
git clone https://github.com/medisean/mineru-enterprise.git
cd mineru-enterprise
cp .env.example .env
```

编辑 `.env`，至少更换 `SECRET_KEY`、PostgreSQL 和 MinIO 的默认口令，并按部署环境配置对外地址。模型文件不打入镜像；设置 `MINERU_MODELS_HOST_PATH` 指向主机上的持久目录，例如：

```env
MINERU_MODELS_HOST_PATH=/data/mineru-models
```

该目录会挂载为容器内的 `/opt/mineru-models`。在外接硬盘部署时，可填入外接盘上的**绝对路径**。模型下载和校验均在这个挂载目录进行。

### 2. 构建并启动

```bash
docker compose --profile minio --profile proxy up -d --build
```

访问 `http://localhost`。前端直连端口为 `3000`，API 直连端口为 `8000`，MinIO 控制台为 `9001`。本地开发如需 FastAPI 文档，可在 `.env` 中设 `DEBUG=true` 后重启 API，再访问 `http://localhost/api/docs`。

若直接访问 `http://localhost:3000`，需在 `.env` 中设置 `NEXT_PUBLIC_API_URL=http://localhost:8000`，再运行 `docker compose up -d --no-build web` 应用配置。API 地址留空适用于通过反向代理访问的同源部署。

也可使用 `bash scripts/start.sh dev`；GPU 服务器使用 `bash scripts/start.sh gpu`，需 NVIDIA 驱动和 [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html)。

### 3. 准备本地模型

Worker 默认从挂载目录读取模型（`MINERU_MODEL_SOURCE=local`）。首次解析前，下载适合所选档位的模型：

```bash
# CPU Basic：ONNX 小模型
docker compose --profile minio --profile proxy run --rm worker \
  mineru-kit models download --tier basic --small-backend onnx --source modelscope

# 本地 llama.cpp VLM：供 Standard / Advanced 使用
docker compose --profile minio --profile proxy run --rm worker \
  mineru-kit models download --tier standard --small-backend onnx --vlm-engine llama-cpp --source modelscope
```

模型来源也可按官方 [模型配置文档](https://github.com/opendatalab/MinerU/blob/mineru-4.5.6-released/docs/en/usage/model_source.md) 选择 Hugging Face。GPU 部署使用 Torch 和 vLLM，启动 GPU 服务前需将对应模型下载到可写的模型挂载目录：`mineru-kit models download --tier standard --small-backend torch --vlm-engine vllm --source modelscope`。以上 VLM 示例针对本地 llama.cpp。

升级已有部署时，应一起重建 Worker 镜像和持久 MinerU API 服务。远程解析要求 MinerU 客户端和服务端使用相同版本。4.5.6 的 Middle JSON 2.1 改变了视觉块顶层 `bbox` 的含义；只裁切主体时应读取 `block.body.bbox`。GPU API 服务现在以 `advanced` 档位上限启动，以保留 VLM 请求能力。如需自定义模型设置，在 `MINERU_MODELS_HOST_PATH` 目录放置 `config.yaml`，容器内路径为 `/opt/mineru-models/config.yaml`。接收任务前可用 `mineru-kit models verify --tier standard` 校验模型。

### 4. 使用

在网页注册或登录，上传文件并选择解析引擎；任务完成后进入详情页查看原文、Markdown 和下载结果。Web 界面单次最多选择 100 个文件，单文件上传上限默认 50 MB；实际解析还受页数、模型、硬件和服务配置限制。

## 架构

```text
浏览器 ──> Next.js / Nginx ──> FastAPI ──> PostgreSQL
   │                           │
   └── 预签名 URL 直传 ────────> S3 / MinIO
                               │
                               └── Redis / Celery ──> MinerU Worker
                                                      └── 挂载的本地模型目录
```

API 创建任务后，Worker 从对象存储读取源文件，调用 MinerU 4.5.6 CLI，并将结果写回对象存储。WebSocket 提供任务进度；任务详情页读取预览内容与结果下载地址。

## API 入口

| 路径 | 用途 |
|---|---|
| `POST /api/v1/auth/login` | 本地登录 |
| `POST /api/v1/tasks/upload-url` | 申请预签名上传 URL |
| `POST /api/v1/tasks/`、`GET /api/v1/tasks/` | 创建与查询任务 |
| `GET /api/v1/tasks/{id}/preview` | 读取解析预览 |
| `GET /api/v1/tasks/{id}/results` | 获取结果文件 |
| `POST /api/v1/tasks/batch/upload-urls`、`POST /api/v1/tasks/batch/tasks` | 批量上传准备与任务创建 |
| `POST /file_parse`、`POST /tasks` | 项目保留的旧式兼容入口 |

官方新版接口、全部参数、上传下载流程、认证和测试命令见 [MinerU V1 API](docs/mineru-v1-api.md)。交互文档位于 `/v1/docs`，原版 OpenAPI 位于 `/v1/openapi.json`。这些任务由独立官方服务执行，不进入 Enterprise 任务列表。

旧兼容入口服务于已有调用方，接口形状与新版 V1 API 不同；显式语言及关闭公式/表格等已移除参数现在会报错。完整配置项见 [`.env.example`](.env.example)，镜像构建脚本见 [`scripts/build-images.sh`](scripts/build-images.sh)。

## 开发者导航

- `frontend/src/app/`：Next.js 页面与路由；`frontend/src/components/`：上传、任务列表和预览组件。
- `backend/app/api/v1/endpoints/`：认证、任务、管理及兼容 API；`backend/app/services/mineru_compat.py`：MinerU 4.x 命令构造与结果文件适配。
- `backend/app/workers/parse_worker.py`：异步解析任务；`backend/app/services/storage.py`：S3 兼容存储。
- `docker-compose.yml`：服务编排；`scripts/build-images.sh`：按服务构建镜像。

修改解析行为时，先核对 `mineru_compat.py` 的参数映射和 Worker 的结果处理。修改上传格式时，同时核对前端接受类型、后端扩展名校验和 MinerU 支持的输入类型。

## 运行记录

本地 ARM64 CPU 环境已验证 MinerU 4.5.6：ONNX 与 GGUF 模型校验通过；Basic PDF 任务遇到首次使用 OCR 缓存可见性问题后自动重试并完成；Advanced PDF 任务完成，返回 Middle JSON 2.1。后端测试 13/13 通过。GPU 运行时解析仍需在 NVIDIA 主机上验证。

前端浏览器回归已通过：注册与自动登录、退出后重新登录、Pipeline 与 VLM 的 PDF 上传解析、任务状态更新、PDF 原文与 Markdown 预览、收藏列表及结果 ZIP 下载。下载文件完整性及 Markdown 内容已核对；本地 CPU 的 VLM 单页示例耗时约 47 秒。
