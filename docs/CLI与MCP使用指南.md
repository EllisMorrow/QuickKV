# QuickKV（Q-KV）CLI 与本地 MCP 使用指南

QuickKV 提供面向 AI Agent 与自动化脚本的命令行入口 `qkv.exe`（源码运行：`python src/cli_main.py`）以及共用同一套业务层、目标库规则、互斥锁、幂等与授权边界的本地 stdio MCP Server（`qkv mcp`）。

## 1. 快速上手（AI 推荐显式传 `--json`）

如果你想把口述整理成每日笔记，可以先看 [用法分享：口述生成每日笔记](../README.md#用法分享口述生成每日笔记)。QuickKV 可以预览组合输入识别结果或录入模块，AI 可通过笔记工具的接口或文件操作保存每日笔记。

```powershell
# 查看当前锁定的资料库、桌面运行态、授权开关与数据统计
qkv status --json

# 发现全部可用命令与权限边界
qkv capabilities --json

# 查词（支持中文、拼音首字母、空格多词、别名）
qkv search xmrb --json

# 新增词条到默认或指定词库
qkv word add --parent "上线检查" --body "1. 备份\n2. 冒烟验证" --shortcut sxjc --alias "发布清单,上线" --json

# 乐观锁更新词条（携带 word get 返回的 source_revision）
qkv word update <entry_id> --parent "上线核对清单" --expected-revision <rev> --json

# 预览组合输入识别结果（不落盘；支持单文本、多 --file 与 --dir 批量目录扫描）
qkv comp recognize --text "- 日期：20310408 状态:上线核对清单" --json
qkv comp recognize --dir "D:\Notes" --kv-only --strict-prefix-order --summary-only --json

# 词组选项增改与批量写入（末尾统一原子发布专用词库）
qkv comp option add <group_id> "示例词条" --json
qkv comp option update <group_id> <option_id> --text "修订词条" --json
qkv comp option batch-add <group_id> --file options.json --skip-duplicates --json

# 声明式幂等应用词组/选项/模块清单（支持 --dry-run 差异预览与整包校验回滚）
qkv comp catalog apply --file catalog.json --dry-run --json
qkv comp catalog apply --file catalog.json --json

# 单进程顺序批处理（JSONL 或 JSON 数组，复用单次 IPC 或离线锁）
Get-Content ops.jsonl | qkv batch --stdin --stop-on-error --json

# 通用 JSON 直调（支持所有 capabilities 中的 op；INVALID_ARGUMENT 自动附带 expected_params）
qkv call comp.module.list --json

# 受控落字并直接等待最终状态（也可省略 --wait，用返回的 operation_id 查询）
qkv output paste --entry-id <entry_id> --allow-inject --wait --json
qkv output paste-status <operation_id> --wait --json

# 连续联想提交并落字（复用同一套 operation_id 与 paste-status 状态机）
qkv continuous draft submit --allow-inject --wait --json
```

### 落字结果状态语义（无需看屏幕即可机读确认）

`output.paste` 与 `continuous.draft.submit` 均返回可查询的 `operation_id`，通过 `output.paste_status`（CLI：`qkv output paste-status <id>`；MCP：`qkv_output_paste_status`）或附加 `--wait` / `wait: true` 获取终态：

- `pending`：已入队，等待目标窗口稳定保持前台。
- `keys_sent`：按键事件已通过 `SendInput` 发送给系统（`target_confirmed: false`，`delivery_guarantee: "keys_sent_only"`；仅在获得目标应用确认时才会报告 `text_written`）。
- `cancelled`：安全取消，附具体 `reason`（如 `target_window_lost_focus`、`clipboard_changed`、`modifier_keys_pressed`、`target_window_closed_or_changed`、`schedule_rejected`）与 `reason_message`。
- `failed`：执行失败，附具体 `reason`（如 `send_input_failed`、`paste_worker_launch_failed`、`paste_worker_timeout`、`paste_worker_error`）与 `exit_code`。

## 2. 目标资料库与双执行路径

- **全局参数位置与沙箱环境变量**：
  - 全局参数（`--json`、`--data-root`、`--profile`、`--mode`、`--read-only` 等）既可放在子命令之前，也可放在命令末尾。
  - 参数错误（`INVALID_ARGUMENT`，退出码 `2`）会在 `error.details.expected_params` 中附带当前命令的期望参数列表。
  - 支持通过环境变量锁定沙箱，防止测试脚本漏传参数时误连桌面正式库：
    - `QKV_DATA_ROOT`（优先于 `QUICKKV_DATA_ROOT`）：强制锁定目标隔离资料库绝对路径；
    - `QKV_MODE`：`auto` / `ipc` / `offline`（非法值直接失败拦截）；
    - `QKV_READ_ONLY=1`（或 CLI `--read-only`）：只读保护模式，在发送 IPC 或加锁离线执行前直接拦截全部写操作与外部副作用（返回 `POLICY_DENIED`，退出码 `6`）。
- **默认跟随桌面正在使用的资料库**：若当前仅有一个运行中的 QuickKV 桌面实例，自动跟随该实例实际使用的资料库并通过本地 IPC（当前用户命名管道）执行。
- **多实例消歧**：若同时运行多个不同资料库的实例且未传 `--profile` / `--data-root`，返回退出码 `5`（`AMBIGUOUS_RUNNING_INSTANCES`）并列出各实例信息。
- **桌面未运行时**：自动沿用本安装下次启动会打开的默认资料库，并在执行期间持有与桌面端相同的跨进程互斥锁（`Local\QuickKV-<hash>`）。
- **超时与 WAL 幂等保护**：
  - 每次写入请求先将 `in_progress` 意图原子落盘（WAL），若意图写盘失败则中止执行（`mutated: false`）；若 IPC 等待超时，返回退出码 `4`（`IPC_TIMEOUT_UNCERTAIN`，`state_uncertain: true`, `mutated: "unknown"`），绝不退回离线重放。
  - 幂等重试有效期默认为 **24 小时**；账本容量满（默认 256 条）时优先淘汰最旧的 `completed` 记录并保留轻量淘汰墓碑索引（同时客户端携带重试标记兜底）。无论原请求超时过期还是被淘汰（尤其是结果未知的请求），再次用同 `request_id` 重试都会被拦截并返回 `REQUEST_OUTCOME_UNKNOWN` 或 `REQUEST_RETRY_EXPIRED`（`mutated: "unknown"`），要求先核查原操作结果后再使用新 ID 提交，**绝不当作新请求重复写入**。
  - 携带同一 `--request-id` 重试时，客户端会**强制锁定回原目标资料库**（即使桌面期间切到了其他资料库也不会错投新库）。
- **旧版桌面端保护**：检测到仅支持激活的旧版 QuickKV 占有锁时，返回 `LEGACY_INSTANCE_UNSUPPORTED`（`mutated: false`），绝不绕过锁直写磁盘。


已保存的组合片段可通过 `qkv --read-only comp snippet list --query "<主题>" --summary` 查询，或加 `--id <ID>` 获取指定片段、词项及词组。离线只读模式直接读取已提交的组合输入库，不触发草稿保存或词库恢复。组合构造可在 `comp compose --stdin` 的 JSON 中提供 `module_id`、`field_separator`，以及词项的 `group_id`、`option_id`。默认字段分隔为空格，支持中文逗号等分隔符。同键多值继续使用 `、`。

## 3. 授权与两阶段人工确认护栏

**总开关默认开启**（`[CLI] enabled = True`）。可在托盘「AI / CLI 控制权限」中关闭「启用本地 CLI / MCP 控制」。

**以下敏感能力默认关闭**。用户可在同一托盘菜单或 `config.ini` 的 `[CLI]` 节中主动开启。AI 无法通过 `qkv config set` 修改这些权限。

- `[CLI] allow_paste_injection = False`：允许 `output paste` / `continuous draft submit`（Ctrl+V / Ctrl+Shift+V）
- `[CLI] allow_key_simulation = False`：允许模拟按键输入模式（`typing`）
- `[CLI] allow_clipboard_history_read = False`：允许 CLI / MCP 读取剪贴板历史
- `[CLI] allow_tty_confirm = False`：允许交互终端审批高影响操作（默认关闭；默认仅允许在桌面托盘审批）
- `[CLI] allow_unattended_destructive = False`：高影响操作免人工二次确认（默认关闭）

对高影响破坏性操作（删除词条、批量含删除、清空剪贴板、覆盖恢复备份、资料库迁移、删除模块/词组/选项/片段、保留外部词库覆盖），AI 传入 `--yes` 仅代表调用意图，不代表用户确认；CLI、`qkv call` 与 MCP 统一拦截并返回 `USER_CONFIRMATION_REQUIRED` + 影响摘要 + 一次性 `confirmation_id`。默认仅允许用户本人在桌面托盘 **「审核待确认的高影响操作…」** 批准（或在用户主动开启 `allow_tty_confirm = True` 后于交互式终端执行 `qkv confirm approve <confirmation_id>`），批准后携带 `--confirm-id` / `confirmation_id` 单次消费即作废。

### CLI 退出码速查

| 退出码 | 含义 | 常见情况 |
| --- | --- | --- |
| `0` | 命令成功 | 查询落字时，通过 `data.status` 区分按键已发送、已取消和失败 |
| `1` | 内部或存储错误 | 读取或保存失败 |
| `2` | 参数或语法错误 | 参数缺失、模板或转写语法有误 |
| `3` | 找不到目标 | 词条或操作 ID 不存在 |
| `4` | 冲突或结果待确认 | 版本冲突、写入超时或重试已过期 |
| `5` | 前置条件未满足 | 桌面端未运行、多个实例需要指定目标、落字窗口无法确定 |
| `6` | 权限不足或等待人工确认 | 落字权限未开启、删除操作待审批 |

脚本可用退出码决定如何处理，并从 JSON 的 `error.code` 读取具体原因。遇到写入结果未知时，保留原请求 ID 并按前文的重试规则处理。

## 4. 本地 MCP Server 接入示例

在支持 stdio MCP 的客户端中配置。QuickKV 的 MCP 服务通过本机标准输入输出通信，无需开放网络端口。AI 客户端如何处理读取到的数据，取决于它自身的设置。

```json
{
  "mcpServers": {
    "quickkv": {
      "command": "D:\\path\\to\\QuickKV\\qkv.exe",
      "args": ["mcp"]
    }
  }
}
```

MCP 暴露的全部 `qkv_*` 工具与 `qkv` CLI 共用同一套业务层、目标库发现、锁、幂等与授权规则。
