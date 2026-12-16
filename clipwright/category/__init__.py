"""视频类型插件（Category Plugins / 视频风格）。

每个插件封装一种视频类型的剪辑策略：镜头时长、转场偏好、动画密度等。
"""

from .base import BaseCategoryPlugin
from .cinematic_story import CinematicStoryPlugin
from .digital_review import DigitalReviewPlugin
from .explainer_animation import ExplainerAnimationPlugin
from .kichiku_fastcut import KichikuFastcutPlugin
from .knowledge_longform import KnowledgeLongformPlugin
from .lyric_mv import LyricMvPlugin
from .registry import CategoryRegistry
from .talking_head import TalkingHeadPlugin
from .vlog_daily import VlogDailyPlugin

__all__ = [
    "BaseCategoryPlugin",
    "CategoryRegistry",
    "KnowledgeLongformPlugin",
    "TalkingHeadPlugin",
    "CinematicStoryPlugin",
    "ExplainerAnimationPlugin",
    "KichikuFastcutPlugin",
    "DigitalReviewPlugin",
    "VlogDailyPlugin",
    "LyricMvPlugin",
]
