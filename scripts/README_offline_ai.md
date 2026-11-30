# 离线 AI 解析包脚本（Windows 本机）

把一个视频/音频，一次性做完「语音识别 → 字幕纠错 → 中文翻译 → 句子解析 → 意群切分」，
产出 App 可直接导入的解析包；导入后逐句点「解析 / 翻译 / 小意群」秒出结果，不再请求大模型。

## 一、安装依赖（一次性）

```powershell
# Python 3.10+（当前机器已是 3.13）
pip install faster-whisper openai
```

- `faster-whisper` 自带 PyAV，可以自己解码视频音轨；如果机器装了 ffmpeg 会优先用它转码（更快）。
- 首次运行会按 `HF_ENDPOINT=https://hf-mirror.com` 下载 ASR 模型；也可以提前把模型下载到本地目录，用 `--asr-model` 指过去。

## 二、跑一个文件

默认已经指向智谱：`https://open.bigmodel.cn/api/paas/v4` + `glm-4-flash`，Key 不写进代码，先设环境变量：

```powershell
cd C:\lzj\good\Echo-Loop
$env:ZISHU_API_KEY1 = "你的智谱 Key"
python scripts\offline_ai_package.py "D:\Movies\ep01.mp4"
```

要换个模型或接回本机推理服务，参数直接改默认值：

```powershell
python scripts\offline_ai_package.py "D:\Movies\ep01.mp4" `
    --base-url http://127.0.0.1:8096/v1 --model gemini-3.6-flash --api-key 123
```

跑整个目录（自动跳过已完成的）：

```powershell
python scripts\offline_ai_package.py "D:\Movies\EnglishSeries" --workers 4
```

参数都可用环境变量：`OFFLINE_AI_BASE_URL`、`OFFLINE_AI_MODEL`、`OFFLINE_AI_API_KEY`、`OFFLINE_AI_ASR_MODEL`；
API Key 依次读 `ZISHU_API_KEY1` → `OFFLINE_AI_API_KEY` → `OPENAI_API_KEY`，云端接口缺 Key 时会直接报错提示，本机地址（localhost / 127.0.0.1）可以留空。

常用选项：

| 选项 | 说明 |
| --- | --- |
| `--asr-model` | 本地模型目录或 HF 模型名，默认 `medium.en`（更快可用 `distil-large-v3`） |
| `--device` / `--compute-type` | `cpu/int8`（默认）或 `cuda/float16` |
| `--batch-size` | 每批提交给大模型的句数，默认 4 |
| `--workers` | 大模型并发数，默认 4 |
| `--force` | 忽略已有产物重新生成 |
| `--validate xxx_ai_package.json` | 只校验解析包（不需要装任何第三方库） |
| `--selftest` | 内置自检（校验意群拼接/字段完整性等） |

## 三、产物

```
<名称>_output\
  <名称>.m4a（或原始音频扩展名）   ← 导入 App 的音频
  <名称>.srt                        ← 纠错后的英文字幕，导入 App 时必须用它
  <名称>_ai_package.json            ← 导入 App 的解析包
  <名称>_asr_raw.json               ← 原始识别结果（复用/排查用）
```

## 四、导入 App

1. 按平常流程把 `音频 + .srt` 导入 App（**必须用脚本输出的 srt**，句子文本要和解析包一致）。
2. 设置 → 「AI 模型（本地）」→ 填接口地址/模型名（可点「测试连接」）→ 保存。
3. 同一页「导入离线解析包」→ 选 `*_ai_package.json`。
4. 回到逐句精听，点「解析 / 翻译 / 小意群」直接从本地缓存出结果。

## 五、数据口径为什么必须这样（已核对 App 源码）

App 的 AI 缓存表是 `sentence_ai_cache(textHash, type, result)`：

| 功能 | textHash | type | result |
| --- | --- | --- | --- |
| 翻译 | `translationContextHash(前句, 句子, 后句)`（含版本号 `1`） | `translation_v2:zh-CN` / `zh-TW` | `{"translation": "..."}` |
| 解析 | `hashText(句子)` | `analysis_v2:zh-CN` / `zh-TW` | `{grammar,vocabulary,listening}` |
| 意群 | `hashText(句子)` | `sense_groups` | `{medium,fine}` |

`hashText` = SHA-256(去首尾空白 → 小写 → 合并连续空白)。因此：

- **大小写、空格差异不影响命中**，但**标点必须一致** —— 解析包里的 `text` 与 srt 字幕必须是同一份纠错后文本；
- **翻译的 previous/next 必须是纠错后的相邻句**（原始 ASR 文本会导致缓存键对不上，这是原参考脚本最大的问题）；
- 意群拼接校验按 App 口径：直接拼接相等，或去掉空白+Unicode 标点后相等。

`--validate` 会逐条检查以上各项（含 previous/next 与相邻句是否一致），不需要装第三方库。

## 六、故障排查

- **App 里点了还转圈**：说明缓存没命中。先看导入时提示的「解析/翻译/意群」数量，再确认 App 里那篇字幕是不是脚本输出的 `*.srt`；若句子里改过标点，需要重新生成解析包。
- **导入 0 句**：JSON 结构不对，重新看 `--validate` 输出。
- **大模型报 404**：`--base-url` 一般要带 `/v1`（脚本对「只有主机名」的地址会自动补 `/v1`）。
- **手机连不上电脑上的模型**：手机与电脑要在同一局域网，App 里填电脑的局域网 IP（不是 `127.0.0.1`），Windows 防火墙放行该端口；App 已允许明文 HTTP，地址直接写 `http://192.168.x.x:端口/v1` 即可。
- **ASR 很慢**：换 `--asr-model distil-large-v3` 或 `--compute-type int8`，并在 BIOS/驱动允许时用 `--device cuda`。
- **日志**：`scripts\offline_ai_package.log`。

## 七、已有字幕的片子：`offline_ai_package_from_subs.py`

片源自带英文字幕（或中英双语字幕）时不要走 ASR——ASR 的错词会直接污染缓存键，而字幕本来就是成品文本。这个脚本只做「读字幕 → 补解析/意群 → 出包」，产物结构与数据口径与 `offline_ai_package.py` 完全一致，App 端导入方式不变。

```powershell
# 整目录：自动配对视频与字幕，逐个生成
python scripts\offline_ai_package_from_subs.py "C:\Users\Administrator\Videos\测试"

# 先看配对结果，不花钱不联网
python scripts\offline_ai_package_from_subs.py "C:\Videos" --dry-run

# 试跑前 5 句确认质量
python scripts\offline_ai_package_from_subs.py "C:\Videos\ep01.mkv" --limit 5 --force
```

能省掉的活：

- 有英文字幕 → 不做 ASR；
- 有中文字幕 → 不让大模型翻译，译文直接用字幕原文（更准、更快）；
- 两者都没有 → 这个脚本不管，用 `offline_ai_package.py`。

字幕格式支持 `.srt` / `.ass` / `.ssa` / `.vtt`。配对规则是「同名」或「同名 + 语言后缀」（`.en/.eng/.zh/.chs/.cht/.cn/.chi/双语…`），`ep01` 不会误吃 `ep010.zh.srt`。一个文件里同时含中英文（ASS 常见：中文一行、英文一行）时按 cue 逐行对齐，是最准的情况；分开的两个文件只有句数完全相等时才会按序配对，否则告警并回退成大模型翻译。

默认按句末标点把碎字幕合并成整句（ASS 里一条字幕常常只有两三个词）。合并只改切分，不改文字内容，`--no-merge-cues` 可关闭。

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--dry-run` | 只打印「视频 ← 字幕来源」配对表和前几句，不调大模型 |
| `--selftest` | 内置自检（解析、对齐、配对），不依赖第三方库 |
| `--validate 包.json` | 只校验已有解析包 |
| `--no-audio` | 不抽音频（145 MB 的 mkv 抽 m4a 约 16 MB，省时间；App 也可直接导入原视频） |
| `--no-merge-cues` | 关闭碎字幕合并 |
| `--limit N` / `--force` / `--recursive` | 试跑句数 / 忽略已有产物 / 递归子目录 |
| `--base-url` / `--model` / `--api-key` | 同原脚本，默认智谱 `https://open.bigmodel.cn/api/paas/v4` + `glm-4-flash`，Key 从环境变量读 |

输出仍是 `<源文件同级>/<名称>_output/`：`<名称>.m4a`、`<名称>.srt`、`<名称>_ai_package.json`，外加 `<名称>_subs_raw.json`（字幕原文留档，便于核对）。日志在 `scripts\offline_ai_package_from_subs.log`。
