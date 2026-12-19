# Video Downloader Web

轻量级、移动端优先的多平台视频解析与下载 Web 应用（FastAPI + 原生单页 HTML/JS）。

A lightweight, mobile-first self-hosted web application for parsing and downloading public videos across multiple platforms, built with FastAPI, `yt-dlp`, and a zero-dependency responsive frontend.

## 特性 / Features

- **多平台支持**：支持 TikTok、YouTube、X (Twitter)、Instagram（基于 `yt-dlp` 后台封装 MP4），并预留微信视频号、抖音的可配置上游解析接口（流式代理转发、不落盘）。
- **移动端与桌面端保存体验优化**：
  - iOS Safari / 手机浏览器：支持 Web Share API (`navigator.share`) 直接调起系统「存储视频」存入相册，并附长按保存兜底引导。
  - 微信内置浏览器：自动识别并展示长按保存 / 跳转系统浏览器指引。
  - 桌面端 Chrome / Edge：支持 File System Access API (`showSaveFilePicker`) 自选目录保存，带实时下载进度条。
- **安全与资源防护**：
  - 白名单域名校验，拒绝任意 URL 代理（防 SSRF）。
  - 短期随机令牌（默认 30 分钟），本地临时文件定时自动清理。
  - 内置按 IP 滑动窗口限流（分钟级 + 小时级）、单文件体积与时长上限、并发信号量控制。
  - 完整支持 HTTP `Range` 断点续传与视频预览播放。

## 目录结构 / Project Structure

```text
.
├── app.py                        # FastAPI 后端（解析、进度轮询、流式代理、Range 文件服务、定时清理）
├── static/
│   └── index.html                # 零依赖响应式前端（支持深色模式、移动端相册保存、桌面目录选择）
├── deploy/
│   ├── nginx.conf.example        # Nginx 子路径反向代理与限流配置模板
│   └── systemd.service.example   # systemd 守护进程配置模板
├── tests/
│   └── test_app.py               # 单元测试
├── .env.example                  # 环境变量配置模板
├── requirements.txt              # Python 依赖
└── LICENSE                       # MIT License
```

## 快速开始 / Quick Start

### 1. 环境准备

- Python 3.10+
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)（用于 TikTok / YouTube / X / Instagram）
- `ffmpeg`（用于 `yt-dlp` 合并音视频并封装为 MP4）

### 2. 安装并运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# 按需编辑 .env（例如配置代理、yt-dlp 路径或自定义上游解析接口）

uvicorn app:app --host 127.0.0.1 --port 8210
```

启动后在浏览器访问 `http://127.0.0.1:8210/` 即可使用。

## 环境变量说明 / Configuration

所有敏感参数均通过环境变量或 `.env` 注入，代码库不包含任何密钥、Cookie、代理地址或生产域名：

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `DOWNLOAD_API_PREFIX` | `/api` | 返回给前端的接口前缀；挂载在 Nginx `/download/` 子路径时设为 `/download/api` |
| `DOWNLOAD_YTDLP_BIN` | `yt-dlp` | `yt-dlp` 可执行文件路径（如存在 `./bin/yt-dlp` 会自动优先使用） |
| `DOWNLOAD_YTDLP_PROXY` | *(空)* | 可选 HTTP/SOCKS 代理地址（例如 `http://127.0.0.1:7890`） |
| `DOWNLOAD_YTDLP_COOKIES` | *(空)* | 可选 Netscape 格式 Cookies 文件路径（请严格私有保管，切勿提交到仓库） |
| `DOWNLOAD_PARSE_ENDPOINT` | *(空)* | 可选国内平台（视频号/抖音）上游解析 API 地址 |
| `DOWNLOAD_PARSE_ORIGIN` | *(空)* | 可选上游请求 `Origin` 头 |
| `DOWNLOAD_PARSE_REFERER` | *(空)* | 可选上游请求 `Referer` 头 |
| `DOWNLOAD_MEDIA_DIR` | `./media` | 临时视频缓存目录（按 `DOWNLOAD_TOKEN_TTL` 自动清理） |
| `DOWNLOAD_TOKEN_TTL` | `1800` | 临时令牌与缓存文件有效期（秒） |
| `DOWNLOAD_MAX_DURATION` | `900` | 单视频允许的最大时长（秒） |
| `DOWNLOAD_PARSE_PER_MIN` | `6` | 单 IP 每分钟解析限流次数 |
| `DOWNLOAD_PARSE_PER_HOUR` | `30` | 单 IP 每小时解析限流次数 |
| `DOWNLOAD_YTDLP_CONCURRENCY` | `3` | `yt-dlp` 最大并发下载数 |

## 生产部署 / Production Deployment

参考 `deploy/systemd.service.example` 与 `deploy/nginx.conf.example`：

1. 将项目部署至服务器目录（如 `/opt/video-downloader-web`），在本地创建 `.env`（权限设为 `600`）。
2. 配置并启动 systemd 服务。
3. 在 Nginx 中引入反向代理配置（对 `/api/parse` 启用 `limit_req`，对 `/api/media/` 关闭 `proxy_buffering` 以支持流式播放与 Range 请求）。

## 测试 / Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## 免责声明 / Disclaimer

本项目仅供个人学习、技术研究与合规内容备份使用。请严格遵守各视频平台服务条款及当地法律法规，尊重原作者版权，切勿用于任何未经授权的商业传播或侵权用途。

## License

[MIT](LICENSE)
