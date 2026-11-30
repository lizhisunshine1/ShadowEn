#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「视频/音频」做成 Echo Loop 可直接导入的离线 AI 解析包。

流程：
  视频/音频 --(本地 faster-whisper)--> 英文逐句字幕
           --(OpenAI 兼容大模型)--> 字幕纠错 + 中文翻译 + 句子解析 + 双粒度意群
           --> <名称>.srt（纠错后字幕）
           --> <名称>_ai_package.json（App「AI 模型设置 → 导入离线解析包」用）

产物导入 App 后，逐句点「解析 / 翻译 / 小意群」直接读本地缓存，不再请求大模型。

依赖：
  pip install faster-whisper openai
  （ffmpeg 可选：视频转 m4a 优先用它；没有则退回 PyAV 编码，faster-whisper 自带）

默认接口：智谱 https://open.bigmodel.cn/api/paas/v4 + glm-4-flash。
API Key 不写进代码，按环境变量 ZISHU_API_KEY1 → OFFLINE_AI_API_KEY → OPENAI_API_KEY 依次读取，
也可以用 --api-key 临时指定；接本机服务（llama.cpp / Ollama / LM Studio）时 Key 可留空。

示例：
  set ZISHU_API_KEY1=你的智谱Key
  python scripts/offline_ai_package.py "D:\\Movies\\ep01.mp4"

  python scripts/offline_ai_package.py "D:\\Movies\\ep01.mp4" ^
      --base-url http://127.0.0.1:8096/v1 --model gemini-3.6-flash

  python scripts/offline_ai_package.py "D:\\Movies" --batch-size 4 --workers 4
  python scripts/offline_ai_package.py --validate "D:\\Movies\\ep01_output\\ep01_ai_package.json"
  python scripts/offline_ai_package.py --selftest

数据口径（与 App 端 lib/services/offline_ai_package_importer.dart 完全一致）：
  - App 缓存键：解析/意群 = SHA-256(normalize(句子))；翻译 = SHA-256(前句+句子+后句+版本号)。
  - normalize = 去首尾空白 → 转小写 → 合并连续空白。因此大小写、空格差异不影响命中，
    但标点必须一致 —— 所以 SRT 与解析包必须使用同一份「纠错后」句子文本。
  - 意群校验：切片按顺序拼接须与句子一致（直接相等，或去掉空白+标点后相等）。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

# 国内直接访问 Hugging Face 容易超时，默认走镜像。
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm", ".m4v", ".ts"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".opus", ".ogg"}

PACKAGE_VERSION = 1
LOG_NAME = "offline_ai_package.log"

DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
DEFAULT_MODEL = "glm-4-flash"

# API Key 只从环境变量或命令行读取，代码里不写死。
API_KEY_ENV_VARS = ("ZISHU_API_KEY1", "OFFLINE_AI_API_KEY", "OPENAI_API_KEY")

LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}

logger = logging.getLogger("offline_ai")


def resolve_api_key_from_env() -> str:
    """按约定顺序取环境变量里的 API Key，都没有就返回空串。"""
    for name in API_KEY_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def is_local_endpoint(base_url: str) -> bool:
    """判断接口是否指向本机服务（本机服务不需要 Key）。"""
    try:
        host = (urlsplit(base_url.strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in LOCAL_HOSTS


def require_api_key(base_url: str, api_key: str) -> str:
    """云端接口必须带 Key，缺失时给出可操作的提示而不是静默失败。"""
    if api_key.strip() or is_local_endpoint(base_url):
        return api_key
    raise SystemExit(
        "缺少 API Key：云端接口需要鉴权。请先设置环境变量 ZISHU_API_KEY1，"
        "或用 --api-key 传入；接本机服务（localhost）时可以不填。"
    )


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def setup_logger(log_path: Path) -> None:
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s")
    )
    logger.addHandler(handler)


def require_module(name: str, hint: str):
    try:
        import importlib

        return importlib.import_module(name)
    except ImportError:
        print(f"\n❌ 缺少依赖 {name}：{hint}")
        sys.exit(2)


def srt_time(seconds: float) -> str:
    total_ms = int(round(max(0.0, seconds) * 1000))
    hours, rest = divmod(total_ms, 3600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def strip_ws_punct(text: str) -> str:
    """对齐 App 的 `_stripWp`：去掉所有空白与 Unicode 标点，只留内容字符。"""
    return "".join(
        ch
        for ch in text
        if not ch.isspace() and not unicodedata.category(ch).startswith("P")
    )


def sense_groups_valid(chunks: list[str], original: str) -> bool:
    """对齐 App 的 `validateSenseGroupChunks`。"""
    if not chunks:
        return False
    joined = "".join(chunks)
    if joined == original:
        return True
    return strip_ws_punct(joined) == strip_ws_punct(original)


def normalize_text(text: str) -> str:
    """对齐 App 的 `normalizeForCache`（仅用于自检时模拟缓存键）。"""
    return re.sub(r"\s+", " ", text.strip().lower())


def text_hash(text: str) -> str:
    import hashlib

    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. 音频准备
# ---------------------------------------------------------------------------


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def encode_with_pyav(src: Path, dst: Path, bitrate: int = 96_000) -> bool:
    """用 PyAV（faster-whisper 的依赖）把任意音视频转成单声道 m4a。"""
    try:
        import av
    except ImportError:
        return False
    try:
        with av.open(str(src)) as in_container:
            if not in_container.streams.audio:
                raise RuntimeError("源文件不含音轨")
            in_stream = in_container.streams.audio[0]
            with av.open(str(dst), mode="w", format="mp4") as out_container:
                out_stream = out_container.add_stream(
                    "aac", rate=44100, layout="mono"
                )
                out_stream.bit_rate = bitrate
                resampler = av.AudioResampler(
                    format="fltp", layout="mono", rate=44100
                )
                for frame in in_container.decode(in_stream):
                    for converted in resampler.resample(frame):
                        for packet in out_stream.encode(converted):
                            out_container.mux(packet)
                for packet in out_stream.encode(None):
                    out_container.mux(packet)
        return dst.exists() and dst.stat().st_size > 0
    except Exception as error:  # noqa: BLE001 - 转码失败统一回退提示
        logger.warning("PyAV 转码失败: %s", error)
        return False


def prepare_audio(src: Path, out_dir: Path, base: str) -> Path | None:
    """准备 App 可导入的音频文件。

    源文件本身就是受支持音频时直接复制（保留扩展名），否则转成 m4a。
    """
    ext = src.suffix.lower()
    if ext in AUDIO_EXTS:
        dst = out_dir / f"{base}{ext}"
        if not dst.exists() or dst.stat().st_size == 0:
            shutil.copy2(src, dst)
        return dst

    dst = out_dir / f"{base}.m4a"
    if dst.exists() and dst.stat().st_size > 0:
        return dst

    if has_ffmpeg():
        command = [
            "ffmpeg",
            "-y",
            "-i",
            str(src),
            "-vn",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-ac",
            "1",
            "-ar",
            "44100",
            str(dst),
        ]
        try:
            subprocess.run(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            if dst.exists() and dst.stat().st_size > 0:
                return dst
        except subprocess.CalledProcessError as error:
            logger.warning("ffmpeg 提取音频失败: %s", error)

    if encode_with_pyav(src, dst):
        return dst

    print(
        "\n❌ 无法生成 App 可导入的音频。请安装 ffmpeg（并加入 Path），"
        "或直接把音频文件作为输入。"
    )
    return None


# ---------------------------------------------------------------------------
# 2. 本地语音识别
# ---------------------------------------------------------------------------


_WHISPER_MODEL = None


def get_whisper_model(model_ref: str, device: str, compute_type: str):
    global _WHISPER_MODEL
    if _WHISPER_MODEL is not None:
        return _WHISPER_MODEL
    whisper_module = require_module(
        "faster_whisper", "pip install faster-whisper"
    )
    path = Path(model_ref)
    print(f"\n>>> 加载语音模型：{model_ref}（{device}/{compute_type}）")
    if path.exists():
        _WHISPER_MODEL = whisper_module.WhisperModel(
            str(path), device=device, compute_type=compute_type, local_files_only=True
        )
    else:
        # 传模型名（如 medium.en / distil-large-v3）时按 HF 镜像首次下载。
        _WHISPER_MODEL = whisper_module.WhisperModel(
            model_ref, device=device, compute_type=compute_type
        )
    return _WHISPER_MODEL


def transcribe(audio_path: Path, model_ref: str, device: str, compute_type: str):
    model = get_whisper_model(model_ref, device, compute_type)
    print(">>> 正在识别英文语音（VAD 过滤静音）…")
    segments, info = model.transcribe(
        str(audio_path),
        language="en",
        vad_filter=True,
        vad_parameters=dict(min_silence_duration_ms=500),
    )
    items = []
    for segment in segments:
        text = " ".join(segment.text.split())
        if not text:
            continue
        items.append(
            {
                "start": srt_time(segment.start),
                "end": srt_time(segment.end),
                "raw_text": text,
            }
        )
    duration = getattr(info, "duration", 0.0)
    print(f">>> 识别完成：{duration:.1f}s，{len(items)} 句")
    logger.info("转写完成 duration=%.1fs sentences=%d", duration, len(items))
    return items


# ---------------------------------------------------------------------------
# 3. 大模型：纠错 + 翻译 + 解析 + 意群
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """你是一名母语级英语字幕校对专家兼资深英语教研名师。
输入是一批由语音识别得到的英文句子（raw_asr_text），以及各自的前后句上下文。
请逐句完成四件事：

1. corrected_text（字幕纠错）
   - 修正同音词/形近词错误、缺失的冠词介词、大小写与标点；
   - 只改明显的识别错误，不要改写表达方式；识别无误则原样返回。
2. translation：结合上下文的口语化中文翻译，通顺自然。
3. sense_groups
   - medium：按自然口语停顿切成的意群（完整主谓、长介词短语等）；
   - fine：更细的切分（主谓、动宾等小块）。
   - 铁律：切片必须基于 corrected_text 切分，按顺序直接拼接必须 100% 还原
     corrected_text（包括空格与标点），不得增删改任何字符。
4. analysis（逐句精读讲解，像老师当面对着学生讲；宁可具体到能照着练，也不要空泛）
   - vocabulary：2~4 条 [{"term": "原句中的词/短语", "note": "词性 + 中文义 + 本句里怎么用/常见搭配；必要时附一个可复用短例句"}]
   - listening：1~3 条 [{"phrase": "原句中的语流词串", "note": "先点名语音现象（连读/弱读/闪音/失爆/重音），再给 IPA，再给“听起来像……”的中文近似，最后给一句可照做的跟读提示"}]
   - grammar：1~2 条 [{"point": "语法结构或句型标签", "note": "先给结构骨架（如 be going to + 动词原形），再说它在本句表达什么意图，最后给对应的中文直译式说明"}]
   - 硬要求：每条 note 至少 25 个汉字；不要复述整句、不要写“这是一个重点表达”这类空话；
     原句里信息量大的动词短语、介词搭配、地道小词都要挑出来，而不是只挑一个最显眼的。

vocabulary.term 与 listening.phrase 必须逐字取自 corrected_text。
只输出合法 JSON 数组，禁止代码块标记与任何解释。数组元素顺序与输入 id 对应：
[{"id":0,"corrected_text":"...","translation":"...",
  "sense_groups":{"medium":["..."],"fine":["..."]},
  "analysis":{"vocabulary":[],"listening":[],"grammar":[]}}]
"""


def build_prompt_batch(dialogues: list[dict], start: int, size: int) -> str:
    payload = []
    for offset in range(size):
        index = start + offset
        if index >= len(dialogues):
            break
        payload.append(
            {
                "id": offset,
                "raw_asr_text": dialogues[index]["raw_text"],
                "prev_context": dialogues[index - 1]["raw_text"] if index > 0 else "",
                "next_context": (
                    dialogues[index + 1]["raw_text"]
                    if index + 1 < len(dialogues)
                    else ""
                ),
            }
        )
    return "请处理以下句子批次：\n" + json.dumps(payload, ensure_ascii=False, indent=2)


def extract_json_array(content: str):
    """从模型返回文本中取出 JSON 数组（容忍代码块与前后废话）。"""
    start = content.find("[")
    end = content.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise ValueError("返回内容不含 JSON 数组")
    return json.loads(content[start : end + 1])


def normalize_sense_groups(
    raw: object, corrected: str
) -> tuple[list[str], list[str]]:
    """校验意群拼接；不合法时退化为「整句一段 / 按词切分」。"""
    medium: list[str] = []
    fine: list[str] = []
    if isinstance(raw, dict):
        value = raw.get("medium")
        if isinstance(value, list):
            medium = [chunk for chunk in value if isinstance(chunk, str) and chunk]
        value = raw.get("fine")
        if isinstance(value, list):
            fine = [chunk for chunk in value if isinstance(chunk, str) and chunk]
    if not sense_groups_valid(medium, corrected):
        medium = [corrected]
    if not sense_groups_valid(fine, corrected):
        # 按词切分并保留词间空白（去掉末块尾空格），保证直接拼接仍能还原原句，
        # 避免 App 侧按字符偏移定位时错位。
        fine = re.findall(r"\S+\s*", corrected) or [corrected]
        if fine:
            fine[-1] = fine[-1].rstrip()
    return medium, fine


def normalize_analysis(raw: object) -> dict:
    """把模型返回的解析收敛成 App 结构（grammar/vocabulary/listening）。"""
    result = {"grammar": [], "vocabulary": [], "listening": []}
    if not isinstance(raw, dict):
        return result
    for key, name_field in (
        ("grammar", "point"),
        ("vocabulary", "term"),
        ("listening", "phrase"),
    ):
        entries = raw.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get(name_field)
            note = entry.get("note")
            if isinstance(name, str) and isinstance(note, str):
                name, note = name.strip(), note.strip()
                if name or note:
                    result[key].append({name_field: name, "note": note})
    return result


def call_llm(client, model: str, system: str, user: str, temperature: float = 0.2) -> str:
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=temperature,
    )
    content = response.choices[0].message.content or ""
    return content.strip()


def process_batch(client, model: str, dialogues: list[dict], start: int, size: int):
    """处理一个批次，返回 (start, 逐句结果列表)；单句失败不拖垮整批。"""
    size = min(size, len(dialogues) - start)
    results: dict[int, dict] = {}
    content = ""
    for attempt in (1, 2):
        try:
            content = call_llm(
                client,
                model,
                SYSTEM_PROMPT,
                build_prompt_batch(dialogues, start, size),
            )
            parsed = extract_json_array(content)
            if not isinstance(parsed, list):
                raise ValueError("返回的不是数组")
            entries = [entry for entry in parsed if isinstance(entry, dict)]
            ids = [entry.get("id") for entry in entries]
            if entries and all(isinstance(i, int) for i in ids):
                id_set = set(ids)
                # 整批 id 从 0 连续：直接按 id 归位。
                if id_set == set(range(len(entries))):
                    for entry in entries:
                        results[entry["id"]] = entry
                    break
                # 整批 id 从 1（或其它偏移）连续：整体平移后归位，避免整批错位。
                lowest = min(id_set)
                if id_set == set(range(lowest, lowest + len(entries))):
                    for entry in entries:
                        shifted = entry["id"] - lowest
                        if 0 <= shifted < size:
                            results[shifted] = entry
                    if results:
                        break
            # id 缺失/乱序：按返回顺序兜底（提示词要求顺序与输入一致）。
            for position, entry in enumerate(entries):
                if 0 <= position < size:
                    results[position] = entry
            break
        except Exception as error:  # noqa: BLE001 - 批次失败重试一次
            logger.warning("[批次 %d] 第 %d 次失败: %s", start, attempt, error)
            if attempt == 2:
                logger.error(
                    "[批次 %d] 放弃整批，逐句补齐。原始返回：%s", start, content[:500]
                )

    assembled = []
    for offset in range(size):
        index = start + offset
        raw_text = dialogues[index]["raw_text"]
        entry = results.get(offset, {})
        corrected = entry.get("corrected_text")
        corrected = corrected.strip() if isinstance(corrected, str) else ""
        if not corrected:
            corrected = raw_text
            logger.warning("[句 %d] 缺少 corrected_text，回退原始识别文本", index)

        translation = entry.get("translation")
        translation = translation.strip() if isinstance(translation, str) else ""

        medium, fine = normalize_sense_groups(entry.get("sense_groups"), corrected)
        analysis = normalize_analysis(entry.get("analysis"))

        assembled.append(
            {
                "start": dialogues[index]["start"],
                "end": dialogues[index]["end"],
                "text": corrected,
                "translation": translation,
                "analysis": analysis,
                "sense_groups": {"medium": medium, "fine": fine},
            }
        )
    return start, assembled


def analyze_sentences(client, model: str, dialogues: list[dict], batch_size: int, workers: int):
    """分批并发处理全部句子，返回按顺序排列的结果列表。"""
    batches = [(index, batch_size) for index in range(0, len(dialogues), batch_size)]
    results: list[dict | None] = [None] * len(dialogues)
    print(f">>> 大模型处理：{len(dialogues)} 句 / {len(batches)} 批（并发 {workers}）")
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {
            pool.submit(process_batch, client, model, dialogues, start, size): start
            for start, size in batches
        }
        done = 0
        for future in as_completed(futures):
            start, chunk = future.result()
            for offset, item in enumerate(chunk):
                results[start + offset] = item
            done += len(chunk)
            print(f"\r    进度 {done}/{len(dialogues)} 句", end="", flush=True)
    print()
    return [item for item in results if item is not None]


# 解析过薄的判定门槛：词汇少于 2 条，或任一条 note 少于该字数（中文按字符计），
# 说明模型在敷衍，需要带上下文单独重跑一次。数值来自对真实产物的抽样：合格的讲解
# 一般在 30~60 字，只写“搬家，迁出（公寓/房子）”这种 10 来字的属于不合格。
_MIN_NOTE_CHARS = 20


def analysis_is_thin(analysis: dict) -> bool:
    """解析是否过薄：词汇 < 2 条，或任一条 note 过短。"""
    vocabulary = analysis.get("vocabulary") or []
    if len(vocabulary) < 2:
        return True
    for key, field in (("vocabulary", "note"), ("grammar", "note"), ("listening", "note")):
        for entry in analysis.get(key) or []:
            if isinstance(entry, dict) and len(str(entry.get(field) or "").strip()) < _MIN_NOTE_CHARS:
                return True
    return False


def repair_missing(client, model: str, items: list[dict], workers: int) -> None:
    """对缺译文、缺解析或解析过薄的句子单独补一次（带前后句上下文）。"""

    def needs_repair(item: dict) -> bool:
        analysis = item.get("analysis") or {}
        has_analysis = any(analysis.get(key) for key in ("grammar", "vocabulary", "listening"))
        return not item.get("translation") or not has_analysis or analysis_is_thin(analysis)

    indexes = [index for index, item in enumerate(items) if needs_repair(item)]
    if not indexes:
        return
    print(f">>> 补齐缺失字段 / 补强过薄解析：{len(indexes)} 句")

    def repair(index: int):
        dialogues = [
            {
                "raw_text": items[index]["text"],
                "start": items[index]["start"],
                "end": items[index]["end"],
            }
        ]
        _, chunk = process_batch(client, model, dialogues, 0, 1)
        return index, chunk[0]

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(repair, index) for index in indexes]
        for future in as_completed(futures):
            index, result = future.result()
            current = items[index]
            if not current["translation"] and result["translation"]:
                current["translation"] = result["translation"]
            analysis = current.get("analysis") or {}
            if not any(analysis.get(key) for key in ("grammar", "vocabulary", "listening")):
                current["analysis"] = result["analysis"]
            elif analysis_is_thin(analysis):
                # 只补强更完整的一侧，不拿更薄的结果覆盖已有内容。
                replacement = result.get("analysis") or {}
                if replacement and not analysis_is_thin(replacement):
                    current["analysis"] = replacement


# ---------------------------------------------------------------------------
# 4. 组装与校验
# ---------------------------------------------------------------------------


def finalize_dialogues(items: list[dict]) -> list[dict]:
    """补齐前后句上下文。

    关键点：上下文必须取**纠错后**的相邻句子文本 —— App 端从字幕库取到的就是
    纠错后的句子，翻译缓存键（前句+句子+后句）才能对齐命中。
    """
    for index, item in enumerate(items):
        item["previous"] = items[index - 1]["text"] if index > 0 else ""
        item["next"] = items[index + 1]["text"] if index + 1 < len(items) else ""
        item["index"] = index
    return items


def validate_package(payload: object) -> list[str]:
    """校验解析包（不依赖任何第三方库），返回问题列表。"""
    problems: list[str] = []
    if isinstance(payload, dict):
        items = payload.get("items")
    else:
        items = payload
    if not isinstance(items, list):
        return ["解析包结构不正确：应为句子数组或含 items 的对象"]

    seen: dict[str, str] = {}
    for index, entry in enumerate(items):
        if not isinstance(entry, dict):
            problems.append(f"第 {index + 1} 条不是对象")
            continue
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            problems.append(f"第 {index + 1} 条缺少 text")
            continue
        if "\n" in text:
            problems.append(f"第 {index + 1} 条 text 含换行，App 字幕单行解析会不一致")

        translation = entry.get("translation")
        if not isinstance(translation, str) or not translation.strip():
            problems.append(f"第 {index + 1} 条缺少 translation: {text[:40]!r}")

        analysis = entry.get("analysis")
        if not isinstance(analysis, dict) or not any(
            analysis.get(key) for key in ("grammar", "vocabulary", "listening")
        ):
            problems.append(f"第 {index + 1} 条解析为空: {text[:40]!r}")
        else:
            for key, name_field in (
                ("grammar", "point"),
                ("vocabulary", "term"),
                ("listening", "phrase"),
            ):
                for item in analysis.get(key, []) or []:
                    if not isinstance(item, dict):
                        problems.append(f"第 {index + 1} 条 {key} 元素不是对象")
                        break
                    if not isinstance(item.get(name_field), str) or not isinstance(
                        item.get("note"), str
                    ):
                        problems.append(
                            f"第 {index + 1} 条 {key} 缺少 {name_field}/note"
                        )
                        break

        sense = entry.get("sense_groups")
        medium = sense.get("medium") if isinstance(sense, dict) else None
        fine = sense.get("fine") if isinstance(sense, dict) else None
        if not sense_groups_valid(medium if isinstance(medium, list) else [], text):
            problems.append(f"第 {index + 1} 条 medium 意群拼接不一致")
        if not sense_groups_valid(fine if isinstance(fine, list) else [], text):
            problems.append(f"第 {index + 1} 条 fine 意群拼接不一致")

        expected_previous = items[index - 1].get("text", "") if index > 0 else ""
        expected_next = items[index + 1].get("text", "") if index + 1 < len(items) else ""
        if not isinstance(entry.get("previous"), str) or entry["previous"] != expected_previous:
            problems.append(
                f"第 {index + 1} 条 previous 与上一句文本不一致（翻译缓存会 miss）"
            )
        if not isinstance(entry.get("next"), str) or entry["next"] != expected_next:
            problems.append(
                f"第 {index + 1} 条 next 与下一句文本不一致（翻译缓存会 miss）"
            )

        normalized = normalize_text(text)
        previous_translation = seen.get(normalized)
        if previous_translation is not None and previous_translation != translation:
            problems.append(f"第 {index + 1} 条与前面重复句子译文不同: {text[:40]!r}")
        seen[normalized] = translation
    return problems


def write_srt(items: list[dict], path: Path) -> None:
    lines = []
    for index, item in enumerate(items, 1):
        lines.append(str(index))
        lines.append(f"{item['start']} --> {item['end']}")
        lines.append(item["text"])
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_package(items: list[dict], path: Path, source: Path) -> None:
    payload = {
        "version": PACKAGE_VERSION,
        "source": source.name,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "items": items,
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# 5. 单个文件流水线
# ---------------------------------------------------------------------------


def process_one(
    source: Path,
    args,
    client,
    whisper_model: str,
    device: str,
    compute_type: str,
) -> Path | None:
    base = source.stem
    out_dir = Path(args.out_dir) if args.out_dir else source.parent / f"{base}_output"
    out_dir.mkdir(parents=True, exist_ok=True)
    srt_path = out_dir / f"{base}.srt"
    package_path = out_dir / f"{base}_ai_package.json"
    asr_path = out_dir / f"{base}_asr_raw.json"

    if not args.force and srt_path.exists() and package_path.exists():
        if srt_path.stat().st_size > 0 and package_path.stat().st_size > 0:
            print(f"⏩ 已存在完整产物，跳过：{source.name}")
            return package_path

    print("\n" + "=" * 60)
    print(f"🎬 处理：{source.name}")
    print("=" * 60)
    logger.info("开始处理 %s", source)

    print(">>> [1/5] 准备 App 可导入的音频…")
    audio_path = prepare_audio(source, out_dir, base)
    if audio_path is None:
        return None
    print(f"    音频：{audio_path}")

    if args.force or not asr_path.exists() or asr_path.stat().st_size == 0:
        print(">>> [2/5] 语音识别…")
        dialogues = transcribe(audio_path, whisper_model, device, compute_type)
        asr_path.write_text(
            json.dumps(dialogues, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    else:
        print(">>> [2/5] 复用已有识别结果…")
        dialogues = json.loads(asr_path.read_text(encoding="utf-8"))
    if not dialogues:
        print("⚠️ 没有识别到有效英文语音，已跳过。")
        return None

    print(">>> [3/5] 大模型纠错 + 翻译 + 解析…")
    items = analyze_sentences(
        client, args.model, dialogues, args.batch_size, args.workers
    )
    # 每句都有兜底结果（最差也保留原始识别文本），丢失只会发生在极端异常时。
    if len(items) != len(dialogues):
        logger.warning(
            "批次结果数量异常：识别 %d 句、返回 %d 句，已按返回内容继续",
            len(dialogues),
            len(items),
        )

    repair_missing(client, args.model, items, args.workers)
    finalize_dialogues(items)

    problems = validate_package(items)
    fatal = [
        problem
        for problem in problems
        if "缺少 translation" in problem or "解析为空" in problem
        or "意群" in problem or "换行" in problem
    ]
    if fatal:
        print(f"⚠️ 校验发现 {len(fatal)} 处问题（前 5 条）：")
        for problem in fatal[:5]:
            print(f"    - {problem}")
        logger.warning("校验问题 %d 条: %s", len(fatal), fatal[:10])

    print(">>> [4/5] 写入字幕与解析包…")
    write_srt(items, srt_path)
    write_package(items, package_path, source)
    print(">>> [5/5] 完成")
    print(f"    字幕：{srt_path}")
    print(f"    解析包：{package_path}")
    logger.info("完成 %s sentences=%d", source, len(items))
    return package_path


# ---------------------------------------------------------------------------
# 6. 自检（不依赖第三方库）
# ---------------------------------------------------------------------------


def selftest() -> int:
    sample = [
        {
            "start": "00:00:01,000",
            "end": "00:00:03,500",
            "text": "We have so much in common, even small things.",
            "previous": "",
            "next": "And it's not you.",
            "translation": "我们有很多共同点，甚至连小事都一样。",
            "analysis": {
                "vocabulary": [
                    {"term": "have in common", "note": "固定搭配，意为“有共同点”。"}
                ],
                "listening": [
                    {"phrase": "so much in common", "note": "much 与 in 连读，听起来像 /mutʃɪn/。"}
                ],
                "grammar": [
                    {"point": "even + 名词短语", "note": "even 表示递进强调“甚至连……”。"}
                ],
            },
            "sense_groups": {
                "medium": ["We have", " so much in common,", " even small things."],
                "fine": ["We", " have", " so much in common,", " even", " small things."],
            },
        },
        {
            "start": "00:00:03,500",
            "end": "00:00:05,200",
            "text": "And it's not you.",
            "previous": "We have so much in common, even small things.",
            "next": "",
            "translation": "而且也不是你。",
            "analysis": {
                "vocabulary": [{"term": "not you", "note": "否定指向对方。"}],
                "listening": [{"phrase": "it's not", "note": "it's 弱读为 /ɪts/。"}],
                "grammar": [{"point": "And + 省略句", "note": "承接上文的省略表达。"}],
            },
            "sense_groups": {"medium": ["And it's not you."], "fine": ["And", " it's not you."]},
        },
    ]

    checks: list[tuple[str, bool]] = []
    medium_ok = sense_groups_valid(
        sample[0]["sense_groups"]["medium"], sample[0]["text"]
    )
    punct_drift_ok = sense_groups_valid(
        ["We have so much in common even small things"], sample[0]["text"]
    )
    wrong_chunks_ok = sense_groups_valid(
        ["We have so much", " in commons"], sample[0]["text"]
    )
    no_problem = validate_package(sample) == []
    missing_translation_problems = validate_package(
        [{**sample[0], "translation": ""}]
    )
    mismatch_next_problems = validate_package([{**sample[0], "next": "错句"}])

    checks.append(("意群拼接应通过", medium_ok))
    checks.append(("标点漂移也应通过", punct_drift_ok))
    checks.append(("错误意群应失败", not wrong_chunks_ok))
    checks.append(("正常包应无问题", no_problem))
    checks.append(
        ("缺译文应报错", any("translation" in p for p in missing_translation_problems))
    )
    checks.append(("next 不一致应报错", any("next" in p for p in mismatch_next_problems)))
    # 缓存键只与归一化文本相关：大小写/多空格不应改变哈希。
    checks.append(
        (
            "归一化哈希稳定",
            text_hash("We  have so much. ") == text_hash("we have so much."),
        )
    )
    checks.append(("SRT 时间格式", srt_time(3725.456) == "01:02:05,456"))

    # 前后句上下文必须取纠错后的相邻句（原来用 raw ASR 文本会导致翻译缓存必 miss）。
    finalized = finalize_dialogues(
        [
            {"text": "First sentence."},
            {"text": "Second sentence."},
            {"text": "Third sentence."},
        ]
    )
    context_ok = (
        finalized[0]["previous"] == ""
        and finalized[0]["next"] == "Second sentence."
        and finalized[1]["previous"] == "First sentence."
        and finalized[2]["next"] == ""
    )
    # 意群兜底不能丢空格：按词切分后直接拼接仍须还原原句。
    _, fallback_fine = normalize_sense_groups({}, "We have it.")
    fallback_ok = "".join(fallback_fine) == "We have it."
    checks.append(("前后句取纠错文本", context_ok))
    checks.append(("意群兜底保留间距", fallback_ok))

    # 解析过薄要能被识别出来，否则「补齐」逻辑会放过只有一条短词汇的结果。
    thin_analysis = {
        "vocabulary": [{"term": "not you", "note": "否定指向对方。"}],
        "listening": [{"phrase": "it's not", "note": "it's 弱读为 /ɪts/。"}],
        "grammar": [{"point": "And + 省略句", "note": "承接上文的省略表达。"}],
    }
    detailed_analysis = {
        "vocabulary": [
            {
                "term": "move out",
                "note": "动词短语，搬走、迁出住处；常跟 of + 地点，口语里比 leave 更强调“把东西搬走”。",
            },
            {
                "term": "pack up",
                "note": "收拾行李；把东西装箱打包，搬家场景最常用，也可说 pack up my stuff。",
            },
        ],
        "listening": [
            {
                "phrase": "moving out of",
                "note": "out of 连读成 /aʊ təv/，t 在两个元音之间闪音化为 /d/，听起来像“冒夫”。",
            }
        ],
        "grammar": [
            {
                "point": "be going to + 动词原形",
                "note": "结构是 be going to + do，表示已有计划、马上要做的事，比 will 更强调“已经安排好了”。",
            }
        ],
    }
    checks.append(("解析过薄应被识别", analysis_is_thin(thin_analysis)))
    checks.append(("合格解析不应误判", not analysis_is_thin(detailed_analysis)))

    failed = [name for name, passed in checks if not passed]
    for name, passed in checks:
        print(("✅ " if passed else "❌ ") + name)
    if failed:
        print(f"\n自检失败 {len(failed)} 项：{failed}")
        return 1
    print("\n自检全部通过。")
    return 0


# ---------------------------------------------------------------------------
# 7. 入口
# ---------------------------------------------------------------------------


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="生成 Echo Loop 可导入的离线 AI 解析包（本地语音识别 + 本地大模型）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("input", nargs="?", help="视频/音频文件或文件夹")
    parser.add_argument("--out-dir", help="输出目录（默认：源文件同级的 <名称>_output）")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("OFFLINE_AI_BASE_URL", DEFAULT_BASE_URL),
        help="OpenAI 兼容接口，默认智谱 "
        f"{DEFAULT_BASE_URL}（也可用环境变量 OFFLINE_AI_BASE_URL）",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("OFFLINE_AI_MODEL", DEFAULT_MODEL),
        help=f"模型名称，默认 {DEFAULT_MODEL}（也可用环境变量 OFFLINE_AI_MODEL）",
    )
    parser.add_argument(
        "--api-key",
        default=resolve_api_key_from_env(),
        help="API Key；默认从环境变量 ZISHU_API_KEY1 / OFFLINE_AI_API_KEY / "
        "OPENAI_API_KEY 读取，接本机服务时可留空",
    )
    parser.add_argument(
        "--asr-model",
        default=os.environ.get("OFFLINE_AI_ASR_MODEL", "medium.en"),
        help="faster-whisper 模型：本地目录或 HF 模型名（默认 medium.en，可用 distil-large-v3 提速）",
    )
    parser.add_argument("--device", default="cpu", choices=["cpu", "cuda"], help="推理设备")
    parser.add_argument("--compute-type", default="int8", help="CPU 推荐 int8，GPU 可用 float16")
    parser.add_argument("--batch-size", type=int, default=4, help="每次提交给大模型的句数")
    parser.add_argument("--workers", type=int, default=4, help="大模型并发线程数")
    parser.add_argument("--force", action="store_true", help="忽略已有产物重新生成")
    parser.add_argument("--validate", metavar="PACKAGE.json", help="仅校验已有解析包")
    parser.add_argument("--selftest", action="store_true", help="运行内置自检（不依赖第三方库）")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if args.selftest:
        return selftest()
    if args.validate:
        path = Path(args.validate)
        if not path.exists():
            print(f"❌ 文件不存在：{path}")
            return 1
        problems = validate_package(json.loads(path.read_text(encoding="utf-8")))
        if problems:
            print(f"⚠️ 发现 {len(problems)} 处问题（前 20 条）：")
            for problem in problems[:20]:
                print(f"  - {problem}")
            return 1
        print("✅ 解析包校验通过。")
        return 0

    if not args.input:
        print("用法：python scripts/offline_ai_package.py <视频/音频 或 文件夹> [选项]")
        print("      --selftest / --validate 详见 --help")
        return 0

    setup_logger(Path(__file__).resolve().parent / LOG_NAME)
    source_input = Path(args.input.strip().strip('"'))
    if not source_input.exists():
        print(f"❌ 路径不存在：{source_input}")
        return 1

    sources: list[Path]
    if source_input.is_dir():
        sources = sorted(
            path
            for path in source_input.iterdir()
            if path.is_file()
            and path.suffix.lower() in (VIDEO_EXTS | AUDIO_EXTS)
        )
        print(f"📂 目录内发现 {len(sources)} 个音视频文件")
    else:
        sources = [source_input]
    if not sources:
        print("❌ 未找到可处理的音视频文件")
        return 1

    openai_module = require_module("openai", "pip install openai")
    api_key = require_api_key(args.base_url, args.api_key)
    client = openai_module.OpenAI(api_key=api_key, base_url=args.base_url)

    failures = 0
    for order, source in enumerate(sources, 1):
        print(f"\n[{order}/{len(sources)}] {source.name}")
        try:
            process_one(
                source,
                args,
                client,
                args.asr_model,
                args.device,
                args.compute_type,
            )
        except KeyboardInterrupt:
            print("\n已中断。")
            return 130
        except Exception as error:  # noqa: BLE001 - 单文件失败不影响其它文件
            failures += 1
            logger.exception("处理失败 %s", source)
            print(f"❌ 处理失败：{error}")

    print("\n" + "=" * 60)
    print("🎉 处理结束" if failures == 0 else f"⚠️ 结束，{failures} 个文件失败")
    print("把输出目录里的「音频 + .srt」按平常流程导入 App，")
    print("再到「设置 → AI 模型（本地）→ 导入离线解析包」选择 *_ai_package.json。")
    print(f"日志：{Path(__file__).resolve().parent / LOG_NAME}")
    print("=" * 60)
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
