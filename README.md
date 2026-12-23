[English](README.md) | [简体中文](README.zh-CN.md)

# ios-cli

An agent-friendly CLI for controlling physical iOS devices on macOS. Built on `pymobiledevice3`, `xcrun devicectl`, `xcodebuild`, and native macOS `Vision.framework` OCR.

## Highlights

- **Consistent Agent Contract**: All commands except `ios skill show` (plain Markdown) support `--json` and return `{ok, command, udid, transport, data, error}` with deterministic exit codes (`0`, `2`–`7`).
- **Best-of-Both Backends**: Uses `xcrun devicectl --json-output -` for device discovery, state, app lifecycle, sandbox file transfers, and single screenshots; uses `pymobiledevice3` CoreDevice/HID for touch, drag, swipe, multi-touch, virtual keyboard, CJK/Unicode paste input, hardware buttons, rotation, appearance, and batch sessions.
- **Root-Free Tunnel Routing**: Automatically falls back across `userspace` → `native` → `tunneld` (`--transport auto|userspace|native|tunneld`).
- **Zero-Heavy-Dependency Screenshot Annotation**: Compiles and caches a tiny native Swift `Vision.framework` OCR helper (`zh-Hans` + `en-US`) keyed by source SHA-256, draws `#1..#N` boxes with Pillow, and stores coordinates in both `<path>.regions.json` and the PNG `tEXt` chunk (`ios-cli-regions`).
- **Multi-Coordinate & Rotation Math**: Converts `px` / `pt` / `norm` / `hid` (`0..65535`) across all 4 orientations, failing closed when a landscape screenshot has no known orientation.
- **Safety Guards & Redaction**: Preserve-data overwrite installs by default, mandatory `--confirm` for `app uninstall`, sandbox path-traversal blocking, and secret/clipboard redaction in logs and error output.

## Requirements

- macOS with Xcode / Command Line Tools (`xcrun devicectl`, `xcodebuild`, `swiftc`)
- Python 3.11+
- `pymobiledevice3 >= 11.50.3`
- Note: CoreDevice HID touch/keyboard injection via `touch_session` requires iOS 27+ with Developer Mode enabled and Developer Disk Image mounted.

## Installation

### Option 1: Install via `pipx` or `pip`

```bash
pipx install git+https://github.com/SeniorZhai/ios-cli.git
# or
pip install git+https://github.com/SeniorZhai/ios-cli.git
```

### Option 2: Lightweight Local Launcher (Reusing an Existing `pymobiledevice3` `pipx` Environment)

If `pymobiledevice3` is already installed via `pipx`, you can invoke `ios-cli` from source without installing extra packages into the `pipx` environment:

```bash
git clone https://github.com/SeniorZhai/ios-cli.git ~/src/ios-cli
cat <<'EOF' > ~/.local/bin/ios
#!/usr/bin/env bash
exec env PYTHONPATH="$HOME/src/ios-cli/src${PYTHONPATH:+:$PYTHONPATH}" \
  "$HOME/.local/pipx/venvs/pymobiledevice3/bin/python" -m ios_cli.cli "$@"
EOF
chmod 0755 ~/.local/bin/ios
```

## Command Matrix

| Command | Backend | Purpose |
|---|---|---|
| `ios devices` | `devicectl` | List connected / paired iOS devices, including simulators |
| `ios state` | `devicectl` | Inspect device details, lock state, appearance, displays, DDI (graceful degradation) |
| `ios capabilities --json` | local | Machine-readable CLI commands, parameters, backends, and exit codes |
| `ios screen capture -o <png> [--annotate] [--fast]` | `devicectl` / `pmd3` + Vision | Capture PNG and optionally run Vision OCR + Pillow `#1..#N` boxes |
| `ios screen resolve --from <png\|json> (--string\|--text\|--regex\|--id)` | local | Resolve UI coordinates in `px\|pt\|norm\|hid` |
| `ios screen read\|wait-text\|wait-stable` | `devicectl` + optional Vision | Read OCR labels with pixel centers, wait for a label, or wait for pixel stability |
| `ios input tap-text\|long-press\|scroll\|home\|app-switcher\|back` | `devicectl` + Vision / `pmd3` HID | Tap by OCR label, long-press, scroll lists, navigate Home/App Switcher (`input back` reports unsupported, exit `2`) |
| `ios input tap\|drag\|swipe\|multi-tap\|multi-drag` | `pmd3` HID | Inject physical touchscreen gestures (`0..65535`) |
| `ios input text\|key\|button\|batch` | `pmd3` HID / Pasteboard | Type ASCII or Unicode (`Cmd+V`), press keys/buttons, or batch inside one `touch_session` |
| `ios device appearance\|rotate\|pasteboard` | `pmd3` | Get/set dark/light mode, rotate 90°, read/write pasteboard |
| `ios app open\|list\|install\|uninstall\|launch\|stop\|signal\|open-url` | `devicectl` | Open by localized name or bundle ID, manage apps and preserve data on install |
| `ios app build --project\|--workspace ... --scheme ...` | `xcodebuild` | Build `ARCHS=arm64` device `.app` bundle and report artifact path |
| `ios app ls\|pull\|push` | `devicectl` | App / AppGroup / Temp / Crash sandbox file operations |
| `ios skill show\|install` | local | Print or install the bundled `SKILL.md` for AI agents |

Without `--udid` or `IOS_UDID`, commands select a device only if `devicectl` marks exactly one as `physical`. Simulators and devices with unknown type remain listed. Zero or multiple physical devices cause exit 3. Use `ios --udid <udid> state` to select a device explicitly.

## Agent workflows

State the change you expect, take one action, then verify it. For example, expect the Account page, tap its label and wait for its heading. If verification fails, read the screen before retrying.

```bash
ios screen read --json
ios input tap-text Account --exact --nth 1 --json
ios screen wait-text Profile --timeout 8 --json
ios screen wait-stable --interval 0.5 --timeout 8 --json
ios input long-press 120 360 --duration 0.8 --json
ios input scroll down --until Privacy --max-scrolls 6 --json
ios input scroll down --collect --region 0,0.1,1,0.9 --json
ios input home --json
ios input app-switcher --json
ios app open com.apple.Preferences --json
```

- `screen read` returns OCR labels and their pixel centers. Matches ignore case and use substrings unless you pass `--exact`. Occurrences start at 1 on each screen. A text miss exits 6 with the last labels in `data.visible`.
- `wait-stable` requires two identical consecutive pixel samples. In testing, the moving second hand on the Home Screen Clock icon caused full-screen waits to time out. Use `--region` to exclude animations or `wait-text` to wait for a label. The wait commands' `--timeout` includes device discovery, capture and any OCR compilation and recognition.
- `--region` takes normalized left,top,right,bottom bounds for label centers and scrolling. `scroll down` reveals lower content, like a finger `swipe up`. The default is one scroll. With `--until` or `--collect`, the command checks the initial frame and stops at a match, two unchanged scrolls or the limit (10). Collection preserves first-seen order.
- `app open` matches the full app name in the phone's system language, such as `设置` on a Chinese iPhone. When unsure, use a bundle ID such as `com.apple.Preferences`. The app keeps its running state. Duplicate names return candidates and exit 2.
- iOS has no system Back command. `input back` returns `UNSUPPORTED_CAPABILITY` and exits 2 without sending a gesture.

## Vision OCR Annotation Workflow

```bash
# 1. Capture and annotate
ios screen capture --annotate -o /tmp/screen.png --json

# 2. Resolve by label or text
ios screen resolve --from /tmp/screen.png --string "#3" --coord hid
ios screen resolve --from /tmp/screen.png --text "Confirm" --coord hid --json

# 3. Tap resolved coordinate
ios input tap 32768 48000 --coord hid --json
```

## Installing the Bundled Agent Skill (`SKILL.md`)

```bash
# Print bundled SKILL.md
ios skill show

# Preview installation (dry run)
ios skill install --target all --dry-run --json

# Install canonical SKILL.md and symlink agent skill directories
ios skill install --target all --json

# Override canonical directory or write to additional custom directories
ios skill install --target all --canonical-dir ~/.config/my-skills/ios-cli --dir ~/my-agent/skills/ios-cli --json
```

Built-in targets: `all`, `canonical` (`~/.local/share/ios-cli/skills/ios-cli`), `claude` (`~/.claude/skills/ios-cli`), `codex` (`~/.codex/skills/ios-cli`), `agents` (`~/.agents/skills/ios-cli`), `gemini` (alias `agy`, `~/.gemini/config/skills/ios-cli`).

## Safety Boundaries

- **Preserve-data installs**: `ios app install` never uninstalls before installing.
- **Destructive confirmation**: `ios app uninstall` exits with code `7` unless `--confirm` is passed.
- **Sandbox guards**: `ios app push` rejects empty destinations, absolute paths, and `..` traversal (exit `7`).
- **Fail-closed orientation**: Landscape `px`/`pt`/`norm` conversions without known orientation exit with code `6`.
- **Redaction**: Error messages and debug outputs mask tokens, JWTs, private keys, mnemonics, and clipboard values.

## Exit Codes

- `0`: Success
- `2`: Validation / argument error
- `3`: Device not found, ambiguous device selection, or missing environment tool
- `4`: Tunnel / CoreDevice connection failure (including locked/unpaired device)
- `5`: Execution failure (HID, build, install, launch)
- `6`: OCR / target resolution miss or unknown landscape orientation
- `7`: Blocked by safety guard

## License & Acknowledgments

- **`ios-cli` source code** is licensed under the **MIT License** (see [LICENSE](LICENSE)).
- **External runtime dependency**: `ios-cli` invokes [`pymobiledevice3`](https://github.com/doronz88/pymobiledevice3) as an external runtime dependency (not vendored in this repository). `pymobiledevice3` is licensed under **GPL-3.0-or-later**; any combined distribution that bundles both packages together is subject to **GPL-3.0-or-later**.
