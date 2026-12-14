import z from '@deepseek-ai/schemastery'
import { defineTool as rawDefineTool } from '@deepseek-ai/dsh-tools'

/**
 * Android 测试工具层的原生 tool 封装。
 *
 * ## 为什么要有这个插件
 *
 * 原来 AI 靠 shell 调用工具层脚本：
 *
 *     & "D:\...\python.exe" "D:\...\act.py" tap --x 100 --y 200 --via "rid=btn_ok"
 *
 * 在 Windows PowerShell 5.1 上有三个坑（实测 14 个会话全部踩到）：
 *
 *   ① 引号包裹的 exe 必须加 `&`，否则报 `Unexpected token`
 *   ② 中文长文本里的 `“ ”` 被当成字符串定界符，参数被截断
 *   ③ 子脚本 print 中文时按 GBK 编码，直接 UnicodeEncodeError 崩
 *
 * 每个坑都要多一轮试错。**根因是「把 shell 当 API 用」。**
 *
 * 注册成原生 tool 之后，参数以结构化 JSON 传入，不走任何命令行解析：
 *
 *     android_env()
 *     android_act({ action: "tap", x: 100, y: 200, via: "rid=btn_ok" })
 *
 * ## 实现方式
 *
 * 每个工具都是「用工具层的 venv 跑一个 Python 脚本，收回 stdout 的 JSON」。
 * 不重写业务逻辑 —— 工具层仍然是唯一真相，这里只换掉调用通道。
 *
 * shell 服务用法（`ctx.shell`）：
 *   1. `resolve(request)` -> spec   （补默认值、封顶）
 *   2. `execute(spec)` -> handle    （已经 spawn）
 *   3. `await handle.result()`      （等它跑完，拿 stdout/stderr/exitCode）
 * 只 `execute` 不 `await result()` 就是后台跑；这里全都要等结果。
 */

/** 插件名（Loader 用；同一 profile 内唯一）。 */
export const name = 'android-tools'

/**
 * 声明要用哪些服务。
 *
 * ⚠️ 缺这个会加载失败：
 *      android-tools: Error: cannot get property "tools" without inject
 *    Cordis 的规则是：**用到 ctx.xxx 就必须在 inject 里声明 xxx**，
 *    否则访问属性时直接抛错（不是返回 undefined）。
 */
export const inject = ['tools', 'shell']

/**
 * 配置 schema。
 *
 * ⚠️ 必须是 **schemastery 对象**（`z.object(...)`），不能是普通 JSON Schema。
 *    用普通对象会加载失败：
 *      TypeError: Cannot read properties of undefined (reading 'validate')
 *    Loader 会对它调 `.validate()`，那是 schemastery 的方法。
 */
export const Config = z.object({
  enabledTools: z
    .array(z.string())
    .description(
      '只注册这些工具（按名字，如 android_env）。**留空 = 全部注册**。' +
        '主 Agent 的 preset 只开 android_env / android_read_file：' +
        'act / observe / state 等动屏幕的工具不给它，否则它的动作会在不带 handle ' +
        '时记进执行者的会话。',
    )
    .default([]),
  target: z
    .string()
    .description(
      '工具层根目录（含 .venv / tools / assets / storage），如 D:\\dsh\\android-ai-test',
    ),
  timeoutMs: z
    .number()
    .description('单次工具调用超时毫秒，默认 300000（5 分钟）')
    .default(300_000),
})

/**
 * defineTool 的薄包装：记下每个工具的名字，供 `enabledTools` 过滤用。
 * （不依赖 defineTool 返回值的内部形状，只用 WeakMap 反查。）
 */
const toolNames = new WeakMap()
function defineTool(def) {
  const tool = rawDefineTool(def)
  if (tool && typeof tool === 'object') toolNames.set(tool, def?.name)
  return tool
}

/**
 * 按 `enabledTools` 过滤后再注册。allow 为空 = 全部注册（保持老行为）。
 * 返回被跳过的工具名，便于测试 / 日志。
 */
export function makeRegister(ctx, enabledTools) {
  const allow = Array.isArray(enabledTools) && enabledTools.length
    ? new Set(enabledTools.map(String))
    : null
  const skipped = []
  const register = (tool) => {
    const name = toolNames.get(tool)
    if (allow && !allow.has(name)) {
      skipped.push(name)
      return undefined
    }
    return ctx.tools.register(tool)
  }
  register.skipped = skipped
  return register
}

/** 把 stdout 里的 JSON 抠出来（脚本可能在前面打了日志行）。 */
function extractJson(text) {
  const trimmed = (text ?? '').trim()
  if (!trimmed) return null
  try {
    return JSON.parse(trimmed)
  } catch {
    // 不是整体 JSON，往下逐字符找起点
  }
  for (let i = 0; i < trimmed.length; i += 1) {
    if (trimmed[i] !== '{') continue
    try {
      return JSON.parse(trimmed.slice(i))
    } catch {
      // 继续试下一个 `{`
    }
  }
  return null
}

/** 把参数数组拼成一条命令行（每个参数单独加引号并转义内部引号）。 */
function toCommandLine(argv) {
  return argv
    .map((a) => {
      const s = String(a)
      if (s === '') return '""'
      if (!/[\s"&|<>^()]/.test(s)) return s
      return `"${s.replace(/"/g, '\\"')}"`
    })
    .join(' ')
}

/**
 * 按平台拼命令行。
 *
 * ★ 为什么不能只用上面那个：shell 服务在 POSIX 上把 command 交给 `sh -c` 执行。
 *   Windows 的引号规则套过来，`/a/b c/.venv/bin/python` 会变成
 *   字面量字符串 `"/a/b c/.venv/bin/python"` 而被 sh 当成「命令的第一个词」，
 *   报 `command not found`。POSIX 一律用单引号包 (单引号内无转义，最安全)。
 */
function buildCommandLine(argv) {
  if (process.platform === 'win32') return toCommandLine(argv)
  return argv
    .map((a) => {
      const s = String(a)
      if (s === '') return "''"
      if (!/[\s"'&|<>()$`\\!*?;~#^]/.test(s)) return s
      return `'${s.replace(/'/g, `'\\''`)}'`
    })
    .join(' ')
}

/** 各平台的 venv 解释器相对位置。 */
function venvPython(target) {
  if (process.platform === 'win32') return `${target}\\.venv\\Scripts\\python.exe`
  return `${target}/.venv/bin/python`
}

export function apply(ctx, config = {}) {
  const register = makeRegister(ctx, config.enabledTools)
  const target = config.target
  const timeoutMs = Number(config.timeoutMs ?? 300_000)

  /**
   * 跑一个工具层脚本，返回解析后的 JSON。
   *
   * 解释器固定用 `<target>/.venv/Scripts/python.exe` —— 不用 PATH 里的
   * python（那上面没装 uiautomator2，会 ImportError）。
   *
   * ## 参数怎么传：stdin 传 JSON，不走命令行
   *
   * 2026-10-28 踩到的坑：`android_read_file(section='坑-…的两种"空"')`
   * 报 `usage: read_file.py`。查下来是参数里带**双引号**时：
   *
   *   toCommandLine 用 POSIX 规则把 " 转义成 \"，
   *   但 Windows cmd **不认 \" 这个转义**，把引号当结束符，
   *   于是 Python 收到的是 `"坑-…的两种\"` 被拆成两段 -> argparse 报错。
   *
   * 试过改成 `""` 双写，cmd 会把两个引号都当字面量传进去，也不对。
   *
   * 所以：**参数走 stdin 的 JSON，命令行只留脚本路径**。
   * 这样空格、引号、`&`、`|`、`%`、中文、emoji 全部安全 ——
   * 因为这些字符根本没进入命令行解析。
   *
   * 脚本侧约定（read_file.py 已实现）：
   *   命令行带 `--stdin-json` 时，从 stdin 读一个 JSON 对象当参数。
   */
  const runTool = async (script, args, exec) => {
    if (!target) {
      return {
        ok: false,
        error:
          'android-tools: config.target 未配置（应指向 toolkit 目录）。运行 python3 install.py --wire，或在 cordis.patch.yml 里把 target 改成本机 toolkit 路径后重启 harness',
      }
    }
    const py = venvPython(target)
    // 只有这两个路径进命令行 —— 它们由 config 和常量决定，不含用户输入
    const sep = process.platform === 'win32' ? '\\' : '/'
    const argv = [py, `${target}${sep}tools${sep}${script}`, '--stdin-json']
    const stdinPayload = JSON.stringify({ args })

    // 所有工具层脚本都要求 UTF-8 输出；显式给，别靠继承
    const request = {
      command: buildCommandLine(argv),
      workdir: target,
      timeoutMs,
      onExpiry: 'kill',
      env: {
        PYTHONIOENCODING: 'utf-8',
        PYTHONUTF8: '1',
      },
      stdin: stdinPayload,
      signal: exec?.signal,
      // ★ 必须显式给 sandboxPolicy，否则 shell 服务按默认 workspace-write 处理，
      //   而本机的 Windows ACL sandbox backend 起不来，直接拒绝执行：
      //     sandbox mode "workspace-write" is requested but no sandbox backend
      //     is usable on this host ... Runner failure: windows-acl-run
      //
      //   测试工具要连 adb、读写 <target>\storage，本质上是「不受限」的操作；
      //   这里声明 danger-full-access 表示“我知道自己在跑什么，别拦”。
      //   当前会话的 DSH 文件策略也是 danger-full-access，两者一致。
      sandboxPolicy: {
        mode: 'danger-full-access',
        workspaceRoot: target,
      },
    }

    try {
      const spec = ctx.shell.resolve(request)
      const handle = await ctx.shell.execute(spec)
      const res = await handle.result()
      const out = res?.stdout?.text ?? ''
      const err = res?.stderr?.text ?? ''
      const parsed = extractJson(out)
      if (parsed) return parsed
      // 不是 JSON 也没关系 —— 有些脚本（env.py）输出人读文本。
      // 只要退出码 0 而且有输出，就当成功原样返回，别报成 error。
      if ((res?.exitCode ?? 0) === 0 && out.trim()) {
        return { ok: true, output: out }
      }
      return {
        ok: false,
        error: (err || out || '(no output)').slice(0, 2000),
        exit_code: res?.exitCode ?? null,
      }
    } catch (e) {
      return { ok: false, error: `执行失败: ${e?.message ?? e}` }
    }
  }

  register(
    defineTool({
      name: 'android_env',
      description:
        'Android 测试工具层环境探测：返回 platform / shell / storage 路径、依赖是否装好（deps_ok）、以及设备 serial 与输入法是否就绪（device.ime_ok）。开工第一条就调它，确认产物落点和命令环境。'
        + '录屏链路在 recording 里：recording.available=false 表示缺 scrcpy / ffprobe。录屏是可选证据，用例照跑、结论照判，把 recording.install 给用户即可 —— 不要自己安装，也不要因此停止测试。',
      parameters: {},
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            platform: { type: 'string' },
            shell: { type: 'string' },
            storage_dir: { type: 'string' },
            deps_ok: { type: 'string' },
            device: { type: 'object', additionalProperties: true },
            recording: { type: 'object', additionalProperties: true },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(_args, exec) {
        // --json 必须显式传：env.py 只有看到它才输出结构化 JSON，
        // 否则打人类可读文本，主 Agent 拿不到 device.ime_ok。
        return runTool('env.py', ['--json'], exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_act',
      description:
        '在真机上执行一个动作（tap / longclick / input / swipe / drag / multi_stage_swipe / back / home / recents / key），结束后返回截图、UI 树、Toast 和 next 等信息。next 只是可点清单，判断某个东西在不在要看 nodes/texts。参数是结构化 JSON，不走 shell 解析。\n'+
        'multi_stage_swipe 用于执行单手指的复杂滑动，支持连续转向、在起点或途中停留。工具自动按下和松手，执行结束后取证，中途不取证。\n'+
        'drag 会先执行长按，然后保持手指按压状态开始移动；drag 的 dur 参数仅表示移动时长，不包含长按时间。\n',
      parameters: {
        action: {
          type: 'string',
          required: true,
          enum: ['tap', 'longclick', 'input', 'swipe', 'drag', 'multi_stage_swipe', 'back', 'home', 'recents', 'key'],
          description: '动作类型',
        },
        start: {
          type: 'string',
          description: '仅 multi_stage_swipe 必填：起点整数像素坐标，形如 300,1200。自动在此按下，所有阶段结束才松手。',
        },
        stages: {
          type: 'array',
          description: '仅 multi_stage_swipe 必填：按顺序执行 move/hold。move 从当前位置移到 to；hold 原地保持按住。每段必须填写正整数 dur（毫秒），无默认值。例：[{"type":"hold","dur":700},{"type":"move","to":"800,1200","dur":500}]。全程不抬手、不采集过程画面。',
          items: {
            type: 'object',
            additionalProperties: false,
            properties: {
              type: { type: 'string', required: true, enum: ['move', 'hold'], description: 'move 移动，hold 保持按住' },
              to: { type: 'string', description: 'move 必填，hold 禁用；终点整数像素坐标 x,y' },
              dur: { type: 'integer', required: true, description: '本阶段目标耗时，正整数毫秒（≥1），必填' },
            },
          },
        },
        x: { type: 'number', description: 'tap/longclick/input 的 x 坐标' },
        y: { type: 'number', description: 'tap/longclick/input 的 y 坐标' },
        via: {
          type: 'string',
          description:
            '落点依据，形如 rid=btn_ok / text=完成 / desc=关闭。会写进证据，事后可追',
        },
        why: { type: 'string', description: '为什么做这个动作（进时间轴）' },
        name: { type: 'string', description: '证据名，如 case176/step03' },
        expect: {
          type: 'string',
          description:
            '检查点：这一步应落在哪。形如 activity=XxxActivity 或 rid=xxx。只在已知落点时写，别凭记忆猜',
        },
        text: {
          type: 'string',
          description:
            'input 动作要输入的文字。传空字符串 "" = 清空输入框（默认覆盖式输入，不需要先删）',
        },
        from: { type: 'string', description: 'swipe/drag 的起点，形如 540,2000' },
        to: { type: 'string', description: 'swipe/drag 的终点，形如 540,800' },
        dur: { type: 'number', description: 'swipe/drag 的滑动时长，单位为毫秒' },
        repeat: {
          type: 'number',
          description: '重复次数（仅 tap），用于滚轮连点',
        },
        gap: {
          type: 'number',
          description: 'repeat 时每次间隔毫秒，默认 120',
        },
        code: { type: 'string', description: 'key 动作的 keyevent 码' },
        append: {
          type: 'boolean',
          description: 'input 时追加到已有内容，而不是覆盖（默认覆盖）',
        },
        settle: {
          type: 'number',
          description:
            '动作后稳定等待毫秒数，默认 500。异步渲染页（联网解析等）可加大',
        },
        permAction: {
          type: 'string',
          enum: ['grant', 'deny'],
          description:
            '声明权限意图（仅测「拒绝」路径时用）：不写默认点同意。写 deny 后，点击触发的权限框会被点「不允许」',
        },
        perm: {
          type: 'string',
          description: '配合 permAction 的权限类型标记，如 media_images / camera',
        },
        handle: { type: 'string', description: '会话归属句柄：session.py start 返回的 sid。带上它，证据与事件只认这个会话；句柄失效直接报错、不碰设备' },
        serial: { type: 'string', description: '设备 serial' },
        full: {
          type: 'boolean',
          description: '返回全量 nodes（默认只给精简可点清单 next）',
        },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            activity: { type: 'string' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        if (args.action === 'multi_stage_swipe') {
          const allowed = new Set(['action', 'start', 'stages', 'via', 'why', 'name', 'expect', 'settle', 'serial', 'full', 'handle'])
          const mixed = Object.keys(args).filter((key) => !allowed.has(key))
          if (typeof args.start !== 'string' || !Array.isArray(args.stages) || !args.stages.length || mixed.length) {
            return { ok: false, rejected: true, execution_state: 'not_executed',
              error: mixed.length ? `multi_stage_swipe 不接受顶层参数: ${mixed.join(', ')}`
                : 'multi_stage_swipe 必须提供 start="x,y" 和非空 stages 数组' }
          }
          // ★ 参数合法性校验：
          //     · move 必须带 to，hold 不许带 to
          //     · dur 必须是 ≥1 的整数
          const badStage = args.stages.findIndex((stage) => {
            if (stage === null || typeof stage !== 'object' || Array.isArray(stage)) return true
            if (!Number.isInteger(stage.dur) || stage.dur < 1) return true
            if (stage.type === 'move') return typeof stage.to !== 'string' || stage.to === ''
            if (stage.type === 'hold') return stage.to !== undefined
            return true
          })
          if (badStage >= 0) {
            return { ok: false, rejected: true, execution_state: 'not_executed',
              error: `multi_stage_swipe stages[${badStage}] 不合法：move 必须带 to，hold 不许带 to，dur 必须是 ≥1 的整数` }
          }
        }

        const rest = [String(args.action || '')]
        if (args.action === 'multi_stage_swipe') {
          rest.push('--start', args.start, '--stages', JSON.stringify(args.stages))
        }
        const push = (flag, value) => {
          if (value !== undefined && value !== null && value !== '') {
            rest.push(flag, String(value))
          }
        }
        push('--x', args.x)
        push('--y', args.y)
        push('--via', args.via)
        push('--why', args.why)
        push('--name', args.name)
        push('--handle', args.handle)
        push('--expect', args.expect)
        // ★ text 不能走 push：空字符串是「清空输入框」的合法语义，
        //   而 push 会把空串当成「没传」丢掉。文本走 stdin 的 JSON argv，
        //   空串不会经过 cmd.exe 解析，原样到 argparse 手里。
        if (args.text !== undefined && args.text !== null) {
          rest.push('--text', String(args.text))
        }
        push('--from', args.from)
        push('--to', args.to)
        push('--dur', args.dur)
        push('--repeat', args.repeat)
        push('--gap', args.gap)
        push('--code', args.code)
        push('--settle', args.settle)
        push('--perm-action', args.permAction)
        push('--perm', args.perm)
        push('--serial', args.serial)
        if (args.append === true) rest.push('--append')
        if (args.full === true) rest.push('--full')
        return runTool('act.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_observe',
      description:
        '看当前屏幕：返回前台包/activity、可点清单（next）、UI 树（nodes）、不可点文字（texts）。不需要设备动作时用它。\n' +
        '注意：next 只含可点控件，**不能拿 next 里没有断定某个字段/图标/功能不存在** —— 判断存在性看 texts 与 nodes；' +
        'texts_more>0 说明还有文字没给全，要看全就 full=true；看系统界面（状态栏/通知栏/桌面）加 noFilter=true。',
      parameters: {
        handle: { type: 'string', description: '会话归属句柄：session.py start 返回的 sid。带上它，证据与事件只认这个会话；句柄失效直接报错、不碰设备' },
        serial: { type: 'string', description: '设备 serial' },
        name: { type: 'string', description: '证据名' },
        noFilter: {
          type: 'boolean',
          description:
            '不过滤系统界面节点（默认只保留当前前台包的节点）。要看状态栏/通知栏/系统弹窗时用',
        },
        full: { type: 'boolean', description: '返回全量 nodes' },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            activity: { type: 'string' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const rest = []
        if (args.serial) rest.push('--serial', String(args.serial))
        if (args.name) rest.push('--name', String(args.name))
        if (args.handle) rest.push('--handle', String(args.handle))
        if (args.noFilter === true) rest.push('--no-filter')
        if (args.full === true) rest.push('--full')
        return runTool('observe.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_read_file',
      description:
        '读知识卡 / 用例文件（UTF-8，永不乱码）。**强烈建议用 card 参数**：按包名搜该应用的知识卡（坑与行为规律）。也可以用 path 读单个文件：默认给章节目录，query 做自然语言检索，section 按章节读，grep 精确匹配，offset/limit 按行读。',
      parameters: {
        card: {
          type: 'string',
          description:
            '应用包名，如 com.zui.calendar。**推荐用法**：直接搜 assets/knowledge/<包名>.md（知识卡），不用记文件路径',
        },
        path: {
          type: 'string',
          description:
            '单个文件路径（给了 card 就不用它）。相对路径按工具层根目录解析，如 assets/knowledge/com.zui.calendar.md',
        },
        query: {
          type: 'string',
          description:
            '自然语言问题，如「怎么在课程表里加一节课」。自动做分词 + 同义词扩展 + 标题加权；匹配不到会返回完整目录',
        },
        section: {
          type: 'array',
          items: { type: 'string' },
          description:
            '章节名（可以是部分匹配），只读这几节，如 ["课程表空状态", "新建日程"]。**数组，一次可传多节**；只读一节也传数组',
        },
        grep: {
          type: 'string',
          description: '精确子串匹配（找 rid / 文案），返回命中行及上下文',
        },
        offset: { type: 'number', description: '从第几行开始（1-based）' },
        limit: { type: 'number', description: '读几行，默认 120' },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            mode: { type: 'string' },
            content: { type: 'string' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const rest = []
        const push = (flag, value) => {
          if (value !== undefined && value !== null && value !== '') {
            rest.push(flag, String(value))
          }
        }
        push('--card', args.card)
        push('--path', args.path)
        push('--query', args.query)
        // section 是数组：argparse 侧 --section 是 action="append"，所以要重复传
        if (Array.isArray(args.section)) {
          for (const s of args.section) {
            if (s !== undefined && s !== null && s !== '') {
              rest.push('--section', String(s))
            }
          }
        } else if (args.section) {
          rest.push('--section', String(args.section))
        }
        push('--grep', args.grep)
        push('--offset', args.offset)
        push('--limit', args.limit)
        return runTool('read_file.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_read',
      description:
        '对当前屏幕截图做 OCR，返回文字及其坐标（center 可直接当作 android_act 的 x/y）。用于读 toast、Canvas 自绘控件这类 UI 树拿不到的文字。',
      parameters: {
        handle: { type: 'string', description: '会话归属句柄：session.py start 返回的 sid。带上它，证据与事件只认这个会话；句柄失效直接报错、不碰设备' },
        serial: { type: 'string', description: '设备 serial' },
        name: { type: 'string', description: '证据名' },
        image: {
          type: 'string',
          description: '指定已存在的截图路径（不给则现截一张）',
        },
        region: {
          type: 'string',
          description: '只保留某矩形内的文字，形如 x1,y1,x2,y2',
        },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const rest = []
        if (args.serial) rest.push('--serial', String(args.serial))
        if (args.name) rest.push('--name', String(args.name))
        if (args.handle) rest.push('--handle', String(args.handle))
        if (args.image) rest.push('--image', String(args.image))
        if (args.region) rest.push('--region', String(args.region))
        return runTool('read.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_vision',
      description:
        '问视觉模型看图（OpenAI 兼容通道）。**用于 OCR 认不出来的东西**：图标（加号/删除/对勾）、颜色、置灰、布局、控件朝向。问「上面写了什么字」请用 android_read（OCR 更快更准）；问「有没有加号/是不是红色」必须用这个 —— **OCR 只认文字，认不了图标**（实测：一张明明有加号的截图，OCR 输出 40 行文字一个 + 都没有）。',
      parameters: {
        image: {
          type: 'string',
          required: true,
          description:
            '图片路径。相对路径按工具层根目录解析，如 storage/evidence/case176/step03/shot.png',
        },
        prompt: {
          type: 'string',
          required: true,
          description:
            '问题。**要具体、可判**，如「第一个小节格子里有没有加号图标？答有/没有」「这个按钮是不是灰色不可点？」',
        },
        max_tokens: {
          type: 'number',
          description: '回答长度上限，默认 2000（这类模型 reasoning 开销大，给小了会返回空回答）',
        },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            text: { type: 'string' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const rest = [
          '--image', String(args.image || ''),
          '--prompt', String(args.prompt || ''),
        ]
        if (args.max_tokens) {
          rest.push('--max-tokens', String(args.max_tokens))
        }
        return runTool('vision.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_layout_check',
      description:
        '视图树堆叠检测（确定性坐标事实，非 AI 判定）：对证据目录里的 dump.xml 做叶子节点两两配对，返回谁压谁、压多少（IoU/包含比、bounds），按严重度排序，双可点互压最前。结论或 finding 涉及「重叠/遮挡/截断/错位/挤压/布局/自适应」时，下结论前先调它拿坐标事实，再结合截图做语义判定。**只有双可点控件堆叠才构成 FAIL 强信号**（strict，1px 相交即报）；文字/文本堆叠暂不作为 FAIL 标准，仅按 IoU 阈值呈现坐标事实供参考。分析目标自动对准当前会话登记的被测 App，不用传包名。返回 tree_blind=true 表示目标包节点不在视图树（浮窗/分屏机型盲区），本结果不可信，改走 android_vision 看截图。每次调用自动回填 layout_check.json（latest + runs 历史）供复核；**命中时返回 boxes_image=问题现场截图（命中处已画红框+编号）**，把它传给 android_vision 做重点核对并扫全屏。两者只做记录与可视化，不参与判定。',
      parameters: {
        evidence: {
          type: 'string',
          description:
            '证据目录路径（内含 dump.xml + meta.json），如 storage/run_history/<会话>/evidence/<case>/<step>。与 xml 二选一，推荐用目录',
        },
        xml: {
          type: 'string',
          description: 'dump.xml 路径（与 evidence 二选一）',
        },
        package: {
          type: 'string',
          description:
            '可选。覆盖过滤包名（默认自动：会话登记的被测包 > 证据 meta.json 的 focus 包）。查其它窗口时才传',
        },
        iou: { type: 'number', description: '非语义叶子的 IoU 阈值，默认 0.3（strict 对不受此限：1px 相交即报）' },
        contain: { type: 'number', description: '被吞面积比阈值，默认 0.8' },
        max: { type: 'number', description: '最多返回条数，默认 10（按严重度截断）' },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            scanned: { type: 'number' },
            count: { type: 'number' },
            strict_count: { type: 'number' },
            overlaps: { type: 'array' },
            package: { type: 'string' },
            pkg_found: { type: 'boolean' },
            tree_blind: { type: 'boolean' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const rest = []
        if (args.evidence) rest.push('--evidence', String(args.evidence))
        if (args.xml) rest.push('--xml', String(args.xml))
        if (args.package) rest.push('--package', String(args.package))
        if (args.iou != null) rest.push('--iou', String(args.iou))
        if (args.contain != null) rest.push('--contain', String(args.contain))
        if (args.max != null) rest.push('--max', String(args.max))
        return runTool('layout_check.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_perm',
      description:
        '查询 / 授予 / 撤销 App 的运行时权限（走 adb，不经过界面弹窗）。**只在必要时用**：用例明确要测某个需要权限的功能、而权限还没授予时，先查一次再决定；或需要复现「权限没给」的场景时撤销权限。日常点击触发的权限弹窗由 android_act 自动处理，不用管。',
      parameters: {
        package: {
          type: 'string',
          required: true,
          description: '被测 App 的包名，如 com.zui.calendar',
        },
        grant: {
          type: 'string',
          description:
            '要授予的权限，逗号分隔。短名就行，如 "READ_CALENDAR,POST_NOTIFICATIONS"，会自动补 android.permission. 前缀',
        },
        revoke: {
          type: 'string',
          description:
            '要撤销的权限，逗号分隔（测「拒绝路径」时用）。短名同样会自动补前缀',
        },
        handle: { type: 'string', description: '会话归属句柄：session.py start 返回的 sid。授/撤权限是设备写操作，带上它才会归到执行者自己的会话；查询可不带' },
        serial: { type: 'string', description: '设备 serial；只有一台设备时可省略' },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            runtime_permissions: { type: 'array' },
            granted_count: { type: 'number' },
            total_count: { type: 'number' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const rest = ['--package', String(args.package || ''), '--json']
        if (args.grant) rest.push('--grant', String(args.grant))
        if (args.revoke) rest.push('--revoke', String(args.revoke))
        if (args.serial) rest.push('--serial', String(args.serial))
        if (args.handle) rest.push('--handle', String(args.handle))
        return runTool('perm_tool.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_state',
      description:
        '通过命令查询或设定系统的状态。\n' +
        'clear / start / stop / grant / revoke 这些修改状态的动作只在用例明确要求时使用。查看系统输入法、软键盘的整体状态用 input_method_status。日常权限弹窗由 android_act 自动处理，权限查询由 android_perm 处理。\n' +
        'input_method_status 返回 input_method_shown（是否弹出）、current_input_method（输入法组件）、focused_view（焦点输入框或 null）和 hint。',
      parameters: {
        action: {
          type: 'string',
          required: true,
          enum: ['input_method_status', 'clear', 'start', 'stop', 'grant', 'revoke'],
          description:
            'input_method_status 查看系统输入法、软键盘的整体状态；clear 清空应用数据；start 启动应用；stop 关闭应用；grant 授予应用权限；revoke 收回应用权限；',
        },
        package: {
          type: 'string',
          description:
            '目标 App 的包名，如 com.zui.calendar。当命令是针对具体的某个 App 时需要传。其他情况下，例如当 action = input_method_status 时不用传。',
        },
        perm: {
          type: 'string',
          description:
            'grant/revoke 用。短名（camera/location/coarse_location/mic/contacts/storage/media_images/notifications）或 android.permission.XXX 全名',
        },
        activity: {
          type: 'string',
          description:
            'start 用，可选的相对 activity 名，如 .MainActivity',
        },
        handle: {
          type: 'string',
          description:
            '会话归属句柄：session.py start 返回的 sid。带上它，证据与事件只认这个会话；句柄失效直接报错、不碰设备',
        },
        serial: { type: 'string', description: '设备 serial' },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            hint: { type: 'string' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const rest = [String(args.action ?? '')]

        if (args.serial) rest.push('--serial', String(args.serial))
        if (args.handle) rest.push('--handle', String(args.handle))

        if (args.package) rest.push('--package', String(args.package))
        if (args.perm) rest.push('--perm', String(args.perm))
        if (args.activity) rest.push('--activity', String(args.activity))

        return runTool('state.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_gesture',
      description:
        '执行由开发者预先实现的精细系统手势。细微的操作偏差可能触发不同的系统行为，因此由工具统一完成预设手势。' +
        'Agent 负责按用例意图选择 action，已有预设不自行设计或调节轨迹，也不要用 android_act 的 swipe / multi_stage_swipe 拼接替代。当前支持底部上划唤起任务栏、进入最近任务、回桌面，以及底部左滑/右滑切换相邻应用。' +
        'show_taskbar=底部上划唤起任务栏；recents=底部上划停留进入最近任务；home=底部上划回桌面；switch_app_left / switch_app_right=底部左滑 / 右滑切换相邻应用。左右表示手指方向，实际切到哪个应用需结合本次截图和前台信息确认。show_taskbar 和两个 switch_app 动作要求前台有应用。' +
        '当用例明确要求通过真实触摸执行上述手势时调用；只需回桌面或进入最近任务时，优先用 android_act(action="home"/"recents")；通知栏、快捷设置等系统操作用 android_system；普通页面滑动用 android_act。' +
        '对于尚未支持的精细系统手势，只能由执行 Agent 通过 android_act 临时编排轨迹，开发者会在将来补充预设。' +
        '本工具每次调用结束后会返回截图、全屏节点与 next。applied=null 表示需看本次截图确认落点，不要自动重试。' +
        '注意：设备必须已启用手势导航。',
      parameters: {
        action: {
          type: 'string', required: true,
          enum: ['show_taskbar', 'recents', 'home', 'switch_app_left', 'switch_app_right'],
          description: 'show_taskbar=底部上划唤起任务栏 / recents=上划停留进入最近任务 / home=上划回桌面 / switch_app_left=底部左滑切换相邻应用 / switch_app_right=底部右滑切换相邻应用',
        },
        why: { type: 'string', description: '动作理由，记录到时间轴' },
        name: { type: 'string', description: '证据名，如 case85/step07' },
        handle: { type: 'string', description: '会话归属句柄：session.py start 返回的 sid。带上它，证据与事件只认这个会话；句柄失效直接报错、不碰设备' },
        serial: { type: 'string', description: '多设备时指定设备 serial' },
        settle: { type: 'integer', description: '动作完成后的稳定等待，非负整数毫秒，默认 500；不改变预设动作' },
        expect: { type: 'string', description: '落点检查点，如 activity=XxxActivity 或 rid=xxx' },
        full: { type: 'boolean', description: '返回全量语义节点；默认导航模式。始终保留系统和任务栏节点' },
      },
      output: {
        schema: {
          type: 'object', additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            action: { type: 'object', additionalProperties: true },
            execution_state: { type: 'string' },
            hint: { type: 'string' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const allowed = ['action', 'why', 'name', 'serial', 'settle', 'expect', 'full', 'handle']
        const unknown = Object.keys(args).filter((key) => !allowed.includes(key))
        let error
        if (unknown.length) error = 'android_gesture 不接受参数: ' + unknown.join(', ')
        else if (!['show_taskbar', 'recents', 'home', 'switch_app_left', 'switch_app_right'].includes(args.action))
          error = 'action 必须为 show_taskbar / recents / home / switch_app_left / switch_app_right'
        else if (args.settle !== undefined && (!Number.isSafeInteger(args.settle) || args.settle < 0))
          error = 'settle 必须为非负整数毫秒'
        if (error) return { ok: false, rejected: true, execution_state: 'not_executed', error }
        const rest = [args.action]
        for (const key of ['why', 'name', 'serial', 'settle', 'expect', 'handle']) {
          if (args[key] !== undefined && args[key] !== null && args[key] !== '')
            rest.push('--' + key, String(args[key]))
        }
        if (args.full === true) rest.push('--full')
        return runTool('gesture.py', rest, exec)
      },
    }),
  )

  register(
    defineTool({
      name: 'android_system',
      description:
        '系统级界面动作（通知栏 / 快捷设置 / 亮屏解锁 / 横竖屏切换）。**别再用 swipe 手势下拉通知栏**：手势要求起点贴顶、速度有讲究、坐标随分辨率变，历史上同一会话里反复"再试一次拉下通知栏"的有 9 个；系统调用本身只要 43 毫秒。一次调用内做完「打开 → 截图 → dump → 解析出通知列表」，所以比「act 下拉 + observe 看」少一次往返（约省 5 秒）。返回值里的 notifications 已按条解析好（title/texts/clickable/center），判「提醒有没有来」直接看它，不必再 observe。',
      parameters: {
        action: {
          type: 'string',
          required: true,
          enum: [
            'notifications',
            'quick_settings',
            'close_shade',
            'wake',
            'unlock',
            'rotate',
          ],
          description:
            'notifications=展开通知栏并解析通知列表 / quick_settings=展开快捷设置 / close_shade=收起面板 / wake=点亮屏幕 / unlock=点亮并上滑解锁（无密码锁屏）/ rotate=切换横竖屏，返回切换前后的宽高（配 to 用）',
        },
        close: {
          type: 'boolean',
          description:
            'notifications / quick_settings 用：证据拍完顺手收起。证据仍是「展开的样子」，收起后 next 为空（那些坐标已失效）',
        },
        to: {
          type: 'string',
          enum: ['portrait', 'landscape', 'toggle'],
          description:
            'rotate 用：切到竖屏 / 横屏 / 切到当前朝向的反面（默认 toggle）。返回 rotate.before / rotate.after 的宽高与朝向',
        },
        why: { type: 'string', description: '为什么做这个动作（进时间轴）' },
        name: { type: 'string', description: '证据名，如 case85/step07' },
        expect: {
          type: 'string',
          description:
            '检查点：这一步应落在哪。形如 activity=XxxActivity 或 rid=xxx',
        },
        settle: {
          type: 'number',
          description: '动作后稳定等待毫秒数，默认 500',
        },
        handle: { type: 'string', description: '会话归属句柄：session.py start 返回的 sid。带上它，证据与事件只认这个会话；句柄失效直接报错、不碰设备' },
        serial: { type: 'string', description: '设备 serial；只有一台设备时可省略' },
        full: {
          type: 'boolean',
          description: '返回全量 nodes（默认只给精简可点清单 next）',
        },
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean' },
            shade_open: { type: 'boolean' },
            rotate: { type: 'object', additionalProperties: true },
            notifications: { type: 'array' },
            notification_count: { type: 'number' },
            hint: { type: 'string' },
          },
        },
        render: (_a, v) => [
          { type: 'text', text: typeof v === 'string' ? v : JSON.stringify(v) },
        ],
      },
      async execute(args, exec) {
        const rest = [String(args.action || '')]
        const push = (flag, value) => {
          if (value !== undefined && value !== null && value !== '') {
            rest.push(flag, String(value))
          }
        }
        if (args.close === true) rest.push('--close')
        push('--to', args.to)
        push('--why', args.why)
        push('--name', args.name)
        push('--handle', args.handle)
        push('--expect', args.expect)
        push('--settle', args.settle)
        push('--serial', args.serial)
        if (args.full === true) rest.push('--full')
        return runTool('system.py', rest, exec)
      },
    }),
  )
}
