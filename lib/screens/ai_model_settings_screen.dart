import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../providers/local_llm_settings_provider.dart';
import '../services/local_llm_client.dart';
import '../services/offline_ai_package_importer.dart';
import '../services/offline_ai_package_picker.dart';
import '../theme/app_theme.dart';

/// AI 模型设置页（本地 OpenAI 兼容接口 + 离线解析包导入）
///
/// 配置保存后翻译/解析/意群直接请求本地大模型，无需登录；
/// 导入电脑脚本产出的 JSON 包后，点开句子即可直接看到已解析内容。
class AiModelSettingsScreen extends ConsumerStatefulWidget {
  const AiModelSettingsScreen({super.key});

  @override
  ConsumerState<AiModelSettingsScreen> createState() =>
      _AiModelSettingsScreenState();
}

class _AiModelSettingsScreenState extends ConsumerState<AiModelSettingsScreen> {
  final _baseUrlController = TextEditingController();
  final _modelController = TextEditingController();
  final _apiKeyController = TextEditingController();

  bool _enabled = false;
  bool _settingsLoaded = false;
  bool _testing = false;
  String? _testResult;

  bool _importing = false;
  int _importDone = 0;
  int _importTotal = 0;
  OfflineAiPackageImportResult? _importResult;

  @override
  void initState() {
    super.initState();
    _loadSettings();
  }

  Future<void> _loadSettings() async {
    try {
      final settings = await ref.read(localLlmSettingsProvider.future);
      if (!mounted) return;
      setState(() {
        _enabled = settings.enabled;
        _baseUrlController.text = settings.baseUrl;
        _modelController.text = settings.model;
        _apiKeyController.text = settings.apiKey;
        _settingsLoaded = true;
      });
    } catch (_) {
      // 读取失败时仍允许用户直接填写（保存会重新写入）。
      if (!mounted) return;
      setState(() => _settingsLoaded = true);
    }
  }

  @override
  void dispose() {
    _baseUrlController.dispose();
    _modelController.dispose();
    _apiKeyController.dispose();
    super.dispose();
  }

  LocalLlmSettings _currentSettings() => LocalLlmSettings(
    enabled: _enabled,
    baseUrl: _baseUrlController.text,
    model: _modelController.text,
    apiKey: _apiKeyController.text,
  );

  Future<void> _save() async {
    try {
      await _currentSettings().save();
    } catch (error) {
      if (!mounted) return;
      _showSnackBar('保存失败：$error');
      return;
    }
    ref.invalidate(localLlmSettingsProvider);
    if (!mounted) return;
    setState(() {});
    _showSnackBar('已保存');
  }

  Future<void> _testConnection() async {
    setState(() {
      _testing = true;
      _testResult = null;
    });
    try {
      final settings = _currentSettings();
      final client = LocalLlmClient(
        baseUrl: settings.baseUrl,
        model: settings.model,
        apiKey: settings.apiKey,
      );
      final message = await client.testConnection();
      if (!mounted) return;
      setState(() => _testResult = message);
    } on LocalLlmException catch (error) {
      if (!mounted) return;
      setState(() => _testResult = error.message);
    } catch (error) {
      if (!mounted) return;
      setState(() => _testResult = '连接失败：$error');
    } finally {
      if (mounted) setState(() => _testing = false);
    }
  }

  Future<void> _pickAndImport() async {
    setState(() {
      _importing = true;
      _importDone = 0;
      _importTotal = 0;
      _importResult = null;
    });
    try {
      final result = await pickAndImportOfflineAiPackage(
        ref,
        onProgress: (done, total) {
          if (!mounted) return;
          // 上千句时逐句刷新会拖慢 UI，按 10 句粒度更新进度即可。
          if (done % 10 != 0 && done != total) return;
          setState(() {
            _importDone = done;
            _importTotal = total;
          });
        },
      );
      if (!mounted) return;
      if (result == null) {
        setState(() => _importing = false);
        return;
      }
      setState(() {
        _importResult = result;
        _importing = false;
      });
      _showSnackBar(
        '导入完成：解析 ${result.analysisCount} 句 / '
        '翻译 ${result.translationCount} 句 / '
        '意群 ${result.senseGroupCount} 句',
      );
    } on FormatException catch (error) {
      if (!mounted) return;
      setState(() => _importing = false);
      _showSnackBar(error.message);
    } on StateError catch (error) {
      if (!mounted) return;
      setState(() => _importing = false);
      _showSnackBar(error.message);
    } catch (error) {
      if (!mounted) return;
      setState(() => _importing = false);
      _showSnackBar('导入失败：$error');
    }
  }

  void _showSnackBar(String message) {
    ScaffoldMessenger.of(context)
      ..hideCurrentSnackBar()
      ..showSnackBar(SnackBar(content: Text(message)));
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final settings = _currentSettings();
    final usable = settings.isUsable;
    final hasEndpoint =
        settings.baseUrl.trim().isNotEmpty && settings.model.trim().isNotEmpty;

    return Scaffold(
      appBar: AppBar(title: const Text('AI 模型设置')),
      body: ListView(
        padding: const EdgeInsets.all(AppSpacing.m),
        children: [
          Card(
            child: Padding(
              padding: const EdgeInsets.all(AppSpacing.m),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('本地大模型', style: theme.textTheme.titleMedium),
                  const SizedBox(height: AppSpacing.xs),
                  Text(
                    '填写任意 OpenAI 协议接口（本机 llama.cpp / Ollama / LM Studio、'
                    '局域网推理服务等）。启用后翻译、解析、意群拆分直接请求该接口，'
                    '不需要登录，也不消耗云端额度。',
                    style: theme.textTheme.bodySmall,
                  ),
                  const SizedBox(height: AppSpacing.s),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text('启用本地大模型'),
                    subtitle: Text(
                      !hasEndpoint
                          ? '未启用：接口地址与模型名都要填写'
                          : usable
                          ? '当前生效：${settings.model.trim()}'
                                '${_enabled ? '' : '（已填 API Key，开关可不开）'}'
                          : '未启用：打开开关或填写 API Key 即可生效',
                    ),
                    value: _enabled,
                    onChanged: _settingsLoaded
                        ? (value) => setState(() => _enabled = value)
                        : null,
                  ),
                  TextField(
                    controller: _baseUrlController,
                    enabled: _settingsLoaded,
                    keyboardType: TextInputType.url,
                    onChanged: (_) => setState(() {}),
                    decoration: const InputDecoration(
                      labelText: '接口地址',
                      hintText: 'http://192.168.1.10:1234/v1',
                      border: OutlineInputBorder(),
                    ),
                  ),
                  const SizedBox(height: AppSpacing.s),
                  TextField(
                    controller: _modelController,
                    enabled: _settingsLoaded,
                    onChanged: (_) => setState(() {}),
                    decoration: const InputDecoration(
                      labelText: '模型名称',
                      hintText: 'qwen2.5-7b-instruct',
                      border: OutlineInputBorder(),
                    ),
                  ),
                  const SizedBox(height: AppSpacing.s),
                  TextField(
                    controller: _apiKeyController,
                    enabled: _settingsLoaded,
                    obscureText: true,
                    onChanged: (_) => setState(() {}),
                    decoration: const InputDecoration(
                      labelText: 'API Key（可选）',
                      hintText: '本地服务通常留空',
                      border: OutlineInputBorder(),
                    ),
                  ),
                  const SizedBox(height: AppSpacing.m),
                  Row(
                    children: [
                      FilledButton(
                        onPressed: _settingsLoaded ? _save : null,
                        child: const Text('保存'),
                      ),
                      const SizedBox(width: AppSpacing.s),
                      OutlinedButton(
                        onPressed: _testing ? null : _testConnection,
                        child: _testing
                            ? const SizedBox(
                                width: 16,
                                height: 16,
                                child: CircularProgressIndicator(
                                  strokeWidth: 2,
                                ),
                              )
                            : const Text('测试连接'),
                      ),
                    ],
                  ),
                  if (_testResult != null) ...[
                    const SizedBox(height: AppSpacing.s),
                    Text(_testResult!, style: theme.textTheme.bodySmall),
                  ],
                ],
              ),
            ),
          ),
          const SizedBox(height: AppSpacing.m),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(AppSpacing.m),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('导入离线解析包', style: theme.textTheme.titleMedium),
                  const SizedBox(height: AppSpacing.xs),
                  Text(
                    '在电脑上运行 scripts/offline_ai_package.py 生成 '
                    '<文件名>_ai_package.json，然后在这里导入。导入后逐句点'
                    '「解析 / 翻译 / 小意群」会直接显示结果，不再请求大模型。'
                    '音频与字幕请按平常流程导入同一个文件夹里的 m4a 与 srt。',
                    style: theme.textTheme.bodySmall,
                  ),
                  const SizedBox(height: AppSpacing.s),
                  Row(
                    children: [
                      FilledButton.tonal(
                        onPressed: _importing ? null : _pickAndImport,
                        child: const Text('选择 JSON 解析包'),
                      ),
                      if (_importing) ...[
                        const SizedBox(width: AppSpacing.s),
                        Text(
                          _importTotal == 0
                              ? '准备中…'
                              : '$_importDone / $_importTotal',
                          style: theme.textTheme.bodySmall,
                        ),
                      ],
                    ],
                  ),
                  if (_importResult != null) ...[
                    const SizedBox(height: AppSpacing.s),
                    Text(
                      '共 ${_importResult!.totalEntries} 句：'
                      '解析 ${_importResult!.analysisCount}、'
                      '翻译 ${_importResult!.translationCount}、'
                      '意群 ${_importResult!.senseGroupCount}，'
                      '跳过 ${_importResult!.skippedCount}。',
                      style: theme.textTheme.bodySmall,
                    ),
                    for (final warning in _importResult!.warnings.take(5))
                      Text(
                        '· $warning',
                        style: theme.textTheme.bodySmall?.copyWith(
                          color: theme.colorScheme.error,
                        ),
                      ),
                  ],
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }
}
