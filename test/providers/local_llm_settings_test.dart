import 'package:echo_loop/providers/local_llm_settings_provider.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  group('本地大模型默认配置', () {
    test('首次使用填智谱地址与模型，Key 留空且默认不启用', () async {
      SharedPreferences.setMockInitialValues({});
      final prefs = await SharedPreferences.getInstance();

      final settings = LocalLlmSettings.fromPrefs(prefs);

      expect(settings.baseUrl, defaultLocalLlmBaseUrl);
      expect(settings.model, defaultLocalLlmModel);
      expect(settings.apiKey, isEmpty);
      expect(settings.enabled, isFalse);
      expect(settings.isUsable, isFalse);
    });

    test('已保存的自定义地址与模型优先于默认值', () async {
      SharedPreferences.setMockInitialValues({
        'local_llm_enabled': true,
        'local_llm_base_url': 'http://192.168.1.10:1234/v1',
        'local_llm_model': 'qwen2.5-7b-instruct',
        'local_llm_api_key': 'sk-test',
      });
      final prefs = await SharedPreferences.getInstance();

      final settings = LocalLlmSettings.fromPrefs(prefs);

      expect(settings.baseUrl, 'http://192.168.1.10:1234/v1');
      expect(settings.model, 'qwen2.5-7b-instruct');
      expect(settings.apiKey, 'sk-test');
      expect(settings.enabled, isTrue);
      expect(settings.isUsable, isTrue);
    });

    test('用户清空地址后不会被默认值回落覆盖', () async {
      SharedPreferences.setMockInitialValues({
        'local_llm_enabled': false,
        'local_llm_base_url': '',
        'local_llm_model': '',
      });
      final prefs = await SharedPreferences.getInstance();

      final settings = LocalLlmSettings.fromPrefs(prefs);

      expect(settings.baseUrl, isEmpty);
      expect(settings.model, isEmpty);
      expect(settings.isUsable, isFalse);
    });

    test('开关关闭但填了 API Key 时视为生效，翻译/解析不再走云端', () {
      // 默认预填的地址与模型已就位，用户只补 Key 而没打开开关：
      // 此时应直接使用本地接口，避免误落到需要登录的云端链路。
      const settings = LocalLlmSettings(apiKey: 'sk-test');

      expect(settings.enabled, isFalse);
      expect(settings.isUsable, isTrue);
    });

    test('开关打开但缺地址或模型时不生效', () {
      const settings = LocalLlmSettings(enabled: true, model: '');
      expect(settings.isUsable, isFalse);

      const settingsWithoutBaseUrl = LocalLlmSettings(
        enabled: true,
        baseUrl: '   ',
      );
      expect(settingsWithoutBaseUrl.isUsable, isFalse);
    });
  });
}
