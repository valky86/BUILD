"""审核器: 生成后只提取尾帧, 用 VLM 审核尾帧 vs 本段契约(progress) + 输出尾帧详细状态描述
(status_desc) 作为 planner 规划下一段 prompt 的输入。过程质量由 prompt 质量决定, 不抽帧补救。
未配置 API key 时降级为直接通过(不阻塞主流程)。
配置: 本目录 .env 中的 Provider 分组(标准化多服务商轮询):
  组1(旧格式兼容): OPENAI_API_KEY / OPENAI_API_KEY2 / OPENAI_BASE_URL / REVIEW_MODELS
  组N(N>=2):      PROVIDER{N}_API_KEY / PROVIDER{N}_API_KEY2 / PROVIDER{N}_BASE_URL / PROVIDER{N}_MODELS
每组 = Base URL + 1~N 个 Key + 1~N 个模型; 所有 (provider, key, model) 组合轮询,
遇限流/失败自动切换下一组合, 避免触发调用限制。
"""
import json
import os
import pathlib
import re
import subprocess

import imageio_ffmpeg

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()

# 标准 Provider 分组命名: 组1 = OPENAI_* (向后兼容), 组N = PROVIDER{N}_*
PROVIDER_KEYS = ("API_KEY", "API_KEY2", "BASE_URL", "MODELS")


def _load_env(base: pathlib.Path) -> dict:
    env = {}
    p = base / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _csv(v: str) -> list[str]:
    return [s.strip() for s in (v or "").split(",") if s.strip()]


def parse_providers(env: dict) -> list[dict]:
    """从 .env 解析标准化 Provider 分组, 返回 [{base_url, keys: [], models: []}]。
    组1 读 OPENAI_* (兼容旧配置), 组 N>=2 读 PROVIDER{N}_*。空组被跳过。"""
    def get(k):
        return os.getenv(k) or env.get(k, "")

    groups = []
    # 组1: 旧格式 OPENAI_*
    base_url = get("OPENAI_BASE_URL") or None
    keys = _csv(get("OPENAI_API_KEY")) + _csv(get("OPENAI_API_KEY2")) + _csv(get("OPENAI_API_KEY_BACKUP"))
    models = _csv(get("REVIEW_MODELS") or get("REVIEW_MODEL"))
    if keys or models or base_url:
        groups.append({"base_url": base_url, "keys": keys, "models": models or ["gpt-4o"]})
    # 组 N>=2: PROVIDER{N}_*
    i = 2
    while get(f"PROVIDER{i}_BASE_URL") or get(f"PROVIDER{i}_API_KEY"):
        groups.append({
            "base_url": get(f"PROVIDER{i}_BASE_URL") or None,
            "keys": _csv(get(f"PROVIDER{i}_API_KEY")) + _csv(get(f"PROVIDER{i}_API_KEY2")),
            "models": _csv(get(f"PROVIDER{i}_MODELS")) or ["gpt-4o"]})
        i += 1
    return [g for g in groups if g["keys"] or g["models"]]


class Reviewer:
    def __init__(self, base: pathlib.Path):
        env = _load_env(base)
        self.providers = parse_providers(env)
        self.api_keys = [k for p in self.providers for k in p["keys"]]      # 兼容旧引用: 全部 key
        self.models = [m for p in self.providers for m in p["models"]]      # 兼容旧引用: 全部模型
        self.base_url = self.providers[0]["base_url"] if self.providers else None  # 兼容旧引用: 组1 URL
        self._clients = {}
        self._cursor = 0
        self.available = bool(self.api_keys) and bool(self.models)
        # (provider_idx, key, model) 全组合, 限流/失败自动切换
        self.combos = [(pi, k, m) for pi, p in enumerate(self.providers)
                       for k in p["keys"] for m in p["models"]]

    def _get_client(self, key: str, base_url: str | None = None):
        """按 (key, base_url) 缓存客户端; base_url 缺省时用组1的 URL(兼容旧调用)"""
        if base_url is None:
            base_url = self.base_url
        ck = (key, base_url or "")
        if ck not in self._clients:
            from openai import OpenAI
            self._clients[ck] = OpenAI(api_key=key, base_url=base_url)
        return self._clients[ck]

    def _call_chat(self, messages: list, temperature: float):
        """(provider, key, model) 组合轮询调用, 失败自动切换下一组合, 全部失败抛最后一次错误"""
        last_err = None
        for i in range(len(self.combos)):
            idx = (self._cursor + i) % len(self.combos)
            pi, key, model = self.combos[idx]
            try:
                resp = self._get_client(key, self.providers[pi]["base_url"]).chat.completions.create(
                    model=model, messages=messages, temperature=temperature, timeout=120)
                if not resp.choices:
                    raise RuntimeError("empty choices in response")
                self._cursor = (idx + 1) % len(self.combos)
                return resp
            except Exception as e:
                last_err = e
                print(f"[reviewer] {model} 调用失败: {e}, 切换下一组合", flush=True)
        raise last_err

    def ping(self, model: str) -> bool:
        """API 预检: 遍历全部 provider 的全部 key 对该模型发最小请求, 至少一个成功即通过"""
        ok = False
        for p in self.providers:
            for key in p["keys"]:
                try:
                    self._get_client(key, p["base_url"]).chat.completions.create(
                        model=model, messages=[{"role": "user", "content": "ping"}],
                        max_tokens=1, timeout=30)
                    ok = True
                    break
                except Exception as e:
                    print(f"[reviewer] 预检 {model} key 失败: {type(e).__name__}", flush=True)
            if ok:
                break
        return ok

    def _end_frame_hint(self, prompt_text: str) -> str:
        """从 prompt 提取尾帧约束(优先 [END FRAME] 小节, 兼容 END FRAME 块与 End frame: 行)作为审核依据"""
        m = re.search(r"\[END FRAME\][^\n]*", prompt_text, re.I)
        if m:
            return m.group(0)[:1500]
        m = re.search(r"END FRAME MUST CONTAIN[^\n]*", prompt_text, re.I | re.S)
        if m:
            return m.group(0)[:1500]
        m = re.search(r"End frame[^\n]*", prompt_text, re.I)
        return m.group(0)[:1500] if m else ""

    def extract_tail(self, video_path: pathlib.Path) -> pathlib.Path | None:
        """只提取尾帧(视频最后一帧), 返回 png 路径或 None"""
        out = video_path.parent / "review_tail.png"
        subprocess.run([FFMPEG, "-y", "-sseof", "-0.1", "-i", str(video_path),
                        "-frames:v", "1", "-q:v", "2", str(out)],
                       capture_output=True)
        return out if out.exists() and out.stat().st_size > 0 else None

    def _desc_focus(self, strategy: str, is_final: bool, has_ref: bool) -> str:
        """按策略决定 status_desc 的描述重点(只描述, 不评分)"""
        parts = ["Describe the tail frame with maximum precision - it is the ONLY visual input the planner "
                 "gets to write the next segment."]
        if strategy == "tiltshift":
            parts.append("Focus: the exact time-of-day / lighting / sky / weather state shown (golden hour "
                         "warmth, noon sun, night with lamps on, rain reflections...), which scene elements "
                         "are active, and how the scene compares to the contract's expected time phase.")
        elif strategy == "logic2" and is_final:
            parts.append("Focus: the model's pose (joints bent / seated / standing?), whether it stands on a "
                         "display stand, whether hands/tools still appear, and how this compares to the "
                         "contract (posed + on stand + clean presentation).")
        else:
            parts.append("Focus: what exists and its state (shape, posture, materials, colors, lighting, "
                         "decorative details), whether human hands/tools are still visible, and how the "
                         "scene compares to the END FRAME contract - what is missing, what is extra.")
        if has_ref:
            parts.append("Also describe the differences between the tail frame and the REFERENCE target "
                         "image: shape/pose/color/detail deviations, what still needs to be done to match it.")
        return "\n".join(parts)

    def audit_tail(self, video_path: pathlib.Path, prompt_text: str, strategy: str = "logic1",
                   is_final: bool = False, ref_image: pathlib.Path | None = None) -> dict:
        """只审核尾帧, 只做描述不做评分。
        返回 {status_desc, issues, degraded} - status_desc 是尾帧的详细状态+差异描述,
        作为 planner 规划下一段 prompt 的输入(planner 的眼睛)。"""
        if not self.available:
            return {"status_desc": "", "issues": ["审核器未配置 API key, 已降级(adapt 将依赖骨架)"],
                    "degraded": True}
        tail = self.extract_tail(video_path)
        if tail is None:
            return {"status_desc": "", "issues": ["抽帧失败, 已跳过审核(adapt 将依赖骨架)"], "degraded": True}
        hint = self._end_frame_hint(prompt_text)
        has_ref = ref_image is not None and ref_image.exists()
        audit_prompt = f"""You are the tail-frame describer of a chain timelapse video pipeline. The single \
attached image is the FINAL frame of one segment. You only describe - you never score.

The generation prompt for THIS segment was:
---
{prompt_text[:6000]}
---
{('END-FRAME CONTRACT (what the final frame should show): ' + hint) if hint else ''}

{self._desc_focus(strategy, is_final, has_ref)}

Output ONLY this JSON:
{{"status_desc": "<detailed visual description>", "issues": ["specific observation"]}}
- status_desc: 120-250 words, English. Start from the actual state (what exists, its shape/posture, \
materials, colors, lighting, decorative details), then the gaps: what the contract requires but the frame \
lacks, what is extra or wrong, whether hands/tools are visible, whether the product looks finished."""
        try:
            content: list = [{
                "type": "text",
                "text": audit_prompt,
            }, {"type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{self._b64(tail)}", "detail": "high"}}]
            if has_ref:
                content.append({"type": "text",
                                "text": "REFERENCE image below is the TARGET final product. Describe the "
                                        "differences between the tail frame and this reference."})
                content.append({"type": "image_url",
                                "image_url": {"url": f"data:image/png;base64,{self._b64(ref_image)}",
                                              "detail": "high"}})
            resp = self._call_chat([{"role": "user", "content": content}], temperature=0.2)
            return self._parse_tail(resp.choices[0].message.content)
        except Exception as e:
            return {"status_desc": "", "issues": [f"审核调用失败, 已跳过: {e}"], "degraded": True}

    def _parse_tail(self, text: str) -> dict:
        text = (text or "").strip()
        if text.startswith("```"):
            text = re.sub(r"```(?:json)?\n?", "", text).strip().rstrip("`")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, re.DOTALL)
            if not m:
                return {"status_desc": "", "issues": ["审核结果无法解析, 已跳过"], "degraded": True}
            data = json.loads(m.group())
        return {
            "status_desc": data.get("status_desc", ""),
            "issues": data.get("issues", []),
            "degraded": False,
        }

    def _b64(self, path: pathlib.Path) -> str:
        import base64
        return base64.b64encode(path.read_bytes()).decode("utf-8")
