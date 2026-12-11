"""observe：看一眼。dump UI 树 + 截图 + 前台状态，一次全给，证据落盘。

用法：
  python observe.py --name case172/step01 [--serial xxx] [--dir storage/evidence]
"""
from __future__ import annotations

import argparse

from common import (add_common_args, apply_stdin_args, backfill_package, capture, connect, emit,
                    evidence_paths, fail, guard_terminated, log_auto, log_crash_event, next_targets,
                    labeled_nodes,
                    npm_identity, screen_view, filtered_sig,
                    rel, summarize_xml, texts_payload)
import time
from datetime import datetime
from runtime import execution



# ★ UTF-8 兜底：Windows 控制台默认 GBK，print 一个 ⚠️/✅ 就崩。
#   必须在任何输出之前调用（含 argparse 的报错输出）。
try:
    from common import ensure_utf8_stdio
    ensure_utf8_stdio()
except Exception:  # noqa: BLE001  common 不可用时不要因此崩掉
    pass

def main() -> None:
    p = argparse.ArgumentParser(description="observe：dump + 截图 + 前台状态")
    add_common_args(p)
    apply_stdin_args()   # 支持 --stdin-json（参数走 stdin，避开 Windows 引号问题）
    args = p.parse_args()

    guard_terminated("observe")   # 会话已因崩溃终止 → 拒绝执行

    try:
        d = connect(args.serial)
    except Exception as e:  # noqa: BLE001
        fail(f"设备连接失败: {e}")

    png, xml, meta = evidence_paths(args.dir, args.name)
    t0 = time.perf_counter()
    started_at = datetime.now().isoformat(timespec="milliseconds")
    execution("may_have_executed")

    # ⚠️ observe **不处理权限弹窗**。
    #   observe 是只读操作，它自己不会引发权限申请；在这里点弹窗等于让
    #   「看一眼」去改设备状态，职责错位。而且每步都付一次检测钱（历史
    #   1,139 次 observe × ~1s），为的只是冷启动后那一次可能撞上的框。
    #   权限由两处兜底：① 点击类动作（tap/longclick）走完会顺手点掉弹窗；
    #   ② AI 需要时可以调 android_perm 用 adb 直接授予。

    try:
        info = capture(d, png, xml, meta)
    except Exception as e:  # noqa: BLE001
        fail(f"采集失败: {e}")
    execution("executed")
    detail = "观察屏幕"
    # 和 act 一样带**屏幕身份签名** —— 自动整理路径边时要靠它判"这一步在哪个节点"。
    # ⚠️ observe 也必须带：会话开头往往先 observe（还没有 act），
    # 若它没签名，第一条边的前溯就落空，源节点只能退回裸 activity（真实缺陷）。
    # filtered_sig 内部会在"按前台包过滤后为空"时回退不过滤（同 screen_view 的理由）。
    info = {**info, "sig": filtered_sig(
        xml.read_text(encoding="utf-8"),
        None if getattr(args, "no_filter", False) else info.get("package"))}

    # 崩溃检测：observe 也必须做。
    # ⚠️ 真实事故：App 启动即崩时 AI 只会反复 observe（还没机会 act），
    # 若崩溃检测只挂在 act 上，这个最该被抓到的崩溃反而全程漏抓。
    alert = None
    terminate = False
    try:
        from act import check_crash
        crash = check_crash(d, info.get("package"), png.parent)
    except Exception:  # noqa: BLE001
        crash = None
    # ⚠️ 同 act.py：v 必须在 if 之前初始化，否则正常路径（crash=None）下
    # 末尾 log_crash_event(crash, v, ...) 会抛 UnboundLocalError。
    v = None
    if crash and crash.get("new"):
        from logcat import verdict as crash_verdict
        v = crash_verdict(crash)
        entry = crash.get("entry") or {}
        scope = crash.get("scope")
        info["crash_detected"] = True
        info["crash"] = {"scope": scope, "type": entry.get("type"),
                         "process": entry.get("process"), "time": entry.get("time"),
                         "log_path": crash.get("log_path")}
        if v["blocked"]:
            alert = v["message"]
            terminate = True
            info["blocked"] = True
            # 写会话终态：后续 act/observe/read 会被工具层直接拒绝（硬拦截）
            try:
                from db import current_session, get_db
                sid = current_session()
                if sid:
                    get_db().terminate_session(sid, v["message"])
            except Exception:  # noqa: BLE001
                pass
    duration_ms = round((time.perf_counter() - t0) * 1000)
    info["duration_scope"] = "core operation through capture/signature/crash check; excludes connection, event write and response"
    log_auto("observe", "observe", detail, info, rel(png), duration_ms, started_at)
    log_crash_event(crash, v, info, "observe")

    backfill_package(info.get("package"))
    # 一屏四件一起取：nodes / 不可点文字 / 可点清单 / 签名，**共用过滤回退**。
    # 走 screen_view 的理由见 common.py 里它的 docstring（过滤会把模态弹窗整屏滤空）。
    _view = screen_view(xml.read_text(encoding="utf-8"),
                        mode="full" if getattr(args, "full", False) else "nav",
                        fg_package=None if getattr(args, "no_filter", False)
                        else info.get("package"))
    nodes = _view["nodes"]
    _texts = _view["texts"]
    # 知识卡浮现：`start` 时若还不知道包名，由首个 observe 补上；
    # 之后**每切到一个新的包**再提示一次（按卡键去重，见 common.knowledge_hint_key）。
    #
    # ★ N-05：旧写法是 `if not get_db().knowledge_shown(_sid)` —— 会话级一次性，
    #   首个 observe 提示过就永久静默。实测真库 418/427 会话如此，
    #   于是「日历卡提示过 → 走到系统设置页（有 settings 卡）→ 不再提示」。
    k_hint = None
    try:
        from common import knowledge_hint, knowledge_hint_key
        from db import current_session, get_db
        _sid = current_session()
        if _sid:
            _db = get_db()
            _key = knowledge_hint_key(info.get("package"), info.get("activity"))
            if _key and _key not in _db.knowledge_hint_keys(_sid):
                k_hint = knowledge_hint(info.get("package"),
                                        screen=info.get("activity"))
                # ⚠️ 条件必须是"发出了 hint"而非"有专属卡"：无卡包返回的也是非 None
                # （card=None + system_card 提示），若按 card 判就永远不落标记，
                # 导致**每次 observe 都重复带一遍 system 提示**（实测确认）。
                if k_hint:
                    _db.mark_knowledge_hint(_sid, _key)
    except Exception:  # noqa: BLE001
        k_hint = None
    payload = {
        **info,
        "evidence": {"png": str(png), "xml": str(xml), "meta": str(meta)},
        "next": _view["next"],          # 精简可点清单（与 act 一致）
        "nodes": nodes,
        "nodes_count": len(nodes),
        "input_method_window": _view["input_method_window"],
        "nodes_mode": "full" if getattr(args, "full", False) else "nav",
        **texts_payload(_texts),
        "hint": ("定位降级链：r/rid > d/desc > t/text > c/center（坐标本次 dump 现场派生）。"
                 "`next` 只含**可点控件**；`texts` 是本页不可点文字（去重，最多 20 条）。"
                 "判断「某字段/某功能在不在」看 texts 或 nodes，**不要看 next**。"
                 "判断输入法窗口是否弹出就看 input_method_window 字段。"
                 "texts_more>0 表示还有更多文字没给 —— 要看全就 full=true"),
    }
    if _view["filter_fallback"]:
        # 同 act：过滤回退要显式告知，否则 AI 会在"看不见"的屏幕上判「功能不存在」
        payload["filter_fallback"] = _view["filter_fallback"]
        payload["filter_fallback_hint"] = (
            "⚠️ 本屏按前台包过滤后为空，已自动改为不过滤（nodes 含其它包的节点）。"
            "说明屏幕主体不属于前台 App：权限弹窗/桌面引导浮层/通知栏都会这样。"
            "看 texts 和 nodes 判断实际内容，别因为 filter 不符就判「功能不存在」。")
    # sig / timing 只落盘、不回传给 AI（同 act.py 的理由）：timing 由 capture()
    # 注入到 info，sig 在 L69 加进 info，两者都已随 log_auto 落库。
    payload.pop("sig", None)
    payload.pop("timing", None)
    if k_hint:
        payload["knowledge_hint"] = k_hint
    if alert:
        payload["alert"] = alert
    if terminate:
        # 硬性终止信号：AI 必须立即 finish(FAIL)，不要再发下一个动作
        payload["terminate"] = True
        payload["terminate_reason"] = alert
        payload["hint"] = ("⛔ 检测到被测/关联包崩溃 → 立即停止执行："
                           "记 FAIL（有清单 check --status FAIL / 没有 finding --status FAIL），"
                           "再 session.py finish --status FAIL ...；不要继续下一步")
    emit(True, payload)


if __name__ == "__main__":
    main()
