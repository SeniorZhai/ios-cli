---
name: ios-cli
description: Control physical iOS devices from the command line using `ios` (built on pymobiledevice3, xcrun devicectl, xcodebuild, and macOS Vision OCR). Use when inspecting connected iOS devices, capturing annotated screenshots, resolving UI targets by OCR label or text, injecting HID touch/keyboard input, building arm64 apps, or managing apps and sandbox files on a physical iPhone or iPad.
---

# `ios` CLI Skill

`ios` provides an agent-friendly command-line interface for physical iOS devices on macOS with structured `--json` output, deterministic exit codes, Vision OCR screenshot annotation, multi-coordinate conversion, and built-in safety guards.

## Safety Boundaries

- **Explicit authorization required**: Never interact with a physical iOS device (screenshots, taps, typing, installs, launches, or sandbox reads/writes) unless the user has explicitly asked to operate the device.
- **Preserve-data installs by default**: `ios app install` always performs an in-place overwrite install that keeps app data intact. Never uninstall an app before installing unless explicitly instructed.
- **Destructive uninstall guard**: `ios app uninstall <bundle_id>` fails closed (exit `7`) unless `--confirm` is explicitly passed.
- **No blind landscape guesses**: When converting `px`/`pt`/`norm` coordinates on a landscape screenshot without orientation metadata, `ios` fails closed (exit `6`) until `--orientation landscapeLeft|landscapeRight` is provided.
- **Sensitive inputs**: Use `ios input text --stdin --secret` when entering passwords, PINs, or tokens so values are not logged or echoed in JSON output.

## Verify each action

State the expected visible change before acting. Take one step and verify that change before continuing. For example, run `ios input tap-text Account --exact --nth 1 --json` then `ios screen wait-text Profile --timeout 8 --json`. Matching defaults to case-insensitive substrings. On exit 6 inspect `data.visible` or `ios screen read --json` for fresh pixel centers. For animations use `ios screen wait-stable --timeout 8`, then check the result. On the Home Screen, the Clock icon's moving second hand (or other animated widgets) keeps changing pixels and can cause full-screen `wait-stable` to time out; narrow the area with `--region` or use `ios screen wait-text` instead. Never replay an uncertain action blindly.

Use `ios input long-press X Y --duration 0.8`, `ios input home`, `ios input app-switcher` and `ios app open <name_or_bundle_id>`. `app open` matches installed app names in the phone's system language (for example, `设置` on a Chinese iPhone rather than `Settings`) and reports ambiguous candidates; if unsure of the localized name, pass the bundle identifier directly (for example, `com.apple.Preferences`). `ios input scroll down --until Privacy --max-scrolls 6` reveals lower content, equivalent to finger motion up. `ios input scroll down --collect --region 0,0.1,1,0.9` deduplicates visible labels within normalized left,top,right,bottom. Check the stop reason. Two unchanged scrolls suggest an end but can also indicate the wrong region. `ios input back` is unsupported on iOS (exit `2`, `UNSUPPORTED_CAPABILITY`); never fake it with a blind gesture.

## Quick Workflow

### 1. Discover Devices and State

```bash
ios devices --json
ios state --json
ios capabilities --json
```

Without `--udid` or `IOS_UDID`, `ios` auto-selects only a single physical device (ignoring simulators, including shutdown ones). `ios devices` still lists all devices, and explicit `--udid <udid>` or `IOS_UDID=<udid>` selects any listed device. When multiple physical devices are connected, pass `--udid <udid>` or export `IOS_UDID=<udid>`.

### 2. Capture Annotated Screenshot and Resolve UI Targets

```bash
# Capture PNG, run macOS Vision OCR (zh-Hans + en-US), draw #1..#N boxes,
# and persist metadata in both <path>.regions.json and PNG tEXt chunk:
ios screen capture --annotate -o /tmp/screen.png --json

# Resolve by region label (#N) or template string:
ios screen resolve --from /tmp/screen.png --string "#3" --coord hid
ios screen resolve --from /tmp/screen.png --string "tap #3" --coord px

# Resolve by text or regex:
ios screen resolve --from /tmp/screen.png --text "Settings" --coord hid --json
ios screen resolve --from /tmp/screen.png --regex "Confirm|OK" --match all --json
```

### 3. Inject Touch, Gestures, and Keyboard Input

```bash
# Single tap (px, pt, norm, or hid 0..65535):
ios input tap 540 1200 --coord px --screenshot /tmp/screen.png --json
ios input tap 32768 32768 --coord hid --json

# Drag / directional swipe:
ios input drag 32768 52000 32768 18000 --coord hid --duration 0.5 --json
ios input swipe up --distance 0.5 --json

# Text input (auto uses HID for ASCII and Pasteboard + Cmd+V for Unicode/CJK):
ios input text "Hello world" --mode auto --json
ios input key enter --json
ios input button home --json

# Batch multiple actions inside ONE auth-gated touch_session (recommended):
printf '[{"op":"tap","x":32768,"y":32768},{"op":"sleep","seconds":0.3},{"op":"text","text":"search"}]\n' | \
  ios input batch --stdin --json
```

### 4. Build, Install, Launch, and Inspect Apps

```bash
# Build arm64 device .app bundle:
ios app build --project MyApp.xcodeproj --scheme MyApp --configuration Debug --json
ios app build --workspace MyApp.xcworkspace --scheme MyApp --no-code-sign --json

# Preserve-data overwrite install and launch:
ios app install /path/to/MyApp.app --json
ios app launch com.example.myapp --json
ios app stop com.example.myapp --json
ios app open-url "myapp://home" --json

# Sandbox inspection (app | group | tmp | crash):
ios app ls com.example.myapp Documents --domain app --json
ios app pull com.example.myapp Documents/state.json /tmp/state.json --json
ios app push com.example.myapp /tmp/seed.json Documents/seed.json --json
```

### 5. Device Controls

```bash
ios device appearance get --json
ios device appearance set dark --json
ios device rotate left --json
ios device pasteboard get --json
ios device pasteboard set "sample text" --json
```

## Exit Codes

| Code | Meaning |
|---:|---|
| `0` | Success |
| `2` | Validation or argument error |
| `3` | Device not found, ambiguous device selection, or missing environment tool |
| `4` | Tunnel or CoreDevice connection error (including locked/unpaired device) |
| `5` | Execution failure (HID, media stream conflict, build, install, or launch error) |
| `6` | OCR / target resolution miss or refused unknown landscape orientation |
| `7` | Blocked by safety guard (missing `--confirm`, path traversal, or empty target path) |
