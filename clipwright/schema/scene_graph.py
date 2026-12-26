"""Typed authoring contract for deterministic motion graphics."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

AnimationMode = Literal['overlay', 'full_animation', 'motion_fx', 'talking_head']
Unit = Annotated[float, Field(ge=0, le=1)]


class Spec(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False, str_max_length=4096)


class Box(Spec):
    x: Unit
    y: Unit
    w: Unit = Field(gt=0)
    h: Unit = Field(gt=0)

    @model_validator(mode='after')
    def bounds(self):
        if self.x + self.w > 1.0000001 or self.y + self.h > 1.0000001:
            raise ValueError('region extends outside canvas')
        return self


LayoutRegion = Box | Literal['center_hero', 'top_banner', 'lower_third', 'left_panel',
                             'right_panel', 'split_left', 'split_right', 'upper_left',
                             'upper_right', 'full_bleed']


class AvoidBox(Box):
    label: str = ''


class BeatTrigger(Spec):
    id: str = ''
    trigger_sec: float = Field(ge=0)
    hold_sec: float | None = Field(default=None, ge=0)
    exit_sec: float | None = Field(default=None, ge=0)
    role: str = ''
    action: str = ''
    # Compatibility aliases emitted by clipwright.animation.beats.beats_for_duration
    at_sec: float | None = Field(default=None, ge=0)
    time_sec: float | None = Field(default=None, ge=0)
    event: str = ''
    # M4/B4.7：口播词级节拍（SpeechBeat）携带的文本与强调标记；可选，老场景不受影响
    text: str = ''
    emphasis: bool = False

    @model_validator(mode='before')
    @classmethod
    def _normalize_legacy_beat(cls, data):
        if isinstance(data, dict):
            d = dict(data)
            if d.get('trigger_sec') is None:
                for key in ('time_sec', 'at_sec'):
                    if d.get(key) is not None:
                        d['trigger_sec'] = d[key]
                        break
            if not d.get('role') and d.get('event'):
                d['role'] = str(d['event'])
            return d
        return data


class MotionPreset(Spec):
    preset: Literal['spring', 'ease_out_expo', 'overshoot', 'clip_wipe', 'path_draw', 'type_reveal']
    duration_sec: float = Field(default=0.65, gt=0)
    stiffness: float = Field(default=165, gt=0, le=2000)
    damping: float = Field(default=16, ge=0, le=100)
    mass: float = Field(default=1, ge=0.1, le=100)


class CameraSpec(Spec):
    zoom_from: float = Field(default=1, gt=0, le=16)
    zoom_to: float = Field(default=1, gt=0, le=16)
    pan_x: float = 0
    pan_y: float = 0
    easing: str = 'linear'


class Background(Spec):
    mode: Literal['transparent', 'solid', 'gradient', 'procedural_grid', 'paper_grain'] = 'transparent'
    value: str = ''
    reason: str = ''


class Bar(Spec):
    label: str
    value: float


class SceneNode(Spec):
    kind: Literal['vstack', 'hstack', 'grid', 'group', 'kinetic_headline', 'kpi_counter',
                  'bar_chart', 'progress_ring', 'comparison_cards', 'flow_steps',
                  'quote_callout', 'bullet_list', 'annotation_pointer', 'media_frame']
    id: str = ''
    beat_id: str = ''
    children: list[SceneNode] = Field(default_factory=list, max_length=64)
    gap: int = Field(default=16, ge=0)
    padding: int = Field(default=0, ge=0)
    columns: int = Field(default=2, ge=1, le=64)
    align: Literal['start', 'center', 'end', 'stretch', 'left', 'right'] = 'center'
    stagger_ms: float = Field(default=0, ge=0)
    enter: MotionPreset | None = None
    emphasis: MotionPreset | None = None
    exit: MotionPreset | None = None
    title: str = ''
    label: str = ''
    quote: str = ''
    author: str = ''
    left: str = ''
    right: str = ''
    items: list[str] = Field(default_factory=list, max_length=64)
    steps: list[str] = Field(default_factory=list, max_length=64)
    bars: list[Bar] = Field(default_factory=list, max_length=64)
    target: tuple[Unit, Unit] = (0.5, 0.5)
    value: float = 0
    from_val: float = 0
    to_val: float = 0
    decimals: int | None = Field(default=None, ge=0, le=10)
    prefix: str = ''
    suffix: str = ''
    src: str = ''

    @model_validator(mode='after')
    def check_content(self):
        if (self.kind in {'vstack', 'hstack', 'grid', 'group'}) != bool(self.children):
            raise ValueError('only containers require children')
        required = {'kinetic_headline': self.title, 'bar_chart': self.bars,
                    'comparison_cards': self.left and self.right, 'flow_steps': self.steps,
                    'quote_callout': self.quote, 'bullet_list': self.items,
                    'annotation_pointer': self.label, 'media_frame': self.src}
        if not required.get(self.kind, True):
            raise ValueError(f'missing content for {self.kind}')
        return self


class AnimationSceneGraph(Spec):
    mode: AnimationMode
    duration_sec: float = Field(gt=0)
    layer: Literal['bg_anim', 'main_anim', 'accent_anim'] = 'main_anim'
    background: Background = Field(default_factory=Background)
    region: LayoutRegion = 'center_hero'
    avoid_boxes: list[AvoidBox] = Field(default_factory=list, max_length=32)
    beats: list[BeatTrigger] = Field(default_factory=list, max_length=256)
    nodes: list[SceneNode] = Field(min_length=1, max_length=64)
    camera: CameraSpec | None = None

    @model_validator(mode='after')
    def check_tree(self):
        ids = [beat.id for beat in self.beats if beat.id]
        if len(set(ids)) != len(ids):
            raise ValueError('duplicate beat id')
        level = self.nodes
        count = 0
        for _ in range(10):
            count += len(level)
            if count > 256 or any(n.beat_id and n.beat_id not in ids for n in level):
                raise ValueError('too many nodes or unknown beat id')
            level = [child for node in level for child in node.children]
            if not level:
                return self
        raise ValueError('scene nesting exceeds ten levels')
