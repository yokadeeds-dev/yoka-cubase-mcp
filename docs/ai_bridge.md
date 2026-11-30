# AI 桥接连接步骤

> 本文件随仓库维护。本机另有启动脚本 `run_cubase_mcp.py`（在仓库外，禁用了模拟键盘的工具）和探针脚本 `probe_ai_bridge.py`。

AI 桥接走 Cubase 官方的 MIDI Remote 接口，不依赖 Mackie Control，也不模拟键盘鼠标。
代码在 `yoka-cubase-mcp` 的 `feature/ai-bridge` 分支，MCP 服务名 `cubase`。桥接脚本当前版本 1.3.0。

- **Cubase 15.0.20 及以上**（本机 15.0.30）：全部功能，包括加载、删除插件和乐器（MIDI Remote API 1.3 的 Direct Access 和插件管理器）。
- **Cubase 14**：除加载、删除插件外的功能；插件参数走旧方式（会选中轨道，较慢）。
- 工程和轨道管理只在 Windows 上可用（要处理 Cubase 的窗口和对话框）。

## 一次性设置（已完成）

1. loopMIDI 里有两个端口：`AIBRIDGE_TO_CUBASE`、`AIBRIDGE_FROM_CUBASE`，loopMIDI 要保持运行。
2. 脚本装在 `文档\Steinberg\Cubase\MIDI Remote\Driver Scripts\Local\kistudio\aibridge\kistudio_aibridge.js`
   （Cubase 14 和 15 共用这个目录），打开工程后自动启动。
3. 在 `工作室设置 → MIDI 端口设置` 里，确认两个 AIBRIDGE 端口不在 `All MIDI Inputs` 里（防止被当成演奏输入）。

## 工具（Claude / Codex 里显示为 cubase_*）

**工程与轨道**（Windows）

| 工具 | 作用 |
|---|---|
| `cubase_list_projects` | 打开的工程、桥接是否在线、当前挂着的 Cubase 对话框及其按钮 |
| `cubase_open_project` | 打开 .cpr（Cubase 没开就启动它）；默认先关掉其他工程 |
| `cubase_new_project` | 新建空工程（默认放在 `文档\Cubase Projects\<名字>`）；默认先关掉其他工程，结果的 `closed` 列出关掉了哪些 |
| `cubase_save_project` / `cubase_close_project` | 保存 / 关闭当前工程；有未保存改动时关闭要明确 `save=true/false` |
| `cubase_add_track` | 加轨：audio、instrument、midi、group、fx、folder 等，可命名、可一次加多条。FX 轨加好后是空的：Cubase「添加 FX 轨」对话框预选的效果器（默认 REVerence）会被删掉，列在 `removed_dialog_effects`，之后 `cubase_load_plugin` 装进第 1 槽｜删除需 Cubase 15 |
| `cubase_rename_track` / `cubase_duplicate_track` | 改名（中文也行）/ 复制轨道 |
| `cubase_remove_track` | 删除轨道，需 `confirm=true` |
| `cubase_answer_dialog` | 按按钮文字回答 Cubase 的对话框（只在意图明确时用） |

**混音与插件**

| 工具 | 作用 |
|---|---|
| `cubase_bridge_status` | 连接状态、脚本版本 |
| `cubase_list_channels` | 通道（最多 64 条）+ 输出通道：完整轨名、类型（Cubase 15）、音量、声像、静音、独奏、录音待命、监听、选中 |
| `cubase_set_channel` | 按轨名（中文也行）、位置或 `master` 设置音量（dB 精确到约 0.05）、声像、静音、独奏、录音待命、监听、选中 |
| `cubase_get_meters` | 电平表快照（播放时有意义） |
| `cubase_list_plugins` | 搜索已安装插件（名字、厂商、分类；本机约 420 个效果器）｜Cubase 15 |
| `cubase_load_plugin` | 把插件装进插槽（默认第一个空槽），或用 `slot="instrument"` 给乐器轨装乐器；替换已有插件需 `replace=true`｜Cubase 15 |
| `cubase_remove_plugin` | 删除插槽里的插件或乐器，需 `confirm=true`；不会弹"放弃/保持"框｜Cubase 15 |
| `cubase_list_inserts` | 16 个插槽里的插件、厂商、开关、旁通，以及乐器轨的乐器 |
| `cubase_get_plugin_params` | 插件参数名、当前值、显示文字；`query` 按名字筛选（乐器常有几千个参数） |
| `cubase_set_plugin_param` | 按参数名或序号设置：0–1 原值、显示数值（如 -4.5 dB、800 Hz、25 %）或文字（如 Peak） |
| `cubase_set_insert_state` | 插件开关、旁通 |
| `cubase_direct_access` | 底层对象树访问（通道 EQ、通道条、发送等暂无专用工具的部分）｜Cubase 15 |
| `cubase_get_transport` / `cubase_set_transport` | 播放/停止/循环/节拍器/速度/位置；录音需要显式确认 |
| `cubase_search_commands` / `cubase_run_command` | 按名字执行 Cubase 快捷键命令（1592 条）；关闭、删除、保存类命令需要确认 |

## 重要：同一时间只开一个工程

Cubase 把**快捷键命令**（加轨、删轨、保存……）发给**前台窗口**的工程，把**桥接**（轨道列表、选中、调参）连到**激活**的工程。
同时开着几个工程时两者可能不同，命令会落到另一个工程上。所以：

- 打开、新建工程默认先关掉其他工程（`close_others`）。别的工程有未保存改动时整个操作会停下，什么都不打开，
  需要明确 `others="save"` 或 `others="discard"`（先问用户）。Cubase 有时刚打开工程就把它标成"已修改"。
- 有多个工程开着时，加轨、删轨、改名、保存、关闭和 `cubase_run_command` 会拒绝执行。
- 关掉激活的工程后，剩下的工程不会自动激活（桥接离线）；用 `cubase_open_project` 重新打开即可。

## Cubase 15 实测结果（2026-11-30）

- 加载 StudioEQ / ValhallaRoom / ValhallaDelay：0.1–2.5 秒，不弹插件窗口，保存重开后仍在。乐器（Kick 2、Surge XT、EZkeys 2）同样可以装进乐器轨。
- 参数：Steinberg 插件可直接按显示值写入（-4.5 dB、800 Hz 一步到位）；Valhalla 等不接受显示文字的插件自动改用二分查找（约 1 秒）。
- 离散参数按名字设置（Shelv I → Peak），不存在的选项会列出可选值。
- 删除改过参数的插件会让 Cubase 弹"放弃/保持"框；工具先静默换成一个全新的轻量插件再清空，避免弹框。
- 新建工程：第一次从官方模板 "Piano Page Layout" 生成（删掉模板轨道、关掉它自带的乐谱窗口），存为
  `%LOCALAPPDATA%\KIStudio\AIBridge\Blank.cpr`，之后都从它复制（约 25 秒）。
- 打开工程时会遇到的对话框都会自动处理：选择工程文件夹、是否激活新工程、复制来的工程用新还是旧文件夹（选新）。
  采样率与声卡不同时默认停下来问（`sample_rate="adjust"` 或 `"keep"`），新建工程自动选"调整"。
- 删除有内容的轨道会弹"是/否"确认，`confirm=true` 时自动选"是"。

## 已知限制

- 不会打开插件编辑器窗口（避免复古插件卡死 Cubase）。
- MIDI 轨的插槽只能装 MIDI 插件。
- 按文字设置离散参数、按数值二分查找时，参数会在短时间内被扫过，播放中可能听得到。
- 命令执行没有完成回报；会弹对话框的命令照样会弹。
- 轨道操作每步约 2–6 秒（要等 Cubase 的对话框和回报）。
- `MIDI Remote/Scripting Tools: Reload Scripts` 命令通过桥接触发无效；换新脚本要重启 Cubase。

## 修改与重新生成

脚本模板：`yoka-cubase-mcp\runtime\ai_bridge\script_template.js`。改完后运行：

```powershell
cd .\yoka-cubase-mcp
& .\.venv\Scripts\python.exe -m outputs.generate_ai_bridge --install
node tests\selftests\ai_bridge_js_harness.js
& .\.venv\Scripts\python.exe -m tests.selftests.ai_bridge_selftest
```

然后重启 Cubase（保存 → 退出 → 重新打开工程）让新脚本生效；Python 端改动需要在 Claude 里重连 cubase MCP（Codex 里也是 `cubase`）。
