"""BUILD 前端后端 (FastAPI, 默认端口 8189)。
项目 = ComfyUI/output/BUILD 下子目录, 所有项目文件放在同一目录。
模块: 项目管理 / 规划工作台(需求分类+澄清问答+骨架生成+逐节编辑) /
      运行控制台(启动/暂停/停止/恢复 + SSE 实时日志) / 成品库 / 设置(.env)。
规划为同步调用(1-3 分钟), 运行控制台通过子进程跑 build_system.py, 日志经 SSE 推流。
启动: python webui.py [--port 8189]
"""
import json
import hashlib
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from queue import Empty, Queue

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import merger
import planner

FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN:
    BASE = pathlib.Path(sys.executable).resolve().parent
else:
    BASE = pathlib.Path(__file__).resolve().parent
PORTABLE = BASE.parent


def _bundle_root() -> pathlib.Path:
    """PyInstaller 打包后资源目录 (_MEIPASS), 源码模式 = 项目根。"""
    if FROZEN:
        return pathlib.Path(getattr(sys, "_MEIPASS", BASE))
    return BASE


def _scripts_root() -> pathlib.Path:
    """子进程脚本副本源: 打包后位于 _MEIPASS/scripts, 否则项目根。"""
    if FROZEN:
        return _bundle_root() / "scripts"
    return BASE


WEB = _bundle_root() / "web"
PORT = 8189


def _spawn(script: pathlib.Path) -> list[str]:
    """子进程启动命令: 打包后由同一 exe 的 --build-child 分支执行脚本。"""
    if FROZEN:
        return [sys.executable, "--build-child", str(script)]
    return [sys.executable, str(script)]

app = FastAPI(title="BUILD Control", version="1.0")

# ---- 项目进程管理 ----------------------------------------------------------
BUILDERS: dict[str, dict] = {}  # name -> {"proc", "buf": deque, "subs": set[Queue]}


def _read_env_file(path: pathlib.Path) -> dict[str, str]:
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    return env


def output_root() -> pathlib.Path:
    """COMFYUI_OUTPUT_DIR 优先, 否则沿目录树上溯找名为 output 的目录, 最后回退便携版路径。"""
    value = _read_env_file(BASE / ".env").get("COMFYUI_OUTPUT_DIR", "").strip()
    if value:
        return pathlib.Path(value).expanduser().resolve()
    auto = _auto_out_dir()
    if auto:
        return pathlib.Path(auto)
    return PORTABLE / "ComfyUI" / "output"


def projects_root() -> pathlib.Path:
    return output_root() / "BUILD"


def _valid_name(name: str) -> bool:
    return bool(re.match(r"^[A-Za-z0-9_\-]+$", name))


def project_path(name: str, create_root: bool = False) -> pathlib.Path:
    if not _valid_name(name):
        raise HTTPException(400, "项目名仅允许字母/数字/下划线/连字符")
    root = projects_root()
    if create_root:
        root.mkdir(parents=True, exist_ok=True)
    p = (root / name).resolve()
    if not p.is_relative_to(root):
        raise HTTPException(400, "非法项目路径")
    return p


def is_project(p: pathlib.Path) -> bool:
    return p.is_dir() and (p / ".build_project").exists() or (
        p.is_dir() and ((p / "plan.txt").exists() or (p / "workflow.json").exists())
    )


def _sync_project_files(p: pathlib.Path):
    p.mkdir(parents=True, exist_ok=True)
    for f in ("build_system.py", "chain_build.py", "planner.py", "reviewer.py", "merger.py"):
        src = _scripts_root() / f
        if src.exists():
            shutil.copy2(src, p / f)
    env = BASE / ".env"
    if env.exists():
        shutil.copy2(env, p / ".env")


def _normalize_workflow(p: pathlib.Path) -> bool:
    """把模板工作流中的首帧和 VHS 输出路径绑定到当前项目。"""
    wf = p / "workflow.json"
    if not wf.exists() or wf.stat().st_size == 0:
        return False
    try:
        data = json.loads(wf.read_text(encoding="utf-8"))
        data["96"]["inputs"]["filename_prefix"] = f"BUILD/{p.name}/MOTION"
        data["160"]["inputs"]["image"] = f"BUILD/{p.name}/first.png [output]"
        wf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except (KeyError, TypeError, ValueError):
        return False


def _migrate_legacy_projects():
    """把旧 BUILD/<name> 项目移到 output/BUILD/<name>, 不覆盖同名新项目。"""
    root = projects_root()
    root.mkdir(parents=True, exist_ok=True)
    for old in list(BASE.iterdir()):
        if not (old.is_dir() and old.name != "web" and is_project(old)):
            continue
        target = root / old.name
        if target.exists():
            continue
        shutil.move(str(old), str(target))
        (target / ".build_project").write_text("migrated\n", encoding="utf-8")
        _sync_project_files(target)
        _normalize_workflow(target)


def get_project(name: str, require: bool = True) -> pathlib.Path:
    _migrate_legacy_projects()
    p = project_path(name)
    if require and not is_project(p):
        raise HTTPException(404, "project not found")
    return p


def builder(name: str) -> dict:
    if name not in BUILDERS:
        BUILDERS[name] = {"proc": None, "buf": deque(maxlen=600), "subs": set()}
    return BUILDERS[name]


def _read_proc(b: dict, proc: subprocess.Popen):
    for line in proc.stdout:
        line = line.rstrip("\n")
        b["buf"].append({"t": time.time(), "line": line})
        for q in list(b["subs"]):
            try:
                q.put(line)
            except Exception:
                pass


def _interrupt_project_prompt(p: pathlib.Path):
    active = p / ".active_prompt.json"
    if not active.exists():
        return
    try:
        prompt_id = json.loads(active.read_text(encoding="utf-8")).get("prompt_id")
        if not prompt_id:
            return
        for path, payload in (("/interrupt", {"prompt_id": prompt_id}),
                              ("/queue", {"delete": [prompt_id]})):
            req = urllib.request.Request(
                "http://127.0.0.1:8188" + path,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=5).close()
            except Exception:
                pass
    finally:
        active.unlink(missing_ok=True)


# ---- 模型 ------------------------------------------------------------------
class ThemeIn(BaseModel):
    theme: str


class PlanIn(BaseModel):
    theme: str
    segments: int | None = None
    strategy: str = "auto"
    category: str | None = None
    suggested_segments: int | None = None
    craft_flow: list | None = None
    answers: dict | None = None


class PlanSave(BaseModel):
    text: str


class RegenerateIn(BaseModel):
    n: int
    body: str


class SettingsIn(BaseModel):
    env: dict
    providers: list | None = None


class FetchModelsIn(BaseModel):
    base_url: str
    api_key: str


class RenameIn(BaseModel):
    new_name: str


class VolumeIn(BaseModel):
    volume: float


class ManualGenerateIn(BaseModel):
    n: int
    prompt: str


def _reviewer(p: pathlib.Path):
    r = planner.Reviewer(p)
    if not r.available:
        raise HTTPException(500, "未配置 API key(.env)")
    return r


def _planner_model(r) -> str:
    return planner.PLANNER_MODEL if planner.PLANNER_MODEL in r.models else r.models[0]


# ---- API: 项目 ------------------------------------------------------------
@app.get("/api/projects")
def list_projects():
    _migrate_legacy_projects()
    root = projects_root()
    return {"projects": [p.name for p in sorted(root.iterdir()) if is_project(p)]}


@app.post("/api/projects")
def create_project(name: str = Form(...)):
    clean = name.strip()
    if not _valid_name(clean):
        raise HTTPException(400, "项目名仅允许字母/数字/下划线/连字符")
    p = project_path(clean, create_root=True)
    if p.exists():
        raise HTTPException(409, "项目已存在")
    p.mkdir()
    _sync_project_files(p)
    (p / ".build_project").write_text("1\n", encoding="utf-8")
    wf = BASE / "workflow_default.json"
    if wf.exists() and wf.stat().st_size:
        shutil.copy2(wf, p / "workflow.json")
        _normalize_workflow(p)
    return {"ok": True, "name": p.name, "workflow_ready": (p / "workflow.json").exists()}


@app.patch("/api/projects/{name}")
def rename_project(name: str, req: RenameIn):
    p = get_project(name)
    new_name = req.new_name.strip()
    if not _valid_name(new_name):
        raise HTTPException(400, "项目名仅允许字母/数字/下划线/连字符")
    np_ = project_path(new_name, create_root=True)
    if np_ == p:
        return {"ok": True, "name": name}
    if np_.exists():
        raise HTTPException(409, "目标名称已存在")
    if not is_project(p):
        raise HTTPException(404, "project not found")
    b = builder(name)
    if b["proc"] and b["proc"].poll() is None:
        raise HTTPException(409, "项目正在运行, 请先停止")
    p.rename(np_)
    _normalize_workflow(np_)
    if name in BUILDERS:
        BUILDERS[new_name] = BUILDERS.pop(name)
    return {"ok": True, "name": new_name}


@app.delete("/api/projects/{name}")
def delete_project(name: str):
    p = get_project(name)
    b = builder(name)
    if b["proc"] and b["proc"].poll() is None:
        raise HTTPException(409, "项目正在运行, 请先停止")
    shutil.rmtree(p)
    BUILDERS.pop(name, None)
    return {"ok": True}


@app.get("/api/projects/{name}")
def project_detail(name: str):
    p = get_project(name)
    detail = {"name": name, "has_plan": (p / "plan.txt").exists(),
              "has_first": (p / "first.png").exists(), "has_product": (p / "product.png").exists(),
              "has_workflow": (p / "workflow.json").exists() and (p / "workflow.json").stat().st_size > 0,
              "path": str(p), "output_root": str(output_root()), "completed": False}
    st = p / "state.json"
    if st.exists():
        data = json.loads(st.read_text(encoding="utf-8"))
        detail["completed"] = bool(data.get("completed"))
        detail["segments"] = [{"i": s["i"], "video": s["video"], "decision": s["decision"],
                               "title": s.get("title", ""), "rationale": s.get("rationale", "")[:120],
                               "status": s.get("review", {}).get("status_desc", "")[:160],
                               "prompt_id": s.get("prompt_id", ""), "prompt": s.get("prompt", ""),
                               "frame": s.get("frame", f"build_first_{s['i']}.png")}
                               for s in data.get("segments", [])]
    if detail["has_plan"]:
        prompts = planner.parse_plan((p / "plan.txt").read_text(encoding="utf-8"))
        for seg in detail.get("segments", []):
            if not seg["prompt"]:
                seg["prompt"] = prompts.get(seg["i"], "")
    segments = detail.get("segments", [])
    detail["manual_ready"] = bool(detail["completed"] and detail["has_plan"] and segments and
                                  all(s.get("prompt_id") for s in segments))
    return detail


def _meta_of(p: pathlib.Path) -> dict:
    meta = {"INPUT MODE": "text", "STRATEGY": "logic1", "CATEGORY": "", "THEME": ""}
    t = p / "plan.txt"
    if t.exists():
        for line in t.read_text(encoding="utf-8").splitlines()[:10]:
            if ":" in line:
                k, _, v = line.partition(":")
                if k.strip() in meta:
                    meta[k.strip()] = v.strip()
    return meta


def _analysis_of(p: pathlib.Path) -> str:
    t = p / "plan.txt"
    if t.exists():
        m = re.search(r"IMAGE ANALYSIS:\n(.*?)(?=\nMOTION PROMPT)", t.read_text(encoding="utf-8"), re.S)
        if m:
            return m.group(1).strip()
    return ""


def _workflow_config(p: pathlib.Path) -> tuple[dict, str, str]:
    wf_path = p / "workflow.json"
    if not wf_path.exists() or wf_path.stat().st_size == 0:
        raise HTTPException(400, "默认 workflow 为空, 请先在全局设置中上传 workflow 文件")
    try:
        workflow = json.loads(wf_path.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(400, f"workflow.json 不是合法 JSON: {e}")
    prefix = str(((workflow.get("96") or {}).get("inputs") or {}).get("filename_prefix", ""))
    expected = f"BUILD/{p.name}/MOTION"
    image = str(((workflow.get("160") or {}).get("inputs") or {}).get("image", ""))
    return workflow, prefix, image


def _validate_first_run(p: pathlib.Path):
    """首次生成强制确认项目目录、VHS 输出前缀和首帧输入路径一致。"""
    workflow, prefix, image = _workflow_config(p)
    expected = f"BUILD/{p.name}/MOTION"
    if prefix != expected:
        raise HTTPException(400, f"workflow 输出路径不一致: 当前={prefix or '(空)'}, 应为={expected}")
    expected_image = f"BUILD/{p.name}/first.png [output]"
    if image != expected_image:
        raise HTTPException(400, f"workflow 首帧输入不一致: 当前={image or '(空)'}, 应为={expected_image}")
    if not (p / "first.png").exists():
        from PIL import Image
        Image.new("RGB", (1920, 1088), (0, 0, 0)).save(p / "first.png")
    if not p.is_relative_to(output_root() / "BUILD"):
        raise HTTPException(400, "项目目录不在 COMFYUI output/BUILD 下")


def _has_started_state(p: pathlib.Path) -> bool:
    try:
        data = json.loads((p / "state.json").read_text(encoding="utf-8"))
        return bool(data.get("schema") == 2 and data.get("segments"))
    except Exception:
        return False


def _has_completed_state(p: pathlib.Path) -> bool:
    try:
        data = json.loads((p / "state.json").read_text(encoding="utf-8"))
        return bool(data.get("completed"))
    except Exception:
        return False


def _config_marker(p: pathlib.Path) -> pathlib.Path:
    return p / ".build_config.json"


def _workflow_signature(p: pathlib.Path) -> str:
    wf = p / "workflow.json"
    if not wf.exists():
        return ""
    return hashlib.sha256(wf.read_bytes()).hexdigest()


def _needs_config_validation(p: pathlib.Path) -> bool:
    marker = _config_marker(p)
    if not marker.exists():
        return True
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        return (data.get("output_root") != str(output_root()) or
                data.get("workflow_signature") != _workflow_signature(p))
    except Exception:
        return True


def _save_config_marker(p: pathlib.Path):
    _config_marker(p).write_text(json.dumps({
        "output_root": str(output_root()),
        "prefix": f"BUILD/{p.name}/MOTION",
        "image": f"BUILD/{p.name}/first.png [output]",
        "workflow_signature": _workflow_signature(p),
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def _parse_plan_verbose(text: str) -> list[dict]:
    """返回 [{n, title, sections: {小节名: 内容}, raw}]。"""
    segs, cur = [], None
    for line in text.splitlines():
        m = re.match(r"^MOTION PROMPT (\d+)\s*[—\-:]\s*(.*)$", line)
        if m:
            if cur:
                segs.append(cur)
            cur = {"n": int(m.group(1)), "title": m.group(2).strip() or f"Segment {m.group(1)}", "lines": []}
        elif cur is not None:
            cur["lines"].append(line)
    if cur:
        segs.append(cur)
    for s in segs:
        body = "\n".join(s.pop("lines")).strip()
        s["sections"] = {}
        for m in re.finditer(r"\[([A-Z ]+)\]", body):
            sec = m.group(1)
            nxt = re.search(r"\[[A-Z ]+\]", body[m.end():])
            end = m.end() + (nxt.start() if nxt else len(body) - m.end())
            s["sections"][sec] = body[m.start():end].strip()
        s["raw"] = body
    return segs


@app.get("/api/projects/{name}/plan")
def get_plan(name: str):
    p = get_project(name) / "plan.txt"
    if not p.exists():
        return {"meta": {}, "text": "", "segments": []}
    text = p.read_text(encoding="utf-8")
    return {"meta": _meta_of(p.parent), "text": text,
            "segments": _parse_plan_verbose(text)}


@app.put("/api/projects/{name}/plan")
def save_plan(name: str, req: PlanSave):
    p = get_project(name) / "plan.txt"
    if not p.exists():
        raise HTTPException(404, "project has no plan.txt")
    shutil.copy2(p, p.with_suffix(".bak"))
    p.write_text(req.text, encoding="utf-8")
    return {"ok": True}


def _replace_plan_prompt(p: pathlib.Path, n: int, prompt: str):
    plan = p / "plan.txt"
    text = plan.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"(^MOTION PROMPT {n}[^\n]*\n)(.*?)(?=^MOTION PROMPT \d+[^\n]*\n|\Z)",
        re.M | re.S,
    )
    match = pattern.search(text)
    if not match:
        raise HTTPException(400, f"MOTION PROMPT {n} 不存在")
    backup = plan.with_suffix(".bak")
    shutil.copy2(plan, backup)
    updated = text[:match.start()] + match.group(1) + prompt.strip() + "\n\n" + text[match.end():]
    plan.write_text(updated, encoding="utf-8")


@app.post("/api/projects/{name}/plan/regenerate")
def regenerate_segment(name: str, req: RegenerateIn):
    """只重写第 n 段: 以当前段+前后段为上下文调用规划模型, 返回新段文本(前端确认后 PUT 保存)。"""
    p = get_project(name)
    pt = p / "plan.txt"
    if not pt.exists():
        raise HTTPException(404, "project has no plan.txt")
    prompts = planner.parse_plan(pt.read_text(encoding="utf-8"))
    if req.n not in prompts:
        raise HTTPException(400, f"segment {req.n} not found")
    meta = _meta_of(p)
    user = (f"THEME: {meta['THEME']}\nSTRATEGY: {meta['STRATEGY']}\n\n"
            f"Rewrite ONLY MOTION PROMPT {req.n}, keep its STAGE TITLE and GOLDEN SEGMENT SKELETON "
            f"sections ([ANCHOR] [ACTIONS] [TOOLS] [VISIBILITY] [STYLE] [COMPLETION] [END FRAME]"
            f"{', [REVEAL]' if req.n == len(prompts) else ''}).\n"
            f"PREVIOUS SEGMENT (its end state is the starting state of this one):\n{prompts.get(req.n - 1, '')[:2000]}\n"
            f"CURRENT SEGMENT:\n{req.body[:2500]}\n"
            f"NEXT SEGMENT (for chain hand-off):\n{prompts.get(req.n + 1, '')[:1500]}\n"
            f"Output ONLY the rewritten segment text (MOTION PROMPT {req.n} — TITLE + sections).")
    r = _reviewer(p)
    text = planner._call(r, _planner_model(r),
                         [{"role": "system", "content": planner.PLANNER_SYSTEM},
                          {"role": "user", "content": user}], temperature=0.2)
    return {"ok": True, "n": req.n, "prompt": text.strip()}


@app.post("/api/projects/{name}/intake")
def intake(name: str, req: ThemeIn):
    p = get_project(name)
    r = _reviewer(p)
    d = planner.run_intake(r, _planner_model(r), req.theme, _analysis_of(p))
    if not d:
        raise HTTPException(500, "需求分类失败(输出无法解析)")
    d["suggested_segments"] = max(3, min(16, int(d.get("suggested_segments", 3))))
    return d


@app.post("/api/projects/{name}/plan")
def run_plan(name: str, req: PlanIn):
    p = get_project(name)
    _workflow_config(p)
    overrides = {}
    if req.category:
        overrides["category"] = req.category
    if req.suggested_segments:
        overrides["suggested_segments"] = req.suggested_segments
    if req.craft_flow:
        overrides["craft_flow"] = req.craft_flow
    image = None
    image_role = "auto"
    if (p / "product.png").exists():
        image, image_role = p / "product.png", "product"
    elif (p / "first.png").exists():
        image, image_role = p / "first.png", "first"
    result = planner.plan_project(p, req.theme, segments=req.segments, strategy=req.strategy,
                                  image=image, image_role=image_role,
                                  answers=req.answers, intake_overrides=overrides or None, yes=True)
    if not result["ok"]:
        raise HTTPException(500, result["error"])
    return result


@app.post("/api/projects/{name}/image")
async def upload_image(name: str, file: UploadFile = File(...), role: str = Form("auto")):
    p = get_project(name)
    tmp = p / f"_upload_{file.filename}"
    tmp.write_bytes(await file.read())
    if role not in ("first", "product"):
        r = _reviewer(p)
        mode, analysis = planner.analyze_image(r, tmp, "")
        role = "first" if mode == "first_image" else "product"
    else:
        analysis = ""
    dst = p / ("first.png" if role == "first" else "product.png")
    shutil.copy2(tmp, dst)
    tmp.unlink()
    if role == "product":
        from PIL import Image
        Image.new("RGB", (1920, 1088), (0, 0, 0)).save(p / "first.png")
    return {"ok": True, "role": role, "analysis": analysis}


@app.delete("/api/projects/{name}/image")
def reset_image(name: str):
    p = get_project(name)
    (p / "first.png").unlink(missing_ok=True)
    (p / "product.png").unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/projects/{name}/audio")
async def upload_audio(name: str, file: UploadFile = File(...)):
    """只保存背景音乐, 不即时合成。播放预览由前端实时混音, 保存视频时才合成。"""
    p = get_project(name)
    if not file.filename.lower().endswith((".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg")):
        raise HTTPException(400, "仅支持 mp3/wav/m4a/aac/flac/ogg")
    (p / "music.mp3").write_bytes(await file.read())
    return {"ok": True, "merged": False, "msg": "已上传, 播放预览实时生效, 保存视频时合成"}


@app.delete("/api/projects/{name}/audio")
def remove_audio(name: str):
    """移除背景音乐(预览即时静音, 不触发合成)。"""
    p = get_project(name)
    (p / "music.mp3").unlink(missing_ok=True)
    return {"ok": True, "merged": False, "msg": "已移除音乐, 预览即时生效"}


@app.post("/api/projects/{name}/audio/reset")
def reset_audio(name: str):
    """重置: 移除背景音乐、音量与起点偏移设置, 还原为分段原声状态。"""
    p = get_project(name)
    (p / "music.mp3").unlink(missing_ok=True)
    (p / "music_volume.txt").unlink(missing_ok=True)
    (p / "music_offset.txt").unlink(missing_ok=True)
    return {"ok": True, "merged": False, "msg": "已重置, 预览即时生效"}


# ---- API: 运行控制台 --------------------------------------------------------
@app.post("/api/projects/{name}/build/start")
def build_start(name: str):
    p = get_project(name)
    if _needs_config_validation(p):
        _validate_first_run(p)
        _save_config_marker(p)
    b = builder(name)
    if b["proc"] and b["proc"].poll() is None:
        return {"ok": True, "already_running": True}
    script = p / "build_system.py"
    if not script.exists():
        raise HTTPException(500, "项目缺少 build_system.py (请先同步脚本)")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(_spawn(script), cwd=str(p), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace")
    b["proc"] = proc
    threading.Thread(target=_read_proc, args=(b, proc), daemon=True).start()
    return {"ok": True}


@app.post("/api/projects/{name}/build/manual")
def build_manual(name: str, req: ManualGenerateIn):
    p = get_project(name)
    if not _has_completed_state(p):
        raise HTTPException(400, "项目尚未完成自动流程")
    if req.n < 1 or not req.prompt.strip():
        raise HTTPException(400, "镜头编号和 PROMPT 不能为空")
    _replace_plan_prompt(p, req.n, req.prompt)
    b = builder(name)
    if b["proc"] and b["proc"].poll() is None:
        raise HTTPException(409, "项目已有任务运行中")
    state_path = p / "state.json"
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            kept = []
            for segment in state.get("segments", []):
                if segment.get("i", 0) < req.n:
                    kept.append(segment)
                    continue
                for key in ("video", "audio_video", "tail", "frame"):
                    filename = segment.get(key)
                    if filename:
                        (p / filename).unlink(missing_ok=True)
            state["schema"] = 2
            state["segments"] = kept
            state["completed"] = False
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError, TypeError):
            raise HTTPException(400, "state.json 损坏, 不能执行手动重生成")
    for name_ in ("final_output.mp4", "_video_track.mp4", "_audio_track.m4a"):
        (p / name_).unlink(missing_ok=True)
    _interrupt_project_prompt(p)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", BUILD_FROM=str(req.n), MANUAL_MODE="1")
    proc = subprocess.Popen(_spawn(p / "build_system.py"), cwd=str(p), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace")
    b["proc"] = proc
    threading.Thread(target=_read_proc, args=(b, proc), daemon=True).start()
    return {"ok": True, "from": req.n}


@app.post("/api/projects/{name}/build/pause")
def build_pause(name: str):
    (get_project(name) / ".pause").write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    return {"ok": True}


@app.post("/api/projects/{name}/build/resume")
def build_resume(name: str):
    (get_project(name) / ".pause").unlink(missing_ok=True)
    return build_start(name)


@app.post("/api/projects/{name}/build/stop")
def build_stop(name: str):
    p = get_project(name)
    _interrupt_project_prompt(p)
    b = builder(name)
    if b["proc"] and b["proc"].poll() is None:
        b["proc"].terminate()
        try:
            b["proc"].wait(timeout=5)
        except subprocess.TimeoutExpired:
            b["proc"].kill()
    return {"ok": True}


@app.get("/api/projects/{name}/build/status")
def build_status(name: str):
    p = get_project(name)
    b = builder(name)
    running = bool(b["proc"] and b["proc"].poll() is None)
    return {"running": running, "paused": (p / ".pause").exists(),
            "last_lines": [x["line"] for x in list(b["buf"])[-12:]]}


@app.get("/api/projects/{name}/build/stream")
def build_stream(name: str):
    b = builder(name)

    def gen():
        q = Queue()
        b["subs"].add(q)
        try:
            for x in b["buf"]:
                q.put(x["line"])
            while True:
                try:
                    line = q.get(timeout=1)
                    yield f"data: {json.dumps({'line': line}, ensure_ascii=False)}\n\n"
                except Empty:
                    yield ": keep-alive\n\n"
        finally:
            b["subs"].discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


# ---- API: 成品库 -----------------------------------------------------------
def _natsort_key(name: str) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def _prefer_audio(v: pathlib.Path) -> pathlib.Path:
    """同段视频存在带音轨版本 (x-audio.mp4) 时优先用它。"""
    if not v.name.endswith("-audio.mp4"):
        au = v.parent / f"{v.stem}-audio.mp4"
        if au.exists():
            return au
    return v


def _pure_video(v: pathlib.Path) -> pathlib.Path:
    """保证返回无音轨的纯视频版本: x.mp4 已无音轨则直接复用, 否则提取 -video.mp4。"""
    if not v.name.endswith("-audio.mp4"):
        if not merger._probe(v)["audio"]:
            return v
        out = v.parent / f"{v.stem}-video.mp4"
        if not out.exists():
            import subprocess
            subprocess.run([merger.FFMPEG, "-y", "-i", str(v), "-an", "-c:v", "copy", str(out)],
                           capture_output=True)
        return out if out.exists() else v
    base = v.parent / v.name.replace("-audio.mp4", ".mp4")
    if base.exists() and not merger._probe(base)["audio"]:
        return base
    return _pure_video(_prefer_audio(v))


def _collect_sources(p: pathlib.Path) -> dict:
    """维护视频流/音频流两个列表:
    videos = 各段纯视频(无音轨, 用于拼接视频轨)
    audios = 各段带音轨版本或 None(用于提取原声轨)
    顺序同分段顺序。"""
    audios: list[pathlib.Path | None] = []
    st = p / "state.json"
    if st.exists():
        try:
            data = json.loads(st.read_text(encoding="utf-8"))
            state_segments = data.get("segments", [])
            if not all(s.get("prompt_id") for s in state_segments):
                state_segments = []
            for s in state_segments:
                v = p / s["video"]
                if not v.exists():
                    continue
                audios.append(_prefer_audio(v))
            if audios:
                return {"videos": [_pure_video(a) for a in audios], "audios": audios}
        except Exception:
            pass
    vids: list[pathlib.Path] = []
    seen = set()
    for v in sorted((v for v in p.glob("MOTION*.mp4") if v.name != "final_output.mp4"),
                    key=lambda v: _natsort_key(v.stem)):
        key = v.stem[:-6] if v.stem.endswith("-audio") else v.stem
        if key in seen:
            continue
        seen.add(key)
        vids.append(_prefer_audio(v))
    return {"videos": [_pure_video(a) for a in vids], "audios": vids}


def _music_volume(p: pathlib.Path) -> float:
    vf = p / "music_volume.txt"
    if vf.exists():
        try:
            return max(0.0, float(vf.read_text(encoding="utf-8").strip()))
        except ValueError:
            pass
    return 1.0


def _music_offset(p: pathlib.Path) -> float:
    """背景音乐起点偏移(秒): 音乐从第 N 秒开始铺入视频时间轴。"""
    of = p / "music_offset.txt"
    if of.exists():
        try:
            return max(0.0, float(of.read_text(encoding="utf-8").strip()))
        except ValueError:
            pass
    return 0.0


def _ensure_video_track(p: pathlib.Path) -> pathlib.Path | None:
    """视频轨缓存: 拼接纯视频一次, 之后调整音量/移除音频/换音乐都复用(不重编码视频)。
    源文件发生变化(新增/修改)时自动重建。"""
    srcs = _collect_sources(p)
    videos = srcs["videos"]
    if not videos:
        return None
    track = p / "_video_track.mp4"
    stale = (not track.exists()
             or max(v.stat().st_mtime for v in videos) > track.stat().st_mtime)
    if stale:
        try:
            merger.concat_video_only(videos, track)
        except Exception as e:
            return None
    return track if track.exists() else None


def _build_audio_track(p: pathlib.Path, srcs: dict, total_sec: float) -> pathlib.Path | None:
    """动态生成音频轨: music=背景音乐循环对齐时长+音量; original=分段原声拼接; 无则 None。"""
    music = p / "music.mp3"
    if music.exists():
        return merger.build_music_track(music, p / "_audio_track.m4a", total_sec,
                                        volume=_music_volume(p), offset=_music_offset(p))
    if any(a is not None for a in srcs["audios"]):
        return merger.build_original_track(srcs["audios"], p / "_audio_track.m4a")
    return None


def _try_merge(p: pathlib.Path) -> tuple[bool, str]:
    """合成成片: 视频轨(缓存) + 音频轨(动态) + 快速封装。视频部分不重复编码。"""
    srcs = _collect_sources(p)
    if not srcs["videos"]:
        return False, "尚无已完成分段"
    track = _ensure_video_track(p)
    if track is None:
        return False, "视频轨准备失败"
    atrack = _build_audio_track(p, srcs, merger.duration(track))
    try:
        merger.mux(track, atrack, p / "final_output.mp4")
        return True, ""
    except Exception as e:
        return False, f"合成失败: {e}"


@app.get("/api/projects/{name}/videos")
def list_videos(name: str):
    p = get_project(name)
    srcs = _collect_sources(p)
    vids = []
    state = {}
    try:
        raw = json.loads((p / "state.json").read_text(encoding="utf-8"))
        if all(s.get("prompt_id") for s in raw.get("segments", [])):
            for segment in raw.get("segments", []):
                keys = {segment.get("video", ""), segment.get("audio_video", "")}
                stem = pathlib.Path(segment.get("video", "")).stem.removesuffix("-audio")
                keys.update({stem, f"{stem}.mp4", f"{stem}-audio.mp4"})
                for key in keys:
                    if key:
                        state[key] = segment
    except Exception:
        pass
    for mp4 in srcs["videos"]:
        segment = state.get(mp4.name, {}) or state.get(mp4.stem, {})
        tail = p / segment.get("tail", f"{mp4.stem}_tail.png")
        audio_name = segment.get("audio_video")
        au = p / audio_name if audio_name else p / f"{mp4.stem}-audio.mp4"
        vids.append({"name": mp4.name, "size": mp4.stat().st_size,
                     "tail": tail.name if tail.exists() else None,
                     "preview": au.name if au.exists() else None,
                     "duration": round(merger.duration(au if au.exists() else mp4), 2)})
    final = p / "final_output.mp4"
    track = p / "_video_track.mp4"
    return {"videos": vids, "final": {"exists": final.exists(),
                                      "size": final.stat().st_size if final.exists() else 0},
            "track_ready": track.exists(),
            "track_duration": round(merger.duration(track), 2) if track.exists() else 0,
            "segments": [{"name": v["name"], "duration": v["duration"]} for v in vids],
            "music": (p / "music.mp3").exists(),
            "music_volume": _music_volume(p),
            "music_offset": _music_offset(p)}


@app.post("/api/projects/{name}/merge")
def merge_videos(name: str):
    p = get_project(name)
    merged, msg = _try_merge(p)
    if not merged:
        raise HTTPException(400, msg)
    return {"ok": True, "final": "final_output.mp4"}


@app.put("/api/projects/{name}/audio/volume")
def set_audio_volume(name: str, req: VolumeIn):
    """只保存音量值(0~5), 预览由前端 gain 实时生效, 不触发合成。"""
    p = get_project(name)
    (p / "music_volume.txt").write_text(f"{max(0.0, min(5.0, req.volume)):g}", encoding="utf-8")
    return {"ok": True, "merged": False, "msg": "音量已保存, 预览即时生效"}


@app.put("/api/projects/{name}/audio/offset")
def set_audio_offset(name: str, req: VolumeIn):
    """只保存音乐起点偏移(秒), 预览由前端实时生效, 不触发合成。"""
    p = get_project(name)
    (p / "music_offset.txt").write_text(f"{max(0.0, min(600.0, req.volume)):g}", encoding="utf-8")
    return {"ok": True, "merged": False, "msg": "音乐起点已保存, 预览即时生效"}


@app.get("/api/projects/{name}/music/waveform")
def music_waveform(name: str):
    """音乐波形峰值数组(每 0.1s 一点), 缓存到 music_waveform.json, 音乐变更自动重算。"""
    p = get_project(name)
    music = p / "music.mp3"
    if not music.exists():
        raise HTTPException(404, "尚无背景音乐")
    cache = p / "music_waveform.json"
    if cache.exists() and cache.stat().st_mtime >= music.stat().st_mtime:
        return json.loads(cache.read_text(encoding="utf-8"))
    try:
        probe = subprocess.run(
            [merger.FFMPEG, "-i", str(music)], capture_output=True, text=True)
        dur = None
        for line in probe.stderr.splitlines():
            m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", line)
            if m:
                dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                break
        if dur is None:
            raise RuntimeError("无法读取音乐时长")
        r = subprocess.run(
            [merger.FFMPEG, "-y", "-i", str(music), "-vn", "-ac", "1", "-ar", "8000",
             "-f", "s16le", "-"],
            capture_output=True)
        if r.returncode != 0:
            raise RuntimeError(f"波形提取失败: {r.stderr[-300:]}")
        raw = r.stdout
        win = 800  # 8000Hz * 0.1s
        peaks = []
        for i in range(0, len(raw) - 1, win * 2):
            chunk = raw[i:i + win * 2]
            n = len(chunk) // 2
            if not n:
                continue
            vals = struct.unpack(f"<{n}h", chunk[:n * 2])
            peaks.append(round(max(abs(v) for v in vals) / 32767.0, 4))
        data = {"peaks": peaks, "duration": round(dur, 2), "points_per_sec": 10}
        cache.write_text(json.dumps(data), encoding="utf-8")
        return data
    except Exception as e:
        raise HTTPException(500, str(e))


@app.post("/api/projects/{name}/track")
def ensure_track(name: str):
    """确保纯视频轨缓存存在(预览与合成共用), 首次调用可能耗时。"""
    p = get_project(name)
    track = _ensure_video_track(p)
    if track is None:
        raise HTTPException(500, "视频轨准备失败(无已完成分段)")
    return {"ok": True, "track": track.name, "duration": merger.duration(track)}


# ---- API: 设置 -------------------------------------------------------------
# 常见 OpenAI 兼容服务商预设 (下拉框选择, base_url 对应模型列表地址 = base_url + "/models")
MODEL_PRESETS = [
    {"name": "ModelScope 魔搭", "base_url": "https://api-inference.modelscope.cn/v1"},
    {"name": "OpenAI 官方", "base_url": "https://api.openai.com/v1"},
    {"name": "DeepSeek", "base_url": "https://api.deepseek.com/v1"},
    {"name": "阿里云百炼 DashScope", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
    {"name": "智谱 GLM", "base_url": "https://open.bigmodel.cn/api/paas/v4"},
    {"name": "月之暗面 Kimi", "base_url": "https://api.moonshot.cn/v1"},
    {"name": "硅基流动 SiliconFlow", "base_url": "https://api.siliconflow.cn/v1"},
    {"name": "豆包 火山引擎", "base_url": "https://ark.cn-beijing.volces.com/api/v3"},
    {"name": "MiniMax", "base_url": "https://api.minimax.chat/v1"},
    {"name": "腾讯混元", "base_url": "https://api.hunyuan.cloud.tencent.com/v1"},
    {"name": "Groq", "base_url": "https://api.groq.com/openai/v1"},
    {"name": "OpenRouter", "base_url": "https://openrouter.ai/api/v1"},
    {"name": "本地 Ollama", "base_url": "http://127.0.0.1:11434/v1"},
    {"name": "本地 vLLM", "base_url": "http://127.0.0.1:8000/v1"},
]

_PROVIDER_SUFFIXES = ("API_KEY", "API_KEY2", "BASE_URL", "MODELS")
_PROVIDER_KEYS1 = {"OPENAI_API_KEY", "OPENAI_API_KEY2", "OPENAI_API_KEY_BACKUP",
                   "OPENAI_BASE_URL", "REVIEW_MODELS", "REVIEW_MODEL"}


def _csv(v: str) -> list[str]:
    return [s.strip() for s in (v or "").split(",") if s.strip()]


def _is_provider_key(k: str) -> bool:
    return k in _PROVIDER_KEYS1 or bool(re.match(r"^PROVIDER\d+_(?:API_KEY|API_KEY2|BASE_URL|MODELS)$", k))


def parse_providers(env: dict) -> list[dict]:
    """从 .env 解析标准化 Provider 分组: 组1 = OPENAI_* (兼容旧配置), 组N = PROVIDER{N}_*。
    返回 [{base_url, keys: [], models: []}], 空组跳过。"""
    groups = []
    base_url = env.get("OPENAI_BASE_URL", "") or None
    keys = _csv(env.get("OPENAI_API_KEY")) + _csv(env.get("OPENAI_API_KEY2")) + _csv(env.get("OPENAI_API_KEY_BACKUP"))
    models = _csv(env.get("REVIEW_MODELS") or env.get("REVIEW_MODEL"))
    if keys or models or base_url:
        groups.append({"base_url": base_url or "", "keys": keys, "models": models})
    i = 2
    while env.get(f"PROVIDER{i}_BASE_URL") or env.get(f"PROVIDER{i}_API_KEY"):
        groups.append({
            "base_url": env.get(f"PROVIDER{i}_BASE_URL", "") or "",
            "keys": _csv(env.get(f"PROVIDER{i}_API_KEY")) + _csv(env.get(f"PROVIDER{i}_API_KEY2")),
            "models": _csv(env.get(f"PROVIDER{i}_MODELS"))})
        i += 1
    return groups


def _auto_out_dir() -> str:
    for parent in BASE.parents:
        if parent.name == "output":
            return str(parent)
        cand = parent / "ComfyUI" / "output"
        if cand.is_dir():
            return str(cand)
    return ""


@app.get("/api/settings")
def get_settings():
    ep = BASE / ".env"
    env = _read_env_file(ep)
    workflow = BASE / "workflow_default.json"
    return {"env": env, "providers": parse_providers(env), "model_presets": MODEL_PRESETS,
            "categories": list(CATEGORIES),
            "auto_out_dir": str(output_root()),
            "workflow_uploaded": workflow.exists() and workflow.stat().st_size > 0,
            "setup_done": env.get("SETUP_DONE", "").strip().lower() in ("1", "true", "yes")}


class SetupDoneIn(BaseModel):
    done: bool = True


@app.post("/api/settings/setup-done")
def set_setup_done(req: SetupDoneIn):
    """写入/清除首次配置引导完成标记 (SETUP_DONE 存于 .env)。"""
    ep = BASE / ".env"
    env = _read_env_file(ep)
    env["SETUP_DONE"] = "true" if req.done else "false"
    ep.write_text("\n".join(f"{k}={v}" for k, v in env.items()) + "\n", encoding="utf-8")
    _sync_to_projects(ep)
    return {"ok": True, "setup_done": req.done}


@app.post("/api/settings/fetch-models")
def fetch_models(req: FetchModelsIn):
    """调用 OpenAI 兼容服务的 GET /models 拉取模型列表 (如 ModelScope: /v1/models)。
    api_key 可空: 部分服务公开 /models 无需认证。"""
    import requests
    url = req.base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {req.api_key}"} if req.api_key.strip() else {}
    try:
        r = requests.get(url, headers=headers, timeout=25)
        r.raise_for_status()
        data = r.json()
        ids = [m.get("id") for m in (data.get("data") or []) if m.get("id")]
        ids = sorted(set(ids), key=str.lower)
        if not ids:
            raise ValueError("服务返回空模型列表")
        return {"models": ids}
    except Exception as e:
        raise HTTPException(400, f"拉取模型列表失败: {e}")


@app.post("/api/settings/workflow")
async def upload_workflow(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".json"):
        raise HTTPException(400, "仅支持 .json 工作流文件")
    content = await file.read()
    try:
        json.loads(content)
    except Exception:
        raise HTTPException(400, "文件不是合法的 JSON")
    (BASE / "workflow_default.json").write_bytes(content)
    synced = 0
    root = projects_root()
    root.mkdir(parents=True, exist_ok=True)
    for p in root.iterdir():
        if not (p.is_dir() and is_project(p)):
            continue
        wf = p / "workflow.json"
        if not _has_started_state(p) or not wf.exists() or wf.stat().st_size == 0:
            shutil.copy2(BASE / "workflow_default.json", wf)
            _normalize_workflow(p)
            synced += 1
    return {"ok": True, "size": len(content), "synced_projects": synced}


@app.delete("/api/settings/workflow")
def reset_workflow():
    (BASE / "workflow_default.json").unlink(missing_ok=True)
    return {"ok": True}


@app.put("/api/settings")
def put_settings(req: SettingsIn):
    ep = BASE / ".env"
    old_output = output_root()
    keep = {}
    if ep.exists():
        for line in ep.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                k = k.strip()
                if not _is_provider_key(k):
                    keep[k] = v.strip()
    keep.update(req.env)
    for k in [k for k, v in keep.items() if not v]:
        keep.pop(k)
    if req.providers is not None:
        for i, p in enumerate(req.providers):
            n = i + 1
            keys = (p.get("keys") or [])[:2]
            base_url = (p.get("base_url") or "").strip()
            models = [m for m in (p.get("models") or []) if str(m).strip()]
            if n == 1:
                keep["OPENAI_API_KEY"] = keys[0] if len(keys) > 0 else ""
                keep["OPENAI_API_KEY2"] = keys[1] if len(keys) > 1 else ""
                keep["OPENAI_BASE_URL"] = base_url
                keep["REVIEW_MODELS"] = ",".join(models)
            else:
                keep[f"PROVIDER{n}_API_KEY"] = keys[0] if len(keys) > 0 else ""
                keep[f"PROVIDER{n}_API_KEY2"] = keys[1] if len(keys) > 1 else ""
                keep[f"PROVIDER{n}_BASE_URL"] = base_url
                keep[f"PROVIDER{n}_MODELS"] = ",".join(models)
        for k in [k for k, v in keep.items() if not v]:
            keep.pop(k)
    ep.write_text("\n".join(f"{k}={v}" for k, v in keep.items()) + "\n", encoding="utf-8")
    new_output = output_root()
    if new_output != old_output:
        old_root = old_output / "BUILD"
        new_root = new_output / "BUILD"
        new_root.mkdir(parents=True, exist_ok=True)
        if old_root.exists():
            for p in list(old_root.iterdir()):
                target = new_root / p.name
                if not target.exists():
                    shutil.move(str(p), str(target))
    synced = _sync_to_projects(ep)
    return {"ok": True, "synced_projects": synced}


def _sync_to_projects(ep: pathlib.Path) -> int:
    """把 BUILD 根 .env 与核心脚本同步到所有项目子目录, 返回同步项目数。"""
    synced = 0
    root = projects_root()
    for sub in root.iterdir() if root.exists() else []:
        if not (sub.is_dir() and is_project(sub)):
            continue
        shutil.copy2(ep, sub / ".env")
        for f in ("build_system.py", "chain_build.py", "reviewer.py", "planner.py", "merger.py"):
            src = _scripts_root() / f
            if src.exists():
                shutil.copy2(src, sub / f)
        synced += 1
    return synced


# ---- 静态/工具 ------------------------------------------------------------
@app.get("/media/{project}/{file}")
def media(project: str, file: str):
    p = project_path(project).resolve()
    if not p.is_relative_to(projects_root().resolve()):
        raise HTTPException(403)
    f = (p / file).resolve()
    if not f.is_relative_to(p) or not f.exists():
        raise HTTPException(404)
    return FileResponse(f)


CATEGORIES = ["糕点", "积木模型", "微缩房子", "微缩发动机", "陶瓷", "木工榫卯", "刺绣", "生态缸",
              "盆景", "高定服装", "美甲", "SFX特效妆", "手帐立体书", "餐饮", "移轴摄影", "其他"]


if __name__ == "__main__":
    if FROZEN and "--build-child" in sys.argv:
        import runpy
        i = sys.argv.index("--build-child")
        script = pathlib.Path(sys.argv[i + 1])
        sys.argv = [str(script)] + sys.argv[i + 2:]
        runpy.run_path(str(script), run_name="__main__")
        sys.exit(0)
    if FROZEN:
        seed = _bundle_root() / "workflow_default.json"
        if seed.exists() and not (BASE / "workflow_default.json").exists():
            shutil.copy2(seed, BASE / "workflow_default.json")
    import argparse
    ap = argparse.ArgumentParser(description="BUILD 控制前端")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    app.mount("/", StaticFiles(directory=str(WEB), html=True), name="web")
    uvicorn.run(app, host="127.0.0.1", port=args.port)
