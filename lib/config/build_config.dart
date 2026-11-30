import 'package:flutter/foundation.dart';

/// 控制是否显示开发者选项。
///
/// 默认行为：
/// - Debug / Profile：显示
/// - Release：隐藏
///
/// 可通过 `--dart-define=SHOW_DEVELOPER_OPTIONS=true/false` 覆写。
const showDeveloperOptions = bool.fromEnvironment(
  'SHOW_DEVELOPER_OPTIONS',
  defaultValue: !kReleaseMode,
);

/// 是否启用版本更新检查与升级弹窗。
///
/// 本机自用（完全本地）版本默认关闭，避免每次冷启动/回前台弹升级提示；
/// 需要恢复时用 `--dart-define=APP_UPDATE_PROMPT=true`。
const enableAppUpdatePrompt = bool.fromEnvironment(
  'APP_UPDATE_PROMPT',
  defaultValue: false,
);
