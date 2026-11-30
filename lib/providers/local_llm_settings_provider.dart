/// 本地大模型设置（OpenAI 兼容接口）持久化与 Provider
///
/// 只需地址 + 模型名即可工作，API Key 可留空（多数本地推理服务不校验）。
/// 配置写入 SharedPreferences，改动后 invalidate provider 即可让 AI 客户端重建。
library;

import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:shared_preferences/shared_preferences.dart';

const _keyEnabled = 'local_llm_enabled';
const _keyBaseUrl = 'local_llm_base_url';
const _keyModel = 'local_llm_model';
const _keyApiKey = 'local_llm_api_key';

/// 默认接口地址（智谱 AI 开放平台，OpenAI 兼容）。
///
/// 仅作为默认填值，用户可在设置页改成任意 OpenAI 兼容地址。
const defaultLocalLlmBaseUrl = 'https://open.bigmodel.cn/api/paas/v4';

/// 默认模型名（智谱 glm-4-flash）。
const defaultLocalLlmModel = 'glm-4-flash';

/// 本地大模型配置。
class LocalLlmSettings {
  /// 是否启用本地大模型（关闭后回落到云端链路）。
  final bool enabled;

  /// OpenAI 兼容接口地址，如 `http://192.168.1.10:1234/v1`。
  final String baseUrl;

  /// 模型名称，如 `qwen2.5-7b-instruct`。
  final String model;

  /// 可选 API Key。
  final String apiKey;

  const LocalLlmSettings({
    this.enabled = false,
    this.baseUrl = defaultLocalLlmBaseUrl,
    this.model = defaultLocalLlmModel,
    this.apiKey = '',
  });

  /// 配置完整可用：地址与模型名已填写，且已启用或已填 API Key。
  ///
  /// 填了 Key 就说明用户确实要用这个接口，此时不再要求手动打开开关：
  /// 否则默认预填的地址/模型会让人误以为已生效，实际仍走云端并要求登录。
  bool get isUsable =>
      baseUrl.trim().isNotEmpty &&
      model.trim().isNotEmpty &&
      (enabled || apiKey.trim().isNotEmpty);

  factory LocalLlmSettings.fromPrefs(SharedPreferences prefs) {
    // 地址与模型名默认填智谱，API Key 默认留空，三项都可在设置页改。
    // 启用开关默认关闭：没有 Key 时开启会直接对默认云端地址发请求并失败。
    return LocalLlmSettings(
      enabled: prefs.getBool(_keyEnabled) ?? false,
      baseUrl: prefs.getString(_keyBaseUrl) ?? defaultLocalLlmBaseUrl,
      model: prefs.getString(_keyModel) ?? defaultLocalLlmModel,
      apiKey: prefs.getString(_keyApiKey) ?? '',
    );
  }

  LocalLlmSettings copyWith({
    bool? enabled,
    String? baseUrl,
    String? model,
    String? apiKey,
  }) {
    return LocalLlmSettings(
      enabled: enabled ?? this.enabled,
      baseUrl: baseUrl ?? this.baseUrl,
      model: model ?? this.model,
      apiKey: apiKey ?? this.apiKey,
    );
  }

  /// 写入 SharedPreferences。
  Future<void> save() async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setBool(_keyEnabled, enabled);
    await prefs.setString(_keyBaseUrl, baseUrl.trim());
    await prefs.setString(_keyModel, model.trim());
    await prefs.setString(_keyApiKey, apiKey.trim());
  }
}

/// 本地大模型配置（异步读取 SharedPreferences）。
final localLlmSettingsProvider = FutureProvider<LocalLlmSettings>((ref) async {
  final prefs = await SharedPreferences.getInstance();
  return LocalLlmSettings.fromPrefs(prefs);
});

/// 当前是否走「完全本地」链（配置可用时绕过登录与额度校验）。
final localAiEnabledProvider = Provider<bool>((ref) {
  return ref.watch(localLlmSettingsProvider).value?.isUsable ?? false;
});
