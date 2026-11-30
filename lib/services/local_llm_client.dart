/// 本地/自建 OpenAI 兼容大模型客户端
///
/// 供「完全本地」场景使用：用户在设置页填入接口地址、模型名与可选 API Key，
/// 句子翻译、句子解析、意群拆分直接请求该接口，不再经过后端与登录态。
/// 只实现本项目需要的三个能力，请求形态固定为 `POST {base}/chat/completions`。
library;

import 'dart:convert';

import 'package:dio/dio.dart';

import '../models/sense_group_result.dart';
import '../models/sentence_ai_result.dart';
import '../utils/sense_group_validate.dart';

/// 本地大模型配置或响应异常。
///
/// 消息直接面向用户（设置页/提示条展示），不包含堆栈细节。
class LocalLlmException implements Exception {
  final String message;

  const LocalLlmException(this.message);

  @override
  String toString() => message;
}

/// 从模型返回文本中抽取 JSON 块。
///
/// 兼容 ```` ```json ... ``` ```` 包裹、前后夹带解释文字等常见情况：
/// 优先取第一个 `{`/`[` 到最后一个 `}`/`]` 之间的内容。
String extractJsonBlock(String raw) {
  final text = raw.trim();
  final objectStart = text.indexOf('{');
  final arrayStart = text.indexOf('[');
  final objectEnd = text.lastIndexOf('}');
  final arrayEnd = text.lastIndexOf(']');

  final startsWithArray =
      arrayStart != -1 && (objectStart == -1 || arrayStart < objectStart);
  final start = startsWithArray ? arrayStart : objectStart;
  final end = startsWithArray ? arrayEnd : objectEnd;
  if (start == -1 || end == -1 || end < start) return text;
  return text.substring(start, end + 1);
}

/// 解析模型返回的 JSON 对象；非对象或结构损坏时抛 [LocalLlmException]。
Map<String, dynamic> parseJsonObjectLenient(String raw) {
  final block = extractJsonBlock(raw);
  try {
    final decoded = jsonDecode(block);
    if (decoded is Map<String, dynamic>) return decoded;
    if (decoded is Map) return decoded.cast<String, dynamic>();
  } catch (_) {
    throw const LocalLlmException('大模型返回的内容不是合法 JSON');
  }
  throw const LocalLlmException('大模型返回的内容不是 JSON 对象');
}

/// 目标语言的提示词名称（当前支持简体/繁体中文，其余原样使用）。
String targetLanguageName(String? code) {
  switch (code) {
    case 'zh-CN':
      return '简体中文';
    case 'zh-TW':
      return '繁體中文';
    default:
      return code == null || code.isEmpty ? '简体中文' : code;
  }
}

/// 本地大模型客户端
class LocalLlmClient {
  final String baseUrl;
  final String model;
  final String apiKey;
  final Duration timeout;
  final Dio _dio;

  LocalLlmClient({
    required this.baseUrl,
    required this.model,
    this.apiKey = '',
    this.timeout = const Duration(seconds: 180),
    Dio? dio,
  }) : _dio = dio ?? Dio() {
    _dio.options
      ..connectTimeout = const Duration(seconds: 15)
      ..sendTimeout = const Duration(seconds: 30)
      ..receiveTimeout = timeout;
  }

  /// 实际请求地址。
  ///
  /// 用户通常只填 `http://host:port/v1`；若只填到主机根路径，自动补 `/v1`。
  String get chatCompletionsUrl {
    var base = baseUrl.trim();
    if (base.isEmpty) return base;
    while (base.endsWith('/')) {
      base = base.substring(0, base.length - 1);
    }
    if (base.endsWith('/chat/completions')) return base;
    final uri = Uri.tryParse(base);
    if (uri != null && (uri.path.isEmpty || uri.path == '/')) {
      base = '$base/v1';
    }
    return '$base/chat/completions';
  }

  /// 连通性测试：发一条极短对话，返回耗时说明。
  Future<String> testConnection() async {
    final stopwatch = Stopwatch()..start();
    final reply = await _chat(
      system: '你是连通性测试助手。',
      user: '只回复 OK 两个字符。',
      temperature: 0,
    );
    stopwatch.stop();
    final preview = reply.trim();
    return '连接成功（${stopwatch.elapsedMilliseconds}ms）：'
        '${preview.length > 40 ? '${preview.substring(0, 40)}…' : preview}';
  }

  /// 句子翻译（单句 + 前后文语境）。
  Future<SentenceTranslation> translate(
    String text, {
    String? previousText,
    String? nextText,
    String? targetLanguage,
    CancelToken? cancelToken,
  }) async {
    final language = targetLanguageName(targetLanguage);
    final content = await _chat(
      system:
          '你是母语级英语教学译者。把用户给出的英文句子翻译成$language，'
          '必须结合前后句语境，口语自然、不逐词直译。'
          '只输出合法 JSON：{"translation": "译文"}，不要输出任何解释或代码块标记。',
      user: jsonEncode({
        'sentence': text,
        'previous': previousText ?? '',
        'next': nextText ?? '',
      }),
      cancelToken: cancelToken,
    );
    final map = parseJsonObjectLenient(content);
    final translation = (map['translation'] is String)
        ? (map['translation'] as String).trim()
        : '';
    if (translation.isEmpty) {
      throw const LocalLlmException('大模型没有返回译文');
    }
    return SentenceTranslation(translation: translation);
  }

  /// 句子解析（语法 / 重点词汇 / 听力提示）。
  Future<SentenceAnalysis> analyze(
    String text, {
    String? targetLanguage,
    CancelToken? cancelToken,
  }) async {
    final language = targetLanguageName(targetLanguage);
    final content = await _chat(
      system:
          '你是资深英语教研老师，为给定英文句子做精读解析，讲解用$language。'
          '只输出一个合法 JSON 对象，结构必须为：'
          '{"grammar":[{"point":"语法结构或句型标签","note":"先给结构骨架，再说本句表达什么意图，最后给中文直译式说明"}],'
          '"vocabulary":[{"term":"原句中的词或短语","note":"词性 + 中文义 + 本句里怎么用/常见搭配，必要时附一个可复用的短例句"}],'
          '"listening":[{"phrase":"原句中的语流词串","note":"先点名语音现象（连读/弱读/闪音/失爆/重音），再给音标，再给“听起来像……”的中文近似，最后给跟读提示"}]}。'
          'vocabulary.term 与 listening.phrase 必须逐字取自原句；'
          'grammar 1~2 条、vocabulary 2~4 条、listening 1~3 条；'
          '每条 note 至少 25 个汉字、讲清一个具体点，不要复述整句、不要空话。不要输出代码块标记。',
      user: jsonEncode({'sentence': text}),
      cancelToken: cancelToken,
    );
    final analysis = SentenceAnalysis.fromJson(parseJsonObjectLenient(content));
    if (analysis.isEmpty) {
      throw const LocalLlmException('大模型没有返回有效的句子解析');
    }
    return analysis;
  }

  /// 意群拆分（medium + fine 双粒度）。
  ///
  /// 拼接校验失败时带更严格约束重试一次；仍失败则抛出异常，避免脏数据进缓存。
  Future<SenseGroupResult> senseGroups(
    String text, {
    CancelToken? cancelToken,
  }) async {
    for (var attempt = 0; attempt < 2; attempt++) {
      final content = await _chat(
        system:
            '你是英语口语意群切分专家。对给定英文句子做两种粒度切分，只输出合法 JSON：'
            '{"medium":["..."],"fine":["..."]}，不要输出任何解释或代码块标记。'
            '铁律：把所有切片按顺序直接拼接，必须与原文逐字一致'
            '（包括空格与标点），不得增删改任何字符。'
            'medium 按自然口语停顿切成完整意群（完整主谓、长介词短语等）；'
            'fine 在 medium 基础上再细分为主谓、动宾等小块。'
            '${attempt > 0 ? '上一次切分拼接校验失败，请严格按原文逐字切分。' : ''}',
        user: jsonEncode({'sentence': text}),
        temperature: 0.1,
        cancelToken: cancelToken,
      );
      final map = parseJsonObjectLenient(content);
      final result = SenseGroupResult.fromJson(map);
      final mediumOk = validateSenseGroupChunks(result.medium, text);
      final fineOk = validateSenseGroupChunks(result.fine, text);
      if (mediumOk && fineOk) return result;
    }
    throw const LocalLlmException('意群切分与原句不一致，请检查模型输出能力后重试');
  }

  /// 发一次 chat completion，返回 assistant 文本。
  Future<String> _chat({
    required String system,
    required String user,
    double temperature = 0.2,
    CancelToken? cancelToken,
  }) async {
    final url = chatCompletionsUrl;
    if (url.isEmpty || model.trim().isEmpty) {
      throw const LocalLlmException('请先在设置页配置大模型地址与模型名称');
    }
    try {
      final response = await _dio.post<Map<String, dynamic>>(
        url,
        data: {
          'model': model,
          'temperature': temperature,
          'stream': false,
          'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': user},
          ],
        },
        options: Options(
          headers: {
            'Content-Type': 'application/json',
            if (apiKey.trim().isNotEmpty)
              'Authorization': 'Bearer ${apiKey.trim()}',
          },
          responseType: ResponseType.json,
        ),
        cancelToken: cancelToken,
      );
      final content = _extractMessageContent(response.data);
      if (content == null || content.trim().isEmpty) {
        throw const LocalLlmException('大模型返回内容为空');
      }
      return content;
    } on DioException catch (error, stackTrace) {
      if (CancelToken.isCancel(error)) rethrow;
      throw LocalLlmException(_describeDioError(error, stackTrace));
    }
  }

  /// 兼容 `message.content` 为字符串或分段数组两种返回形态。
  String? _extractMessageContent(Map<String, dynamic>? data) {
    final choices = data?['choices'];
    if (choices is! List || choices.isEmpty) return null;
    final first = choices.first;
    if (first is! Map) return null;
    final message = first['message'];
    if (message is! Map) return null;
    final content = message['content'];
    if (content is String) return content;
    if (content is List) {
      final buffer = StringBuffer();
      for (final part in content) {
        if (part is Map && part['text'] is String) {
          buffer.write(part['text'] as String);
        } else if (part is String) {
          buffer.write(part);
        }
      }
      return buffer.toString();
    }
    return null;
  }

  /// 把 Dio 异常转成可读提示（含 HTTP 状态码与响应体片段）。
  String _describeDioError(DioException error, StackTrace stackTrace) {
    final status = error.response?.statusCode;
    final body = error.response?.data;
    final snippet = switch (body) {
      Map<String, dynamic>() => body.toString(),
      String() => body,
      _ => '',
    };
    final shortSnippet = snippet.length > 200
        ? '${snippet.substring(0, 200)}…'
        : snippet;
    final detail = error.message ?? error.type.name;
    return '大模型请求失败'
        '${status != null ? '（HTTP $status）' : ''}：$detail'
        '${shortSnippet.isEmpty ? '' : '｜$shortSnippet'}';
  }
}
