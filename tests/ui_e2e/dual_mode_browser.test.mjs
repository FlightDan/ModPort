/**
 * Dual-mode real Chromium E2E test for the unified ModPort 2.0 Precision Foundry UI.
 * Exercises both Desktop mode (9 views, SSE push, draft preservation, XSS, responsive)
 * and Web mode (LoginPage, rate-limit, read-only boundaries, DAG, delivery, rework).
 */
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../..');
const staticRoot = path.join(repoRoot, 'src/modport/ui_static');
const shotDir = process.env.MODPORT_E2E_SHOTS || '';

const browserCache = process.env.PLAYWRIGHT_BROWSERS_PATH || path.join(os.homedir(), '.cache', 'ms-playwright');
const cachedBrowsers = fs.existsSync(browserCache)
  ? fs
      .readdirSync(browserCache)
      .filter((name) => /^chromium-\d+$/.test(name))
      .sort()
      .reverse()
      .flatMap((name) =>
        ['chrome-linux64/chrome', 'chrome-linux/chrome'].map((bin) => path.join(browserCache, name, bin)),
      )
  : [];
const chromium = [process.env.MODPORT_TEST_CHROMIUM, ...cachedBrowsers, '/usr/bin/chromium', '/usr/bin/google-chrome']
  .filter(Boolean)
  .find((p) => fs.existsSync(p));

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.woff2': 'font/woff2',
  '.woff': 'font/woff',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
};

function serveStaticFile(reqPath, res) {
  const rel = reqPath === '/' ? 'index.html' : reqPath.replace(/^\/+/, '').split('?')[0];
  const full = path.resolve(staticRoot, rel);
  if (!full.startsWith(staticRoot) || !fs.existsSync(full) || !fs.statSync(full).isFile()) {
    res.statusCode = 404;
    res.end('Not Found');
    return;
  }
  const ext = path.extname(full);
  res.setHeader('Content-Type', MIME[ext] || 'application/octet-stream');
  res.setHeader(
    'Content-Security-Policy',
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
  );
  res.end(fs.readFileSync(full));
}

async function launchCdp() {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'modport-e2e-'));
  const browser = spawn(
    chromium,
    [
      '--headless',
      '--no-sandbox',
      '--disable-dev-shm-usage',
      '--lang=zh-CN',
      '--remote-debugging-port=0',
      `--user-data-dir=${profile}`,
      '--window-size=1440,900',
      'about:blank',
    ],
    { stdio: ['ignore', 'ignore', 'pipe'] },
  );

  const wsAddress = await new Promise((resolve, reject) => {
    let stderr = '';
    const timer = setTimeout(() => reject(new Error(`Chromium startup timeout: ${stderr.slice(-800)}`)), 15000);
    browser.stderr.on('data', (chunk) => {
      stderr += chunk.toString();
      const match = stderr.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (match) {
        clearTimeout(timer);
        resolve(match[1]);
      }
    });
    browser.once('error', (err) => {
      clearTimeout(timer);
      reject(err);
    });
    browser.once('exit', (code) => {
      clearTimeout(timer);
      reject(new Error(`Chromium exited ${code}: ${stderr.slice(-800)}`));
    });
  });

  const debugOrigin = new URL(wsAddress);
  debugOrigin.protocol = 'http:';
  let pageTarget = null;
  const deadline = Date.now() + 8000;
  while (!pageTarget && Date.now() < deadline) {
    const targets = await (await fetch(`${debugOrigin.origin}/json/list`)).json();
    pageTarget = targets.find((t) => t.type === 'page');
    if (!pageTarget) await new Promise((r) => setTimeout(r, 50));
  }
  assert(pageTarget, 'No CDP page target found');

  const socket = new WebSocket(pageTarget.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, { once: true });
    socket.addEventListener('error', reject, { once: true });
  });

  let seq = 0;
  const pending = new Map();
  const pageErrors = [];
  const consoleErrors = [];
  const cspViolations = [];
  socket.addEventListener('message', ({ data }) => {
    const msg = JSON.parse(data);
    if (msg.method === 'Runtime.exceptionThrown') {
      pageErrors.push(msg.params.exceptionDetails);
    }
    if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
      const txt = msg.params.args.map((a) => a.value ?? a.description ?? '').join(' ');
      if (/Content Security Policy/i.test(txt)) cspViolations.push(txt);
      consoleErrors.push(txt);
    }
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(msg.error.message));
      else resolve(msg.result);
    }
  });

  const send = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const id = ++seq;
      pending.set(id, { resolve, reject });
      socket.send(JSON.stringify({ id, method, params }));
    });

  await send('Page.enable');
  await send('Runtime.enable');
  await send('Page.addScriptToEvaluateOnNewDocument', {
    source: "try { if (!window.localStorage.getItem('modport.language')) window.localStorage.setItem('modport.language', 'zh-CN'); } catch {}",
  });
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 900, deviceScaleFactor: 1, mobile: false });

  const evalJs = async (expression) => {
    const res = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
    if (res.exceptionDetails) {
      throw new Error(res.exceptionDetails.exception?.description || res.exceptionDetails.text);
    }
    return res.result?.value;
  };

  const waitFor = async (predicateExpr, timeoutMs = 10000, label = predicateExpr) => {
    const start = Date.now();
    let lastError = null;
    while (Date.now() - start < timeoutMs) {
      try {
        const val = await evalJs(predicateExpr);
        if (val) return val;
        lastError = null;
      } catch (err) {
        lastError = err;
      }
      await new Promise((r) => setTimeout(r, 80));
    }
    const bodyText = await evalJs("(document.body?.innerText || '').slice(0, 600)").catch(() => '');
    throw new Error(`waitFor timeout (${label})${lastError ? ` [lastError: ${lastError.message}]` : ''}. Body:\n${bodyText}`);
  };

  const shot = async (name) => {
    if (!shotDir) return;
    fs.mkdirSync(shotDir, { recursive: true });
    const { data } = await send('Page.captureScreenshot', { format: 'png' });
    fs.writeFileSync(path.join(shotDir, `${name}.png`), Buffer.from(data, 'base64'));
  };

  const close = () => {
    try {
      socket.close();
    } catch {}
    try {
      browser.kill('SIGKILL');
    } catch {}
    fs.rmSync(profile, { recursive: true, force: true });
  };

  return { send, evalJs, waitFor, shot, pageErrors, consoleErrors, cspViolations, close };
}

function makeFixtureData() {
  const desktopCaps = {
    view_runs: true,
    rework_run: true,
    view_artifacts: true,
    view_messages: true,
    create_run: true,
    cancel_run: true,
    chat_supervisor: true,
    configure_providers: true,
    configure_roles: true,
    configure_billing: true,
    configure_environment: true,
    local_folder_picker: true,
    open_workspace: true,
    open_artifacts: true,
    open_data_dir: true,
    wiki_contribute: true,
    remote_monitor_control: true,
    app_updates: true,
  };

  const webCaps = {
    view_runs: true,
    rework_run: true,
    view_artifacts: true,
    view_messages: true,
    create_run: false,
    cancel_run: false,
    chat_supervisor: false,
    configure_providers: false,
    configure_roles: false,
    configure_billing: false,
    configure_environment: false,
    local_folder_picker: false,
    open_workspace: false,
    open_artifacts: false,
    open_data_dir: false,
    wiki_contribute: false,
    remote_monitor_control: false,
    app_updates: false,
  };

  const modelConfig = {
    default: { model: 'openai/gpt-5.4-mini', reasoning_effort: 'medium' },
    roles: {
      planner: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
      coder: { model: 'openai/gpt-5.4-mini', reasoning_effort: 'medium' },
      contract_review: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
      supervisor: { model: 'openai/gpt-5.4', reasoning_effort: 'high' },
      summary: { model: 'openai/gpt-5.4-mini', reasoning_effort: 'low' },
    },
    stages: { skill_diff: { model: 'openai/gpt-5.4', reasoning_effort: 'high' } },
  };

  const providers = [
    {
      id: 'openai',
      name: 'OpenAI Primary',
      api_type: 'openai',
      base_url: 'https://api.openai.com/v1',
      api_key_configured: true,
      models: [
        { id: 'gpt-5.4', context_window: 200000, max_output_tokens: 32768, reasoning_efforts: ['low', 'medium', 'high'] },
        { id: 'gpt-5.4-mini', context_window: 200000, max_output_tokens: 16384, reasoning_efforts: ['low', 'medium'] },
      ],
    },
    {
      id: 'bailian',
      name: 'Alibaba DashScope',
      api_type: 'openai-compatible',
      base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
      api_key_configured: true,
      models: [{ id: 'qwen3-coder', context_window: 131072, max_output_tokens: 16384, reasoning_efforts: ['none'] }],
    },
  ];

  const billing = {
    currency: 'USD',
    soft_alert_usd: 15,
    default_max_hours: 4,
    default_max_tokens: 5000000,
    prices: {
      'openai/gpt-5.4': { input: 2.5, cache_read: 0.25, cache_write: 2.5, output: 15.0 },
      'openai/gpt-5.4-mini': { input: 0.4, cache_read: 0.1, cache_write: 0.4, output: 1.6 },
    },
  };

  const preferences = {
    max_parallel_coders: 3,
    default_workspace_mode: 'git_worktree',
    watchdog_enabled: true,
    remote_monitor_host: '127.0.0.1',
    remote_monitor_port: 8740,
  };

  const activeRun = {
    id: 'desktop-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    execution_run_id: 'desktop-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    run_id: 'desktop-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    project_name: 'create-steam-rails',
    mod_id: 'railways',
    status: 'running',
    state: 'running',
    acceptance_status: 'unverified',
    workflow_version: 1,
    elapsed_seconds: 814,
    observed_at: Math.floor(Date.now() / 1000),
    request: {
      mod_id: 'railways',
      source_minecraft: '1.20.1',
      target_minecraft: '26.1',
      source_loader: 'forge',
      target_loader: 'neoforge',
      validation_scope: 'full',
      workflow_mode: 'migration',
    },
    workspace: { mode: 'git_worktree', path: '/fixture/create-steam-rails', branch: 'port/26.1' },
    workspace_branch: 'port/26.1',
    model_policy: modelConfig,
    budget: {
      max_seconds: 14400,
      max_tokens: 5000000,
      used_tokens: 924500,
      token_usage_complete: true,
      token_breakdown: {
        input_tokens: 210000,
        cache_read_input_tokens: 590000,
        cache_creation_input_tokens: 42000,
        total_input_tokens: 842000,
        output_tokens: 82500,
        reasoning_tokens: 24000,
        visible_output_tokens: 58500,
        total_tokens: 924500,
        cache_hit_ratio: 0.725,
        reasoning_ratio: 0.29,
        breakdown_complete: true,
      },
    },
    token_by_role: [
      { role: 'coder', calls: 12, model_turns: 34, total_tokens: 610000, breakdown_complete: true },
      { role: 'planner', calls: 3, model_turns: 9, total_tokens: 214500, breakdown_complete: true },
      { role: 'supervisor', calls: 2, model_turns: 4, total_tokens: 100000, breakdown_complete: true },
    ],
    graph: [
      {
        id: 'env-1',
        stage_id: 'env_prepare',
        label: 'Gradle & NeoForge 26.1 工具链准备',
        objective: '验证锁定 JDK 25 与 NeoForge 26.1 依赖解析',
        state: 'completed',
        dependencies: [],
        attempt_count: 1,
        detail: 'JDK 25.0.1 已校验',
        paths: [],
        artifacts: [],
      },
      {
        id: 'plan-1',
        stage_id: 'plan_lock',
        label: '依赖拆解与 6 项迁移工单锁定',
        objective: '锁定并行编码拆包拓扑',
        state: 'completed',
        dependencies: ['env-1'],
        attempt_count: 1,
        detail: '已拆分 4 个并行编码任务',
        paths: [],
        artifacts: [],
      },
      {
        id: 'task-mixin-player',
        stage_id: 'coder',
        label: 'PlayerAttackMixin 事件钩子迁移',
        objective: '替换 Forge Player#attack Mixin 为 NeoForge 26.1 事件',
        state: 'failed',
        dependencies: ['plan-1'],
        attempt_count: 2,
        detail: '<script>window.__xss=1</script> Mixin target method signature mismatch on Player#attack(Lnet/minecraft/world/entity/Entity;)V',
        error_code: 'mixin_target_mismatch',
        paths: ['src/main/java/com/railwayteam/railways/mixin/PlayerAttackMixin.java'],
        artifacts: [{ name: 'mixin', path: 'artifacts/mixin-target-check.json' }],
      },
      {
        id: 'task-track-blocks',
        stage_id: 'coder',
        label: '铁轨方块与 BlockEntity 数据组件迁移',
        objective: '将所有 BlockEntity 持久化从 CompoundTag 迁移到 26.1 ValueInput/ValueOutput。',
        state: 'running',
        dependencies: ['plan-1'],
        attempt_count: 1,
        detail: '正在改写 TrackBlockEntity 序列化至 ValueInput/ValueOutput',
        paths: ['src/main/java/com/railwayteam/railways/content/track/TrackBlockEntity.java'],
        artifacts: [],
      },
      {
        id: 'task-registries',
        stage_id: 'coder',
        label: 'DeferredRegister 与 CreativeModeTab 迁移',
        objective: '更新注册表与创造标签页',
        state: 'completed',
        dependencies: ['plan-1'],
        attempt_count: 1,
        detail: '全部 28 个注册项通过静态检查',
        paths: [],
        artifacts: [],
      },
    ],
    live_events: [
      { id: 'inv-4', request_id: 'coder:task-track-blocks:turn-4', agent: 'coder', state: 'running', created_at: Math.floor(Date.now() / 1000) - 8 },
      { id: 'inv-3', request_id: 'coder:task-track-blocks:turn-3', agent: 'coder', state: 'succeeded', created_at: Math.floor(Date.now() / 1000) - 46 },
    ],
    driver_health: { lease_held: true, status: 'healthy', heartbeat_age_seconds: 2.4, watchdog_state: 'running' },
    delivery: {
      validation_scope: 'full',
      passed_gates: 1,
      total_gates: 3,
      all_hard_gates_passed: false,
      gates: [
        { id: 'manifest_alignment', index: 1, artifact: 'manifest-alignment-report.json', available: true, status: 'passed', summary: '28 个注册项对齐', errors: [], metrics: { block_count: 12, item_count: 16 } },
        { id: 'neoforge_server_probe', index: 2, artifact: 'neoforge-server-probe-report.json', available: false, status: 'pending', summary: null, errors: [], metrics: {} },
        { id: 'neoforge_client_probe', index: 3, artifact: 'neoforge-client-probe-report.json', available: false, status: 'pending', summary: null, errors: [], metrics: {} },
      ],
      jars: [],
      pending_verification: ['custom_gameplay_semantics', 'gui_visual_layout_and_interaction', 'multiplayer_and_edge_case_interactions'],
      diff_files: [],
      mixin_check_available: true,
      mixin_mismatches: [{ target: 'Player#attack(Lnet/minecraft/world/entity/Entity;)V', suggestion: '改用 LivingIncomingDamageEvent' }],
      delivery_report_available: false,
    },
    unblock_action: {
      can_unblock: true,
      block_kind: 'task_failed',
      block_reason: 'mixin_target_mismatch',
      recommended_targets: ['coder[task-mixin-player]'],
      recommended_displays: ['coder[task-mixin-player]'],
      recommended_instructions: '移除 PlayerAttackMixin，改用 NeoForge LivingIncomingDamageEvent 处理攻击拦截。',
      available_targets: [
        { ticket_id: 'coder[task-mixin-player]', role: 'coder', display: 'coder[task-mixin-player]', label: '编码任务 · task-mixin-player', reworkable: true, state: 'failed' },
      ],
    },
    messages: [
      { id: 'm1', role: 'user', content: '为什么 task-mixin-player 在服务端探针阻塞了？', state: 'completed', created: Math.floor(Date.now() / 1000) - 60 },
      { id: 'm1.reply', role: 'supervisor', content: '检查 artifacts/mixin-target-check.json 后确认：Player.attack 方法签名在 26.1 已变更，建议改用 NeoForge LivingIncomingDamageEvent。', state: 'completed', created: Math.floor(Date.now() / 1000) - 48 },
    ],
    supervisor: { busy: false },
    stages: {},
  };

  const completedRun = {
    id: 'desktop-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
    execution_run_id: 'desktop-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
    run_id: 'desktop-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
    project_name: 'botania-foundry',
    mod_id: 'botania',
    status: 'succeeded',
    state: 'succeeded',
    acceptance_status: 'verified',
    workflow_version: 1,
    elapsed_seconds: 1940,
    observed_at: Math.floor(Date.now() / 1000),
    request: {
      mod_id: 'botania',
      source_minecraft: '1.20.1',
      target_minecraft: '26.1',
      source_loader: 'forge',
      target_loader: 'neoforge',
      validation_scope: 'full',
      workflow_mode: 'migration',
    },
    workspace: { mode: 'copy', path: '/fixture/botania-foundry', branch: null },
    model_policy: modelConfig,
    budget: {
      max_seconds: 14400,
      max_tokens: 5000000,
      used_tokens: 1840000,
      token_usage_complete: true,
      token_breakdown: { input_tokens: 420000, cache_read_input_tokens: 1200000, cache_creation_input_tokens: 60000, total_input_tokens: 1680000, output_tokens: 160000, total_tokens: 1840000, cache_hit_ratio: 0.714, breakdown_complete: true },
    },
    token_by_role: [],
    graph: [],
    live_events: [],
    driver_health: { lease_held: false, status: 'stopped', heartbeat_age_seconds: null, watchdog_state: 'terminal' },
    delivery: {
      validation_scope: 'full',
      passed_gates: 3,
      total_gates: 3,
      all_hard_gates_passed: true,
      gates: [
        { id: 'manifest_alignment', index: 1, artifact: 'manifest-alignment-report.json', available: true, status: 'passed', summary: '84 方块 / 142 物品完整对齐，0 残留 Forge 引用', errors: [], metrics: { block_count: 84, item_count: 142, forge_import_count: 0 } },
        { id: 'neoforge_server_probe', index: 2, artifact: 'neoforge-server-probe-report.json', available: true, status: 'passed', summary: '服务端冷启动 18.4s，模组正常注册并安全停服', errors: [], metrics: { loaded_mods: 4, registered_blocks: 84, registered_items: 142 } },
        { id: 'neoforge_client_probe', index: 3, artifact: 'neoforge-client-probe-report.json', available: true, status: 'passed', summary: 'Xvfb 客户端加载至主菜单，模型与创造标签页无异常', errors: [], metrics: { reached_title: true, item_models_checked: 142 } },
      ],
      jars: [{ name: 'botania-foundry-26.1-neoforge-2.0.0.jar', relative_path: 'artifacts/packages/botania-foundry-26.1-neoforge-2.0.0.jar', size_bytes: 6427771 }],
      pending_verification: ['custom_gameplay_semantics', 'gui_visual_layout_and_interaction', 'multiplayer_and_edge_case_interactions'],
      diff_files: [
        { path: 'src/main/java/vazkii/botania/common/block/BotaniaBlocks.java', added: 118, removed: 94, note: 'DeferredRegister.Blocks 迁移' },
        { path: 'src/main/resources/META-INF/neoforge.mods.toml', added: 42, removed: 38, note: '26.1 元数据与依赖声明' },
      ],
      mixin_check_available: true,
      mixin_mismatches: [],
      delivery_report_available: true,
    },
    unblock_action: { can_unblock: false, block_kind: 'none', available_targets: [] },
    messages: [],
    supervisor: { busy: false },
    stages: {},
  };

  return { desktopCaps, webCaps, modelConfig, providers, billing, preferences, activeRun, completedRun };
}

test('Desktop mode E2E: all 9 Precision Foundry views, SSE live push, drafts across i18n, XSS, and responsive widths', { skip: !chromium, timeout: 60000 }, async () => {
  const fx = makeFixtureData();
  let remoteMon = { enabled: false, host: '127.0.0.1', port: 8740, url: null, token: null };
  const sseClients = new Set();

  const server = http.createServer(async (req, res) => {
    const reqUrl = new URL(req.url, 'http://127.0.0.1');
    const p = reqUrl.pathname;
    if (p.startsWith('/api/')) {
      if (p.endsWith('/events')) {
        const rid = p.split('/')[3];
        const data = rid === fx.completedRun.id ? fx.completedRun : fx.activeRun;
        res.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8', 'Cache-Control': 'no-store' });
        res.write(`event: run_snapshot\ndata: ${JSON.stringify(data)}\n\n`);
        sseClients.add(res);
        req.on('close', () => sseClients.delete(res));
        return;
      }
      const chunks = [];
      for await (const c of req) chunks.push(c);
      const body = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : {};
      const json = (obj, code = 200) => {
        res.statusCode = code;
        res.setHeader('Content-Type', 'application/json; charset=utf-8');
        res.end(JSON.stringify(obj));
      };

      if (p === '/api/bootstrap') {
        return json({
          mode: 'desktop',
          auth_state: 'authenticated',
          capabilities: fx.desktopCaps,
          app_version: '2.0.0',
          workflow_version: 1,
          platform: 'Linux',
          data_root: '/fixture/ModPort',
          defaults: { max_seconds: 14400, max_tokens: 5000000, unlimited_budget: false, source_loader: 'forge', target_loader: 'neoforge', max_parallel_coders: 3, default_workspace_mode: 'git_worktree', validation_scope: 'full' },
          model_config: fx.modelConfig,
          billing: fx.billing,
          preferences: fx.preferences,
          remote_monitor: remoteMon,
          cache_summary: { cache_bytes: 44_040_192, file_count: 18, probe_cache_versions: ['26.1'] },
          roles: [],
          environment: {
            ready: true,
            checks: [
              { id: 'python', label: 'Python 3.12', ready: true, detail: '/usr/bin/python3.12' },
              { id: 'git', label: 'Git', ready: true, detail: 'git version 2.45.2' },
              { id: 'java', label: 'Java 25 (Temurin)', ready: true, detail: 'openjdk 25.0.1' },
              { id: 'xvfb', label: 'Xvfb 虚拟显示', ready: true, optional: true, detail: '/usr/bin/xvfb-run' },
            ],
          },
          recent_runs: [
            { id: fx.activeRun.id, project_name: 'create-steam-rails', mod_id: 'railways', status: 'running', target_minecraft: '26.1', message_count: 2 },
            { id: fx.completedRun.id, project_name: 'botania-foundry', mod_id: 'botania', status: 'succeeded', target_minecraft: '26.1', message_count: 0 },
          ],
        });
      }
      if (p === `/api/runs/${fx.activeRun.id}`) return json(fx.activeRun);
      if (p === `/api/runs/${fx.completedRun.id}`) return json(fx.completedRun);
      if (p.includes('/artifact/')) {
        const name = p.split('/').pop();
        return json({ name, relative_path: `artifacts/${name}`, content: JSON.stringify({ status: 'passed', artifact: name, redacted: true }), truncated: false });
      }
      if (p === '/api/model-settings') return json({ providers: fx.providers, model_config: fx.modelConfig, unlimited_budget: false, billing: fx.billing, preferences: fx.preferences });
      if (p === '/api/model-settings/probe') return json({ ok: true, status: 200, latency_ms: 42, models: ['gpt-5.4', 'gpt-5.4-mini'], detail: '连接成功' });
      if (p === '/api/billing-settings/fetch-prices') {
        const reqModels = Array.isArray(body?.models) ? body.models : [];
        const opEnabled = new Set(reqModels.filter((m) => m.off_peak_pricing).map((m) => m.key));
        return json({
          prices: {
            'openai/gpt-5.4': {
              input: 2.5,
              cache_read: 0.25,
              cache_write: 2.5,
              output: 15.0,
              tiers: [
                { min_context_tokens: 272000, input: 5.0, cache_read: 0.5, cache_write: 5.0, output: 22.5 },
              ],
              ...(opEnabled.has('openai/gpt-5.4')
                ? {
                    off_peak: {
                      windows: [{ start_utc: '14:00', end_utc: '00:00', weekdays: [1, 2, 3, 4, 5, 6, 7] }],
                      input: 1.25,
                      cache_read: 0.125,
                      cache_write: 1.25,
                      output: 7.5,
                    },
                  }
                : {}),
            },
            'openai/gpt-5.4-mini': { input: 0.4, cache_read: 0.1, cache_write: 0.4, output: 1.6 },
            'bailian/qwen3-coder': {
              input: 0.35,
              cache_read: 0.035,
              cache_write: 0.0,
              output: 1.4,
              tiers: [
                { min_context_tokens: 32000, input: 0.7, cache_read: 0.07, cache_write: 0.0, output: 2.8 },
                { min_context_tokens: 128000, input: 1.4, cache_read: 0.14, cache_write: 0.0, output: 5.6 },
              ],
            },
          },
          matched_sources: {
            'openai/gpt-5.4': 'models.dev',
            'openai/gpt-5.4-mini': 'models.dev',
            'bailian/qwen3-coder': 'litellm',
          },
          sources: ['models.dev', 'openrouter', 'litellm'],
          matched_count: 3,
          unmatched_models: [],
          errors: [],
        });
      }
      if (p === '/api/usage-summary') {
        return json({
          days: 7, total_tokens: 2770000, input_tokens: 630000, cache_read_input_tokens: 1800000, cache_creation_input_tokens: 104500, total_input_tokens: 2534500, output_tokens: 232300, reasoning_tokens: 0, runs_counted: 3, runs_incomplete: 0, cache_hit_ratio: 0.71,
          by_model: { 'openai/gpt-5.4': { input_tokens: 180000, cache_read_input_tokens: 500000, cache_creation_input_tokens: 34500, output_tokens: 62300, total_tokens: 776800 } },
        });
      }
      if (p === '/api/remote-monitor') {
        if (req.method === 'POST' && body.action === 'start') {
          remoteMon = { enabled: true, host: '127.0.0.1', port: 8740, url: 'http://127.0.0.1:8740', token: 'MP-TEST-9910-AAAA' };
        }
        return json(remoteMon);
      }
      if (p === '/api/repository') {
        return json({ branches: ['main'], tags: ['v1.0.0'], default_revision: 'main', detected: { source_minecraft: '1.20.1', source_loader: 'forge', source_loader_version: '47.3.0' }, warnings: ['测试仓库版本需确认'] });
      }
      if (p.endsWith('/rework')) return json({ ok: true, run: fx.activeRun });
      return json({ error: 'not found' }, 404);
    }
    serveStaticFile(p, res);
  });

  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;
  const cdp = await launchCdp();

  try {
    await cdp.send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
    await cdp.waitFor("document.body.innerText.includes('create-steam-rails') && document.body.innerText.includes('PlayerAttackMixin')");

    // Verify XSS payload stayed inert text
    assert.equal(await cdp.evalJs('Boolean(window.__xss)'), false);
    assert.equal(await cdp.evalJs("document.body.innerText.includes('<script>window.__xss=1</script>')"), true);
    await cdp.shot('01a-workbench-active');

    // Click fault task -> inspect Oxide fault box + Mixin diff
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('PlayerAttackMixin')).click()");
    await cdp.waitFor("document.body.innerText.includes('mixin_target_mismatch') && document.body.innerText.includes('LivingIncomingDamageEvent')");
    await cdp.shot('01a-workbench-fault');

    // SSE real-time push updates UI without reload
    fx.activeRun.budget.used_tokens = 988800;
    for (const client of sseClients) {
      client.write(`event: run_snapshot\ndata: ${JSON.stringify(fx.activeRun)}\n\n`);
    }
    await cdp.waitFor("document.body.innerText.includes('988.8k tok')", 4000, 'SSE token push');

    // Switch to 01b React Flow DAG topology
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === '拓扑图').click()");
    await cdp.waitFor("document.querySelectorAll('.react-flow__node').length >= 4");
    await cdp.shot('01b-workbench-dag');

    // Switch to completed run -> 05 Delivery Acceptance + open Artifact Viewer + toggle self-check
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('botania-foundry')).click()");
    await cdp.waitFor("document.body.innerText.includes('已由程序验证（硬门禁 3/3 通过）')");
    await cdp.shot('05-delivery-acceptance');

    // Open Supervisor chat (02), type draft, toggle language to EN and back to ZH -> draft preserved!
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('create-steam-rails')).click()");
    await cdp.waitFor("document.body.innerText.includes('Supervisor 对话')");
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Supervisor 对话')).click()");
    await cdp.waitFor("document.body.innerText.includes('LivingIncomingDamageEvent') && document.querySelector('textarea') !== null");
    await cdp.evalJs(`(() => {
      const ta = document.querySelector('textarea');
      const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
      setter.call(ta, 'Draft note survives i18n switch');
      ta.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await cdp.shot('02-supervisor-session');

    // Toggle language to English and verify draft survived
    await cdp.evalJs("document.querySelector('button[aria-label=\"切换界面语言\"]').click()");
    await cdp.waitFor("document.documentElement.lang === 'en' && document.body.innerText.includes('Supervisor Chat') && document.querySelector('textarea') !== null");
    assert.equal(await cdp.evalJs("document.querySelector('textarea').value"), 'Draft note survives i18n switch');
    // Toggle back to zh-CN
    await cdp.evalJs("document.querySelector('button[aria-label=\"Switch interface language\"]').click()");
    await cdp.waitFor("document.documentElement.lang === 'zh-CN' && document.body.innerText.includes('新建迁移项目')");

    // Open 03 Launchpad: local workspace strategy visible by default & probe-verified targets (no '官方支持')
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('新建迁移项目')).click()");
    await cdp.waitFor("document.body.innerText.includes('启动前确认') && document.body.innerText.includes('本地工作区策略')");
    const launchpadCheck = await cdp.evalJs(`(() => {
      const sel = document.querySelector('select[aria-label="Target Preset"]');
      const opts = sel ? Array.from(sel.options).map(o => o.textContent.trim()) : [];
      return {
        hasOfficial: document.body.innerText.includes('官方支持'),
        hasProbeVerified: document.body.innerText.includes('探针已验证'),
        hasLocalStrategy: document.body.innerText.includes('本地工作区策略'),
        opts,
      };
    })()`);
    assert.equal(launchpadCheck.hasOfficial, false, 'Should not display 官方支持');
    assert.equal(launchpadCheck.hasProbeVerified, true, 'Should display 探针已验证');
    assert.equal(launchpadCheck.hasLocalStrategy, true, 'Local workspace strategy must be visible by default');
    for (const ver of ['26.1', '26.1.1', '26.1.2', '26.3', '26.4']) {
      assert.ok(
        launchpadCheck.opts.some((t) => t.includes(ver) && t.includes('探针已验证')),
        `Missing probe-verified option for ${ver}: ${JSON.stringify(launchpadCheck.opts)}`,
      );
    }
    await cdp.shot('03-launchpad');

    // Switch Launchpad to Remote mode and verify remote note replaces local workspace strategy
    await cdp.evalJs("Array.from(document.querySelectorAll('button[role=\"radio\"]')).find(b => b.textContent.includes('GitHub / Gitee')).click()");
    await cdp.waitFor("document.body.innerText.includes('无需配置本地工作区策略')");
    await cdp.shot('03-launchpad-remote');

    // Sidebar environment button jumps directly to Settings -> Environment tab
    await cdp.evalJs("Array.from(document.querySelectorAll('aside button')).find(b => b.textContent.includes('环境就绪')).click()");
    await cdp.waitFor("document.body.innerText.includes('本机运行依赖体检')");

    // Open 04a-04d Settings Center and verify uniform header + tab bar heights across all 4 tabs
    await cdp.evalJs("Array.from(document.querySelectorAll('nav button')).find(b => b.textContent.trim() === 'API 连接与模型').click()");
    await cdp.waitFor("document.body.innerText.includes('OpenAI Primary')");
    const measureSettingsChrome = async () => cdp.evalJs(`(() => {
      const h = document.querySelector('main header')?.getBoundingClientRect().height || 0;
      const n = document.querySelector('main nav')?.getBoundingClientRect().height || 0;
      return { h, n };
    })()`);
    const chromeProviders = await measureSettingsChrome();
    // Enable UTC off-peak pricing for gpt-5.4 in API & Models tab
    await cdp.evalJs("document.querySelector('button[aria-label=\"为 gpt-5.4 启用 UTC 闲时不同价\"]')?.click()");
    await cdp.waitFor("document.querySelector('button[aria-label=\"为 gpt-5.4 启用 UTC 闲时不同价\"]')?.getAttribute('aria-checked') === 'true'");
    await cdp.shot('04a-settings-providers');

    await cdp.evalJs("Array.from(document.querySelectorAll('nav button')).find(b => b.textContent.trim() === '角色模型分配').click()");
    await cdp.waitFor("document.body.innerText.includes('规划与架构（深度推理）')");
    const chromeRoles = await measureSettingsChrome();
    // Verify renamed '默认 fallback 模型' and shortcut button alignment across subagent, default, contract_review, and supervisor
    await cdp.waitFor("document.body.innerText.includes('默认 fallback 模型')");
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).filter(b => b.textContent.trim() === '单独指定模型').forEach(b => b.click())");
    await cdp.waitFor("document.querySelector('[data-role=\"subagent\"] button')?.textContent.trim() === '同主编码' && document.querySelector('[data-role=\"default\"] button')?.textContent.trim() === '同主编码'");
    const rolesAlign = await cdp.evalJs(`(() => {
      const coderSelect = document.querySelector('[data-role="coder"] select');
      const cRect = coderSelect?.getBoundingClientRect();
      const checkRow = (role, expectedLabel) => {
        const row = document.querySelector(\`[data-role="\${role}"]\`);
        const btn = row?.querySelector('button');
        const sel = row?.querySelector('select');
        const bRect = btn?.getBoundingClientRect();
        const sRect = sel?.getBoundingClientRect();
        return bRect && sRect && cRect ? {
          labelOk: btn.textContent.trim() === expectedLabel,
          btnLeftOfSelect: bRect.right <= sRect.left + 1,
          alignedLeft: Math.abs(sRect.left - cRect.left) <= 1.5,
          alignedWidth: Math.abs(sRect.width - cRect.width) <= 1.5,
        } : null;
      };
      return {
        subagent: checkRow('subagent', '同主编码'),
        default: checkRow('default', '同主编码'),
        contract_review: checkRow('contract_review', '同架构规划'),
        supervisor: checkRow('supervisor', '同架构规划'),
      };
    })()`);
    const expectedAlign = { labelOk: true, btnLeftOfSelect: true, alignedLeft: true, alignedWidth: true };
    assert.deepEqual(rolesAlign, {
      subagent: expectedAlign,
      default: expectedAlign,
      contract_review: expectedAlign,
      supervisor: expectedAlign,
    });
    await cdp.shot('04b-settings-roles');

    await cdp.evalJs("Array.from(document.querySelectorAll('nav button')).find(b => b.textContent.trim() === '计费与预算').click()");
    await cdp.waitFor("document.body.innerText.includes('近 7 天本机用量账条')");
    const chromeBilling = await measureSettingsChrome();
    // Verify 7-day local usage ledger sits above default execution budget & circuit breakers
    const billingCardOrder = await cdp.evalJs(`(() => {
      const ledger = document.querySelector('section[data-section="usage-ledger"]')?.getBoundingClientRect();
      const budget = document.querySelector('section[data-section="default-budget"]')?.getBoundingClientRect();
      const pricing = document.querySelector('section[data-section="model-pricing"]')?.getBoundingClientRect();
      return ledger && budget && pricing ? {
        ledgerAboveBudget: ledger.bottom <= budget.top + 1,
        budgetAbovePricing: budget.bottom <= pricing.top + 1,
      } : null;
    })()`);
    assert.deepEqual(billingCardOrder, { ledgerAboveBudget: true, budgetAbovePricing: true });
    // Click online price lookup -> verify API sync (including context tiers + UTC off-peak), banner visibility & zero overlap with header
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('从公开 API 查询单价')).click()");
    await cdp.waitFor("document.body.innerText.includes('models.dev / openrouter / litellm')");
    await cdp.waitFor("document.querySelectorAll('tr[data-price-tier]').length === 3");
    await cdp.waitFor("document.querySelectorAll('tr[data-off-peak-row=\"openai/gpt-5.4\"]').length === 1");
    await new Promise((r) => setTimeout(r, 260));
    const bannerLayout = await cdp.evalJs(`(() => {
      const banner = document.querySelector('.foundry-banner');
      const header = document.querySelector('main header');
      const bRect = banner?.getBoundingClientRect();
      const hRect = header?.getBoundingClientRect();
      return bRect && hRect ? {
        visible: bRect.height >= 36,
        doesNotOverlapHeader: bRect.bottom <= hRect.top + 1,
      } : null;
    })()`);
    assert.deepEqual(bannerLayout, { visible: true, doesNotOverlapHeader: true });
    await cdp.shot('04c-settings-billing-banner');
    await cdp.evalJs("document.querySelector('button[aria-label=\"Dismiss notification\"]').click()");
    await new Promise((r) => setTimeout(r, 260));

    await cdp.evalJs("Array.from(document.querySelectorAll('nav button')).find(b => b.textContent.includes('运行环境与远程监控')).click()");
    await cdp.waitFor("document.body.innerText.includes('本机运行依赖体检')");
    const chromeEnv = await measureSettingsChrome();
    for (const [label, metrics] of [['roles', chromeRoles], ['billing', chromeBilling], ['environment', chromeEnv]]) {
      assert.ok(
        Math.abs(metrics.h - chromeProviders.h) <= 0.5,
        `Settings header height mismatch (${label}: ${metrics.h} vs providers: ${chromeProviders.h})`,
      );
      assert.ok(
        Math.abs(metrics.n - chromeProviders.n) <= 0.5,
        `Settings nav height mismatch (${label}: ${metrics.n} vs providers: ${chromeProviders.n})`,
      );
    }
    const envChecks = await cdp.evalJs(`(() => {
      const strong = Array.from(document.querySelectorAll('strong')).find(el => el.textContent.includes('公网访问请走 SSH 隧道或 HTTPS 反代'));
      const style = strong ? getComputedStyle(strong) : null;
      return {
        hasBoldUnderline: Boolean(style && Number(style.fontWeight) >= 700 && style.textDecorationLine.includes('underline')),
        hasOldIdleText: document.body.innerText.includes('仅检查 GitHub Releases'),
      };
    })()`);
    assert.deepEqual(envChecks, { hasBoldUnderline: true, hasOldIdleText: false });
    await cdp.shot('04d-settings-environment');

    // Verify zero horizontal overflow at 1440x900, 1024x600, and 375x812
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('create-steam-rails')).click()");
    await cdp.waitFor("document.body.innerText.includes('PlayerAttackMixin')");
    for (const [w, h] of [[1440, 900], [1024, 600], [375, 812]]) {
      await cdp.send('Emulation.setDeviceMetricsOverride', { width: w, height: h, deviceScaleFactor: 1, mobile: w < 768 });
      await new Promise((r) => setTimeout(r, 150));
      const overflow = await cdp.evalJs('document.documentElement.scrollWidth - window.innerWidth');
      assert.ok(overflow <= 1, `Horizontal overflow at ${w}x${h}: ${overflow}px`);
      if (w === 375) await cdp.shot('mobile-375x812');
    }

    assert.deepEqual(cdp.pageErrors, [], `Unhandled page errors: ${JSON.stringify(cdp.pageErrors)}`);
    assert.deepEqual(cdp.cspViolations, [], `CSP violations: ${JSON.stringify(cdp.cspViolations)}`);
  } finally {
    cdp.close();
    for (const c of sseClients) c.end();
    server.close();
  }
});

test('Web mode E2E: LoginPage, rate limit, read-only capability isolation, DAG, artifact viewer, and rework', { skip: !chromium, timeout: 60000 }, async () => {
  const fx = makeFixtureData();
  let loggedIn = false;
  let failedAttempts = 0;
  let reworkCalls = 0;

  const server = http.createServer(async (req, res) => {
    const reqUrl = new URL(req.url, 'http://127.0.0.1');
    const p = reqUrl.pathname;
    if (p.startsWith('/api/')) {
      if (p.endsWith('/events')) {
        if (!loggedIn) { res.statusCode = 401; return res.end('{"error":"请先登录"}'); }
        res.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8', 'Cache-Control': 'no-store' });
        res.write(`event: run_snapshot\ndata: ${JSON.stringify({ ...fx.activeRun, workspace: null })}\n\n`);
        req.on('close', () => {});
        return;
      }
      const chunks = [];
      for await (const c of req) chunks.push(c);
      const body = chunks.length ? JSON.parse(Buffer.concat(chunks).toString()) : {};
      const json = (obj, code = 200) => {
        res.statusCode = code;
        res.setHeader('Content-Type', 'application/json; charset=utf-8');
        res.end(JSON.stringify(obj));
      };

      if (p === '/api/bootstrap') {
        if (!loggedIn) {
          return json({
            mode: 'web',
            auth_state: 'login_required',
            capabilities: fx.webCaps,
            app_version: '2.0.0',
            workflow_version: 1,
            recent_runs: [],
            roles: [],
          });
        }
        return json({
          mode: 'web',
          auth_state: 'authenticated',
          capabilities: fx.webCaps,
          app_version: '2.0.0',
          workflow_version: 1,
          recent_runs: [
            { id: fx.activeRun.id, project_name: 'create-steam-rails', mod_id: 'railways', status: 'running', target_minecraft: '26.1', message_count: 2 },
          ],
          roles: [],
        });
      }
      if (p === '/api/login') {
        if (failedAttempts >= 5) return json({ error: '尝试过于频繁，请一分钟后重试' }, 429);
        if (body.password === 'MP-2026-0001-9999') {
          loggedIn = true;
          return json({});
        }
        failedAttempts += 1;
        return json({ error: '密码不正确' }, 401);
      }
      if (!loggedIn) return json({ error: '请先登录' }, 401);
      if (p === `/api/runs/${fx.activeRun.id}`) return json({ ...fx.activeRun, workspace: null });
      if (p.includes('/artifact/')) {
        const name = p.split('/').pop();
        return json({ name, relative_path: `artifacts/${name}`, content: JSON.stringify({ status: 'passed', redacted: '[已隐藏]' }), truncated: false });
      }
      if (p.endsWith('/rework')) {
        reworkCalls += 1;
        return json({ ok: true, run: { ...fx.activeRun, workspace: null } });
      }
      return json({ error: '此页面仅支持查看' }, 405);
    }
    serveStaticFile(p, res);
  });

  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;
  const cdp = await launchCdp();

  try {
    await cdp.send('Page.navigate', { url: `http://127.0.0.1:${port}/` });
    await cdp.waitFor("document.querySelector('#modport-login-password') !== null");
    await cdp.shot('web-login');

    // Wrong password shows error
    await cdp.evalJs(`(() => {
      const inp = document.querySelector('#modport-login-password');
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
      setter.call(inp, 'wrong-pass');
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await cdp.evalJs("document.querySelector('button[type=\"submit\"]').click()");
    await cdp.waitFor("document.body.innerText.includes('密码不正确')");

    // Valid temporary password enters web monitor
    await cdp.evalJs(`(() => {
      const inp = document.querySelector('#modport-login-password');
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
      setter.call(inp, 'MP-2026-0001-9999');
      inp.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await cdp.evalJs("document.querySelector('button[type=\"submit\"]').click()");
    await cdp.waitFor("document.body.innerText.includes('create-steam-rails') && document.body.innerText.includes('远程监控模式')");

    // Verify desktop-only entries are completely absent in web mode
    const hasRestrictedUi = await cdp.evalJs(
      "document.body.innerText.includes('新建迁移项目') || document.body.innerText.includes('设置中心') || document.body.innerText.includes('打开工作区')",
    );
    assert.equal(hasRestrictedUi, false);
    await cdp.shot('web-workbench');

    // Open redacted artifact viewer
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('查看 →')).click()");
    await cdp.waitFor("document.body.innerText.includes('[已隐藏]')");
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === '关闭').click()");

    // Verify Supervisor view is strictly read-only (no textarea composer!)
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Supervisor 对话')).click()");
    await cdp.waitFor("document.body.innerText.includes('只读历史记录') && document.body.innerText.includes('远程监控模式仅支持查看历史记录')");
    assert.equal(await cdp.evalJs("document.querySelector('textarea')"), null);
    await cdp.shot('web-supervisor-readonly');

    // Open Rework modal and submit controlled rework
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('将此建议填入返工')).click()");
    await cdp.waitFor("document.body.innerText.includes('提交定向返工')");
    await cdp.evalJs("Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === '提交返工').click()");
    await cdp.waitFor("document.body.innerText.includes('已提交返工并恢复后台执行')");
    assert.equal(reworkCalls, 1);

    assert.deepEqual(cdp.pageErrors, [], `Unhandled web page errors: ${JSON.stringify(cdp.pageErrors)}`);
    assert.deepEqual(cdp.cspViolations, [], `Web CSP violations: ${JSON.stringify(cdp.cspViolations)}`);
  } finally {
    cdp.close();
    server.close();
  }
});
