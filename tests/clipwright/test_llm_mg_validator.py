"""llm_mg Validator 单元测试。"""

from __future__ import annotations

from clipwright.animation.mg.validator import validate_mg_json, repair_mg_json


class TestValidateMGJson:
    """validate_mg_json 函数测试。"""

    def _minimal_valid(self) -> dict:
        return {
            "animation_id": "mg_test",
            "duration_sec": 3.0,
            "width": 1920,
            "height": 1080,
            "elements": [
                {
                    "type": "text",
                    "content": "Hello",
                    "keyframes": [
                        {"time": 0, "opacity": 0},
                        {"time": 3.0, "opacity": 1},
                    ],
                }
            ],
        }

    def test_valid_minimal(self) -> None:
        """最小合法 MG JSON 通过验证。"""
        ok, errors = validate_mg_json(self._minimal_valid())
        assert ok is True
        assert errors == []

    def test_not_dict(self) -> None:
        """非 dict 输入返回失败。"""
        ok, errors = validate_mg_json("not a dict")  # type: ignore[arg-type]
        assert ok is False
        assert "not a dict" in errors[0]

    def test_missing_animation_id(self) -> None:
        """缺少 animation_id。"""
        d = self._minimal_valid()
        del d["animation_id"]
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("animation_id" in e for e in errors)

    def test_empty_animation_id(self) -> None:
        """animation_id 为空字符串。"""
        d = self._minimal_valid()
        d["animation_id"] = ""
        ok, errors = validate_mg_json(d)
        assert ok is False

    def test_missing_elements(self) -> None:
        """缺少 elements。"""
        d = self._minimal_valid()
        del d["elements"]
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("elements" in e for e in errors)

    def test_empty_elements(self) -> None:
        """elements 为空列表。"""
        d = self._minimal_valid()
        d["elements"] = []
        ok, errors = validate_mg_json(d)
        assert ok is False

    def test_invalid_duration(self) -> None:
        """duration_sec 为负数。"""
        d = self._minimal_valid()
        d["duration_sec"] = -1.0
        ok, _ = validate_mg_json(d)
        assert ok is False

    def test_invalid_dimensions(self) -> None:
        """width/height 无效。"""
        d = self._minimal_valid()
        d["width"] = 0
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("width" in e for e in errors)

    def test_invalid_element_type(self) -> None:
        """非法元素类型。"""
        d = self._minimal_valid()
        d["elements"][0]["type"] = "invalid_type"
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("type" in e for e in errors)

    def test_text_missing_content(self) -> None:
        """text 元素缺少 content。"""
        d = self._minimal_valid()
        del d["elements"][0]["content"]
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("content" in e for e in errors)

    def test_shape_missing_shape_field(self) -> None:
        """shape 元素缺少 shape 字段。"""
        d = self._minimal_valid()
        d["elements"][0]["type"] = "shape"
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("shape" in e for e in errors)

    def test_shape_invalid_value(self) -> None:
        """shape 值非法。"""
        d = self._minimal_valid()
        d["elements"][0] = {
            "type": "shape", "shape": "triangle",
            "keyframes": [
                {"time": 0, "opacity": 0},
                {"time": 1, "opacity": 1},
            ],
        }
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("shape" in e for e in errors)

    def test_too_few_keyframes(self) -> None:
        """keyframes 少于 2 个。"""
        d = self._minimal_valid()
        d["elements"][0]["keyframes"] = [{"time": 0, "opacity": 1}]
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("keyframes" in e for e in errors)

    def test_keyframe_time_out_of_range(self) -> None:
        """关键帧时间超出范围。"""
        d = self._minimal_valid()
        d["elements"][0]["keyframes"][1]["time"] = 999
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("time" in e for e in errors)

    def test_unknown_animatable_property(self) -> None:
        """未知动画属性。"""
        d = self._minimal_valid()
        d["elements"][0]["keyframes"][0]["foo"] = 42
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("foo" in e for e in errors)

    def test_shape_with_valid_properties(self) -> None:
        """合法 shape 元素通过验证。"""
        d = self._minimal_valid()
        d["elements"][0] = {
            "type": "shape", "shape": "rect", "color": "#ff0000",
            "keyframes": [
                {"time": 0, "opacity": 0, "width": 0},
                {"time": 3.0, "opacity": 1, "width": 200},
            ],
        }
        ok, errors = validate_mg_json(d)
        assert ok is True

    def test_multiple_elements(self) -> None:
        """多个元素全部合法。"""
        d = self._minimal_valid()
        d["elements"].append({
            "type": "text", "content": "World",
            "keyframes": [
                {"time": 0, "opacity": 0, "scale": 0.5},
                {"time": 3.0, "opacity": 1, "scale": 1.0},
            ],
        })
        ok, errors = validate_mg_json(d)
        assert ok is True

    def test_valid_new_animatable_props(self) -> None:
        """新增动画属性全部放行。"""
        d = self._minimal_valid()
        d["elements"][0]["keyframes"] = [
            {"time": 0, "opacity": 0, "easing": "ease-out"},
            {"time": 3.0, "opacity": 1, "text_shadow": "0 0 30px rgba(79,140,255,0.8)",
             "letter_spacing": 4, "font_weight": "bold", "transform_origin": "center bottom",
             "line_height": 1.5, "background": "linear-gradient(90deg, #000 0%, #fff 100%)",
             "height": 120, "border_radius": 8},
        ]
        ok, errors = validate_mg_json(d)
        assert ok is True

    def test_valid_easing_back_out(self) -> None:
        """back-out / elastic-out / bounce 命名曲线放行。"""
        d = self._minimal_valid()
        d["elements"][0]["keyframes"] = [
            {"time": 0, "opacity": 0},
            {"time": 0.5, "opacity": 1, "easing": "back-out"},
            {"time": 1.0, "opacity": 1, "easing": "elastic-out"},
            {"time": 3.0, "opacity": 1, "easing": "bounce"},
        ]
        ok, errors = validate_mg_json(d)
        assert ok is True

    def test_valid_easing_cubic_bezier_array(self) -> None:
        """cubic-bezier 数组透传放行。"""
        d = self._minimal_valid()
        d["elements"][0]["keyframes"] = [
            {"time": 0, "opacity": 0},
            {"time": 3.0, "opacity": 1, "easing": [0.175, 0.885, 0.32, 1.275]},
        ]
        ok, errors = validate_mg_json(d)
        assert ok is True

    def test_invalid_easing(self) -> None:
        """非法 easing 值拒绝。"""
        d = self._minimal_valid()
        d["elements"][0]["keyframes"][1]["easing"] = "bogus-curve"
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("easing" in e for e in errors)

    def test_invalid_easing_bezier_array(self) -> None:
        """cubic-bezier 数组长度/元素类型非法拒绝。"""
        d = self._minimal_valid()
        d["elements"][0]["keyframes"][1]["easing"] = [0.1, 0.2, 0.3]
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("easing" in e for e in errors)

    def test_valid_new_element_types(self) -> None:
        """新元素类型 line/circle/ring/arc/bg 全部放行。"""
        d = self._minimal_valid()
        d["elements"] = [
            {"type": "line", "width": 360, "height": 4, "color": "#4f8cff",
             "keyframes": [{"time": 0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "circle", "width": 14, "height": 14, "color": "#fbbf24",
             "keyframes": [{"time": 0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "ring", "width": 420, "height": 420, "border_width": 2,
             "border_color": "#4f8cff", "keyframes": [{"time": 0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "arc", "width": 520, "height": 520, "border_width": 3,
             "border_color": "#fbbf24", "keyframes": [{"time": 0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
            {"type": "bg", "background": "linear-gradient(135deg, #0a0e1a 0%, #16234a 100%)",
             "keyframes": [{"time": 0, "opacity": 0}, {"time": 3.0, "opacity": 1}]},
        ]
        ok, errors = validate_mg_json(d)
        assert ok is True

    def test_invalid_element_type_still_rejected(self) -> None:
        """非法元素类型仍被拒绝（白名单外）。"""
        d = self._minimal_valid()
        d["elements"][0]["type"] = "spline"
        ok, errors = validate_mg_json(d)
        assert ok is False
        assert any("type" in e for e in errors)


class TestRepairMGJson:
    """repair_mg_json 函数测试。"""

    def test_repair_missing_animation_id(self) -> None:
        """自动补充 animation_id。"""
        repaired, fixes = repair_mg_json({"elements": []})
        assert repaired["animation_id"].startswith("mg_generated_")
        assert any("animation_id" in f for f in fixes)

    def test_repair_missing_duration(self) -> None:
        """自动补充 duration_sec。"""
        repaired, fixes = repair_mg_json({"animation_id": "x", "elements": []})
        assert repaired["duration_sec"] == 3.0

    def test_repair_missing_dimensions(self) -> None:
        """自动补充 width/height。"""
        repaired, _ = repair_mg_json({"animation_id": "x", "elements": []})
        assert repaired["width"] == 1920
        assert repaired["height"] == 1080

    def test_repair_empty_keyframes(self) -> None:
        """空 keyframes 自动补充默认值。"""
        repaired, fixes = repair_mg_json({
            "animation_id": "x",
            "duration_sec": 2.0,
            "elements": [{"type": "text", "content": "Hi", "keyframes": []}],
        })
        kfs = repaired["elements"][0]["keyframes"]
        assert len(kfs) >= 2
        assert any("default keyframes" in f for f in fixes)

    def test_repair_no_time_zero_keyframe(self) -> None:
        """缺少 time=0 关键帧时自动补。"""
        repaired, fixes = repair_mg_json({
            "animation_id": "x",
            "elements": [{
                "type": "text", "content": "Hi",
                "keyframes": [{"time": 0.5, "opacity": 1}],
            }],
        })
        kfs = repaired["elements"][0]["keyframes"]
        assert kfs[0]["time"] == 0

    def test_repair_missing_style(self) -> None:
        """自动补充 style 字段。"""
        repaired, _ = repair_mg_json({
            "animation_id": "x",
            "elements": [{
                "type": "text", "content": "Hi",
                "keyframes": [{"time": 0, "opacity": 0}, {"time": 1, "opacity": 1}],
            }],
        })
        assert "style" in repaired
        assert repaired["style"]["background"] == "transparent"

    def test_repair_adds_params_from_placeholders(self) -> None:
        """从 {text} {accent} 占位符自动生成 params。"""
        repaired, _ = repair_mg_json({
            "animation_id": "x",
            "elements": [{
                "type": "text", "content": "{text}",
                "font_color": "{accent}",
                "keyframes": [{"time": 0, "opacity": 0}, {"time": 1, "opacity": 1}],
            }],
        })
        assert "params" in repaired
        assert "text" in repaired["params"]
        assert "accent" in repaired["params"]

    def test_repair_flattens_nested_properties(self) -> None:
        """将嵌套 properties 扁平化到 keyframe 顶层。"""
        repaired, _ = repair_mg_json({
            "animation_id": "x",
            "elements": [{
                "type": "text", "content": "Hi",
                "keyframes": [
                    {"time": 0, "properties": {"opacity": 0, "scale": 0.5}},
                    {"time": 1, "properties": {"opacity": 1, "scale": 1.0}},
                ],
            }],
        })
        kf = repaired["elements"][0]["keyframes"][0]
        assert kf["opacity"] == 0
        assert kf["scale"] == 0.5

    def test_repair_preserves_new_fields(self) -> None:
        """repair 对新字段容错（easing/transform_origin/glow 不被清除）。"""
        repaired, fixes = repair_mg_json({
            "animation_id": "x",
            "duration_sec": 3.0,
            "elements": [{
                "type": "text", "content": "Hi",
                "keyframes": [
                    {"time": 0, "opacity": 0},
                    {"time": 1, "opacity": 1, "easing": "back-out",
                     "transform_origin": "center bottom",
                     "text_shadow": "0 0 30px rgba(79,140,255,0.8)",
                     "letter_spacing": 4},
                ],
            }],
        })
        kf = repaired["elements"][0]["keyframes"][1]
        assert kf.get("easing") == "back-out"
        assert kf.get("transform_origin") == "center bottom"
        assert "text_shadow" in kf
        assert "letter_spacing" in kf
        assert all("removed unknown" not in f for f in fixes)

    def test_repair_removes_truly_unknown_props(self) -> None:
        """仍清除真正未知的属性（如拼写错误的属性名）。"""
        repaired, fixes = repair_mg_json({
            "animation_id": "x",
            "duration_sec": 3.0,
            "elements": [{
                "type": "text", "content": "Hi",
                "keyframes": [
                    {"time": 0, "opacity": 0},
                    {"time": 1, "opacity": 1, "opacitty": 0.5},
                ],
            }],
        })
        kf = repaired["elements"][0]["keyframes"][1]
        assert "opacitty" not in kf
        assert any("removed unknown" in f for f in fixes)

    def test_repair_preserves_new_element_types(self) -> None:
        """repair 后新元素类型关键帧完整保留。"""
        repaired, _ = repair_mg_json({
            "animation_id": "x",
            "duration_sec": 3.0,
            "elements": [{
                "type": "ring", "width": 420, "height": 420,
                "border_width": 2, "border_color": "#4f8cff",
                "keyframes": [
                    {"time": 0, "opacity": 0},
                    {"time": 3.0, "opacity": 1},
                ],
            }],
        })
        elem = repaired["elements"][0]
        assert elem["type"] == "ring"
        assert len(elem["keyframes"]) == 2

class TestDurationKeyframeAlignment:
    """E2E 2026-10-29：duration_sec 与关键帧时间必须对齐，否则合法设计被判坏 → 模板兜底。"""

    def test_infers_duration_from_keyframes(self) -> None:
        mg = {
            "animation_id": "mg_x",
            "elements": [{
                "type": "text", "content": "四格加码",
                "keyframes": [{"time": 0, "opacity": 0}, {"time": 6.0, "opacity": 1}],
            }],
        }
        fixed, fixes = repair_mg_json(dict(mg))
        assert fixed["duration_sec"] >= 6.0
        assert any("Inferred duration_sec" in f for f in fixes)
        ok, errors = validate_mg_json(fixed)
        assert ok, errors

    def test_clamps_out_of_range_keyframes(self) -> None:
        mg = {
            "animation_id": "mg_y", "duration_sec": 3.0,
            "elements": [{
                "type": "text", "content": "b",
                "keyframes": [{"time": 0, "opacity": 0}, {"time": 5.0, "opacity": 1}],
            }],
        }
        fixed, fixes = repair_mg_json(dict(mg))
        assert [k["time"] for k in fixed["elements"][0]["keyframes"]] == [0, 3.0]
        assert any("clamped" in f.lower() for f in fixes)
        ok, errors = validate_mg_json(fixed)
        assert ok, errors

    def test_zero_duration_uses_keyframe_span(self) -> None:
        mg = {
            "animation_id": "mg_z", "duration_sec": 0,
            "elements": [{
                "type": "line", "keyframes": [{"time": 0, "width": 0}, {"time": 4.5, "width": 400}],
            }],
        }
        fixed, _ = repair_mg_json(dict(mg))
        assert fixed["duration_sec"] >= 4.5


class TestB04ValidatorContractRegressions:
    """B0.4 回归测试：元素白名单/别名、properties 展平顺序、单调区间端点、easing 别名与深拷贝隔离。"""

    def test_element_field_whitelist_and_aliases_with_deepcopy(self) -> None:
        raw = {
            "animation_id": "mg_b04",
            "duration_sec": 2.0,
            "elements": [
                {
                    "type": "text",
                    "content": "标题",
                    "fontColor": "#ffffff",
                    "fontSize": 56,
                    "radius": 12,
                    "bogus_field": "drop_me",
                    "keyframes": [{"time": 0, "opacity": 0}, {"time": 2.0, "opacity": 1}],
                }
            ],
        }
        ok_before, errs_before = validate_mg_json(raw)
        assert ok_before is False
        assert any("bogus_field" in e for e in errs_before)

        import copy
        snapshot = copy.deepcopy(raw)
        fixed, _fixes = repair_mg_json(raw)
        assert raw == snapshot

        elem = fixed["elements"][0]
        assert elem["content"] == "标题"
        assert elem["font_color"] == "#ffffff"
        assert elem["font_size"] == 56
        assert elem["border_radius"] == 12
        assert "bogus_field" not in elem
        ok_after, errs_after = validate_mg_json(fixed)
        assert ok_after is True, errs_after

    def test_kf_properties_flattened_before_xy_to_translate(self) -> None:
        raw = {
            "animation_id": "mg_props",
            "duration_sec": 2.0,
            "elements": [
                {
                    "type": "shape",
                    "shape": "rect",
                    "keyframes": [
                        {"time": 0, "properties": {"x": 120, "y": -40, "opacity": 0}},
                        {"time": 2.0, "properties": {"x": 0, "y": 0, "opacity": 1}},
                    ],
                }
            ],
        }
        fixed, _ = repair_mg_json(raw)
        k0, k1 = fixed["elements"][0]["keyframes"]
        assert "properties" not in k0 and "x" not in k0 and "y" not in k0
        assert k0["translate_x"] == 120 and k0["translate_y"] == -40
        assert k1["translate_x"] == 0 and k1["translate_y"] == 0
        ok, errs = validate_mg_json(fixed)
        assert ok is True, errs

    def test_monotonic_and_strict_endpoints_validation(self) -> None:
        missing_start = {
            "animation_id": "mg_start",
            "duration_sec": 3.0,
            "width": 1920,
            "height": 1080,
            "elements": [{
                "type": "text",
                "content": "hello",
                "keyframes": [{"time": 0.4, "opacity": 0}, {"time": 3.0, "opacity": 1}],
            }],
        }
        ok_start, errs_start = validate_mg_json(missing_start, strict_endpoints=True)
        assert ok_start is False
        assert any("first keyframe time must be 0" in e for e in errs_start)

        missing_end = {
            "animation_id": "mg_end",
            "duration_sec": 3.0,
            "width": 1920,
            "height": 1080,
            "elements": [{
                "type": "text",
                "content": "hello",
                "keyframes": [{"time": 0.0, "opacity": 0}, {"time": 1.2, "opacity": 1}],
            }],
        }
        ok_strict, errs_strict = validate_mg_json(missing_end, strict_endpoints=True)
        assert ok_strict is False
        assert any("last keyframe time must equal duration_sec" in e for e in errs_strict)
        ok_relaxed, errs_relaxed = validate_mg_json(missing_end, strict_endpoints=False)
        assert ok_relaxed is True, errs_relaxed

        non_mono = {
            "animation_id": "mg_mono",
            "duration_sec": 3.0,
            "width": 1920,
            "height": 1080,
            "elements": [{
                "type": "text",
                "content": "hello",
                "keyframes": [
                    {"time": 0, "opacity": 0},
                    {"time": 1.5, "opacity": 1},
                    {"time": 1.5, "opacity": 0.8},
                    {"time": 3.0, "opacity": 1},
                ],
            }],
        }
        ok_mono, errs_mono = validate_mg_json(non_mono, strict_endpoints=False)
        assert ok_mono is False
        assert any("strictly increasing" in e for e in errs_mono)

    def test_repair_synthesizes_endpoints_dedupes_and_aliases_easing(self) -> None:
        raw = {
            "animation_id": "mg_rep",
            "duration_sec": 3.0,
            "elements": [{
                "type": "text",
                "content": "hi",
                "keyframes": [
                    {"time": 0.4, "opacity": 0.2, "easing": "snap"},
                    {"time": 4.0, "opacity": 0.5, "easing": "glide"},
                    {"time": 5.0, "opacity": 1.0, "easing": "cubic-out"},
                ],
            }],
        }
        fixed, _ = repair_mg_json(raw)
        kfs = fixed["elements"][0]["keyframes"]
        times = [k["time"] for k in kfs]
        assert times == [0, 0.4, 3.0]
        assert kfs[1]["easing"] == "ease-out"
        assert kfs[2]["easing"] == "ease-out"
        ok, errs = validate_mg_json(fixed)
        assert ok is True, errs
