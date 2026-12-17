"""手性碳（手性中心）检测核心逻辑。

本模块负责解析 SMILES 结构式，识别其中的手性碳原子（sp3 碳、连接四个不同取代基），
并基于 CIP 规则判定每个手性中心的 R/S 构型。

设计要点：
- 首选使用 RDKit 完成可靠的化学计算。
- RDKit 不可用时，回退到纯文本 / 基于原子连接的手性判断（不含 R/S 精确判定），
  保证插件在无 RDKit 环境下仍可用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class ChiralCenter:
    """单个手性中心的信息。"""

    atom_index: int  # RDKit 原子索引（0 基）
    atom_label: str  # 展示用的原子编号（1 基，如 C3）
    configuration: str  # "R" / "S" / "?"（未知或非四面体手性）
    neighbors: List[str]  # 四个取代基描述
    symbol: str = "C"  # 原子符号，通常为 C


@dataclass
class ChiralAnalysis:
    """一次手性验证的完整结果。"""

    smiles: str
    canonical_smiles: str
    formula: str
    mol_weight: float
    num_chiral_centers: int
    chiral_centers: List[ChiralCenter] = field(default_factory=list)
    is_chiral: bool = False  # 是否存在手性中心
    is_meso: bool = False  # 是否为内消旋体（有手性中心但整体无手性）
    has_stereo_info: bool = False  # SMILES 中是否包含立体化学信息
    error: Optional[str] = None


def _rdkit_available() -> bool:
    """检测 RDKit 是否可用。"""
    try:
        import rdkit  # noqa: F401

        return True
    except Exception:
        return False


def _describe_neighbor(mol, atom, neighbor_atom) -> str:
    """用可读文本描述一个取代基（供文本模式输出）。"""
    symbol = neighbor_atom.GetSymbol()
    # 连接数（含氢）用于粗略判断取代基规模
    degree = neighbor_atom.GetDegree()
    return f"{symbol}({degree})"


def analyze_chirality(smiles: str) -> ChiralAnalysis:
    """解析 SMILES 并分析手性碳。

    返回 ChiralAnalysis；任何解析失败都会写入 result.error 而非抛出异常。
    """
    if not smiles or not smiles.strip():
        result = ChiralAnalysis(
            smiles=smiles or "",
            canonical_smiles="",
            formula="",
            mol_weight=0.0,
            num_chiral_centers=0,
        )
        result.error = "SMILES 为空，请提供一个有效的结构式。"
        return result

    smiles = smiles.strip()

    if _rdkit_available():
        return _analyze_with_rdkit(smiles)
    return _analyze_without_rdkit(smiles)


def _analyze_with_rdkit(smiles: str) -> ChiralAnalysis:
    """使用 RDKit 进行完整的手性分析。"""
    from rdkit import Chem
    from rdkit.Chem import Descriptors, rdMolDescriptors

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        result = ChiralAnalysis(
            smiles=smiles,
            canonical_smiles="",
            formula="",
            mol_weight=0.0,
            num_chiral_centers=0,
        )
        result.error = "无法解析该 SMILES，请检查结构式是否正确。"
        return result

    canonical = Chem.MolToSmiles(mol)
    formula = rdMolDescriptors.CalcMolFormula(mol)
    mw = Descriptors.MolWt(mol)

    has_stereo = "@" in canonical  # 立体化学信息会在 canonical SMILES 中体现

    # 使用 RDKit 官方方法找到手性中心（含未指派构型的潜在手性中心）
    from rdkit.Chem import rdCIPLabeler

    try:
        centers = Chem.FindMolChiralCenters(
            mol, useLegacyImplementation=False, includeUnassigned=True
        )
    except Exception:
        centers = Chem.FindMolChiralCenters(
            mol, useLegacyImplementation=True, includeUnassigned=True
        )

    # 通过 CIP 标签获得 R/S 构型
    try:
        rdCIPLabeler.AssignCIPLabels(mol)
        has_cip = True
    except Exception:
        has_cip = False

    chiral_centers: List[ChiralCenter] = []
    for idx, config in centers:
        atom = mol.GetAtomWithIdx(idx)
        symbol = atom.GetSymbol()

        # 构型：优先用 CIP 标签（R/S），否则用 chiral tag 推断
        final_config = "?"
        if has_cip and atom.HasProp("_CIPCode"):
            final_config = atom.GetProp("_CIPCode")
        else:
            # 回退：根据 FindMolChiralCenters 返回的 'R'/'S'/'?' 与 chiral tag
            if config in ("R", "S"):
                final_config = config
            else:
                tag = atom.GetChiralTag()
                if tag == Chem.ChiralType.CHI_TETRAHEDRAL_CW:
                    final_config = "R"
                elif tag == Chem.ChiralType.CHI_TETRAHEDRAL_CCW:
                    final_config = "S"

        neighbors = [
            _describe_neighbor(mol, atom, mol.GetAtomWithIdx(n.GetIdx()))
            for n in atom.GetNeighbors()
        ]
        chiral_centers.append(
            ChiralCenter(
                atom_index=idx,
                atom_label=f"{symbol}{idx + 1}",
                configuration=final_config,
                neighbors=neighbors,
                symbol=symbol,
            )
        )

    num = len(chiral_centers)
    is_chiral = num > 0
    # 内消旋体判定：有手性中心但理论上异构体数少于 2^n，则可能含内消旋
    is_meso = False
    if num > 0:
        try:
            from rdkit.Chem.EnumerateStereoisomers import (
                EnumerateStereoisomers,
                StereoEnumerationOptions,
            )

            opts = StereoEnumerationOptions(onlyUnassigned=False, tryEmbedding=False)
            isomers = list(EnumerateStereoisomers(mol, options=opts))
            expected = 2 ** num
            is_meso = len(isomers) < expected
        except Exception:
            is_meso = False

    return ChiralAnalysis(
        smiles=smiles,
        canonical_smiles=canonical,
        formula=formula,
        mol_weight=mw,
        num_chiral_centers=num,
        chiral_centers=chiral_centers,
        is_chiral=is_chiral,
        is_meso=is_meso,
        has_stereo_info=has_stereo,
    )


def _analyze_without_rdkit(smiles: str) -> ChiralAnalysis:
    """无 RDKit 时的降级分析：仅判断是否存在手性碳（@ 标记），无法给出 R/S 精确构型。"""
    # 手性碳在 SMILES 中以 @@ / @ 标记表示四面体手性
    has_stereo = "@" in smiles
    # 粗略统计手性中心数量（@ 或 @@ 的出现次数）
    import re

    matches = re.findall(r"@@?", smiles)
    num = len(matches)

    result = ChiralAnalysis(
        smiles=smiles,
        canonical_smiles=smiles,
        formula="",
        mol_weight=0.0,
        num_chiral_centers=num,
        chiral_centers=[],
        is_chiral=num > 0,
        is_meso=False,
        has_stereo_info=has_stereo,
    )
    if num == 0:
        result.error = (
            "未检测到明显的手性碳标记（@）。注意：本环境未安装 RDKit，"
            "仅能识别 SMILES 中显式标注的手性碳。"
        )
    else:
        result.error = (
            "已识别出手性碳标记，但本环境未安装 RDKit，无法进行精确的 R/S 构型判定。"
        )
    return result
