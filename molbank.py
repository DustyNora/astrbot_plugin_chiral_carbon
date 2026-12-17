"""内置分子库：为本地随机生成手性碳验证题提供真实分子。

所有 SMILES 均带立体标注（@/@@），包含 1~6 个及以上手性碳原子，
以常见生化/医药/食品分子为主，难度与手性碳验证玩法匹配。

扩充方式：将 {"molecules": [{"name": ..., "smiles": ...}, ...]}
格式的 JSON 放入 data/plugin_data/astrbot_plugin_chiral_carbon/molbank_extra.json，
插件会与内置库合并使用。可用 tools/pubchem_extract.py 从 PubChem SDF
离线批量提取生成该文件。
"""

from __future__ import annotations

import json
import os
import random
from typing import Dict, List

# 内置分子库（名称, SMILES）
_MOLECULES: List[Dict[str, str]] = [
    # —— 氨基酸（蛋白质 20 种） ——
    {"name": "L-丙氨酸", "smiles": "C[C@H](N)C(=O)O"},
    {"name": "D-丙氨酸", "smiles": "C[C@@H](N)C(=O)O"},
    {"name": "L-缬氨酸", "smiles": "CC(C)[C@H](N)C(=O)O"},
    {"name": "L-亮氨酸", "smiles": "CC(C)C[C@H](N)C(=O)O"},
    {"name": "L-异亮氨酸", "smiles": "CC[C@H](C)[C@H](N)C(=O)O"},
    {"name": "L-苯丙氨酸", "smiles": "N[C@@H](Cc1ccccc1)C(=O)O"},
    {"name": "L-酪氨酸", "smiles": "N[C@@H](Cc1ccc(O)cc1)C(=O)O"},
    {"name": "L-色氨酸", "smiles": "N[C@@H](Cc1c[nH]c2ccccc12)C(=O)O"},
    {"name": "L-丝氨酸", "smiles": "N[C@@H](CO)C(=O)O"},
    {"name": "L-苏氨酸", "smiles": "C[C@@H](O)[C@H](N)C(=O)O"},
    {"name": "L-半胱氨酸", "smiles": "N[C@@H](CS)C(=O)O"},
    {"name": "L-蛋氨酸", "smiles": "CSCC[C@H](N)C(=O)O"},
    {"name": "L-天冬酰胺", "smiles": "N[C@@H](CC(=O)N)C(=O)O"},
    {"name": "L-谷氨酰胺", "smiles": "N[C@@H](CCC(=O)N)C(=O)O"},
    {"name": "L-天冬氨酸", "smiles": "N[C@@H](CC(=O)O)C(=O)O"},
    {"name": "L-谷氨酸", "smiles": "N[C@@H](CCC(=O)O)C(=O)O"},
    {"name": "L-赖氨酸", "smiles": "NCCCC[C@H](N)C(=O)O"},
    {"name": "L-精氨酸", "smiles": "N[C@@H](CCCNC(=N)N)C(=O)O"},
    {"name": "L-组氨酸", "smiles": "N[C@@H](Cc1c[nH]cn1)C(=O)O"},
    {"name": "L-脯氨酸", "smiles": "OC(=O)[C@@H]1CCCN1"},
    # —— 简单有机酸 / 醇 ——
    {"name": "L-乳酸", "smiles": "C[C@H](O)C(=O)O"},
    {"name": "D-乳酸", "smiles": "C[C@@H](O)C(=O)O"},
    {"name": "L-苹果酸", "smiles": "O=C(O)C[C@H](O)C(=O)O"},
    {"name": "L-酒石酸", "smiles": "OC(=O)[C@H](O)[C@@H](O)C(=O)O"},
    {"name": "扁桃酸", "smiles": "O=C(O)[C@H](O)c1ccccc1"},
    {"name": "2-丁醇", "smiles": "CC[C@H](C)O"},
    {"name": "2-甲基丁酸", "smiles": "CCC[C@H](C)C(=O)O"},
    {"name": "3-甲基己烷(手性)", "smiles": "CC[C@H](C)CCC"},
    {"name": "香茅醛", "smiles": "O=CC[C@H](C)CCC=C(C)C"},
    {"name": "R-柠檬烯", "smiles": "CC1=CCC[C@@](C1)(C=C)C"},
    {"name": "尼古丁", "smiles": "CN1CCC[C@H]1c2cccnc2"},
    # —— 糖类 ——
    {"name": "D-葡萄糖", "smiles": "OC[C@H]1O[C@H](O)[C@@H](O)[C@H](O)[C@@H]1O"},
    {"name": "D-半乳糖", "smiles": "OC[C@H]1O[C@H](O)[C@@H](O)[C@@H](O)[C@@H]1O"},
    {"name": "D-甘露糖", "smiles": "OC[C@H]1O[C@H](O)[C@H](O)[C@H](O)[C@@H]1O"},
    {"name": "D-核糖", "smiles": "OC[C@H]1O[C@@H](O)[C@H](O)[C@@H]1O"},
    {"name": "D-脱氧核糖", "smiles": "OC[C@H]1O[C@@H](O)C[C@@H]1O"},
    {"name": "D-果糖", "smiles": "OC[C@H]1O[C@H](O)[C@@H](O)[C@H](O)C1"},
    {"name": "山梨糖醇", "smiles": "OC[C@H](O)[C@@H](O)[C@H](O)[C@H](O)[C@@H](O)CO"},
    # —— 核苷 ——
    {"name": "腺苷", "smiles": "OC[C@H]1O[C@@H](N2C3=NC=NC(N)=C3N=C2)[C@H](O)[C@@H]1O"},
    {"name": "鸟苷", "smiles": "OC[C@H]1O[C@@H](N2C3=NC=NC(=O)C3=N2)[C@H](O)[C@@H]1O"},
    {"name": "胞苷", "smiles": "OC[C@H]1O[C@@H](N2C=CC(N)=NC2=O)[C@H](O)[C@@H]1O"},
    {"name": "胸苷", "smiles": "OC[C@H]1O[C@@H](N2C=C(C)C(=O)NC2=O)[C@H](O)[C@@H]1O"},
    # —— 常见药物 / 活性分子 ——
    {"name": "布洛芬", "smiles": "CC(C)Cc1ccc([C@@H](C)C(=O)O)cc1"},
    {"name": "肾上腺素", "smiles": "CNC[C@@H](O)c1ccc(O)c(CO)c1"},
    {"name": "去甲肾上腺素", "smiles": "NC[C@@H](O)c1ccc(O)c(CO)c1"},
    {"name": "左旋多巴", "smiles": "N[C@@H](Cc1ccc(O)c(O)c1)C(=O)O"},
    {"name": "维生素C", "smiles": "O=C1O[C@H](CO)[C@@H](O)C1O"},
    {"name": "D-泛酸", "smiles": "CC(C)(CO)[C@@H](O)C(=O)NCCC(=O)O"},
    {"name": "薄荷醇", "smiles": "C[C@H]1CC[C@@H](C(C)C)[C@@H](O)C1"},
    {"name": "沙利度胺", "smiles": "O=C1N(C(=O)c2ccccc21)[C@@H]3CCC(=O)NC3=O"},
    {"name": "青霉胺", "smiles": "CC(C)(S)[C@@H](N)C(=O)O"},
    # —— 高难度（6 个及以上手性碳， steroid / 糖类） ——
    {"name": "睾酮", "smiles": "C[C@]12CC[C@H]3[C@H]([C@@H]1CC[C@@H]2O)CCC4=CC(=O)CC[C@]34C"},
    {"name": "黄体酮", "smiles": "CC(=O)[C@H]1CC[C@@H]2[C@@]1(CC[C@H]3[C@H]2CCC4=CC(=O)CC[C@]34C)C"},
    {"name": "可的松", "smiles": "C[C@]12CCC(=O)C=C1CC[C@@H]3[C@@H]2C(=O)C[C@]4([C@H]3CC[C@@]4(C(=O)CO)O)C"},
    {"name": "氢化可的松", "smiles": "C[C@]12CCC(=O)C=C1CC[C@@H]3[C@@H]2[C@H](C[C@]4([C@H]3CC[C@@]4(C(=O)CO)O)C)O"},
    {"name": "泼尼松龙", "smiles": "C[C@]12C[C@@H]([C@H]3[C@H]([C@@H]1CC[C@@]2(C(=O)CO)O)CCC4=CC(=O)C=C[C@]34C)O"},
    {"name": "胆固醇", "smiles": "C[C@H](CCCC(C)C)[C@H]1CC[C@@H]2[C@@]1(CC[C@H]3[C@H]2CC=C4[C@@]3(CC[C@@H](C4)O)C)"},
    {"name": "奎宁", "smiles": "COC1=CC2=C(C=CN=C2C=C1)[C@H]([C@@H]3C[C@@H]4CCN3C[C@@H]4C=C)O"},
    {"name": "蔗糖", "smiles": "C([C@@H]1[C@H]([C@@H]([C@H]([C@H](O1)O[C@]2([C@H]([C@@H]([C@H](O2)CO)O)O)CO)O)O)O)O"},
    {"name": "麦芽糖", "smiles": "C([C@@H]1[C@H]([C@@H]([C@H]([C@H](O1)O[C@@H]2[C@H](OC([C@@H]([C@H]2O)O)O)CO)O)O)O)O"},
    {"name": "海藻糖", "smiles": "C([C@@H]1[C@H]([C@@H]([C@H]([C@H](O1)O[C@@H]2[C@@H]([C@H]([C@@H]([C@H](O2)CO)O)O)O)O)O)O)O"},
    {"name": "乳糖", "smiles": "C([C@@H]1[C@@H]([C@@H]([C@H]([C@@H](O1)O[C@@H]2[C@H](O[C@H]([C@@H]([C@H]2O)O)O)CO)O)O)O)O"},
    {"name": "纤维二糖", "smiles": "C([C@@H]1[C@H]([C@@H]([C@H]([C@@H](O1)O[C@@H]2[C@H](OC([C@@H]([C@H]2O)O)O)CO)O)O)O)O"},
    {"name": "蜜二糖", "smiles": "C([C@@H]1[C@@H]([C@@H]([C@H]([C@H](O1)OC[C@@H]2[C@H]([C@@H]([C@H](C(O2)O)O)O)O)O)O)O)O"},
    {"name": "棉子糖", "smiles": "C([C@@H]1[C@@H]([C@@H]([C@H]([C@H](O1)OC[C@@H]2[C@H]([C@@H]([C@H]([C@H](O2)O[C@]3([C@H]([C@@H]([C@H](O3)CO)O)O)CO)O)O)O)O)O)O)O"},
    {"name": "异麦芽酮糖", "smiles": "C([C@@H]1[C@H]([C@@H]([C@H]([C@H](O1)OC[C@H]([C@H]([C@@H](C(=O)CO)O)O)O)O)O)O)O"},
    {"name": "图拉糖", "smiles": "C([C@@H]1[C@H]([C@@H]([C@H]([C@H](O1)O[C@@H]([C@@H]([C@@H](CO)O)O)C(=O)CO)O)O)O)O"},
]

# 扩充库文件位置（与 storage.py 的 plugin_data 目录一致）
_EXTRA_PATH = os.path.join(
    "data", "plugin_data", "astrbot_plugin_chiral_carbon", "molbank_extra.json"
)

_EXTRA_CACHE: List[Dict[str, str]] | None = None
_EXTRA_MTIME: float = 0.0


def _load_extra() -> List[Dict[str, str]]:
    """加载扩充分子库（文件变化时自动重载）。"""
    global _EXTRA_CACHE, _EXTRA_MTIME
    try:
        mtime = os.path.getmtime(_EXTRA_PATH)
    except OSError:
        return []
    if _EXTRA_CACHE is not None and mtime == _EXTRA_MTIME:
        return _EXTRA_CACHE
    try:
        with open(_EXTRA_PATH, encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("molecules", []) if isinstance(data, dict) else data
        extra = []
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict) and it.get("smiles"):
                    extra.append(
                        {
                            "name": str(it.get("name", "未命名分子")),
                            "smiles": str(it["smiles"]).strip(),
                        }
                    )
        _EXTRA_CACHE = extra
        _EXTRA_MTIME = mtime
        return extra
    except Exception:
        return []


def all_molecules() -> List[Dict[str, str]]:
    """内置库 + 扩充库的全部分子。"""
    return _MOLECULES + _load_extra()


def pick_random(
    exclude_smiles: str = "", pool: List[Dict[str, str]] | None = None
) -> Dict[str, str]:
    """随机挑一个分子（尽量避开上一次的分子）。

    Args:
        exclude_smiles: 上一次分子的 SMILES，抽取时尽量避开
        pool: 可选的候选子集（如按手性碳数量过滤后的列表）；为空/None 时用全库
    """
    mols = list(pool) if pool else all_molecules()
    if not mols:
        return {"name": "乳酸", "smiles": "C[C@H](O)C(=O)O"}
    candidates = [m for m in mols if m["smiles"] != exclude_smiles] or mols
    return random.choice(candidates)
