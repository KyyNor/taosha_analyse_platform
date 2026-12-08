"""Read the active page-path whitelist from config/pages.yaml."""
from pathlib import Path
from typing import Any, Dict, Set

import yaml


PAGES_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "pages.yaml"


def load_page_path_whitelist() -> Set[str]:
    """Return every configured route path, including nested dynamic routes."""
    with PAGES_CONFIG_PATH.open("r", encoding="utf-8") as stream:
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
    return paths
