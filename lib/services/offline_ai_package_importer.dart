/// 离线 AI 解析包导入
///
/// 电脑端脚本（scripts/offline_ai_package.py）把「音频 → 字幕 → AI 翻译/解析/意群」
/// 的结果导出成 JSON 包，这里把它写入本地 AI 缓存表（`sentence_ai_cache`）。
/// 导入后逐句点「解析 / 翻译 / 小意群」直接命中 L2 缓存，不再调用大模型。
///
/// 缓存键规则必须与 [hashText] / [translationContextHash] 保持一致：
/// - 解析、意群：`hashText(句子)`，类型分别 `analysis_v2:<语言>`、`sense_groups`；
/// - 翻译：句子上文+目标句+下文+版本号一起做 SHA-256，类型 `translation_v2:<语言>`。
library;

import 'dart:convert';

import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../database/providers.dart';
import '../models/sense_group_result.dart';
import '../models/sentence_ai_result.dart';
import '../utils/sense_group_validate.dart';
import '../utils/text_normalize.dart';

/// 写入一条 AI 缓存的回调（生产环境为 `SentenceAiCacheDao.upsert`）。
typedef AiCacheUpsert = Future<void> Function(
  String hash,
  String type,
  String resultJson,
);

/// 导入结果统计。
class OfflineAiPackageImportResult {
  /// 包内句子条数。
  final int totalEntries;

  /// 实际写入翻译的句子数。
  final int translationCount;

  /// 实际写入解析的句子数。
  final int analysisCount;

  /// 实际写入意群的句子数。
  final int senseGroupCount;

  /// 因字段缺失或校验失败被跳过的句子数。
  final int skippedCount;

  /// 跳过原因（最多保留若干条，供 UI 提示）。
  final List<String> warnings;

  const OfflineAiPackageImportResult({
    required this.totalEntries,
    required this.translationCount,
    required this.analysisCount,
    required this.senseGroupCount,
    required this.skippedCount,
    required this.warnings,
  });

  bool get isEmpty => totalEntries == 0;
}

/// 离线解析包导入器。
///
/// 通过 [upsert] 回调写库，便于单测时替换为内存实现。
class OfflineAiPackageImporter {
  OfflineAiPackageImporter({
    required AiCacheUpsert upsert,
    List<String>? targetLanguages,
  }) : _upsert = upsert,
       _targetLanguages = List.unmodifiable(
         targetLanguages ?? defaultImportLanguages,
       );

  /// 导入时写入的译文语言。
  ///
  /// 脚本产出的译文为中文，这里同时写简体/繁体两个槽位，避免用户切换母语后
  /// 译文缓存整体落空（两种母语都展示同一份中文译文）。
  static const defaultImportLanguages = <String>['zh-CN', 'zh-TW'];

  final AiCacheUpsert _upsert;
  final List<String> _targetLanguages;

  /// 导入 JSON 文本，返回结果统计。
  ///
  /// [onProgress] 每处理完一句回调一次（done, total），供 UI 展示进度。
  Future<OfflineAiPackageImportResult> importJsonText(
    String jsonText, {
    void Function(int done, int total)? onProgress,
  }) async {
    final entries = _parseEntries(jsonText);
    var translations = 0;
    var analyses = 0;
    var senseGroups = 0;
    var skipped = 0;
    final warnings = <String>[];

    void warn(String message) {
      if (warnings.length < 20) warnings.add(message);
    }

    for (var index = 0; index < entries.length; index++) {
      final entry = entries[index];
      onProgress?.call(index, entries.length);
      if (entry is! Map) {
        skipped++;
        warn('第 ${index + 1} 条不是对象，已跳过');
        continue;
      }
      final text = _readString(entry['text']).trim();
      if (text.isEmpty) {
        skipped++;
        warn('第 ${index + 1} 条缺少 text，已跳过');
        continue;
      }
      final previous = _readString(entry['previous']).trim();
      final next = _readString(entry['next']).trim();

      var wroteAny = false;

      final translation = _readString(entry['translation']).trim();
      if (translation.isNotEmpty) {
        final hash = translationContextHash(
          text,
          previous: previous.isEmpty ? null : previous,
          next: next.isEmpty ? null : next,
        );
        final payload = jsonEncode({'translation': translation});
        for (final language in _targetLanguages) {
          await _upsert(hash, 'translation_v2:$language', payload);
        }
        translations++;
        wroteAny = true;
      }

      final analysisJson = entry['analysis'];
      if (analysisJson is Map) {
        final analysis = SentenceAnalysis.fromJson(
          analysisJson.cast<String, dynamic>(),
        );
        if (analysis.isNotEmpty) {
          final hash = hashText(text);
          final payload = jsonEncode(analysis.toJson());
          for (final language in _targetLanguages) {
            await _upsert(hash, 'analysis_v2:$language', payload);
          }
          analyses++;
          wroteAny = true;
        }
      }

      final senseGroupsJson = entry['sense_groups'] ?? entry['senseGroups'];
      if (senseGroupsJson is Map) {
        final result = SenseGroupResult.fromJson(
          senseGroupsJson.cast<String, dynamic>(),
        );
        final mediumOk = validateSenseGroupChunks(result.medium, text);
        final fineOk = validateSenseGroupChunks(result.fine, text);
        if (mediumOk && fineOk) {
          await _upsert(
            hashText(text),
            'sense_groups',
            jsonEncode(result.toJson()),
          );
          senseGroups++;
          wroteAny = true;
        } else {
          warn('第 ${index + 1} 条意群与原句拼接不一致，已跳过意群（不影响翻译与解析）');
        }
      }

      if (!wroteAny) {
        skipped++;
        warn('第 ${index + 1} 条没有可写入的翻译/解析/意群，已跳过');
      }
    }
    onProgress?.call(entries.length, entries.length);

    return OfflineAiPackageImportResult(
      totalEntries: entries.length,
      translationCount: translations,
      analysisCount: analyses,
      senseGroupCount: senseGroups,
      skippedCount: skipped,
      warnings: warnings,
    );
  }

  /// 解析包内条目：支持顶层数组、`{"items":[...]}`、`{"sentences":[...]}`。
  List<Object?> _parseEntries(String jsonText) {
    Object? decoded;
    try {
      decoded = jsonDecode(jsonText);
    } catch (_) {
      throw const FormatException('解析包不是合法 JSON，请确认文件未被截断');
    }
    if (decoded is List) return decoded;
    if (decoded is Map) {
      for (final key in const ['items', 'sentences', 'data']) {
        final value = decoded[key];
        if (value is List) return value;
      }
    }
    throw const FormatException('解析包结构不正确：应为句子数组或含 items 的对象');
  }

  String _readString(Object? value) => value is String ? value : '';
}

/// 离线解析包导入器 Provider。
final offlineAiPackageImporterProvider = Provider<OfflineAiPackageImporter>((
  ref,
) {
  final dao = ref.watch(sentenceAiCacheDaoProvider);
  return OfflineAiPackageImporter(upsert: dao.upsert);
});
