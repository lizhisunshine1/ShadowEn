#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用「已有的英文字幕 / 中英双语字幕」生成 Echo Loop 离线 AI 解析包。

与 offline_ai_package.py 的区别：
  - 不做语音识别：英文句子直接来自现成字幕（更准，也省掉 ASR 时间）；
  - 已有中文字幕时，中文译文也直接取自字幕，只让大模型补「解析 + 意群」；
  - 只缺中文字幕时，才让大模型补翻译；
  - 产物结构与数据口径完全对齐 offline_ai_package.py，App 端导入方式不变。

字幕支持：.srt / .ass / .ssa / .vtt，按文件名与视频配对（同名，或带 .en/.eng/.zh/.chs
/.cht/.chi/.cn/双语 等后缀）。一个文件里同时有中英文时按 cue 逐行对齐，配对最准。

依赖：pip install openai（ffmpeg 可选，用来从视频里抽 App 可导入的音轨）

示例：
  python scripts/offline_ai_package_from_subs.py "C:\\Users\\Administrator\\Videos\\测试"
  python scripts/offline_ai_package_from_subs.py "C:\\Videos" --dry-run
  python scripts/offline_ai_package_from_subs.py "C:\\Videos\\ep01.mkv" --limit 5
  python scripts/offline_ai_package_from_subs.py --selftest
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# 复用原脚本的数据口径工具，避免两份实现漂移（缓存键、意群校验、产物写入必须一致）。
import offline_ai_package as base  # noqa: E402

SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt"}
PACKAGE_VERSION = base.PACKAGE_VERSION
LOG_NAME = "offline_ai_package_from_subs.log"

logger = logging.getLogger("offline_ai_subs")

# 中文字幕文件名里的语言后缀，用于在只有一份字幕时判断语言（内容判定仍为主）。
ZH_TAGS = {
    "zh", "chi", "chs", "cht", "cn", "zhcn", "zhhans", "zhhant", "zhtw",
    "中文", "中字", "简体", "繁体", "中方",
}
EN_TAGS = {"en", "eng", "english", "enus", "engb", "sc", "sdh"}
BOTH_TAGS = {"bilingual", "bi", "双语", "中英", "中英双语", "chseng", "engchs"}
LANG_TAGS = ZH_TAGS | EN_TAGS | BOTH_TAGS

_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'’\-]*")
_ASS_TAG = re.compile(r"\{[^}]*\}")


# ---------------------------------------------------------------------------
# 1. 字幕解析
# ---------------------------------------------------------------------------


def _seconds_to_srt(seconds: float) -> str:
    return base.srt_time(seconds)


def _parse_time(raw: str, ms_digits: int) -> float:
    """解析 SRT / VTT / ASS 的时间码为秒。ASS 用厘秒（2 位），SRT 用毫秒（3 位）。"""
    text = raw.strip().replace(",", ".")
    match = re.match(r"(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[.](\d+))?$", text)
    if not match:
        raise ValueError(f"无法解析时间码：{raw!r}")
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    fraction = match.group(4) or "0"
    # 兼容 2 位（厘秒）与 3 位（毫秒）写法。
    value = int(fraction.ljust(ms_digits, "0")[:ms_digits])
    return hours * 3600 + minutes * 60 + seconds + value / (10**ms_digits)


def _split_by_language(lines: list[str]) -> tuple[str, str]:
    """把一个 cue 的多行拆成（中文, 英文）；中文行内不加空格拼接。"""
    zh_lines: list[str] = []
    en_lines: list[str] = []
    for line in lines:
        text = " ".join(line.split())
        if not text:
            continue
        if _CJK.search(text):
            zh_lines.append(text)
        elif _LATIN_WORD.search(text):
            en_lines.append(text)
    zh = "".join(zh_lines).strip()
    en = " ".join(en_lines).strip()
    return zh, en


def _merge_cues_by_sentence(cues: list[dict]) -> list[dict]:
    """把被字幕切碎的口语片段按句末标点合并成整句（中英同时合并，保持对齐）。"""
    merged: list[dict] = []
    pending: dict | None = None
    for cue in cues:
        if pending is None:
            pending = dict(cue)
        else:
            pending["end"] = cue["end"]
            pending["text"] = f"{pending['text']} {cue['text']}".strip()
            if cue["translation"]:
                previous = pending["translation"]
                pending["translation"] = f"{previous}{cue['translation']}"
        # 句末标点（含引号/括号收尾）才算一句结束。
        if re.search(r'[.!?…]["\'’)\]]*\s*$', pending["text"]):
            merged.append(pending)
            pending = None
    if pending is not None:
        merged.append(pending)
    return merged


def parse_srt_like(raw: str) -> list[dict]:
    """解析 SRT / WebVTT（两者结构相同，VTT 只是多头部与点号毫秒）。"""
    cues: list[dict] = []
    blocks = re.split(r"\r?\n\s*\r?\n", raw.replace("\ufeff", "").strip())
    for block in blocks:
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        time_index = next(
            (index for index, line in enumerate(lines) if "-->" in line), None
        )
        if time_index is None:
            continue
        left, _, right = lines[time_index].partition("-->")
        try:
            start = _parse_time(left, 3)
            # 右侧可能跟 "position:..." 之类的 VTT 参数。
            end = _parse_time(right.strip().split(" ")[0], 3)
        except ValueError:
            logger.warning("跳过无法解析的时间行：%s", lines[time_index])
            continue
        text_lines = lines[time_index + 1 :]
        cues.append(
            {
                "start": start,
                "end": end,
                "lines": text_lines,
            }
        )
    return cues


def parse_ass(raw: str) -> list[dict]:
    """解析 ASS / SSA，去掉样式标签，跳过 Banner / Scroll 这类滚动声明字幕。"""
    cues: list[dict] = []
    for line in raw.replace("\ufeff", "").splitlines():
        if not line.startswith("Dialogue:"):
            continue
        fields = line[len("Dialogue:") :].split(",", 9)
        if len(fields) < 10:
            logger.warning("跳过字段不完整的对话行：%s", line[:80])
            continue
        effect = fields[8].strip().lower()
        if "banner" in effect or "scroll" in effect:
            continue
        try:
            start = _parse_time(fields[1].strip(), 2)
            end = _parse_time(fields[2].strip(), 2)
        except ValueError:
            logger.warning("跳过无法解析的时间行：%s", line[:80])
            continue
        text = _ASS_TAG.sub("", fields[9])
        text = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
        cues.append({"start": start, "end": end, "lines": text.splitlines()})
    return cues


def read_subtitle(path: Path) -> list[dict]:
    """读一份字幕，返回 [{"start": "HH:MM:SS,mmm", "end": ..., "text": 英文, "translation": 中文}]。"""
    raw = io.open(path, encoding="utf-8-sig", errors="replace").read()
    ext = path.suffix.lower()
    raw_cues = parse_ass(raw) if ext in {".ass", ".ssa"} else parse_srt_like(raw)
    result = []
    for cue in raw_cues:
        zh, en = _split_by_language(cue["lines"])
        if not en:
            # 只有中文的行（片头声明、纯音效）对解析包没用。
            continue
        result.append(
            {
                "start": _seconds_to_srt(cue["start"]),
                "end": _seconds_to_srt(cue["end"]),
                "text": en,
                "translation": zh,
            }
        )
    return result


# ---------------------------------------------------------------------------
# 2. 视频与字幕配对
# ---------------------------------------------------------------------------


def _tag_of(stem: str) -> str:
    """取字幕文件名里视频名之后的部分，作为语言后缀标记。"""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", stem.lower())


def find_subtitles(video: Path, candidates: list[Path]) -> list[Path]:
    """找出属于该视频的字幕文件：同名，或「同名 + 语言后缀」。"""
    video_tag = _tag_of(video.stem)
    matches = []
    for path in candidates:
        tag = _tag_of(path.stem)
        if tag == video_tag:
            matches.append(path)
            continue
        if not tag.startswith(video_tag):
            continue
        # 只认语言后缀，避免 ep01 误吃 ep010.zh.srt 这类相邻集字幕。
        if tag[len(video_tag) :] in LANG_TAGS:
            matches.append(path)
    return matches


def pick_subtitles(paths: list[Path]) -> tuple[list[dict], str]:
    """从候选字幕里选出「英文轨 + 中文轨」，返回（cue 列表, 说明）。

    优先用一份同时含中英的字幕（cue 级天然对齐）；否则英文一份、中文一份按顺序配对，
    且只在两边 cue 数量一致时才敢用中文对齐，避免串行错位。
    """
    parsed = [(path, read_subtitle(path)) for path in paths]
    parsed = [(path, cues) for path, cues in parsed if cues]
    if not parsed:
        return [], "没有可用字幕"

    bilingual = [
        (path, cues)
        for path, cues in parsed
        if sum(1 for cue in cues if cue["translation"]) >= max(1, len(cues) * 0.8)
    ]
    if bilingual:
        path, cues = max(bilingual, key=lambda item: len(item[1]))
        return cues, f"中英双语字幕（{path.name}，{len(cues)} 句）"

    english = max(parsed, key=lambda item: len(item[1]))
    en_path, en_cues = english
    zh_pool = [
        (path, cues)
        for path, cues in parsed
        if path != en_path
        and sum(1 for cue in cues if cue["translation"]) >= max(1, len(cues) * 0.8)
    ]
    if zh_pool:
        zh_path, zh_cues = max(zh_pool, key=lambda item: len(item[1]))
        if len(zh_cues) == len(en_cues):
            for en_cue, zh_cue in zip(en_cues, zh_cues):
                en_cue["translation"] = zh_cue["translation"]
            return en_cues, f"英文 + 中文字幕（{en_path.name} / {zh_path.name}，{len(en_cues)} 句）"
        logger.warning(
            "中英字幕句数不一致（%d / %d），中文不参与对齐，改由大模型翻译",
            len(en_cues),
            len(zh_cues),
        )
    return en_cues, f"英文字幕（{en_path.name}，{len(en_cues)} 句）"


# ---------------------------------------------------------------------------
# 3. 大模型：翻译（可选）+ 解析 + 意群
# ---------------------------------------------------------------------------

ANALYSIS_SPEC = """3. sense_groups
   - medium：按自然口语停顿切成的意群（完整主谓、长介词短语等）；
   - fine：更细的切分（主谓、动宾等小块）。
   - 铁律：切片必须严格基于 text 切分，按顺序直接拼接必须 100% 还原 text
     （包括空格与标点），不得增删改任何字符。
4. analysis（逐句精读讲解，像老师当面对着学生讲；宁可具体到能照着练，也不要空泛）
   - vocabulary：2~4 条 [{"term": "原句中的词/短语", "note": "词性 + 中文义 + 本句里怎么用/常见搭配；必要时附一个可复用短例句"}]
   - listening：1~3 条 [{"phrase": "原句中的语流词串", "note": "先点名语音现象（连读/弱读/闪音/失爆/重音），再给 IPA，再给“听起来像……”的中文近似，最后给一句可照做的跟读提示"}]
   - grammar：1~2 条 [{"point": "语法结构或句型标签", "note": "先给结构骨架（如 be going to + 动词原形），再说它在本句表达什么意图，最后给对应的中文直译式说明"}]
   - 硬要求：每条 note 至少 25 个汉字；不要复述整句、不要写“这是一个重点表达”这类空话；
     原句里信息量大的动词短语、介词搭配、地道小词都要挑出来，而不是只挑一个最显眼的。

vocabulary.term 与 listening.phrase 必须逐字取自 text。"""

SYSTEM_PROMPT_TRANSLATE = f"""你是一名资深英语教研名师，正在为现成英文字幕做逐句精读讲解。
输入是人工校对过的字幕句子（text），逐句完成三件事：

1. translation：结合上下文的口语化中文翻译，通顺自然，不要生硬直译。
{ANALYSIS_SPEC}

只输出合法 JSON 数组，禁止代码块标记与任何解释。数组元素顺序与输入 id 对应：
[{{"id":0,"translation":"...","sense_groups":{{"medium":["..."],"fine":["..."]}},
  "analysis":{{"vocabulary":[],"listening":[],"grammar":[]}}}}]
"""

SYSTEM_PROMPT_NO_TRANSLATE = f"""你是一名资深英语教研名师，正在为现成中英字幕做逐句精读讲解。
输入是人工校对过的英文字幕句子（text），中文译文已经确定，不要输出也不要改动译文。
只需完成下面两件事：

1. sense_groups 与 2. analysis 的要求如下：
{ANALYSIS_SPEC}

只输出合法 JSON 数组，禁止代码块标记与任何解释。数组元素顺序与输入 id 对应：
[{{"id":0,"sense_groups":{{"medium":["..."],"fine":["..."]}},
  "analysis":{{"vocabulary":[],"listening":[],"grammar":[]}}}}]
"""


def build_prompt_batch(items: list[dict], start: int, size: int) -> str:
    payload = []
    for offset in range(size):
        index = start + offset
        if index >= len(items):
            break
        payload.append(
            {
                "id": offset,
                "text": items[index]["text"],
                "prev_context": items[index - 1]["text"] if index > 0 else "",
                "next_context": (
                    items[index + 1]["text"] if index + 1 < len(items) else ""
                ),
            }
        )
    return "请处理以下句子批次：\n" + json.dumps(payload, ensure_ascii=False, indent=2)


def process_batch(
    client,
    model: str,
    items: list[dict],
    start: int,
    size: int,
    need_translation: bool,
):
    """处理一个批次，返回 (start, 逐句结果)；单批失败不拖垮整批。"""
    size = min(size, len(items) - start)
    system = SYSTEM_PROMPT_TRANSLATE if need_translation else SYSTEM_PROMPT_NO_TRANSLATE
    results: dict[int, dict] = {}
    content = ""
    for attempt in (1, 2):
        try:
            content = base.call_llm(
                client, model, system, build_prompt_batch(items, start, size)
            )
            parsed = base.extract_json_array(content)
            if not isinstance(parsed, list):
                raise ValueError("返回的不是数组")
            entries = [entry for entry in parsed if isinstance(entry, dict)]
            ids = [entry.get("id") for entry in entries]
            if entries and all(isinstance(i, int) for i in ids):
                id_set = set(ids)
                if id_set == set(range(len(entries))):
                    for entry in entries:
                        results[entry["id"]] = entry
                    break
                lowest = min(id_set)
                if id_set == set(range(lowest, lowest + len(entries))):
                    for entry in entries:
                        shifted = entry["id"] - lowest
                        if 0 <= shifted < size:
                            results[shifted] = entry
                    if results:
                        break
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
        item = items[index]
        entry = results.get(offset, {})
        translation = entry.get("translation")
        translation = translation.strip() if isinstance(translation, str) else ""
        if not translation:
            # 字幕里已有的中文优先，其次才是模型给的。
            translation = item.get("translation") or ""
        medium, fine = base.normalize_sense_groups(entry.get("sense_groups"), item["text"])
        assembled.append(
            {
                "start": item["start"],
                "end": item["end"],
                "text": item["text"],
                "translation": translation,
                "analysis": base.normalize_analysis(entry.get("analysis")),
                "sense_groups": {"medium": medium, "fine": fine},
            }
        )
    return start, assembled


def analyze_sentences(
    client, model: str, items: list[dict], batch_size: int, workers: int, need_translation: bool
):
    batches = [(index, batch_size) for index in range(0, len(items), batch_size)]
    results: list[dict | None] = [None] * len(items)
    print(f">>> 大模型处理：{len(items)} 句 / {len(batches)} 批（并发 {workers}）")
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {
            pool.submit(
                process_batch, client, model, items, start, size, need_translation
            ): start
            for start, size in batches
        }
        done = 0
        for future in as_completed(futures):
            start, chunk = future.result()
            for offset, item in enumerate(chunk):
                results[start + offset] = item
            done += len(chunk)
            print(f"\r    进度 {done}/{len(items)} 句", end="", flush=True)
    print()
    return [item for item in results if item is not None]


def repair_missing(
    client, model: str, items: list[dict], workers: int, need_translation: bool
) -> None:
    """补齐缺译文 / 缺解析 / 解析过薄的句子（带前后句上下文单独重跑）。"""

    def needs_repair(item: dict) -> bool:
        analysis = item.get("analysis") or {}
        has_analysis = any(analysis.get(key) for key in ("grammar", "vocabulary", "listening"))
        return (
            (need_translation and not item.get("translation"))
            or not has_analysis
            or base.analysis_is_thin(analysis)
        )

    indexes = [index for index, item in enumerate(items) if needs_repair(item)]
    if not indexes:
        return
    print(f">>> 补齐缺失字段 / 补强过薄解析：{len(indexes)} 句")

    def repair(index: int):
        single = [items[index]]
        _, chunk = process_batch(client, model, single, 0, 1, need_translation)
        return index, chunk[0]

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(repair, index) for index in indexes]
        for future in as_completed(futures):
            index, result = future.result()
            current = items[index]
            if need_translation and not current.get("translation") and result["translation"]:
                current["translation"] = result["translation"]
            analysis = current.get("analysis") or {}
            if not any(analysis.get(key) for key in ("grammar", "vocabulary", "listening")):
                current["analysis"] = result["analysis"]
            elif base.analysis_is_thin(analysis):
                replacement = result.get("analysis") or {}
                if replacement and not base.analysis_is_thin(replacement):
                    current["analysis"] = replacement


# ---------------------------------------------------------------------------
# 4. 单个视频流水线
# ---------------------------------------------------------------------------


def collect_sources(root: Path, recursive: bool) -> tuple[list[Path], list[Path]]:
    iterator = root.rglob("*") if recursive else root.iterdir()
    videos: list[Path] = []
    subtitles: list[Path] = []
    for path in iterator:
        if not path.is_file():
            continue
        ext = path.suffix.lower()
        if ext in base.VIDEO_EXTS or ext in base.AUDIO_EXTS:
            videos.append(path)
        elif ext in SUB_EXTS:
            subtitles.append(path)
    return sorted(videos), sorted(subtitles)


def process_one(source: Path, args, subtitles: list[Path], client) -> Path | None:
    base_name = source.stem
    out_dir = Path(args.out_dir) if args.out_dir else source.parent / f"{base_name}_output"
    srt_path = out_dir / f"{base_name}.srt"
    package_path = out_dir / f"{base_name}_ai_package.json"
    subs_path = out_dir / f"{base_name}_subs_raw.json"

    cues, note = pick_subtitles(subtitles)
    if not cues:
        print(f"⏩ 没有可用字幕，跳过：{source.name}")
        return None

    if not args.no_merge_cues:
        cues = _merge_cues_by_sentence(cues)

    if args.limit:
        cues = cues[: args.limit]

    need_translation = sum(1 for cue in cues if not cue["translation"]) > 0
    missing = sum(1 for cue in cues if not cue["translation"])
    print(f"    字幕来源：{note}")
    print(f"    待处理 {len(cues)} 句；缺中文译文 {missing} 句，"
          f"{'需大模型翻译' if need_translation else '译文全部来自字幕'}")

    if args.dry_run:
        print("    （--dry-run：只列出配对结果，不调用大模型）")
        for cue in cues[:5]:
            print(f"      {cue['start']} | {cue['text'][:60]} | {cue['translation'][:30]}")
        return None

    if not args.force and srt_path.exists() and package_path.exists():
        if srt_path.stat().st_size > 0 and package_path.stat().st_size > 0:
            print(f"⏩ 已存在完整产物，跳过：{source.name}")
            return package_path

    out_dir.mkdir(parents=True, exist_ok=True)
    subs_path.write_text(
        json.dumps(cues, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if not args.no_audio:
        print(">>> [1/4] 准备 App 可导入的音频…")
        audio_path = base.prepare_audio(source, out_dir, base_name)
        if audio_path is None:
            return None
        print(f"    音频：{audio_path}")
    else:
        print(">>> [1/4] 跳过音频（--no-audio），App 里直接导入原视频")

    print(">>> [2/4] 大模型补解析 / 意群" + ("（含翻译）" if need_translation else "") + "…")
    items = analyze_sentences(
        client, args.model, cues, args.batch_size, args.workers, need_translation
    )
    if len(items) != len(cues):
        logger.warning(
            "结果数量异常：输入 %d 句、返回 %d 句，已按返回内容继续", len(cues), len(items)
        )
    repair_missing(client, args.model, items, args.workers, need_translation)
    base.finalize_dialogues(items)

    problems = base.validate_package(items)
    fatal = [
        problem
        for problem in problems
        if "缺少 translation" in problem
        or "解析为空" in problem
        or "意群" in problem
        or "换行" in problem
    ]
    if fatal:
        print(f"⚠️ 校验发现 {len(fatal)} 处问题（前 5 条）：")
        for problem in fatal[:5]:
            print(f"    - {problem}")
        logger.warning("校验问题 %d 条: %s", len(fatal), fatal[:10])

    print(">>> [3/4] 写入字幕与解析包…")
    base.write_srt(items, srt_path)
    base.write_package(items, package_path, source)
    print(">>> [4/4] 完成")
    print(f"    字幕：{srt_path}")
    print(f"    解析包：{package_path}")
    logger.info("完成 %s sentences=%d", source, len(items))
    return package_path


# ---------------------------------------------------------------------------
# 5. 自检（不联网、不依赖第三方库）
# ---------------------------------------------------------------------------


def selftest() -> int:
    checks: list[tuple[str, bool]] = []

    srt_sample = (
        "1\n00:00:01,000 --> 00:00:03,500\nHi, Charlie, there you are.\n\n"
        "2\n00:00:03,500 --> 00:00:05,200\n才九个月大 多可爱啊\nNine months old.\n"
    )
    srt_cues = parse_srt_like(srt_sample)
    checks.append(("SRT 解析出 2 条", len(srt_cues) == 2))
    zh, en = _split_by_language(srt_cues[1]["lines"])
    checks.append(("中英行拆分正确", zh == "才九个月大 多可爱啊" and en == "Nine months old."))
    checks.append(("时间码转换正确", _seconds_to_srt(3725.456) == "01:02:05,456"))

    ass_sample = (
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:02.96,0:00:05.22,*Default,NTP,0,0,0,,嗨 Charlie\\N"
        "{\\fnArial}Hi, Charlie, there you are.\n"
        "Dialogue: 0,0:00:01.40,0:00:35.40,*Default,NTP,0,0,342,Banner;12;0;50,"
        "本作品之片源来自互联网\n"
    )
    ass_cues = parse_ass(ass_sample)
    checks.append(("ASS 解析跳过 Banner", len(ass_cues) == 1))
    zh2, en2 = _split_by_language(ass_cues[0]["lines"])
    checks.append(("ASS 样式标签已清除", en2 == "Hi, Charlie, there you are." and zh2.startswith("嗨")))

    merge_input = [
        {"start": "00:00:01,000", "end": "00:00:02,000", "text": "To help you survive our", "translation": "来帮你立足于我们这个"},
        {"start": "00:00:02,000", "end": "00:00:03,000", "text": "special family.", "translation": "特别的家"},
        {"start": "00:00:03,000", "end": "00:00:04,000", "text": "Okay?", "translation": "好吗？"},
    ]
    merged = _merge_cues_by_sentence(merge_input)
    checks.append(("按句末标点合并成 2 句", len(merged) == 2))
    checks.append(
        (
            "合并后中英仍对齐",
            merged[0]["text"] == "To help you survive our special family."
            and merged[0]["translation"] == "来帮你立足于我们这个特别的家",
        )
    )

    checks.append(("中文字幕判定", bool(_CJK.search("才九个月大")) and not _CJK.search("Nine months")))
    video = Path("D:/videos/Episode 01.mkv")
    subtitle_pool = [
        Path("D:/videos/Episode 01.ass"),
        Path("D:/videos/Episode 01.zh.srt"),
        Path("D:/videos/Episode 01.eng.srt"),
        Path("D:/videos/Episode 010.zh.srt"),
        Path("D:/videos/Another.zh.srt"),
    ]
    matched = {path.name for path in find_subtitles(video, subtitle_pool)}
    checks.append(
        (
            "同名与语言后缀命中、相邻集不误配",
            matched == {"Episode 01.ass", "Episode 01.zh.srt", "Episode 01.eng.srt"},
        )
    )

    failed = [name for name, passed in checks if not passed]
    for name, passed in checks:
        print(("✅ " if passed else "❌ ") + name)
    if failed:
        print(f"\n自检失败 {len(failed)} 项：{failed}")
        return 1
    print("\n自检全部通过。")
    return 0


# ---------------------------------------------------------------------------
# 6. 入口
# ---------------------------------------------------------------------------


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="用已有字幕生成 Echo Loop 离线 AI 解析包（不做语音识别）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("input", nargs="?", help="视频/音频文件或文件夹")
    parser.add_argument("--out-dir", help="输出目录（默认：源文件同级的 <名称>_output）")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("OFFLINE_AI_BASE_URL", base.DEFAULT_BASE_URL),
        help="OpenAI 兼容接口，默认智谱 "
        f"{base.DEFAULT_BASE_URL}（也可用环境变量 OFFLINE_AI_BASE_URL）",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("OFFLINE_AI_MODEL", base.DEFAULT_MODEL),
        help=f"模型名称，默认 {base.DEFAULT_MODEL}（也可用环境变量 OFFLINE_AI_MODEL）",
    )
    parser.add_argument(
        "--api-key",
        default=base.resolve_api_key_from_env(),
        help="API Key；默认从环境变量 ZISHU_API_KEY1 / OFFLINE_AI_API_KEY / "
        "OPENAI_API_KEY 读取，接本机服务时可留空",
    )
    parser.add_argument("--batch-size", type=int, default=4, help="每次提交给大模型的句数")
    parser.add_argument("--workers", type=int, default=4, help="大模型并发线程数")
    parser.add_argument("--force", action="store_true", help="忽略已有产物重新生成")
    parser.add_argument("--no-audio", action="store_true", help="不抽取音频（App 里直接导入原视频）")
    parser.add_argument(
        "--no-merge-cues",
        action="store_true",
        help="不合并碎字幕（默认按句末标点把一条字幕切成多行文字的情况合并成整句）",
    )
    parser.add_argument("--limit", type=int, help="只处理前 N 句（试跑用）")
    parser.add_argument("--recursive", action="store_true", help="递归扫描子目录")
    parser.add_argument("--dry-run", action="store_true", help="只报告字幕配对结果，不调用大模型")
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
        problems = base.validate_package(json.loads(path.read_text(encoding="utf-8")))
        if problems:
            print(f"⚠️ 发现 {len(problems)} 处问题（前 20 条）：")
            for problem in problems[:20]:
                print(f"  - {problem}")
            return 1
        print("✅ 解析包校验通过。")
        return 0

    if not args.input:
        print("用法：python scripts/offline_ai_package_from_subs.py <视频 或 文件夹> [选项]")
        print("      --dry-run / --selftest / --validate 详见 --help")
        return 0

    base.setup_logger(SCRIPT_DIR / LOG_NAME)
    input_path = Path(args.input.strip().strip('"'))
    if not input_path.exists():
        print(f"❌ 路径不存在：{input_path}")
        return 1

    if input_path.is_dir():
        sources, subtitles = collect_sources(input_path, args.recursive)
        print(f"📂 目录内发现 {len(sources)} 个音视频、{len(subtitles)} 个字幕文件")
    else:
        sources, subtitles = [input_path], collect_sources(input_path.parent, False)[1]
    if not sources:
        print("❌ 未找到可处理的音视频文件")
        return 1

    # 先把配对结果打出来，缺字幕的文件在跑大模型前就能发现。
    plan: list[tuple[Path, list[Path]]] = []
    for source in sources:
        matched = find_subtitles(source, subtitles)
        cues, note = pick_subtitles(matched) if matched else ([], "未找到字幕")
        flag = "✅" if cues else "⏩"
        print(f"{flag} {source.name} ← {note}")
        if cues:
            plan.append((source, matched))
    if not plan:
        print("❌ 没有任何音视频找到可用字幕")
        return 1

    client = None
    if not args.dry_run:
        openai_module = base.require_module("openai", "pip install openai")
        api_key = base.require_api_key(args.base_url, args.api_key)
    client = openai_module.OpenAI(api_key=api_key, base_url=args.base_url)

    failures = 0
    for order, (source, matched) in enumerate(plan, 1):
        print(f"\n[{order}/{len(plan)}] {source.name}")
        try:
            process_one(source, args, matched, client)
        except KeyboardInterrupt:
            print("\n已中断。")
            return 130
        except Exception as error:  # noqa: BLE001 - 单文件失败不影响其它文件
            failures += 1
            logger.exception("处理失败 %s", source)
            print(f"❌ 处理失败：{error}")

    print("\n" + "=" * 60)
    print("🎉 处理结束" if failures == 0 else f"⚠️ 结束，{failures} 个文件失败")
    print("把输出目录里的「音频 + .srt」导入 App，再到「设置 → AI 模型（本地）→ 导入离线解析包」。")
    print(f"日志：{SCRIPT_DIR / LOG_NAME}")
    print("=" * 60)
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
