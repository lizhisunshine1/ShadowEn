// 离线解析包文件名识别
//
// 电脑端脚本（scripts/offline_ai_package.py）产出的解析包固定命名为
// `<音频同名>_ai_package.json`；早期工具导出的同一份数据（顶层句子数组）
// 用 `<音频同名>_ai_cache.json`。两种文件都能被 App 的解析包导入器读取，
// 因此统一在这里识别，避免网盘浏览与本地导入判断不一致。

/// 解析包文件名后缀（小写）。
const offlineAiPackageSuffixes = <String>['_ai_package.json', '_ai_cache.json'];

/// 是否为解析包文件名（大小写不敏感）。
///
/// 只认上面两个后缀，避免把网盘里其它 JSON 误当成解析包。
bool isOfflineAiPackageName(String fileName) {
  final lower = fileName.toLowerCase();
  return offlineAiPackageSuffixes.any(lower.endsWith);
}
