"""Task 20 · 缩略图存储接口抽象（本地目录默认 / 对象存储同签名）。

两种实现走**同一接口、同一方法签名**：本地目录（默认）与对象存储
（内存键值，模拟 S3/OSS 的 put/get/delete/size 语义，不依赖真实云 SDK，也不连真实生产库）。
业务层只依赖 StorageBackend，切换后端不改调用代码；选择由 PACS_STORAGE_BACKEND 决定。

错误码：未知后端用字符串字面量 STORAGE_BACKEND_UNKNOWN（errors.py 暂无专用常量，汇报中标注）。
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Dict, Optional

from src import errors

STORAGE_BACKEND_ENV = "PACS_STORAGE_BACKEND"
STORAGE_BACKEND_UNKNOWN = "STORAGE_BACKEND_UNKNOWN"


class StorageBackend(ABC):
    """存储接口：两种实现的方法签名必须一致，业务层不写两套调用。"""

    @abstractmethod
    def save(self, path: Path, data: bytes) -> None:
        """写入/覆盖一个对象（本地为文件）。"""

    @abstractmethod
    def exists(self, path: Path) -> bool:
        """目标是否已存在（幂等跳过用）。"""

    @abstractmethod
    def read(self, path: Path) -> bytes:
        """读取对象（不存在则抛出底层错误，不静默返回空）。"""

    @abstractmethod
    def delete(self, path: Path) -> None:
        """删除对象（不存在则无操作）。"""

    @abstractmethod
    def size(self, path: Path) -> int:
        """对象字节数（不存在返回 0）。"""


class LocalStorage(StorageBackend):
    """本地目录实现（默认）：缓存按检查目录落文件。"""

    def save(self, path: Path, data: bytes) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(bytes(data))

    def exists(self, path: Path) -> bool:
        return Path(path).exists()

    def read(self, path: Path) -> bytes:
        return Path(path).read_bytes()

    def delete(self, path: Path) -> None:
        p = Path(path)
        if p.exists():
            p.unlink()

    def size(self, path: Path) -> int:
        p = Path(path)
        return p.stat().st_size if p.exists() else 0


class ObjectStorage(StorageBackend):
    """对象存储实现（同签名）：内存键值模拟 S3/OSS，键为规范化后的路径。

    产品侧接真实对象存储时只需替换本类内部实现，业务层与缩略图模块无需改动。
    """

    def __init__(self, objects: Optional[Dict[str, bytes]] = None) -> None:
        self._objects: Dict[str, bytes] = dict(objects) if objects is not None else {}

    @staticmethod
    def _key(path: Path) -> str:
        return str(Path(path)).replace("\\", "/")

    def save(self, path: Path, data: bytes) -> None:
        self._objects[self._key(path)] = bytes(data)

    def exists(self, path: Path) -> bool:
        return self._key(path) in self._objects

    def read(self, path: Path) -> bytes:
        return self._objects[self._key(path)]

    def delete(self, path: Path) -> None:
        self._objects.pop(self._key(path), None)

    def size(self, path: Path) -> int:
        return len(self._objects.get(self._key(path), b""))


def get_storage(env: Optional[Dict[str, str]] = None) -> StorageBackend:
    """按环境变量选择后端：local（默认）/ object；未知值显式报错，不静默回退。"""
    env = env if env is not None else os.environ
    backend = (env.get(STORAGE_BACKEND_ENV) or "local").strip().lower()
    if backend == "local":
        return LocalStorage()
    if backend == "object":
        return ObjectStorage()
    raise errors.StoreError(STORAGE_BACKEND_UNKNOWN, f"未知存储后端：{backend}")
