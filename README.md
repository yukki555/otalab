# TempoPulse · BPM 测速台

在项目目录运行 `./start.sh --open`，或运行 `./start.sh` 后访问 <http://127.0.0.1:8765/>。用 `./start.sh --port 9000` 更换端口。服务只监听 `127.0.0.1`，按 Ctrl+C 退出。

启动脚本会激活已有的 `.venv`。需要 Python 3.12、NumPy 和 PATH 中的 ffmpeg。ffprobe 可读取完整时长，缺少时使用已解码时长。网页解析需要 yt-dlp。

可选安装 Beat This!（`beat-this`）和 PyTorch。首次分析时按 MPS、CUDA、CPU 的顺序选择设备，加载 `final0` 权重，未缓存时可能需要联网下载。默认自动模式下，依赖缺失、模型加载或推理失败、有效拍间隔不足 4 个时使用 DSP。模型加载失败后，修复依赖或权重并重启服务即可重试。

## 测速与核对

- **输入网址**。粘贴公开的 HTTP/HTTPS 音视频直链（MP3、WAV、FLAC、M4A、OGG、MP4、WebM 等），或 B 站、YouTube、SoundCloud 等网页，点击「检测 BPM」。网页能否解析取决于 yt-dlp 的站点支持、登录要求和地区限制。只下载有权使用的内容。
- **本地音频**。选择或拖入文件即可在本机分析。单个文件上限为 50 MiB。计算节拍和波形时最多读取前 240 秒，较长音频仍可完整试听。浏览器支持的播放格式可能少于 ffmpeg 可分析的格式。
- **核对节拍**。播放后打开「节拍器核对」，点击或拖动波形跳转。Beat This! 在原始 BPM 下按检测到的时间逐拍画线和发声，小节首拍的线更高、更亮，提示音更高。最后一个检测到的节拍之后不再补拍。DSP 或切换到其他速度时使用等间距网格。切换候选速度、半速或倍速不会改变歌曲播放速度，可用 ±20 ms 同步调整网格和点击声。
- **手动打拍**。切换到该页后随音乐点击拍板或按空格键。「重置」清除计数和速度。

## 我的曲库

每次成功检测都会写入本机的 `data/library.db`（SQLite，已忽略 Git 跟踪）。同一规范化网址重测会更新原记录，B 站不同分 P 分开保存。本地文件每次上传生成独立记录。测速台底部显示最近更新的 5 首，刷新后仍可查看。

- **核对和修改**。在结果页修改艺人、增删标签或切换候选速度与倍率时自动保存。曲库中可按艺人、速度区间、标签筛选，搜索标题、艺人和标签，按时间或 BPM 排序。点击「编辑」修改单曲，勾选多首后可批量改艺人、加标签或删除。多个标签用逗号分隔。
- **本地规则**。系统按标题、网页艺人信息、平台和 BPM 自动分类。在「艺人别名规则」添加如 `イコラブ → =LOVE` 的映射，再点「重应用到曲库」即可归并已有曲目。重测保留手动设置的 BPM、艺人和标签。重应用也会归并命中别名的手动艺人。修改 BPM 只在标签仍由系统管理时刷新速度标签。默认使用 `library.py` 的 `LocalRuleEnricher`，可通过 `LibraryStore(enricher=...)` 接入其他 `TagEnricher`。当前没有调用 AI 服务。
- **预览和试听**。悬停在 B 站 BV、YouTube 或 MP4/WebM 直链上，或点击「预览」，可静音预览。按 Esc、点击外部或关闭按钮停止。预览会连接第三方播放器或媒体站点，播放受网络、浏览器自动播放策略和站点嵌入权限影响。网址曲目可点「试听/重测」重新获取音频。
- **存储与导出**。曲库仅存元数据，不存音视频文件。分析与试听沿用项目目录中的临时文件，服务最多缓存 2 首，淘汰或正常退出时清理。缓存失效后，本地文件需重新上传。CSV（UTF-8 BOM）和 JSON 导出包含全部曲目。数据库和 JSON 包含原始网址，分享前请检查网址参数中是否有敏感信息。

## Agent CLI

`./tempopulse` 直接调用本地模块，无需启动服务。默认向 stdout 输出单个紧凑的 UTF-8 JSON，`--pretty` 可缩进显示。用 `--db 路径` 切换曲库（默认 `data/library.db`）。两个全局选项可放在子命令前或后。

```bash
./tempopulse schema --pretty
./tempopulse health
./tempopulse analyze "song.wav" --backend dsp --max-seconds 60 --no-save
./tempopulse analyze "https://example.org/song.mp3" --title "艺人 - 歌名"
./tempopulse enrich --title "【=LOVE 8周年】夏祭り恋慕う" --url "https://www.bilibili.com/video/BV1Y3QMBBE5x/" --bpm 160
./tempopulse batch-analyze song.wav --file targets.txt --backend dsp
printf '%s\n' a.wav b.wav | ./tempopulse batch-analyze --stdin --format json --no-save
./tempopulse library list -q Live --bpm-min 130 --sort bpm_desc --limit 10 --format table
./tempopulse library get 1
./tempopulse library update 1 --bpm 165 --add-tag Live --remove-tag MV
./tempopulse library export --format csv --output tracks.csv
./tempopulse alias set イコラブ '=LOVE'
./tempopulse alias list
./tempopulse alias reapply
```

- `schema` 列出参数、默认值、输出结构和可用依赖。分析默认使用 `auto` 并保存。结果含 `beat_count` 和 `downbeat_count`，按需加 `--include-waveform` 或 `--include-beats`。离线分类 `enrich` 和分析的 `--no-save` 仅读取已有别名，不建库、不写库。
- 批处理依次读取位置参数、文件和标准输入，跳过空行和以 `#` 开头的行。默认逐条刷新 NDJSON，单项失败仍继续。`--format json` 返回汇总和全部结果。全部成功退出 0，任一项失败退出 1。
- 曲库和别名列表支持 `--format table`。曲库列表的 `total` 为限制条数前的匹配数，`facets` 统计全库。`--tags A,B` 替换全部标签，不能和增删标签选项混用。导出省略 `--output` 时直接输出 JSON 数组或 CSV。
- 错误 JSON 含 `ok: false`、`error`、`error_type`、`exit_code`，简短提示另写入 stderr，请分开读取两个流。退出码 2 表示参数或输入有误，3 表示网址获取失败，4 表示音频分析失败，5 表示未找到记录，1 表示内部错误或批次有失败项。

## 本地 API

| 请求 | 功能 |
| --- | --- |
| `GET /api/health` | 返回 `ok`、`ffmpeg`、`yt_dlp` 和 `beat_this`。后者仅检查能否找到两个 Python 包，实际使用的引擎以分析结果为准。 |
| `POST /api/analyze-url` | 发送 JSON `{"url":"https://example.org/song.mp3"}`。拒绝内网和回环地址。 |
| `POST /api/analyze-upload` | 发送原始音频，可用 `X-Filename` 传 URL 编码的文件名，或使用表单字段 `file`。 |
| `GET /api/audio/<token>` | 读取缓存音频，支持单段字节 Range 请求。 |
| `GET /api/library` | 返回 `items`、全库 `facets` 和 `aliases`。可用 `artist`、`tag`、`q`、`bpm_min`、`bpm_max`（含边界）和 `sort`（`updated_desc`、`bpm_asc`、`bpm_desc`、`title_asc`）。 |
| `GET /api/library/export?format=csv` | 下载完整曲库，格式为 `csv` 或 `json`。 |
| `PATCH /api/library/<id>` | 提交 `title`、`artist`、`tags` 数组或正数 `bpm`，返回 `item` 和 `facets`。 |
| `DELETE /api/library/<id>` | 删除一条记录，返回 `deleted` 和 `facets`。 |
| `POST /api/library/batch` | 提交 `ids` 数组和 `action`（`update` 或 `delete`）。更新可带 `artist`、`add_tags` 和 `remove_tags`。 |
| `GET /api/aliases`、`POST /api/aliases` | 查询别名或提交 `alias`、`canonical_artist` 设置映射。 |
| `DELETE /api/aliases/<alias>` | 删除 URL 编码的别名。 |
| `POST /api/aliases/reapply` | 重新应用规则，返回实际更新的曲目数 `updated`。 |

分析成功返回 BPM、置信度、候选速度、时长、首拍偏移、240 点波形、标题、来源、`audio_url`、`record_id`、`canonical_url`、`artist` 和 `tags`。分析响应的 `bpm` 是本次检测值，曲库同时保留 `detected_bpm` 和可编辑的 `bpm`。错误返回相应 HTTP 状态码和 `{"error":"中文提示"}`。

分析结果还包含 `engine`（`beat_this` 或 `dsp`）、`beats`（节拍时间）和 `downbeats`（小节首拍时间）。时间戳以音频起点为零，单位为秒。DSP 的两个时间数组均为空。Python 调用 `analyze_audio_file(path, backend="auto")` 时可改用 `"dsp"` 跳过模型，或用 `"beat_this"` 在模型不可用或推理异常时抛出 `AudioAnalysisError`。检测到的有效拍间隔不足时仍会回退到 DSP。

## 离线测试

```bash
.venv/bin/python -m pytest -q tests/test_bpm_detector.py
node --check static/app.js
bash -n start.sh
```

测试使用合成音频、模拟的神经网络输出、临时本地 HTTP 服务和模拟的 yt-dlp 输出，无需加载 PyTorch 或下载模型。若运行环境禁止监听回环端口，HTTP 测试使用进程内套接字对传输相同请求，不验证 TCP 监听。
