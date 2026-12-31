"""Office scenes in the order stored on conversations."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Scene:
    key: str
    name: str
    accent: str


SCENES = (
    Scene("studio", "晴空工坊", "#d48a32"),
    Scene("sakura", "樱雨茶屋", "#df7394"),
    Scene("orbit", "星环空间站", "#7762cd"),
    Scene("reef", "深海研究所", "#208abd"),
    Scene("forest", "林间树屋", "#459261"),
    Scene("neon", "霓虹天台", "#cf45b6"),
    Scene("snow", "雪岭木屋", "#739cc7"),
    Scene("oasis", "沙海行宫", "#cc6636"),
    Scene("library", "月光书阁", "#80547b"),
    Scene("coast", "海风灯塔", "#199b95"),
)


def valid_scene(value):
    return type(value) is int and 0 <= value < len(SCENES)


# SCENES also drives the server validator and random scenes for new chats.
# Desktop-only themes are stored by stable key, never as a conversation ID.
LOCAL_SCENES = (
    Scene("aurora", "极光观测站", "#158c92"),
    Scene("airship", "云端飞艇港", "#c67635"),
    Scene("canal", "水巷灯市", "#bf4e5e"),
)
DISPLAY_SCENES = SCENES + LOCAL_SCENES


def valid_display_scene(value):
    return type(value) is int and 0 <= value < len(DISPLAY_SCENES)


@dataclass(frozen=True)
class Ambience:
    theme: str = ""
    lighting: str = "scene"
    season: str = "scene"
    weather: str = "scene"
    decor: str = "scene"
    order: tuple = ("windows", "server", "mac")

    def display_index(self, base):
        return next((i for i, s in enumerate(LOCAL_SCENES, len(SCENES)) if self.theme == s.key),
                    base if valid_scene(base) else 0)
