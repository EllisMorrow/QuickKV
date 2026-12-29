# -*- coding: utf-8 -*-
"""Complete QuickKV CLI command parser built purely on stdlib argparse."""
import argparse
import json
from pathlib import Path
import sys

from app.protocol import AppError


def _read_text_input(inline_value=None, file_path=None, from_stdin=False):
    sources = sum(1 for x in (inline_value is not None, bool(file_path), bool(from_stdin)) if x)
    if sources > 1:
        raise AppError("INVALID_ARGUMENT", "内联文本、--file 与 --stdin 不能同时指定。", mutated=False)
    if from_stdin:
        return sys.stdin.read()
    if file_path:
        p = Path(file_path)
        if not p.is_file():
            raise AppError("NOT_FOUND", f"输入文件不存在：{file_path}", mutated=False)
        return p.read_text(encoding="utf-8")
    return inline_value


def _read_json_input(inline_json=None, file_path=None, from_stdin=False):
    raw = _read_text_input(inline_json, file_path, from_stdin)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AppError("INVALID_ARGUMENT", f"JSON 解析失败：{exc}", mutated=False) from exc


def _parse_kv_pairs(pairs):
    result = {}
    for item in pairs or ():
        if "=" not in item:
            raise AppError("INVALID_ARGUMENT", f"变量参数必须为 key=value 格式：{item}", mutated=False)
        k, v = item.split("=", 1)
        result[k] = v
    return result


def _parse_bool_arg(raw):
    low = str(raw).strip().lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off"):
        return False
    raise AppError("INVALID_ARGUMENT", f"无效布尔值：{raw}", mutated=False)


def _parse_json_or_scalar(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _split_csv(raw):
    if raw is None:
        return None
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def _read_jsonl_or_json_requests(inline_text=None, file_path=None, from_stdin=False):
    raw = _read_text_input(inline_text, file_path, from_stdin)
    if raw is None or not str(raw).strip():
        raise AppError(
            "INVALID_ARGUMENT",
            "batch 必须通过 --stdin、--file 或 --json-ops 提供非空 JSONL 或 JSON 数组。",
            mutated=False,
            details={"expected_params": ["--stdin", "--file", "--json-ops"]},
        )
    text = str(raw).strip()
    if text.startswith("[") or (text.startswith("{") and "\n" not in text):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                if isinstance(parsed.get("requests"), list):
                    return parsed["requests"]
                if "op" in parsed:
                    return [parsed]
        except json.JSONDecodeError:
            pass
    # Try whole-document JSON object/array first (handles multi-line pretty JSON)
    if text.startswith("[") or text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict):
                if isinstance(parsed.get("requests"), list):
                    return parsed["requests"]
                if "op" in parsed:
                    return [parsed]
        except json.JSONDecodeError:
            pass
    # Parse JSONL: one JSON object per non-empty line
    items = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise AppError("INVALID_ARGUMENT", f"batch 第 {line_no} 行 JSON 解析失败：{exc}", mutated=False) from exc
        if not isinstance(obj, dict):
            raise AppError("INVALID_ARGUMENT", f"batch 第 {line_no} 行必须为 JSON 对象。", mutated=False)
        items.append(obj)
    return items


def _detect_ui_show_command(raw_argv, bool_flags, value_flags):
    """Detect whether positional tokens invoke ``ui show`` regardless of global flag placement."""
    positionals = []
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok == "--":
            break
        if tok in bool_flags:
            i += 1
            continue
        if tok in value_flags or tok == "--mode":
            i += 2
            continue
        if any(tok.startswith(flag + "=") for flag in (*value_flags, "--mode")):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        positionals.append(tok)
        if len(positionals) >= 2:
            break
        i += 1
    return len(positionals) >= 2 and positionals[0] == "ui" and positionals[1] == "show"


def hoist_global_flags(raw_argv):
    """Allow global flags (--json, --data-root, --mode, --profile, --read-only, etc.) anywhere."""
    bool_flags = {"--json", "--human", "--compact", "--verbose", "--start", "--read-only"}
    value_flags = {"--profile", "--data-root", "--request-id", "--timeout", "--confirm-id"}
    ui_show_modes = {"search", "continuous", "composition"}
    is_ui_show = _detect_ui_show_command(raw_argv, bool_flags, value_flags)

    hoisted = []
    rest = []
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok == "--":
            rest.extend(raw_argv[i:])
            break
        if tok in bool_flags:
            hoisted.append(tok)
            i += 1
            continue
        if tok in value_flags:
            hoisted.append(tok)
            if i + 1 < len(raw_argv):
                hoisted.append(raw_argv[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok == "--mode":
            next_val = raw_argv[i + 1] if i + 1 < len(raw_argv) else None
            if is_ui_show and next_val in ui_show_modes:
                rest.append(tok)
                if next_val is not None:
                    rest.append(next_val)
                    i += 2
                else:
                    i += 1
                continue
            hoisted.append(tok)
            if next_val is not None:
                hoisted.append(next_val)
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("--mode="):
            mode_val = tok.split("=", 1)[1]
            if is_ui_show and mode_val in ui_show_modes:
                rest.append(tok)
            else:
                hoisted.append(tok)
            i += 1
            continue
        matched_eq = next((flag for flag in value_flags if tok.startswith(flag + "=")), None)
        if matched_eq is not None:
            hoisted.append(tok)
            i += 1
            continue
        rest.append(tok)
        i += 1
    return hoisted + rest


class _CliArgumentParser(argparse.ArgumentParser):
    def _collect_expected_params(self):
        expected = []
        for action in getattr(self, "_actions", ()):
            if isinstance(action, argparse._HelpAction):
                continue
            if isinstance(action, argparse._SubParsersAction):
                choices = list((action.choices or {}).keys())
                if choices:
                    expected.extend(choices)
                continue
            if action.option_strings:
                # Prefer the longest (typically --long) option string
                longest = max(action.option_strings, key=len)
                expected.append(longest)
            elif action.dest and action.dest != argparse.SUPPRESS:
                expected.append(action.dest)
        return expected

    def error(self, message):
        details = {"usage": self.format_usage().strip()}
        expected = self._collect_expected_params()
        if expected:
            details["expected_params"] = expected
        raise AppError("INVALID_ARGUMENT", message, mutated=False, details=details)


def build_parser():
    parser = _CliArgumentParser(
        prog="qkv",
        description="QuickKV (Q-KV) CLI — 面向 AI 与自动化的本地完整控制入口（全局参数可置于子命令前或末尾）",
    )
    parser.add_argument("--json", dest="force_json", action="store_true", help="输出纯 JSON 协议信封（推荐 AI 显式传入）")
    parser.add_argument("--human", dest="force_human", action="store_true", help="输出人类可读格式")
    parser.add_argument("--compact", action="store_true", help="紧凑单行 JSON 输出")
    parser.add_argument("--profile", dest="profile", help="目标资料库名称、ID 或绝对路径（默认跟随活跃桌面资料库）")
    parser.add_argument("--data-root", dest="data_root", help="直接指定隔离资料库绝对路径（亦可用 QKV_DATA_ROOT 环境变量）")
    parser.add_argument("--mode", choices=["auto", "ipc", "offline"], default=None, help="执行模式：auto / ipc / offline（亦可用 QKV_MODE 环境变量）")
    parser.add_argument("--read-only", dest="read_only", action="store_true", help="只读保护模式：拒绝一切写操作与外部副作用（亦可用 QKV_READ_ONLY=1）")
    parser.add_argument("--start", dest="auto_start", action="store_true", help="命令需要桌面端但未运行时自动拉起")
    parser.add_argument("--request-id", dest="request_id", help="指定请求 ID（用于超时后幂等重试）")
    parser.add_argument("--confirm-id", dest="confirmation_id", help="传入已经用户亲自批准的一次性高影响操作确认单 ID")
    parser.add_argument("--timeout", dest="timeout_ms", type=int, default=5000, help="IPC 等待超时毫秒数（默认 5000）")
    parser.add_argument("--verbose", action="store_true", help="将诊断日志输出到 stderr")

    sub = parser.add_subparsers(dest="_cmd_group", required=True)

    # --- Top-level shortcuts ---
    sub.add_parser("status", help="查看当前资料库、桌面运行态、授权与统计")
    sub.add_parser("capabilities", help="列出全部可用命令、权限与运行模式")
    p_schema = sub.add_parser("schema", help="输出命令 JSON Schema")
    p_schema.add_argument("command", nargs="?", help="指定命令 op，省略则输出全部")
    sub.add_parser("doctor", help="检查配置、词库、转写规则与组合输入数据库健康状态")

    p_call = sub.add_parser("call", help="直接按 op + JSON 参数调用任意命令（通用 AI 入口）")
    p_call.add_argument("op", help="命令 op，例如 word.search / comp.recognize")
    p_call.add_argument("--args-json", help="JSON 参数对象")
    p_call.add_argument("--args-file", help="从 JSON 文件读取参数")
    p_call.add_argument("--stdin", action="store_true", help="从 stdin 读取 JSON 参数")

    p_batch = sub.add_parser("batch", help="单进程顺序执行多条 JSONL / JSON 数组命令（复用单次 IPC 或离线锁）")
    p_batch.add_argument("--stdin", action="store_true", help="从 stdin 读取 JSONL 或 JSON 数组")
    p_batch.add_argument("--file", help="从文件读取 JSONL 或 JSON 数组")
    p_batch.add_argument("--json-ops", help="内联 JSON 数组或 JSONL 文本")
    p_batch.add_argument("--stop-on-error", action="store_true", help="遇到首条失败命令时立即停止后续执行")

    p_mcp = sub.add_parser("mcp", help="启动基于 stdio 的本地 MCP Server（共用业务层）")
    p_mcp.add_argument("--default-mode", choices=["auto", "ipc", "offline"], default=None)

    # Human-only local TTY confirmation management (never exposed to MCP or `qkv call`)
    p_cfm = sub.add_parser("confirm", help="用户本人审核待确认的高影响操作（仅限交互式终端）")
    cfm_sub = p_cfm.add_subparsers(dest="_cmd_action", required=True)
    cfm_sub.add_parser("list", help="列出当前资料库待确认的高影响操作")
    p_cfma = cfm_sub.add_parser("approve", help="在交互式终端亲自批准指定确认单")
    p_cfma.add_argument("confirmation_id")
    p_cfmr = cfm_sub.add_parser("reject", help="拒绝指定确认单")
    p_cfmr.add_argument("confirmation_id")

    p_search = sub.add_parser("search", help="快速搜索词条（等价于 word search）")
    _add_search_args(p_search)

    # --- app ---
    p_app = sub.add_parser("app", help="桌面实例生命周期管理")
    app_sub = p_app.add_subparsers(dest="_cmd_action", required=True)
    p_app_start = app_sub.add_parser("start", help="启动 QuickKV 桌面端")
    p_app_start.add_argument("--no-wait", action="store_true", help="启动后不等待 IPC 就绪")
    p_app_start.add_argument("--wait-timeout", type=int, default=10000)
    app_sub.add_parser("stop", help="安全退出运行中的 QuickKV 桌面端")
    app_sub.add_parser("restart", help="重启运行中的 QuickKV 桌面端")

    # --- ui ---
    p_ui = sub.add_parser("ui", help="桌面弹窗控制")
    ui_sub = p_ui.add_subparsers(dest="_cmd_action", required=True)
    p_ui_show = ui_sub.add_parser("show", help="呼出弹窗并切换模式")
    p_ui_show.add_argument("--mode", dest="ui_mode", choices=["search", "continuous", "composition"], default="search")
    p_ui_show.add_argument("--query", help="普通搜索模式下预填查询词")
    ui_sub.add_parser("hide", help="隐藏弹窗")
    ui_sub.add_parser("toggle", help="切换弹窗显示")

    # --- profile ---
    p_prof = sub.add_parser("profile", help="用户资料库管理")
    prof_sub = p_prof.add_subparsers(dest="_cmd_action", required=True)
    prof_sub.add_parser("list", help="列出全部资料库")
    prof_sub.add_parser("current", help="查看当前锁定的资料库")
    p_prof_create = prof_sub.add_parser("create", help="新建资料库")
    p_prof_create.add_argument("name")
    p_prof_create.add_argument("--path", help="自定义目录路径")
    p_prof_create.add_argument("--blank", action="store_true", help="创建空白资料库")
    p_prof_add = prof_sub.add_parser("add-existing", help="添加已有自定义资料库目录")
    p_prof_add.add_argument("path")
    p_prof_ren = prof_sub.add_parser("rename", help="重命名资料库")
    p_prof_ren.add_argument("target")
    p_prof_ren.add_argument("name")
    p_prof_pin = prof_sub.add_parser("pin", help="固定资料库到快速切换菜单")
    p_prof_pin.add_argument("target")
    p_prof_unpin = prof_sub.add_parser("unpin", help="取消固定资料库")
    p_prof_unpin.add_argument("target")
    p_prof_sw = prof_sub.add_parser("switch", help="切换默认资料库")
    p_prof_sw.add_argument("target")
    p_prof_sw.add_argument("--restart", action="store_true")
    p_prof_sw.add_argument("--dry-run", action="store_true")
    p_prof_mig = prof_sub.add_parser("migrate", help="迁移当前资料库到 Windows 本地目录")
    p_prof_mig.add_argument("name")
    p_prof_mig.add_argument("--switch", action="store_true")
    p_prof_mig.add_argument("--dry-run", action="store_true")
    p_prof_mig.add_argument("--yes", action="store_true")

    # --- word ---
    p_word = sub.add_parser("word", help="词条检索、增删改、收藏与批处理")
    word_sub = p_word.add_subparsers(dest="_cmd_action", required=True)
    _add_search_args(word_sub.add_parser("search", help="搜索词条"))
    p_wl = word_sub.add_parser("list", help="分页列出词条")
    p_wl.add_argument("--limit", type=int, default=50)
    p_wl.add_argument("--offset", type=int, default=0)
    p_wl.add_argument("--source")
    p_wl.add_argument("--favorite", action="store_true")
    p_wl.add_argument("--has-shortcut", action="store_true")
    p_wl.add_argument("--has-alias", action="store_true")
    p_wl.add_argument("--fields", help="逗号分隔字段列表")
    p_wg = word_sub.add_parser("get", help="获取单条词条详情")
    p_wg.add_argument("entry_id")
    p_wg.add_argument("--fields")
    p_wa = word_sub.add_parser("add", help="新增词条")
    p_wa.add_argument("--target", help="目标词库文件名或绝对路径")
    p_wa.add_argument("--parent")
    p_wa.add_argument("--body")
    p_wa.add_argument("--body-file")
    p_wa.add_argument("--exclude-parent", action="store_true")
    p_wa.add_argument("--shortcut")
    p_wa.add_argument("--alias", help="逗号或顿号分隔别名")
    p_wa.add_argument("--raw")
    p_wa.add_argument("--raw-file")
    p_wa.add_argument("--stdin", action="store_true")
    p_wa.add_argument("--dry-run", action="store_true")
    p_wu = word_sub.add_parser("update", help="更新词条")
    p_wu.add_argument("entry_id")
    p_wu.add_argument("--parent")
    p_wu.add_argument("--body")
    p_wu.add_argument("--body-file")
    p_wu.add_argument("--exclude-parent", type=_parse_bool_arg)
    p_wu.add_argument("--shortcut")
    p_wu.add_argument("--clear-shortcut", action="store_true")
    p_wu.add_argument("--alias")
    p_wu.add_argument("--raw")
    p_wu.add_argument("--raw-file")
    p_wu.add_argument("--stdin", action="store_true")
    p_wu.add_argument("--expected-revision")
    p_wu.add_argument("--dry-run", action="store_true")
    p_wd = word_sub.add_parser("delete", help="删除词条")
    p_wd.add_argument("entry_id")
    p_wd.add_argument("--expected-revision")
    p_wd.add_argument("--dry-run", action="store_true")
    p_wd.add_argument("--yes", action="store_true")
    p_wf = word_sub.add_parser("favorite", help="设置/切换词条收藏")
    p_wf.add_argument("entry_id")
    p_wf.add_argument("--state", choices=["on", "off", "toggle"], default="toggle")
    p_wr = word_sub.add_parser("record-use", help="记录词条使用")
    p_wr.add_argument("entry_id")
    p_wb = word_sub.add_parser("batch", help="批量增删改词条")
    p_wb.add_argument("--file")
    p_wb.add_argument("--stdin", action="store_true")
    p_wb.add_argument("--json-ops")
    p_wb.add_argument("--dry-run", action="store_true")
    p_wb.add_argument("--yes", action="store_true")

    # --- library ---
    p_lib = sub.add_parser("library", help="词库文件/文件夹与自动加载管理")
    lib_sub = p_lib.add_subparsers(dest="_cmd_action", required=True)
    p_ll = lib_sub.add_parser("list", help="列出词库")
    p_ll.add_argument("--type", dest="lib_type", choices=["all", "manual", "auto"], default="all")
    lib_sub.add_parser("writable-targets", help="列出可写目标词库")
    p_laf = lib_sub.add_parser("add-file", help="添加手动词库文件")
    p_laf.add_argument("path")
    p_lad = lib_sub.add_parser("add-folder", help="添加手动词库文件夹")
    p_lad.add_argument("path")
    p_le = lib_sub.add_parser("enable", help="启用词库")
    p_le.add_argument("path")
    p_ld = lib_sub.add_parser("disable", help="禁用词库")
    p_ld.add_argument("path")
    p_lr = lib_sub.add_parser("remove", help="移除手动词库")
    p_lr.add_argument("path")
    lib_sub.add_parser("scan-auto", help="扫描自动加载目录")
    lib_sub.add_parser("reload", help="重载全部词库")

    # --- template ---
    p_tpl = sub.add_parser("template", help="中文模板解析与渲染")
    tpl_sub = p_tpl.add_subparsers(dest="_cmd_action", required=True)
    p_ti = tpl_sub.add_parser("inspect", help="查看模板输入字段与剪贴板依赖")
    p_ti.add_argument("--entry-id")
    p_ti.add_argument("--text")
    p_ti.add_argument("--file")
    p_ti.add_argument("--stdin", action="store_true")
    p_tr = tpl_sub.add_parser("render", help="渲染模板")
    p_tr.add_argument("--entry-id")
    p_tr.add_argument("--text")
    p_tr.add_argument("--file")
    p_tr.add_argument("--stdin", action="store_true")
    p_tr.add_argument("--var", action="append", default=[], help="变量赋值 key=value，可重复")
    p_tr.add_argument("--vars-json", help="JSON 对象格式的变量集合")
    p_tr.add_argument("--clipboard")
    p_tr.add_argument("--apply-transcription", action="store_true")

    # --- transcribe ---
    p_trn = sub.add_parser("transcribe", help="输出转写规则管理与测试")
    trn_sub = p_trn.add_subparsers(dest="_cmd_action", required=True)
    trn_sub.add_parser("get", help="读取转写配置")
    p_ts = trn_sub.add_parser("set", help="设置转写规则或开关")
    p_ts.add_argument("--rules")
    p_ts.add_argument("--file")
    p_ts.add_argument("--stdin", action="store_true")
    p_ts.add_argument("--enabled", type=_parse_bool_arg)
    p_tv = trn_sub.add_parser("validate", help="校验转写规则语法")
    p_tv.add_argument("--rules")
    p_tv.add_argument("--file")
    p_tv.add_argument("--stdin", action="store_true")
    p_tt = trn_sub.add_parser("test", help="测试转写效果")
    p_tt.add_argument("--text", required=True)
    p_tt.add_argument("--rules")

    # --- output ---
    p_out = sub.add_parser("output", help="词条/文本渲染预览、复制与受控落字")
    out_sub = p_out.add_subparsers(dest="_cmd_action", required=True)
    for name in ("preview", "copy", "paste"):
        po = out_sub.add_parser(name)
        po.add_argument("--entry-id")
        po.add_argument("--text")
        po.add_argument("--file")
        po.add_argument("--stdin", action="store_true")
        po.add_argument("--var", action="append", default=[])
        po.add_argument("--vars-json")
        po.add_argument("--clipboard")
        po.add_argument("--no-transcription", action="store_true")
        if name in ("copy", "paste"):
            po.add_argument("--no-record-use", action="store_true")
        if name == "paste":
            po.add_argument("--paste-mode", choices=["ctrl_v", "ctrl_shift_v", "typing"])
            po.add_argument("--target-hwnd", type=int)
            po.add_argument("--allow-inject", action="store_true")
            po.add_argument("--grace-ms", type=int)
            po.add_argument("--wait", action="store_true", help="等待落字进入终态（keys_sent/cancelled/failed）后返回")
            po.add_argument("--wait-timeout", type=int, default=4000, help="等待终态最大毫秒数")

    p_ops = out_sub.add_parser("paste-status", help="查询落字操作最终结果（keys_sent / cancelled / failed）")
    p_ops.add_argument("operation_id", nargs="?", help="落字操作 ID（省略则列出最近落字记录）")
    p_ops.add_argument("--limit", type=int, default=20)
    p_ops.add_argument("--wait", action="store_true", help="若仍为 pending 则等待直到进入终态")
    p_ops.add_argument("--wait-timeout", type=int, default=4000)

    # --- clipboard ---
    p_clip = sub.add_parser("clipboard", help="剪贴板记忆管理")
    clip_sub = p_clip.add_subparsers(dest="_cmd_action", required=True)
    p_cl = clip_sub.add_parser("list", help="列出剪贴板历史（需用户开启读取授权）")
    p_cl.add_argument("--limit", type=int, default=50)
    p_ca = clip_sub.add_parser("add", help="添加剪贴板历史条目")
    p_ca.add_argument("--text")
    p_ca.add_argument("--stdin", action="store_true")
    p_cm = clip_sub.add_parser("move-to-library", help="转存剪贴板条目到词库")
    p_cm.add_argument("--index", type=int)
    p_cm.add_argument("--hash", dest="content_hash")
    p_cm.add_argument("--target")
    p_cm.add_argument("--keep", action="store_true")
    p_cc = clip_sub.add_parser("clear", help="清空剪贴板历史")
    p_cc.add_argument("--dry-run", action="store_true")
    p_cc.add_argument("--yes", action="store_true")
    p_ccfg = clip_sub.add_parser("config", help="查看或配置剪贴板记忆")
    p_ccfg.add_argument("--enabled", type=_parse_bool_arg)
    p_ccfg.add_argument("--count", type=int)
    p_ccfg.add_argument("--auto-clear", type=_parse_bool_arg)
    p_ccfg.add_argument("--auto-clear-minutes", type=int)

    # --- continuous ---
    p_cont = sub.add_parser("continuous", help="连续联想匹配与草稿控制")
    cont_sub = p_cont.add_subparsers(dest="_cmd_action", required=True)
    p_cmatch = cont_sub.add_parser("match", help="光标前自动联想匹配")
    p_cmatch.add_argument("--before", required=True)
    p_cmatch.add_argument("--after", default="")
    p_cmatch.add_argument("--limit", type=int, default=20)
    p_clookup = cont_sub.add_parser("lookup", help="主动找词（Ctrl+J）")
    p_clookup.add_argument("query")
    p_clookup.add_argument("--limit", type=int, default=20)
    p_cdraft = cont_sub.add_parser("draft", help="在线连续联想草稿控制")
    cd_sub = p_cdraft.add_subparsers(dest="_cmd_subaction", required=True)
    cd_sub.add_parser("get")
    for act in ("set", "append"):
        pa = cd_sub.add_parser(act)
        pa.add_argument("--text")
        pa.add_argument("--file")
        pa.add_argument("--stdin", action="store_true")
    cd_sub.add_parser("clear")
    cd_sub.add_parser("copy")
    p_cdsub = cd_sub.add_parser("submit")
    p_cdsub.add_argument("--paste-mode", choices=["ctrl_v", "ctrl_shift_v", "typing"])
    p_cdsub.add_argument("--target-hwnd", type=int)
    p_cdsub.add_argument("--allow-inject", action="store_true")
    p_cdsub.add_argument("--clear-after", action="store_true")
    p_cdsub.add_argument("--grace-ms", type=int)
    p_cdsub.add_argument("--wait", action="store_true", help="等待落字进入终态后返回")
    p_cdsub.add_argument("--wait-timeout", type=int, default=4000)

    # --- comp ---
    p_comp = sub.add_parser("comp", help="组合输入全量管理")
    comp_sub = p_comp.add_subparsers(dest="_cmd_action", required=True)

    p_crec = comp_sub.add_parser("recognize", help="预览组合词与键值识别结果（支持单文本、多文件与目录批量扫描）")
    p_crec.add_argument("--text")
    p_crec.add_argument("--file", dest="files", action="append", default=[], help="输入 Markdown 文件路径（可重复传入多个文件）")
    p_crec.add_argument("--dir", dest="dir", help="批量扫描目录路径（默认递归扫描 *.md）")
    p_crec.add_argument("--glob", dest="glob", default="*.md", help="配合 --dir 使用的文件匹配模式（默认 *.md）")
    p_crec.add_argument("--no-recursive", dest="no_recursive", action="store_true", help="配合 --dir 使用，仅扫描顶层目录")
    p_crec.add_argument("--stdin", action="store_true")
    p_crec.add_argument("--module")
    p_crec.add_argument("--start", type=int)
    p_crec.add_argument("--end", type=int)
    p_crec.add_argument("--unstructured", action="store_true")
    p_crec.add_argument("--summary-only", dest="summary_only", action="store_true", help="仅返回统计计数与去重词汇总，省略 all_candidates")
    p_crec.add_argument("--strict-prefix-order", dest="strict_prefix_order", action="store_true", help="多前缀乱序时降级为 needs_confirmation")
    p_crec.add_argument("--kv-only", dest="kv_only", action="store_true", help="仅识别结构化键值字段并过滤 Markdown 语法噪声")
    p_crec.add_argument("--ignore-markdown", dest="ignore_markdown", action="store_true", help="忽略 YAML frontmatter、标题、表格、引用与 HTML 锚点")

    p_crel = comp_sub.add_parser("reload-markdown", help="从 Markdown 文本回载并新建模块")
    p_crel.add_argument("--text")
    p_crel.add_argument("--file")
    p_crel.add_argument("--stdin", action="store_true")
    p_crel.add_argument("--name")
    p_crel.add_argument("--no-select", action="store_true")

    p_ccomp = comp_sub.add_parser("compose", help="纯内存只读构造组合输入大纲并逐 token 回检（零草稿副作用）")
    p_ccomp.add_argument("--json", dest="payload_json", help="内联 JSON 对象（含 items 或 nodes）")
    p_ccomp.add_argument("--file", help="从 JSON 文件读取请求")
    p_ccomp.add_argument("--stdin", action="store_true", help="从 stdin 读取 JSON 请求")
    p_ccomp.add_argument("--no-strict-prefix-order", dest="no_strict_prefix_order", action="store_true")
    p_ccomp.add_argument("--indent", default="  ")
    p_ccomp.add_argument("--separator", default="：")

    # comp catalog
    p_ccat = comp_sub.add_parser("catalog", help="组合输入词库清单声明式管理")
    ccat_sub = p_ccat.add_subparsers(dest="_cmd_subaction", required=True)
    pca = ccat_sub.add_parser("apply", help="声明式幂等应用词组/选项/模块清单 JSON")
    pca.add_argument("--manifest-json", help="内联 JSON 清单对象")
    pca.add_argument("--file", help="从 JSON 文件读取清单")
    pca.add_argument("--stdin", action="store_true", help="从 stdin 读取 JSON 清单")
    pca.add_argument("--dry-run", action="store_true", help="仅校验并预览差异，不写入")
    pca.add_argument("--prune", action="store_true", help="删除清单之外的词组/选项/模块（需人工审批）")
    pca.add_argument("--yes", action="store_true")
    pca.add_argument("--no-publish", action="store_true", help="不同步写入专用 Markdown 词库")

    # comp module
    p_cmod = comp_sub.add_parser("module", help="组合输入模块管理")
    cmod_sub = p_cmod.add_subparsers(dest="_cmd_subaction", required=True)
    cmod_sub.add_parser("list")
    pmg = cmod_sub.add_parser("get"); pmg.add_argument("module", nargs="?")
    pmc = cmod_sub.add_parser("create"); pmc.add_argument("name"); pmc.add_argument("--groups"); pmc.add_argument("--shortcut", default=""); pmc.add_argument("--select", action="store_true"); pmc.add_argument("--scope-limited", action="store_true")
    pmu = cmod_sub.add_parser("update"); pmu.add_argument("module"); pmu.add_argument("--name"); pmu.add_argument("--groups"); pmu.add_argument("--shortcut"); pmu.add_argument("--scope-limited", type=_parse_bool_arg); pmu.add_argument("--show-observations", type=_parse_bool_arg)
    pms = cmod_sub.add_parser("select"); pms.add_argument("module")
    pmd = cmod_sub.add_parser("delete"); pmd.add_argument("module"); pmd.add_argument("--dry-run", action="store_true"); pmd.add_argument("--yes", action="store_true")

    # comp group
    p_cgrp = comp_sub.add_parser("group", help="组合输入词组管理")
    cgrp_sub = p_cgrp.add_subparsers(dest="_cmd_subaction", required=True)
    cgrp_sub.add_parser("list")
    pgg = cgrp_sub.add_parser("get"); pgg.add_argument("group")
    pgc = cgrp_sub.add_parser("create"); pgc.add_argument("name"); pgc.add_argument("--kind", choices=["ordinary", "timestamp", "number"], default="ordinary"); pgc.add_argument("--prefixes"); pgc.add_argument("--suffixes"); pgc.add_argument("--numeric-json")
    pgu = cgrp_sub.add_parser("update"); pgu.add_argument("group"); pgu.add_argument("--name"); pgu.add_argument("--prefixes"); pgu.add_argument("--suffixes"); pgu.add_argument("--numeric-json")
    pgd = cgrp_sub.add_parser("delete"); pgd.add_argument("group"); pgd.add_argument("--dry-run", action="store_true"); pgd.add_argument("--yes", action="store_true")

    # comp option
    p_copt = comp_sub.add_parser("option", help="词组内词汇与分类管理")
    copt_sub = p_copt.add_subparsers(dest="_cmd_subaction", required=True)
    poa = copt_sub.add_parser("add"); poa.add_argument("group"); poa.add_argument("text"); poa.add_argument("--parent", default=""); poa.add_argument("--category", action="store_true"); poa.add_argument("--definition", default=""); poa.add_argument("--criteria", default=""); poa.add_argument("--explanation", default=""); poa.add_argument("--counterexample", default=""); poa.add_argument("--pattern", default=""); poa.add_argument("--no-publish", action="store_true")
    pou = copt_sub.add_parser("update"); pou.add_argument("group"); pou.add_argument("option_id"); pou.add_argument("--text"); pou.add_argument("--parent"); pou.add_argument("--category", type=_parse_bool_arg); pou.add_argument("--definition"); pou.add_argument("--criteria"); pou.add_argument("--explanation"); pou.add_argument("--counterexample"); pou.add_argument("--pattern"); pou.add_argument("--no-publish", action="store_true")
    poba = copt_sub.add_parser("batch-add"); poba.add_argument("group"); poba.add_argument("--options-json", help="JSON 数组（字符串或选项对象）"); poba.add_argument("--file", help="从 JSON 文件读取选项数组"); poba.add_argument("--stdin", action="store_true", help="从 stdin 读取选项数组"); poba.add_argument("--skip-duplicates", action="store_true"); poba.add_argument("--no-publish", action="store_true"); poba.add_argument("--dry-run", action="store_true")
    pod = copt_sub.add_parser("delete"); pod.add_argument("group"); pod.add_argument("option_id"); pod.add_argument("--dry-run", action="store_true"); pod.add_argument("--yes", action="store_true")

    # comp doc
    p_cdoc = comp_sub.add_parser("doc", help="模块正文与组合词编辑")
    cdoc_sub = p_cdoc.add_subparsers(dest="_cmd_subaction", required=True)
    pdg = cdoc_sub.add_parser("get"); pdg.add_argument("--module")
    pds = cdoc_sub.add_parser("set"); pds.add_argument("--module"); pds.add_argument("--text"); pds.add_argument("--file"); pds.add_argument("--stdin", action="store_true"); pds.add_argument("--expected-revision", type=int); pds.add_argument("--auto-recognize", action="store_true")
    pdsp = cdoc_sub.add_parser("splice"); pdsp.add_argument("--module"); pdsp.add_argument("--start", type=int); pdsp.add_argument("--end", type=int); pdsp.add_argument("--text", default=""); pdsp.add_argument("--expected-revision", type=int)
    pdit = cdoc_sub.add_parser("insert-token"); pdit.add_argument("--module"); pdit.add_argument("--main-json", required=True); pdit.add_argument("--prefixes-json"); pdit.add_argument("--suffixes-json"); pdit.add_argument("--position", type=int); pdit.add_argument("--expected-revision", type=int)
    pdut = cdoc_sub.add_parser("update-token"); pdut.add_argument("token_id"); pdut.add_argument("--module"); pdut.add_argument("--main-json"); pdut.add_argument("--prefixes-json"); pdut.add_argument("--suffixes-json"); pdut.add_argument("--expected-revision", type=int)
    pdr = cdoc_sub.add_parser("render"); pdr.add_argument("--module"); pdr.add_argument("--raw", action="store_true"); pdr.add_argument("--no-transcription", action="store_true")

    # comp snippet
    p_csnip = comp_sub.add_parser("snippet", help="组合输入片段管理")
    csnip_sub = p_csnip.add_subparsers(dest="_cmd_subaction", required=True)
    psl = csnip_sub.add_parser("list"); psl.add_argument("--module")
    psl.add_argument("--query")
    psl.add_argument("--id")
    psl.add_argument("--summary", action="store_true")
    psl.add_argument("--limit", type=int)
    psc = csnip_sub.add_parser("create"); psc.add_argument("name"); psc.add_argument("--module"); psc.add_argument("--text"); psc.add_argument("--file"); psc.add_argument("--stdin", action="store_true"); psc.add_argument("--line-index", type=int)
    psi = csnip_sub.add_parser("insert"); psi.add_argument("snippet_ids", nargs="+"); psi.add_argument("--module"); psi.add_argument("--position", type=int); psi.add_argument("--expected-revision", type=int)
    psd = csnip_sub.add_parser("delete"); psd.add_argument("snippet_id"); psd.add_argument("--dry-run", action="store_true"); psd.add_argument("--yes", action="store_true")

    # comp framework
    p_cfw = comp_sub.add_parser("framework", help="观察框架管理")
    cfw_sub = p_cfw.add_subparsers(dest="_cmd_subaction", required=True)
    cfw_sub.add_parser("list")
    pfws = cfw_sub.add_parser("save"); pfws.add_argument("name"); pfws.add_argument("--paths", required=True, help="逗号分隔路径列表"); pfws.add_argument("--id")
    pfwst = cfw_sub.add_parser("status"); pfwst.add_argument("--module"); pfwst.add_argument("--root-line", type=int, default=0); pfwst.add_argument("--framework-id")

    # comp pref
    p_cpr = comp_sub.add_parser("pref", help="组合输入偏好设置")
    cpr_sub = p_cpr.add_subparsers(dest="_cmd_subaction", required=True)
    cpr_sub.add_parser("get")
    pprs = cpr_sub.add_parser("set"); pprs.add_argument("key"); pprs.add_argument("value")

    # comp backup
    p_cbk = comp_sub.add_parser("backup", help="组合输入备份与恢复")
    cbk_sub = p_cbk.add_subparsers(dest="_cmd_subaction", required=True)
    cbk_sub.add_parser("list")
    pbc = cbk_sub.add_parser("create"); pbc.add_argument("--name", default="CLI 手动备份"); pbc.add_argument("--no-drafts", action="store_true")
    pbv = cbk_sub.add_parser("verify"); pbv.add_argument("path")
    pbr = cbk_sub.add_parser("restore"); pbr.add_argument("path"); pbr.add_argument("--include-drafts", action="store_true"); pbr.add_argument("--dry-run", action="store_true"); pbr.add_argument("--yes", action="store_true")

    # comp recovery
    p_crc = comp_sub.add_parser("recovery", help="专用词库事务恢复")
    crc_sub = p_crc.add_subparsers(dest="_cmd_subaction", required=True)
    crc_sub.add_parser("status")
    crc_sub.add_parser("recover")
    prre = crc_sub.add_parser("retain-external"); prre.add_argument("--yes", action="store_true")

    # --- config ---
    p_cfg = sub.add_parser("config", help="全局配置管理")
    cfg_sub = p_cfg.add_subparsers(dest="_cmd_action", required=True)
    pcg = cfg_sub.add_parser("get"); pcg.add_argument("key", nargs="?")
    pcs = cfg_sub.add_parser("set"); pcs.add_argument("key"); pcs.add_argument("value")
    pcp = cfg_sub.add_parser("patch"); pcp.add_argument("--json-values"); pcp.add_argument("--file"); pcp.add_argument("--stdin", action="store_true")
    cfg_sub.add_parser("schema")

    return parser


def _add_search_args(p):
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--multi-word", dest="multi_word", action="store_true", default=None)
    p.add_argument("--no-multi-word", dest="multi_word", action="store_false")
    p.add_argument("--pinyin", dest="pinyin", action="store_true", default=None)
    p.add_argument("--no-pinyin", dest="pinyin", action="store_false")
    p.add_argument("--source")
    p.add_argument("--fields", help="逗号分隔输出字段")


def translate_namespace(ns):
    """Translate parsed argparse Namespace into (op, args_dict)."""
    g = ns._cmd_group
    if g == "status":
        return "system.status", {}
    if g == "capabilities":
        return "system.capabilities", {}
    if g == "schema":
        return "system.schema", {"command": ns.command} if ns.command else {}
    if g == "doctor":
        return "system.doctor", {}
    if g == "call":
        payload = _read_json_input(ns.args_json, ns.args_file, ns.stdin)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise AppError("INVALID_ARGUMENT", "call 参数必须为 JSON 对象。", mutated=False)
        return ns.op, payload
    if g == "search":
        return "word.search", {
            "query": ns.query, "limit": ns.limit, "offset": ns.offset,
            "multi_word": ns.multi_word, "pinyin": ns.pinyin,
            "source": ns.source, "fields": _split_csv(ns.fields),
        }

    act = getattr(ns, "_cmd_action", None)
    sub = getattr(ns, "_cmd_subaction", None)

    if g == "app":
        if act == "start":
            return "app.start", {"wait": not ns.no_wait, "wait_timeout_ms": ns.wait_timeout}
        return f"app.{act}", {}

    if g == "ui":
        if act == "show":
            return "ui.show", {"mode": ns.ui_mode, "query": ns.query}
        return f"ui.{act}", {}

    if g == "profile":
        if act in ("list", "current"):
            return f"profile.{act}", {}
        if act == "create":
            return "profile.create", {"name": ns.name, "path": ns.path, "blank": ns.blank}
        if act == "add-existing":
            return "profile.add_existing", {"path": ns.path}
        if act == "rename":
            return "profile.rename", {"target": ns.target, "name": ns.name}
        if act == "pin":
            return "profile.pin", {"target": ns.target, "enabled": True}
        if act == "unpin":
            return "profile.pin", {"target": ns.target, "enabled": False}
        if act == "switch":
            return "profile.switch", {"target": ns.target, "restart": ns.restart, "dry_run": ns.dry_run}
        if act == "migrate":
            return "profile.migrate", {"name": ns.name, "switch": ns.switch, "dry_run": ns.dry_run, "yes": ns.yes}

    if g == "word":
        if act == "search":
            return "word.search", {
                "query": ns.query, "limit": ns.limit, "offset": ns.offset,
                "multi_word": ns.multi_word, "pinyin": ns.pinyin,
                "source": ns.source, "fields": _split_csv(ns.fields),
            }
        if act == "list":
            return "word.list", {
                "limit": ns.limit, "offset": ns.offset, "source": ns.source,
                "favorite": ns.favorite, "has_shortcut": ns.has_shortcut,
                "has_alias": ns.has_alias, "fields": _split_csv(ns.fields),
            }
        if act == "get":
            return "word.get", {"entry_id": ns.entry_id, "fields": _split_csv(ns.fields)}
        if act == "add":
            raw = _read_text_input(ns.raw, ns.raw_file, ns.stdin)
            body = _read_text_input(ns.body, ns.body_file, False)
            aliases = [x.strip() for x in str(ns.alias).replace("、", ",").replace("，", ",").split(",") if x.strip()] if ns.alias else None
            return "word.add", {
                "target": ns.target, "parent": ns.parent, "body": body,
                "exclude_parent": ns.exclude_parent, "shortcut_code": ns.shortcut,
                "aliases": aliases, "raw": raw, "dry_run": ns.dry_run,
            }
        if act == "update":
            raw = _read_text_input(ns.raw, ns.raw_file, ns.stdin)
            body = _read_text_input(ns.body, ns.body_file, False)
            args = {"entry_id": ns.entry_id, "expected_revision": ns.expected_revision, "dry_run": ns.dry_run}
            if raw is not None:
                args["raw"] = raw
            if ns.parent is not None:
                args["parent"] = ns.parent
            if body is not None:
                args["body"] = body
            if ns.exclude_parent is not None:
                args["exclude_parent"] = ns.exclude_parent
            if ns.clear_shortcut:
                args["shortcut_code"] = None
            elif ns.shortcut is not None:
                args["shortcut_code"] = ns.shortcut
            if ns.alias is not None:
                args["aliases"] = [x.strip() for x in str(ns.alias).replace("、", ",").replace("，", ",").split(",") if x.strip()]
            return "word.update", args
        if act == "delete":
            return "word.delete", {"entry_id": ns.entry_id, "expected_revision": ns.expected_revision, "dry_run": ns.dry_run, "yes": ns.yes}
        if act == "favorite":
            return "word.favorite", {"entry_id": ns.entry_id, "state": ns.state}
        if act == "record-use":
            return "word.record_use", {"entry_id": ns.entry_id}
        if act == "batch":
            ops = _read_json_input(ns.json_ops, ns.file, ns.stdin)
            if isinstance(ops, dict) and "operations" in ops:
                ops = ops["operations"]
            return "word.batch", {"operations": ops, "dry_run": ns.dry_run, "yes": ns.yes}

    if g == "library":
        if act == "list":
            return "library.list", {"type": ns.lib_type}
        if act == "writable-targets":
            return "library.writable_targets", {}
        if act in ("add-file", "add-folder", "enable", "disable", "remove"):
            return f"library.{act.replace('-', '_')}", {"path": ns.path}
        return f"library.{act.replace('-', '_')}", {}

    if g == "template":
        text = _read_text_input(ns.text, ns.file, ns.stdin)
        args = {"entry_id": ns.entry_id, "text": text}
        if act == "render":
            variables = {}
            if ns.vars_json:
                parsed = _read_json_input(ns.vars_json)
                if not isinstance(parsed, dict):
                    raise AppError("INVALID_ARGUMENT", "--vars-json 必须为 JSON 对象。", mutated=False)
                variables.update(parsed)
            variables.update(_parse_kv_pairs(ns.var))
            args["variables"] = variables
            args["clipboard"] = ns.clipboard
            args["apply_transcription"] = ns.apply_transcription
        return f"template.{act}", args

    if g == "transcribe":
        if act == "get":
            return "transcribe.get", {}
        if act == "set":
            rules = _read_text_input(ns.rules, ns.file, ns.stdin)
            return "transcribe.set", {"rules": rules, "enabled": ns.enabled}
        if act == "validate":
            rules = _read_text_input(ns.rules, ns.file, ns.stdin)
            return "transcribe.validate", {"rules": rules or ""}
        if act == "test":
            return "transcribe.test", {"text": ns.text, "rules": ns.rules}

    if g == "output":
        if act == "paste-status":
            return "output.paste_status", {
                "operation_id": ns.operation_id,
                "limit": ns.limit,
                "wait": ns.wait,
                "wait_timeout_ms": ns.wait_timeout,
            }
        text = _read_text_input(ns.text, ns.file, ns.stdin)
        variables = {}
        if ns.vars_json:
            parsed = _read_json_input(ns.vars_json)
            if not isinstance(parsed, dict):
                raise AppError("INVALID_ARGUMENT", "--vars-json 必须为 JSON 对象。", mutated=False)
            variables.update(parsed)
        variables.update(_parse_kv_pairs(ns.var))
        args = {
            "entry_id": ns.entry_id,
            "text": text,
            "variables": variables,
            "clipboard": ns.clipboard,
            "apply_transcription": not ns.no_transcription,
        }
        if act in ("copy", "paste"):
            args["record_use"] = not ns.no_record_use
        if act == "paste":
            args["mode"] = ns.paste_mode
            args["target_hwnd"] = ns.target_hwnd
            args["allow_inject"] = ns.allow_inject
            args["grace_ms"] = ns.grace_ms
            args["wait"] = ns.wait
            args["wait_timeout_ms"] = ns.wait_timeout
        return f"output.{act}", args

    if g == "clipboard":
        if act == "list":
            return "clipboard.list", {"limit": ns.limit}
        if act == "add":
            return "clipboard.add", {"text": _read_text_input(ns.text, None, ns.stdin)}
        if act == "move-to-library":
            return "clipboard.move_to_library", {
                "index": ns.index, "content_hash": ns.content_hash,
                "target": ns.target, "remove_from_history": not ns.keep,
            }
        if act == "clear":
            return "clipboard.clear", {"dry_run": ns.dry_run, "yes": ns.yes}
        if act == "config":
            return "clipboard.config", {
                "enabled": ns.enabled, "count": ns.count,
                "auto_clear_enabled": ns.auto_clear, "auto_clear_minutes": ns.auto_clear_minutes,
            }

    if g == "continuous":
        if act == "match":
            return "continuous.match", {"before": ns.before, "after": ns.after, "limit": ns.limit}
        if act == "lookup":
            return "continuous.lookup", {"query": ns.query, "limit": ns.limit}
        if act == "draft":
            if sub in ("get", "clear", "copy"):
                return f"continuous.draft.{sub}", {}
            if sub in ("set", "append"):
                return f"continuous.draft.{sub}", {"text": _read_text_input(ns.text, ns.file, ns.stdin)}
            if sub == "submit":
                return "continuous.draft.submit", {
                    "mode": ns.paste_mode, "target_hwnd": ns.target_hwnd,
                    "allow_inject": ns.allow_inject, "clear_after_submit": ns.clear_after,
                    "grace_ms": ns.grace_ms, "wait": ns.wait, "wait_timeout_ms": ns.wait_timeout,
                }

    if g == "comp":
        if act == "recognize":
            files_list = list(ns.files or [])
            common = {
                "structured": not ns.unstructured,
                "summary_only": ns.summary_only,
                "strict_prefix_order": ns.strict_prefix_order,
                "kv_only": ns.kv_only,
                "ignore_markdown": ns.ignore_markdown,
            }
            if ns.dir or len(files_list) > 1:
                if ns.text is not None or ns.stdin or ns.module is not None:
                    raise AppError("INVALID_ARGUMENT", "批量识别（--dir / 多 --file）不能与 --text、--stdin 或 --module 同时指定。", mutated=False)
                args = {
                    **common,
                    "glob": ns.glob,
                    "recursive": not ns.no_recursive,
                }
                if files_list:
                    args["files"] = files_list
                if ns.dir:
                    args["dir"] = ns.dir
                return "comp.recognize", args
            single_file = files_list[0] if len(files_list) == 1 else None
            return "comp.recognize", {
                "text": _read_text_input(ns.text, single_file, ns.stdin),
                "module": ns.module, "start": ns.start, "end": ns.end,
                **common,
            }
        if act == "reload-markdown":
            return "comp.reload_markdown", {
                "text": _read_text_input(ns.text, ns.file, ns.stdin),
                "name": ns.name, "select": not ns.no_select,
            }
        if act == "compose":
            payload = _read_json_input(ns.payload_json, ns.file, ns.stdin)
            if not isinstance(payload, dict):
                raise AppError("INVALID_ARGUMENT", "comp compose 需要 JSON 对象输入（包含 items 或 nodes）。", mutated=False)
            args = dict(payload)
            if ns.no_strict_prefix_order:
                args["strict_prefix_order"] = False
            elif "strict_prefix_order" not in args:
                args["strict_prefix_order"] = True
            if "indent" not in args:
                args["indent"] = ns.indent
            if "separator" not in args:
                args["separator"] = ns.separator
            return "comp.compose", args
        if act == "catalog":
            if sub == "apply":
                manifest = _read_json_input(ns.manifest_json, ns.file, ns.stdin)
                if not isinstance(manifest, dict):
                    raise AppError(
                        "INVALID_ARGUMENT",
                        "comp catalog apply 必须通过 --manifest-json、--file 或 --stdin 提供 JSON 对象清单。",
                        mutated=False,
                        details={"expected_params": ["--manifest-json", "--file", "--stdin", "--dry-run", "--prune", "--yes", "--no-publish"]},
                    )
                return "comp.catalog.apply", {
                    "manifest": manifest,
                    "dry_run": ns.dry_run,
                    "prune": ns.prune,
                    "yes": ns.yes,
                    "publish_to_library": not ns.no_publish,
                }
        if act == "module":
            if sub == "list":
                return "comp.module.list", {}
            if sub == "get":
                return "comp.module.get", {"module": ns.module}
            if sub == "create":
                return "comp.module.create", {"name": ns.name, "groups": _split_csv(ns.groups) or [], "shortcut": ns.shortcut, "select": ns.select, "scope_limited": ns.scope_limited}
            if sub == "update":
                return "comp.module.update", {"module": ns.module, "name": ns.name, "groups": _split_csv(ns.groups), "shortcut": ns.shortcut, "scope_limited": ns.scope_limited, "show_observations": ns.show_observations}
            if sub == "select":
                return "comp.module.select", {"module": ns.module}
            if sub == "delete":
                return "comp.module.delete", {"module": ns.module, "dry_run": ns.dry_run, "yes": ns.yes}
        if act == "group":
            if sub == "list":
                return "comp.group.list", {}
            if sub == "get":
                return "comp.group.get", {"group": ns.group}
            if sub == "create":
                return "comp.group.create", {"name": ns.name, "kind": ns.kind, "prefixes": _split_csv(ns.prefixes) or [], "suffixes": _split_csv(ns.suffixes) or [], "numeric": _read_json_input(ns.numeric_json)}
            if sub == "update":
                return "comp.group.update", {"group": ns.group, "name": ns.name, "prefixes": _split_csv(ns.prefixes), "suffixes": _split_csv(ns.suffixes), "numeric": _read_json_input(ns.numeric_json)}
            if sub == "delete":
                return "comp.group.delete", {"group": ns.group, "dry_run": ns.dry_run, "yes": ns.yes}
        if act == "option":
            if sub == "add":
                return "comp.option.add", {
                    "group": ns.group, "text": ns.text, "parent": ns.parent, "category": ns.category,
                    "definition": ns.definition, "criteria": ns.criteria, "explanation": ns.explanation,
                    "counterexample": ns.counterexample, "pattern": ns.pattern, "publish_to_library": not ns.no_publish,
                }
            if sub == "update":
                args = {
                    "group": ns.group,
                    "option_id": ns.option_id,
                    "publish_to_library": not ns.no_publish,
                }
                for key in ("text", "parent", "category", "definition", "criteria", "explanation", "counterexample", "pattern"):
                    val = getattr(ns, key, None)
                    if val is not None:
                        args[key] = val
                return "comp.option.update", args
            if sub == "batch-add":
                options = _read_json_input(ns.options_json, ns.file, ns.stdin)
                if isinstance(options, dict) and isinstance(options.get("options"), list):
                    options = options["options"]
                return "comp.option.batch_add", {
                    "group": ns.group,
                    "options": options,
                    "skip_duplicates": ns.skip_duplicates,
                    "publish_to_library": not ns.no_publish,
                    "dry_run": ns.dry_run,
                }
            if sub == "delete":
                return "comp.option.delete", {"group": ns.group, "option_id": ns.option_id, "dry_run": ns.dry_run, "yes": ns.yes}
        if act == "doc":
            if sub == "get":
                return "comp.doc.get", {"module": ns.module}
            if sub == "set":
                return "comp.doc.set", {"module": ns.module, "text": _read_text_input(ns.text, ns.file, ns.stdin), "expected_revision": ns.expected_revision, "auto_recognize": ns.auto_recognize}
            if sub == "splice":
                return "comp.doc.splice", {"module": ns.module, "start": ns.start, "end": ns.end, "text": ns.text, "expected_revision": ns.expected_revision}
            if sub == "insert-token":
                return "comp.doc.insert_token", {
                    "module": ns.module,
                    "main": _read_json_input(ns.main_json),
                    "prefixes": _read_json_input(ns.prefixes_json),
                    "suffixes": _read_json_input(ns.suffixes_json),
                    "position": ns.position, "expected_revision": ns.expected_revision,
                }
            if sub == "update-token":
                return "comp.doc.update_token", {
                    "token_id": ns.token_id, "module": ns.module,
                    "main": _read_json_input(ns.main_json),
                    "prefixes": _read_json_input(ns.prefixes_json),
                    "suffixes": _read_json_input(ns.suffixes_json),
                    "expected_revision": ns.expected_revision,
                }
            if sub == "render":
                return "comp.doc.render", {"module": ns.module, "clean_template": not ns.raw, "apply_transcription": not ns.no_transcription}
        if act == "snippet":
            if sub == "list":
                return "comp.snippet.list", {"module": ns.module, "query": ns.query, "id": ns.id, "summary": ns.summary, "limit": ns.limit}
            if sub == "create":
                return "comp.snippet.create", {"name": ns.name, "module": ns.module, "text": _read_text_input(ns.text, ns.file, ns.stdin), "line_index": ns.line_index}
            if sub == "insert":
                return "comp.snippet.insert", {"snippet_ids": ns.snippet_ids, "module": ns.module, "position": ns.position, "expected_revision": ns.expected_revision}
            if sub == "delete":
                return "comp.snippet.delete", {"snippet_id": ns.snippet_id, "dry_run": ns.dry_run, "yes": ns.yes}
        if act == "framework":
            if sub == "list":
                return "comp.framework.list", {}
            if sub == "save":
                return "comp.framework.save", {"name": ns.name, "paths": _split_csv(ns.paths) or [], "id": ns.id}
            if sub == "status":
                return "comp.framework.status", {"module": ns.module, "root_line": ns.root_line, "framework_id": ns.framework_id}
        if act == "pref":
            if sub == "get":
                return "comp.pref.get", {}
            if sub == "set":
                return "comp.pref.set", {"key": ns.key, "value": _parse_json_or_scalar(ns.value)}
        if act == "backup":
            if sub == "list":
                return "comp.backup.list", {}
            if sub == "create":
                return "comp.backup.create", {"name": ns.name, "include_drafts": not ns.no_drafts}
            if sub == "verify":
                return "comp.backup.verify", {"path": ns.path}
            if sub == "restore":
                return "comp.backup.restore", {"path": ns.path, "include_drafts": ns.include_drafts, "dry_run": ns.dry_run, "yes": ns.yes}
        if act == "recovery":
            if sub == "retain-external":
                return "comp.recovery.retain_external", {"yes": ns.yes}
            return f"comp.recovery.{sub}", {}

    if g == "config":
        if act == "get":
            return "config.get", {"key": ns.key} if ns.key else {}
        if act == "set":
            return "config.set", {"key": ns.key, "value": _parse_json_or_scalar(ns.value)}
        if act == "patch":
            return "config.patch", {"values": _read_json_input(ns.json_values, ns.file, ns.stdin)}
        if act == "schema":
            return "config.schema", {}

    raise AppError("INVALID_ARGUMENT", f"未处理的命令组合：{g} {act} {sub}", mutated=False)
