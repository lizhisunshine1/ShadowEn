import 'dart:convert';
import 'dart:typed_data';

import 'package:dio/dio.dart';
import 'package:echo_loop/services/local_llm_client.dart';
import 'package:flutter_test/flutter_test.dart';

/// 按脚本顺序返回预设响应体的 Dio 适配器。
class _ScriptedAdapter implements HttpClientAdapter {
  _ScriptedAdapter(this.responses);

  final List<ResponseBody> responses;
  final requests = <RequestOptions>[];

  @override
  Future<ResponseBody> fetch(
    RequestOptions options,
    Stream<Uint8List>? requestStream,
    Future<void>? cancelFuture,
  ) async {
    requests.add(options);
    return responses.removeAt(0);
  }

  @override
  void close({bool force = false}) {}
}

ResponseBody _chatResponse(String content) {
  return ResponseBody.fromString(
    jsonEncode({
      'choices': [
        {
          'message': {'role': 'assistant', 'content': content},
        },
      ],
    }),
    200,
    headers: {
      Headers.contentTypeHeader: [Headers.jsonContentType],
    },
  );
}

LocalLlmClient _clientWith(_ScriptedAdapter adapter) {
  return LocalLlmClient(
    baseUrl: 'http://127.0.0.1:8096/v1',
    model: 'test-model',
    dio: Dio()..httpClientAdapter = adapter,
  );
}

void main() {
  group('JSON 抽取', () {
    test('去掉代码块包裹', () {
      expect(extractJsonBlock('```json\n{"a":1}\n```'), '{"a":1}');
    });

    test('保留前后夹带的说明文字中的 JSON', () {
      expect(
        extractJsonBlock('好的，结果如下：\n{"translation":"你好"}\n以上。'),
        '{"translation":"你好"}',
      );
    });

    test('非 JSON 内容抛出可读异常', () {
      expect(
        () => parseJsonObjectLenient('抱歉，我无法完成'),
        throwsA(isA<LocalLlmException>()),
      );
    });
  });

  group('请求地址归一化', () {
    test('带 /v1 的地址直接补 /chat/completions', () {
      final client = LocalLlmClient(
        baseUrl: 'http://192.168.1.10:1234/v1/',
        model: 'm',
      );
      expect(
        client.chatCompletionsUrl,
        'http://192.168.1.10:1234/v1/chat/completions',
      );
    });

    test('只填主机时自动补 /v1', () {
      final client = LocalLlmClient(
        baseUrl: 'http://127.0.0.1:8096',
        model: 'm',
      );
      expect(
        client.chatCompletionsUrl,
        'http://127.0.0.1:8096/v1/chat/completions',
      );
    });

    test('已填完整端点时原样使用', () {
      final client = LocalLlmClient(
        baseUrl: 'http://127.0.0.1:8096/v1/chat/completions',
        model: 'm',
      );
      expect(
        client.chatCompletionsUrl,
        'http://127.0.0.1:8096/v1/chat/completions',
      );
    });
  });

  group('模型调用', () {
    test('翻译：请求体带模型与目标语言提示，解析出译文', () async {
      final adapter = _ScriptedAdapter([
        _chatResponse('{"translation": "我们有很多共同点。"}'),
      ]);
      final client = _clientWith(adapter);

      final translation = await client.translate(
        'We have so much in common.',
        previousText: 'Hi.',
        nextText: 'Even small things.',
        targetLanguage: 'zh-CN',
      );

      expect(translation.translation, '我们有很多共同点。');
      final request = adapter.requests.single;
      expect(request.method, 'POST');
      expect(
        request.uri.toString(),
        'http://127.0.0.1:8096/v1/chat/completions',
      );
      expect(request.data['model'], 'test-model');
      final messages = request.data['messages'] as List;
      expect(messages.first['content'], contains('简体中文'));
      expect(messages.last['content'], contains('We have so much in common.'));
    });

    test('解析：三段要点按 App 结构还原', () async {
      final adapter = _ScriptedAdapter([
        _chatResponse(
          jsonEncode({
            'grammar': [
              {'point': 'have in common', 'note': '固定搭配，表示有共同点。'},
            ],
            'vocabulary': [
              {'term': 'have in common', 'note': '有共同点。'},
            ],
            'listening': [
              {'phrase': 'so much in common', 'note': 'much 与 in 连读。'},
            ],
          }),
        ),
      ]);
      final client = _clientWith(adapter);

      final analysis = await client.analyze(
        'We have so much in common.',
        targetLanguage: 'zh-CN',
      );

      expect(analysis.grammar.single.point, 'have in common');
      expect(analysis.vocabulary.single.term, 'have in common');
      expect(analysis.listening.single.phrase, 'so much in common');
    });

    test('解析为空时抛异常，避免脏数据进缓存', () async {
      final adapter = _ScriptedAdapter([_chatResponse('{}')]);
      final client = _clientWith(adapter);

      expect(
        () => client.analyze('We have so much in common.'),
        throwsA(isA<LocalLlmException>()),
      );
    });

    test('意群：首次拼接不合法会自动重试一次', () async {
      final adapter = _ScriptedAdapter([
        _chatResponse('{"medium": ["We have so much"], "fine": ["We"]}'),
        _chatResponse(
          '{"medium": ["We have", " so much in common."], '
          '"fine": ["We", " have", " so much in common."]}',
        ),
      ]);
      final client = _clientWith(adapter);

      final result = await client.senseGroups('We have so much in common.');

      expect(adapter.requests, hasLength(2));
      expect(result.medium, ['We have', ' so much in common.']);
      expect(result.fine, ['We', ' have', ' so much in common.']);
    });

    test('意群：两次都不合法时抛异常', () async {
      final adapter = _ScriptedAdapter([
        _chatResponse('{"medium": ["完全不对"], "fine": ["完全", "不对"]}'),
        _chatResponse('{"medium": ["还是不对"], "fine": ["还是", "不对"]}'),
      ]);
      final client = _clientWith(adapter);

      expect(
        () => client.senseGroups('We have so much in common.'),
        throwsA(isA<LocalLlmException>()),
      );
    });

    test('模型未返回内容时抛异常', () async {
      final adapter = _ScriptedAdapter([
        ResponseBody.fromString(
          jsonEncode({
            'choices': [
              {
                'message': {'content': ''},
              },
            ],
          }),
          200,
          headers: {
            Headers.contentTypeHeader: [Headers.jsonContentType],
          },
        ),
      ]);
      final client = _clientWith(adapter);

      expect(
        () => client.translate('Hello.'),
        throwsA(isA<LocalLlmException>()),
      );
    });

    test('HTTP 错误包含状态码，便于设置页排查', () async {
      final adapter = _ScriptedAdapter([
        ResponseBody.fromString(
          jsonEncode({'error': 'model not found'}),
          404,
          headers: {
            Headers.contentTypeHeader: [Headers.jsonContentType],
          },
        ),
      ]);
      final client = _clientWith(adapter);

      await expectLater(
        client.translate('Hello.'),
        throwsA(
          isA<LocalLlmException>().having(
            (error) => error.message,
            'message',
            contains('HTTP 404'),
          ),
        ),
      );
    });
  });
}
