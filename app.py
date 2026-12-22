# -*- coding: utf-8 -*-
"""批课实时转写 · 本机离线版

麦克风 → WinMM 采集 → Silero VAD 检测停顿并切段 → SenseVoice int8 识别 → 本机页面。
音频和文字都只在这台电脑上，不调用任何外部服务。
"""
from __future__ import annotations

import ctypes
import io
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import numpy as np

IS_WINDOWS = os.name == "nt"
IS_CLOUD = os.environ.get("CLASS_ASR_CLOUD") == "1" or bool(os.environ.get("RENDER"))

if IS_WINDOWS:
    from ctypes import wintypes
else:
    # 云端 Linux 没有 WinMM 麦克风接口；导入文字、PPT、规则初评和 DeepSeek 仍可用。
    import types
    wintypes = types.SimpleNamespace(WORD=ctypes.c_ushort, DWORD=ctypes.c_uint, UINT=ctypes.c_uint, BOOL=ctypes.c_int, WCHAR=ctypes.c_wchar, LPCWSTR=ctypes.c_wchar_p)

APP_DIR = Path(__file__).resolve().parent
UI_PATH = APP_DIR / "ui.html"
RECORD_DIR = Path(os.environ.get("CLASS_ASR_RECORD_DIR", str(APP_DIR / "记录") if IS_WINDOWS else "/tmp/classroom_asr_records"))
RECORD_DIR.mkdir(exist_ok=True)

HOST = "0.0.0.0" if IS_CLOUD else "127.0.0.1"
PORT = int(os.environ.get("PORT") or os.environ.get("CLASS_ASR_PORT", "8765"))
SAMPLE_RATE = 16000

# ---------- 模型路径：复用本机已有的离线模型 ----------
def _find_models():
    candidates = [
        APP_DIR / "models",
        Path(r"D:\本地转写\models"),
        Path(r"C:\Users\17356\.dsh\tools\sensevoice\models"),
    ]
    for folder in candidates:
        if all((folder / name).is_file() for name in ("model.int8.onnx", "tokens.txt", "silero_vad.onnx")):
            return folder
    raise FileNotFoundError("找不到 SenseVoice 本地模型，请确认 D:\\本地转写\\models 仍在原处。")


# ========================================================================
# WinMM 麦克风采集（16 kHz / 单声道 / 16 bit PCM）
# ========================================================================
if IS_WINDOWS:
    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:
    class _NullWinAPI:
        def __getattr__(self, name):
            return self
        def __call__(self, *args, **kwargs):
            raise RuntimeError("云端版不能调用服务器麦克风，请导入文字或文件")
    winmm = kernel32 = _NullWinAPI()
HWAVEIN = ctypes.c_void_p
DWORD_PTR = ctypes.c_size_t


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.UINT),
        ("dwBytesRecorded", wintypes.UINT), ("dwUser", DWORD_PTR),
        ("dwFlags", wintypes.UINT), ("dwLoops", wintypes.UINT),
        ("lpNext", ctypes.c_void_p), ("reserved", DWORD_PTR),
    ]


class WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD), ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT), ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD), ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
    ]


winmm.waveInGetNumDevs.restype = wintypes.UINT
winmm.waveInGetDevCapsW.argtypes = [wintypes.UINT, ctypes.POINTER(WAVEINCAPSW), wintypes.UINT]
winmm.waveInGetDevCapsW.restype = wintypes.UINT
winmm.waveInOpen.argtypes = [ctypes.POINTER(HWAVEIN), wintypes.UINT, ctypes.POINTER(WAVEFORMATEX), DWORD_PTR, DWORD_PTR, wintypes.DWORD]
winmm.waveInOpen.restype = wintypes.UINT
winmm.waveInPrepareHeader.argtypes = [HWAVEIN, ctypes.POINTER(WAVEHDR), wintypes.UINT]
winmm.waveInPrepareHeader.restype = wintypes.UINT
winmm.waveInUnprepareHeader.argtypes = [HWAVEIN, ctypes.POINTER(WAVEHDR), wintypes.UINT]
winmm.waveInUnprepareHeader.restype = wintypes.UINT
winmm.waveInAddBuffer.argtypes = [HWAVEIN, ctypes.POINTER(WAVEHDR), wintypes.UINT]
winmm.waveInAddBuffer.restype = wintypes.UINT
winmm.waveInStart.argtypes = [HWAVEIN]
winmm.waveInStart.restype = wintypes.UINT
winmm.waveInStop.argtypes = [HWAVEIN]
winmm.waveInStop.restype = wintypes.UINT
winmm.waveInReset.argtypes = [HWAVEIN]
winmm.waveInReset.restype = wintypes.UINT
winmm.waveInClose.argtypes = [HWAVEIN]
winmm.waveInClose.restype = wintypes.UINT
kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = ctypes.c_void_p
kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CloseHandle.restype = wintypes.BOOL

CALLBACK_EVENT = 0x00050000
WHDR_DONE = 1
WAVE_ERRORS = {
    1: "系统暂时无法打开麦克风（可能被其他录音软件占用）",
    2: "找不到这个麦克风设备",
    4: "麦克风正被其他程序占用，请关闭会议/录音软件后重试",
    5: "麦克风设备句柄无效",
    6: "系统没有可用的麦克风驱动",
    7: "内存不足",
    32: "麦克风不支持 16 kHz 单声道录音格式",
}


def list_input_devices():
    devices = []
    try:
        count = int(winmm.waveInGetNumDevs())
        for i in range(count):
            caps = WAVEINCAPSW()
            if winmm.waveInGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                devices.append({"id": i, "name": caps.szPname})
    except Exception:
        pass
    return devices


class MicrophoneCapture:
    """用 Windows 自带 waveIn 采集，100 ms 一块送入队列。"""

    def __init__(self, device_id: int, audio_queue: queue.Queue):
        self.device_id = int(device_id)
        self.q = audio_queue
        self._stop = threading.Event()
        self._thread = None
        self._handle = None
        self._event = None
        self._buffers = []
        self._headers = []
        self._buffer_count = 8
        self._buffer_size = int(SAMPLE_RATE * 2 * 0.1)  # 100 ms

    def start(self):
        fmt = WAVEFORMATEX(1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, 0)
        handle = HWAVEIN()
        event = kernel32.CreateEventW(None, False, False, None)
        if not event:
            raise RuntimeError("无法创建麦克风事件对象")
        rc = winmm.waveInOpen(ctypes.byref(handle), self.device_id, ctypes.byref(fmt), ctypes.cast(event, ctypes.c_void_p).value, 0, CALLBACK_EVENT)
        if rc != 0:
            kernel32.CloseHandle(event)
            raise RuntimeError(WAVE_ERRORS.get(int(rc), f"麦克风打开失败（错误码 {rc}）"))
        self._handle = handle
        self._event = event
        self._buffers = [ctypes.create_string_buffer(self._buffer_size) for _ in range(self._buffer_count)]
        self._headers = [WAVEHDR() for _ in range(self._buffer_count)]
        for i in range(self._buffer_count):
            hdr = self._headers[i]
            hdr.lpData = ctypes.cast(self._buffers[i], ctypes.c_void_p)
            hdr.dwBufferLength = self._buffer_size
            r1 = winmm.waveInPrepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
            r2 = winmm.waveInAddBuffer(handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
            if r1 or r2:
                self.stop()
                raise RuntimeError(f"麦克风缓冲区准备失败（{r1 or r2}）")
        rc = winmm.waveInStart(handle)
        if rc != 0:
            self.stop()
            raise RuntimeError(WAVE_ERRORS.get(int(rc), f"麦克风启动失败（错误码 {rc}）"))
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="wavein-capture", daemon=True)
        self._thread.start()

    def _run(self):
        try:
            while not self._stop.is_set():
                w = kernel32.WaitForSingleObject(self._event, 80)
                if w != 0:
                    continue
                for i in range(self._buffer_count):
                    hdr = self._headers[i]
                    if not (hdr.dwFlags & WHDR_DONE):
                        continue
                    n = int(hdr.dwBytesRecorded)
                    if n > 0:
                        self.q.put(ctypes.string_at(hdr.lpData, n))
                    winmm.waveInUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
                    hdr.dwFlags = 0
                    hdr.dwBytesRecorded = 0
                    winmm.waveInPrepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
                    winmm.waveInAddBuffer(self._handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
        except Exception:
            traceback.print_exc()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        handle = self._handle
        if handle:
            try:
                winmm.waveInStop(handle)
                winmm.waveInReset(handle)
            except Exception:
                pass
            time.sleep(0.06)
            for hdr in self._headers:
                try:
                    winmm.waveInUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
                except Exception:
                    pass
            try:
                winmm.waveInClose(handle)
            except Exception:
                pass
            self._handle = None
        if self._event:
            try:
                kernel32.CloseHandle(self._event)
            except Exception:
                pass
            self._event = None
        self._buffers = []
        self._headers = []


# ========================================================================
# 本地 SenseVoice 引擎
# ========================================================================
_LOAD_LOCK = threading.Lock()
_ENGINE = None
_MODEL_STATE = {"ready": False, "loading": not IS_CLOUD, "error": "", "load_s": None, "cloud": IS_CLOUD}
_PPT = {"name": "", "slides": [], "uploaded_at": ""}
AI_MODEL = os.environ.get("CLASS_ASR_AI_MODEL", "deepseek-flash")
AI_BASE_URL = os.environ.get("CLASS_ASR_AI_BASE", "https://api.deepseek.com").rstrip("/")


def call_deepseek(system_prompt: str, user_prompt: str, max_tokens: int = 8192, timeout: int = 300) -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise RuntimeError("尚未配置 DeepSeek 密钥，请通过「启动批课转写.cmd」启动工具")
    payload = json.dumps({
        "model": AI_MODEL,
        "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        "max_tokens": int(max_tokens), "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(AI_BASE_URL + "/chat/completions", data=payload, method="POST", headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = json.loads(exc.read().decode("utf-8", "ignore")); detail = str(body.get("error", {}).get("message", ""))[:160]
        except Exception:
            pass
        raise RuntimeError(f"DeepSeek 接口报错（HTTP {exc.code}）{('：' + detail) if detail else ''}") from exc
    except Exception as exc:
        raise RuntimeError("无法连接 DeepSeek：" + str(exc)[:160]) from exc
    try:
        msg = data["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
    except Exception as exc:
        raise RuntimeError("DeepSeek 返回格式异常") from exc
    if not text:
        raise RuntimeError("DeepSeek 没有返回正文，请稍后重试")
    return text


def build_ai_messages(snapshot: dict, offline: dict | None) -> tuple[str, str]:
    """构造严格、可核对的教研改稿任务。只在用户确认已脱敏后调用。"""
    system = """你是一位严谨、直接但尊重老师的初中语文教研导师，擅长批课、PPT教学设计和口语化逐字稿打磨。你必须基于用户给出的逐字稿与PPT，不编造课堂事实、学生回答、成绩或PPT画面。语音识别同音字不能直接当成老师知识错误，要标为待核对。输出全部用简体中文。"""
    parts = ["# 批课材料", "", f"授课人：{snapshot.get('teacher') or '未填写'}", f"课题：{snapshot.get('topic') or '未填写'}", ""]
    ppt = snapshot.get("ppt") or {}
    if ppt.get("slides"):
        parts += [f"## PPT逐页提取文字（{ppt.get('name','')}，共{len(ppt['slides'])}页；仅文字，图片图表看不到）", ""]
        for sl in ppt["slides"]:
            parts += [f"### 第{sl['number']}页 · {sl['title']}", sl.get("text") or "（本页未提取到文字，可能是图片/图表）", ""]
    else:
        parts += ["## PPT", "未上传PPT。不要假装看到了PPT；只分析逐字稿中可确认的口播衔接。", ""]
    parts += ["## 课堂逐字稿（时间戳为语音识别自动分段）", ""]
    parts += [f"[{s.get('time_label') or fmt_clock(s['start'])}] {s['text']}" for s in snapshot.get("segments", [])]
    if offline:
        parts += ["", "## 本机离线规则初评摘要（只是待核对的机器线索，不是事实；请独立判断）", "", offline.get("summary", "")]
        for m in offline.get("ppt_review", {}).get("slides", []) if offline.get("ppt_review") else []:
            parts.append(f"- PPT第{m['number']}页《{m['title']}》：状态={m['status']}，字面呼应{m['matched_count']}段")
    task = """

# 你的任务
请按以下标准批课：不能枯燥死板；幽默、有活人味、平易近人但不油腻；老师口吻自然；不要露骨卖惨或自我否定；少堆引号。评分硬标准：1准确性（情节、人物定性、术语不能错）；2熟练度（脱稿、流畅、与PPT配合）；3逻辑性（目标明确、环环相扣）；4减少冗余口头语，对不对/所以说/怎么样/听懂了吗等最好≤3处；5趣味性至少3处与内容融合的亮点；6表现力；7课堂闭环导入—探究—讨论—总结—作业；8考情必须可视化落地，不能只说中考常考，要有真题图、采分点、题型拆解；9互动多样高质；10课堂指令具象，含任务内容+形式+时间+预期成果+确认；11笔记和课后要求具体，明确记什么、记在哪、怎么检查。
特别重点：PPT的衔接过渡。逐页判断这一页接住上一页什么结论、为什么必须翻到下一页、翻页时老师说了什么、学生接到什么任务、动画/翻页与讲解是否同拍。只有口播和PPT文字时，不得声称看到了实际动画或版式。

请严格按下面结构输出：
# 一、总体判断
用几句直接的话说清这节课最突出的长板和最优先改的一个短板。
# 二、优点
只写有证据的优点。每条注明【逐字稿时间戳】或【PPT第X页】，说明为什么是优点。
# 三、缺点
分两组：已由逐字稿/PPT确认的问题；需要看录像或核对PPT才能确认的疑点。不要为了凑数硬挑毛病，也不要把ASR错字当知识错误。
# 四、PPT逐页对照与衔接诊断
用表格：PPT页码｜本页核心内容｜对应逐字稿时间/原句｜衔接过渡评价｜下一页怎么接更顺。没有上传PPT就明确写无法逐页对照。
# 五、优化后的完整逐字稿
这是重点，输出可以直接拿去试讲的完整稿，不是只给建议。保留本课真实的教学内容、知识点、例子、题目；不虚构学生真实回答。改成真实自然的初中课堂口语，加入适度自嘲、生活化比喻、冲突或悬念，趣味亮点至少3处且服务知识点；补足高质互动、具象五要素指令、考情真题图/采分点/题型拆解、笔记和作业检查闭环。冗余口头语总计≤3处，全文不要用满屏引号。每个环节标【PPT第X页】，动作、停顿、巡视、板书用（……）标。导入—探究—讨论—总结—作业完整。
# 六、改动清单
用表格：位置｜原文/原做法｜改成什么｜为什么改｜对应评分细则。
"""
    return system, "\n".join(parts) + task


def parse_pptx(raw: bytes):
    """只用标准库读取 .pptx 每页可见文字；不执行宏、不联网、不修改原文件。"""
    if not raw or len(raw) > 80 * 1024 * 1024:
        raise ValueError("PPT 文件为空或超过 80 MB，请压缩图片后另存为 .pptx 再上传")
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except Exception as exc:
        raise ValueError("不是有效的 .pptx 文件；老式 .ppt 请先在 WPS 里另存为 .pptx") from exc
    with z:
        names = []
        for n in z.namelist():
            m = re.fullmatch(r"ppt/slides/slide(\d+)\.xml", n)
            if m:
                names.append((int(m.group(1)), n))
        names.sort()
        if not names:
            raise ValueError("这个文件里没有找到可读取的幻灯片，请确认它是正常的 .pptx")
        slides = []
        for number, name in names:
            try:
                root = ET.fromstring(z.read(name))
            except Exception:
                continue
            lines = []
            for p in root.iter():
                if p.tag.rsplit("}", 1)[-1] != "p":
                    continue
                buf = []
                for node in p.iter():
                    if node.tag.rsplit("}", 1)[-1] == "t" and node.text:
                        buf.append(node.text)
                line = re.sub(r"\s+", " ", "".join(buf)).strip()
                if line and (not lines or line != lines[-1]):
                    lines.append(line)
            text = "\n".join(lines)
            slides.append({"number": number, "title": (lines[0] if lines else f"第 {number} 页")[:80], "text": text[:12000], "chars": len(re.sub(r"\s", "", text))})
        return slides


def extract_docx_text(raw: bytes) -> str:
    """从 .docx 读取正文段落与表格文字；只用标准库，不执行宏。"""
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except Exception as exc:
        raise ValueError("不是有效的 .docx 文件") from exc
    with z:
        try:
            root = ET.fromstring(z.read("word/document.xml"))
        except Exception as exc:
            raise ValueError("这个 .docx 里没有可读取的正文") from exc
        paras = []
        for p in root.iter():
            if p.tag.rsplit("}", 1)[-1] != "p":
                continue
            buf = []
            for node in p.iter():
                tag = node.tag.rsplit("}", 1)[-1]
                if tag == "t" and node.text:
                    buf.append(node.text)
                elif tag == "tab":
                    buf.append("\t")
                elif tag in ("br", "cr"):
                    buf.append("\n")
            line = "".join(buf).strip()
            if line:
                paras.append(line)
        return "\n".join(paras)


def decode_import_file(name: str, raw: bytes) -> str:
    ext = os.path.splitext(name or "")[1].lower()
    if not raw:
        raise ValueError("导入的文件是空的")
    if len(raw) > 30 * 1024 * 1024:
        raise ValueError("文件超过 30 MB，请只导入逐字稿正文")
    if ext == ".docx":
        return extract_docx_text(raw)
    if ext in (".txt", ".md", ".markdown", ".text", ".csv"):
        for enc in ("utf-8-sig", "utf-16", "gb18030"):
            try:
                return raw.decode(enc)
            except Exception:
                pass
        raise ValueError("无法识别文件编码，请另存为 UTF-8 的 .txt 或 .docx")
    if ext == ".doc":
        raise ValueError("暂不支持老式 .doc，请先另存为 .docx 或 .txt")
    raise ValueError("请导入 .txt、.md 或 .docx 逐字稿；PPT 请在下方单独上传 .pptx")


def parse_import_script(text: str):
    """把粘贴文字/导入文件切成展示段落；识别常见 [mm:ss] 时间戳，没有时间也能导入。"""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = text.strip()
    if not text:
        raise ValueError("没有可导入的文字")
    if len(text) > 500000:
        raise ValueError("文字超过 50 万字，请分成多次导入")
    ts_re = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?[\[【]?\s*(\d{1,2})\s*[:：]\s*(\d{2})(?:\s*[:：]\s*(\d{2}))?\s*[\]】]?(?:\*\*)?[\s　:：\-—]+(.+)$")
    timed, current, leading = [], None, []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        m = ts_re.match(line)
        if m:
            a, b, c = m.group(1), m.group(2), m.group(3)
            sec = int(a) * 3600 + int(b) * 60 + int(c) if c is not None else int(a) * 60 + int(b)
            current = {"start": float(sec), "parts": [m.group(4).strip(" *")]}
            timed.append(current)
        elif current is not None:
            # 忽略 Markdown 标题/引用分隔；续行并入上一条时间戳段落。
            if not re.match(r"^(#|>|---|\*\*\[)", line):
                current["parts"].append(line.strip(" *"))
        else:
            leading.append(line)
    segs = []
    if timed:
        for i, item in enumerate(timed):
            txt = re.sub(r"\*\*", "", " ".join(item["parts"])).strip()
            if not txt:
                continue
            start = item["start"]
            nxt = next((x["start"] for x in timed[i + 1:] if x["start"] > start), None)
            end = nxt if nxt is not None else start + max(2.0, len(txt) / 4.0)
            segs.append({"start": round(start, 2), "end": round(end, 2), "text": txt[:6000], "imported": True, "time_label": fmt_clock(start)})
    else:
        paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        if len(paras) == 1:
            lines = [x.strip() for x in text.splitlines() if x.strip()]
            if len(lines) > 1:
                paras = lines
        chunks = []
        for para in paras:
            clean = re.sub(r"\s+", " ", para.replace("**", "")).strip()
            while len(clean) > 650:
                cut = max(clean.rfind(mark, 180, 650) for mark in "。！？；.!?;")
                if cut < 180:
                    cut = 580
                chunks.append(clean[:cut + 1].strip())
                clean = clean[cut + 1:].strip()
            if clean:
                chunks.append(clean)
        for txt in chunks:
            segs.append({"start": 0.0, "end": 0.0, "text": txt[:6000], "imported": True, "time_label": "文本"})
    if not segs:
        raise ValueError("没有识别到可分析的正文段落")
    if len(segs) > 3000:
        raise ValueError("段落超过 3000 条，请合并后再导入")
    for i, s in enumerate(segs, 1):
        s["id"] = i
    return segs


def analyze_ppt_alignment(segments, slides):
    """PPT逐页与逐字稿做排他性字面呼应扫描。只是线索，不是语义理解；未匹配≠没讲。"""
    if not slides:
        return None
    import math
    def norm(s):
        return "".join(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", s)).lower()
    def grams(s):
        s = norm(s)
        if len(s) < 2:
            return {s} if s else set()
        return {s[i:i + 2] for i in range(len(s) - 1)}
    slide_data = []
    for slide in slides:
        title_g = grams(slide["title"])
        body_g = grams(slide["text"])
        weights = {}
        for g in body_g - title_g:
            weights[g] = 1.0
        for g in title_g:
            weights[g] = 3.0          # 标题词更能代表这一页的独特内容
        total = sum(weights.values()) or 1.0
        slide_data.append({"slide": slide, "weights": weights, "total": total, "strong": [], "weak_scores": []})
    for seg in segments:
        tg = grams(seg["text"])
        scored = []
        for i, sd in enumerate(slide_data):
            overlap_g = tg & sd["weights"].keys()
            if not overlap_g:
                continue
            raw = sum(sd["weights"][g] for g in overlap_g)
            score = raw / math.sqrt(sd["total"])
            scored.append((score, raw, i))
        if not scored:
            continue
        scored.sort(reverse=True)
        score, raw, idx = scored[0]
        # 归一化得分够高，而且明显高于第二候选，才归到该页，避免“比喻”一词把所有页都点亮。
        second = scored[1][0] if len(scored) > 1 else 0.0
        if score >= 1.05 and raw >= 1.5 and (second == 0 or score >= second * 1.08):
            slide_data[idx]["strong"].append(seg)
        else:
            slide_data[idx]["weak_scores"].append((raw, seg))
    report = []
    for sd in slide_data:
        sl = sd["slide"]
        strong = sorted(sd["strong"], key=lambda s: s["start"])
        weak = [seg for raw, seg in sorted(sd["weak_scores"], key=lambda x: (-x[0], x[1]["start"]))[:2]]
        matched = strong if strong else weak
        status = "aligned" if strong else ("weak" if weak else "unmatched")
        report.append({"number": sl["number"], "title": sl["title"], "chars": sl["chars"], "status": status, "matched_count": len(strong), "first_time": (matched[0].get("time_label") or fmt_clock(matched[0]["start"])) if matched else "", "last_time": (matched[-1].get("time_label") or fmt_clock(matched[-1]["start"])) if matched else "", "evidence": [f"[{s.get('time_label') or fmt_clock(s['start'])}] {re.sub(r'\s+', ' ', s['text'])[:56]}" for s in matched[:3]]})
    aligned = [x for x in report if x["status"] == "aligned"]
    weak = [x for x in report if x["status"] == "weak"]
    missing = [x for x in report if x["status"] == "unmatched"]
    advantages, disadvantages = [], []
    if aligned:
        advantages.append({"title": "PPT内容在讲解中有回声", "detail": f"{len(aligned)}/{len(report)} 页在逐字稿里找到了较明确的呼应；说明这些页的核心词确实被老师讲出来，而不是只留在屏幕上。", "evidence": [x["evidence"][0] for x in aligned[:3] if x["evidence"]]})
    if len(aligned) >= max(2, int(len(report) * 0.6)):
        advantages.append({"title": "课件与讲授的对应面较广", "detail": "超过一半的页面能对应到课堂语言，可继续核对是否每一页都由过渡语自然带出。", "evidence": []})
    if weak:
        disadvantages.append({"title": "部分页面只有弱呼应", "detail": "这些页可能被一笔带过、换了说法，或转写漏识：" + "、".join(f"第{x['number']}页《{x['title']}》" for x in weak[:8]) + "。", "evidence": []})
    if missing:
        disadvantages.append({"title": "有页面没在逐字稿里找到直接回声", "detail": "可能是学生自主看屏、图片页无文字、转写误差，也可能是略过：" + "、".join(f"第{x['number']}页《{x['title']}》" for x in missing[:10]) + "。请对照PPT和录像核实，不能直接判定为没讲。", "evidence": []})
    return {"slide_count": len(report), "aligned_count": len(aligned), "weak_count": len(weak), "unmatched_count": len(missing), "slides": report, "advantages": advantages, "disadvantages": disadvantages, "note": "这是按每页文字与逐字稿做的排他性字面呼应扫描，只在本机运行。图片、图表、动画、版式和翻页时机看不到，未匹配不等于没讲。"}

def get_engine():
    global _ENGINE
    with _LOAD_LOCK:
        if _ENGINE is not None:
            return _ENGINE
        import sherpa_onnx

        t0 = time.time()
        models = _find_models()
        rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(models / "model.int8.onnx"),
            tokens=str(models / "tokens.txt"),
            num_threads=4,          # 实测 4 线程最快，别调成 8
            use_itn=True,
            language="zh",
            debug=False,
        )
        cfg = sherpa_onnx.VadModelConfig()
        cfg.silero_vad.model = str(models / "silero_vad.onnx")
        cfg.silero_vad.threshold = 0.5
        cfg.silero_vad.min_silence_duration = 0.25
        cfg.silero_vad.min_speech_duration = 0.25
        cfg.silero_vad.max_speech_duration = 15.0
        cfg.sample_rate = SAMPLE_RATE
        cfg.num_threads = 1
        cfg.provider = "cpu"
        _ENGINE = (rec, cfg)
        _MODEL_STATE.update({"ready": True, "loading": False, "error": "", "load_s": round(time.time() - t0, 2)})
        print(f"[批课转写] 本地模型就绪 {_MODEL_STATE['load_s']} 秒", flush=True)
        return _ENGINE


def warmup():
    if IS_CLOUD:
        # Render 云端只提供导入文字/文件→规则初评→DeepSeek；麦克风模型不随仓库上传。
        _MODEL_STATE.update({"ready": False, "loading": False, "error": "", "load_s": None, "cloud": True})
        return
    try:
        get_engine()
    except Exception as exc:  # noqa: BLE001
        _MODEL_STATE.update({"ready": False, "loading": False, "error": str(exc)})
        print("[批课转写] 模型加载失败：", exc, flush=True)


def fmt_clock(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def safe_name(text: str, fallback: str) -> str:
    text = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (text or "").strip())
    text = re.sub(r"\s+", " ", text).strip(" ._")
    return text[:28] or fallback


def analyze_transcript(segments, elapsed=0.0, ppt=None):
    """完全在本机运行的离线初评。它做的是有出处的文本线索统计，不是生成式大模型。

    每条判断都尽量带时间戳原句，方便导师核对；没有检测到某环节只代表“转写里线索不明显”。
    """
    if not segments:
        raise ValueError("还没有可分析的转写内容")
    text = "\n".join(s["text"] for s in segments)
    chars = len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text))
    duration = max(float(elapsed or 0.0), max(float(s.get("end", 0)) for s in segments))
    spoken = sum(max(0.1, float(s.get("end", 0)) - float(s.get("start", 0))) for s in segments)

    def find(pattern):
        rx = re.compile(pattern)
        return [s for s in segments if rx.search(s["text"])]

    def n_find(pattern):
        return len(re.findall(pattern, text))

    def short(s, limit=46):
        t = re.sub(r"\s+", " ", s["text"]).strip()
        return t if len(t) <= limit else t[:limit - 1] + "…"

    def ev(rows, limit=2):
        return [f"[{s.get('time_label') or fmt_clock(s['start'])}] {short(s)}" for s in rows[:limit]]

    q_rows = []
    for s in segments:
        if re.search(r"[？?]|(?:吗|呢)[。！!]?", s["text"]):
            q_rows.append(s)
    q_count = len(q_rows)
    interact_rows = find(r"谁来|请你|你知道|想一想|思考|讨论|同桌|小组|举手|试试看|说一说|谁能|你认为|你觉得|有没有人")
    interact_count = len(interact_rows)
    praise_rows = find(r"很好|非常好|不错|真棒|很棒|太棒了|厉害|有道理|回答得|说得|请坐|掌声|进步")
    praise_count = len(praise_rows)
    example_rows = find(r"比如|例如|好比|就像|好像|举个例子|打比方|譬如")
    example_count = len(example_rows)
    filler_hits = re.findall(r"对不对|是不是|所以说|怎么样|听懂了吗|懂了吗|明白了吗|对吧|是吧|嗯+|呃+|啊+|那个|就是说|这个呢|然后呢", text)
    filler_count = len(filler_hits)
    filler_rate = (filler_count / chars * 100) if chars else 0.0

    stages = []
    def stage(name, pattern, found_rows):
        stages.append({"name": name, "found": bool(found_rows), "at": (found_rows[0].get("time_label") or fmt_clock(found_rows[0]["start"])) if found_rows else "", "evidence": ev(found_rows, 1)})
    stage("开场导入", r"同学们好|上课|起立|今天.*(学习|复习|讲)|上节课|回顾|还记得|先来看", find(r"同学们好|上课|起立|今天.*(学习|复习|讲)|上节课|回顾|还记得|先来看"))
    explain_rows = find(r"首先|接下来|因为|所以|也就是说|第一|第二|大家看|注意|关键是|也就是说|换句话说|原理")
    stage("讲解/展开", r"$^", explain_rows)
    stage("举例/形象化", r"比如|例如|好比|就像|举个例子|打比方", example_rows)
    practice_rows = find(r"练习|做一做|试一试|动笔|写一写|做.*题|完成.*题|小组讨论|同桌交流|举手")
    stage("练习/应用", r"$^", practice_rows)
    discuss_rows = find(r"讨论|同桌交流|小组交流|交流一下|议一议|辩一辩")
    stage("讨论/交流", r"$^", discuss_rows)
    summary_rows = find(r"总结|小结|回顾一下|这节课.*(学|讲)|今天.*(收获|学到)|最后.*(总结|回顾)")
    stage("课堂小结", r"$^", summary_rows)
    homework_rows = find(r"作业|预习|背诵|提交|上传|下节课|课后完成")
    stage("作业/延伸", r"$^", homework_rows)
    directive_rows = find(r"画出|圈出|写下|记在|记下|笔记|作业|完成|提交|看屏幕|齐读|默读|朗读|思考|讨论|练习|做一做|读一遍|写一写")
    directive_count = len(directive_rows)

    # 趣味设计线索：只认与课堂内容结合的语言信号，不把普通提问算成亮点。
    fun_types = []
    fun_rows_all = []
    for label, pat in [("投票/表决", r"投票|表决|选A|选B|赞成.*反对"), ("微型辩论", r"微辩论|微型辩论|辩论|正方|反方"), ("视频/音频", r"播放.*(视频|短片|录音)|看.*视频|听.*录音|短片"), ("竞猜/悬念", r"猜一猜|猜猜|悬念|竞猜|闯关|夺旗"), ("积分/奖励", r"积分|加分|奖励|勋章|升级"), ("角色/情境", r"角色扮演|假如你是|穿越|剧本|情境")]:
        rows = find(pat)
        if rows:
            fun_types.append((label, rows))
            for s in rows:
                if s not in fun_rows_all: fun_rows_all.append(s)
    fun_rows_all.sort(key=lambda x: x["start"])
    fun_count = sum(len(rows) for _, rows in fun_types)
    fun_type_names = "、".join(x[0] for x in fun_types)

    # 考情可视化：转写只能证明“说到了什么”，不能证明屏幕上真的展示了真题图。
    exam_talk_rows = find(r"中考|真题|考频|考点|常考|必考|采分点|得分点|分值|题型|命题|评分标准|答题模板")
    exam_visual_rows = find(r"真题|中考题|采分点|得分点|分值|评分标准|答题模板|题型拆解|题干|请看屏幕|看大屏")

    # 互动的不同形式（出现过的类型数）。
    interact_types = []
    for label, pat in [("投票/表决", r"投票|表决|赞成|反对|选A|选B"), ("微型辩论", r"辩论|正方|反方"), ("同桌/小组", r"同桌|小组"), ("追问/深挖", r"为什么|你怎么看|还有呢|还有吗|追问|如果.*呢"), ("点名/邀请", r"谁来|请你|你来|谁能|你来说|你试试"), ("展示/汇报", r"汇报|展示|上台|分享")]:
        rows = find(pat)
        if rows: interact_types.append((label, rows))
    interact_type_names = "、".join(x[0] for x in interact_types)

    # 具象指令五要素：任务内容 + 形式 + 时间 + 预期成果 + 确认。
    directive_details = []
    for s in segments:
        t = s["text"]
        if not re.search(r"讨论|完成|写出|画出|圈出|找出|说出|回答|朗读|默读|齐读|思考|练习|做一做|填写|整理|总结|背诵|复述|汇报|展示|写下|读一遍|试一试", t): continue
        elements = {
            "任务内容": bool(re.search(r"讨论|完成|写出|画出|圈出|找出|说出|回答|朗读|默读|齐读|思考|练习|做一做|填写|整理|总结|背诵|复述|汇报|展示|写下|读一遍|试一试", t)),
            "组织形式": bool(re.search(r"同桌|小组|独立|全班|轮流|开火车|齐读|默读|书面|口头|角色扮演|互相", t)),
            "时间": bool(re.search(r"\d+\s*(?:分钟|秒)|半分钟|一分钟|两分钟|三分钟|五分钟|十分钟|十秒|一会儿", t)),
            "预期成果": bool(re.search(r"写出|画出|圈出|找出|说出|列出|完成|回答|总结|填写|记录|读准|读通|背下|复述|汇报|展示|提交|写下|至少.*(?:个|点|条)", t)),
            "确认方式": bool(re.search(r"举手|点头|示意|准备好了吗|听清楚了吗|明白要求了吗|写完.*举手|完成.*举手|会的举手|开始", t)),
        }
        got = [k for k, v in elements.items() if v]
        if len(got) >= 2:
            directive_details.append({"row": s, "got": got, "missing": [k for k, v in elements.items() if not v], "score": len(got)})
    concrete_directives = [d for d in directive_details if d["score"] >= 4]

    note_rows = find(r"笔记|记在|记下|记到|写在.*(?:书|笔记本|学案)|圈出来|批注|标出来")
    check_rows = find(r"检查|收上来|提交|上传|抽查|拍照|交给|组长|课代表|下课前交|明天.*交|后天.*交|核对|我会.*看")
    homework_rows_all = homework_rows

    # 重点专项：PPT衔接过渡。只能听到口播过渡和屏幕指路语，看不到实际PPT和翻页时机。
    transition_types = []
    transition_rows_all = []
    for label, pat in [
        ("承接推进", r"接下来|下面我们|紧接着|再来看|接下来看|除此之外|换个角度|回到刚才|刚才我们|前面我们|由此|既然|那么问题来了"),
        ("因果转折", r"因为|所以|但是|然而|可是|不过|因此|正因如此"),
        ("屏幕指路", r"请看屏幕|看屏幕|看大屏|请看大屏|翻到下一页|下一页|这张图|这张表|这一页|看到这里|注意看|大家看"),
        ("设问搭桥", r"为什么呢|为什么|那怎么办呢|想一想|问题来了|发现了什么|有什么共同点"),
        ("总结收束", r"总之|最后|综上|回顾一下|总结一下"),
    ]:
        rows = find(pat)
        if rows:
            transition_types.append((label, rows))
            for s in rows:
                if s not in transition_rows_all: transition_rows_all.append(s)
    transition_rows_all.sort(key=lambda x: x["start"])
    transition_count = sum(len(rows) for _, rows in transition_types)
    transition_type_names = "、".join(x[0] for x in transition_types)
    slide_cue_rows = find(r"请看屏幕|看屏幕|看大屏|请看大屏|翻到下一页|下一页|这张图|这张表|这一页|看到这里|注意看|大家看")

    rate = (chars / (duration / 60.0)) if duration >= 8 else 0.0
    strengths, cautions, actions = [], [], []

    def add(lst, title, detail, evidence=None):
        lst.append({"title": title, "detail": detail, "evidence": evidence or []})

    found_stage_names = [x["name"] for x in stages if x["found"]]
    if concrete_directives:
        d0 = concrete_directives[0]
        add(strengths, "出现具象的课堂指令", f"识别到 {len(concrete_directives)} 处接近“任务+形式+时间+成果+确认”的指令。例：{short(d0['row'])}", ev([d0["row"]], 1))
    if transition_count >= 3 and len(transition_types) >= 2:
        add(strengths, "有推进层次的过渡语言", f"识别到 {transition_count} 处过渡/指路信号，包含{transition_type_names}。下一步要对照录像看翻页和讲解是否同拍。", ev(transition_rows_all, 3))
    if fun_count >= 3:
        add(strengths, "趣味设计达到至少3处线索", f"共识别到 {fun_count} 处，形式包括：{fun_type_names}。注意要核对是否真正服务教学目标。", ev(fun_rows_all, 3))
    if chars >= 120 and filler_count <= 3:
        add(strengths, "冗余口头语控制达标", f"“对不对、是不是、所以说、怎么样、听懂了吗”及停顿填充词合计约 {filler_count} 处，达到最好不超过3处的目标。", [])
    if len(found_stage_names) >= 4:
        add(strengths, "课堂流程较完整", "转写中识别到：" + " → ".join(found_stage_names) + "。是否每步有效衔接，还要结合现场看。", [])
    if interact_types and (q_count >= 4 or len(interact_types) >= 3):
        add(strengths, "互动不只是问“懂了吗”", f"识别到 {len(interact_types)} 类互动形式：{interact_type_names}；提问信号约 {q_count} 处。", ev([x[1][0] for x in interact_types], min(3, len(interact_types))))
    if praise_count >= 3:
        add(strengths, "有具体的课堂反馈语言", f"记录了约 {praise_count} 处肯定、评价类表达。继续看是否说清了“好在哪里”。", ev(praise_rows, 2))
    if example_count >= 2:
        add(strengths, "愿意用例子帮助理解", f"出现约 {example_count} 处举例或比喻线索。", ev(example_rows, 2))
    if exam_visual_rows:
        add(strengths, "考情落到了具体抓手", f"口头材料中出现真题、采分点、分值、题型或答题模板等线索约 {len(exam_visual_rows)} 处。是否真的展示真题图，需要看PPT或录像确认。", ev(exam_visual_rows, 2))
    if not strengths:
        add(strengths, "有可打磨的课堂基础", f"已经形成 {len(segments)} 个可回看点，共转写 {chars} 字。先把这次记录当作事实底稿，再按评分细则选一个最想改的动作。", [])

    if filler_count > 3:
        add(cautions, "冗余口头语超过3处", f"检测到约 {filler_count} 处“对不对、是不是、所以说、怎么样、听懂了吗、懂了吗、明白了吗”及“嗯、那个、就是说”等。先用停顿和具体追问替换。", [])
    if chars >= 120 and transition_count < 3:
        add(cautions, "PPT衔接过渡的语言线索偏少", f"只识别到约 {transition_count} 处承接、因果转折、屏幕指路、设问搭桥或总结收束信号。可能一页讲完直接切下一页，学生不知道刚才的结论为什么要通向新内容。转写看不到翻页动作，请对照PPT核对。", [])
    elif transition_count >= 3 and not slide_cue_rows:
        add(cautions, "有过渡词，但屏幕指路线索不明显", "口播能听到推进关系，却没有识别到“看这张图、请看下一页、注意这一页”等把学生视线引到PPT的表达。若PPT由教师操作、学生只需抬头看，可结合录像排除误判；否则容易出现讲解和屏幕各讲各的。", [])
    if chars >= 120 and fun_count < 3:
        add(cautions, "趣味亮点线索不足3处", f"逐字稿只识别到 {fun_count} 处投票、辩论、视频、竞猜、积分或角色情境等线索。普通问答没有算进来，也不要把娱乐活动硬贴到教学内容外面。", [])
    if chars >= 120 and not concrete_directives:
        if directive_details:
            d0 = directive_details[0]
            add(cautions, "有课堂指令，但五要素不齐", f"较完整的候选指令仍缺：{'、'.join(d0['missing']) or '细节'}。例：{short(d0['row'])}。", ev([d0["row"]], 1))
        else:
            add(cautions, "具象课堂指令的线索很少", "没有识别到同时包含任务、形式、时间、预期成果、确认方式的指令。学生可能知道“要参与”，却不知道具体做什么、做到什么程度。", [])
    if chars >= 150:
        if not exam_talk_rows:
            add(cautions, "没有听到考情落点", "转写中没有识别到中考、真题、采分点、分值、题型或答题模板等表达。若这节课承担考情渗透任务，需要补上可见的真题和拆解。", [])
        elif not exam_visual_rows:
            add(cautions, "考情可能停留在口头", f"听到了考情相关表述（如：{short(exam_talk_rows[0])}），但没有识别到真题、采分点、分值、题型或模板等具体抓手。转写看不到PPT，请人工核对屏幕。", ev(exam_talk_rows, 2))
    if (note_rows or homework_rows_all) and not check_rows:
        add(cautions, "笔记或课后要求缺少检查闭环", "提到了笔记或作业，但没有识别到怎么收、怎么查、什么时候交。要求布置了不检查，容易变成空话。", ev(note_rows + homework_rows_all, 2))
    if chars >= 120 and q_count < max(3, len(segments) // 4):
        add(cautions, "提问信号偏少", f"整段只识别到约 {q_count} 处提问信号。若课堂实际有提问，也可能是转写漏掉了语气，需要对照现场。", [])
    if chars >= 150 and praise_count < 2:
        add(cautions, "对回答的反馈线索较少", "转写中几乎没识别到具体的肯定、评价或追问。学生回答后若只点头或说“好”，纠错和激励都会打折。", [])
    if example_count == 0 and chars >= 120:
        add(cautions, "例子或比喻线索不明显", "没有识别到“比如、例如、就像、打个比方”等表达；抽象知识可能缺少落点，但也要排除转写漏识。", [])
    if not summary_rows and chars >= 150:
        add(cautions, "课堂小结的线索不明显", "没有识别到总结、回顾、今天学到什么等收束表达，学生可能带着零散知识离开。", [])
    if not practice_rows and chars >= 150:
        add(cautions, "练习或当堂应用的线索不明显", "没有识别到动笔、做题、试一试等环节。听懂到会做之间可能缺了一座桥。", [])

    if filler_count > 3:
        add(actions, "先把冗余口头语压到3处以内", "圈出“对不对、所以说、怎么样、听懂了吗”出现的位置，改成停一拍、看学生或直接追问“你从哪里看出来的”。下一轮只统计这一项。", [])
    if transition_count < 3 or not slide_cue_rows:
        add(actions, "做一张逐页衔接表，专练PPT过渡", "每两页之间写清四格：上一页结论→过渡问题→下一页任务→翻页时口播一句。例：刚才我们从月亮看出了本体和喻体；那是不是所有带“像”的句子都是比喻？请看下一页三句话，先自己判断。翻页、动画和这句话要同拍，不要先翻完再解释。", [])
    if fun_count < 3:
        add(actions, "设计3处与内容融合的亮点", "例如：概念辨析用举手表决；易错点用微型辩论；播放30秒视频后暂停让学生猜下文；用积分记录“证据充分的回答”。每处都要服务于当堂目标。", [])
    if not concrete_directives:
        add(actions, "把至少1条指令说满五要素", "套用：给大家【3分钟】，【同桌讨论】，【写出2个要点】，【完成后举手】示意。说完停1秒，再确认“第一件事是什么”。", [])
    if chars >= 150 and (not exam_visual_rows):
        add(actions, "让考情在屏幕上可见", "不要只说中考常考。放一道真题或题干截图，标出采分点、分值和作答步骤，让学生当场用步骤找答案。只有口头提到，不算可视化落地。", [])
    if (note_rows or homework_rows_all) and not check_rows:
        add(actions, "给笔记和作业加检查动作", "说清记什么、记在哪一页、什么时候查：如“把本体和喻体记在课本第X页标题旁，下课前组长检查举手，我抽查3本”。", [])
    if chars >= 120 and q_count < max(3, len(segments) // 4):
        add(actions, "把一部分陈述改成高质问题", "挑2个原本直接告诉学生的结论，改成“你发现什么／为什么／还有不同看法吗”，提问后留2—3秒再点名。", [])
    if praise_count < 2:
        add(actions, "练三种具体反馈", "“你抓住了____这个关键词”“你把____和____联系起来了”“如果____再补上就更完整”。少说空泛的“很好”。", [])
    if example_count == 0:
        add(actions, "给最抽象的一点补生活例子", "每个重点至少配一个正例和一个反例，再让学生自己举一个。", [])
    if not practice_rows:
        add(actions, "课尾留3—5分钟当堂练", "讲完关键点就安排一次小练：写出答案、圈画依据或同桌互讲，教师当堂看结果再补讲。", [])
    if not summary_rows:
        add(actions, "最后2分钟请学生复述", "先问“今天你学到了什么方法／还有什么没懂”，再收束，不替学生总结。", [])
    if not actions:
        add(actions, "继续做一项微改进", "从“提问后的等待、对回答的具体反馈、最后的学生复述”中只选一个点，下次课专门练。", [])

    def r_sentence(rows):
        if not rows: return "转写中没有识别到明确线索；也可能是语音识别遗漏，请结合现场判断。"
        return f"约 {len(rows)} 处；例如 {short(rows[0])}（{rows[0].get('time_label') or fmt_clock(rows[0]['start'])}）。"
    dims = [
        {"name": "1 准确性", "observation": "单凭转写文本无法可靠判断知识点是否有硬伤，而且语音识别本身可能有同音字。", "suggestion": "人工核对名著情节、人物定性、术语定义、例题和题干中的关键句；这项不能交给规则自动下结论。"},
        {"name": "2 熟练度", "observation": f"冗余口头语约 {filler_count} 处；{len(segments)} 个回看片段；约 {rate:.0f} 字/分钟。脱稿感、PPT配合和卡顿需看录像，转写只能提供语言线索。", "suggestion": "把最卡的2个过渡句写进教案；对照PPT练到讲解和翻页同一拍。"},
        {"name": "3 逻辑性", "observation": "环节线索：" + (" → ".join(found_stage_names) if found_stage_names else "暂未识别到明确环节标志") + "。是否由浅入深、过渡紧凑，要结合教案和现场判断。", "suggestion": "在每个环节之间补一句承上启下的过渡语，并写清本环节的小目标。"},
        {"name": "★ PPT衔接过渡（重点）", "observation": f"识别到过渡/指路信号约 {transition_count} 处" + (f"（{transition_type_names}）" if transition_type_names else "") + f"；其中明确屏幕指路约 {len(slide_cue_rows)} 处。转写听不到翻页声、动画时机，也看不到PPT页面本身。", "suggestion": "逐页检查四件事：这一页接住上一页什么结论；为什么非翻不可；翻页时老师说的那句话是否同时出现；下一页是否有学生任务。PPT应是推进逻辑的台阶，不是提词器。"},
        {"name": "4 减少口头禅", "observation": f"检测到冗余口头语约 {filler_count} 处（目标≤3处），包括对不对、是不是、所以说、怎么样、听懂了吗及停顿填充词。", "suggestion": "用停顿、眼神或具体追问替代；下一轮只统计这一项，降到3处以内。"},
        {"name": "5 趣味性", "observation": f"识别到趣味设计线索 {fun_count} 处" + (f"（{fun_type_names}）" if fun_type_names else "") + f"；举例/比喻约 {example_count} 处。目标≥3处且与教学内容融合。", "suggestion": "优先用投票、微型辩论、视频暂停猜下文、积分奖励等承载易错点，不额外加无关游戏。"},
        {"name": "6 表现力", "observation": "转写看不到语调、眼神、表情、站位和手势，规则不装懂。只能看到问句、感叹和互动措辞的多少。", "suggestion": "回看录像时专门观察：前3分钟是否扫视全班、重点句是否放慢、板书时是否侧身让出视线、反馈时是否看学生。"},
        {"name": "7 课堂闭环", "observation": "识别到的环节：" + ("、".join(found_stage_names) if found_stage_names else "暂未识别到") + "。理想闭环为导入—探究—讨论—总结—作业；未识别不代表没讲。", "suggestion": "对着缺失项补，不必整节课重写；先保证当堂练、学生总结和作业检查形成闭环。"},
        {"name": "8 考情可视化", "observation": f"考情相关表达约 {len(exam_talk_rows)} 处，真题/采分点/分值/题型/模板等具体抓手约 {len(exam_visual_rows)} 处。转写无法确认屏幕是否真的展示了真题图。", "suggestion": "现场准备真题或题干截图，标出采分点、分值和答题步骤；不能只口头说中考常考。"},
        {"name": "9 课堂互动", "observation": f"提问信号约 {q_count} 处，反馈语约 {praise_count} 处，识别到 {len(interact_types)} 类互动" + (f"（{interact_type_names}）" if interact_type_names else "") + "。不区分谁在说，不能精确统计师生发言比例。", "suggestion": "追求互动多样且高质：投票、追问、小组辨析、展示互评；少用“对不对、听懂了吗”凑互动。"},
        {"name": "10 课堂指令", "observation": f"识别到较完整指令候选 {len(directive_details)} 条，其中接近五要素齐全的 {len(concrete_directives)} 条。五要素：任务内容、形式、时间、预期成果、确认。", "suggestion": "至少把1条核心指令说满：做什么+怎么做+几分钟+做出什么+怎么确认；必要时请学生复述任务。"},
        {"name": "11 笔记与课后", "observation": f"笔记线索约 {len(note_rows)} 处，作业/课后线索约 {len(homework_rows_all)} 处，检查/提交/收回线索约 {len(check_rows)} 处。", "suggestion": "笔记说清记什么、记在哪、怎么查；作业说清内容、提交时间、交给谁、未交怎么补。"},
    ]
    ppt_review = analyze_ppt_alignment(segments, (ppt or {}).get("slides", []))
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "kind": "offline-rubric-v2",
        "summary": f"按批课11条细则＋PPT衔接过渡专项扫描：共 {len(segments)} 个片段、{chars} 字；重点看PPT衔接过渡，同时核对冗余口头语、趣味亮点、具象指令、考情可视化和闭环检查。",
        "metrics": [
            {"label": "转写字数", "value": str(chars), "unit": "字"},
            {"label": "冗余口头语", "value": str(filler_count), "unit": "处"},
            {"label": "提问信号", "value": str(q_count), "unit": "处"},
            {"label": "互动类型", "value": str(len(interact_types)), "unit": "类"},
            {"label": "趣味亮点线索", "value": str(fun_count), "unit": "处"},
            {"label": "具象指令", "value": str(len(concrete_directives)), "unit": "条"},
            {"label": "考情具体抓手", "value": str(len(exam_visual_rows)), "unit": "处"},
            {"label": "过渡/指路信号", "value": str(transition_count), "unit": "处"},
        ],
        "stages": stages,
        "ppt_review": ppt_review,
        "strengths": strengths[:6], "cautions": cautions[:8], "actions": actions[:8], "dimensions": dims,
        "limits": [
            "这是本机离线的规则初评，不是大模型，也没有上云。它只统计逐字稿里能看到的语言线索，不凭空判断讲课好坏。",
            "转写不区分教师和学生，也看不到眼神、教态、板书、PPT实际内容和课堂气氛；表现力、PPT配合、逻辑衔接需要结合录像和现场。",
            "PPT衔接过渡是重点专项，但逐字稿只能统计口播里的承接、因果、转折、设问和屏幕指路语；看不到PPT页面设计、翻页动作、动画时机，也不能单凭几个过渡词判断衔接好不好。",
            "准确性不能交给规则判断：知识点硬伤、名著情节、人物定性、术语定义必须由导师人工核对。",
            "“未识别到”不等于“没讲过”。语音转写可能漏识，尤其人名、术语、简短指令、PPT画面和语气；请点开带时间戳的原句核对。",
        ],
    }


class RealtimeASR:
    def __init__(self):
        self.lock = threading.RLock()
        self.status = "idle"
        self.error = ""
        self.session_id = 0
        self.teacher = ""
        self.topic = ""
        self.started_at = ""
        self.ended_at = ""
        self.active_started = None
        self.elapsed_accum = 0.0
        self.segments = []
        self.level = 0.0
        self.rev = 0
        self.record_file = ""
        self.capture = None
        self.worker = None
        self.audio_q = None
        self.analysis = None
        self.ai_review = ""
        self.import_source = ""

    def _elapsed_locked(self):
        value = self.elapsed_accum
        if self.active_started is not None and self.status in ("listening", "finishing"):
            value += time.monotonic() - self.active_started
        return max(0.0, value)

    def snapshot(self):
        with self.lock:
            segs = [dict(s) for s in self.segments]
            text = "".join(s["text"] for s in segs)
            return {
                "status": self.status,
                "error": self.error,
                "session_id": self.session_id,
                "teacher": self.teacher,
                "topic": self.topic,
                "started_at": self.started_at,
                "ended_at": self.ended_at,
                "elapsed": round(self._elapsed_locked(), 2),
                "segments": segs,
                "level": round(float(self.level), 4),
                "rev": self.rev,
                "record_file": self.record_file,
                "record_name": os.path.basename(self.record_file) if self.record_file else "",
                "word_count": len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text)),
                "analysis": self.analysis,
                "ai_review": self.ai_review,
                "import_source": self.import_source,
                "ai": {"configured": bool(os.environ.get("DEEPSEEK_API_KEY", "").strip()), "model": AI_MODEL},
                "ppt": {"name": _PPT["name"], "uploaded_at": _PPT["uploaded_at"], "slides": [dict(x) for x in _PPT["slides"]]},
                "model": dict(_MODEL_STATE),
                "devices": list_input_devices(),
            }

    def start(self, teacher: str, topic: str, device_id: int = 0):
        if IS_CLOUD:
            raise RuntimeError("云端版请用「粘贴／输入文字」或「导入文字文件」；实时麦克风转写仅在Windows本机可用")
        with self.lock:
            if self.status in ("listening", "finishing"):
                raise RuntimeError("当前已经在转写中")
        with _LOAD_LOCK:
            pass
        # 等待后台暖机结束（若刚好还在加载）
        get_engine()
        with self.lock:
            now = datetime.now()
            if self.status in ("finished", "error"):
                _PPT.update({"name": "", "slides": [], "uploaded_at": ""})
            self.session_id += 1
            self.teacher = (teacher or "").strip()[:60]
            self.topic = (topic or "").strip()[:100]
            self.started_at = now.strftime("%Y-%m-%d %H:%M:%S")
            self.ended_at = ""
            self.error = ""
            self.segments = []
            self.analysis = None
            self.ai_review = ""
            self.import_source = ""
            self.level = 0.0
            self.rev += 1
            self.elapsed_accum = 0.0
            filename = f"{now.strftime('%Y%m%d-%H%M%S')}_{safe_name(self.teacher, '未填授课人')}_{safe_name(self.topic, '批课记录')}.md"
            self.record_file = str(RECORD_DIR / filename)
            self.active_started = time.monotonic()
            self.status = "listening"
            self.audio_q = queue.Queue()
            cap = MicrophoneCapture(device_id, self.audio_q)
            try:
                cap.start()
            except Exception as exc:
                self.status = "error"
                self.error = str(exc)
                self.active_started = None
                self.record_file = ""
                raise
            self.capture = cap
            self.worker = threading.Thread(target=self._worker, args=(self.audio_q,), name="asr-worker", daemon=True)
            self.worker.start()
            self._persist()
            return self.snapshot()

    def _drain(self, vad, rec, cfg, fed_samples):
        while not vad.empty():
            seg = vad.front
            arr = np.asarray(seg.samples, dtype=np.float32)
            start_sample = int(getattr(seg, "start", -1))
            if start_sample < 0 or start_sample > fed_samples:
                start_sample = max(0, fed_samples - len(arr))
            start_s = start_sample / SAMPLE_RATE
            if arr.size:
                stream = rec.create_stream()
                try:
                    stream.set_option("language", "zh")
                except Exception:
                    pass
                stream.accept_waveform(SAMPLE_RATE, np.ascontiguousarray(arr))
                rec.decode_stream(stream)
                text = re.sub(r"\s+", " ", str(stream.result.text or "")).strip()
                if text:
                    with self.lock:
                        self.segments.append({
                            "id": len(self.segments) + 1,
                            "start": round(start_s, 2),
                            "end": round(start_s + arr.size / SAMPLE_RATE, 2),
                            "text": text,
                        })
                        self.rev += 1
                    self._persist()
            vad.pop()

    def _worker(self, audio_q):
        import sherpa_onnx

        rec, cfg = _ENGINE
        vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60)
        fed = 0
        try:
            while True:
                chunk = audio_q.get()
                if chunk is None:
                    break
                pcm = np.frombuffer(chunk, dtype=np.int16)
                if pcm.size:
                    f = pcm.astype(np.float32) / 32768.0
                    rms = float(np.sqrt(np.mean(f * f)))
                    with self.lock:
                        self.level = self.level * 0.55 + min(1.0, rms * 8.0) * 0.45
                arr = pcm.astype(np.float32) / 32768.0
                for i in range(0, arr.size, 512):
                    part = np.ascontiguousarray(arr[i:i + 512])
                    # 这个 sherpa-onnx 版本的 VAD 只收一维 samples，采样率已写在 cfg 里。
                    vad.accept_waveform(part)
                    fed += len(part)
                self._drain(vad, rec, cfg, fed)
            vad.flush()
            self._drain(vad, rec, cfg, fed)
            with self.lock:
                if self.active_started is not None:
                    self.elapsed_accum += time.monotonic() - self.active_started
                    self.active_started = None
                self.ended_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.level = 0.0
                self.status = "finished"
                self.rev += 1
            self._persist()
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            cap = self.capture
            if cap is not None:
                try:
                    cap.stop()
                except Exception:
                    pass
            with self.lock:
                short = str(exc).splitlines()[0][:120] if str(exc) else type(exc).__name__
                self.error = f"识别过程出现错误：{short}"
                self.status = "error"
                self.active_started = None
                self.capture = None
                self.rev += 1

    def stop(self):
        with self.lock:
            if self.status != "listening":
                return self.snapshot()
            self.status = "finishing"
            self.rev += 1
            cap = self.capture
            worker = self.worker
            q = self.audio_q
        if cap is not None:
            cap.stop()
        if q is not None:
            q.put(None)
        if worker is not None:
            worker.join(timeout=25.0)
        with self.lock:
            if worker is not None and worker.is_alive():
                self.error = "结束收尾超时，请稍候查看记录文件"
                self.status = "error"
            elif self.status == "finishing":
                self.status = "finished"
            self.capture = None
            return self.snapshot()

    def edit_segment(self, seg_id: int, text: str):
        clean = re.sub(r"[\r\n]+", " ", (text or "").strip())
        clean = clean[:4000]
        with self.lock:
            for seg in self.segments:
                if seg["id"] == seg_id:
                    seg["text"] = clean
                    self.analysis = None
                    self.ai_review = ""
                    self.rev += 1
                    break
            else:
                raise KeyError("找不到这段文字")
        self._persist()
        return self.snapshot()

    def analyze(self):
        with self.lock:
            if not self.segments:
                raise ValueError("还没有可分析的转写内容")
            if self.status in ("listening", "finishing"):
                raise RuntimeError("请先结束并保存当前转写，再生成批课建议")
            segs = [dict(s) for s in self.segments]
            elapsed = self._elapsed_locked()
        with self.lock:
            ppt = {"name": _PPT["name"], "slides": [dict(x) for x in _PPT["slides"]]}
        report = analyze_transcript(segs, elapsed, ppt)
        with self.lock:
            self.analysis = report
            self.rev += 1
        self._persist()
        return self.snapshot()

    def upload_ppt(self, name: str, raw: bytes):
        slides = parse_pptx(raw)
        with self.lock:
            _PPT.update({"name": safe_name(os.path.splitext(name or "课堂PPT")[0], "课堂PPT") + ".pptx", "slides": slides, "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            self.analysis = None
            self.ai_review = ""
            self.rev += 1
            self._persist()
            return self.snapshot()

    def import_text(self, text: str, source_name: str = "粘贴文字", teacher: str = "", topic: str = ""):
        """把手动粘贴或文件读取的逐字稿转成当前会话，后续分析、改稿、导出走同一条路。"""
        segs = parse_import_script(text)
        with self.lock:
            if self.status in ("listening", "finishing"):
                raise RuntimeError("正在录音转写，请先结束并保存，再导入文字")
            now = datetime.now()
            # 上一节已完成/出错的课：新导入视为新会话，清掉旧PPT；初始待机时预上传的PPT保留。
            if self.status in ("finished", "error"):
                _PPT.update({"name": "", "slides": [], "uploaded_at": ""})
            self.session_id += 1
            self.status = "finished"
            self.error = ""
            self.import_source = (source_name or "粘贴文字")[:120]
            self.teacher = (teacher or "").strip()[:60]
            self.topic = (topic or "").strip()[:100]
            if not self.topic:
                stem = os.path.splitext(self.import_source)[0]
                if stem and stem not in ("粘贴文字", "剪贴板文字"):
                    self.topic = stem[:100]
            self.started_at = now.strftime("%Y-%m-%d %H:%M:%S")
            self.ended_at = self.started_at
            self.active_started = None
            self.elapsed_accum = max((float(s.get("end", 0)) for s in segs), default=0.0)
            self.segments = segs
            self.analysis = None
            self.ai_review = ""
            self.level = 0.0
            self.capture = None
            self.worker = None
            self.audio_q = None
            self.rev += 1
            filename = f"{now.strftime('%Y%m%d-%H%M%S')}_{safe_name(self.teacher, '未填授课人')}_{safe_name(self.topic, '导入逐字稿')}.md"
            self.record_file = str(RECORD_DIR / filename)
            self._persist()
            return self.snapshot()

    def make_ai_review(self, confirm_desensitized: bool):
        if not confirm_desensitized:
            raise RuntimeError("请先确认逐字稿和PPT文字已脱敏，再调用外部AI")
        with self.lock:
            if self.status in ("listening", "finishing"):
                raise RuntimeError("请先结束并保存当前转写")
            if not self.segments:
                raise RuntimeError("还没有可交给AI的逐字稿")
            snap = self.snapshot(); offline = self.analysis
        system, user = build_ai_messages(snap, offline)
        # deepseek-flash 响应更快；仍留足整篇改稿的超时余量。
        result = call_deepseek(system, user, max_tokens=8192, timeout=480)
        with self.lock:
            self.ai_review = result
            self.rev += 1
        self._persist()
        return self.snapshot()

    def _persist(self):
        snap = self.snapshot()
        path = snap["record_file"]
        if not path:
            return
        try:
            lines = [
                "# 批课实时转写记录", "",
                f"- 授课人：{snap['teacher'] or '未填写'}",
                f"- 课题：{snap['topic'] or '未填写'}",
                f"- 来源：{snap['import_source'] or '麦克风实时转写'}",
                f"- 开始时间：{snap['started_at']}",
            ]
            if snap["ended_at"]:
                lines.append(f"- 结束时间：{snap['ended_at']}")
            lines += [
                f"- 记录时长：{fmt_clock(snap['elapsed']) if snap['elapsed'] > 0 else '未提供（导入文字）'}",
                f"- 转写字数：{snap['word_count']} 字",
                ("- 文字来源：手动粘贴或文件导入" if snap.get("import_source") else "- 转写方式：SenseVoice int8 · 本机离线识别"), "",
                ("> 导入稿可能含同音字、漏字或标点误差，请结合课堂实际核对。" if snap.get("import_source") else "> 自动转写可能有同音字、漏字或标点误差，请结合课堂实际核对。"), "",
                "## 转写正文", "",
            ]
            if snap["segments"]:
                for seg in snap["segments"]:
                    lines.append(f"**[{seg.get('time_label') or fmt_clock(seg['start'])}]** {seg['text']}")
                    lines.append("")
            else:
                lines += ["（暂无识别内容）", ""]
            report = snap.get("analysis")
            if report:
                lines += ["---", "", "## 离线初评建议（本机规则生成，仅供导师参考）", "", report["summary"], ""]
                if report.get("ppt_review"):
                    pr = report["ppt_review"]
                    lines += [f"### PPT逐页对照（{_PPT.get('name','')}）", "", pr["note"], "", f"较明确呼应 {pr['aligned_count']} 页，弱呼应 {pr['weak_count']} 页，未直接匹配 {pr['unmatched_count']} 页。", ""]
                    for sl in pr["slides"]:
                        mark = "较明确" if sl["status"] == "aligned" else ("弱呼应" if sl["status"] == "weak" else "未直接匹配")
                        lines.append(f"- **第{sl['number']}页《{sl['title']}》**：{mark}（{sl['matched_count']}段" + (f"，首次 {sl['first_time']}" if sl['first_time'] else "") + "）")
                    lines.append("")
                lines += ["### 优点", ""]
                for item in report["strengths"]:
                    lines.append(f"- **{item['title']}**：{item['detail']}")
                    for quote in item.get("evidence", []): lines.append(f"  - 原句：{quote}")
                lines += ["", "### 缺点", ""]
                if report["cautions"]:
                    for item in report["cautions"]:
                        lines.append(f"- **{item['title']}**：{item['detail']}")
                        for quote in item.get("evidence", []): lines.append(f"  - 原句：{quote}")
                else:
                    lines.append("- 本次规则扫描没有发现明显风险信号；仍请导师结合现场判断。")
                lines += ["", "### 下一轮具体怎么改", ""]
                for i, item in enumerate(report["actions"], 1): lines.append(f"{i}. **{item['title']}**：{item['detail']}")
                lines += ["", "### 六维观察线索", ""]
                for d in report["dimensions"]:
                    lines.append(f"- **{d['name']}**：{d['observation']} 建议：{d['suggestion']}")
                lines += ["", "### 使用边界", ""]
                for x in report["limits"]: lines.append(f"- {x}")
                lines.append("")
            if snap.get("ai_review"):
                lines += ["---", "", "## AI深评与逐字稿优化（DeepSeek生成，仅供导师核对）", "", snap["ai_review"], ""]
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(lines))
            os.replace(tmp, path)
        except Exception as exc:  # noqa: BLE001
            print("[批课转写] 保存记录失败：", exc, flush=True)


engine = RealtimeASR()


# ========================================================================
# 本机 Web 服务（只监听 127.0.0.1）
# ========================================================================
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from pydantic import BaseModel  # noqa: E402

app = FastAPI(title="批课实时转写", docs_url=None, redoc_url=None)


class StartBody(BaseModel):
    teacher: str = ""
    topic: str = ""
    device_id: int = 0


class EditBody(BaseModel):
    text: str = ""


class AIBody(BaseModel):
    confirm_desensitized: bool = False


class ImportTextBody(BaseModel):
    text: str = ""
    source_name: str = "粘贴文字"
    teacher: str = ""
    topic: str = ""


NO_CACHE = {"Cache-Control": "no-store, no-cache, must-revalidate"}


@app.get("/")
def index():
    return FileResponse(str(UI_PATH), media_type="text/html; charset=utf-8", headers=NO_CACHE)


@app.get("/api/state")
def api_state():
    resp = JSONResponse(engine.snapshot(), headers=NO_CACHE)
    return resp


@app.post("/api/start")
def api_start(body: StartBody):
    try:
        return JSONResponse(engine.start(body.teacher, body.topic, int(body.device_id)), headers=NO_CACHE)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/api/stop")
def api_stop():
    return JSONResponse(engine.stop(), headers=NO_CACHE)


@app.post("/api/segment/{seg_id}")
def api_edit(seg_id: int, body: EditBody):
    try:
        return JSONResponse(engine.edit_segment(seg_id, body.text), headers=NO_CACHE)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/analyze")
def api_analyze():
    try:
        return JSONResponse(engine.analyze(), headers=NO_CACHE)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/api/ppt")
async def api_upload_ppt(request: Request):
    raw = await request.body()
    name = urllib.parse.unquote(request.headers.get("x-filename", "课堂PPT.pptx"))
    try:
        return JSONResponse(engine.upload_ppt(name, raw), headers=NO_CACHE)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/import_text")
def api_import_text(body: ImportTextBody):
    try:
        return JSONResponse(engine.import_text(body.text, body.source_name, body.teacher, body.topic), headers=NO_CACHE)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/import_file")
async def api_import_file(request: Request):
    raw = await request.body()
    name = urllib.parse.unquote(request.headers.get("x-filename", "逐字稿.txt"))
    try:
        text = decode_import_file(name, raw)
        return JSONResponse(engine.import_text(text, "导入文件：" + os.path.basename(name), request.query_params.get("teacher", ""), request.query_params.get("topic", "")), headers=NO_CACHE)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/ai_review")
def api_ai_review(body: AIBody):
    try:
        return JSONResponse(engine.make_ai_review(bool(body.confirm_desensitized)), headers=NO_CACHE)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=409, detail=str(exc))


@app.get("/api/health")
def api_health():
    return {"ok": True, "model": dict(_MODEL_STATE), "ai": {"configured": bool(os.environ.get("DEEPSEEK_API_KEY", "").strip()), "model": AI_MODEL}, "records_dir": str(RECORD_DIR)}


if __name__ == "__main__":
    import uvicorn

    print("=" * 56)
    print("  批课实时转写 · 本机离线版")
    print(f"  http://{HOST}:{PORT}")
    print(f"  记录文件夹：{RECORD_DIR}")
    print("  这个窗口不要关；按 Ctrl+C 可停止服务。")
    print("=" * 56)
    # 后台暖机：网页先打开，模型几秒后自动就绪，不让人对着空白等。
    threading.Thread(target=warmup, name="model-warmup", daemon=True).start()
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning", access_log=False)
