# DeepSeek Watch（非官方）

> **非官方项目**：与 DeepSeek 及其关联公司无隶属、授权或合作关系。DeepSeek 名称及相关商标归其权利人所有，本项目仅在描述监控对象时使用。所有内容以官方页面为准。

一个只读的 DeepSeek 变化观测站：定时巡检官方公开页面与版本信息，把变化整理成可读的中文信号，输出到网页、RSS 和可选的通知渠道。

**项目主页（参考部署）**：<https://deepseek-watch.pages.dev>

## 它监控什么

| 信号 | 说明 |
|---|---|
| 网页变化 | 公开页面结构、正文与前端资源的变化 |
| DSH 软件更新 | GitHub release、提交、npm 包与桌面端更新清单 |
| 手机 App 更新 | App Store 与安卓渠道的版本信息 |
| 模型目录 | 公开的模型列表接口 |
| 价格页版本 | 官方价格页上的模型版本 |
| API 指纹（可选） | 配置 API Key 后读取 `system_fingerprint` |
| 余额（可选） | 账户余额接口 |

所有抓取只访问公开页面或官方公开接口，不需要登录，不保存访问者信息。

## 组成

| 目录 | 作用 |
|---|---|
| `pipeline/` | 统一巡检流水线：采集 → 比对 → 判读 → 发布 → 通知 |
| `watchcloud/` | Cloudflare Pages + Functions + D1 只读站点：首页、详情、筛选、RSS |
| `deploy/` | Linux systemd 单元与同步脚本 |
| `tools/` | 维护工具 |
| `docs/` | 架构与部署说明 |

## 快速开始

- Python 3.12+
- Node.js 22+（仅 `watchcloud`）

```bash
python -m pipeline.run --dry-run --data-dir .tmp/pipeline-data
cd watchcloud && npm ci && npm run db:init:local && npm run dev:local
```

## 部署

见 [docs/DEPLOY.md](docs/DEPLOY.md) 与 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 社区

QQ 交流群：`721260245`

## 安全

- 本仓库不包含任何真实密钥、token、密码或私钥。
- 发现安全问题请按 [SECURITY.md](SECURITY.md) 私下报告，不要公开开 issue。

## 许可

代码以 [MIT License](LICENSE) 发布。第三方组件、商标与示例内容的说明见 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)。
