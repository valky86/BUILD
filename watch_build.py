"""手动监控模式:用户在 ComfyUI 界面手动选择提示词并运行工作流,
脚本每 30 秒监控 output/BUILD 新增视频,检测到即提取尾帧并自动准备下一轮首帧图。"""
import json
import pathlib
import re
import shutil
import subprocess
import sys
import time

import imageio_ffmpeg

BASE = pathlib.Path(__file__).resolve().parent
INPUT = next((p / "input" for p in BASE.parents if (p / "input").is_dir()), BASE.parents[1] / "input")
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
WATCH_INTERVAL = 30


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_prompts():
    text = (BASE / "plan.txt").read_text(encoding="utf-8")
    parts = re.split(r"^MOTION PROMPT (\d+)[^\n]*\n", text, flags=re.M)
    prompts = {int(parts[i]): parts[i + 1].strip() for i in range(1, len(parts), 2)}
    if not prompts:
        sys.exit("no MOTION PROMPT section found in plan.txt")
    return prompts


def extract_last_frame(mp4, png):
    return subprocess.run([FFMPEG, "-y", "-sseof", "-0.1", "-i", str(mp4),
                           "-frames:v", "1", "-q:v", "2", str(png)],
                          capture_output=True).returncode == 0


def prepare_first_frame(round_no):
    src = BASE / ("first.png" if round_no == 1 else f"last_frame_{round_no - 1}.png")
    if not src.exists():
        sys.exit(f"missing start frame source: {src}")
    dst = INPUT / f"build_first_{round_no}.png"
    shutil.copy2(src, dst)
    return dst.name


def ask_round(total):
    done = sum((BASE / f"last_frame_{i}.png").exists() for i in range(1, total + 1))
    if done >= total:
        print(f"检测到 {total} 轮全部完成。如需重跑,请删除本文件夹内所有 last_frame_*.png 后重新运行。")
        sys.exit(0)
    default = done + 1
    try:
        ans = input(f"检测到已完成 {done} 轮, 当前监控轮次 [{default}]: ").strip()
    except EOFError:
        ans = ""
    if ans:
        round_no = int(ans)
        if not 1 <= round_no <= total:
            sys.exit(f"轮次必须在 1-{total} 之间")
    else:
        round_no = default
    return round_no


def check_output_prefix():
    wf_path = BASE / "workflow.json"
    if not wf_path.exists():
        return
    wf = json.loads(wf_path.read_text(encoding="utf-8"))
    prefix = wf.get("96", {}).get("inputs", {}).get("filename_prefix", "")
    out = next((p for p in BASE.parents if p.name == "output"), None)
    if out is None:
        return
    rel = str(BASE.relative_to(out)).replace("\\", "/") + "/MOTION"
    if prefix != rel:
        log(f"WARNING: workflow.json 输出前缀({prefix})与本目录({rel})不一致,"
            f"视频不会出现在本目录。请先运行 chain_build.py 自动修复。")


def announce(round_no, prompts):
    total = len(prompts)
    log(f"请在 ComfyUI 中手动运行工作流 -> MOTION {round_no}/{total}")
    log(f"  首帧图选择: input\\{prepare_first_frame(round_no)}")
    log(f"  提示词: {prompts[round_no][:200]}... (完整文本见 plan.txt MOTION PROMPT {round_no})")


def _video_files():
    return [p for p in BASE.glob("MOTION*.mp4") if p.name.endswith(".mp4")
            and not p.name.endswith("-audio.mp4")]


def main():
    prompts = load_prompts()
    total = len(prompts)
    check_output_prefix()
    round_no = ask_round(total)
    processed = {p for p in _video_files()}
    recent = [p for p in _video_files()
              if p not in processed and p.stat().st_mtime > time.time() - 7200
              and not (BASE / f"last_frame_{round_no}.png").exists()]
    for mp4 in recent:
        png = BASE / f"last_frame_{round_no}.png"
        if extract_last_frame(mp4, png):
            log(f"处理启动前已完成的视频: {mp4.name} -> {png.name}")
            round_no += 1
            if round_no > total:
                log(f"ALL {total} MOTIONS COMPLETED")
                return
    processed = {p for p in _video_files()}
    announce(round_no, prompts)
    while True:
        time.sleep(WATCH_INTERVAL)
        for mp4 in sorted(_video_files(), key=lambda p: p.stat().st_mtime):
            if mp4 in processed:
                continue
            processed.add(mp4)
            png = BASE / f"last_frame_{round_no}.png"
            if not extract_last_frame(mp4, png):
                processed.discard(mp4)
                log(f"提取尾帧失败(文件可能未写完): {mp4.name}, 继续等待")
                continue
            log(f"MOTION {round_no}/{total} 完成: {mp4.name} -> {png.name}")
            round_no += 1
            if round_no > total:
                log(f"ALL {total} MOTIONS COMPLETED")
                return
            announce(round_no, prompts)


if __name__ == "__main__":
    main()
