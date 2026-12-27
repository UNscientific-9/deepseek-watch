# 架构说明

DeepSeek Watch 是一个只读的 DeepSeek 公开变化观测站，由统一巡检流水线和只读站点两部分组成。

## 数据流

1. `pipeline/` 定时抓取公开页面、版本信息与各类公开接口。
2. 采集结果经过比对、规则判级与判读，生成事件。
3. `pipeline.publish` 把事件推送到 `watchcloud` 的 `/internal/ingest` 接口。
4. `watchcloud` 将事件写入 D1，并渲染网页、详情页、RSS 与 sitemap。

## 来源

来源枚举：docs | chat | platform | harness | app | fingerprint。级别：0 噪音 | 1 轻微 | 2 值得看 | 3 重要。

## 目录

- `pipeline/`：统一巡检流水线。
- `watchcloud/`：Cloudflare Pages + Functions + D1 只读站点。
- `deploy/`：systemd 单元示例与部署脚本。
- `tools/`：维护工具。
