// 判读员单条 bash 命令的硬超时。
// judge_agent 的 bash 工具 timeout 是可选参数、没有默认值：模型不传就能一直占着 CPU。
// run_pi 用 -e 显式加载本扩展，在 tool_call 钩子里把未设置或超过上限的 timeout 收紧；
// 模型自己设的更短超时保留。

export const DEFAULT_BASH_TIMEOUT_SECONDS = 120;

function maxTimeoutSeconds() {
  const raw = Number(process.env.PI_BASH_TIMEOUT_SECONDS);
  return Number.isFinite(raw) && raw > 0 ? raw : DEFAULT_BASH_TIMEOUT_SECONDS;
}

export function clampBashTimeout(input, maxSeconds = maxTimeoutSeconds()) {
  if (!input || typeof input !== "object") return input;
  const current = input.timeout;
  const valid = typeof current === "number" && Number.isFinite(current) && current > 0;
  if (!valid || current > maxSeconds) input.timeout = maxSeconds;
  return input;
}

export default function judgeBashTimeout(judge_agent) {
  judge_agent.on("tool_call", (event) => {
    if (!event || event.toolName !== "bash") return;
    clampBashTimeout(event.input);
  });
}
