"""JSON 持久化层：群配置与验证记录。

按 AstrBot 开发原则，持久化数据存储于 data 目录（而非插件自身目录），
防止插件更新/重装时数据被覆盖：

    data/plugin_data/astrbot_plugin_chiral_carbon/
        group_configs.json   # 每个群的独立配置
        verify_records.json  # 验证记录（上限截断，用于统计）
"""

from __future__ import annotations

import json
import os
import threading
from typing import Dict, List, Optional

# 验证记录最大保留条数（超出后丢弃最旧记录）
MAX_RECORDS = 2000

DEFAULT_GROUP_CONFIG = {
    "enabled": True,
    "useCarbonMode": True,
    "hardMode": False,
    "showHint": True,
    # 题源覆盖：空字符串表示跟随全局配置
    "questionSource": "",
    "carbonApiUrl": "",
}


class Storage:
    """线程安全的 JSON 存储（AstrBot 事件循环单线程，锁仅作保险）。"""

    def __init__(self, data_dir: str):
        self._dir = data_dir
        self._lock = threading.Lock()
        os.makedirs(self._dir, exist_ok=True)
        self._group_configs_path = os.path.join(self._dir, "group_configs.json")
        self._records_path = os.path.join(self._dir, "verify_records.json")

    # ---------- 群配置 ----------

    def get_group_config(self, group_id: str) -> dict:
        """读取群配置；不存在时返回默认配置副本。"""
        with self._lock:
            configs = self._load_json(self._group_configs_path)
            cfg = configs.get(str(group_id)) if isinstance(configs, dict) else None
            if not isinstance(cfg, dict):
                return dict(DEFAULT_GROUP_CONFIG)
            merged = dict(DEFAULT_GROUP_CONFIG)
            merged.update(cfg)
            return merged

    def set_group_config(self, group_id: str, config: dict) -> None:
        with self._lock:
            configs = self._load_json(self._group_configs_path)
            if not isinstance(configs, dict):
                configs = {}
            merged = dict(DEFAULT_GROUP_CONFIG)
            merged.update({k: v for k, v in config.items() if k in DEFAULT_GROUP_CONFIG})
            configs[str(group_id)] = merged
            self._save_json(self._group_configs_path, configs)

    # ---------- 验证记录 ----------

    def all_group_configs(self) -> Dict[str, dict]:
        """读取全部群配置（已合并默认值），用于监控面板展示。"""
        with self._lock:
            configs = self._load_json(self._group_configs_path)
        if not isinstance(configs, dict):
            return {}
        out: Dict[str, dict] = {}
        for gid, cfg in configs.items():
            merged = dict(DEFAULT_GROUP_CONFIG)
            if isinstance(cfg, dict):
                merged.update(cfg)
            out[str(gid)] = merged
        return out

    def add_record(self, record: dict) -> None:
        """追加一条验证记录（超出上限自动截断最旧的）。"""
        with self._lock:
            records = self._load_json(self._records_path)
            if not isinstance(records, list):
                records = []
            records.append(record)
            if len(records) > MAX_RECORDS:
                records = records[-MAX_RECORDS:]
            self._save_json(self._records_path, records)

    def get_records(self, group_id: Optional[str] = None) -> List[dict]:
        """读取验证记录，可按群过滤。"""
        with self._lock:
            records = self._load_json(self._records_path)
        if not isinstance(records, list):
            return []
        if group_id is None:
            return list(records)
        return [r for r in records if str(r.get("group_id")) == str(group_id)]

    def get_user_records(self, group_id: str, user_id: str) -> List[dict]:
        return [
            r
            for r in self.get_records(group_id)
            if str(r.get("user_id")) == str(user_id)
        ]

    def get_group_stats(self, group_id: str) -> dict:
        """聚合本群验证统计。"""
        return self.aggregate_stats(self.get_records(group_id))

    @staticmethod
    def aggregate_stats(records: List[dict]) -> dict:
        """聚合任意一组验证记录（供群统计与全局总览复用）。"""
        stats = {
            "total": len(records),
            "passed": 0,
            "failed": 0,
            "expired": 0,
            "pending": 0,
            "bypassed": 0,
            "carbon": 0,
            "math": 0,
        }
        for r in records:
            status = str(r.get("status", ""))
            vtype = str(r.get("type", ""))
            if status == "passed":
                stats["passed"] += 1
            elif status == "failed":
                stats["failed"] += 1
            elif status == "expired":
                stats["expired"] += 1
            elif status == "pending":
                stats["pending"] += 1
            elif status == "bypassed":
                stats["bypassed"] += 1
            if vtype == "carbon":
                stats["carbon"] += 1
            elif vtype == "math":
                stats["math"] += 1
        finished = stats["passed"] + stats["failed"] + stats["expired"]
        if finished > 0:
            stats["pass_rate"] = round(stats["passed"] / finished * 100, 1)
        else:
            stats["pass_rate"] = 0.0
        return stats

    def find_last_record(
        self, group_id: str, user_id: str, statuses: List[str]
    ) -> Optional[dict]:
        """查找指定用户最近一条处于指定状态的记录。"""
        for r in reversed(self.get_user_records(group_id, user_id)):
            if r.get("status") in statuses:
                return r
        return None

    # ---------- 底层读写 ----------

    def _load_json(self, path: str):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def _save_json(self, path: str, data) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
