# TempoPulse · BPM 测速台

在项目目录运行 `./start.sh --open`，或运行 `./start.sh` 后访问 <http://127.0.0.1:8765/>。用 `./start.sh --port 9000` 更换端口。服务只监听 `127.0.0.1`，按 Ctrl+C 退出。

启动脚本会激活已有的 `.venv`。需要 Python 3.12、NumPy 和 PATH 中的 ffmpeg。ffprobe 可读取完整时长，缺少时使用已解码时长。网页解析需要 yt-dlp。

可选安装 Beat This!（`beat-this`）和 PyTorch。首次分析时按 MPS、CUDA、CPU 的顺序选择设备，加载 `final0` 权重，未缓存时可能需要联网下载。默认自动模式下，依赖缺失、模型加载或推理失败、有效拍间隔不足 4 个时使用 DSP。模型加载失败后，修复依赖或权重并重启服务即可重试。

## 测速与核对

- **输入网址**。粘贴公开的 HTTP/HTTPS 音视频直链（MP3、WAV、FLAC、M4A、OGG、MP4、WebM 等），或 B 站、YouTube、SoundCloud 等网页，点击「检测 BPM」。网页能否解析取决于 yt-dlp 的站点支持、登录要求和地区限制。只下载有权使用的内容。
- **本地音频**。选择或拖入文件即可在本机分析。单个文件上限为 50 MiB。默认分析全曲，超过 30 分钟时只分析前 1800 秒。波形仍为 240 点，覆盖实际分析的时间段。浏览器支持的播放格式可能少于 ffmpeg 可分析的格式。
- **调性与 Camelot**。两种引擎都用 NumPy 计算十二音级色度，并与 Temperley 大调、小调模板比较。结果包含 `musical_key`、`camelot` 和独立的 `key_confidence`（0 到 1），例如 `F# Major · 2B`。纯打击乐、转调或和声很弱的片段可能不准，无法判断时调性和编号为空。
- **核对节拍**。播放后打开「节拍器核对」，点击或拖动波形跳转。Beat This! 在原始 BPM 下按检测到的时间逐拍画线和发声，小节首拍的线更高、更亮，提示音更高。最后一个检测到的节拍之后不再补拍。DSP 或切换到其他速度时使用等间距网格。切换候选速度、半速或倍速不会改变歌曲播放速度，可用 ±20 ms 同步调整网格和点击声。
- **手动打拍**。切换到该页后随音乐点击拍板或按空格键。「重置」清除计数和速度。

## 练习台

有可试听音频时，波形下方会显示练习台。旧曲目若曾只分析前 240 秒，请先重测以更新整曲节拍和导出标记。

- **视频跟练**。在结果页点「开启视频跟练」才会请求网页视频，默认选 480P，可切换 720P。优先选择 H.264 和 AAC 并合并为 MP4，实际清晰度和可播放性取决于站点提供的格式。已上传的视频和已缓存的视频直链直接使用原画质。视频加载完成后接管声音、画面和播放进度，关闭后音频从同一位置继续。下载失败时仍可使用音频。
- **画面与沉浸**。按 `M` 镜像，选择 1×、1.5×、2× 或 3×。放大后拖动画面，双击或点「复原」恢复原大小和位置。原大小下单击画面可播放或暂停。按 `F` 进入或退出沉浸模式，按 `Esc` 也可退出。
- **精细定位**。空格键播放或暂停，在手动打拍页仍用于打拍。`←` 和 `→` 暂停并定位到相邻节拍，没有实测节拍时按当前 BPM 移动一拍。按住 `Shift` 再按方向键，每次移动 1/30 秒。这个步长固定，实际显示帧取决于源视频的帧率和浏览器解码。
- **段落书签**。输入段落名和可选动作提示，点「保存当前区间」。未设好 A–B 时会吸附到播放位置附近的小节首拍并取四小节，到曲尾截断。点书签可按原始秒数恢复循环，点 × 删除书签。书签与曲目一起存入 SQLite，同一网址重测会自动载入，删除曲目也会删除关联书签。刷新后可在「最近检测」查看，网址曲目可点书签重新加载音频。本地文件重新上传会生成独立记录。

- **保调变速**。从 0.5×、0.75×、0.9×、1.0×、1.1×、1.25× 中选择播放速度。浏览器会尽量保持原调，节拍器和指示灯跟随播放速度。比如检测结果为 120 BPM，选 0.75× 时练习速度为 90 BPM，检测读数和曲库记录保持不变。点 1.0× 或换歌可恢复原速。
- **分段循环**。在波形上定位到起点和终点，依次点「设 A 点」「设 B 点」即可循环。只设 B 点时会往前取四小节，开头不足四小节时从零开始。默认吸附到最近的小节首拍，缺少足够的神经网络首拍或改用其他 BPM 时，按每四拍一小节计算。拖动波形上的 A、B 竖线可调整范围，关闭「小节吸附」可精细定位。
- **换段与快捷键**。「上一段」「下一段」按所选小节数或时长移动循环。点「循环」可暂时停用并保留范围，点「清除」移除标记。在检测结果页，按 `A`、`B` 设点，`L` 切换循环，`[`、`]` 切换前后段。编辑文本时快捷键不生效。
- **跟拍与预备**。开启「4拍预备」再点播放，听完四声提示后从当前进度开始，循环开启时从 A 点开始。预备期间点暂停可取消。关闭「节拍器核对」后仍能看灯跟拍，第一拍亮朱红色，其余三拍亮墨色。

## 合集导入

打开「合集导入」，粘贴公开的 B 站收藏夹、合集、多 P 视频或 YouTube 播放列表链接，点击「解析列表」。网页通过 yt-dlp 的 `--flat-playlist` 预览前 30 项，显示标题、规范化网址及入库状态。默认勾选新曲目，选择「全选」或手动勾选旧曲目可以重测。

点击「开始批量导入」后可继续使用测速台。服务按顺序下载、分析并入库，每首处理完就清理临时音频，单项失败会继续处理下一首。页面显示进度和失败原因，完成后自动刷新曲库与最近记录。任务进度只保留在服务进程中，重启服务会中断任务，已保存的曲目仍在曲库中。

## 我的曲库

每次成功检测都会写入本机的 `data/library.db`（SQLite，已忽略 Git 跟踪）。同一规范化网址重测会更新原记录，B 站不同分 P 分开保存。本地文件每次上传生成独立记录。测速台底部显示最近更新的 5 首，刷新后仍可查看。

- **核对和修改**。在结果页修改艺人、增删标签或切换候选速度与倍率时自动保存。曲库中可按艺人、速度区间、标签筛选，搜索标题、艺人和标签，按时间或 BPM 排序。点击「编辑」修改单曲，勾选多首后可批量改艺人、加标签或删除。多个标签用逗号分隔。
- **本地规则**。系统按标题、网页艺人信息、平台和 BPM 自动分类。在「艺人别名规则」添加如 `イコラブ → =LOVE` 的映射，再点「重应用到曲库」即可归并已有曲目。重测保留手动设置的 BPM、艺人和标签。重应用也会归并命中别名的手动艺人。修改 BPM 只在标签仍由系统管理时刷新速度标签。默认使用 `library.py` 的 `LocalRuleEnricher`，可通过 `LibraryStore(enricher=...)` 接入其他 `TagEnricher`。当前没有调用 AI 服务。
- **预览和试听**。悬停在 B 站 BV、YouTube 或 MP4/WebM 直链上，或点击「预览」，可静音预览。按 Esc、点击外部或关闭按钮停止。预览会连接第三方播放器或媒体站点，播放受网络、浏览器自动播放策略和站点嵌入权限影响。网址曲目可点「试听/重测」重新获取音频。
- **存储与导出**。曲库仅存元数据，不存音视频文件。分析与试听沿用项目目录中的临时文件，音频和按需下载的视频各自最多缓存 2 项，淘汰、正常退出或下次启动时清理。网页视频上限为 150 MiB，上传和音频下载上限仍为 50 MiB。缓存失效后，本地文件需重新上传。CSV（UTF-8 BOM）和 JSON 导出包含全部曲目。数据库和 JSON 包含原始网址，分享前请检查网址参数中是否有敏感信息。

首次打开旧库时会自动补齐调性和节拍字段，保留已有记录。搜索框支持调性和 Camelot 编号，例如 `A Minor` 或 `8A`。曲库列表及 CSV、JSON 导出包含调性、编号、调性置信度和拍数，完整节拍时间保存在 SQLite 中。旧记录重测后才有调性数据。

## 导出剪辑标记

在测速台结果或曲库单曲旁选择 CSV（Premiere、剪映，UTF-8 BOM）或 EDL（DaVinci Resolve，CMX 3600）。网页默认导出全部节拍，使用 30 fps 非丢帧时间码，时间从素材起点算起。CSV 描述保留毫秒，EDL 中小节首拍为红色、普通拍为蓝色，每个标记持续一帧。其他帧率或仅导出首拍可用下方 CLI 或 API。

有至少 4 个实测节拍时优先导出实测时间，仅覆盖已分析的片段。与首拍相差不超过 60 ms 的节拍标为小节起点，没有首拍数据时每 4 拍标一次。旧记录和 DSP 结果使用已保存的 BPM 与首拍偏移，按整曲时长生成等间距网格。试听时的 ±20 ms 微调不写入导出文件。

## Agent CLI

`./tempopulse` 直接调用本地模块，无需启动服务。默认向 stdout 输出单个紧凑的 UTF-8 JSON，`--pretty` 可缩进显示。用 `--db 路径` 切换曲库（默认 `data/library.db`）。两个全局选项可放在子命令前或后。

```bash
./tempopulse schema --pretty
./tempopulse health
./tempopulse analyze "song.wav" --backend dsp --max-seconds 60 --no-save
./tempopulse analyze "https://example.org/song.mp3" --title "艺人 - 歌名"
./tempopulse enrich --title "【=LOVE 8周年】夏祭り恋慕う" --url "https://www.bilibili.com/video/BV1Y3QMBBE5x/" --bpm 160
./tempopulse batch-analyze song.wav --file targets.txt --backend dsp
./tempopulse import-playlist "https://www.youtube.com/playlist?list=PLAYLIST_ID" --dry-run
./tempopulse import-playlist "https://www.youtube.com/playlist?list=PLAYLIST_ID" --limit 30 --backend dsp --format json
./tempopulse markers 1 --format csv --fps 25 --output beats.csv
./tempopulse markers 1 --format edl --fps 29.97 --downbeats-only --output bars.edl
printf '%s\n' a.wav b.wav | ./tempopulse batch-analyze --stdin --format json --no-save
./tempopulse library list -q Live --bpm-min 130 --sort bpm_desc --limit 10 --format table
./tempopulse library get 1
./tempopulse bookmark add 1 --label 副歌 --start 41 --end 46 --start-bar 16 --end-bar 19 --note 右手先起拍
./tempopulse bookmark list 1
./tempopulse bookmark delete 3
./tempopulse library update 1 --bpm 165 --add-tag Live --remove-tag MV
./tempopulse library export --format csv --output tracks.csv
./tempopulse alias set イコラブ '=LOVE'
./tempopulse alias list
./tempopulse alias reapply
```

- `schema` 列出参数、默认值、输出结构和可用依赖。分析默认使用 `auto` 并保存。省略 `--max-seconds` 时分析整曲（默认保护上限 1800 秒），传入正数可指定分析时长。结果含 `beat_count` 和 `downbeat_count`，按需加 `--include-waveform` 或 `--include-beats`。离线分类 `enrich` 和分析的 `--no-save` 仅读取已有别名，不建库、不写库。
- 批处理依次读取位置参数、文件和标准输入，跳过空行和以 `#` 开头的行。默认逐条刷新 NDJSON，单项失败仍继续。`--format json` 返回汇总和全部结果。全部成功退出 0，任一项失败退出 1。
- `import-playlist` 默认解析 20 项，`--limit` 限定在 1 至 50。用 `--dry-run` 只预览，默认输出 JSON，不下载音频、不写曲库。正式导入默认逐条输出 NDJSON，支持 `--format json`、`--backend` 与 `--max-seconds`。默认 `--skip-existing`，加 `--no-skip-existing` 重测。
- `markers <id>` 默认输出 CSV，可加 `--format edl`。省略 `--output` 时直接向 stdout 写出标记文本，指定文件时输出含路径和字节数的 JSON。
- 曲库和别名列表支持 `--format table`。曲库列表的 `total` 为限制条数前的匹配数，`facets` 统计全库。`--tags A,B` 替换全部标签，不能和增删标签选项混用。导出省略 `--output` 时直接输出 JSON 数组或 CSV。
- 错误 JSON 含 `ok: false`、`error`、`error_type`、`exit_code`，简短提示另写入 stderr，请分开读取两个流。退出码 2 表示参数或输入有误，3 表示网址获取失败，4 表示音频分析失败，5 表示未找到记录，1 表示内部错误或批次有失败项。

## 本地 API

| 请求 | 功能 |
| --- | --- |
| `GET /api/health` | 返回 `ok`、`ffmpeg`、`yt_dlp` 和 `beat_this`。后者仅检查能否找到两个 Python 包，实际使用的引擎以分析结果为准。 |
| `POST /api/analyze-url` | 发送 JSON `{"url":"https://example.org/song.mp3"}`。拒绝内网和回环地址。 |
| `POST /api/analyze-upload` | 发送原始音频，可用 `X-Filename` 传 URL 编码的文件名，或使用表单字段 `file`。 |
| `GET /api/audio/<token>` | 读取缓存音频，支持单段字节 Range 请求。 |
| `POST /api/fetch-video` | 发送 `{"url":"https://example.org/video","quality":"480"}`。`quality` 可省略或传字符串 `480`、`720`，返回 `video_url`、`quality`、`title` 和 `size_bytes`。 |
| `GET /api/video/<token>` | 读取视频，支持单段字节 Range，部分响应为 HTTP 206。 |
| `GET /api/library/<id>/bookmarks` | 返回按起点和 ID 升序排列的 `bookmarks`。 |
| `POST /api/library/<id>/bookmarks` | 提交 `{"label":"副歌","start_time":41,"end_time":46,"note":"右手先起拍"}`，时间单位为秒。`note`、`start_bar`、`end_bar` 可选。HTTP 201 返回 `bookmark` 和 `bookmarks`。 |
| `PATCH /api/bookmarks/<bookmark_id>` | 提交要修改的字段，返回 `bookmark`。 |
| `DELETE /api/bookmarks/<bookmark_id>` | 删除成功返回 `{"deleted":1}`，不存在时返回 HTTP 404。 |
| `POST /api/playlist/resolve` | 发送 `{"url":"https://www.youtube.com/playlist?list=PLAYLIST_ID","limit":30}`。返回合集名称和带 `canonical_url`、`already_in_library`、`record_id`、`bpm` 的预览列表。 |
| `POST /api/playlist/import` | 发送 `{"items":[{"url":"https://example.org/song.mp3","title":"Song"}],"skip_existing":true}`，每批 1 至 50 首。HTTP 202 返回 `job_id`、`status` 和 `total`。 |
| `GET /api/jobs/<job_id>` | 轮询 `status`，从 `running` 到 `done`，含当前曲名、已处理数、成功、跳过、失败数和逐项结果。最多保留 8 个任务。 |
| `GET /api/library/<id>/markers?format=edl&fps=25&downbeats_only=1` | 下载单曲标记。默认值为 `format=csv`、`fps=30`、`downbeats_only=0`。 |
| `GET /api/library` | 返回 `items`、全库 `facets` 和 `aliases`。可用 `artist`、`tag`、`q`、`bpm_min`、`bpm_max`（含边界）和 `sort`（`updated_desc`、`bpm_asc`、`bpm_desc`、`title_asc`）。 |
| `GET /api/library/export?format=csv` | 下载完整曲库，格式为 `csv` 或 `json`。 |
| `PATCH /api/library/<id>` | 提交 `title`、`artist`、`tags` 数组或正数 `bpm`，返回 `item` 和 `facets`。 |
| `DELETE /api/library/<id>` | 删除一条记录，返回 `deleted` 和 `facets`。 |
| `POST /api/library/batch` | 提交 `ids` 数组和 `action`（`update` 或 `delete`）。更新可带 `artist`、`add_tags` 和 `remove_tags`。 |
| `GET /api/aliases`、`POST /api/aliases` | 查询别名或提交 `alias`、`canonical_artist` 设置映射。 |
| `DELETE /api/aliases/<alias>` | 删除 URL 编码的别名。 |
| `POST /api/aliases/reapply` | 重新应用规则，返回实际更新的曲目数 `updated`。 |

分析成功返回 BPM、置信度、候选速度、时长、首拍偏移、240 点波形、标题、来源、`audio_url`、`record_id`、`canonical_url`、`artist`、`tags`、`bookmarks` 和 `has_video`。分析响应的 `bpm` 是本次检测值，曲库同时保留 `detected_bpm` 和可编辑的 `bpm`。错误返回相应 HTTP 状态码和 `{"error":"中文提示"}`。

分析结果还包含 `engine`（`beat_this` 或 `dsp`）、`beats`（节拍时间）和 `downbeats`（小节首拍时间）。时间戳以音频起点为零，单位为秒。DSP 的两个时间数组均为空。Python 调用 `analyze_audio_file(path, backend="auto")` 时可改用 `"dsp"` 跳过模型，或用 `"beat_this"` 在模型不可用或推理异常时抛出 `AudioAnalysisError`。检测到的有效拍间隔不足时仍会回退到 DSP。

## 离线测试

```bash
.venv/bin/python -m pytest -q tests/test_bpm_detector.py
node --check static/app.js
bash -n start.sh
```

测试使用合成音频、模拟的神经网络输出、临时本地 HTTP 服务和模拟的 yt-dlp 输出，无需加载 PyTorch 或下载模型。若运行环境禁止监听回环端口，HTTP 测试使用进程内套接字对传输相同请求，不验证 TCP 监听。
