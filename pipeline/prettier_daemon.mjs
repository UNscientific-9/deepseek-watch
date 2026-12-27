#!/usr/bin/env node
/**
 * 常驻 prettier 服务：给 pipeline/diff_material.py 批量格式化压缩后的 JS。
 *
 * 为什么要常驻：原来每处理一个文件就 spawn 一次 `node prettier`，冷启动 0.5~1 秒；
 * 一轮几十上百个文件，光启动就吃掉几分钟。这里让一个进程长期待命，
 * Python 侧用「一行 JSON 请求 / 一行 JSON 响应」把文件喂进来。
 *
 * 协议（一行一个 JSON，不许跨行；空行忽略）：
 *   请求  {"id": 7, "parser": "babel", "printWidth": 120, "items": ["源码", "源码"]}
 *   响应  {"id": 7, "results": [{"ok": true, "text": "格式化结果"}, {"ok": false, "error": "原因"}]}
 *   致命  {"error": "原因"}（没有 id：模块都加载不了，Python 侧见到就永久退回逐次 spawn）
 * 单条失败只写在对应的 result 里，进程继续服务——一个文件有语法错误不能连累同批其它文件。
 *
 * 退出：stdin 关闭（Python 侧收工）或空闲超过 argv[3] 秒。
 * 为什么必须自己退出：常驻 node 占 60~100MB，一轮跑完可能几小时都没有新请求，
 * 一直占着内存不值当。
 *
 * 用法：node prettier_daemon.mjs <prettier 入口> [空闲秒数]
 *   入口就是 Python 侧 _find_prettier() 找到的那个 prettier 路径（可能是 CLI 的
 *   bin/prettier.cjs，也可能是 npm 全局装的）。这里从它反推包根再加载模块本体：
 *   CLI 是给人用的，程序化调用只需要 format()，不用每次都过一遍参数解析。
 */

import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

// stdout 是协议通道：任何日志写进去都会让 Python 侧读到半行 JSON 而判定协议损坏。
// 所以把 console.log / info / debug 全部改道 stderr，调试信息照旧可见。
for (const name of ['log', 'info', 'debug']) {
  console[name] = (...args) => console.error(...args);
}

const DEFAULT_PARSER = 'babel';
const DEFAULT_PRINT_WIDTH = 120;

const entry = process.argv[2] || '';
const idleSeconds = Number.parseFloat(process.argv[3] || '300');

function writeLine(payload) {
  // JSON.stringify 会把正文里的换行转义成 \n，所以一条响应永远是一行
  process.stdout.write(JSON.stringify(payload) + '\n');
}

/** 从入口文件往上找 prettier 的包根（package.json 所在目录）。 */
function findPackageRoot(file) {
  let dir = path.dirname(file);
  for (let depth = 0; depth < 5; depth += 1) {
    const manifest = path.join(dir, 'package.json');
    if (fs.existsSync(manifest)) {
      try {
        const data = JSON.parse(fs.readFileSync(manifest, 'utf8'));
        if (data && (data.name === 'prettier' || data.main || data.module)) {
          return { dir, data };
        }
      } catch {
        // package.json 坏了就当没找到，继续往上走
      }
    }
    const parent = path.dirname(dir);
    if (parent === dir) {
      break;
    }
    dir = parent;
  }
  return null;
}

/** 按后缀选加载方式：.mjs 走 import，其余（.cjs/.js）走 require 拿完整 module.exports。 */
function importModule(file) {
  if (file.endsWith('.mjs')) {
    return import(pathToFileURL(file).href).then((ns) => (ns && ns.default) || ns);
  }
  return Promise.resolve(createRequire(pathToFileURL(file).href)(file));
}

/**
 * 找到能用的 prettier 模块。
 * 顺序很重要：Python 明确给的入口优先，它是 systemd 环境注入或 _find_prettier() 挑出来的，
 * 比「碰巧全局装了哪个版本」更可信；入口那条路都不通时才按 node_modules 查找链兜底。
 */
async function loadPrettier(entryPath) {
  const errors = [];
  const candidates = [];
  const addCandidate = (label, load) => candidates.push({ label, load });

  if (entryPath) {
    let real = entryPath;
    try {
      real = fs.realpathSync(entryPath);
    } catch {
      // 入口不存在或不可解析：按原路径继续试，失败交给后面的兜底
    }
    const root = findPackageRoot(real);
    if (root) {
      // prettier 的包根：main 指向模块本体，bin/ 下那个只是 CLI 壳
      const main = root.data.main || root.data.module || 'index.cjs';
      for (const file of [path.join(root.dir, main), path.join(root.dir, 'index.cjs'),
        path.join(root.dir, 'index.mjs')]) {
        addCandidate(file, () => importModule(file));
      }
    }
    // 入口本身可能是包装脚本（Windows 下 npm -g 装出来的就是 .cmd，不是包内文件）：
    // 按它所在目录的 node_modules 链找 prettier，npm 全局包的 node_modules 正好在旁边。
    addCandidate('入口所在目录的 prettier', () => createRequire(pathToFileURL(real).href)('prettier'));
  }
  // 最后兜底：按本脚本自己的 node_modules 查找链要 prettier
  addCandidate('本脚本查找链上的 prettier', () => createRequire(import.meta.url)('prettier'));

  for (const candidate of candidates) {
    try {
      const loaded = await candidate.load();
      const prettier = loaded && typeof loaded.format !== 'function' && loaded.default
        ? loaded.default
        : loaded;
      if (prettier && typeof prettier.format === 'function') {
        return { prettier, errors };
      }
      errors.push(candidate.label + '：没有 format()');
    } catch (err) {
      errors.push(candidate.label + '：' + (err && err.message ? err.message : String(err)));
    }
  }
  return { prettier: null, errors };
}

const { prettier, errors } = await loadPrettier(entry);
if (!prettier) {
  // 报一行致命错误再退出：Python 侧见到它就永久退回「每次 spawn 一次」，
  // 不会每个文件都白等一次启动。
  writeLine({ error: 'prettier 模块加载失败：' + (errors.join(' | ') || '未知原因') });
  process.exit(1);
}

let idleTimer = null;

function disarmIdle() {
  if (idleTimer) {
    clearTimeout(idleTimer);
    idleTimer = null;
  }
}

/** 重新开始计时：每个请求都算一次「有人还在用」。 */
function armIdle() {
  disarmIdle();
  if (!Number.isFinite(idleSeconds) || idleSeconds <= 0) {
    return;
  }
  idleTimer = setTimeout(() => process.exit(0), idleSeconds * 1000);
  // 定时器不负责让进程活着（那是 stdin 的事），但该响的时候照样响
  if (typeof idleTimer.unref === 'function') {
    idleTimer.unref();
  }
}

async function handleLine(line) {
  // 正在干活时不能因为「没新请求」被判定空闲退出，否则这条请求的响应会丢
  disarmIdle();
  const text = line.trim();
  if (!text) {
    armIdle();
    return;
  }
  let request;
  try {
    request = JSON.parse(text);
  } catch (err) {
    // 请求本身坏了说明 Python 侧协议实现有问题，报致命错误让它永久降级
    writeLine({ error: '请求不是合法 JSON：' + (err && err.message ? err.message : err) });
    armIdle();
    return;
  }
  const id = request && request.id !== undefined ? request.id : null;
  const items = Array.isArray(request && request.items) ? request.items : [];
  const options = {
    parser: typeof request.parser === 'string' && request.parser ? request.parser : DEFAULT_PARSER,
    printWidth: Number.isFinite(request.printWidth) ? request.printWidth : DEFAULT_PRINT_WIDTH,
  };
  const results = [];
  for (const code of items) {
    try {
      // prettier 3 的 format 是 async，prettier 2 是同步返回字符串；统一 await 兼容两代
      const formatted = await prettier.format(typeof code === 'string' ? code : String(code ?? ''), options);
      results.push({ ok: true, text: String(formatted) });
    } catch (err) {
      // 语法错误是常态（压缩包里会混进被吞掉注释的片段）：单条失败即可，整批照常回
      results.push({ ok: false, error: err && err.message ? err.message : String(err) });
    }
  }
  writeLine({ id, results });
  armIdle();
}

const reader = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
// 串行处理：Python 侧是一条请求等一条响应，但真出现流水线时也不能让两个响应交错
let chain = Promise.resolve();
reader.on('line', (line) => {
  chain = chain
    .then(() => handleLine(line))
    .catch((err) => {
      console.error('prettier daemon 处理请求时异常：' + (err && err.stack ? err.stack : err));
    });
});
reader.on('close', () => process.exit(0));
armIdle();
