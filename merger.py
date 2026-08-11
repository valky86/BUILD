"""拼接器:按顺序把分段视频合并为成片(ffmpeg concat)。
尺寸/帧率/音频流一致的视频直接无损拼接;不一致时统一到第一段的参数。"""
import json
import pathlib
import re
import subprocess

import imageio_ffmpeg

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def _probe(video: pathlib.Path) -> dict:
    try:
        out = subprocess.run([FFMPEG, "-i", str(video)], capture_output=True, text=True)
        lines = out.stderr.splitlines()
        info = {"video": None, "audio": False, "duration": 0.0}
        for line in lines:
            s = line.strip()
            if " Video: " in s:
                info["video"] = s
            if " Audio: " in s:
                info["audio"] = True
            if s.startswith("Duration:"):
                m = re.match(r"Duration: (\d+):(\d+):([\d.]+)", s)
                if m:
                    info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        return info
    except Exception:
        return {"video": None, "audio": False, "duration": 0.0}


def duration(video: pathlib.Path) -> float:
    return _probe(video)["duration"]


def concat_video_only(videos: list[pathlib.Path], output_path: pathlib.Path, fps: int = 24) -> pathlib.Path:
    """拼接纯视频轨(无音轨), 先试 -c:v copy(参数一致秒级), 失败则重编码归一。视频轨缓存用。"""
    videos = [v for v in videos if v.exists()]
    if not videos:
        raise ValueError("没有可拼接的视频段")
    concat_list = output_path.parent / "concat_list.txt"
    with open(concat_list, "w", encoding="utf-8") as f:
        for v in videos:
            f.write(f"file '{v.resolve().as_posix()}'\n")
    base = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-an"]
    try:
        r = subprocess.run(base + ["-c:v", "copy", str(output_path)], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("copy 失败")
    except Exception:
        r = subprocess.run(base + ["-vf", f"fps={fps},scale=trunc(iw/2)*2:trunc(ih/2)*2",
                                   "-c:v", "libx264", "-crf", "19", "-preset", "medium",
                                   str(output_path)], capture_output=True, text=True)
        if r.returncode != 0:
            concat_list.unlink(missing_ok=True)
            raise RuntimeError(f"FFmpeg 视频轨拼接失败: {r.stderr[-500:]}")
    concat_list.unlink(missing_ok=True)
    return output_path


def build_music_track(music: pathlib.Path, output_path: pathlib.Path, total_sec: float,
                      volume: float = 1.0, offset: float = 0.0) -> pathlib.Path:
    """背景音乐循环对齐视频总时长, 应用音量, 输出独立音频轨。offset: 从音乐的 offset 秒处开始铺。"""
    cmd = [FFMPEG, "-y", "-stream_loop", "-1", "-i", str(music)]
    if offset > 0:
        cmd += ["-ss", f"{offset:.3f}"]
    cmd += ["-t", f"{total_sec:.3f}"]
    if abs(volume - 1.0) > 1e-6:
        cmd += ["-af", f"volume={volume:g}"]
    cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2", str(output_path)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"音乐轨生成失败: {r.stderr[-500:]}")
    return output_path


def build_original_track(audios: list[pathlib.Path], output_path: pathlib.Path) -> pathlib.Path:
    """提取各分段自带音轨(统一编码)并拼接为一条音频轨。audios: 每段 -audio.mp4 或 None。"""
    parts = []
    try:
        for i, a in enumerate(audios):
            if a is None or not a.exists():
                continue
            tmp = output_path.parent / f"_atrack_{i}.m4a"
            r = subprocess.run([FFMPEG, "-y", "-i", str(a), "-vn", "-ar", "44100", "-ac", "2",
                                "-c:a", "aac", "-b:a", "128k", str(tmp)], capture_output=True, text=True)
            if r.returncode != 0:
                raise RuntimeError(f"音轨提取失败: {r.stderr[-500:]}")
            parts.append(tmp)
        if not parts:
            raise ValueError("没有可用的分段音轨")
        concat_list = output_path.parent / "concat_list.txt"
        with open(concat_list, "w", encoding="utf-8") as f:
            for t in parts:
                f.write(f"file '{t.resolve().as_posix()}'\n")
        r = subprocess.run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
                            "-c", "copy", str(output_path)], capture_output=True, text=True)
        concat_list.unlink(missing_ok=True)
        if r.returncode != 0:
            raise RuntimeError(f"音轨拼接失败: {r.stderr[-500:]}")
        return output_path
    finally:
        for t in parts:
            t.unlink(missing_ok=True)


def mux(video_track: pathlib.Path, audio_track: pathlib.Path | None,
        output_path: pathlib.Path) -> pathlib.Path:
    """视频轨 + 音频轨快速封装(-c copy, 不重编码视频)。无音频轨时直接复制视频轨。"""
    if audio_track is None or not audio_track.exists():
        r = subprocess.run([FFMPEG, "-y", "-i", str(video_track), "-c", "copy", str(output_path)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"FFmpeg 封装失败: {r.stderr[-500:]}")
        return output_path
    r = subprocess.run([FFMPEG, "-y", "-i", str(video_track), "-i", str(audio_track),
                        "-c:v", "copy", "-c:a", "copy", "-shortest", str(output_path)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"FFmpeg 合成失败: {r.stderr[-500:]}")
    return output_path


def merge(video_paths: list[pathlib.Path], output_path: pathlib.Path, fps: int = 24,
          audio: pathlib.Path | None = None, volume: float = 1.0,
          strip_audio: bool = False) -> pathlib.Path:
    if not video_paths:
        raise ValueError("没有可拼接的视频段")
    videos = [p for p in video_paths if p.exists()]
    if not videos:
        raise ValueError("所有视频段均不存在")

    infos = [_probe(v) for v in videos]
    same = all(i == infos[0] for i in infos)
    all_audio = all(i["audio"] for i in infos)

    concat_list = output_path.parent / "concat_list.txt"
    with open(concat_list, "w", encoding="utf-8") as f:
        for v in videos:
            f.write(f"file '{v.resolve().as_posix()}'\n")

    cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list)]
    if not same:
        cmd += ["-vf", f"fps={fps},scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    if audio is not None and audio.exists():
        cmd += ["-an"]  # 背景音乐走下方单独混音步骤, 这里先去掉素材原音轨
    elif strip_audio:
        cmd += ["-an"]
    elif all_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd += ["-c:v", "libx264", "-crf", "19", "-preset", "medium", str(output_path)]

    result = subprocess.run(cmd, capture_output=True, text=True)
    concat_list.unlink(missing_ok=True)
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg 拼接失败: {result.stderr[-500:]}")

    if audio is not None and audio.exists():
        tmp = output_path.with_name(output_path.stem + "_mux.mp4")
        acmd = [FFMPEG, "-y", "-i", str(output_path), "-stream_loop", "-1", "-i", str(audio),
                "-shortest"]
        if abs(volume - 1.0) > 1e-6:
            acmd += ["-af", f"volume={volume:g}"]
        acmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k", str(tmp)]
        ares = subprocess.run(acmd, capture_output=True, text=True)
        if ares.returncode != 0:
            raise RuntimeError(f"音频合成失败: {ares.stderr[-500:]}")
        tmp.replace(output_path)
    return output_path
