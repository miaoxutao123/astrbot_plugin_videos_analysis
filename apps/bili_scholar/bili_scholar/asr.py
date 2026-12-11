"""
没有字幕时的语音转写：取最低码率音频 → ffmpeg 转 16k 单声道 mp3（限制时长）→ OpenAI 兼容 /audio/transcriptions。
硅基流动的 FunAudioLLM/SenseVoiceSmall 免费：ASR_BASE_URL=https://api.siliconflow.cn/v1 ASR_API_KEY=sk-...
接口不给分段时间轴时，按 30 秒切段并发转写，得到粗时间轴（引用时间戳仍然可用）。
"""

import asyncio
import os
import shutil
import tempfile

import httpx

CHUNK = 30


async def _ffmpeg(*args: str) -> bool:
    # 只允许读写本地文件，防止构造的媒体文件让 ffmpeg 去访问网络或其他协议
    proc = await asyncio.create_subprocess_exec("ffmpeg", "-y", "-loglevel", "error", "-protocol_whitelist", "file", *args,
                                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    await proc.communicate()
    return proc.returncode == 0


class OnlineASR:
    def __init__(self, base_url: str, api_key: str, model: str = "FunAudioLLM/SenseVoiceSmall", max_minutes: float = 20):
        self.base_url, self.api_key, self.model = base_url.rstrip("/"), api_key, model
        self.max_seconds = int(max_minutes * 60)
        self._http = httpx.AsyncClient(timeout=180)

    @classmethod
    def from_env(cls) -> "OnlineASR | None":
        base, key = os.environ.get("ASR_BASE_URL", ""), os.environ.get("ASR_API_KEY", "")
        if not (base and key) or not shutil.which("ffmpeg"):
            return None
        return cls(base, key, os.environ.get("ASR_MODEL", "FunAudioLLM/SenseVoiceSmall"))

    async def _post(self, path: str, verbose: bool) -> dict:
        data = {"model": self.model}
        if verbose:
            data.update({"response_format": "verbose_json", "timestamp_granularities[]": "segment"})
        with open(path, "rb") as f:
            r = await self._http.post(f"{self.base_url}/audio/transcriptions", data=data,
                                      files={"file": (os.path.basename(path), f.read(), "audio/mpeg")},
                                      headers={"Authorization": f"Bearer {self.api_key}"})
        r.raise_for_status()
        return r.json()

    async def transcribe_url(self, bili, audio_url: str, referer: str) -> list[dict]:
        tmp = tempfile.mkdtemp(prefix="bs-asr-")
        try:
            raw = await bili.download(audio_url, os.path.join(tmp, "a.m4s"), referer=referer)
            mp3 = os.path.join(tmp, "a.mp3")
            if not await _ffmpeg("-i", raw, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", "-t", str(self.max_seconds), mp3):
                raise RuntimeError("音频转换失败")
            data = await self._post(mp3, verbose=True)
            segs = [{"start": float(s.get("start", 0)), "end": float(s.get("end", 0)), "text": (s.get("text") or "").strip()}
                    for s in data.get("segments") or [] if (s.get("text") or "").strip()]
            if segs:
                return segs
            if not await _ffmpeg("-i", mp3, "-f", "segment", "-segment_time", str(CHUNK), "-c", "copy",
                                 os.path.join(tmp, "c_%03d.mp3")):
                text = (data.get("text") or "").strip()
                return [{"start": 0.0, "end": 0.0, "text": text}] if text else []
            chunks = sorted(f for f in os.listdir(tmp) if f.startswith("c_"))
            sem = asyncio.Semaphore(4)

            async def one(i, name):
                async with sem:
                    try:
                        t = ((await self._post(os.path.join(tmp, name), verbose=False)).get("text") or "").strip()
                    except Exception:
                        t = ""
                return {"start": float(i * CHUNK), "end": float((i + 1) * CHUNK), "text": t}

            return [s for s in await asyncio.gather(*(one(i, n) for i, n in enumerate(chunks))) if s["text"]]
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
