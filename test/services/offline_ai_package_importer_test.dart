import 'dart:convert';
import 'dart:io';

import 'package:echo_loop/services/offline_ai_package_importer.dart';
import 'package:echo_loop/utils/text_normalize.dart';
import 'package:flutter_test/flutter_test.dart';

/// 记录写入内容的假缓存写入器（生产为 SentenceAiCacheDao.upsert）。
class _RecordingUpsert {
  final Map<String, String> rows = {};

  Future<void> call(String hash, String type, String resultJson) async {
    rows['$hash|$type'] = resultJson;
  }
}

Map<String, Object?> _entry({
  String text = 'We have so much in common.',
  String previous = '',
  String next = '',
  String translation = '我们有很多共同点。',
  List<String> medium = const ['We have', ' so much in common.'],
  List<String> fine = const ['We', ' have', ' so much in common.'],
}) {
  return {
    'text': text,
    'previous': previous,
    'next': next,
    'translation': translation,
    'analysis': {
      'grammar': [
        {'point': 'have in common', 'note': '固定搭配。'},
      ],
      'vocabulary': [
        {'term': 'have in common', 'note': '有共同点。'},
      ],
      'listening': [
        {'phrase': 'so much', 'note': '连读提示。'},
      ],
    },
    'sense_groups': {'medium': medium, 'fine': fine},
  };
}

void main() {
  group('离线解析包导入', () {
    test('正常条目写入翻译/解析（两种母语）与意群', () async {
      final writer = _RecordingUpsert();
      final importer = OfflineAiPackageImporter(upsert: writer.call);

      final result = await importer.importJsonText(jsonEncode([_entry()]));

      expect(result.totalEntries, 1);
      expect(result.translationCount, 1);
      expect(result.analysisCount, 1);
      expect(result.senseGroupCount, 1);
      expect(result.skippedCount, 0);

      final translationHash = translationContextHash(
        'We have so much in common.',
      );
      expect(
        jsonDecode(writer.rows['$translationHash|translation_v2:zh-CN']!),
        {'translation': '我们有很多共同点。'},
      );
      expect(
        writer.rows.containsKey('$translationHash|translation_v2:zh-TW'),
        isTrue,
      );

      final textHash = hashText('We have so much in common.');
      final analysisJson = jsonDecode(
        writer.rows['$textHash|analysis_v2:zh-CN']!,
      ) as Map<String, dynamic>;
      expect((analysisJson['grammar'] as List).length, 1);
      expect((analysisJson['vocabulary'] as List).length, 1);
      expect((analysisJson['listening'] as List).length, 1);

      final senseJson = jsonDecode(
        writer.rows['$textHash|sense_groups']!,
      ) as Map<String, dynamic>;
      expect(senseJson['medium'], ['We have', ' so much in common.']);
    });

    test('前/后句为空时按 null 处理上下文键（首尾句）', () async {
      final writer = _RecordingUpsert();
      final importer = OfflineAiPackageImporter(upsert: writer.call);

      await importer.importJsonText(
        jsonEncode([
          _entry(text: 'First line.', previous: '', next: 'Second line.'),
          _entry(text: 'Second line.', previous: 'First line.', next: ''),
        ]),
      );

      final firstHash = translationContextHash(
        'First line.',
        next: 'Second line.',
      );
      final lastHash = translationContextHash(
        'Second line.',
        previous: 'First line.',
      );
      expect(
        writer.rows.containsKey('$firstHash|translation_v2:zh-CN'),
        isTrue,
      );
      expect(writer.rows.containsKey('$lastHash|translation_v2:zh-CN'), isTrue);
    });

    test('意群拼接不合法时跳过意群，翻译与解析仍然写入', () async {
      final writer = _RecordingUpsert();
      final importer = OfflineAiPackageImporter(upsert: writer.call);

      final result = await importer.importJsonText(
        jsonEncode([
          _entry(medium: ['We have so much', ' in commons.'], fine: ['We']),
        ]),
      );

      expect(result.senseGroupCount, 0);
      expect(result.translationCount, 1);
      expect(result.analysisCount, 1);
      expect(result.warnings.single, contains('意群'));
      expect(
        writer.rows.keys.where((key) => key.endsWith('|sense_groups')),
        isEmpty,
      );
    });

    test('接受 {items: [...]} 根结构', () async {
      final writer = _RecordingUpsert();
      final importer = OfflineAiPackageImporter(upsert: writer.call);

      final result = await importer.importJsonText(
        jsonEncode({
          'version': 1,
          'items': [_entry(text: 'And it\'s not you.')],
        }),
      );

      expect(result.totalEntries, 1);
      expect(result.analysisCount, 1);
    });

    test('缺 text 的条目被跳过并给出原因', () async {
      final writer = _RecordingUpsert();
      final importer = OfflineAiPackageImporter(upsert: writer.call);

      final result = await importer.importJsonText(
        jsonEncode([
          {'translation': '孤立译文'},
        ]),
      );

      expect(result.totalEntries, 1);
      expect(result.skippedCount, 1);
      expect(writer.rows, isEmpty);
      expect(result.warnings.single, contains('缺少 text'));
    });

    test('非法 JSON 抛出可读的 FormatException', () async {
      final importer = OfflineAiPackageImporter(
        upsert: _RecordingUpsert().call,
      );

      await expectLater(
        importer.importJsonText('{"items": ['),
        throwsA(
          isA<FormatException>().having(
            (error) => error.message,
            'message',
            contains('合法 JSON'),
          ),
        ),
      );
    });

    test('进度回调覆盖全部条目', () async {
      final importer = OfflineAiPackageImporter(
        upsert: _RecordingUpsert().call,
      );
      final progress = <String>[];

      await importer.importJsonText(
        jsonEncode([_entry(text: 'A.'), _entry(text: 'B.')]),
        onProgress: (done, total) => progress.add('$done/$total'),
      );

      expect(progress.first, '0/2');
      expect(progress.last, '2/2');
    });

    test('缓存键与电脑脚本（Python）生成的口径一致', () async {
      // 常量由 scripts/offline_ai_package.py 同口径的 Python 实现算出：
      // 归一化 = 去首尾空白 → 小写 → 合并连续空白；翻译 key 额外拼前后句与版本号。
      const expectedAnalysisHash =
          '92ca6b6a1f0dc7412b9bb1ae5d3f1d11e77329bf877120cc1a2158edcedecc2e';
      const expectedTranslationHash =
          '6494d452fb7775b0b3c7ed29b0f3acab4a6b3143d0facc5d7c39eb6aaa475352';

      final writer = _RecordingUpsert();
      final importer = OfflineAiPackageImporter(upsert: writer.call);

      await importer.importJsonText(
        jsonEncode([
          _entry(
            text: 'We  have so much in common, even small things. ',
            next: "And it's not you.",
            medium: ['We have', ' so much in common,', ' even small things.'],
            fine: [
              'We',
              ' have',
              ' so much in common,',
              ' even',
              ' small things.',
            ],
          ),
        ]),
      );

      expect(
        writer.rows.containsKey('$expectedAnalysisHash|analysis_v2:zh-CN'),
        isTrue,
      );
      expect(
        writer.rows.containsKey(
          '$expectedTranslationHash|translation_v2:zh-CN',
        ),
        isTrue,
      );
      expect(
        writer.rows.containsKey('$expectedAnalysisHash|sense_groups'),
        isTrue,
      );
    });

    test('脚本产出的示例包可直接导入（跨语言互通）', () async {
      final writer = _RecordingUpsert();
      final importer = OfflineAiPackageImporter(upsert: writer.call);
      final text = File('test/fixtures/offline_ai_package/sample_package.json')
          .readAsStringSync();

      final result = await importer.importJsonText(text);

      expect(result.totalEntries, 3);
      expect(result.translationCount, 3);
      expect(result.analysisCount, 3);
      expect(result.senseGroupCount, 3);
      expect(result.skippedCount, 0);
      expect(result.warnings, isEmpty);
    });
  });
}
