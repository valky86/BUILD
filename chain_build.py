"""BUILD 基础工具库: plan.txt 解析/首帧保障/输出前缀修复/API 提交/视频监控/尾帧提取。
自动流程请运行 build_system.py(骨架+adapt+尾帧审核+动态段数+合并)。"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import imageio_ffmpeg

BASE = pathlib.Path(__file__).resolve().parent
OUTPUT = BASE.parents[1]  # ComfyUI/output


def _env_value(key: str) -> str:
    env = {}
    p = BASE / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    return os.getenv(key) or env.get(key, "")


def _output_roots() -> list[pathlib.Path]:
    """输出根目录: 项目自身所在的 ComfyUI/output, 可由项目 .env 覆盖。"""
    outs = [OUTPUT]
    custom = _env_value("COMFYUI_OUTPUT_DIR")
    if custom:
        outs.insert(0, pathlib.Path(custom))
    return outs


_OUTPUT_ROOTS = _output_roots()
API = "http://127.0.0.1:8188"
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
CLIENT_ID = "build_chain"
WATCH_INTERVAL = 60
ROUND_TIMEOUT = 45 * 60


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_prompts():
    text = (BASE / "plan.txt").read_text(encoding="utf-8")
    parts = re.split(r"^MOTION PROMPT (\d+)[^\n]*\n", text, flags=re.M)
    prompts = {int(parts[i]): parts[i + 1].strip() for i in range(1, len(parts), 2)}
    if not prompts:
        sys.exit("no MOTION PROMPT section found in plan.txt")
    return prompts


def load_plan_meta() -> dict:
    """解析 plan.txt 头部元数据(INPUT MODE/STRATEGY/CATEGORY/THEME), 缺失时返回默认值"""
    meta = {"INPUT MODE": "text", "STRATEGY": "logic1", "CATEGORY": "", "THEME": ""}
    text = (BASE / "plan.txt").read_text(encoding="utf-8")
    for line in text.splitlines()[:10]:
        if ":" in line:
            k, _, v = line.partition(":")
            if k.strip() in meta:
                meta[k.strip()] = v.strip()
    return meta


def load_image_analysis() -> str:
    """解析 plan.txt 头部的 IMAGE ANALYSIS 块(目标成品/起点图解读), 无则返回空"""
    text = (BASE / "plan.txt").read_text(encoding="utf-8")
    m = re.search(r"IMAGE ANALYSIS:\n(.*?)(?=\nMOTION PROMPT)", text, re.S)
    return m.group(1).strip() if m else ""


def ensure_first_frame():
    """首帧兜底: 用户未提供 first.png 时自动生成纯黑 1920x1088 作为起点。
    黑帧语义 = 空场景, 由第一段的 HAND ACTION 让人手入画放置具体物品。"""
    p = BASE / "first.png"
    if p.exists():
        return p
    from PIL import Image
    Image.new("RGB", (1920, 1088), (0, 0, 0)).save(p)
    log(f"first.png 不存在, 已自动生成纯黑首帧(1920x1088): {p}")
    return p


def fix_output_prefix(workflow):
    """修正 VHS 输出前缀: 使视频落到 <output根>/BUILD/<项目>/MOTION_r*_*.mp4。
    优先使用 .env 的 COMFYUI_OUTPUT_DIR, 否则便携版 <portable>/ComfyUI/output;
    再否则沿父目录找名为 output 的目录; 找不到返回 None(保持模板原前缀)。"""
    out = next((r for r in _OUTPUT_ROOTS if r.is_dir()), None)
    if out is None:
        return None
    prefix = str(BASE.relative_to(out)).replace("\\", "/") + "/MOTION"
    node = workflow.get("96")
    if node and node.get("class_type") == "VHS_VideoCombine":
        node["inputs"]["filename_prefix"] = prefix
    return prefix


VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".mkv"}


def _history_files(history: dict) -> list[pathlib.Path]:
    """从单个 prompt 的 history 输出中取 MOTION 视频文件。
    ComfyUI 可能把视频放在 gifs, images 或其他输出列表中, 不能假设只有一种字段。"""
    files = []
    for output in (history.get("outputs") or {}).values():
        if not isinstance(output, dict):
            continue
        for entries in output.values():
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                filename = str(item.get("filename", ""))
                if not filename.upper().startswith("MOTION"):
                    continue
                if pathlib.Path(filename).suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                if item.get("type") not in (None, "output"):
                    continue
                subfolder = str(item.get("subfolder", "")).replace("\\", "/").strip("/")
                for root in _OUTPUT_ROOTS:
                    candidate = root / subfolder / filename
                    candidate = candidate.resolve()
                    if candidate.parent == BASE.resolve() and candidate.exists() and candidate.is_file():
                        files.append(candidate)
    return list(dict.fromkeys(files))


def _group_video_versions(files: list[pathlib.Path]) -> list[dict]:
    """把 MOTION_x.mp4 与 MOTION_x-audio.mp4 归并为同一个生成结果。"""
    groups = {}
    for path in files:
        stem = path.stem.removesuffix("-audio")
        group = groups.setdefault(stem, {"stem": stem, "video": None, "audio_video": None})
        if path.stem.endswith("-audio"):
            group["audio_video"] = path
        else:
            group["video"] = path
    return list(groups.values())


def write_active_prompt(prompt_id: str, segment: int):
    (BASE / ".active_prompt.json").write_text(
        json.dumps({"prompt_id": prompt_id, "segment": segment}, ensure_ascii=False),
        encoding="utf-8",
    )


def clear_active_prompt():
    (BASE / ".active_prompt.json").unlink(missing_ok=True)


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def api_post(path, payload, retries=5):
    data = json.dumps(payload).encode()
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(API + path, data=data,
                                         headers={"Content-Type": "application/json"})
            with _opener().open(req, timeout=60) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code in (502, 503, 504) and attempt < retries:
                log(f"server busy ({e.code}: {body}), retry {attempt}/{retries} in 30s ...")
                time.sleep(30)
                continue
            raise
        except (urllib.error.URLError, OSError) as e:
            if attempt < retries:
                log(f"connection error ({e}), retry {attempt}/{retries} in 30s ...")
                time.sleep(30)
                continue
            raise


def api_get(path):
    req = urllib.request.Request(API + path)
    with _opener().open(req, timeout=60) as resp:
        return json.loads(resp.read())


def extract_last_frame(mp4, png):
    return subprocess.run([FFMPEG, "-y", "-sseof", "-0.1", "-i", str(mp4),
                           "-frames:v", "1", "-q:v", "2", str(png)],
                          capture_output=True).returncode == 0


def _watch_roots() -> list[pathlib.Path]:
    """视频与项目文件在同一目录, 保留候选 output 根兼容自定义输出路径。"""
    roots = [BASE]
    rel = str(BASE.relative_to(OUTPUT)).replace("\\", "/")
    for out in _OUTPUT_ROOTS:
        if out.is_dir():
            roots.append(out / rel)
    return roots


def watch_for_video(round_no, prompt_id, since, total):
    """只等待当前 prompt_id 的 history 输出, 再按 MOTION stem 归并音视频版本。
    目录扫描只作为 history 已返回但文件尚未完成写入时的等待, 不再用全目录猜测归属。"""
    t0 = time.time()
    last_log = t0
    while time.time() - t0 < ROUND_TIMEOUT:
        if (BASE / ".pause").exists():
            raise PauseRequested(f"MOTION {round_no} paused by request")
        try:
            hist = api_get(f"/history/{prompt_id}")
        except Exception:
            hist = {}
        current = hist.get(prompt_id)
        if current:
            st = current.get("status", {})
            if st.get("status") == "error":
                raise RuntimeError(f"MOTION {round_no} generation failed: {st.get('messages', [])}")
            groups = _group_video_versions(_history_files(current))
            if groups:
                # The current prompt may expose pure video, audio-video, or both.
                # Prefer pure video for chaining, but accept audio-only workflows.
                group = sorted(groups, key=lambda item: item["stem"])[-1]
                video = group["video"] or group["audio_video"]
                audio_video = group["audio_video"]
                if video.stat().st_size > 0 and video.stat().st_mtime >= since:
                    log(f"MOTION {round_no}/{total} history={prompt_id} stem={group['stem']} "
                        f"video={video.name} audio={audio_video.name if audio_video else 'none'}")
                    return {"video": video, "audio_video": audio_video, "stem": group["stem"]}
        now = time.time()
        if now - last_log > 300:
            last_log = now
            log(f"waiting for video ... {int((now - t0) / 60)} min elapsed (round {round_no})")
        time.sleep(WATCH_INTERVAL)
    raise TimeoutError(f"MOTION {round_no} timeout after {ROUND_TIMEOUT // 60} min, no new video found")


class PauseRequested(Exception):
    """暂停请求: build_system 捕获后保存 state 并优雅退出"""
