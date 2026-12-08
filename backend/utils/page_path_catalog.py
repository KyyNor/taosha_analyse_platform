"""Read the active page-path whitelist from config/pages.yaml with lightweight mtime caching."""
from pathlib import Path
import threading
from typing import Any, FrozenSet, Optional, Set, Tuple

import yaml


PAGES_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "pages.yaml"

_cache_lock = threading.Lock()
_cache_key: Optional[Tuple[str, int, int]] = None
_cache_paths: FrozenSet[str] = frozenset()


def load_page_path_whitelist() -> Set[str]:
    """Return every configured route path, including nested dynamic routes."""
    global _cache_key, _cache_paths

    config_path = PAGES_CONFIG_PATH
    stat_result = config_path.stat()
    current_key = (str(config_path.resolve()), stat_result.st_mtime_ns, stat_result.st_size)

    with _cache_lock:
        if _cache_key == current_key:
            return set(_cache_paths)

    with config_path.open("r", encoding="utf-8") as stream:
        config = yaml.safe_load(stream) or {}

    paths: Set[str] = set()

    def collect(pages: Any) -> None:
        if not isinstance(pages, list):
            return
        for page in pages:
            if not isinstance(page, dict):
                continue
            path = page.get("path")
            if isinstance(path, str):
                paths.add(path)
            collect(page.get("children"))

    collect(config.get("pages"))
    frozen = frozenset(paths)

    with _cache_lock:
        _cache_key = current_key
        _cache_paths = frozen

    return set(frozen)
