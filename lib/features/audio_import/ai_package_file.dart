// 离线解析包文件名识别
//
// 电脑端脚本（scripts/offline_ai_package.py）产出的解析包固定命名为
// `<音频同名>_ai_package.json`。网盘浏览与本地导入都要按同一规则识别，
// 因此集中在这里，避免多处判断不一致。

/// 解析包文件名后缀（小写）。
const offlineAiPackageSuffix = '_ai_package.json';

/// 是否为脚本产出的解析包文件名（大小写不敏感）。
///
/// 只认 `_ai_package.json`，避免把网盘里其它 JSON 误当成解析包。
bool isOfflineAiPackageName(String fileName) {
  return fileName.toLowerCase().endsWith(offlineAiPackageSuffix);
}
