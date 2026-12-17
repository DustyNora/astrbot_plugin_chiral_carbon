"""从 PubChem SDF 离线提取含手性碳的分子，生成插件扩充分子库。

一次性运行的工具脚本，不属于插件运行时。

用法（需已安装 rdkit）：
    python pubchem_extract.py <SDF 或 SDF.gz 路径或 URL> [-n 200] [-o 输出路径]

示例：
    # 手动下载（或直接传 URL，脚本会用 urllib 下载到临时目录）
    python pubchem_extract.py https://ftp.ncbi.nlm.nih.gov/pubchem/Compound/CURRENT-Full/SDF/Compound_000000001_000500000.sdf.gz -n 200

输出 molbank_extra.json（默认当前目录），放入
data/plugin_data/astrbot_plugin_chiral_carbon/ 即被插件自动合并。

筛选条件（轻量题目需要）：
    - 分子量 60~500，重原子数 <= 40
    - 已确定构型的手性碳 1~3 个
    - 仅 C/N/O/S/P/F/Cl/Br/I/H 组成
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import random
import shutil
import sys
import tempfile
import urllib.request

ALLOWED_ATOMS = {"C", "N", "O", "S", "P", "F", "Cl", "Br", "I"}


def _iter_mols(path: str):
    from rdkit import Chem

    opener = gzip.open if path.lower().endswith(".gz") else open
    with opener(path, "rb") as fh:
        supplier = Chem.ForwardSDMolSupplier(fh, removeHs=True)
        for mol in supplier:
            yield mol


def _score(mol) -> int:
    """返回已确定构型的手性碳数量；不合格返回 0。"""
    from rdkit import Chem

    if mol is None:
        return 0
    try:
        if any(a.GetSymbol() not in ALLOWED_ATOMS for a in mol.GetAtoms()):
            return 0
        mw = mol.GetMolWt()
        if not (60 <= mw <= 500) or mol.GetNumHeavyAtoms() > 40:
            return 0
        centers = Chem.FindMolChiralCenters(
            mol, useLegacyImplementation=False, includeUnassigned=False
        )
        carbon_centers = [
            idx for idx, _ in centers if mol.GetAtomWithIdx(idx).GetSymbol() == "C"
        ]
        if not (1 <= len(carbon_centers) <= 3):
            return 0
        return len(carbon_centers)
    except Exception:
        return 0


def extract(src: str, limit: int, out_path: str) -> int:
    from rdkit import Chem

    tmp = None
    if src.lower().startswith(("http://", "https://")):
        print(f"下载 {src} ...")
        tmp = tempfile.NamedTemporaryFile(suffix=os.path.basename(src), delete=False)
        with urllib.request.urlopen(src) as resp, open(tmp.name, "wb") as f:
            shutil.copyfileobj(resp, f, 1 << 20)
        src = tmp.name
        print(f"已下载到 {src}")

    picked = []
    scanned = 0
    try:
        for mol in _iter_mols(src):
            scanned += 1
            n = _score(mol)
            if n:
                picked.append(
                    {
                        "name": f"CID-{mol.GetProp('_Name').strip() or scanned}",
                        "smiles": Chem.MolToSmiles(mol, isomericSmiles=True),
                        "chiral": n,
                    }
                )
            if scanned % 5000 == 0:
                print(f"已扫描 {scanned} 个分子，命中 {len(picked)}")
    finally:
        if tmp is not None:
            os.unlink(tmp.name)

    if not picked:
        print("未命中任何符合条件的分子。")
        return 1

    random.shuffle(picked)
    picked = picked[:limit]
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"molecules": picked}, f, ensure_ascii=False, indent=0)
    print(f"完成：扫描 {scanned}，命中 {len(picked)} → {out_path}")
    print("将该文件放入 data/plugin_data/astrbot_plugin_chiral_carbon/ 即可。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PubChem SDF → 插件扩充分子库")
    parser.add_argument("source", help="SDF / SDF.gz 本地路径或 URL")
    parser.add_argument("-n", "--limit", type=int, default=200, help="最多提取分子数")
    parser.add_argument(
        "-o", "--output", default="molbank_extra.json", help="输出 JSON 路径"
    )
    args = parser.parse_args()
    return extract(args.source, args.limit, args.output)


if __name__ == "__main__":
    sys.exit(main())
