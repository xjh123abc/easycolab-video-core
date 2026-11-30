r"""本地中转桥配置加载与 D 盘出片自动归档模块。

职责：
1. 安全加载并合并 `配置文件.json` 的非敏感运行参数。
2. 将云端 ComfyUI 生成的图片、视频、音频及工作流 JSON 原子归档至
   `D:\EasyColab_Outputs\ComfyUI出片\` 的规范子目录。
3. 维护 `出片总索引.json`（保留最新 2000 条记录，按时间倒序），支持 O(1) 本地命中查询与去重。
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

# 本地中转桥根目录（D:\EasyColab\本地中转桥）
BRIDGE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BRIDGE_ROOT / "配置文件.json"

# 严禁在配置或索引中持久化的敏感键名（防御性过滤）
_SENSITIVE_KEY_MARKERS = (
    "password",
    "passwd",
    "token",
    "secret",
    "apiaccesskey",
    "adminpasswordsbyurl",
    "authorization",
    "cookie",
    "密码",
    "密钥",
)

# 默认非敏感配置
DEFAULT_BRIDGE_CONFIG: dict[str, Any] = {
    "本地监听地址": "127.0.0.1",
    "本地端口": 8189,
    "输出根目录": r"D:\EasyColab_Outputs\ComfyUI出片",
    "开启静态资源本地永久缓存": True,
    "开启节点表秒开缓存": True,
    "开启出片自动归档到D盘": True,
    "开启工作流自动备份": True,
    "自动连接EasyColab云端": True,
    "一键启动时同时打开EasyColab": True,
    "启动时弹出独立桌面窗口": True,
    "云端连接超时秒数": 30,
    "说明": "本文件仅存放非敏感运行参数，严禁写入密码、Token 或 API 密钥。",
}

# 归档目录常量
CATEGORY_IMAGE = "01_图片"
CATEGORY_VIDEO = "02_视频"
CATEGORY_AUDIO = "03_音频"
CATEGORY_WORKFLOW = "04_工作流备份"
ALL_CATEGORIES = (
    CATEGORY_IMAGE,
    CATEGORY_VIDEO,
    CATEGORY_AUDIO,
    CATEGORY_WORKFLOW,
)

# 扩展名分类集合
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".avif"}
_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi"}
_AUDIO_EXTS = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac"}

# 索引保留上限与文件名
MAX_INDEX_RECORDS = 2000
INDEX_FILENAME = "出片总索引.json"

# 清洗正则
_LABEL_DISALLOWED_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9_-]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")
_WIN_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _is_sensitive_key(key: str) -> bool:
    """判断配置键名是否疑似敏感凭据字段。"""
    lowered = str(key).strip().lower()
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    """以临时文件 + fsync + os.replace 方式原子写入字节内容。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path = target_path.parent / tmp_name
    try:
        with open(tmp_path, "wb") as fp:
            fp.write(data)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError:
                # 部分虚拟文件系统不支持 fsync，忽略即可
                pass
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    """以 UTF-8 美化格式原子写入 JSON 文件。"""
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(target_path, raw)


def _normalize_subfolder(subfolder: str) -> str:
    """规范化 ComfyUI 子目录字符串，消除首尾斜杠与反斜杠差异。"""
    if not subfolder:
        return ""
    return subfolder.replace("\\", "/").strip("/")


def _sanitize_remote_filename(remote_filename: str) -> str:
    """提取并清洗远端文件名，防止目录穿越与 Windows 非法字符。"""
    raw_name = Path(str(remote_filename or "").replace("\\", "/")).name
    cleaned = _WIN_ILLEGAL_CHARS_RE.sub("_", raw_name).strip(" .")
    if not cleaned:
        return "unnamed.bin"
    # 防止过长导致 Windows 路径超限，保留扩展名
    path_obj = Path(cleaned)
    stem = path_obj.stem[:120].strip(" .") or "unnamed"
    suffix = path_obj.suffix[:16]
    return f"{stem}{suffix}"


def _resolve_unique_path(directory: Path, filename: str) -> Path:
    """若目标文件名已存在，则在扩展名前追加递增序号避免覆盖。"""
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    path_obj = Path(filename)
    stem = path_obj.stem
    suffix = path_obj.suffix
    seq = 1
    while True:
        alt = directory / f"{stem}_{seq}{suffix}"
        if not alt.exists():
            return alt
        seq += 1


def load_bridge_config(config_path: Path | None = None) -> dict[str, Any]:
    r"""加载本地中转桥配置，并与默认配置安全合并。

    参数：
        config_path: 可选配置文件路径，默认读取 `D:\EasyColab\本地中转桥\配置文件.json`。

    返回：
        合并后的配置字典（已过滤任何疑似敏感键名，且做基础类型校正）。
    """
    merged: dict[str, Any] = dict(DEFAULT_BRIDGE_CONFIG)
    path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH

    if not path.is_file():
        return merged

    try:
        content = path.read_text(encoding="utf-8")
        loaded = json.loads(content)
    except (OSError, json.JSONDecodeError):
        return merged

    if not isinstance(loaded, dict):
        return merged

    for key, value in loaded.items():
        if not isinstance(key, str) or _is_sensitive_key(key):
            continue
        merged[key] = value

    # 关键数值字段做温和边界保护
    try:
        port = int(merged.get("本地端口", DEFAULT_BRIDGE_CONFIG["本地端口"]))
        if not (1 <= port <= 65535):
            port = int(DEFAULT_BRIDGE_CONFIG["本地端口"])
        merged["本地端口"] = port
    except (TypeError, ValueError):
        merged["本地端口"] = int(DEFAULT_BRIDGE_CONFIG["本地端口"])

    try:
        timeout = int(merged.get("云端连接超时秒数", DEFAULT_BRIDGE_CONFIG["云端连接超时秒数"]))
        if timeout <= 0:
            timeout = int(DEFAULT_BRIDGE_CONFIG["云端连接超时秒数"])
        merged["云端连接超时秒数"] = timeout
    except (TypeError, ValueError):
        merged["云端连接超时秒数"] = int(DEFAULT_BRIDGE_CONFIG["云端连接超时秒数"])

    if not str(merged.get("输出根目录", "")).strip():
        merged["输出根目录"] = DEFAULT_BRIDGE_CONFIG["输出根目录"]

    return merged


class OutputOrganizer:
    """D 盘出片自动分类归档、工作流备份与 O(1) 索引查询器。"""

    def __init__(self, output_root: str | Path, backup_workflow: bool = True) -> None:
        self.output_root = Path(output_root)
        self.backup_workflow = bool(backup_workflow)
        self.index_path = self.output_root / INDEX_FILENAME
        self._lock = threading.Lock()

        # 内存数据结构（均在 self._lock 保护下读写）
        self._records: list[dict[str, Any]] = []
        self._workflows: dict[str, str] = {}
        self._dedup_map: dict[tuple[str, str, int], dict[str, Any]] = {}
        self._lookup_exact: dict[tuple[str, str, str], Path] = {}
        self._lookup_loose: dict[tuple[str, str], Path] = {}

        self._ensure_directories()
        self._load_index()

    def _ensure_directories(self) -> None:
        """确保输出根目录及四大规范分类目录已创建。"""
        self.output_root.mkdir(parents=True, exist_ok=True)
        for category in ALL_CATEGORIES:
            (self.output_root / category).mkdir(parents=True, exist_ok=True)

    def _rebuild_memory_indexes(self) -> None:
        """根据当前记录列表重建 O(1) 去重表与本地文件查询表。"""
        self._dedup_map.clear()
        self._lookup_exact.clear()
        self._lookup_loose.clear()

        # self._records 按最新在前排列，因此遇到重复键时保留最新记录
        for rec in self._records:
            remote_name = str(rec.get("remote_filename", ""))
            subfolder = _normalize_subfolder(str(rec.get("subfolder", "")))
            media_type = str(rec.get("media_type", "") or "output").strip().lower()
            local_path_str = str(rec.get("local_path", ""))
            size_bytes = int(rec.get("size_bytes", 0) or 0)
            if not remote_name or not local_path_str:
                continue

            local_path = Path(local_path_str)
            dedup_key = (remote_name, subfolder, size_bytes)
            if dedup_key not in self._dedup_map:
                self._dedup_map[dedup_key] = rec

            exact_key = (remote_name, subfolder, media_type)
            if exact_key not in self._lookup_exact:
                self._lookup_exact[exact_key] = local_path

            loose_key = (remote_name, subfolder)
            if loose_key not in self._lookup_loose:
                self._lookup_loose[loose_key] = local_path

    def _load_index(self) -> None:
        """从 `出片总索引.json` 恢复历史记录与内存查询索引。"""
        if not self.index_path.is_file():
            return

        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return

        if isinstance(raw, list):
            records = [item for item in raw if isinstance(item, dict)]
            workflows: dict[str, str] = {}
        elif isinstance(raw, dict):
            raw_records = raw.get("records", raw.get("outputs", []))
            records = [item for item in raw_records if isinstance(item, dict)] if isinstance(raw_records, list) else []
            raw_workflows = raw.get("workflows", {})
            workflows = (
                {str(k): str(v) for k, v in raw_workflows.items() if k and v}
                if isinstance(raw_workflows, dict)
                else {}
            )
        else:
            return

        with self._lock:
            self._records = records[:MAX_INDEX_RECORDS]
            self._workflows = workflows
            self._rebuild_memory_indexes()

    def _persist_index_locked(self) -> None:
        """将当前索引原子持久化到 `出片总索引.json`（调用方需已持有锁）。"""
        payload = {
            "version": 1,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "records": self._records[:MAX_INDEX_RECORDS],
            "workflows": self._workflows,
        }
        _atomic_write_json(self.index_path, payload)

    @staticmethod
    def classify_folder(filename: str) -> str:
        """根据文件扩展名确定归档目录名称。"""
        ext = Path(str(filename or "")).suffix.lower()
        if ext in _IMAGE_EXTS:
            return CATEGORY_IMAGE
        if ext in _VIDEO_EXTS:
            return CATEGORY_VIDEO
        if ext in _AUDIO_EXTS:
            return CATEGORY_AUDIO
        if ext == ".json":
            return CATEGORY_WORKFLOW
        return CATEGORY_IMAGE

    @staticmethod
    def sanitize_label(label: str) -> str:
        """清洗任务名：仅保留中文字符、字母、数字、`-`、`_`，最长 32 字符。"""
        if not label:
            return ""
        text = str(label).strip()
        # 将空白替换为下划线，便于阅读
        text = re.sub(r"\s+", "_", text)
        text = _LABEL_DISALLOWED_RE.sub("", text)
        text = _MULTI_UNDERSCORE_RE.sub("_", text)
        text = text.strip("_-")
        return text[:32]

    def save_media_bytes(
        self,
        remote_filename: str,
        subfolder: str,
        media_type: str,
        data: bytes,
        task_label: str = "",
        prompt_id: str = "",
    ) -> dict[str, Any]:
        """将媒体字节流去重并原子归档至 D 盘，同时更新 `出片总索引.json`。

        返回：
            包含 `id`, `saved_at`, `date`, `category`, `remote_filename`,
            `subfolder`, `media_type`, `local_path`, `size_bytes`,
            `prompt_id`, `task_label` 的记录字典。
        """
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("data 必须为 bytes 或 bytearray 类型")
        payload_bytes = bytes(data)

        remote_name = str(remote_filename or "").strip()
        subfolder_norm = _normalize_subfolder(subfolder)
        media_type_norm = str(media_type or "output").strip().lower() or "output"
        clean_label = self.sanitize_label(task_label)
        prompt_id_str = str(prompt_id or "").strip()
        size_bytes = len(payload_bytes)

        with self._lock:
            # 1. 去重检查：(remote_filename, subfolder, len(data)) 命中且磁盘文件存在则直接复用
            dedup_key = (remote_name, subfolder_norm, size_bytes)
            existing = self._dedup_map.get(dedup_key)
            if existing is not None:
                existing_path = Path(str(existing.get("local_path", "")))
                if existing_path.is_file():
                    self._lookup_exact[(remote_name, subfolder_norm, media_type_norm)] = existing_path
                    self._lookup_loose[(remote_name, subfolder_norm)] = existing_path
                    return dict(existing)

            # 2. 计算规范归档路径：<output_root>/<category>/<YYYY-MM-DD>/<HHMMSS>_<label>_<safe_remote_name>
            now = datetime.now()
            date_str = now.strftime("%Y-%m-%d")
            time_str = now.strftime("%H%M%S")
            category = self.classify_folder(remote_name)
            safe_remote_name = _sanitize_remote_filename(remote_name)

            if clean_label:
                target_filename = f"{time_str}_{clean_label}_{safe_remote_name}"
            else:
                target_filename = f"{time_str}_{safe_remote_name}"

            target_dir = self.output_root / category / date_str
            target_dir.mkdir(parents=True, exist_ok=True)
            target_path = _resolve_unique_path(target_dir, target_filename)

            # 3. 原子写入媒体文件
            _atomic_write_bytes(target_path, payload_bytes)

            # 4. 构造记录并更新内存及磁盘索引（最新在前，最多保留 2000 条）
            record: dict[str, Any] = {
                "id": uuid.uuid4().hex[:12],
                "saved_at": now.isoformat(timespec="seconds"),
                "date": date_str,
                "category": category,
                "remote_filename": remote_name,
                "subfolder": subfolder_norm,
                "media_type": media_type_norm,
                "local_path": str(target_path),
                "size_bytes": size_bytes,
                "prompt_id": prompt_id_str,
                "task_label": clean_label,
            }

            self._records.insert(0, record)
            if len(self._records) > MAX_INDEX_RECORDS:
                self._records = self._records[:MAX_INDEX_RECORDS]
                self._rebuild_memory_indexes()
            else:
                self._dedup_map[dedup_key] = record
                self._lookup_exact[(remote_name, subfolder_norm, media_type_norm)] = target_path
                self._lookup_loose[(remote_name, subfolder_norm)] = target_path

            self._persist_index_locked()
            return dict(record)

    def save_workflow_json(
        self,
        prompt_id: str,
        workflow_data: dict[str, Any],
        task_label: str = "",
    ) -> Optional[Path]:
        """按 prompt_id 去重并原子备份工作流 JSON 至 `04_工作流备份/YYYY-MM-DD/`。"""
        if not self.backup_workflow:
            return None
        if not isinstance(workflow_data, dict):
            raise TypeError("workflow_data 必须为 dict 类型")

        prompt_id_str = str(prompt_id or "").strip()
        clean_label = self.sanitize_label(task_label)

        with self._lock:
            if prompt_id_str:
                existing_str = self._workflows.get(prompt_id_str)
                if existing_str:
                    existing_path = Path(existing_str)
                    if existing_path.is_file():
                        return existing_path

            now = datetime.now()
            date_str = now.strftime("%Y-%m-%d")
            time_str = now.strftime("%H%M%S")

            if clean_label:
                filename = f"{time_str}_{clean_label}_工作流.json"
            else:
                filename = f"{time_str}_工作流.json"

            target_dir = self.output_root / CATEGORY_WORKFLOW / date_str
            target_dir.mkdir(parents=True, exist_ok=True)
            target_path = _resolve_unique_path(target_dir, filename)

            _atomic_write_json(target_path, workflow_data)

            if prompt_id_str:
                self._workflows[prompt_id_str] = str(target_path)
                # 防止工作流字典无限膨胀，保留最新 5000 条映射
                if len(self._workflows) > 5000:
                    overflow = len(self._workflows) - 5000
                    for old_key in list(self._workflows.keys())[:overflow]:
                        self._workflows.pop(old_key, None)
                self._persist_index_locked()

            return target_path

    def find_local_file(
        self,
        remote_filename: str,
        subfolder: str = "",
        media_type: str = "output",
    ) -> Optional[Path]:
        """通过内存索引 O(1) 查找已归档的本地文件路径，并校验文件实际存在。"""
        remote_name = str(remote_filename or "").strip()
        if not remote_name:
            return None
        subfolder_norm = _normalize_subfolder(subfolder)
        media_type_norm = str(media_type or "").strip().lower()

        with self._lock:
            exact_key = (remote_name, subfolder_norm, media_type_norm or "output")
            path = self._lookup_exact.get(exact_key)
            if path is not None:
                if path.is_file():
                    return path
                self._lookup_exact.pop(exact_key, None)

            if not media_type_norm:
                loose_key = (remote_name, subfolder_norm)
                loose_path = self._lookup_loose.get(loose_key)
                if loose_path is not None:
                    if loose_path.is_file():
                        return loose_path
                    self._lookup_loose.pop(loose_key, None)

        return None

    def list_recent_outputs(self, limit: int = 30) -> list[dict[str, Any]]:
        """返回最近归档的媒体记录列表（按时间倒序）。"""
        safe_limit = max(0, int(limit))
        if safe_limit == 0:
            return []
        with self._lock:
            return [dict(rec) for rec in self._records[:safe_limit]]

    def get_stats(self) -> dict[str, Any]:
        """返回当前归档根目录的汇总统计信息。"""
        with self._lock:
            by_category: dict[str, int] = {cat: 0 for cat in ALL_CATEGORIES}
            total_bytes = 0
            counted_paths: set[str] = set()

            for rec in self._records:
                cat = str(rec.get("category", CATEGORY_IMAGE))
                if cat not in by_category:
                    by_category[cat] = 0
                by_category[cat] += 1
                total_bytes += int(rec.get("size_bytes", 0) or 0)
                local_path = str(rec.get("local_path", ""))
                if local_path:
                    counted_paths.add(local_path)

            # 将通过 save_workflow_json 备份的工作流计入 04_工作流备份 统计
            for wf_path_str in self._workflows.values():
                if wf_path_str in counted_paths:
                    continue
                wf_path = Path(wf_path_str)
                if wf_path.is_file():
                    by_category[CATEGORY_WORKFLOW] += 1
                    try:
                        total_bytes += wf_path.stat().st_size
                    except OSError:
                        pass

            return {
                "output_root": str(self.output_root),
                "total_count": len(self._records),
                "total_size_mb": round(total_bytes / (1024 * 1024), 3),
                "by_category": by_category,
            }
