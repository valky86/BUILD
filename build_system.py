"""BUILD 增强自动流程(规划驱动版): 骨架规划 + 运行时自适应 + MiniMax H3 生成 + 尾帧审核 + 动态段数 + 拼接。
每段: 随机 seed 提交 → 目录监控等视频 → 提取尾帧 → 审核器只审尾帧(契约达成度 + 详细状态描述)
  → planner.adapt 基于尾帧实际状态决策下一段(continue/enrich/finish, 零重试) → 动态追加段直到 finish。
断点续传: state.json 记录每段审核结果与决策, 已完成的段自动跳过。
"""
import json
import atexit
import os
import pathlib
import random
import re
import shutil
import sys
import time
from datetime import datetime

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import chain_build as cb
import merger
import planner as pl
from reviewer import Reviewer

BASE = cb.BASE
STATE_FILE = BASE / "state.json"

atexit.register(cb.clear_active_prompt)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_state() -> dict:
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if (data.get("schema") == 2 and data.get("segments") and
                all(s.get("prompt_id") for s in data["segments"])):
            return data
        log("旧版或无 prompt_id 的 state.json 已忽略, 从第 1 段重新开始")
    return {"schema": 2, "segments": [], "completed": False}


def cleanup_legacy():
    """全新启动(无有效 state)时自动清理旧命名产物: last_frame_*.png / review_frames/ / 旧 state.json,
    防止旧链路的首帧污染新链路的起点。"""
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
        segments = state.get("segments", [])
        if state.get("schema") == 2 and segments and all(s.get("prompt_id") for s in segments):
            return
    except Exception:
        state = {}
    removed = 0
    for p in BASE.glob("last_frame_*.png"):
        p.unlink()
        removed += 1
    rdir = BASE / "review_frames"
    if rdir.is_dir():
        shutil.rmtree(rdir, ignore_errors=True)
        removed += 1
    if STATE_FILE.exists():
        STATE_FILE.unlink()
        removed += 1
    legacy = BASE / ".legacy" / datetime.now().strftime("%Y%m%d_%H%M%S")
    motion_files = list(BASE.glob("MOTION*"))
    if motion_files:
        legacy.mkdir(parents=True, exist_ok=True)
        for item in motion_files:
            shutil.move(str(item), str(legacy / item.name))
        removed += len(motion_files)
        log(f"已隔离旧 MOTION 输出 {len(motion_files)} 项 -> {legacy.name}")
    if removed:
        log(f"已自动清理旧链路残留 {removed} 项 (last_frame_*/review_frames/state.json)")


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def fix_output_prefix():
    wf_path = BASE / "workflow.json"
    workflow = json.loads(wf_path.read_text(encoding="utf-8"))
    old = workflow.get("96", {}).get("inputs", {}).get("filename_prefix")
    prefix = cb.fix_output_prefix(workflow)
    if prefix and prefix != old:
        wf_path.write_text(json.dumps(workflow, ensure_ascii=True, indent=2), encoding="utf-8")
        log(f"auto-fix output prefix: {old} -> {prefix}")


def main():
    prompts = cb.load_prompts()
    meta = cb.load_plan_meta()
    strategy = meta["STRATEGY"]
    category = meta["CATEGORY"]
    theme = meta["THEME"]
    target_desc = cb.load_image_analysis()
    total_skeleton = len(prompts)
    manual_from = max(1, int(os.getenv("BUILD_FROM", "0") or 0))
    manual_mode = os.getenv("MANUAL_MODE", "0") == "1"
    max_segments = total_skeleton if manual_mode else min(total_skeleton + 3, 12)
    cb.ensure_first_frame()
    fix_output_prefix()
    cleanup_legacy()
    reviewer = Reviewer(BASE)
    if not reviewer.available:
        log("审核器未配置 API key(.env), 尾帧描述为空, adapt 将依赖骨架与历史")
    else:
        log(f"审核器就绪: {reviewer.models}")
    planner_model = pl.PLANNER_MODEL if pl.PLANNER_MODEL in reviewer.models else reviewer.models[0]
    if reviewer.available and not reviewer.ping(planner_model):
        sys.exit("API 预检失败: 全部 key 无法调用规划模型, 请检查 .env 后重跑")

    state = load_state()
    if manual_mode:
        state["completed"] = False
        kept = []
        for s in state.get("segments", []):
            if s["i"] < manual_from:
                kept.append(s)
            else:
                for name in (s.get("video", ""), s.get("tail", ""), s.get("frame", "")):
                    if name:
                        (BASE / name).unlink(missing_ok=True)
        state["schema"] = 2
        state["segments"] = kept
        save_state(state)
    segs = state["segments"]
    segs = [s for s in segs if not s["video"].endswith("-audio.mp4") and (BASE / s["video"]).exists() and
            (BASE / f"{pathlib.Path(s['video']).stem}_tail.png").exists()]
    video_paths = [BASE / s["video"] for s in segs]
    i = len(segs) + 1
    if i == 1 and not segs:
        log(f"plan 骨架 {total_skeleton} 段, 动态上限 {max_segments} 段, 策略={strategy}, 主题={theme}")
    else:
        log(f"resume from MOTION {i}, {len(segs)} segments done")

    while i <= max_segments:
        if (BASE / ".pause").exists():
            log(f"检测到 .pause, 本段尚未提交, 保存状态退出 (已完成 {len(segs)} 段)")
            break
        skeleton_prompt = prompts.get(i)
        if manual_mode:
            prompt = prompts.get(i, "")
            decision = "manual"
            rationale = "manual prompt replacement"
            title = ""
        elif i == 1:
            prompt = skeleton_prompt
            decision = "skeleton"
            rationale = "first segment from skeleton"
            title = ""
        else:
            prev = segs[-1]
            prev_review = prev["review"]
            budget_left = max_segments - i
            target_contract = ""
            m = re.search(r"\[END FRAME\][^\n]*", prompts[max(prompts)], re.I)
            if m:
                target_contract = m.group(0)
            prompt, decision, title, rationale = pl.adapt_next(
                reviewer, planner_model, strategy, category, theme,
                target_desc + (f"\nFINAL CONTRACT: {target_contract}" if target_contract else ""),
                segs, prev_review, skeleton_prompt, budget_left, i)
            log(f"MOTION {i} adapt: {decision} | {rationale}")

        src = BASE / "first.png" if i == 1 else BASE / f"{pathlib.Path(segs[-1]['video']).stem}_tail.png"
        if not src.exists():
            sys.exit(f"missing start frame: {src}")
        workflow = json.loads((BASE / "workflow.json").read_text(encoding="utf-8"))
        frame_name = f"build_first_{i}.png"
        frame_path = BASE / frame_name
        shutil.copy2(src, frame_path)
        workflow["6"]["inputs"]["value"] = re.sub(r"^\[[A-Z ]+\]\s*", "", prompt, flags=re.M)
        workflow["160"]["inputs"]["image"] = f"BUILD/{BASE.name}/{frame_name} [output]"
        workflow["92"]["inputs"]["noise_seed"] = random.randint(0, 2**63 - 1)
        base_prefix = workflow["96"]["inputs"]["filename_prefix"].removesuffix("/MOTION") + "/MOTION"
        # Keep one project-level prefix. ComfyUI's own counter supplies _00001,
        # _00002, while prompt history binds the result to this segment.
        workflow["96"]["inputs"]["filename_prefix"] = base_prefix
        t0 = time.time()
        log(f"MOTION {i}/{max_segments} ({decision}) submitting ...")
        try:
            prompt_id = cb.api_post("/prompt", {"prompt": workflow, "client_id": cb.CLIENT_ID})["prompt_id"]
            cb.write_active_prompt(prompt_id, i)
        except Exception as e:
            sys.exit(f"submit failed: {e}")
        log(f"prompt_id={prompt_id}, monitoring output dir ...")
        try:
            result = cb.watch_for_video(i, prompt_id, t0, max_segments)
            video = result["video"]
        except cb.PauseRequested as e:
            log(f"{e}; 当前段视频不记录, 状态已保留, 下次启动断点续传")
            break

        ref = BASE / "product.png"
        is_final = decision == "finish"
        review = reviewer.audit_tail(video, prompt, strategy, is_final=is_final,
                                     ref_image=ref if ref.exists() else None)
        if review.get("degraded"):
            log(f"MOTION {i} audit DEGRADED: {review['issues']}")
        elif review.get("status_desc"):
            log(f"MOTION {i} tail: {review['status_desc'][:90].replace(chr(10), ' ')} ...")
        tail_png = BASE / f"{video.stem}_tail.png"
        if not cb.extract_last_frame(video, tail_png):
            sys.exit(f"MOTION {i} 尾帧提取失败: {video.name} -> {tail_png.name}, 链条无法续接")
        segs.append({"i": i, "prompt_id": prompt_id, "video": video.name,
                     "audio_video": result.get("audio_video").name if result.get("audio_video") else None,
                     "motion_stem": result["stem"], "tail": tail_png.name,
                     "frame": frame_name, "prompt": prompt,
                     "decision": decision, "title": title, "rationale": rationale,
                     "review": review})
        state["segments"] = segs
        save_state(state)
        video_paths.append(video)
        if not manual_mode and decision == "finish":
            log(f"MOTION {i} FINISH segment done, chain complete")
            break
        i += 1

    cb.clear_active_prompt()

    if len(video_paths) >= 1:
        final = BASE / "final_output.mp4"
        log(f"merging {len(video_paths)} segments -> {final.name} ...")
        merger.merge(video_paths, final)
        state["completed"] = True
        save_state(state)
        log(f"ALL {len(video_paths)} MOTIONS COMPLETED, final video: {final}")
    else:
        log("no segments produced, skip merge")


if __name__ == "__main__":
    main()
