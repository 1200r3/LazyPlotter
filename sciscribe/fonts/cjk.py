"""Chinese single-line glyph sources.

* :func:`hanzi_cjk_set` - the **default** Chinese source: 9,574 characters of
  real stroke order and direction from Make Me a Hanzi medians, shipped as
  ``data/third_party/makemeahanzi/makemeahanzi_medians_9574.jsonl.gz``
  (Arphic Public License, kept apart from the MIT code - see THIRD_PARTY_NOTICES.md);
* :func:`demo_cjk_set` - the bundled offline skeleton set (``data/demo_cjk_strokes.json``),
  centre-lines extracted from the system Noto Sans CJK font (SIL OFL 1.1); now only
  the fallback for characters the stroke-order data lacks;
* :func:`cjk_glyph_sets` - the Chinese part of the default font stack, in priority
  order (``SCISCRIBE_CJK_SOURCE`` = ``auto`` | ``makemeahanzi`` | ``noto``);
* :class:`MakeMeAHanziLoader` - parses the open-source makemeahanzi
  ``graphics.txt`` (one JSON object per line, plain or ``.gz``) and uses its stroke
  **medians** (real stroke order and direction) normalised to the 1000-UPM grid;
* :class:`SlFont` / :func:`write_slfont` - ``.slfont``, a compact binary
  single-line font with an index for O(1) random access to any glyph;
* :func:`build_cjk_strokes` - rebuild / extend the demo set from any CJK
  TrueType/OpenType font on the machine (Windows: msyh.ttc, simhei.ttf ...).
"""
from __future__ import annotations

import gzip
import json
import os
import re
import struct
from pathlib import Path

from ..config import REPO_ROOT
from .glyph import CJK_BOTTOM, CJK_TOP, Glyph, GlyphSet

DEMO_NAME = "demo_cjk_strokes.json"
SCHEMA = "sciscribe.cjk_strokes/1"


def _data_candidates() -> list[Path]:
    env = os.environ.get("SCISCRIBE_CJK_DATA")
    cands = [Path(env)] if env else []
    pkg = Path(__file__).resolve().parent.parent / "data" / DEMO_NAME
    return cands + [pkg, REPO_ROOT / "data" / DEMO_NAME]


def strokes_to_flat(strokes) -> list[list[int]]:
    return [[int(round(v)) for p in s for v in p] for s in strokes]


def flat_to_strokes(flat) -> list[list[tuple[float, float]]]:
    return [[(float(s[i]), float(s[i + 1])) for i in range(0, len(s) - 1, 2)] for s in flat]


def load_cjk_json(path) -> GlyphSet:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("schema") != SCHEMA:
        raise ValueError(f"{path}: unsupported schema {data.get('schema')!r}")
    gs = GlyphSet(f"cjk:{Path(path).name}")
    for ch, g in data["glyphs"].items():
        gs.add(Glyph(ch, float(g.get("adv", 1000)), flat_to_strokes(g["s"]), script="cjk", source=data.get("source", "")))
    gs.meta = {k: v for k, v in data.items() if k != "glyphs"}
    return gs


_DEMO: GlyphSet | None = None


def demo_cjk_set() -> GlyphSet | None:
    global _DEMO
    if _DEMO is None:
        for p in _data_candidates():
            if p.is_file():
                _DEMO = load_cjk_json(p)
                break
    return _DEMO


# ------------------------------------------------------------- makemeahanzi
class MakeMeAHanziLoader:
    """Reader for makemeahanzi ``graphics.txt`` (JSON lines with ``character``,
    ``strokes`` (outline paths) and ``medians`` (centre-lines)).

    Accepts the upstream text file or a gzip-compressed JSON-lines pack
    (``*.gz``, e.g. the bundled 9,574-character medians subset); a UTF-8 BOM
    and CRLF line ends are tolerated.  ``scale`` / ``dy`` optionally resize the
    normalised glyph about the centre of the CJK box (used by the default set
    to match the size of the previous skeleton font)."""

    SRC_SIZE = 1024.0
    SRC_TOP = 900.0  # graphics use y-up with y = 900 at the top of the em

    def __init__(self, path, scale: float = 1.0, dy: float = 0.0):
        self.path = Path(path)
        self.scale = float(scale)
        self.dy = float(dy)
        self._lines: dict[str, str] = {}
        rx = re.compile(r'"character"\s*:\s*"((?:\\u[0-9a-fA-F]{4}){1,2}|[^"\\])"')
        if self.path.suffix.lower() == ".gz":
            with gzip.open(self.path, "rb") as fh:
                text = fh.read().decode("utf-8-sig")
        else:
            text = self.path.read_text(encoding="utf-8-sig")
        for line in text.splitlines():
            m = rx.search(line)
            if m:
                ch = m.group(1)
                if ch.startswith("\\u"):
                    ch = json.loads(f'"{ch}"')
                self._lines[ch] = line
        self.count = len(self._lines)

    def chars(self) -> list[str]:
        return list(self._lines)

    def __contains__(self, ch: str) -> bool:
        return ch in self._lines

    def normalise(self, x: float, y: float) -> tuple[float, float]:
        k = (CJK_BOTTOM - CJK_TOP) / self.SRC_SIZE
        nx, ny = CJK_TOP + x * k, CJK_TOP + (self.SRC_TOP - y) * k
        if self.scale != 1.0 or self.dy:
            c = (CJK_TOP + CJK_BOTTOM) / 2.0
            nx, ny = c + (nx - c) * self.scale, c + (ny - c) * self.scale + self.dy
        return (nx, ny)

    def medians(self, ch: str) -> list | None:
        """The raw upstream medians of ``ch`` (y-up 1024 grid), or None."""
        line = self._lines.get(ch)
        return None if line is None else json.loads(line).get("medians", [])

    def glyph(self, ch: str) -> Glyph | None:
        meds = self.medians(ch)
        if meds is None:
            return None
        strokes = [[self.normalise(float(x), float(y)) for x, y in med] for med in meds]
        strokes = [s for s in strokes if len(s) >= 2]
        return Glyph(ch, 1000.0, strokes, script="cjk", source="makemeahanzi")

    def glyph_set(self) -> GlyphSet:
        gs = GlyphSet("makemeahanzi", loader=self.glyph)
        gs.available = self.chars()  # FONT-030: glyph count / coverage without decoding
        return gs

    def compile_slfont(self, out_path, chars=None) -> int:
        glyphs = [self.glyph(c) for c in (chars if chars is not None else self.chars())]
        return write_slfont(out_path, [g for g in glyphs if g is not None], name="makemeahanzi")


# Bundled stroke-order data (Arphic Public License - stays in its own folder
# with its licence files; the MIT code only reads it).
HANZI_PACK = "makemeahanzi_medians_9574.jsonl.gz"
HANZI_DIR = Path(__file__).resolve().parent.parent / "data" / "third_party" / "makemeahanzi"
# Kaiti medians sit smaller in the em than the Hei skeletons the layout metrics
# were tuned with: x1.10 about the box centre and 13 units down makes the median
# ink box of the benchmark characters match the old set (731 x 719 units, centre
# y 495), so line pitch, CJK advance and the CJK/Latin size ratio are unchanged.
HANZI_SCALE = 1.10
HANZI_DY = 13.0
CJK_SOURCES = ("auto", "makemeahanzi", "noto")


def hanzi_data_candidates() -> list[Path]:
    env = os.environ.get("SCISCRIBE_HANZI_DATA")
    cands = [Path(env)] if env else []
    cands.append(HANZI_DIR / HANZI_PACK)
    # collaboration-repo layout: projects/sciscribe/{backend/, assets/fonts/makemeahanzi/}
    cands.append(REPO_ROOT.parent / "assets" / "fonts" / "makemeahanzi" / HANZI_PACK)
    return cands


_HANZI: GlyphSet | bool | None = None  # False: looked, nothing found


def hanzi_cjk_set() -> GlyphSet | None:
    """The default Chinese glyph set (Make Me a Hanzi medians), or None if the data is absent."""
    global _HANZI
    if _HANZI is None:
        _HANZI = False
        for p in hanzi_data_candidates():
            if p.is_file():
                loader = MakeMeAHanziLoader(p, scale=HANZI_SCALE, dy=HANZI_DY)
                gs = loader.glyph_set()
                gs.meta = {"source": "makemeahanzi medians", "path": str(p), "count": loader.count,
                           "license": "Arphic-1999"}
                _HANZI = gs
                break
    return _HANZI if isinstance(_HANZI, GlyphSet) else None  # (a lazy GlyphSet has len() 0)


def cjk_glyph_sets(source: str | None = None) -> list[GlyphSet]:
    """Chinese glyph sets for the default font stack, highest priority first.

    ``auto`` (default): Make Me a Hanzi stroke order, Noto skeletons for anything
    it lacks.  ``noto``: only the skeleton set (the pre-FONT-020 behaviour).
    ``makemeahanzi``: only the stroke-order data (missing characters show as
    missing instead of silently using another style)."""
    source = (source or os.environ.get("SCISCRIBE_CJK_SOURCE") or "auto").lower()
    if source not in CJK_SOURCES:
        raise ValueError(f"unknown CJK source {source!r}; use one of {', '.join(CJK_SOURCES)}")
    sets = []
    if source in ("auto", "makemeahanzi"):
        gs = hanzi_cjk_set()
        if gs is not None:
            sets.append(gs)
        elif source == "makemeahanzi":
            raise FileNotFoundError("makemeahanzi stroke data not found; looked in: "
                                    + ", ".join(str(p) for p in hanzi_data_candidates()))
    if source in ("auto", "noto"):
        gs = demo_cjk_set()
        if gs is not None:
            sets.append(gs)
    return sets


# --------------------------------------------------------------------- .slfont
SL_MAGIC = b"SLFONT1\0"


def write_slfont(path, glyphs, name: str = "sciscribe") -> int:
    """Binary layout (little endian)::

        magic[8] 'SLFONT1\\0' | u32 count | u16 name_len | name utf-8
        index: count x (u32 codepoint, u32 offset, u32 length)   (sorted by codepoint)
        data:  per glyph: i16 advance | u16 n_strokes | per stroke: u16 n_points, n x (i16 x, i16 y)
    """
    glyphs = sorted(glyphs, key=lambda g: ord(g.char))
    blobs = []
    for g in glyphs:
        b = bytearray(struct.pack("<hH", int(round(g.advance)), len(g.strokes)))
        for s in g.strokes:
            b += struct.pack("<H", len(s))
            for x, y in s:
                b += struct.pack("<hh", int(round(x)), int(round(y)))
        blobs.append(bytes(b))
    nb = name.encode("utf-8")
    header = SL_MAGIC + struct.pack("<IH", len(glyphs), len(nb)) + nb
    index_size = 12 * len(glyphs)
    off = len(header) + index_size
    index = bytearray()
    for g, b in zip(glyphs, blobs):
        index += struct.pack("<III", ord(g.char), off, len(b))
        off += len(b)
    with open(path, "wb") as fh:
        fh.write(header + bytes(index) + b"".join(blobs))
    return len(glyphs)


class SlFont:
    """Lazy reader: only the index is parsed up front; glyphs decode on demand."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = self.path.read_bytes()
        if self.data[:8] != SL_MAGIC:
            raise ValueError(f"{path}: not an .slfont file")
        count, nlen = struct.unpack_from("<IH", self.data, 8)
        self.name = self.data[14:14 + nlen].decode("utf-8")
        pos = 14 + nlen
        self.index = {}
        for k in range(count):
            cp, off, ln = struct.unpack_from("<III", self.data, pos + 12 * k)
            self.index[chr(cp)] = (off, ln)

    def __len__(self) -> int:
        return len(self.index)

    def __contains__(self, ch: str) -> bool:
        return ch in self.index

    def glyph(self, ch: str) -> Glyph | None:
        ent = self.index.get(ch)
        if ent is None:
            return None
        off, _ = ent
        adv, ns = struct.unpack_from("<hH", self.data, off)
        p = off + 4
        strokes = []
        for _ in range(ns):
            (npt,) = struct.unpack_from("<H", self.data, p)
            p += 2
            pts = struct.unpack_from("<" + "hh" * npt, self.data, p)
            p += 4 * npt
            strokes.append([(float(pts[i]), float(pts[i + 1])) for i in range(0, len(pts), 2)])
        from .glyph import script_of

        return Glyph(ch, float(adv), strokes, script=script_of(ch), source=f"slfont:{self.name}")

    def glyph_set(self) -> GlyphSet:
        gs = GlyphSet(f"slfont:{self.name}", loader=self.glyph)
        gs.available = sorted(self.index)  # FONT-030: glyph count / coverage without decoding
        return gs


# ------------------------------------------------------------ demo-set builder
COMMON_STEM_CHARS = (
    "的一是不了人我在有他这为之大来以个中上们到说国和地也子时道出而要于就下得可你年生自会那后能对着事其里所去行过家"
    "十用发天如然作方成者多日都三小军二无同么经法当起与好看学进种将还分此心前面又定见只主没公从已知因开把些长现两"
    "实验报告原理目的仪器材料步骤数据处理误差分析结论讨论思考题测量计算公式结果记录表格图像曲线坐标直线斜率截距"
    "电阻流压源桥检计灵敏度确平均值标准偏差有效数字相绝系统随机读刻游卡尺螺旋微千光杠杆望远镜砝码钢丝杨氏模弹性形"
    "变应拉伸横截面积直径质重力加速温强体气常摩尔热律化学方程式反生成酸碱盐氧还滴溶液浓沉淀催剂衡离水解高锰钾草"
    "乙铁铜锌铝钠钙镁氢氮碳硫氯磷氨硝铵硫酸盐基物质量体积密容器管烧杯锥形瓶移液定管指示终点颜色褪紫红无色变蓝"
    "单位米千克秒安培伏特欧姆焦耳瓦特帕斯卡牛顿摄氏开尔文赫兹法拉亨利库仑功率能量动势磁场感应线圈导体半绝缘串并联"
    "联短路开关滑变阻器灯泡表示数正负极性接反损坏指针晃动难以调节灵敏整个将无法检测到微小不平衡条件必须考虑"
    "设原横受后则正应线应胡克定律可得杨氏弹性模类合成按以下当时待灵敏度定义结果相对对于一定理想全微分高锰钾标准"
    "在酸性条件下与过氧化氢弱电解质乙酸中的电离平衡常数讨论与结论要求不宜过高是因为会导致且容易表明重复出现等常"
    "用汉字应呈现自然手写细微形态差异第二三四五六七八九零百万亿个只次每各该本其它所述如图所示即故由此可见同理"
    "大学理工科综合基准测试文档供自动排版视觉验收一二用拉伸法测金属的伸长掌握光杠杆测量微小伸长量和计算正确效表达"
    "惠斯通电桥测热力学关系分析滴定电离验证高锰钾溶液在下标定测定弱电解质乙酸水其"
    "你风格默认样张字体手写笔迹校准纸张页码姓名班级学号日期成绩教师签字评分预习操作注意事项"
    "主发年动同工也能过说产种面而方后多行所民得经三之进着等部家里如化高自起小物现实加都两体制机"
    "当使点从业本去把性好应开它合还因由然外天政四那社义事平形全间样各重新线内数正心反明看又么利"
    "比或但质气第向道命此变条只没解问意建月公无系军很情最立代想已通并提直题党程展五果料象员革位"
    "入常文总次品式活设及管特件求老头基资边流路级少图山统接知较将组见计别她角期根论运农指几区强"
    "放决西被干做必战先回则任取据处府研需己深争况教状保持增减升降快慢轻粗细冷收集观察现象记录"
)


def benchmark_chars(text: str) -> str:
    seen = []
    for ch in text:
        if ("\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf") and ch not in seen:
            seen.append(ch)
    return "".join(seen)


def build_cjk_strokes(chars: str, font_path, font_index: int = 0, res: int = 160, progress=None) -> dict:
    """Extract centre-line strokes for ``chars`` from a CJK outline font."""
    from .centerline import outline_to_centerlines
    from .opentype import OpenTypeFont

    font = OpenTypeFont(font_path, font_index)
    glyphs, missing = {}, []
    for i, ch in enumerate(dict.fromkeys(chars)):
        gid = font.glyph_id(ch)
        if gid is None:
            missing.append(ch)
            continue
        strokes, _ = outline_to_centerlines(font.contours(gid), font.upm, font.ascender, res=res)
        glyphs[ch] = {"adv": 1000, "s": strokes_to_flat(strokes)}
        if progress and i % 50 == 0:
            progress(i, ch)
    return {
        "schema": SCHEMA,
        "upm": 1000,
        "box": [CJK_TOP, CJK_BOTTOM],
        "source": f"centre-lines extracted from {Path(font_path).name} by sciscribe.fonts.centerline (res={res})",
        "license": "Derived from SIL Open Font License 1.1 font data; this derived data is likewise under SIL OFL 1.1.",
        "count": len(glyphs),
        "missing": "".join(missing),
        "glyphs": glyphs,
    }


def write_cjk_json(data: dict, path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    # newline="\n": rebuilding the set on Windows (tools/build_demo_cjk.py) must not turn every line into CRLF
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("{\n")
        meta = {k: v for k, v in data.items() if k != "glyphs"}
        for k, v in meta.items():
            fh.write(f"  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)},\n")
        fh.write('  "glyphs": {\n')
        items = list(data["glyphs"].items())
        for i, (ch, g) in enumerate(items):
            fh.write(f"    {json.dumps(ch, ensure_ascii=False)}: {json.dumps(g, separators=(',', ':'))}"
                     + ("," if i < len(items) - 1 else "") + "\n")
        fh.write("  }\n}\n")
