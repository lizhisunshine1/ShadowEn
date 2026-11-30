import 'package:echo_loop/features/audio_import/ai_package_file.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  group('isOfflineAiPackageName', () {
    test('识别脚本产出的解析包文件名，大小写不敏感', () {
      expect(isOfflineAiPackageName('Lesson 1_ai_package.json'), isTrue);
      expect(isOfflineAiPackageName('LESSON 1_AI_PACKAGE.JSON'), isTrue);
    });

    test('兼容早期工具导出的 _ai_cache.json', () {
      expect(isOfflineAiPackageName('chali_ai_cache.json'), isTrue);
      expect(isOfflineAiPackageName('CHALI_AI_CACHE.JSON'), isTrue);
    });

    test('其它 JSON 与普通文件不当作解析包', () {
      expect(isOfflineAiPackageName('config.json'), isFalse);
      expect(isOfflineAiPackageName('ai_package.json'), isFalse);
      expect(isOfflineAiPackageName('ai_cache.json'), isFalse);
      expect(isOfflineAiPackageName('Lesson 1_ai_package.json.bak'), isFalse);
      expect(isOfflineAiPackageName('Lesson 1.m4a'), isFalse);
    });
  });
}
