# 部署说明

本文只给通用步骤，所有域名、ID、路径都需要替换成你自己的环境。

## 站点（Cloudflare Pages + D1）

```bash
cd watchcloud
npm install
npx wrangler login
npx wrangler d1 create deepseek-watch-db
npm run db:init
npm run deploy
```

按 `watchcloud/wrangler.toml` 的说明填入 D1 数据库 ID，并设置 `INGEST_TOKEN` 环境变量。

## 采集器（Linux · systemd）

参考 `deploy/` 下的 unit 文件与 `deploy/README.md`。

## 验证

```bash
curl -sS https://<你的域名>/healthz
curl -sS -o /dev/null -w '%{http_code}\n' https://<你的域名>/feed.xml
```
