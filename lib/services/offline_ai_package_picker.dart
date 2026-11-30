/// 离线解析包选择与导入的共用流程。
///
/// 「AI 模型设置页」和「导入音频/字幕的弹窗」都要让用户挑一个脚本产出的 JSON 包，
/// 读取、解码、写缓存的步骤完全一致，这里抽出来避免两处各写一遍。
library;

import 'dart:convert';

import 'package:file_picker/file_picker.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:universal_io/io.dart';

import './offline_ai_package_importer.dart';

/// 读取用户选中的解析包并写入本地 AI 缓存。
///
/// 用户取消选择时返回 null；文件读不出时抛 [StateError]；
/// 包结构不合法时由 [OfflineAiPackageImporter] 抛 [FormatException]。
Future<OfflineAiPackageImportResult?> pickAndImportOfflineAiPackage(
  WidgetRef ref, {
  void Function(int done, int total)? onProgress,
}) async {
  // 部分机型的系统文件选择器不认 `application/json` 这个 MIME，按扩展名过滤会
  // 把 .json 整个藏起来（实测 Android 15 的 DocumentsUI 就是这样），
  // 因此这里放开类型、选完再按扩展名校验。
  final picked = await FilePicker.platform.pickFiles(
    type: FileType.any,
    allowMultiple: false,
  );
  final file = picked?.files.single;
  if (file == null) return null;

  final fileName = file.name;
  if (!fileName.toLowerCase().endsWith('.json')) {
    throw StateError('请选择 .json 结尾的解析包文件');
  }

  final bytes = await _readPickedBytes(file);
  if (bytes == null) {
    throw StateError('读取文件失败');
  }

  final text = utf8.decode(bytes, allowMalformed: true);
  final importer = ref.read(offlineAiPackageImporterProvider);
  return importer.importJsonText(text, onProgress: onProgress);
}

/// 文件选择器在不同平台给出的来源不同（路径 / 内存字节 / 流），按顺序取第一个可用的。
Future<List<int>?> _readPickedBytes(PlatformFile file) async {
  if (file.path != null) {
    final target = File(file.path!);
    if (await target.exists()) return target.readAsBytes();
  }
  if (file.bytes != null) return file.bytes;
  if (file.readStream != null) {
    final builder = BytesBuilder(copy: false);
    await for (final chunk in file.readStream!) {
      builder.add(chunk);
    }
    return builder.takeBytes();
  }
  return null;
}
