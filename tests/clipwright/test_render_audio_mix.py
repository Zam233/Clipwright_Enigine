"""C11: BGM 真实混音/LUFS — 多音源 amix + 音量/淡入淡出/延迟 测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from clipwright.services.render import RenderService


@pytest.mark.asyncio
async def test_mix_audio_builds_multi_source_graph(tmp_path: Path) -> None:
    """≥2 音源 → 生成 amix+loudnorm filter graph，尊重音量/淡入淡出/时间窗。"""
    video = tmp_path / "video.mp4"
    voice = tmp_path / "voice.wav"
    bgm = tmp_path / "bgm.mp3"
    for p in (video, voice, bgm):
        p.write_bytes(b"x" * 64)
    out = tmp_path / "out.mp4"

    rs = RenderService(work_dir=tmp_path / "work")
    captured: list[str] = []

    async def fake_ff(cmd, **kwargs):
        captured.append(" ".join(cmd))
        # 伪造成功输出文件
        out.write_bytes(b"mp4")
        return type("R", (), {"returncode": 0})()

    rs._ff = fake_ff  # type: ignore[method-assign]

    segments = [
        {"source_path": str(voice), "volume": 0.8, "start_sec": 0, "duration_sec": 5,
         "audio_fade_in_sec": 0.5, "audio_fade_out_sec": None},
    ]
    await rs._mix_audio(str(video), segments, str(out), afp="", bfp=str(bgm))

    assert captured, "ffmpeg 未被调用"
    cmd = captured[0]
    # 两个音源（segment voice + bgm）都被加入输入
    assert str(voice) in cmd and str(bgm) in cmd
    # filter graph 含 amix(2) 与 loudnorm
    assert "amix=inputs=2" in cmd
    assert "loudnorm=I=-16:LRA=11:TP=-1.5" in cmd
    # 音量与淡入被应用到片段链
    assert "volume=0.8" in cmd
    assert "afade=t=in:st=0.000000:d=0.5" in cmd
    # BGM 基准音量 0.3
    assert "volume=0.3" in cmd


@pytest.mark.asyncio
async def test_mix_audio_ducking_order_independent(tmp_path: Path) -> None:
    """D3 回归：BGM 在前、人声在后（时间线常见顺序）→ 侧链仍被消费，C11 成功。

    旧实现 asplit 的 [scsrc] 仅在 BGM 排于人声之后才被消费，常见顺序下
    ffmpeg 报 unconnected output → C11 必败静默回退单音源。
    """
    video = tmp_path / "video.mp4"
    bgm = tmp_path / "bgm.m4a"
    voice = tmp_path / "voice.wav"
    for p in (video, bgm, voice):
        p.write_bytes(b"x" * 64)
    out = tmp_path / "out.mp4"

    rs = RenderService(work_dir=tmp_path / "work")
    captured: list[str] = []

    async def fake_ff(cmd, **kwargs):
        captured.append(" ".join(cmd))
        out.write_bytes(b"mp4")
        return type("R", (), {"returncode": 0})()

    rs._ff = fake_ff  # type: ignore[method-assign]

    segments = [
        {"source_path": str(bgm), "volume": 0.3, "start_sec": 0, "duration_sec": 14,
         "is_bgm": True},
        {"source_path": str(voice), "volume": 0.9, "start_sec": 5, "duration_sec": 4,
         "is_voice": True},
    ]
    await rs._mix_audio(str(video), segments, str(out), afp="", bfp="")

    cmd = captured[0]
    assert "asplit=" in cmd, "人声应 split 出侧链"
    assert "sidechaincompress=" in cmd, "BGM 应经 ducking"
    # asplit 的全部输出都被消费（无 unconnected）：sc1 恰好出现两次（定义+消费）
    assert cmd.count("[sc1]") == 2
    assert "[mixv]" in cmd
    assert "amix=inputs=2" in cmd
    # 成功不落失败日志
    assert not any("mix_audio(C11)" in c for c in captured[1:]), captured


@pytest.mark.asyncio
async def test_mix_audio_single_source_fallback(tmp_path: Path) -> None:
    """单音源 → 回退简单混入（不构造 amix）。"""
    video = tmp_path / "video.mp4"
    voice = tmp_path / "voice.wav"
    video.write_bytes(b"x" * 64)
    voice.write_bytes(b"y" * 64)
    out = tmp_path / "out.mp4"

    rs = RenderService(work_dir=tmp_path / "work")
    captured: list[str] = []

    async def fake_ff(cmd, **kwargs):
        captured.append(" ".join(cmd))
        out.write_bytes(b"mp4")
        return type("R", (), {"returncode": 0})()

    rs._ff = fake_ff  # type: ignore[method-assign]

    await rs._mix_audio(str(video), [], str(out), afp=str(voice))

    assert captured
    cmd = captured[0]
    assert "amix" not in cmd
    assert str(voice) in cmd


@pytest.mark.asyncio
async def test_mix_audio_speed_atempo_chain(tmp_path: Path) -> None:
    """X4: 非 1 速音源 → atrim 源时长×速率 + atempo 链式分级（0.5–2.0 界内）。"""
    video = tmp_path / "video.mp4"
    voice = tmp_path / "voice.wav"
    bgm = tmp_path / "bgm.mp3"
    for p in (video, voice, bgm):
        p.write_bytes(b"x" * 64)
    out = tmp_path / "out.mp4"

    rs = RenderService(work_dir=tmp_path / "work")
    captured: list[str] = []

    async def fake_ff(cmd, **kwargs):
        captured.append(" ".join(cmd))
        out.write_bytes(b"mp4")
        return type("R", (), {"returncode": 0})()

    rs._ff = fake_ff  # type: ignore[method-assign]

    # speed=4 → atrim duration = 5×4=20, atempo=2.0×2.0；source_offset=2 → atrim start=2
    segments = [
        {"source_path": str(voice), "volume": 0.8, "start_sec": 1.0, "duration_sec": 5,
         "source_offset_sec": 2.0, "speed": 4.0},
    ]
    await rs._mix_audio(str(video), segments, str(out), afp="", bfp=str(bgm))

    assert captured, "ffmpeg 未被调用"
    cmd = captured[0]
    assert "atrim=start=2.0:duration=20.000000" in cmd
    assert "atempo=2.0" in cmd
    assert cmd.count("atempo=2.0") == 2, "speed=4 应拆两级 atempo=2.0"
    # adelay 仍用时间线 start_sec（1s → 1000ms）
    assert "adelay=1000|1000" in cmd


@pytest.mark.asyncio
async def test_mix_audio_speed_slow_chain(tmp_path: Path) -> None:
    """X4: 慢速 0.25 → atempo=0.5 两级；默认 1 速不产生 atempo。"""
    video = tmp_path / "video.mp4"
    voice = tmp_path / "voice.wav"
    bgm = tmp_path / "bgm.mp3"
    for p in (video, voice, bgm):
        p.write_bytes(b"x" * 64)
    out = tmp_path / "out.mp4"

    rs = RenderService(work_dir=tmp_path / "work")
    captured: list[str] = []

    async def fake_ff(cmd, **kwargs):
        captured.append(" ".join(cmd))
        out.write_bytes(b"mp4")
        return type("R", (), {"returncode": 0})()

    rs._ff = fake_ff  # type: ignore[method-assign]

    segments = [
        {"source_path": str(voice), "volume": 0.8, "start_sec": 0, "duration_sec": 4,
         "speed": 0.25},
    ]
    await rs._mix_audio(str(video), segments, str(out), afp="", bfp=str(bgm))

    cmd = captured[0]
    assert "atrim=start=0.0:duration=1.000000" in cmd
    assert cmd.count("atempo=0.5") == 2, "speed=0.25 应拆两级 atempo=0.5"


@pytest.mark.asyncio
async def test_mix_audio_single_source_respects_offset_and_position(tmp_path: Path) -> None:
    """#30：单音源也必须 atrim 源偏移并用 adelay 对齐时间线。"""
    video = tmp_path / "video.mp4"
    voice = tmp_path / "voice.wav"
    video.write_bytes(b"x" * 64)
    voice.write_bytes(b"y" * 64)
    out = tmp_path / "out.mp4"
    rs = RenderService(work_dir=tmp_path / "work")
    captured: list[str] = []

    async def fake_ff(cmd, **kwargs):
        captured.append(" ".join(cmd))
        out.write_bytes(b"mp4")
        return type("R", (), {"returncode": 0})()

    rs._ff = fake_ff  # type: ignore[method-assign]
    segments = [{"source_path": str(voice), "volume": 1.0, "start_sec": 1.5,
                 "duration_sec": 1.0, "source_offset": 2.0}]
    await rs._mix_audio(str(video), segments, str(out), afp="", bfp="")
    cmd = captured[0]
    assert "atrim=start=2.000000:duration=1.000000" in cmd
    assert "adelay=1500|1500" in cmd


@pytest.mark.asyncio
async def test_mix_audio_zero_volume_is_preserved(tmp_path: Path) -> None:
    """#31：volume=0 不能被 `or 1.0` 回退成 1。"""
    video = tmp_path / "video.mp4"
    voice = tmp_path / "voice.wav"
    bgm = tmp_path / "bgm.mp3"
    for p in (video, voice, bgm):
        p.write_bytes(b"x" * 64)
    out = tmp_path / "out.mp4"
    rs = RenderService(work_dir=tmp_path / "work")
    captured: list[str] = []

    async def fake_ff(cmd, **kwargs):
        captured.append(" ".join(cmd))
        out.write_bytes(b"mp4")
        return type("R", (), {"returncode": 0})()

    rs._ff = fake_ff  # type: ignore[method-assign]
    segments = [
        {"source_path": str(voice), "volume": 0, "start_sec": 0, "duration_sec": 2},
        {"source_path": str(bgm), "volume": 0.3, "start_sec": 0, "duration_sec": 2,
         "is_bgm": True},
    ]
    await rs._mix_audio(str(video), segments, str(out), afp="", bfp="")
    assert "volume=0.0" in captured[0]


def test_audio_eq_and_pan_filter_helpers() -> None:
    """EQ 预设映射覆盖全部 7 种前端枚举；声像滤镜正确钳制并忽略居中/None。"""
    for preset in ("bass-boost", "vocal-boost", "treble-boost", "bass-reduce",
                   "loudness", "podcast", "voice"):
        flt = RenderService._audio_eq_filter(preset)
        assert flt, f"预设 {preset} 应返回非空 FFmpeg 滤镜"
        assert "equalizer=" in flt
    assert RenderService._audio_eq_filter("none") == ""
    assert RenderService._audio_eq_filter(None) == ""
    assert RenderService._audio_eq_filter("unknown-eq") == ""

    assert RenderService._audio_pan_filter(None) == ""
    assert RenderService._audio_pan_filter(0.0) == ""
    assert "c0=1.000*c0|c1=0.000*c1" in RenderService._audio_pan_filter(-1.0)
    assert "c0=0.000*c0|c1=1.000*c1" in RenderService._audio_pan_filter(1.0)
    assert "c0=0.500*c0|c1=1.000*c1" in RenderService._audio_pan_filter(0.5)
    # 越界值安全钳制到 [-1, 1]
    assert "c0=0.000*c0|c1=1.000*c1" in RenderService._audio_pan_filter(5.0)


@pytest.mark.asyncio
async def test_mix_audio_applies_eq_preset_and_stereo_pan_multi_and_single(tmp_path: Path) -> None:
    """多音源与单音源路径均正确注入 eq_preset 与 audio_pan 滤镜。"""
    video = tmp_path / "video.mp4"
    voice = tmp_path / "voice.wav"
    bgm = tmp_path / "bgm.mp3"
    for p in (video, voice, bgm):
        p.write_bytes(b"x" * 64)
    out = tmp_path / "out.mp4"
    rs = RenderService(work_dir=tmp_path / "work")
    captured: list[str] = []

    async def fake_ff(cmd, **kwargs):
        captured.append(" ".join(cmd))
        out.write_bytes(b"mp4")
        return type("R", (), {"returncode": 0})()

    rs._ff = fake_ff  # type: ignore[method-assign]

    # 1) 多音源 C11 路径
    segments_multi = [
        {"source_path": str(voice), "volume": 1.0, "start_sec": 0, "duration_sec": 3,
         "is_voice": True, "eq_preset": "podcast", "audio_pan": -0.5},
        {"source_path": str(bgm), "volume": 0.3, "start_sec": 0, "duration_sec": 3,
         "is_bgm": True, "eq_preset": "bass-reduce", "audio_pan": 0.4},
    ]
    await rs._mix_audio(str(video), segments_multi, str(out), afp="", bfp="")
    multi_cmd = captured[0]
    assert "acompressor=" in multi_cmd
    assert "highpass=f=120" in multi_cmd
    assert "pan=stereo|c0=1.000*c0|c1=0.500*c1" in multi_cmd
    assert "pan=stereo|c0=0.600*c0|c1=1.000*c1" in multi_cmd

    # 2) 单音源回退路径
    captured.clear()
    segments_single = [
        {"source_path": str(voice), "volume": 1.0, "start_sec": 0, "duration_sec": 3,
         "eq_preset": "voice", "audio_pan": 0.8, "denoise": True},
    ]
    await rs._mix_audio(str(video), segments_single, str(out), afp="", bfp="")
    single_cmd = captured[0]
    assert "afftdn=nr=12:nf=-25" in single_cmd
    assert "equalizer=f=3000" in single_cmd
    assert "pan=stereo|c0=0.200*c0|c1=1.000*c1" in single_cmd
