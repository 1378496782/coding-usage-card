#!/usr/bin/env python3
"""图表页的皮肤：每套皮肤一个目录，里面放着它的 skin.json 和背景图

    skins/<名字>/skin.json    叫什么、图标、深浅跟不跟着系统、各种颜色（写法见 README 的「皮肤」一节）
    skins/<名字>/bg-*.jpg     背景图，可以深色、浅色各一张

目录名就是皮肤的 id。加一套皮肤就是加一个目录，不用改代码。「跟随系统」是内置的，不在目录里，
总是排在第一个：没有背景图，深浅跟着系统，颜色是 chart.html 里写死的那组。

选了哪套、背景多浓记在 .cache/skin.json 里（{"id": 皮肤 id, "density": 0 到 100}）：图表页右上角的
下拉改它，菜单栏图标的图标跟着它换。server.py 和 menubar.py 两个进程都用这一个文件，所以每次都
现读磁盘，不做缓存。
"""
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKINS = HERE / "skins"
CHOICE = HERE / ".cache" / "skin.json"
TOOLS = ("ZCode", "Codex", "Claude Code")  # chart 里要有这三个工具各自的色阶，名字和 /data.json 里的工具一致
PICTURES = (".jpg", ".jpeg", ".png", ".webp")

DEFAULT = {"id": "default", "name": "跟随系统", "icon": ":bolt.fill:", "emoji": "⚡",
           "mode": "auto", "order": 0, "palette": {}, "chart": {}, "bg": {}}
# 背景浓淡的默认值（0 最淡，卡片不透明；100 最浓，卡片三成五不透明）。这个数下卡片七成多不透明，
# 字读得清，图隔着卡片隐约透出来。chart.html 里有一份一样的，两处要一起改
DEFAULT_DENSITY = 43
# id 会拼进路径和网址，只能是小写字母、数字、连字符，别的一律不认
VALID_ID = re.compile(r"[a-z0-9][a-z0-9-]*")
VARIABLE = re.compile(r"--[a-z0-9-]+")
COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def folder(skin_id: str):
    """一套皮肤的目录；id 写得不对返回 None"""
    return SKINS / skin_id if isinstance(skin_id, str) and VALID_ID.fullmatch(skin_id) else None


def _shades(row, tool: str) -> list:
    """一个工具的色阶：2 到 12 个 #rrggbb，第一个是这个工具自己的颜色"""
    if not (isinstance(row, list) and 2 <= len(row) <= 12
            and all(isinstance(c, str) and COLOR.fullmatch(c) for c in row)):
        raise ValueError(f"chart 里 {tool} 要是 2 到 12 个 #rrggbb")
    return [c.lower() for c in row]


def _read(path: Path) -> dict:
    """读一套皮肤的 skin.json，返回给页面的那份。哪一项不对都抛 ValueError，load() 据此跳过这个目录"""
    spec = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict):
        raise ValueError("skin.json 不是对象")
    skin = {"id": path.parent.name, "mode": spec.get("mode", "auto")}
    for key in ("name", "icon", "emoji"):
        value = spec.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} 没写")
        skin[key] = value.strip()
    if skin["mode"] not in ("auto", "dark"):
        raise ValueError("mode 只能是 auto 或 dark")
    order = spec.get("order", 1000)  # 右上角下拉里的顺序，小的在前；没写的排在后面
    if isinstance(order, bool) or not isinstance(order, int):
        raise ValueError("order 要是整数")
    skin["order"] = order
    # 颜色：深浅跟着系统的两套都要有，固定深色的只要 dark 那套。键是 CSS 变量名，值原样给页面
    given = spec.get("palette")
    if not isinstance(given, dict):
        raise ValueError("没有 palette")
    skin["palette"] = {}
    for tone in (("dark",) if skin["mode"] == "dark" else ("light", "dark")):
        colors = given.get(tone)
        if not isinstance(colors, dict) or not colors:
            raise ValueError(f"palette 里没有 {tone}")
        for key, value in colors.items():
            if not (isinstance(key, str) and VARIABLE.fullmatch(key)
                    and isinstance(value, str) and value.strip()):
                raise ValueError(f"palette.{tone} 里有不对的一项：{key!r}")
            skin["palette"].setdefault(tone, {})[key] = value.strip()
    # 图表里三个工具各自的色阶，和并成「其他」时用的灰
    chart = spec.get("chart")
    if not isinstance(chart, dict):
        raise ValueError("没有 chart")
    skin["chart"] = {tool: _shades(chart.get(tool), tool) for tool in TOOLS}
    if not (isinstance(chart.get("other"), str) and COLOR.fullmatch(chart["other"])):
        raise ValueError("chart.other 要是 #rrggbb")
    skin["chart"]["other"] = chart["other"].lower()
    # 背景图：{"light": "bg-light.jpg", "dark": "bg-dark.jpg"}。只认这个目录里的图片文件名；
    # 写了的图不在，就当这套皮肤没有那张图（照样能选，只是没有背景）
    bg = spec.get("bg", {})
    if not isinstance(bg, dict):
        raise ValueError("bg 要是对象")
    skin["bg"] = {}
    for tone, name in bg.items():
        if (tone in ("light", "dark") and isinstance(name, str) and Path(name).name == name
                and Path(name).suffix.lower() in PICTURES and (path.parent / name).is_file()):
            skin["bg"][tone] = name
    return skin


def load() -> list:
    """所有能用的皮肤：「跟随系统」排第一，其余按 skin.json 里的 order 排（没写的在后，一样大的按目录名）。
    skin.json 读不出来、内容不对的目录跳过"""
    found = [dict(DEFAULT)]
    try:
        paths = sorted(SKINS.glob("*/skin.json"))
    except OSError:
        return found
    for path in paths:
        if not VALID_ID.fullmatch(path.parent.name):
            continue
        try:
            found.append(_read(path))
        except (OSError, ValueError):  # 文件读不出来，或者 json 坏了、内容不对
            continue
    return found[:1] + sorted(found[1:], key=lambda skin: (skin["order"], skin["id"]))


def _density(value) -> int:
    """背景浓淡：0 到 100 的整数"""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        raise ValueError("density 要是 0 到 100 的整数")
    return value


def saved() -> dict:
    """记录文件里存的：{"id": 皮肤 id, "density": 背景浓淡}。
    没选过、文件读不出来、哪一项不对，那一项就是默认的。id 是不是还对应着一套皮肤，这里不管，current() 管"""
    record = {"id": DEFAULT["id"], "density": DEFAULT_DENSITY}
    try:
        stored = json.loads(CHOICE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return record
    if isinstance(stored, dict):
        if isinstance(stored.get("id"), str):
            record["id"] = stored["id"]
        try:
            record["density"] = _density(stored.get("density", DEFAULT_DENSITY))
        except ValueError:
            pass
    return record


def current(skins: list = None) -> dict:
    """现在选的那套皮肤。没选过、记的皮肤已经删了、记的东西坏了，都是「跟随系统」

    skins 是 load() 的结果；不给就自己读一遍。
    """
    skin_id = saved()["id"]
    for skin in load() if skins is None else skins:
        if skin["id"] == skin_id:
            return skin
    return dict(DEFAULT)


def choose(skin_id: str = None, density: int = None, skins: list = None) -> dict:
    """改选了哪套皮肤、背景多浓：记进 .cache/skin.json，返回新的记录 {"id", "density"}。
    两样至少给一样。没有这套皮肤、浓淡不是 0 到 100 的整数，就抛 ValueError，不动原来的记录"""
    if skin_id is None and density is None:
        raise ValueError("什么都没改")
    record = saved()
    if skin_id is not None:
        for skin in load() if skins is None else skins:
            if skin["id"] == skin_id:
                break
        else:
            raise ValueError(f"没有这套皮肤：{skin_id!r}")
        record["id"] = skin_id
    if density is not None:
        record["density"] = _density(density)
    CHOICE.parent.mkdir(parents=True, exist_ok=True)
    pending = CHOICE.with_name(CHOICE.name + ".tmp")
    pending.write_text(json.dumps(record), encoding="utf-8")
    pending.replace(CHOICE)  # 换名字是原子的，另一个进程不会读到写了一半的
    return record
