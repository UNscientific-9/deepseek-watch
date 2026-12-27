# 部署说明

本文给通用部署步骤；所有域名、ID 和路径都需替换成你自己的环境。

## 权限模型

服务以非 root 运行用户运行。目录授权使用 setfacl，需要 CAP_DAC_READ_SEARCH；同步失败时自动回滚。

## 同步范围

同步范围包括 pipeline/ 目录和以下十六个 systemd 单元：

- deepseek-pipeline.service / deepseek-pipeline.timer
- deepseek-pipeline-full.service / deepseek-pipeline-full.timer
- deepseek-pipeline-daily.service / deepseek-pipeline-daily.timer
- deepseek-judge.service / deepseek-judge.timer
- deepseek-replay-retention.service / deepseek-replay-retention.timer

工作目录为 /opt/deepseek-pipeline/pipeline，数据目录为 /var/lib/deepseek-pipeline。
`PIPELINE_ROUND_BUDGET=240` 是轻量轮预算。deepseek-replay-retention.timer 只安装、不启用。

### 6.2 手动回滚当前流水线

依次停止 deepseek-pipeline.timer、deepseek-pipeline-full.timer、deepseek-pipeline-daily.timer、deepseek-judge.timer、deepseek-replay-retention.timer；
并用 deepseek-pipeline/tools/ 下的脚本回滚。

### 6.3 其它

详见各 unit 文件的注释。
