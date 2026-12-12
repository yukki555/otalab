# TempoPulse · BPM 测速台

在项目目录运行 `./start.sh --open`，或运行 `./start.sh` 后访问 <http://127.0.0.1:8765/>。用 `./start.sh --port 9000` 更换端口。服务只监听 `127.0.0.1`，按 Ctrl+C 退出。

启动脚本会激活已有的 `.venv`。需要 Python 3.12、NumPy 和 PATH 中的 ffmpeg。ffprobe 可读取完整时长，缺少时使用已解码时长。网页解析需要 yt-dlp。

可选安装 Beat This!（`beat-this`）和 PyTorch。首次分析时按 MPS、CUDA、CPU 的顺序选择设备，加载 `final0` 权重，未缓存时可能需要联网下载。默认自动模式下，依赖缺失、模型加载或推理失败、有效拍间隔不足 4 个时使用 DSP。模型加载失败后，修复依赖或权重并重启服务即可重试。

## 测速与核对

- **输入网址**。粘贴公开的 HTTP/HTTPS 音视频直链（MP3、WAV、FLAC、M4A、OGG、MP4、WebM 等），或 B 站、YouTube、SoundCloud 等网页，点击「检测 BPM」。网页能否解析取决于 yt-dlp 的站点支持、登录要求和地区限制。只下载有权使用的内容。
- **本地音频**。选择或拖入文件即可在本机分析。单个文件上限为 50 MiB。计算节拍和波形时最多读取前 240 秒，较长音频仍可完整试听。浏览器支持的播放格式可能少于 ffmpeg 可分析的格式。
- **核对节拍**。播放后打开「节拍器核对」，点击或拖动波形跳转。Beat This! 在原始 BPM 下按检测到的时间逐拍画线和发声，小节首拍的线更高、更亮，提示音更高。最后一个检测到的节拍之后不再补拍。DSP 或切换到其他速度时使用等间距网格。切换候选速度、半速或倍速不会改变歌曲播放速度，可用 ±20 ms 同步调整网格和点击声。
- **手动打拍**。切换到该页后随音乐点击拍板或按空格键。「重置」清除计数和速度。

页面保留本次会话最近 5 首。服务在项目目录临时缓存最多 8 首，淘汰或正常退出时清理。网址获取会访问目标网站，本地上传的音频留在本机。

## 本地 API

| 请求 | 功能 |
| --- | --- |
| `GET /api/health` | 返回 `ok`、`ffmpeg`、`yt_dlp` 和 `beat_this`。后者仅检查能否找到两个 Python 包，实际使用的引擎以分析结果为准。 |
| `POST /api/analyze-url` | 发送 JSON `{"url":"https://example.org/song.mp3"}`。拒绝内网和回环地址。 |
| `POST /api/analyze-upload` | 发送原始音频，可用 `X-Filename` 传 URL 编码的文件名，或使用表单字段 `file`。 |
| `GET /api/audio/<token>` | 读取缓存音频，支持单段字节 Range 请求。 |

分析成功返回 BPM、置信度、候选速度、时长、首拍偏移、240 点波形、标题、来源和 `audio_url`。错误返回相应 HTTP 状态码和 `{"error":"中文提示"}`。

分析结果还包含 `engine`（`beat_this` 或 `dsp`）、`beats`（节拍时间）和 `downbeats`（小节首拍时间）。时间戳以音频起点为零，单位为秒。DSP 的两个时间数组均为空。Python 调用 `analyze_audio_file(path, backend="auto")` 时可改用 `"dsp"` 跳过模型，或用 `"beat_this"` 在模型不可用或推理异常时抛出 `AudioAnalysisError`。检测到的有效拍间隔不足时仍会回退到 DSP。

## 离线测试

```bash
.venv/bin/python -m pytest -q tests/test_bpm_detector.py
node --check static/app.js
bash -n start.sh
```

测试使用合成音频、模拟的神经网络输出、临时本地 HTTP 服务和模拟的 yt-dlp 输出，无需加载 PyTorch 或下载模型。若运行环境禁止监听回环端口，HTTP 测试使用进程内套接字对传输相同请求，不验证 TCP 监听。
