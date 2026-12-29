/**
 * 北交所打新日历 / 钉钉提醒的准点触发器（Cloudflare Worker Cron）。
 *
 * 背景：GitHub Actions 的 schedule 在整点高峰会被延迟，负载过高时任务会被直接丢弃，
 * 导致提醒漏发。这里改为由 Cloudflare 的 Cron 在准点调用 GitHub 的 workflow_dispatch
 * 接口，真正的抓取与推送仍由 Actions 完成（workflow_dispatch 不进调度队列，不会被丢）。
 *
 * 需要配置的 Secret（wrangler secret put，不要写进代码或仓库）：
 *   GITHUB_TOKEN  fine-grained PAT，只授权本仓库，权限 Actions: Read and write
 *   MANUAL_TOKEN  手动触发口令，自己生成的随机串，未配置时手动触发一律 401
 * wrangler.toml [vars]：
 *   GITHUB_REPO   owner/repo
 *   GITHUB_REF    触发使用的分支，默认 main
 */

const NOTIFY_WORKFLOW = "notify.yml";
const UPDATE_WORKFLOW = "update.yml";
const NOTIFY_MODES = ["test", "due", "dry-run"];

// 键为 wrangler.toml 里的 cron 原文；event.cron 取到的就是命中那条的原文
const CRON_PLAN = {
  "0 0,2,4,6,8,10,12,14 * * *": [{ workflow: UPDATE_WORKFLOW }],
  "30 0 * * *": [{ workflow: NOTIFY_WORKFLOW, mode: "due" }],
  "0 9 * * *": [{ workflow: NOTIFY_WORKFLOW, mode: "due" }],
};

const MAX_ATTEMPTS = 3;
const RETRY_DELAYS_MS = [2000, 5000];
const REQUEST_TIMEOUT_MS = 15000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8" },
  });
}

/** 定长比较，避免口令逐字符比较产生时序差异。 */
function safeEqual(left, right) {
  if (typeof left !== "string" || typeof right !== "string") return false;
  if (left.length !== right.length) return false;
  let diff = 0;
  for (let i = 0; i < left.length; i += 1) diff |= left.charCodeAt(i) ^ right.charCodeAt(i);
  return diff === 0;
}

/** 只对限流和 5xx 重试；4xx（token 失效、workflow 不存在）重试没有意义。 */
function shouldRetry(status) {
  return status === 429 || status >= 500;
}

function normalizeCron(cron) {
  return String(cron || "").trim().split(/\s+/).join(" ");
}

function planFor(cron) {
  return CRON_PLAN[normalizeCron(cron)] || null;
}

async function dispatchOnce(env, workflow, mode) {
  if (!env.GITHUB_REPO) return { ok: false, error: "未配置 GITHUB_REPO" };
  if (!env.GITHUB_TOKEN) return { ok: false, error: "未配置 GITHUB_TOKEN" };

  const body = { ref: env.GITHUB_REF || "main" };
  if (mode) body.inputs = { mode };

  const response = await fetch(
    `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${workflow}/dispatches`,
    {
      method: "POST",
      headers: {
        authorization: `Bearer ${env.GITHUB_TOKEN}`,
        accept: "application/vnd.github+json",
        "content-type": "application/json",
        "user-agent": "beijiaosuo-ipo-cron",
        "x-github-api-version": "2022-11-28",
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    },
  );

  // 触发成功固定返回 204 No Content
  if (response.status === 204) return { ok: true, status: 204 };

  const detail = (await response.text().catch(() => "")).slice(0, 200);
  return { ok: false, status: response.status, error: (`HTTP ${response.status} ${detail}`).trim() };
}

async function dispatchWithRetry(env, workflow, mode) {
  let last = { ok: false, error: "未知错误" };
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt += 1) {
    try {
      last = await dispatchOnce(env, workflow, mode);
    } catch (error) {
      // 只记录异常类型名，不输出可能含 token 的请求细节
      last = { ok: false, error: error && error.name ? error.name : "请求异常" };
    }
    if (last.ok) return { ok: true, status: last.status, attempts: attempt };
    if (last.status && !shouldRetry(last.status)) {
      return { ok: false, status: last.status, error: last.error, attempts: attempt };
    }
    if (attempt < MAX_ATTEMPTS) await sleep(RETRY_DELAYS_MS[attempt - 1] || 5000);
  }
  return { ok: false, status: last.status, error: last.error, attempts: MAX_ATTEMPTS };
}

export default {
  async scheduled(event, env) {
    const jobs = planFor(event.cron);
    if (!jobs) {
      console.error(`未知的 cron 表达式：${event.cron}`);
      return;
    }
    for (const job of jobs) {
      const result = await dispatchWithRetry(env, job.workflow, job.mode);
      const label = job.mode ? `${job.workflow}（mode=${job.mode}）` : job.workflow;
      if (result.ok) {
        console.log(`${label} 触发成功，第 ${result.attempts} 次尝试。`);
      } else {
        console.error(`${label} 触发失败：${result.error}；已尝试 ${result.attempts} 次。`);
      }
    }
  },

  async fetch(request, env) {
    // 健康检查与手动补发都不输出任何密钥
    if (request.method === "GET") {
      return json({
        ok: true,
        workflows: [NOTIFY_WORKFLOW, UPDATE_WORKFLOW],
        crons: Object.keys(CRON_PLAN),
      });
    }
    if (request.method !== "POST") {
      return json({ ok: false, error: "仅支持 GET / POST" }, 405);
    }

    const token = request.headers.get("x-manual-token") || "";
    if (!env.MANUAL_TOKEN || !safeEqual(token, env.MANUAL_TOKEN)) {
      return json({ ok: false, error: "unauthorized" }, 401);
    }

    let payload = {};
    try {
      payload = await request.json();
    } catch {
      payload = {};
    }
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) payload = {};

    const workflow = payload.workflow === UPDATE_WORKFLOW ? UPDATE_WORKFLOW : NOTIFY_WORKFLOW;
    let mode;
    if (workflow === NOTIFY_WORKFLOW) {
      mode = NOTIFY_MODES.indexOf(payload.mode) >= 0 ? payload.mode : "test";
    }

    const result = await dispatchWithRetry(env, workflow, mode);
    return json(
      { workflow, mode: mode || null, ok: result.ok, status: result.status, attempts: result.attempts, error: result.error },
      result.ok ? 202 : 502,
    );
  },
};
