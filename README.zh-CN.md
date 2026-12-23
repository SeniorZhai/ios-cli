[English](README.md) | [简体中文](README.zh-CN.md)

# ios-cli

面向 AI Agent 与开发者的 macOS iOS 真机控制命令行工具，基于 `pymobiledevice3`、`xcrun devicectl`、`xcodebuild` 与 macOS 原生 `Vision.framework` OCR 封装。

## 核心特性

- **统一 Agent 契约**：除直接输出 Markdown 的 `ios skill show` 外，所有子命令均支持 `--json`，统一返回 `{ok, command, udid, transport, data, error}` 信封与确定性退出码（`0`、`2`–`7`）。
- **双通道最优分工**：设备发现、状态查询、App 生命周期、沙盒读写与单次截屏优先走 `xcrun devicectl --json-output -`；虚拟 HID 触控、拖拽、滑屏、多指、虚拟键盘、中文/Unicode 剪贴板粘贴输入、硬件按键、屏幕旋转、明暗外观与单会话批处理走 `pymobiledevice3` CoreDevice/HID。
- **免 Root 隧道路由**：默认按 `userspace` → `native` → `tunneld` 自动回退，并支持 `--transport auto|userspace|native|tunneld`。
- **零重量依赖截屏标框与反查**：内置 macOS 原生 Swift `Vision.framework` OCR 助手（优先 `zh-Hans`、`en-US`，按源码 SHA-256 自动 `swiftc -O` 编译缓存），结合 Pillow 绘制 `#1..#N` 标框，并将坐标元数据双写至 `<output>.regions.json` 与 PNG `tEXt` chunk（`ios-cli-regions`）。
- **多坐标系与 4 方向逆旋转**：支持 `px` / `pt` / `norm` / `hid`（`0..65535`）互转与 4 方向逆旋转；遇到未知横屏方向时 fail-closed 报错，严禁盲猜。
- **内置安全护栏与脱敏**：默认保数据覆盖安装、卸载强制 `--confirm`、沙盒写入拦截路径穿越与空目标、日志与错误自动脱敏敏感 Token/私钥/助记词与剪贴板内容。

## 环境要求

- macOS 与 Xcode / Command Line Tools（`xcrun devicectl`、`xcodebuild`、`swiftc`）
- Python 3.11+
- `pymobiledevice3 >= 11.50.3`
- 说明：通过 `touch_session` 注入 CoreDevice HID 触控与键盘需要 iOS 27+，且设备已开启开发者模式并挂载 Developer Disk Image。

## 安装方式

### 方式一：通过 `pipx` 或 `pip` 安装

```bash
pipx install git+https://github.com/SeniorZhai/ios-cli.git
# 或
pip install git+https://github.com/SeniorZhai/ios-cli.git
```

### 方式二：轻量本地启动器（直接复用已有 `pymobiledevice3` `pipx` 环境）

如果本机已通过 `pipx` 安装 `pymobiledevice3`，可直接从源码启动而无需向 `pipx` 虚拟环境写入任何新依赖：

```bash
git clone https://github.com/SeniorZhai/ios-cli.git ~/src/ios-cli
cat <<'EOF' > ~/.local/bin/ios
#!/usr/bin/env bash
exec env PYTHONPATH="$HOME/src/ios-cli/src${PYTHONPATH:+:$PYTHONPATH}" \
  "$HOME/.local/pipx/venvs/pymobiledevice3/bin/python" -m ios_cli.cli "$@"
EOF
chmod 0755 ~/.local/bin/ios
```

## 命令矩阵

| 命令 | 后端 | 说明 |
|---|---|---|
| `ios devices` | `devicectl` | 列出已连接/已配对 iOS 设备（含模拟器） |
| `ios state` | `devicectl` | 查询设备详情、锁屏、外观、显示与 DDI 状态（隧道未就绪时优雅降级） |
| `ios capabilities --json` | local | 机器可读能力清单（全部命令、参数、坐标系、后端归属与退出码） |
| `ios screen capture -o <png> [--annotate] [--fast]` | `devicectl` / `pmd3` + Vision | 截屏并可选执行 Vision OCR + Pillow `#1..#N` 标框 |
| `ios screen resolve --from <png\|json> (--string\|--text\|--regex\|--id)` | local | 反查目标坐标，输出 `px\|pt\|norm\|hid` |
| `ios screen read\|wait-text\|wait-stable` | `devicectl` + 可选 Vision | 读屏文字与像素中心、等待文字出现或等待画面像素稳定 |
| `ios input tap-text\|long-press\|scroll\|home\|app-switcher\|back` | `devicectl` + Vision / `pmd3` HID | 按文字点击、长按、按内容方向滚动、主屏/切换器（`input back` 明确报不支持，退出 `2`） |
| `ios input tap\|drag\|swipe\|multi-tap\|multi-drag` | `pmd3` HID | 注入物理触摸屏手势（`0..65535`） |
| `ios input text\|key\|button\|batch` | `pmd3` HID / 剪贴板 | 输入 ASCII 或中文/Unicode（`Cmd+V`）、按键/硬件键、单次 `touch_session` 批处理 |
| `ios device appearance\|rotate\|pasteboard` | `pmd3` | 读写明暗外观、90° 旋转、读写剪贴板 |
| `ios app open\|list\|install\|uninstall\|launch\|stop\|signal\|open-url` | `devicectl` | 按系统语言名称或 bundle ID 打开应用，及 App 列表、保数据覆盖安装、卸载、启停、发信号、打开 URL |
| `ios app build --project\|--workspace ... --scheme ...` | `xcodebuild` | 执行 `ARCHS=arm64` 真机编译并自动探测 `.app` 产物路径 |
| `ios app ls\|pull\|push` | `devicectl` | App / AppGroup / 临时目录 / 崩溃日志沙盒文件读写 |
| `ios skill show\|install` | local | 输出或安装内置 Agent `SKILL.md` |

未指定 `--udid` 或 `IOS_UDID` 时，只在 `devicectl` 恰好标记一台设备为 `physical` 时自动选择它。模拟器和类型未知的设备仍会列出。没有明确的真机或有多台真机时，命令退出 3。可用 `ios --udid <udid> state` 指定设备。

## 逐步操作与验证

先说预期变化，做一步，验证一步。例如预期进入账户页，点击账户后等待个人资料标题出现。验证失败就重新读屏，再决定是否重试。

```bash
ios screen read --json
ios input tap-text 账户 --exact --nth 1 --json
ios screen wait-text 个人资料 --timeout 8 --json
ios screen wait-stable --interval 0.5 --timeout 8 --json
ios input long-press 120 360 --duration 0.8 --json
ios input scroll down --until 隐私 --max-scrolls 6 --json
ios input scroll down --collect --region 0,0.1,1,0.9 --json
ios input home --json
ios input app-switcher --json
ios app open com.apple.Preferences --json
```

- `screen read` 返回文字和截图像素中心。默认忽略大小写按子串匹配，`--exact` 匹配整行，`--nth` 在每屏从 1 开始计数。文字未命中时退出 6，`data.visible` 返回最近识别的文字。
- `wait-stable` 要求连续两次采样的像素完全相同。实测主屏时钟图标的秒针会让全屏等待超时。用 `--region` 避开时钟和动态组件，或用 `wait-text` 等待目标文字。等待命令的 `--timeout` 包含设备查找、截屏及所需的 OCR 编译和识别时间。
- `--region` 按左、上、右、下给出 0 到 1 的比例，限制文字中心与滚动范围。`scroll down` 查看下方内容，对应手指 `swipe up`。默认滚动一次。加 `--until` 或 `--collect` 时先检查当前画面，命中、连续两次滚动后画面未变或达到上限（默认 10 次）即停。列表按首次出现顺序去重。
- `app open` 按手机系统语言下的应用全名匹配，例如中文系统的“设置”。不确定名称时用 bundle ID，如 `com.apple.Preferences`。打开时保留运行状态，重名则列出候选并退出 2。
- iOS 没有系统返回键。`input back` 返回 `UNSUPPORTED_CAPABILITY` 并退出 2，不发送手势。

## Vision OCR 标框与定位工作流

```bash
# 1. 截屏并自动标框
ios screen capture --annotate -o /tmp/screen.png --json

# 2. 按编号或文字反查 HID 坐标
ios screen resolve --from /tmp/screen.png --string "#3" --coord hid
ios screen resolve --from /tmp/screen.png --text "确认" --coord hid --json

# 3. 注入触控点击
ios input tap 32768 48000 --coord hid --json
```

## 内置 Skill 安装与使用

```bash
# 查看内置 SKILL.md
ios skill show

# 预演安装（不写入磁盘）
ios skill install --target all --dry-run --json

# 安装到默认规范目录并软链至各 Agent 技能目录
ios skill install --target all --json

# 覆盖规范目录，并额外原子写入自定义目录
ios skill install --target all --canonical-dir ~/.config/my-skills/ios-cli --dir ~/my-agent/skills/ios-cli --json
```

内置目标：`all`、`canonical`（`~/.local/share/ios-cli/skills/ios-cli`）、`claude`（`~/.claude/skills/ios-cli`）、`codex`（`~/.codex/skills/ios-cli`）、`agents`（`~/.agents/skills/ios-cli`）、`gemini`（别名 `agy`，`~/.gemini/config/skills/ios-cli`）。

## 安全边界

- **默认保数据升级**：`ios app install` 始终直接覆盖安装，绝不先卸载重装。
- **卸载强确认**：`ios app uninstall` 未显式传入 `--confirm` 时以退出码 `7` 拦截。
- **沙盒路径护栏**：`ios app push` 拒绝空目标路径、绝对路径与 `..` 路径穿越（退出码 `7`）。
- **未知横屏拒猜**：横屏截屏在缺少方向信息时转换 `px`/`pt`/`norm` 坐标直接以退出码 `6` 报错。
- **敏感信息脱敏**：错误堆栈与调试输出自动脱敏 Token、JWT、私钥、助记词与剪贴板内容。

## 退出码

- `0`：成功
- `2`：参数/校验失败
- `3`：设备未找到、多设备未指定或环境工具缺失
- `4`：Tunnel / CoreDevice 连接失败（含锁屏或未配对）
- `5`：执行失败（HID、媒体流冲突、编译、安装或启动失败）
- `6`：OCR/目标解析未命中或拒绝盲猜未知横屏方向
- `7`：安全策略拦截

## 开源许可与致谢

- **`ios-cli` 源码**采用 **MIT License**（详见 [LICENSE](LICENSE)）。
- **外部运行时依赖声明**：本项目通过外部运行时依赖调用 [`pymobiledevice3`](https://github.com/doronz88/pymobiledevice3)（仓库内不 vendor 其源码）。`pymobiledevice3` 采用 **GPL-3.0-or-later** 许可协议；如将本项目与 `pymobiledevice3` 打包组合分发，整体组合分发须遵循 **GPL-3.0-or-later**。
