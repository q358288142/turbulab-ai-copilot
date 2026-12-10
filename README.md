# TurbuLAB AI Copilot · 极简暗黑多模态客服副驾驶

> **0 封号风险 · 语音/拖图/一键粘贴秒回 · 硬红线安全拦截 · 1G 内存 VPS 24 小时自托管**

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-1e222a?style=flat-square&logo=python&logoColor=b4ff39)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-1e222a?style=flat-square&logo=fastapi&logoColor=b4ff39)](https://fastapi.tiangolo.com/)
[![Gemini Multimodal](https://img.shields.io/badge/Multimodal-Text%20%7C%20Voice%20%7C%20Image-1e222a?style=flat-square&color=15181e&labelColor=0f1115)](https://ai.google.dev/)
[![License: MIT](https://img.shields.io/badge/License-MIT-b4ff39?style=flat-square&labelColor=0f1115)](LICENSE)

一套面向独立工作室、设计师团队与电商主理人的 **极简克制暗黑风 AI 客服副驾驶与聊天记录归档系统**。

核心设计哲学：**拒绝高封号风险的外挂模拟点击**，采用最安全高效的 **「AI 多模态极速拟稿 + 人工一键粘贴发送」** 闭环——手机或电脑随时把客户的问题、语音转述或聊天截图丢进去，2 秒按你的真实口吻生成 1～3 句纯文本回复，一键复制贴回企业微信、小红书私信或千帆店铺窗口发送。

---

## 界面预览

### 1. 手机 / 桌面极速问答副驾驶（`/quick`）
极简双框结构（一输入 + 一复制输出），支持 **一键粘贴并生成、原生语音输入、拖拽或 `Ctrl+V` 贴聊天截图**，荧光绿 `#B4FF39` 仅作状态点与「复制回复」焦点点缀。

<p align="center">
  <img src="docs/screenshots/quick-copilot.png" alt="TurbuLAB Quick Copilot" width="460" />
</p>

### 2. 极简控制台 · 全量聊天记录检索与 API 总开关（`/admin`）
砍掉一切花哨冗余页面，只保留 **全渠道聊天记录搜索 / 导出 Markdown** 与顶部一键 **API 状态开关**（关闭后立刻停调大模型，零消耗）。

<p align="center">
  <img src="docs/screenshots/admin-archive.png" alt="TurbuLAB Admin Archive Console" width="900" />
</p>

### 3. 管理员身份鉴权（`/login`）
支持 HMAC-SHA256 签名 `HttpOnly` 7 天免重登 Cookie（含登录频率限制），公网部署下外人无法访问你的副驾驶与历史记录。

<p align="center">
  <img src="docs/screenshots/login.png" alt="TurbuLAB Login" width="600" />
</p>

---

## 核心亮点

- **原生多模态理解（文字 + 语音 + 截图）**
  - **语音输入**：浏览器原生 `MediaRecorder`（自动兼容 iOS Safari `audio/mp4` 与 Chrome/Android `audio/webm`）直接将音频送入 Gemini 原生多模态接口转写，再结合你的知识库与实录经验生成回复。
  - **图片拖拽 & 粘贴**：支持把微信/小红书/电脑报错截图直接 **拖拽进入** 或 `Ctrl+V` 贴入输入框，自动读图排查。
  - **一键粘贴并生成 / 一键复制**：针对手机单手操作优化，纯文本输出无 Markdown 符号，直接粘进任何聊天软件。
- **中文 BM25 本地知识库 + 知识纯净维护**
  - 将你的产品手册、报价口径、硬件要求、排障指南 `.md` 放入 `data/knowledge/`，实录标准问答放入 `data/experience.json`，自动建立中文 Unigram/Bigram BM25 索引。
  - **刻意移除软件内“教给 AI 自学”按钮**：防止临时误操作导致回复越学越偏，知识通过版本化的 Markdown / JSON / Skill 定期策展更新，口径始终干净稳定。
- **代码级硬安全红线 + 无关话题拒答**
  - 凡涉及 **授权码、激活码、卡密、序列号、换绑、解绑** 等高风险关键词，在调用大模型前由代码**强制硬拦截**，绝不编造或越权发放。
  - 严格限定业务范围，与产品无关的闲聊/写代码/算命等自动拒答。
- **极低资源占用 + 滚动覆盖存储**
  - 完整服务内存占用仅约 **150～200 MB**，1 核/2 核 1G 轻量云服务器即可 24 小时流畅运行。
  - 内置 `MAX_CHAT_MESSAGES` 滚动保留机制（如设为 `100`，永远只保留最新 100 条消息并自动清理空会话与覆盖快照，小硬盘永不涨满）；本地运行也可设为 `0` 并通过 `CHAT_STORAGE_DIR` 存到独立数据盘。
- **可选官方企业微信集成**
  - 完整内置官方 **企业微信智能机器人 WebSocket 长连接**（含 AES-256-CBC 图片解密）与 **官方微信客服回调协议**（SHA-1 验签 + AES-256-CBC 加解密），按需在 `.env` 填入凭证即可启用。

---

## 系统架构

```mermaid
flowchart LR
    U["手机 / 电脑浏览器<br/>/quick 语音·拖图·粘贴"] --> C["Caddy 自动 HTTPS<br/>(或本地 127.0.0.1)"]
    W["企业微信官方通道<br/>(可选 WS / 微信客服)"] --> A
    C --> A["FastAPI 后端<br/>鉴权 · 红线硬拦截 · API开关"]
    A --> K["本地知识引擎<br/>persona.md + BM25 检索"]
    A --> D["SQLite WAL + Markdown 归档<br/>支持最新 N 条滚动覆盖"]
    A --> L["Gemini 原生多模态 API<br/>(或任意 OpenAI 兼容接口)"]
```

---

## 快速开始

### 方式一：本地运行（Windows / macOS / Linux）

1. **克隆项目并准备配置**
   ```bash
   git clone https://github.com/q358288142/turbulab-ai-copilot.git
   cd turbulab-ai-copilot
   cp .env.example .env
   ```
2. **编辑 `.env`**，填入你的模型 `LLM_API_KEY`、`LLM_MODEL` 以及自定义 `ADMIN_USERNAME` / `ADMIN_PASSWORD` / `ADMIN_SESSION_SECRET`。
3. **定制你的业务知识库**：
   - 修改 `data/persona.md`（你的人设、语气与红线）
   - 将你的产品手册、报价、排障文档 `.md` 放入 `data/knowledge/`
   - 按示例格式维护 `data/experience.json`（标准问答样本）
4. **安装依赖并启动**（推荐使用 [uv](https://docs.astral.sh/uv/)）：
   ```bash
   uv venv --python 3.12
   uv pip install -r requirements.txt
   .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```
   - 极速问答页：`http://127.0.0.1:8000/quick`
   - 聊天记录与 API 开关后台：`http://127.0.0.1:8000/admin`
   - 极简访客对话页：`http://127.0.0.1:8000/chat`

> Windows / macOS 用户也可以参考 `scripts/` 目录下的一键启动与关闭脚本。

---

### 方式二：Docker 部署

```bash
cp .env.example .env
# 编辑 .env 填入你自己的 API Key 与管理员密码

docker build -t turbulab-ai-copilot .
docker run -d --name turbulab-copilot \
  --restart unless-stopped \
  -p 8000:8000 \
  --env-file .env \
  -v $(pwd)/data:/app/data \
  turbulab-ai-copilot
```

---

### 方式三：24 小时轻量云服务器 + 免费自动 HTTPS（推荐）

手机浏览器直接调用麦克风录音需要 **HTTPS**。推荐部署在 **新加坡 / 日本 / 欧美等支持目标大模型 API 的 Ubuntu 22.04 轻量服务器**（2 核 1G 即可流畅运行，放行 TCP `80` 和 `443` 端口）：

```bash
# 1. 将项目放到 /opt/turbulab 并配置好 /opt/turbulab/.env（建议设 MAX_CHAT_MESSAGES=100）
# 2. 一键安装 uv + systemd 开机自启 + Caddy 自动签发 Let's Encrypt HTTPS 证书
#    （如果没有自有域名，可直接用 <服务器IP短横线>.sslip.io 免费获得永久 HTTPS）
DOMAIN="your-domain.com" bash /opt/turbulab/deploy/deploy_ubuntu_caddy.sh
```

完成后即可通过永久固定链接随时访问：
- 手机极速问答：`https://your-domain.com/quick`
- 管理后台与开关：`https://your-domain.com/admin`

---

## 目录结构

```text
turbulab-ai-copilot/
├── app/
│   ├── main.py              # FastAPI 主入口、Cookie 鉴权、/quick 与 /admin API
│   ├── llm_agent.py         # 原生 Gemini 多模态（文本/图片/语音转写）与 OpenAI 兼容层
│   ├── knowledge.py         # 中文 Unigram/Bigram BM25 知识与经验检索
│   ├── db.py                # SQLite WAL 持久化、滚动条数覆盖与 Markdown 导出
│   ├── aibot.py             # 可选：企业微信智能机器人 WebSocket 长连接
│   ├── wecom_client.py      # 可选：企业微信「微信客服」官方 API 客户端
│   ├── crypto.py            # 官方企微 AES-256-CBC + SHA-1 回调加解密
│   ├── config.py            # Pydantic 配置项
│   └── templates/
│       ├── quick.html       # 极简暗黑快速问答副驾驶（语音 + 拖图 + 一键粘贴复制）
│       ├── admin.html       # 极简聊天记录查询与 API 总开关控制台
│       ├── login.html       # 管理员登录页
│       └── chat.html        # 可选：极简对外访客对话页
├── data/                    # 示例人设、知识库与经验样本（可自由替换为你的业务内容）
├── deploy/                  # Ubuntu 22.04 + systemd + Caddy 自动 HTTPS 一键脚本
├── scripts/                 # Windows / macOS 本地便携启停脚本模板
├── tests/                   # 核心功能、鉴权、红线与滚动存储单元测试
├── Dockerfile
├── .env.example
└── requirements.txt
```

---

## 运行测试

```bash
pytest -v
```

---

## 安全与免责声明

- **请勿将 `.env` 或包含真实客户隐私的数据库提交到公开仓库**（`.gitignore` 已默认屏蔽）。
- 本项目严禁用于任何平台外挂、自动化群发或绕过平台风控的行为；所有企业微信接口均严格基于官方文档实现，小红书/店铺场景默认采用人工粘贴副驾驶模式，零封号风险。

## License

[MIT License](LICENSE) © 2026 TurbuLAB
