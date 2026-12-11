"""共享底座：设备连接 + 证据落盘 + 会话事件自动记录。
所有工具无流程逻辑，只提供"看/动/读"原语。"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import os
import guard
import runtime
from datetime import datetime
from pathlib import Path
from runtime import (
    CALL_ID, CASES_DIR, EVENT_IDS, KNOWLEDGE_DIR, STORAGE_DIR,
    current_record_dir, recording_issues, stage, timed, timing_snapshot,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EVIDENCE_DIR = STORAGE_DIR / "evidence"


def ensure_utf8_stdio() -> None:
    """把 stdout/stderr 切到 UTF-8。

    ⚠️ 必须在 **argparse 解析之前**生效：用法错误（如给 tap 传 --text）
    会由 argparse 直接写 stderr，内容含中文。若沿用控制台默认编码（Windows
    上是 GBK），调用方按 UTF-8 解码时会抛 UnicodeDecodeError，把一个
    "参数写错" 放大成 "输出无法解析"。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


ensure_utf8_stdio()


def payload_to_argv(payload: dict | None) -> list[str]:
    """把 stdin JSON 归一成 argparse 能吃的参数列表。

    两种写法都认：

        {"args": ["--card", "com.x", "--query", "y"]}      ← 标准
        {"card": "com.x", "query": "y"}                    ← 扁平

    ⚠️ 为什么要兼容扁平写法（2026-10-29 实测）：
      176 那轮 AI 连续 4 次调 android_read_file 报
      「需要 --path <文件> 或 --card <包名>」—— 它按直觉传了扁平字段，
      而解析只认 args，于是当成空参数。白花约 12 秒 + 4 次思考。

      这份约定只写在 docstring 里、SKILL 没教，AI 猜不到。既然 --stdin-json
      本来就是为了绕开参数传递的坑，那就做到底：怎么写都能用。

    映射规则：key -> --key（下划线换短横线）
      True          -> 只给开关            {"full": true}   -> --full
      False / None  -> 忽略（不传空值）
      list          -> 重复给参数          {"section": ["a","b"]} -> --section a --section b
      其它          -> --key value
    """
    payload = payload or {}
    argv = payload.get("args")
    if argv:
        return [str(x) for x in argv]
    derived: list[str] = []
    for key, val in payload.items():
        if key == "args":
            continue
        flag = "--" + str(key).strip().replace("_", "-")
        if val is False or val is None:
            continue
        if val is True:
            derived.append(flag)
        elif isinstance(val, (list, tuple)):
            for item in val:
                if item is None or item is False:
                    continue
                if item is True:
                    derived.append(flag)
                else:
                    derived.extend([flag, str(item)])
        else:
            derived.extend([flag, str(val)])
    return derived


def apply_stdin_args() -> None:
    """支持 `--stdin-json`：从 stdin 读参数，绕开命令行引号问题。

    ## 为什么需要（2026-10-28 实测）

    `android_read_file(section='坑-删除全部课程表后的两种"空"')` 报
    `usage: read_file.py`。查下来是**参数里带双引号**时：

        node 侧用 POSIX 规则把 " 转义成 \\"
        Windows cmd 不认这个转义，把引号当字符串结束符
        -> Python 收到 `"坑-...的两种\\"` 被拆成两段 -> argparse 报错

    改 `""` 双写也不对（cmd 会把两个引号都当字面量）。

    ## 做法

    参数走 stdin 的 JSON，命令行只留脚本路径：

        python read_file.py --stdin-json
        stdin: {"args": ["--path", "...", "--section", "坑-...的两种\\"空\\""]}

    这样空格、引号、`&`、`|`、`%`、中文、emoji 全部安全 ——
    它们根本没进入命令行解析。

    ## 调用方式

    在每个脚本的 `main()` 里，`parse_args()` 之前调一次：

        from common import apply_stdin_args
        apply_stdin_args()
        args = p.parse_args()

    它只在检测到 `--stdin-json` 时才动 sys.argv，其他情况完全不干预
    （所以手工跑 `python act.py tap --x 1 --y 2` 照旧）。
    """
    if "--stdin-json" not in sys.argv:
        return
    import json as _json
    try:
        # ⚠️ 必须读 **bytes 再显式按 UTF-8 解码**，不能用 `sys.stdin.read()`。
        #
        # `sys.stdin.read()` 用的是 `sys.stdin.encoding`，而它在子进程里可能是
        # **gbk**（Windows 上 PYTHONIOENCODING/PYTHONUTF8 没继承到时就退成系统
        # 编码，本机实测 `sys.stdin.encoding == 'gbk'`）。拿 gbk 去解 UTF-8 字节，
        # 解不出来的部分会变成 surrogate（`'\udc92'` 这种），于是：
        #   · 参数看着"有字"，但中文变成了乱码；
        #   · 往 meta.json / DB 写 JSON 时直接抛
        #     `UnicodeEncodeError: 'utf-8' codec can't encode character
        #      '\udc92' ... surrogates not allowed`
        #     —— 表现是「动作做了但采集失败」，2026-11-12 实测带中文 --why 必挂。
        #
        # 走 buffer 就没有"猜编码"这一步：argv 的 JSON 约定就是 UTF-8。
        raw = sys.stdin.buffer.read().decode("utf-8-sig")  # sig：顺手吃掉 BOM
        payload = _json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError):
        return
    argv = payload_to_argv(payload)
    # 保留脚本名，把 JSON 里的参数当成命令行
    sys.argv = [sys.argv[0]] + argv


def _adb(*args: str, timeout: float = 20.0) -> tuple[int, str]:
    """调一次 adb，返回 (returncode, 合并输出)。

    ⚠️ 只在"连接已经失败"的恢复路径上调用 —— 正常路径不该有额外进程开销。
    adb 不在 PATH 时返回 (-1, 原因)，由调用方决定是否提示，不在这里抛。
    """
    import subprocess
    try:
        proc = subprocess.run(["adb", *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        return -1, "adb 不在 PATH"
    except OSError as error:
        return -1, str(error)
    except Exception as error:  # noqa: BLE001  subprocess.TimeoutExpired 等
        return -1, f"{type(error).__name__}: {error}"
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def online_serials() -> list[str]:
    """当前在线设备 serial 列表（device 态）。失败返回空列表，不抛。"""
    import adbutils
    try:
        return [d.serial for d in adbutils.adb.list() if d.state == "device"]
    except Exception:  # noqa: BLE001
        return []


def device_info(serial: str) -> dict:
    """一台设备的派发关键信息（2026-12-10 用户要求）：

    SN、型号（market name 优先）、Android 版本、设备名称。
    主 Agent「点名设备」就靠这四样 —— SN 用来传 --serial，型号/名称给人看。
    逐项查询互不拖累：某项失败填 None，不让整台报不出来。
    """
    info: dict = {"serial": serial, "model": None, "android": None,
                  "name": None}
    try:
        import adbutils
        d = adbutils.adb.device(serial)
        props = {"model": "ro.product.model",
                 "market": "ro.product.marketname",
                 "android": "ro.build.version.release",
                 "name": "ro.product.device"}
        vals: dict[str, str | None] = {}
        for k, prop in props.items():
            try:
                vals[k] = d.getprop(prop).strip() or None
            except Exception:  # noqa: BLE001
                vals[k] = None
        # 型号：marketname（如 "Lenovo Legion 2 Pro"）比 model（如 "L70021"）
        # 对人友好；marketname 缺了退回 model。
        info["model"] = vals["market"] or vals["model"]
        info["android"] = vals["android"]
        # 设备名称：Settings 里用户可见的名字（蓝牙/投屏用的那个）。
        try:
            info["name"] = d.shell(
                "settings get global device_name").strip() or vals["name"]
        except Exception:  # noqa: BLE001
            info["name"] = vals["name"]
    except Exception:  # noqa: BLE001  设备掉线等 —— 返回 SN 占位
        pass
    return info


def resolve_serial(serial: str | None) -> str:
    """确定本次要操作的设备（2026-12-09 多设备 S5）。

    · 显式 serial → 原样返回（不校验在线，交 adbutils 报连接错）。
    · 未指定且在线恰好 1 台 → 自动填那台（单设备路径不变）。
    · 未指定且在线 != 1 台 → **响亮拒绝并列出候选**，绝不裸连让 u2 自己挑
      （那可能操作错设备）。
    """
    if serial:
        return serial
    devs = online_serials()
    if len(devs) == 1:
        return devs[0]
    # 多设备：优先用当前会话绑定的设备（--handle 注入 env / 会话指针）。
    # 这是"会话绑定设备"的兑现 —— 执行者不必每条命令都重写 --serial。
    try:
        from db import current_session, get_db
        sid = current_session()
        if sid:
            dev = get_db().get_session_device(sid)
            if dev and dev in devs:
                return dev
    except Exception:  # noqa: BLE001
        pass
    raise RuntimeError(
        f"必须显式指定 serial：当前在线设备 {devs or '（0 台）'}，且当前会话未绑定设备。"
        "多设备下裸连会让 u2 自己挑设备，可能操作错屏。"
        "给设备工具传 --serial <SN>，或让会话绑定设备（start --device）后走会话默认 serial。")


def _u2_connect(serial: str | None):
    import uiautomator2 as _u2
    serial = resolve_serial(serial)
    return _u2.connect(serial)


def _dir_writable(path: str | None) -> bool:
    """真写一个文件再删，别只信 ACL 查询。"""
    import os as _os
    if not path or not _os.path.isdir(path):
        return False
    probe = _os.path.join(path, f".dsh_probe_{_os.getpid()}")
    try:
        with open(probe, "w", encoding="utf-8") as handle:
            handle.write("x")
        _os.remove(probe)
        return True
    except OSError:
        return False


def ensure_writable_temp() -> str | None:
    """确保 TEMP 可写；不可写就指到工作区内的目录。返回换到的路径（没换返回 None）。

    ⚠️ 为什么需要（2026-10-29 实测，这是 adb 反复报 10061 的真根因）：

      adb daemon 启动时要在 `%TEMP%` 建 `adb.log`。沙箱下 **Python 进程
      对 `%TEMP%` 只读**，于是：

          F adb: main.cpp:52 cannot open ...\\Temp\\adb.log: Permission denied
          * failed to start daemon
          → 5037 不监听 → 之后所有连接 WinError 10061

      而 `pwsh` 能写，所以 `adb devices` 在 bash 里跑就正常 —— 这解释了
      为什么"人工敲一次就好、工具调就不行"。

    ## 为什么是换 TEMP，而不是自己起 server

      adbutils 的 `_safe_connect()` **本来就自带 `adb start-server`**
      （见 .venv/Lib/site-packages/adbutils/_adb.py:69）。那是被大量项目
      验证过的机制，不该由我们重写或拦掉。

      实测（清空 daemon 后）：给 Python 一个可写的 TEMP，
      `u2.connect()` 自己就把 daemon 拉起来了、5037 正常监听、
      adb.log 落在新目录 —— **库的功能完全正常，缺的只是权限。**

      所以这里只补权限，不碰 adb 策略：能写就不动，写不了才换。
      正常机器上（Python 能写 %TEMP%）这个函数什么都不做。
    """
    import os as _os
    cur = _os.environ.get("TEMP") or _os.environ.get("TMP")
    if _dir_writable(cur):
        return None
    target = STORAGE_DIR / "tmp" / "_adb"
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    # TEMP 和 TMP 都改 —— adb 两个都看，只改一个可能不生效
    _os.environ["TEMP"] = str(target)
    _os.environ["TMP"] = str(target)
    return str(target)


_ADB_SERVER_HINT = (
    "adb server 连不上（WinError 10061）。\n"
    "处置：先重试一次本工具（工具会自己把 server 拉起来）。\n"
    "仍不行就在 bash 里跑一次 `adb devices`，确认能看到 "
    "`<serial>	device`；还是不行就如实上报，不要硬试。"
)


def _adb_server_alive(host: str = "127.0.0.1", port: int = 5037,
                      timeout: float = 0.1) -> bool:
    """探一下 5037 有没有在监听。~0ms，不起进程、不碰 adb。

    ⚠️ 为什么需要（2026-10-29 实测）：
      裸 `u2.connect()` 在 server 没运行时**要 14.6 秒**才抛 10061
      （uiautomator2 内部重试）。而真正的原因一句"server 没在跑"就说清了。
      先探一下，把 14.6 秒降到 0.1 秒，且提示准确。
    """
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def connect(serial: str | None):
    """延迟导入 uiautomator2：无依赖环境也能 --help / 查看用法。

    ## 这里不做自己的 ADB 恢复逻辑

    adbutils 的 `_safe_connect()` **自带 `adb start-server`**
    （.venv/Lib/site-packages/adbutils/_adb.py:69），那是被大量项目验证过的
    机制。我们**不重写、也不拦它**。

    工具层只做两件库管不到的事：

      ① **探测 5037（100ms）**：server 没跑时裸 connect 要 14.6 秒才抛 10061，
         先探一下就能立刻说清原因。
      ② **保证 TEMP 可写**（见 `ensure_writable_temp`）：这是本机 adb 反复
         报 10061 的真根因 —— daemon 要写 `%TEMP%\\adb.log`，而沙箱下
         Python 对 `%TEMP%` 只读。补上权限后，库自己的 start-server 就能工作。

    也就是说：**真正把 server 拉起来的是 adbutils，我们只负责给它能干活的环境。**
    """
    # ★ 设备互斥锁（2026-12-03，#367 并发事故）：一台设备同一时刻只允许一个
    #   进程操作。锁被占 = 另一个执行者正在设备上 → 响亮拒绝，绝不排队摸黑跟着点。
    #   多设备：先定 serial，再按它分锁（2026-12-09）。
    try:
        serial = resolve_serial(serial)
    except RuntimeError as error:
        fail(str(error), rejected=True)
    try:
        guard.acquire_device_lock("connect", serial=serial)
    except guard.DeviceBusyError as error:
        fail(str(error), rejected=True)

    try:
        with stage("device_import"):
            import uiautomator2 as _u2  # noqa: F401
    except ImportError:
        fail("缺依赖：先建环境 pip install -r requirements.txt")

    with stage("adb_probe"):
        if not _adb_server_alive():
            # server 没跑。先确保 TEMP 可写（否则库起 daemon 也会失败），
            # 再交给 adbutils 的 start-server —— 它会自己拉起来。
            ensure_writable_temp()

    with stage("device_connect"):
        try:
            return _u2_connect(serial)
        except Exception as error:  # noqa: BLE001
            text = str(error)
            if "10061" in text or "积极拒绝" in text or "refused" in text:
                fail(_ADB_SERVER_HINT)
            fail(f"设备连接失败：{error}\n"
                 "处置：在 bash 里跑 `adb devices` 确认设备是 `device` 态；"
                 "仍不行就如实上报，不要硬试。")


def try_connect(serial: str | None):
    """静默版：连不上返回 None（用于可有可无的设备操作，如 start 时清 crash 缓冲区）。

    ⚠️ 唯一不静默的情形是**设备锁被占** —— 那是并发事故信号（#367），
    必须响亮拒绝而不是降级成 None 让调用方以为「设备不在」。
    """
    # try_connect 是 best-effort（start/finish 的可有可无设备操作）：
    # 连不上就返回 None，不因为"多设备未指定 serial"把整个 start/finish 搞挂。
    # 唯一响亮的仍是设备锁被占（并发事故信号）—— 那不能降级成 None。
    try:
        serial = resolve_serial(serial)
    except RuntimeError:
        return None
    try:
        guard.acquire_device_lock("try_connect", serial=serial)
    except guard.DeviceBusyError as error:
        fail(str(error), rejected=True)
    try:
        return _u2_connect(serial)
    except Exception:  # noqa: BLE001
        return None


def rel(path: Path) -> str:
    """证据路径转 skill 根相对（posix），Web UI 按此路径伺服。"""
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def _card_keywords(card: Path) -> list[str]:
    """从卡片里抽「跨模块指路」：正文提到的其它包名。

    用途见 knowledge_hint 的 cross_cards 分支。

    ⚠️ 正则陷阱（真事故：这段写过两版都失效，样式不同、病因相同）：
      - 不带 `\\.md` 分支 → `com.zui.calendar.md` 被整串吞进包名，拼出的路径
        必然不存在，**跨卡指路静默失效**；
      - 加了 `(?:\\.md)?` 但用**非贪婪** `+?` → 正则只要「能匹配就算成功」，
        非贪婪会退到最短可匹配长度，于是 `com.zui.calendar` 只吃到 `com.zui`，
        `.calendar` 没人要。实测 6 张真实卡全部产出 `['com.zui']` /
        `['com.android']`，**cross_cards 恒为空**，比第一版更隐蔽。
    现在的写法：包名用贪婪 `+`，后缀用**前瞻** `(?=\\.md\\b|\\b)` 断言边界。
    但前瞻里的 `\\b` 在 `com.zui.calendar.md` 上**不成立**（`.` 与 `m` 两侧
    都是非单词字符），只有 `\\.md\\b` 那条能过，而前瞻不消耗字符 → 命中的
    末尾仍是 `.md` 前面，原始 match 会带回 `.md`。所以**必须再显式剥一次后缀**，
    光靠正则不够。这两层都要留着，改前先跑 6 张真实卡验证：
    期望 `com.zui.calendar.md` → `['com.zui.calendar']`。
    """
    try:
        text = card.read_text(encoding="utf-8")
    except OSError:
        return []
    found = re.findall(r"\b((?:com|android)\.[a-z0-9_]+(?:\.[a-z0-9_]+)*)(?=\.md\b|\b)", text)
    return [f[:-3] if f.endswith(".md") else f for f in found]


def _sections_matching(sections: list[str], screen: str | None) -> list[str]:
    """按当前屏幕/前台包，把相关小节挑到前面。

    ⚠️ 真实教训（用例 121「加倒数日小部件 + 开负一屏」）：
    `knowledge_hint` 只平铺小节标题，AI 扫一眼觉得"跟我这步无关"就跳过，
    结果**把已经写好的坐标重新探了一遍**，还探错了（旧记录坐标与本机不符）。

    真正的病根有两个，都在这里一起治：
      1. **索引漏了 `###` 级小节**（见 _scan_sections）：关键小节是 `###`，
         压根没进索引，AI 不可能"看到但不读"——它是根本没出现。
      2. 标题平铺、没有相关性排序。

    这里做的是**低成本的粗筛**：用前台 activity 的词与常见界面词匹配小节标题，
    命中的置顶。不做语义理解，判错也只是排序差异，不会让 AI 看不到任何小节。
    """
    if not screen:
        return []
    tokens: set[str] = set()
    screen_l = screen.lower()
    for part in re.split(r"[._/]", screen_l):
        # 整词（如 zuilaunchersettings）几乎不可能出现在中文标题里，
        # 真正有用的是把它拆成可辨识的词根，以及下面 _SYNONYM 的界面词。
        if len(part) > 2:
            tokens.add(part)
    # camelCase 拆词：ZuiLauncherSettings -> zui/launcher/settings
    for part in re.split(r"[._/]", screen):
        for word in re.findall(r"[A-Z][a-z]+", part):
            tokens.add(word.lower())
    # 常见界面词 → 标题里可能出现的中文（保持克制，只放高置信的）
    _SYNONYM = {
        "launcher": ["桌面", "负一屏", "小部件", "widget"],
        "settings": ["设置", "开关"],
        "systemui": ["通知", "状态栏"],
        "permission": ["权限"],
        "widget": ["小部件", "widget"],
        "countdown": ["倒数日"],
        "birthday": ["生日"],
        "curriculum": ["课程"],
    }
    # 太泛的词会误命中（实测 'settings' 把「课程时间设置页」也拉进来了），
    # 只在没有更具体命中时才允许它们参与。
    _GENERIC = {"settings", "activity", "main", "info", "event"}
    hits: list[str] = []
    weak: list[str] = []
    for section in sections:
        sec_l = section.lower()
        strong = False
        for tok in tokens:
            if tok in _GENERIC:
                continue
            if tok in sec_l:
                strong = True
                break
            for alias in _SYNONYM.get(tok, []):
                if alias.lower() in sec_l:
                    strong = True
                    break
            if strong:
                break
        if strong:
            hits.append(section)
            continue
        for tok in tokens:
            if tok in _GENERIC and tok in sec_l:
                weak.append(section)
                break
    # 弱命中只在强命中为空时兜底，避免把泛词噪音排在真相关项前面
    return hits if hits else weak


def _scan_sections(card: Path) -> tuple[list[str], list[str]]:
    """扫卡片的 `##` 与 `###` 小节标题。

    ⚠️ **必须同时收 `###`**：卡里有些关键小节是挂在 `##` 之下的 `###`，
    只收 `## ` 的话**这一节根本不会出现在 knowledge_hint 的索引里** ——
    AI 不是"看到标题却不读"，而是看不到，只好从头重新探索，往往还探错坐标。

    返回 (全部小节, 顶层小节)。`###` 会带上前缀的父级，便于 AI 判断上下文。
    """
    top: list[str] = []
    allsec: list[str] = []
    parent = ""
    try:
        lines = card.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], []
    for line in lines:
        if line.startswith("### "):
            name = line[4:].strip()
            if name:
                allsec.append(f"{parent} > {name}" if parent else name)
        elif line.startswith("## "):
            name = line[3:].strip()
            if name:
                top.append(name)
                allsec.append(name)
                parent = name
    return allsec, top


_SYSTEM_CARD = "assets/knowledge/_system.md"


def _system_card_hint() -> dict:
    """兜底卡（跨 App 的系统行为）的索引。

    ⚠️ 必须给 `sections` 目录，不能只给一个路径字符串：只给
      `"assets/knowledge/_system.md"` 一句话，AI 不知道里面有什么，于是从不主动读。
      后果很实在 —— 卡里写了「系统设置里应用通知有两个层级，别选错」，
      跑 87 那轮 AI 完全没看，自己摸索着把「通知类别」改成静音
      （应该关应用级总开关），还判错了结论。

      本包知识卡有 `sections` 目录，AI 看到标题就知道该读哪节；兜底卡同样需要。
      19 个小节标题约 400 字符，一次性给，比 AI 摸黑试探便宜得多。

    返回 {"path", "how_to_read", "sections", "tip"}；
    卡不存在时退化成只给路径。
    """
    card = KNOWLEDGE_DIR / "_system.md"
    if not card.is_file():
        return {"path": _SYSTEM_CARD}
    try:
        sections, _top = _scan_sections(card)
    except OSError:
        return {"path": _SYSTEM_CARD}
    return {
        "path": _SYSTEM_CARD,
        "how_to_read": 'android_read_file(card="_system", query="<你的场景>")'
                       '  —— 每个 match 的 body 就是该节全文',
        "sections": sections,
        "tip": ("**跨 App 的系统行为都在这里**（权限弹窗 / 通知开关 / BACK 键 / "
                "预装应用卸载 / Toast 抓取）。命中你的场景就去读对应节，"
                "别自己摸索 —— 系统界面的层级和文案所有 App 都一样。"),
    }


def knowledge_hint_key(package: str | None, screen: str | None = None) -> str:
    """知识卡浮现的**去重键**：同一个键在一个会话里只提示一次。

    ★ N-05：原来去重单位是「整个会话」（`sessions.knowledge_shown` 一个布尔）。
    实测真库 418/427 个会话都是「提示过一次就永久静默」—— `start` 时提示了
    被测包的卡，之后跑到 `com.android.settings`（也有专属卡）时不再提示，
    AI 就只能靠猜。`_system.md` 里写的口径一直是「按前台包读卡」。

    所以键按**卡**来算：
      · 有专属卡 → `card:<包名>`，每个包各提示一次；
      · 无专属卡 → `system`，那句「本包暂无专属卡，系统界面看 system_card」
        整个会话只提一次就够了（它对哪个无卡包都一样）。

    `screen` 目前**不**参与键：同一 App 内换 activity 很频繁（弹窗、编辑页），
    把 activity 拼进键会让提示反复出现、把省下来的 token 全还回去；
    而同一包卡里的小节是同一批，重复给索引没有新信息。
    保留该参数是为了签名稳定，将来若要按屏提示只改这里。
    """
    if not package:
        return ""
    card = KNOWLEDGE_DIR / f"{package}.md"
    return f"card:{package}" if card.is_file() else "system"


def knowledge_hint(package: str | None, shown_keys: set[str] | None = None,
                   screen: str | None = None) -> dict | None:
    """知识卡浮现：告诉 AI"这个包有卡、卡里有哪些小节"。

    ⚠️ 为什么需要（真实教训）：`assets/knowledge/` 下有真机验证过的卡，
    但**全链路没有任何地方提示卡存在**——跑 168/169 那几轮，AI 从头到尾
    没读过那张卡，把已经沉淀好的事实重新探了一遍。**已有资产完全没被用上。**

    设计取舍：
    - **只给标题、不给行号**：卡片会持续编辑，行号是易腐数据；
      AI 拿到标题再 `grep -n` 定位即可（两步都很便宜）。
    - **每个卡键只提示一次**（`shown_keys` 里已有该键时直接返回 None）：
      索引本身也占 token，每步都带会把前面压 nodes 省下的又还回去。
      键的粒度见 `knowledge_hint_key` —— 按**卡**算，不是按会话算。

    `screen` 传当前前台 activity 时，会把与当前屏幕相关的小节**置顶到
    `sections_relevant`**（见 _sections_matching），并在 `cross_cards` 里
    指出"别家卡里也写了本界面相关内容"——针对 2026-10-14 那次
    "知识在日历卡、界面却属于 launcher，按包找卡找错"的真实教训。

    返回 None 表示：无包名 / 该卡键已提示过。
    """
    if not package:
        return None
    key = knowledge_hint_key(package, screen)
    if key and shown_keys and key in shown_keys:
        return None
    card = KNOWLEDGE_DIR / f"{package}.md"
    if not card.is_file():
        return {
            "card": None,
            "system_card": _system_card_hint(),
            "tip": ("本包暂无专属知识卡。系统界面（权限弹窗/系统对话框/预装应用"
                    "卸载恢复/通知开关）看 system_card"),
        }
    sections: list[str] = []
    if card.is_file():
        sections, _top = _scan_sections(card)

    # 跨卡指路：本包卡的正文里提到别的包，说明"那些包的内容也写在这里"
    cross: dict[str, str] = {}
    if card.is_file():
        for other in set(_card_keywords(card)):
            if other == package:
                continue
            other_card = KNOWLEDGE_DIR / f"{other}.md"
            if other_card.is_file():
                cross[other] = f"assets/knowledge/{other}.md"

    out: dict = {
        # 直接给「怎么调」，不给文件路径：给路径的话 AI 会用
        # `android_read_file(path=...)` 整份读卡（一轮读十几次，两卡各读好几遍）；
        # 而 `card=<包名>` 能一次搜两卡、还能按节取，快得多。
        # 所以字段名是 `package` + 两个现成的调用式，别让 AI 自己把路径反推成参数。
        "package": package if card.is_file() else None,
        "how_to_read": (
            f'android_read_file(card="{package}", query="<这条用例要干什么>")'
            '  —— 搜这个应用的知识卡，每个 match 的 body 就是该节全文，'
            '看完直接用，别把同一节再读一遍'
            if card.is_file() else None),
        "how_to_read_section": (
            f'android_read_file(card="{package}", section=["A", "B"])'
            '  —— 按节读，section 是数组，一次读完所有要看的节'
            if card.is_file() else None),
        "sections": sections,
        "tip": ("知识卡是客观事实（什么情况下会发生什么、怎么运作、怎么算符合预期），"
                "按交互类型词检索命中标题，只读对应小节。"
                "**用 card= 参数读，不要用 path= 整份读。**"),
        "system_card": _system_card_hint(),
    }
    relevant = _sections_matching(sections, screen)
    if relevant:
        out["sections_relevant"] = relevant
        out["sections_relevant_tip"] = (
            "以上小节标题与当前屏幕关键词匹配，**优先读这几节**（其它小节仍可能有坑）。")
    if cross:
        out["cross_cards"] = cross
        out["cross_cards_tip"] = (
            "本包卡片正文引用了这些包的内容 —— 若当前界面属于它们，"
            "对应知识可能就写在本包里，别只按被测包名找卡。")
    return out


_CASE_NUM_RE = re.compile(r"[_\-](\d{2,4})(?!\d)")


# ---------- 用例「预期」切分 ----------
#
# ⚠️ 为什么需要结构化 expect_id（真实痛点，有数据）：
# findings.expect 原来是纯自由文本。实测 1,766 条里 **1,372 条各不相同** ——
# 同一句预期被写成「预期1 打开课程表页面」「预期1：打开课程表页面」
# 「打开课程表页面」「步骤1 打开课程表界面」四种样子，机器完全没法比对。
# 后果：同一用例跑多轮，结论是可复现性判断不了的那一类 ——
# 「预期3」这轮 PASS 下轮 FAIL，看库里只是两段不同的中文，谁也说不清
# 是产品不稳定还是判据漂了（实测 117 的预期3：4 轮里 2 次 PASS 2 次 FAIL，
# 最后查明是选的主题没有对应 overlay，即"判据本身没定住"）。
#
# 解法：把「第几条预期」变成**结构化字段**（findings.expect_id），
# 文本随便怎么写都能对齐。expect_id 从**用例原文**解析出来，不靠 AI 记。
#
# ⚠️ 但原文编号本身不可靠（64 条真实用例实测）：
#   · 从 2 开始：「恢复应用_119」预期只有 `2.` `3.`
#   · 从 3 开始：「备注粘贴_146」只有 `3.`
#   · 重号：「启动应用_03」出现两个 `2.`
#   · 跳号：「抢火车票2_70」是 1/3/4；「新建生日_29」是 1/2/6
#   · 区间编号：`3-4.课程表列表名称前方显示多选按钮`、`1~2.弹框为中间布局显示`
#   · 整句无编号：「widget_128」「设为当前与删除_186」「课程表多选管理_185」
# 所以 **expect_id 按位置顺序 1..N 编号**，原文写的数字只当**标签留存**，
# 不参与对齐。这样两种排版（`1.` 起 vs 无编号）都能给出稳定、可比对的 id。

_EXPECT_SECTION_RE = re.compile(r"预期结果?\s*[：:]?")
_VERIFY_SECTION_RE = re.compile(r"^\s*(验证|预期结果?|预期)\s*[：:]?\s*$")
# 顶层条目：`1.` `1、` `1．` `3-4.` `1~2.`（编号后空格可有可无）
_EXPECT_ITEM_RE = re.compile(r"^\s*(\d{1,3}(?:\s*[-~－～]\s*\d{1,3})?)\s*[.．、]\s*")
# 编号后**无分隔符**的写法：`1调起、收起、切换无异常`（实测「新建弹框_15」）。
# 收紧两条，避免把正文数字当编号：①只认 1-9（`10个颜色` 不是条目）
# ②数字后面紧跟的必须是汉字。
_EXPECT_BARE_NUM_RE = re.compile(r"^\s*([1-9])(?![\d.．、])\s*(?=[\u4e00-\u9fff])")

# ★ N-31：版本分支标记。真实用例「启动应用_03」的预期段长这样：
#     预期结果：
#     【16.0：
#     1.日历弹框内容：…
#     2.点击退出退出应用，…
#     】
#     【16.1：1.日历CTA弹框内容：
#     …
#     2.点击退出，退出应用，…】
# 这些 `【16.x：` / `】` 是**版本标注**，不是预期内容。原来它们被当成正文：
# `【16.0：` 开了一条空壳预期（label=''、text='【16.0：'），`【16.1：`
# 又黏在第 3 条末尾 —— 04 个条目里 1 条是垃圾、2 条把两版内容混在一起，
# AI 按「1 预期 = 1 finding」记就会多记并错记。
_VERSION_OPEN_RE = re.compile(r"^【\s*\d+(?:\.\d+)*\s*[：:]\s*")
_VERSION_CLOSE_ONLY_RE = re.compile(r"^[】\]\s]+$")
_VERSION_TRAIL_RE = re.compile(r"[】\]]+\s*$")


def _strip_version_marks(line: str) -> str:
    """剥掉版本分支标记，返回剩下的正文（可能为空串）。

    `【16.0：` → `""` 、`【16.1：1.日历CTA…` → `1.日历CTA…`、
    `…即可获取对应权限】` → `…即可获取对应权限`。
    最多剥 3 层（`【16.0：【16.1：…` 这种畸形输入不该把循环卡住）。
    """
    out = (line or "").strip()
    for _ in range(3):
        nxt = _VERSION_OPEN_RE.sub("", out, count=1)
        if nxt == out:
            break
        out = nxt.strip()
    return _VERSION_TRAIL_RE.sub("", out).strip()


def split_case_expectations(text: str) -> list[dict]:
    """把用例原文的「预期结果」段切成**有序预期列表**。

    返回 `[{"id": 1, "label": "1", "text": "打开课程表页面"}, ...]`：
      · `id`    —— 位置序号，1..N，**这才是机器比对用的稳定 id**
      · `label` —— 原文写的编号（`3-4` / `1~2` 原样保留），仅供人读
      · `text`  —— 该条预期的全文（含续行，`·` 开头的子项并入上一条）

    识别不了「预期结果」段时返回 `[]`（调用方按"这条用例没有可对齐的预期"处理）。

    ⚠️ 续行合并是**必须**的：176 的预期5 横跨 6 行（`·课程名称…` 等），
    逐行切会把它拆成 6 条，AI 按"1 预期 = 1 finding"记就会多记 5 条。
    """
    if not (text or "").strip():
        return []
    lines = text.splitlines()
    start = None
    # 两种段头：
    #   ① 「预期结果」在行内（`预期结果 1. …` 或 `预期结果：`）
    #   ② 「验证」独占一行（`测试用例 联想日历_185` 那种排版）
    for i, ln in enumerate(lines):
        if _EXPECT_SECTION_RE.search(ln):
            tail = _EXPECT_SECTION_RE.split(ln, maxsplit=1)[-1] if _EXPECT_SECTION_RE.search(ln) else ""
            start = (i, tail)
            break
        if _VERIFY_SECTION_RE.match(ln):
            start = (i, "")
            break
    if start is None:
        return []

    idx, tail = start
    chunks: list[list[str]] = []
    # 段头同行可能直接跟第 1 条（`预期结果 1. 打开课程表页面`）
    if tail.strip():
        tail_text = _strip_version_marks(tail)
        if tail_text:
            chunks.append([tail_text])
    for ln in lines[idx + 1:]:
        s = ln.strip()
        if not s:
            continue
        # 版本分支标记（`【16.0：` / `】`）不是预期内容 —— 见 _strip_version_marks
        if _VERSION_CLOSE_ONLY_RE.fullmatch(s):
            continue
        s = _strip_version_marks(s)
        if not s:
            continue
        # 段落结束：遇到下一个段头（操作步骤 / 预置条件 / 分隔线）
        if re.match(r"^\s*(操作步骤|测试步骤|步骤|预置条件|前提)\s*[：:]?\s*$", s):
            break
        if s.startswith("---"):
            break
        if _EXPECT_ITEM_RE.match(s) or _EXPECT_BARE_NUM_RE.match(s):
            chunks.append([s])
        elif chunks:
            chunks[-1].append(s)      # 续行（`·课程名称…` / 断行）
        else:
            chunks.append([s])        # 整段没有编号时的第一句
    if not chunks:
        return []

    out: list[dict] = []
    for chunk in chunks:
        head = chunk[0]
        m = _EXPECT_ITEM_RE.match(head)
        if m:
            label = m.group(1).replace(" ", "")
            body = head[m.end():].strip()
        else:
            m2 = _EXPECT_BARE_NUM_RE.match(head)
            label = m2.group(1) if m2 else ""
            body = head[m2.end():].strip() if m2 else head.strip()
        rest = "".join(x for x in chunk[1:])
        full = (body + rest).strip()
        if not full:
            continue
        out.append({"id": len(out) + 1, "label": label, "text": full})
    return out


def case_expectations(case_md_text: str | None) -> list[dict]:
    """`split_case_expectations` 的宽容包装：异常/空输入都返回 `[]`。"""
    try:
        return split_case_expectations(case_md_text or "")
    except (re.error, TypeError, ValueError):
        return []


# 「步骤2 …」「第 3 条 …」是**操作步骤**的编号，和预期编号是两套体系，只能剥不能认。
# （实测：1391 条已填 expect_id 的 finding 里，156 条 = 11.2% 是「步骤N…」被误当成预期N，
#   例如「步骤3（前置差异，非预期条目）」被填成 expect_id=3，混进真正的预期3 里。）
_STEP_PREFIX_RE = re.compile(r"^\s*(?:步骤|第)\s*\d{1,3}\s*(?:条)?\s*[:：.、,，]?\s*")

# 「预期1 …」「预期3：…」「断言4 …」这类前缀，比对前要剥掉，同时用来认编号
_EXPECT_PREFIX_RE = re.compile(
    r"^\s*(?:预期|期望|断言|检查点)\s*(?P<n>\d{1,3})\s*(?:条)?\s*[:：.、,，]?\s*")

# 行首没有、但句子中间写了预期编号（「步骤2：预期3 提醒到期时有提醒」）时兜底
_EXPECT_ANY_RE = re.compile(r"(?:预期|期望|断言|检查点)\s*(?P<n>\d{1,3})(?!\d)")


def _norm_expect(s: str) -> str:
    """归一化预期文本：抹平空白与全/半角标点，**不动文字内容**。

    只抹平排版差异，这样"改写/丢句子"仍能被识别出来（与 `kb_check` 同口径）。
    """
    s = (s or "").replace("\u3000", "")
    s = re.sub(r"\s+", "", s)
    for a, b in (("\u201c", '"'), ("\u201d", '"'), ("\u2018", "'"), ("\u2019", "'"),
                 ("\uff1b", ";"), ("\uff0c", ","), ("\uff1a", ":"), ("\u3002", ".")):
        s = s.replace(a, b)
    return s


def match_expect_id(expectations: list[dict], expect_text: str) -> dict | None:
    """把 AI 写的 `expect` 对到用例原文的**第几条预期**。

    返回 `{"id": 3, "label": "3", "match": "exact|label|fuzzy",
            "text": "<用例原文那一条>"}`；对不上返回 None。

    三级匹配（都做过实测，缺一不可）：
      ① **编号前缀** —— AI 写「预期3 弹框关闭」「预期3：…」，直接取 3 去对 label。
         最常见；但**不能只靠它**（AI 会写错号、用例本身编号还可能是 3-4 区间）。
         ⚠️ **只认「预期/期望/断言/检查点」，不认「步骤/第」** —— 步骤编号和预期编号
         是两套体系，混用会把「步骤3（前置差异，非预期条目）」填成 expect_id=3
         （实测 156/1391 = 11.2% 是这种误填，混进 flaky 统计会同时污染分子分母）。
      ② **归一化全等** —— 文本照抄用例原文，剥掉空白/标点差异后一致。
      ③ **包含匹配** —— AI 把原文缩写或加了前后缀；取最长命中且要求 ≥6 字，
         防止「正常」「成功」这类短词误配。

    实际顺序：行首预期编号 → 句内预期编号兜底 → 全等 → 包含。句内兜底是为了救
    「步骤2：预期3 提醒到期时有提醒」这种把两套编号写在一行的写法。
    纯「步骤N …」的文本不会进 ①，但还能靠 ②③ 的内容匹配救回（实测 111 条里救回 29 条）。

    为什么值得做：不加这一步，`expect_id` 就只是个可选参数，实际没人传（AI
    不记得），字段永远是 NULL，跨轮比对还是做不了。让它**自动从文本反推**，
    才能把存量 1766 条断言的写法直接变成可比对的编号。
    """
    exps = expectations or []
    if not exps:
        return None
    raw = (expect_text or "").strip()
    if not raw:
        return None

    def _hit(e: dict, how: str) -> dict:
        return {"id": e["id"], "label": e["label"], "match": how, "text": e["text"]}

    # ① 编号前缀：行首优先，其次句内兜底
    m = _EXPECT_PREFIX_RE.match(raw) or _EXPECT_ANY_RE.search(raw)
    if m:
        n = m.group("n")
        for e in exps:
            lab = (e["label"] or "").strip()
            if lab == n or lab.split("-")[0] == lab.split("~")[0] == n:
                return _hit(e, "label")
            # 区间编号 `3-4`：n 落在区间内也算
            rg = re.split(r"[-~－～]", lab)
            if len(rg) == 2 and rg[0].isdigit() and rg[1].isdigit():
                if int(rg[0]) <= int(n) <= int(rg[1]):
                    return _hit(e, "label")

    body = _STEP_PREFIX_RE.sub("", raw)
    body = _EXPECT_PREFIX_RE.sub("", body)
    nb = _norm_expect(body)
    # ② 归一化全等
    for e in exps:
        if _norm_expect(e["text"]) == nb:
            return _hit(e, "exact")
    # ③ 包含匹配：取最长命中
    best, best_len = None, 0
    for e in exps:
        ne = _norm_expect(e["text"])
        if len(ne) < 6:
            continue
        if ne in nb or nb in ne:
            if len(ne) > best_len:
                best, best_len = e, len(ne)
    if best is not None:
        return _hit(best, "fuzzy")
    return None


# `case_stems` 的缓存：package -> (目录 mtime_ns, stems)。
# 它被 `resolve_case_stem` 每条会话调一次，而 webui 的用例库一次要过几百条
# 会话 —— 不缓存就是几百次 `glob("*.md")`（实测 426 次调用、2.7 万次路径拼接，
# 占掉整个列表渲染的大头）。目录 mtime 一变（增删用例 md）就重扫，不需要失效通知。
_CASE_STEMS_CACHE: dict[str, tuple[int, tuple[str, ...]]] = {}


def case_stems(package: str | None) -> list[str]:
    """`assets/cases/<包名>/` 下所有用例 md 的文件名（不含 `.md`）。"""
    if not package:
        return []
    d = CASES_DIR / package
    try:
        signature = d.stat().st_mtime_ns
    except OSError:
        _CASE_STEMS_CACHE.pop(package, None)
        return []
    cached = _CASE_STEMS_CACHE.get(package)
    if cached is not None and cached[0] == signature:
        return list(cached[1])
    stems = sorted(p.stem for p in d.glob("*.md"))
    _CASE_STEMS_CACHE[package] = (signature, tuple(stems))
    return list(stems)


def _stem_num(stem: str) -> str | None:
    m = _CASE_NUM_RE.search(stem)
    return m.group(1) if m else None


def _stem_module(stem: str) -> str:
    """`com.zui.calendar_重要日倒数_03` → `重要日倒数`"""
    m = _CASE_NUM_RE.search(stem)
    return stem[: m.start()].rstrip("_-") if m else ""


def _loose(s: str) -> str:
    """去掉数字、标点、空白，只留可比的汉字/字母 —— 用于「模块名像不像」判断。"""
    return re.sub(r"[\s\-_/（）()【】\[\]0-9A-Za-z.]+", "", s)


def find_case_file_by_ref(ref: str | None, package: str | None = None) -> "Path | None":
    """把 `--case` 给的标识解析成用例 md 文件。

    用例的**唯一真相是磁盘上的 md 文件**（2026-11-17 起数据库里没有用例表）。
    标识接受两种写法：

      · 纯编号        `176`
      · 模块_编号     `图库导入入口_168`

    编号在本应用内**已经有重号**（`启动应用_03` 与 `重要日倒数_03` 并存，
    文件名沿用 Excel 编号不能改），所以重号时必须用第二种写法。

    `package` 给了就只在 `assets/cases/<package>/` 下找，没给就全库找。

    找不到 / 有歧义都直接 `SystemExit` —— 这是 AI 传错参数，必须当场告诉它
    候选是什么，让它换个写法重来，**不能默默挑一个**（挑错了会拿别的用例
    的原文去跑，产出整条错误结论）。
    """
    if not ref:
        return None
    ref = str(ref).strip()
    if not ref:
        return None

    root = CASES_DIR / package if package else CASES_DIR
    files = sorted(root.rglob("*.md")) if root.is_dir() else []
    if not files:
        raise SystemExit(f"找不到用例目录：{root}")

    # ① 模块_编号：文件名去掉包名前缀后全等
    hits = []
    for p in files:
        stem = p.stem
        if stem == ref or stem.endswith("_" + ref):
            hits.append(p)
    if not hits:
        raise SystemExit(
            f"找不到用例「{ref}」。\n"
            f"  · 传编号（如 176）或 模块_编号（如图库导入入口_168）\n"
            f"  · 文件名形如 <包名>_<模块>_<编号>.md\n"
            f"  · 该目录下共 {len(files)} 条用例")

    if len(hits) > 1:
        names = "\n".join(f"    --case {p.stem}" for p in hits)
        raise SystemExit(
            f"用例「{ref}」有 {len(hits)} 条重号，请带上模块名区分：\n{names}")
    return hits[0]


def resolve_case_stem(package: str | None, title: str | None,
                      user_input: str | None = None) -> str | None:
    """把会话的「标题 + 用例原文」解析成**用例 md 的文件名**（不含 `.md`）。

    steps 文件名一律是 `<md文件名>_steps.yaml`，所以必须先知道 md 叫什么。
    编号不唯一（实测「启动应用_03」和「重要日倒数_03」并存），只有带上模块名
    的文件名才天然不撞 —— 写入（`session.py:export_steps`）和读取
    （`steps_hint`）都走这里，各写一套正则必然打架。

    解析顺序（在 372 条真实会话上验证，命中 370 条）：
      ① 用例原文首行 `# xxx` 且 `xxx.md` 存在 —— 最可靠，直接就是文件名
      ② 标题**以某个 md 文件名开头** —— 派发时原样抄的文件名会是这样
      ③ 标题里的编号在目录里唯一 —— 多数情况
      ④ 编号有多个候选时，用模块名匹配（标题里含 md 的模块名）
    都不中返回 None（调用方按"没这条用例"处理，别报错）。
    """
    stems = case_stems(package)
    if not stems:
        return None
    pool = set(stems)
    # ① 原文首行
    if user_input:
        first = (user_input.lstrip("\ufeff").splitlines() or [""])[0].strip()
        if first.startswith("#"):
            cand = first.lstrip("#").strip()
            if cand in pool:
                return cand
    if not title:
        return None
    # ② 标题前缀
    hits = [s for s in stems if title.startswith(s)]
    if hits:
        return max(hits, key=len)
    # ③ 编号唯一
    m = _CASE_NUM_RE.search(title) or re.search(r"(\d{2,4})", title)
    if not m:
        return None
    num = m.group(1)
    cands = [s for s in stems if _stem_num(s) == num]
    if len(cands) == 1:
        return cands[0]
    if not cands:
        return None
    # ④ 模块名消歧
    tn = _loose(title)
    hit = [s for s in cands
           if (mod := _stem_module(s)) and _loose(mod) in tn]
    return hit[0] if len(hit) == 1 else None


def steps_hint(package: str | None, title: str | None,
               user_input: str | None = None) -> dict | None:
    """告诉 AI「这条用例上次走过的跳转步骤」，给它参考。

    ## 为什么需要

    每次跑同一条用例，AI 都要重新摸「更多按钮在哪、菜单里哪个是课程表」。
    这些是纯机械的跳转，`session finish` 已经自动导出到
    `assets/cases/<包名>/<md文件名>_steps.yaml`，但**开场没人告诉 AI 它存在**。
    （文件名与用例 md 同名，见 `resolve_case_stem` 的说明。）

    ## 只作参考，不自动执行

    返回的是「上一次的实测路径」，不是唯一正确路径：
      · 前置不同 → 起点可能不一样
      · 版本变化 → 某步可能失效

    所以只给清单 + 一句提醒，让 AI 自己决定照不照着走。
    **它要是照着点失败了，会自己接管** —— 这比代码硬走安全。

    ## 返回 None 的情况

    没有包名 / 没标题 / 还没跑过这条用例 / 文件坏了 —— 都正常，调用方别报错。
    """
    if not package or not title:
        return None
    stem = resolve_case_stem(package, title, user_input)
    if not stem:
        return None
    f = CASES_DIR / package / f"{stem}_steps.yaml"
    if not f.is_file():
        return None
    try:
        raw = f.read_text(encoding="utf-8")
    except OSError:
        return None

    # 轻量解析：不引 yaml（这个文件格式是我们自己写的，很规整）
    steps: list[dict] = []
    meta: dict[str, str] = {}
    cur: dict | None = None
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("- n:"):
            if cur:
                steps.append(cur)
            cur = {"n": s.split(":", 1)[1].strip()}
            continue
        if cur is not None and ":" in s:
            k, v = s.split(":", 1)
            cur[k.strip()] = v.strip()
            continue
        if ":" in s:
            k, v = s.split(":", 1)
            meta[k.strip()] = v.strip()
    if cur:
        steps.append(cur)
    if not steps:
        return None

    # 只给前 8 步 —— 够看清路线，又不挤占上下文
    brief = []
    for st in steps[:8]:
        item = {"via": st.get("via"), "expect": st.get("expect")}
        if st.get("in_page", "").lower() == "true":
            item["in_page"] = True
        brief.append(item)

    return {
        "file": f"assets/cases/{package}/{f.name}",
        "last_run": meta.get("last_run"),
        "verdict": meta.get("verdict"),
        "step_count": meta.get("step_count") or len(steps),
        # 起点条件：第 1 步之前得在哪个页面。不给这个字段，AI 拿到 8 步
        # 却不知道"这 8 步要求你先在日历首页"，起点不对时可能点错地方还不自知。
        "start_from": meta.get("start_from"),
        "steps": brief,
        "truncated": len(steps) > 8,
        "tip": ("这是**上一次**的实测跳转路径，可照着走能省找控件的时间。"
                "但它不是唯一正确路径：**先看 start_from，当前不在那个页面就先自己走到那儿**；"
                "版本变化某步也可能失效。照着点失败就自己接管，不要硬走。"
                "完整内容用 android_read_file 读 file。"),
    }


def auto_name() -> str:
    """证据名自动派生：<会话id>/step<N>——探索时不该逼 AI 先想命名。

    计数器自增用 O_EXCL 锁文件保护（读改写非原子，并行调用会拿到同一个
    step 号互相覆盖证据）；抢不到锁短暂重试，超时降级为直读（宁重号不断功能）。

    计数器**按会话重置**（`storage/.evidence_seq_<sid>`）：每个会话从 1 开始，
    命名形如 `step01 / step02 / step03 …`，和 AI 手动命名的风格一致。
    「一次运行只有一个会话」是常态，所以这不影响并发安全。
    """
    try:
        from db import current_session
        sid = current_session()
    except Exception:  # noqa: BLE001
        sid = None
    # 没会话时的标签。以前是字面量 "loose"，但 evidence_paths 落盘时
    # `d / name` 会把空标签压成路径里的 "None"（实测建出 storage/evidence/None/），
    # 目录名看着像"某次运行叫 None"。换成一眼能认的 nosession。
    tag = str(sid) if sid else "nosession"
    seq_file = STORAGE_DIR / f".evidence_seq_{tag}"
    lock = str(seq_file) + ".lock"
    seq_file.parent.mkdir(parents=True, exist_ok=True)
    n = 1
    try:
        n = int(seq_file.read_text().strip()) + 1
    except (OSError, ValueError):
        n = 1
    fd = None
    for _ in range(20):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.01)
        except OSError:
            break
    try:
        if fd is not None:
            os.close(fd)
            try:
                n = int(seq_file.read_text().strip()) + 1
            except (OSError, ValueError):
                pass
        # ⚠️ 降级路径也必须写入：抢不到锁时若跳过写入，下次调用会读到同一个 n，
        # 证据互相覆盖——而加锁本来就是为了防这个（真实缺陷）。
        # 宁可有极小概率重号，也不能必然重号。
        seq_file.write_text(str(n), encoding="utf-8")
    except OSError:
        pass
    finally:
        if fd is not None:
            try:
                os.unlink(lock)
            except OSError:
                pass
    # 2 位补零：step01 / step02 …… step99；超过 99 自然变成 step100。
    # 必须和 AI 自己传的 --name（`case168/step01`）同一风格：
    # 两种位数混在一个目录里按字符排序会错乱（"step0001" < "step00"）。
    return f"{tag}/step{n:02d}"


def evidence_paths(base_dir: str | None, name: str | None) -> tuple[Path, Path, Path]:
    """证据落盘路径 (shot.png, dump.xml, meta.json)。

    ## 默认落点：本次运行的目录，不是全局大锅饭

    有当前运行目录时落 `run_history/<uuid>/evidence/<name>/` —— 删一次运行
    就等于删一个 uuid 目录。落在全局 `storage/evidence/<name>/` 的话，
    证据没有归属（多轮运行叠加、想删某次无从下手、只增不减）。

    ## 无运行目录时：落 loose 区 `storage/evidence/<归属>/<名字>/`

      `--name` 是调用方随手起的（`setup` / `final_state` / `case41_back_home`…），
      光看它认不出归谁，所以 loose 区**一律再套一层归属目录**：有会话=`<sid>`，
      没会话=`nosession`。目录名本身就写着"这次动作归谁"，不需要额外的孤儿标记。
      正常走不到这里：碰设备的工具都要先过 `guard_terminated`，
      没有活跃会话就地拒绝。历史上确实漏进来过 160 帧（2026-11-10~13，
      含一个空标签压成的 `None/`），已随机制退役一并清掉。
    ## name 由调用方给

      传了就按传的；没传走 auto_name()，生成 `<会话标签>/stepNN`。
    """
    auto = not name
    if not name:
        name = auto_name()          # 已经是 `<归属>/stepNN`，别再套一层
    if base_dir:
        d = Path(base_dir)
    else:
        run = current_record_dir()
        if run:
            d = run / "evidence"
        elif auto:
            d = DEFAULT_EVIDENCE_DIR
        else:
            try:
                from db import current_session
                sid = current_session()
            except Exception:  # noqa: BLE001
                sid = None
            d = DEFAULT_EVIDENCE_DIR / (str(sid) if sid else "nosession")
    d = d / name
    d.mkdir(parents=True, exist_ok=True)
    return d / "shot.png", d / "dump.xml", d / "meta.json"


def log_crash_event(crash: dict | None, verdict: dict | None, info: dict,
                    caller: str) -> None:
    """崩溃落库的**唯一入口**：act / observe（以及将来任何做崩溃检测的工具）共用。

    ⚠️ 2026-12-03 真实事故：原先只有 observe.py 在自己文件里写 `kind='crash'`，
    act.py 没有对应一段 —— 于是「点卸载时崩的」（#389 两次 system_server）只躺
    在 act 事件的 data_json 里。`count_crash_events()` 按 data_json 匹配所以判定
    没受影响，但**按 kind='crash' 出的崩溃台账整批漏掉**。
    复制粘贴两段代码正是这次不对称的成因，故抽成一处，谁抓到崩溃都调这里。
    """
    if not (crash and crash.get("new")):
        return
    message = (verdict or {}).get("message") or "检测到崩溃/ANR"
    log_auto("crash", f"{caller} crash", f"⚠️{message}",
             info, crash.get("log_path"))


def log_auto(kind: str, tool: str, detail: str, data: dict | None = None,
             evidence: str | None = None, duration_ms: int | None = None,
             started_at: str | None = None) -> int | None:
    """Persist an event or explicitly stop; an executed action must not be replayed."""
    sid = None
    try:
        from db import current_session, get_db
        sid = current_session()
        if sid:
            with stage("event_write"):
                eid = get_db().log_event(
                    sid, kind, tool, detail,
                    {**(data or {}), "timing": timing_snapshot()},
                    evidence, duration_ms, started_at)
            if eid is None:
                raise RuntimeError("Event writer returned no event ID")
            EVENT_IDS.append(eid)
            return eid
        return None
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as error:
        payload = {
            "recording_failed": True, "call_id": CALL_ID, "session_id": sid,
            "stage": "event_write", "error": str(error),
            "action_may_have_executed": runtime.EXECUTION_STATE != "not_executed",
            "evidence": evidence,
            "hint": "Do not replay actions. Preserve evidence and resolve incomplete recording.",
        }
        if sid is not None:
            try:
                directory = STORAGE_DIR / "recording_errors" / str(sid)
                directory.mkdir(parents=True, exist_ok=True)
                (directory / f"{CALL_ID}.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            except OSError as marker_error:
                payload["marker_error"] = str(marker_error)
        print(f"Recording failed: {error}", file=sys.stderr)
        emit(False, payload)
        raise SystemExit(1)


def backfill_package(package: str | None) -> None:
    """首个 observe 回填当前会话的被测包名。"""
    if not package:
        return
    try:
        from db import current_session, get_db
        sid = current_session()
        if sid:
            get_db().set_package(sid, package)
    except Exception:
        pass


def _rotation(d: "u2.Device", shot=None) -> int:
    """屏幕旋转角（0/1/2/3），跨 uiautomator2 版本稳健取法。

    ⚠️ uiautomator2 3.x 移除了 Device.rotation（AttributeError 会让每次
    observe/act 直接失败）；Device.info 在 Android 17 上又会抛
    ApplicationSharedMemory not initialized。故此处三级降级，
    最后用截图长宽比推断（横屏=1），拿不到就返回 -1 而不是抛异常——
    取证不该因为一个展示字段而整条链路失败。
    """
    for attr in ("rotation", "getRotation"):
        try:
            v = getattr(d, attr)
            v = v() if callable(v) else v
            if isinstance(v, int) and 0 <= v <= 3:
                return v
        except Exception:  # noqa: BLE001
            pass
    try:
        w, h = d.window_size()
        if w and h:
            return 1 if w > h else 0
    except Exception:  # noqa: BLE001
        pass
    if shot is not None:
        try:
            return 1 if shot.size[0] > shot.size[1] else 0
        except Exception:  # noqa: BLE001
            pass
    return -1


def _dump_with_timeout(d, timeout: float) -> str:
    """在**独立线程**里跑 dump_hierarchy，超时就抛。

    ⚠️ 为什么必须从外面再包一层（langgraph-poc 已实测，2026-10-31 移植）：

      uiautomator2 内部是**无限重试**：
        _do_dump_hierarchy (uiautomator2/__init__.py:136)
        __retry_internal (retry/api.py:35)          ← 无上限
        dump_hierarchy (uiautomator2/__init__.py:120)

      jsonrpc 自己有 HTTP 超时，但 retry 装饰器把超时当"可重试"继续打，
      所以**在调用内部加超时没用**，只能在最外面加一道硬墙。

      实测卡死：用例跑到 s3 的第一次观察就停住 —— 进程活着、设备停在原页不动、
      日志不再增长，看起来像"一直在点完成"，实际是**一次都没点**，全卡在观察里。

    用 daemon 线程 + join(timeout)：超时后线程被丢弃（daemon 不阻塞退出），
    主线程抛 TimeoutError 交给上层处理，进程不会挂死。
    """
    import threading
    result: dict = {}

    def work() -> None:
        try:
            result["xml"] = d.dump_hierarchy()
        except BaseException as exc:  # noqa: BLE001
            result["err"] = exc

    th = threading.Thread(target=work, daemon=True, name="dump_hierarchy")
    th.start()
    th.join(timeout)
    if th.is_alive():
        raise TimeoutError(
            f"dump_hierarchy 超过 {timeout:.0f}s 未返回（uiautomator2 在无限重试）")
    if "err" in result:
        raise result["err"]
    return str(result.get("xml") or "")


def _dump_hierarchy(d, xml: Path, timeout: float = 20.0) -> tuple[str, int]:
    """dump 一次 UI 树；撞上 uiautomator 会话冲突时清理残留并重试一次。

    ⚠️ 真实教训（2026-10-10 下午，连续 6 条会话作废）：
    `uiautomator dump` 抛出
        IllegalStateException: UiAutomationService ... already registered!
        at com.android.uiautomator.core.UiAutomationShellWrapper.connect
        at com.android.commands.uiautomator.DumpCommand.run
    —— 上一位 dump 进程没释放 automation 会话，新的又去注册，直接撞死。
    崩溃主体是 **uiautomator 自己**（shell 起的进程，所以 crash buffer 里
    没有 `Process:` 行），**不是被测应用崩溃**。但工具层把它当成了环境故障，
    整条会话按 ERROR 收尾，一天内因此废掉 6 条。

    处置：这是**只读观测**，失败时设备状态没被改变，重试不会有副作用
    （不同于 tap/input —— 那些永不重放）。故：残留进程清掉 → 重 dump 一次。

    清残留只动 uiautomator 进程，不 kill-server、不碰应用进程。

    ⚠️ 另加**超时硬墙**（见 _dump_with_timeout）：u2 内部无限重试会卡死会话。
    超时不重试 —— 卡 20 秒还没结果说明 u2 已经在死循环里，再试只会更慢，
    直接抛给上层按"观测失败"处理。
    """
    attempts = 2
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return _dump_with_timeout(d, timeout), attempt
        except TimeoutError:
            raise                      # 超时不重试，直接抛
        except Exception as error:  # noqa: BLE001
            last_error = error
            if attempt == attempts:
                break
            # 这里不区分异常类型，一律清理+重试一次：dump 是只读观测，
            # 多试一次无害；断连/超时类即使救不回来，也只是多花约 1 秒。
            with stage("dump_retry"):
                # 清掉可能残留的 uiautomator / automation 观测进程
                _adb("shell", "pkill", "-f", "com.android.commands.uiautomator")
                _adb("shell", "pkill", "-f", "com.github.uiautomator")
                time.sleep(1.0)
    raise last_error if last_error else RuntimeError("dump_hierarchy failed")


_TOP_ACTIVITY_RE = r"ActivityRecord\{[^}]*\s+u\d+\s+([\w.]+)/([\w.$]+)[^}]*\}"


def foreground_of(d) -> dict:
    """当前前台应用 {package, activity}。**不用 u2 的 app_current。**

    ## 两个必须绕开它的理由（langgraph-poc 已实测，2026-10-31 移植）

    ### ① 页面过渡期它会返回**旧页面**

      176 的 s5：点周视图空格子，界面 1.1 秒后才跳到 EditCourseActivity，
      而点击后立刻读 app_current 拿到的还是 TimetableActivity ——
      记账 changed=False、模型以为没反应、换格子再点，
      **连点 15 格全判无效**，最后 BLOCKED。同一坐标手动点能进。

      26/46 那条 235 个事件的运行也是这个形态：
        「第2次点新建（第1次未跳转）」「重建日程事件（上次未保存）」
      —— 全是「读前台读早了 → 以为没跳转 → 重做」。

    ### ② 本机型它慢 43 倍

      `dumpsys window windows` 在本 ROM **没有 mCurrentFocus 输出**，
      于是 adbutils 退到 `dumpsys activity top`（很啰嗦，一次要好几秒）。
      实测：u2.app_current 5388ms，下面这条 125ms。

    ## 三级回退（和 AiAgentTest 一致）

      ① `topResumedActivity=ActivityRecord{... u0 pkg/.Act ...}`  最精准
      ② `mResumedActivity: ActivityRecord{...}`                  老 ROM
      ③ `ResumedActivity: ActivityRecord{...}`                   定制 ROM

    activity 统一补全成全名（dumpsys 里常写 `.foo.BarActivity` 省略包名）。

    拿不到返回 {}，让上层按"不知道当前在哪"处理，而不是停摆。
    """
    import re as _re
    try:
        out = d.shell("dumpsys activity activities")
    except Exception:  # noqa: BLE001
        return {}
    # ⚠️ u2 的 shell() 返回 ShellResponse 对象，不是 str。
    #    只判 isinstance(out, str) 会永远 False → 静默返回 {} → 表现为"读不到前台"，
    #    比报错更难查。两种形态都收。
    text = getattr(out, "output", None)
    if text is None and isinstance(out, str):
        text = out
    if not isinstance(text, str):
        return {}
    for pat in (r"topResumedActivity=" + _TOP_ACTIVITY_RE,
                r"mResumedActivity:\s*" + _TOP_ACTIVITY_RE,
                r"ResumedActivity:\s*" + _TOP_ACTIVITY_RE):
        m = _re.search(pat, text)
        if not m:
            continue
        pkg, act = m.group(1), m.group(2)
        if act.startswith("."):
            act = pkg + act
        elif "." not in act:
            act = f"{pkg}.{act}"
        return {"package": pkg, "activity": act}
    return {}


def capture(d: "u2.Device", png: Path, xml: Path, meta: Path,
            extra: dict | None = None,
            event: dict | None = None) -> dict:
    """截图 + dump + 前台状态，落盘并返回摘要 dict。

    event={"kind","tool","detail","duration_ms"} 时自动写入当前会话事件流。
    """
    with stage("screenshot"):
        shot = d.screenshot()
    with stage("png_save"):
        shot.save(png)
    with stage("ui_dump"):
        xml_text, dump_attempts = _dump_hierarchy(d, xml)
    with stage("rotation"):
        rotation = _rotation(d, shot)
    with stage("xml_save"):
        xml.write_text(xml_text, encoding="utf-8")
    with stage("foreground"):
        # 走 dumpsys，不走 u2.app_current —— 见 foreground_of 的说明
        cur = foreground_of(d)
    info = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "package": cur.get("package"),
        "activity": cur.get("activity"),
        "rotation": rotation,
        "size": list(shot.size),
    }
    if dump_attempts > 1:
        info["dump_attempts"] = dump_attempts  # 留痕：这次是清理残留后救回来的
    if extra:
        info.update(extra)
    info["call_id"] = CALL_ID
    info["timing"] = timing_snapshot()
    # ★ N-38：meta.json 是证据目录里唯一长期留存的「这一步怎么来的」记录。
    #   `execution_state`（executed / may_have_executed / unknown）原来只写进
    #   `storage/calls/<sid>/<call_id>.json` 那个账本 —— 事后单看某个 step 的
    #   证据目录，没法判断这一帧是「动作做完之后拍的」还是「不确定做没做」。
    #   真库 6245 份 meta.json 里 0 份有这个字段。
    info["execution_state"] = runtime.EXECUTION_STATE
    with stage("meta_save"):
        meta.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    if event is not None:
        log_auto(event["kind"], event["tool"], event["detail"], info,
                 rel(png), event.get("duration_ms"), event.get("started_at"))
    return info


# ---------- dump 摘要 ----------

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


@timed("screen_signature")
def npm_identity(xml_text: str, fg_package: str | None = None,
                 limit: int = 80) -> list[str]:
    """给一屏算一个**身份签名**：页面上出现过的 `kind=value` 短串集合。

    用途：判断一个快照里出现了哪些「识别键」形式的键
    （形如 `rid=btnCreateManually` / `text=全部课程表`）。

    为什么存签名而不是存 nodes：签名是几十个短串（可随事件落库），
    nodes 是上百个对象（落库太占地方）。
    """
    import xml.etree.ElementTree as ET
    out: list[str] = []
    seen: set[str] = set()
    try:
        root = ET.fromstring(xml_text)
    except Exception:  # noqa: BLE001
        return out
    for el in root.iter("node"):
        a = el.attrib
        if fg_package and a.get("package") and a.get("package") != fg_package:
            continue
        rid = (a.get("resource-id") or "").split("/")[-1]
        if rid and f"rid={rid}" not in seen:
            seen.add(f"rid={rid}")
            out.append(f"rid={rid}")
        t = (a.get("text") or "").strip()
        if t and f"text={t}" not in seen:
            seen.add(f"text={t}")
            out.append(f"text={t}")
        d = (a.get("content-desc") or "").strip()
        if d and f"desc={d}" not in seen:
            seen.add(f"desc={d}")
            out.append(f"desc={d}")
        if len(out) >= limit:
            break
    return out


@timed("node_labels")
def labeled_nodes(xml_text: str, fg_package: str | None = None) -> list[tuple]:
    """取页面上**有文字的节点**位置：[(center, text), ...]。

    用途：给 `next_targets` 做"子节点文字冒泡" —— 可点容器自己没有文字时，
    用这些文字的位置反查它属于哪个可点节点。
    """
    import xml.etree.ElementTree as ET
    out = []
    try:
        root = ET.fromstring(xml_text)
    except Exception:  # noqa: BLE001
        return out
    for el in root.iter("node"):
        a = el.attrib
        if fg_package and a.get("package") and a.get("package") != fg_package:
            continue
        t = (a.get("text") or "").strip()
        if not t:
            continue
        m = _BOUNDS_RE.search(a.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        out.append(((x1 + x2) // 2, (y1 + y2) // 2, t))
    return out


@timed("next_targets")
def next_targets(nodes: list[dict], limit: int = 12,
                 labeled: list[tuple] | None = None) -> list[dict]:
    """从 nodes 里挑出"下一步最可能点的目标"，给一份**精简可点清单**。

    ⚠️ 为什么需要（真实教训，被同一个人纠正多次）：
    AI 的执行循环常变成「act → observe 拿坐标 → act → observe …」——
    但它其实**不需要**额外 observe：act 返回的 nodes 就是动作后的画面。
    多一次 observe = 工具 2s + 决策等待 10~15s，纯粹浪费。

    根因是"下一个目标是什么/在哪"要在一大坨 nodes 里翻，太费劲 →
    干脆另起一次 observe。本函数把这件事变便宜：**直接给精简可点清单**。

    兼容两种 nodes 格式：
      - nav 模式（短键 i/t/r/c/s）：**本身就是可点/可滑动集合**，全部算候选
      - full 模式（完整键 + clickable）：只取 clickable 的

    `labeled`：`[(center, text), ...]` —— 页面上的**文字节点**位置。
    可点容器常常自己没有文字（文字在子节点里，如菜单项、列表行），
    此时用**空间包含**把子节点文字认领给该可点节点（冒泡），
    否则清单里会出现一堆"没有标签只有坐标"的项，AI 仍得回去翻 nodes。
    """
    def _bubble(c) -> str:
        """找出位于该可点节点范围内的文字（取最长的一条）。"""
        if not labeled:
            return ""
        cx, cy = c[0], c[1]
        best = ""
        for lx, ly, lt in labeled:
            # 文字中心落在可点节点附近（容器通常比文字大，用宽容的邻近判定）
            if abs(lx - cx) <= 400 and abs(ly - cy) <= 80 and len(lt) > len(best):
                best = lt
        return best

    cands = []
    seen = set()
    for n in nodes:
        # nav 模式没有 clickable 字段（短键格式本身就是筛选过的），full 模式才判
        if "clickable" in n and not n.get("clickable"):
            continue
        c = n.get("center") or n.get("c")
        if not c:
            continue
        text = n.get("text") or n.get("t") or ""
        desc = n.get("desc") or ""
        rid = n.get("rid") or n.get("r") or ""
        if not text and not desc:
            text = _bubble(c)          # 容器无文字 → 从子节点冒泡
        key = (tuple(c), text, rid)
        if key in seen:
            continue
        seen.add(key)
        # 有语义的优先；三无的（纯容器/无描述图标）排后
        score = (3 if text else 0) + (2 if desc else 0) + (1 if rid else 0)
        item = {"c": list(c)}
        if text:
            item["t"] = text
        if desc:
            item["d"] = desc
        if rid:
            item["r"] = rid.split("/")[-1]
        if n.get("scrollable") or n.get("s"):
            item["s"] = True
        cands.append((score, item))
    cands.sort(key=lambda x: -x[0])
    return [c[1] for c in cands[:limit]]


# 装饰性系统界面：状态栏 / 导航栏 / 桌面 taskbar。
# 这些节点与"被测 App 的界面"无关，纯噪音（实测在某 App 页占 full 节点的 72%）。
_DECOR_PKGS = ("com.android.systemui", "com.zui.launcher", "com.android.launcher",
               "com.android.launcher3")


@timed("node_summary")
def summarize_xml(xml_text: str, max_nodes: int = 300,
                  mode: str = "nav", fg_package: str | None = None,
                  texts_out: list | None = None) -> list[dict]:
    """把 UI 树压成给 LLM 读的节点列表。

    两种模式（实测同一屏 3840×2560 的压缩效果）：
      mode="nav"  —— **导航模式（默认）**：只给**可点 + 可滑动**的节点，字段名用短键。
                     可滑动容器必须留（不可点但能滑，正是"该往哪滑"的线索）；
                     实测 62 节点/6826 字符 → 9 节点/509 字符（省 93%）。
                     nav 字段：i=下标 t=文字 r=rid 末段 c=中心坐标
                             s=可滑动 off=不可用 checked/selected=选中态
      mode="full" —— **检查模式**：给全部有语义的节点（clickable/scrollable/
                     有 rid/text/desc），字段名完整。断言"页面上出现了什么文字"
                     时必须用这个，否则会漏判（nav 不含不可点的文本节点）。

    过滤（fg_package 非空时启用）：**只保留前台包自己的节点**，
    丢掉其它包的（状态栏/导航栏/桌面 taskbar 等装饰）。

    ⚠️ 为什么按"前台包"过滤而不是"被测包"：被测 App 崩溃后前台会回落到桌面、
    权限弹窗宿主是 permissioncontroller、流程跳到相机/图库——这些时刻前台包
    **本来就不是被测包**，若按被测包过滤会把整个屏幕滤空，崩溃和弹窗就看不见了。
    按前台包过滤则天然兼容：屏幕上是什么，就保留什么。

    为什么要分模式 + 过滤：nodes 每步都进 LLM 上下文，导航时给全量是纯浪费。

    texts_out（可选，传一个 list 进来就地填充）：
      nav 模式只留可点/可滑节点，**屏幕上不可点的文字全被丢掉** ——
      而「某字段/某功能在不在」恰恰要靠这些文字判断。实测「设置-日期和时间」页
      nav 只回 21 个节点、t 大量为空，屏幕上 25 条文字（`时区` / `GMT+08:00 …`）
      一条都没给，AI 只能判「没有」→ 误判「功能不存在」。
      所以把那些文字**去重收集**到 texts_out，由调用方限量回传给 AI。
      实测代价：144 个真实页面平均 +145 字符（中位 11 条），是 full 模式的 1%。
    """
    import xml.etree.ElementTree as ET
    full = (mode == "full")
    nodes: list[dict] = []
    seen_texts: set[str] = set()
    for el in ET.fromstring(xml_text).iter("node"):
        a = el.attrib
        rid, text, desc = a.get("resource-id", ""), a.get("text", ""), a.get("content-desc", "")
        clickable = a.get("clickable") == "true"
        scrollable = a.get("scrollable") == "true"
        if fg_package:
            pkg = a.get("package", "")
            # 只留前台包的节点；节点没标 package 时按装饰包名兜底排除
            if pkg:
                if pkg != fg_package:
                    continue
            elif any(d in rid for d in _DECOR_PKGS):
                continue
        if not full and not (clickable or scrollable):
            # 导航模式：留可点的 + 可滑动的。
            # ⚠️ 必须带 scrollable——不可点但可滑动的容器（列表/滚轮）正是
            # "该往哪滑"的线索；只留 clickable 会让 AI 在长列表里找不到滑动目标。
            #
            # 丢之前先把它的文字收进 texts_out：这些不可点文字正是判断
            # 「某字段/某功能在不在」的唯一依据（见函数 docstring 的实测案例）。
            if texts_out is not None:
                t = (text + " " + desc).strip() if desc else text.strip()
                t = " ".join(t.split())
                if t and t not in seen_texts:
                    seen_texts.add(t)
                    texts_out.append(t[:40])
            continue
        if full and not (clickable or scrollable or rid or text or desc):
            continue                      # 检查模式：跳过纯容器
        m = _BOUNDS_RE.search(a.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2

        if full:
            node = {"bounds": [x1, y1, x2, y2], "center": [cx, cy]}
            if rid:
                node["rid"] = rid
            if text:
                node["text"] = text
            if desc:
                node["desc"] = desc
            if clickable:
                node["clickable"] = True
            if scrollable:
                node["scrollable"] = True
            if a.get("enabled") == "false":
                node["enabled"] = False
            for st in ("checked", "selected"):
                if a.get(st) == "true":
                    node[st] = True
        else:
            # 短键名：i=过滤后列表下标 t=文字 r=rid 末段 c=中心坐标（i 与 dump.xml 序号无关）
            node = {"i": len(nodes), "c": [cx, cy]}
            if text:
                node["t"] = text
            if desc:
                node["t"] = (node.get("t") + " " + desc).strip() if node.get("t") else desc
            if rid:
                node["r"] = rid.split("/")[-1]
            if scrollable:
                node["s"] = True
            if a.get("enabled") == "false":
                node["off"] = True
            for st in ("checked", "selected"):
                if a.get(st) == "true":
                    node[st] = True
        nodes.append(node)
        if len(nodes) >= max_nodes:
            break
    return nodes


TEXTS_CAP = 20


def texts_payload(texts: list) -> dict:
    """把 summarize_xml(texts_out=…) 收到的文字压成回传给 AI 的片段。

    为什么要限量：144 个真实页面实测，不可点文字数中位 7 条、p90 33 条、最多 38 条。
    上限 20 条时 88% 的页面一次拿全（不用再调一次 full），平均只多传 78 字符；
    而 full 一次要 14,500 字符 —— 这个方案是它的 0.5%。

    超过上限不截断丢弃、而是给 `texts_more` 告知还剩多少：
    AI 看到数字才知道「还没看全」，才有理由去调 full。
    **静默截断是这里唯一的坑** —— 截了不说等于又造一次「以为看全了」。
    """
    if not texts:
        return {}
    out: dict = {"texts": texts[:TEXTS_CAP]}
    if len(texts) > TEXTS_CAP:
        out["texts_more"] = len(texts) - TEXTS_CAP
    return out


def filtered_sig(xml_text: str, fg_package: str | None) -> list[str]:
    """算屏幕身份签名，**按前台包算空了就回退不过滤**。

    ⚠️ 为什么需要回退（与 screen_view 同源，真实假阴性）：
    签名只落库不回传给 AI，但它是会话路径、"这步停在哪一页"、浮层检测的唯一依据。
    过滤把整屏滤空时签名也会是空列表 —— 那等于这一步没有身份，
    事后所有依赖"源节点"的整理都会落空。空签名几乎不可能是真的（真空白页也有
    状态栏/导航栏），所以签名为空就按不过滤再算一次。
    """
    sig = npm_identity(xml_text, fg_package)
    if fg_package and not sig:
        sig = npm_identity(xml_text, None)
    return sig


_IME_NAMES = {
    "com.sohu.inputmethod.sogou.oem": "搜狗输入法联想版",
    "com.android.inputmethod.latin": "Android 键盘 (AOSP)",
    "com.github.uiautomator": "AdbKeyboard",
}


def input_method_window(xml_text: str) -> dict | None:
    """从原始 XML 提取输入法窗口边界，不按前台包或导航模式过滤。

    只取每个输入法子树的最外层节点；外层边界无效时不拿内部按键冒充窗口。
    按 XML 顺序返回首个有效窗口；未识别到时返回 None，由 JSON 序列化为 null。
    """
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml_text)
    stack = [(root, frozenset())]
    while stack:
        el, ancestors = stack.pop()
        # 明确不可见的容器及其后代都不代表当前可见窗口。
        if el.get("visible-to-user") == "false":
            continue
        pkg = el.get("package", "")
        if el.tag == "node" and pkg in _IME_NAMES:
            if pkg not in ancestors:
                match = _BOUNDS_RE.fullmatch(el.get("bounds", ""))
                if match:
                    x1, y1, x2, y2 = map(int, match.groups())
                    if x1 < x2 and y1 < y2:
                        return {"package": pkg, "name": _IME_NAMES[pkg],
                                "bounds": [x1, y1, x2, y2]}
            ancestors = ancestors | {pkg}
        # 保持 XML 中的窗口顺序，同包后代不重复生成窗口。
        stack.extend((child, ancestors) for child in reversed(el))
    return None


def screen_view(xml_text: str, *, mode: str = "nav",
                fg_package: str | None = None) -> dict:
    """一屏的完整读法：nodes + 不可点文字 + 可点清单 + 身份签名，**带过滤回退**。

    返回 `{"nodes", "texts", "next", "sig", "filter_fallback", "input_method_window"}`。
    input_method_window 独立读取原始 XML，提供输入法包名、名称和边界，不改变页面节点过滤。

    ⚠️ 过滤回退为什么必须在工具层做（这是最贵的一类假阴性）：
    按"前台包"过滤能天然兼容崩溃回落桌面、权限弹窗、跳转图库这些时刻——
    屏幕上是什么就留什么。但它有一个边界：**屏幕上的内容不属于前台包时**。
    典型三种：权限弹窗宿主是 permissioncontroller、launcher 引导浮层属于
    com.zui.launchersdk、通知栏展开后主体是 systemui。这时按前台包过滤会把
    **整屏滤空**，AI 收到 nodes=[] texts=[] 只能判「什么都没有」。

    实测代价：重放 6098 份历史 dump，112 份（2%）payload 完全为空，
    其中 11 份是 launcher 页面上明明有「立即体验 / 取消」弹窗却返回空白页
    （样本：run_history/6f981802-…/evidence/case117/step23_swipe_to_page1/dump.xml，
    按 launchersdk 过滤有 2 个可点节点，按 launcher 过滤是 0）。
    AI 在空白页上做出的结论（"没有这个功能"）是不可恢复的错判，所以回退放工具层，
    不指望 AI 自己想到去加 --no-filter。

    回退不是静默的：`filter_fallback` 非空时调用方要把它回传给 AI，
    让它知道"这一次看到的是全屏，不止前台包"。
    """
    texts: list = []
    nodes = summarize_xml(xml_text, mode=mode, fg_package=fg_package,
                          texts_out=texts)
    effective = fg_package
    fallback = None
    if fg_package and not nodes and not texts:
        _texts2: list = []
        _nodes2 = summarize_xml(xml_text, mode=mode, fg_package=None,
                                texts_out=_texts2)
        if _nodes2 or _texts2:
            # 只有"不过滤确实有东西"才算回退；两边都空说明屏幕真的空白
            # （纯 Canvas 自绘页 / 加载中），此时不该谎报回退。
            nodes, texts, effective = _nodes2, _texts2, None
            fallback = {
                "filtered_out": fg_package,
                "reason": "按前台包过滤后整屏为空，已自动改为不过滤重算",
                "why": ("屏幕主体不属于前台包：权限弹窗(permissioncontroller)、"
                        "launcher 引导浮层(launchersdk)、通知栏(systemui)都会这样"),
            }
    return {
        "nodes": nodes,
        "texts": texts,
        "next": next_targets(nodes, labeled=labeled_nodes(xml_text, effective)),
        "sig": npm_identity(xml_text, effective),
        "filter_fallback": fallback,
        "input_method_window": input_method_window(xml_text),
    }


def _set_handle_env(raw) -> None:
    """`--handle <sid>` → 本次调用的归属。带了句柄，句柄就是唯一真值。

    工具拿 sid 回库校验两件事，任一不成立就地报错、**不碰设备、不落证据**：
    ① 这个会话还开着吗（`status == "running"`）；
    ② 它自己的运行目录是哪个（`sessions.run_id` → `run_history/<uuid>`）。

    通过后把 sid 与运行目录写进本进程环境 —— `ANDROID_TEST_SESSION_ID` /
    `ANDROID_TEST_RECORD` 是既有解析链的最优先来源
    （`db.current_session()`、`runtime.current_record_dir()` 都先看 env），
    所以只在这里写一次，act/observe/read/state 全链路无需各自改造就都认这个句柄。

    没带句柄时什么都不做：归属退到 `storage/current_session` 里那个会话号
    （人工在终端上直接跑工具时的默认落点），同样由库派生运行目录。
    """
    text = str(raw).strip().lstrip("#")
    if not text.isdigit():
        _reject_handle(f"句柄「{raw}」不是会话编号：`--handle` 只收 session.py start "
                       f"返回的 sid（纯数字）", raw)
        return
    sid = int(text)
    from db import get_db, run_dir_path
    row = get_db().get_session(sid) or {}
    if not row:
        _reject_handle(f"句柄 #{sid} 在库里不存在（会话没建起来，或编号拿错了）", raw)
    status = row.get("status")
    if status != "running":
        _reject_handle(f"会话 #{sid} 已不在运行中（status={status}，"
                       f"finished_at={row.get('finished_at')}）：本次调用被拒绝，"
                       f"证据不会落进任何会话", raw)
    run = run_dir_path(row.get("run_id"))
    if run is None or not run.is_dir():
        _reject_handle(f"会话 #{sid} 的运行目录已回收（run_id={row.get('run_id')}）："
                       f"证据无处可落", raw)
    os.environ["ANDROID_TEST_SESSION_ID"] = str(sid)
    os.environ["ANDROID_TEST_RECORD"] = str(run)


class _HandleAction(argparse.Action):
    """解析到 `--handle` 就地生效 —— 不在六个工具里各插一行调用。

    为什么在 action 里做而不是等 `parse_args()` 返回后再由调用方补一步：
    那样六个工具各要补一行，漏一个就是"参数收下了、归属没换"的静默失效 ——
    而这类漏写恰恰发生在最不该漏的设备动作路径上。
    """

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        _set_handle_env(values)


def _handle_arg(p):
    """`--handle` 的**唯一**定义处。"""
    return p.add_argument("--handle", action=_HandleAction, default=None,
                         help="会话归属句柄：session.py start 返回的 sid。"
                              "带上它，本次调用的证据只落进该会话的运行目录，"
                              "会话已收尾则直接拒绝执行")


def add_common_args(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
    p.add_argument("--serial", default=None, help="多设备时指定 adb serial")
    p.add_argument("--dir", default=None, help="证据根目录（默认 storage/evidence）")
    p.add_argument("--name", default=None,
                   help="证据名，如 case172/step01；缺省自动派生 <会话id>/step<N>")
    p.add_argument("--full", action="store_true",
                   help="nodes 给全量语义节点（检查模式；默认导航模式，只给可点/可滑动节点）")
    p.add_argument("--no-filter", action="store_true", dest="no_filter",
                   help="不过滤系统界面节点（默认只保留当前前台包的节点）")
    p.add_argument("--settle", type=int, default=500,
                   help="动作后稳定窗口毫秒数，默认 500（仅 act 用）")
    p.add_argument("--perm-action", default=None, choices=["grant", "deny"],
                   dest="perm_action",
                   help="声明权限意图（**仅 act 用**）：测「拒绝」路径时才需要，"
                        "不声明默认点同意")
    p.add_argument("--perm", default=None,
                   help="配合 --perm-action：权限类型标记（如 media_images/camera）")
    _handle_arg(p)
    p.add_argument("--expect", default=None, dest="expect", type=_expect_arg,
                   help="检查点（**仅 act 用**）：动作后校验落点。"
                        "形如 activity=EditTimetableActivity 或 rid=et_schedule_name，"
                        "逗号=AND、竖线=任一。由工具判。"
                        "只认 activity/rid/text/desc 四种键，写别的键会在解析参数时直接报错")
    return p


def _expect_arg(spec: str) -> str:
    """`--expect` 的 argparse 校验器：**在校验 argv 时**就把写法错拦住。

    为什么放在这里而不是等到判定那一刻：检查点解析发生在动作已经做完之后，
    那时设备已经被点过了。写法写错就得重跑一次动作 —— 而这是纯粹的输入错误，
    应该在碰设备之前失败。

    顺带一条：`--expect` 写上但内容全会失效，曾经是**静默的**——
    `parse_expect` 丢掉不认识的键，`evaluate` 收到空条件返回
    `{checked: false, ok: true}`，于是「我写了检查点」和「我没写」在结果上
    一模一样。宁可在这里报错。
    """
    import checkpoint
    try:
        checkpoint.parse_expect(spec)
    except checkpoint.ExpectSpecError as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    return spec


def add_common_args_all_subcommands(p: argparse.ArgumentParser) -> None:
    """把全部公共参数也挂到每个子命令上（须在 add_subparsers 之后调）。

    ⚠️ 背景：argparse 的父级参数**只能写在子命令之前**，于是
    `act.py tap --serial X` 报 unrecognized arguments，而
    `observe.py --serial X` 却正常——同一份 SKILL.md 说"多设备加 --serial"，
    两个工具的正确写法却不同，AI 必然踩（真实事故）。
    这里给每个子命令再挂一份同名参数，两种位置都能解析。

    ⚠️⚠️ 关键坑（踩过，务必保留 SUPPRESS）：
    argparse 解析时**父子同名 dest 会互相覆盖**——子解析器先以默认值写入
    namespace，父级再解析时（若参数写在前面）又被子命令的默认值盖回去，
    结果是"命令不报错、但值丢了"。实测 `--perm-action grant` 写在子命令前时
    解析结果为 None，意图静默失效。
    解法：子命令上的同名参数一律 `default=argparse.SUPPRESS`——
    这样**只有显式传了该 flag 才会写入 namespace**，没传就不碰父级的值。
    """
    specs = [
        ("--serial", {"default": argparse.SUPPRESS, "help": argparse.SUPPRESS}),
        ("--dir", {"default": argparse.SUPPRESS, "help": argparse.SUPPRESS}),
        ("--name", {"default": argparse.SUPPRESS, "help": argparse.SUPPRESS}),
        ("--full", {"action": "store_true", "default": argparse.SUPPRESS,
                    "help": argparse.SUPPRESS}),
        ("--no-filter", {"action": "store_true", "dest": "no_filter",
                         "default": argparse.SUPPRESS, "help": argparse.SUPPRESS}),
        ("--settle", {"type": int, "default": argparse.SUPPRESS,
                      "help": argparse.SUPPRESS}),
        ("--perm-action", {"default": argparse.SUPPRESS,
                           "choices": ["grant", "deny"],
                           "dest": "perm_action", "help": argparse.SUPPRESS}),
        ("--perm", {"default": argparse.SUPPRESS, "help": argparse.SUPPRESS}),
        ("--expect", {"type": _expect_arg, "default": argparse.SUPPRESS,
                      "dest": "expect", "help": argparse.SUPPRESS}),
        ("--handle", {"action": _HandleAction, "default": argparse.SUPPRESS,
                      "help": argparse.SUPPRESS}),
    ]
    subparsers = [a for a in p._actions if isinstance(a, argparse._SubParsersAction)]
    for sp in subparsers:
        for choice in sp.choices.values():
            existing = getattr(choice, "_option_string_actions", {})
            for flag, kw in specs:
                if flag not in existing:
                    choice.add_argument(flag, **kw)


_HANDLE_REJECT_LOG = "handle_rejections.log"


def _reject_handle(msg: str, raw: str | None) -> None:
    """句柄不可用 → 报错退出（**不碰设备、不落任何证据**）。

    为什么不退到磁盘指针：退回去就等于"把证据写进别人家"，那正是句柄要根治的
    失效模式。宁可这一次调用白跑、让调用方重新 start。

    为什么不走 emit(ok=False)：emit 的失败台账 `_log_tool_fail` 按**当前会话**
    落账，而"当前会话"正是本次要拒绝裁决的那个指针 —— 用它记账等于把 A 的
    失败算到 B 头上。这里单独记一份 `storage/handle_rejections.log`，
    与 guard_rejections.log 同构（谁在什么时候被拒、拒于哪一步）。
    """
    line = (f"{datetime.now().isoformat(timespec='seconds')}\t"
            f"handle={raw!r}\ttool={Path(sys.argv[0]).name}\t{msg}")
    try:
        with (STORAGE_DIR / _HANDLE_REJECT_LOG).open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass  # 旁路台账，写不进也不能盖掉报错本身
    print(json.dumps({"ok": False, "handle_rejected": True, "error": msg,
                      "hint": ("先 `session.py start --case <编号>` 拿新 sid，"
                               "之后每次设备调用都带 handle=<新 sid>")},
                     ensure_ascii=False))
    raise SystemExit(2)


def emit(ok: bool, payload: dict) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # Windows 控制台默认 GBK
    except AttributeError:
        pass
    if ok:
        runtime.execution("executed")
    result = {"ok": ok, **payload, "call_id": CALL_ID,
              "event_ids": list(EVENT_IDS), "execution_state": runtime.EXECUTION_STATE}
    if not ok:
        _log_tool_fail(result)
    with stage("serialization"):
        # **紧凑输出，不要 indent=2**：缩进会占掉近一半体积（实测一条 act 返回
        # 2,739 字符里 1,335 是空格）。AI 读紧凑 JSON 没问题，人要看时
        # 有 meta.json（仍 indent=2）和 webui 页面两条路。
        text = json.dumps(result, ensure_ascii=False,
                          separators=(",", ":"))
    timing = {**timing_snapshot(), "response_bytes": len((text + "\n").encode("utf-8"))}
    timing_file = os.environ.get("ANDROID_TEST_TIMING_FILE")
    if timing_file:
        try:
            path = Path(timing_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(timing), encoding="utf-8")
        except OSError as error:
            print(text)
            print(json.dumps({"audit_failed": True, "call_id": CALL_ID,
                              "stage": "timing_write", "error": str(error)}), file=sys.stderr)
            raise SystemExit(1)
    if os.environ.get("ANDROID_TEST_VERBOSE_TIMING") == "1":
        result["timing"] = timing
        text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)


def _log_tool_fail(result: dict) -> None:
    """★ 异常标注数据源（2026-12-04）：失败的工具调用也落库（kind='tool_fail'）。

    原先失败调用只 print ok:false，库里零痕迹 —— finish 看不出「执行者失败后
    重试了几次」、也看不出「vision 通道中途不可用」。#367 的教训：靠 summary
    自觉申报会漏，聚合必须发生在代码里。
    三类不落：guard 拒绝（rejected=True，那是 guard_rejections.log 的职责）、
    session.py 自身（CLI 管线错误，不是设备动作）、无活跃会话（log_auto 自跳过）。
    落账失败绝不阻塞报错本身 —— 它是旁路台账，不是判定。"""
    try:
        if result.get("rejected"):
            return
        tool = Path(sys.argv[0]).stem or "unknown"
        if tool in ("session", "db", "common", "run"):
            return
        err = str(result.get("error") or "")[:400]
        log_auto("tool_fail", tool, err,
                 {"error": err, "call_id": result.get("call_id")})
    except Exception:  # noqa: BLE001
        pass


def fail(msg: str, *, rejected: bool = False) -> None:
    emit(False, {"error": msg, **({"rejected": True} if rejected else {})})
    sys.exit(1)


def guard_terminated(tool: str) -> None:
    """硬性拦截：会话已收尾或因崩溃终止时，拒绝执行任何观测/动作。

    ⚠️ 用户明确要求："发现 Crash/ANR 就直接停止这个 case 的执行，不要做多余的事"。
    只发 `terminate` 信号靠 AI 自觉是不够的——AI 可能仍去截图/点击，
    产生不可信数据和无谓动作。故在工具入口硬拦。

    **两条判据缺一不可**：
      1. 会话有终止标记（崩溃/ANR/工具自身异常）；
      2. 会话 `status` 不是 running —— 已经 finish 成 PASS/FAIL/BLOCKED/ERROR，
         或被人从 WebUI 改了状态。

    第 2 条是后来补的：原来只查第 1 条，于是「已收尾」的会话只要没走崩溃那条路，
    就还能继续往里写事件 —— 结论已经落库，事件却还在长，事后按事件回看
    会和结论对不上，而且全程没有任何报错。

    放行方式：session.py resume --id <N> --note "<为什么还能继续>"
    （人工确认是偶发、或已恢复前置后才用）。

    **未开会话同样拒绝**（2026-12-03 fail-closed）：所有碰设备的工具
    都必须在会话生命周期内使用；免会话的只有 android_env / doctor 这类只读探测。
    """
    try:
        runtime.execution("not_executed")
        from db import current_session, get_db
        sid = current_session()
        if not sid:
            # ★ fail-closed（2026-12-03 用户裁决「只要操作设备的一律拒绝」）。
            #   旧行为是无会话静默放行 —— #367 事故的温床：设备动作发生了、
            #   证据和事件流却没有归属，全程零报错。
            emit(False, {
                "rejected": True,
                "error": f"无活跃会话：拒绝执行 {tool}（设备操作 fail-closed）",
                "hint": ("先开会话：session.py start --case <编号>。"
                         "刚 finish 过就不要再碰设备 —— 那个 handle 已失效，"
                         "工具会拒绝。只探环境用 android_env（不碰 UI、免会话）。"),
            })
            sys.exit(3)
        if recording_issues(STORAGE_DIR, sid):
            fail(f"Session {sid} has incomplete recording. Resolve it and finish ERROR/BLOCKED; do not replay actions.", rejected=True)
        dbase = get_db()
        reason = dbase.get_termination(sid)
        status = _session_status(dbase, sid)
    except (OSError, ValueError, sqlite3.Error) as error:
        fail(f"Cannot verify session guard: {error}")
    if reason:
        emit(False, {
            "terminated": True,
            "rejected": True,
            "session_id": sid,
            "error": f"会话 #{sid} 已终止，拒绝执行 {tool}",
            "reason": reason,
            "hint": ("被测/关联包已崩溃/ANR —— 本 case 到此结束，不要做多余的事。"
                     "请记 FAIL 结论（有清单用 check --status FAIL，没有用 "
                     "finding --status FAIL），再 finish --status FAIL 收尾，"
                     "然后继续下一条用例。（走到这个终态说明崩的是被测/关联包；其它进程崩溃不进终态、也不拖结论。）"),
        })
        sys.exit(3)  # 独立退出码，便于调用方区分"被拦截"与"执行失败"
    if status and status != "running":
        emit(False, {
            "terminated": True,
            "rejected": True,
            "session_id": sid,
            "status": status,
            "error": f"会话 #{sid} 已收尾（{status}），拒绝执行 {tool}",
            "hint": ("这个会话已经有结论了，再往里写事件会让记录和结论对不上。"
                     "要接着跑就开新会话；确认是本会话漏了一步、必须补录，"
                     f"先用 session.py resume --id {sid} --note \"<理由>\" 解封。"),
        })
        sys.exit(3)


def _session_status(dbase, sid: int) -> str | None:
    """只取 status 一列。

    不用 `get_session()`：它会把该会话的 events + findings 全查出来，
    而 `guard_terminated` 是**每次工具调用**都要走的入口，
    为了确认一个状态把上千条事件拖进内存不值当。
    """
    try:
        row = dbase._conn().execute(
            "SELECT status FROM sessions WHERE id=?", (sid,)).fetchone()
    except (sqlite3.Error, AttributeError):
        return None
    return row["status"] if row else None


def settle(sec: float = 0.6) -> None:
    """动作后给画面一个极短的稳定窗口。这是工具层唯一的"等待"，固定且极短。"""
    time.sleep(sec)
