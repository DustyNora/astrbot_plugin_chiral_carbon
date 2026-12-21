"""本地随机生成手性碳验证题（不依赖外部 API）。

流程：
  1. 从分子库（molbank）随机挑选一个含手性碳的分子
  2. RDKit 绘制 2D 结构图（Cairo PNG）
  3. PIL 叠加区域网格 + 区域代号（A1~E3），并在手性碳原子位置标红 *
  4. 计算手性碳所在的区域代号作为答案

依赖 rdkit 与 pillow；任一缺失时返回 None（调用方降级）。

扩充分子库：将 {"molecules": [{"name":..., "smiles":...}, ...]} 写入
data/plugin_data/astrbot_plugin_chiral_carbon/molbank_extra.json，
可用 tools/pubchem_extract.py 从 PubChem SDF 离线提取生成。
"""

from __future__ import annotations

import base64
import io
import math
import os
import random
import re
from typing import Dict, List, Optional, Tuple

from astrbot.api import logger

try:
    from PIL import Image, ImageDraw, ImageFont

    _HAS_PIL = True
except Exception:  # pragma: no cover
    _HAS_PIL = False

_RDKIT_IMPORT_ERROR = ""
try:
    from rdkit import Chem
    from rdkit.Chem import AllChem
    from rdkit.Chem.Draw import rdMolDraw2D

    _HAS_RDKIT = True
except Exception as _rdkit_err:  # pragma: no cover
    _HAS_RDKIT = False
    _RDKIT_IMPORT_ERROR = f"{type(_rdkit_err).__name__}: {_rdkit_err}"


def refresh_dependencies() -> None:
    """重新尝试导入 rdkit / PIL（WebUI 快捷安装完成后调用，无需重启插件）。"""
    global _HAS_PIL, _HAS_RDKIT, _RDKIT_IMPORT_ERROR
    global Image, ImageDraw, ImageFont, Chem, AllChem, rdMolDraw2D
    if not _HAS_PIL:
        try:
            from PIL import Image, ImageDraw, ImageFont  # noqa: F401

            _HAS_PIL = True
        except Exception:
            pass
    if not _HAS_RDKIT:
        try:
            from rdkit import Chem  # noqa: F401
            from rdkit.Chem import AllChem  # noqa: F401
            from rdkit.Chem.Draw import rdMolDraw2D  # noqa: F401

            _HAS_RDKIT = True
            _RDKIT_IMPORT_ERROR = ""
        except Exception as e:
            _RDKIT_IMPORT_ERROR = f"{type(e).__name__}: {e}"

try:  # 插件包内使用相对导入；独立测试脚本回退为直接导入
    from .carbon_api import CarbonQuestion
    from . import molbank
except ImportError:  # pragma: no cover
    from carbon_api import CarbonQuestion
    import molbank

_FONT_CANDIDATES = (
    "arial.ttf",
    "DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
)


def _load_font(size: int):
    for path in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def _chiral_carbon_indices(mol) -> List[int]:
    """与 chiral.py 一致的手性碳检测（只取已确定构型的碳原子）。"""
    from rdkit.Chem import rdCIPLabeler

    try:
        centers = Chem.FindMolChiralCenters(
            mol, useLegacyImplementation=False, includeUnassigned=False
        )
    except Exception:
        centers = Chem.FindMolChiralCenters(
            mol, useLegacyImplementation=True, includeUnassigned=False
        )
    try:
        rdCIPLabeler.AssignCIPLabels(mol)
    except Exception:
        pass
    out = []
    for idx, _config in centers:
        atom = mol.GetAtomWithIdx(idx)
        if atom.GetSymbol() == "C":
            out.append(idx)
    return out


def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def _region_of(x: float, y: float, cell_w: float, cell_h: float, cols: int, rows: int) -> str:
    col = _clamp(int(x / cell_w), 0, cols - 1)
    row = _clamp(int(y / cell_h), 0, rows - 1)
    return f"{chr(65 + col)}{row + 1}"


# 数量配置："3"=固定 3；"2-4"=区间随机；""/"auto"/"0"=不限制
_COUNT_SPEC_RE = re.compile(r"^(\d+)(?:-(\d+))?$")


def parse_chiral_count_spec(spec: object) -> Optional[Tuple[int, int]]:
    """解析手性碳区域数量配置，返回 (lo, hi)；不限制时返回 None。"""
    s = str(spec or "").strip().lower()
    if not s or s in ("auto", "any", "*", "0"):
        return None
    m = _COUNT_SPEC_RE.match(s)
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
    if lo > hi:
        lo, hi = hi, lo
    # 区域网格上限保护（默认 5x3=15 格，超出必然无解）
    return _clamp(lo, 1, 15), _clamp(hi, 1, 15)


# 手性碳数量缓存（SMILES -> 数量），避免重复做 CIP 标注
_chiral_count_cache: Dict[str, int] = {}


def _chiral_center_count(smiles: str) -> int:
    """分子的手性碳原子数量（解析失败记 0）。"""
    cnt = _chiral_count_cache.get(smiles)
    if cnt is not None:
        return cnt
    mol = Chem.MolFromSmiles(smiles) if _HAS_RDKIT else None
    cnt = len(_chiral_carbon_indices(mol)) if mol is not None else 0
    _chiral_count_cache[smiles] = cnt
    return cnt


def _render(smiles: str, cols: int, rows: int, size: int) -> Optional[Tuple[str, List[str]]]:
    """绘制题目图片：
    - 画布比例 564:766（竖版，格子为竖长方形）
    - 棋盘灰白底（灰块 RGB 224），(行+列) 为奇数的格子填灰
    - 区域代号：白底灰字 (160)、灰底白字，位于格子左上角
    - 显式氢、黑白配色、无楔形键，手性碳用 atomNote 标 *
    返回 (base64, regions)；失败返回 None。"""
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None

    chiral_idx = _chiral_carbon_indices(mol)
    if not chiral_idx:
        return None

    try:
        # 显式画出全部氢原子（AddHs 追加原子，原索引不变），
        # 去掉立体楔形键、使用普通键线，全部原子统一黑色
        # 使用 RDKit 经典排布——环画成标准正多边形（苯环为正六边形）；
        # CoordGen 排布会把环画歪，不采用
        from rdkit.Chem import rdmolops, rdDepictor
        from rdkit.Geometry import Point3D

        mol = Chem.AddHs(mol)
        rdmolops.RemoveStereochemistry(mol)

        # 画布比例固定为 564:766
        w = int(size)
        h = int(round(size * 766.0 / 564.0))
        cell_w = w / cols
        cell_h = h / rows

        # 手性碳标注 *（RDKit atomNote，原子旁的小星号）
        for idx in chiral_idx:
            mol.GetAtomWithIdx(idx).SetProp("atomNote", "*")

        # 先按经典排布生成 2D 坐标（环为标准正多边形），再按画布比例旋转：
        # 宽扁分子画到竖版画布会被压在中间一行（手性碳聚在少数格子），
        # 旋转 90° 后构图与 564:766 画布更匹配、能铺满多个区域
        rdDepictor.Compute2DCoords(mol)
        conf = mol.GetConformer()
        _xs = [conf.GetAtomPosition(i).x for i in range(mol.GetNumAtoms())]
        _ys = [conf.GetAtomPosition(i).y for i in range(mol.GetNumAtoms())]
        _mw, _mh = max(_xs) - min(_xs), max(_ys) - min(_ys)
        if _mw > 0 and _mh > 0:
            canvas_ratio = w / h
            ratio = _mw / _mh
            # 在原始朝向与旋转 90° 之间选择长宽比更接近画布比例的一种
            if abs(math.log(ratio / canvas_ratio)) > abs(
                math.log((1.0 / ratio) / canvas_ratio)
            ):
                for i in range(mol.GetNumAtoms()):
                    p = conf.GetAtomPosition(i)
                    conf.SetAtomPosition(i, Point3D(-p.y, p.x, p.z))

        # 透明背景绘制分子，便于叠加棋盘底色
        drawer = rdMolDraw2D.MolDraw2DCairo(w, h)
        opts = drawer.drawOptions()
        opts.clearBackground = False  # 背景透明
        opts.useBWAtomPalette()  # 黑白原子配色
        opts.bondLineWidth = max(2, round(w / 564 * 3))
        opts.padding = 0.05  # 分子撑满画布
        try:
            # 星号与原子字号同高、纯黑
            opts.annotationFontScale = 1.0
            opts.setAtomNoteColour((0, 0, 0))
        except Exception:
            pass
        drawer.DrawMolecule(rdMolDraw2D.PrepareMolForDrawing(mol))
        drawer.FinishDrawing()
        mol_img = Image.open(io.BytesIO(drawer.GetDrawingText())).convert("RGBA")

        # 棋盘灰白底色（(行+列) 为奇数的格子填灰）
        img = Image.new("RGB", (w, h), (255, 255, 255))
        board = ImageDraw.Draw(img)
        for r in range(rows):
            for c in range(cols):
                if (r + c) % 2 == 1:
                    board.rectangle(
                        [c * cell_w, r * cell_h, (c + 1) * cell_w - 1, (r + 1) * cell_h - 1],
                        fill=(224, 224, 224),
                    )

        # 分子透明合成到底图上（先画代号会被分子盖住）
        img = img.convert("RGBA")
        img.alpha_composite(mol_img)
        img = img.convert("RGB")

        # 区域代号：白底灰字 / 灰底白字（6,8 偏移、字号约格子宽 0.21）
        font_code = _load_font(max(12, round(cell_w * 0.21)))
        off_x = round(cell_w * 6.0 / 112.8)
        off_y = round(cell_w * 8.0 / 112.8)
        draw = ImageDraw.Draw(img)
        for r in range(rows):
            for c in range(cols):
                code = f"{chr(65 + c)}{r + 1}"
                on_gray = (r + c) % 2 == 1
                draw.text(
                    (c * cell_w + off_x, r * cell_h + off_y),
                    code,
                    fill=(255, 255, 255) if on_gray else (160, 160, 160),
                    font=font_code,
                )

        # 计算手性碳所在区域（星号已由 RDKit atomNote 绘制）
        chiral_regions = set()
        for idx in chiral_idx:
            try:
                p = drawer.GetDrawCoords(idx)
                x, y = float(p.x), float(p.y)
            except Exception:
                continue
            chiral_regions.add(_region_of(x, y, cell_w, cell_h, cols, rows))

        if not chiral_regions:
            return None

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return b64, sorted(chiral_regions)
    except Exception as e:
        logger.warning("[chiral] 本地题目渲染失败：%s", e)
        return None


def generate_local_question(
    cols: str = "ABCDE",
    rows: int = 3,
    size: int = 480,
    exclude_smiles: str = "",
    chiral_count: str = "",
) -> Optional[CarbonQuestion]:
    """随机生成一道本地手性碳验证题。

    Args:
        cols: 列代号字符串（与按钮网格一致，如 "ABCDE"）
        rows: 行数
        size: 输出图片边长（像素，正方形）
        exclude_smiles: 尽量避免重复的上一个分子的 SMILES
        chiral_count: 手性碳区域数量配置——"3"=固定 3 个、"2-4"=区间随机、
            留空/"auto"=完全随机（由分子库自然分布决定）

    Returns:
        CarbonQuestion；RDKit/PIL 缺失、渲染失败或分子库为空时返回 None。
    """
    if not (_HAS_RDKIT and _HAS_PIL):
        refresh_dependencies()  # 可能刚通过 WebUI 安装了依赖
    if not (_HAS_RDKIT and _HAS_PIL):
        missing = []
        if not _HAS_RDKIT:
            missing.append("rdkit" + (f"（{_RDKIT_IMPORT_ERROR}）" if _RDKIT_IMPORT_ERROR else ""))
        if not _HAS_PIL:
            missing.append("pillow")
        logger.warning(
            "[chiral] 本地题源不可用：缺少 %s，"
            "请在 AstrBot 运行环境安装（WebUI 操作台可一键安装）",
            "、".join(missing),
        )
        return None

    cols = [c for c in str(cols).strip().upper() if c.isalnum()]
    try:
        rows = max(1, int(rows))
    except (TypeError, ValueError):
        rows = 3
    if not cols:
        cols = list("ABCDE")

    spec = parse_chiral_count_spec(chiral_count)
    mols = molbank.all_molecules()
    attempts = 8
    if spec is not None:
        lo, hi = spec
        # 只按“手性碳数 >= 下限”过滤：多个手性碳可能同格，渲染后再按区域数验收
        pool = [
            m
            for m in mols
            if m["smiles"] != exclude_smiles
            and _chiral_center_count(m["smiles"]) >= lo
        ]
        if not pool:
            logger.warning(
                "[chiral] 分子库中没有含 >=%s 个手性碳的分子，退回完全随机",
                chiral_count,
            )
        else:
            mols = pool
            attempts = 16  # 区域数需逐一验收，多试几次

    # 随机打乱候选（一次完整遍历，不重复），避免同一失败分子被反复抽中
    pool_order = [m for m in mols if m["smiles"] != exclude_smiles]
    random.shuffle(pool_order)
    for picked in pool_order[:attempts]:
        result = _render(picked["smiles"], len(cols), rows, size)
        if result is None:
            continue
        b64, regions = result
        if spec is not None and not (spec[0] <= len(regions) <= spec[1]):
            continue  # 多个手性碳同格导致区域数偏少，重试
        logger.info(
            "[chiral] 本地出题成功：%s（答案区域：%s）",
            picked.get("name", picked["smiles"]),
            ",".join(regions),
        )
        return CarbonQuestion(base64=b64, regions=regions)

    # 配置了数量但连续重试失败时，退回完全随机保证出题可用
    if spec is not None:
        logger.warning("[chiral] 按数量 %s 出题连续失败，退回完全随机", chiral_count)
        return generate_local_question(
            cols="".join(cols), rows=rows, size=size, exclude_smiles=exclude_smiles
        )

    logger.warning("[chiral] 本地出题连续失败（分子库或渲染异常）")
    return None
