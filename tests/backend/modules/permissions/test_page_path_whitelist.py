from types import SimpleNamespace
from unittest.mock import MagicMock

from repositories.permission_repository import PermissionRepository
from services.hierarchical_permission_service import HierarchicalPermissionService


def test_permission_reads_hide_removed_pages_without_deleting_rows(monkeypatch):
    allowed = {"/fraudhunter", "/fraudhunter/alert-control-records"}
    monkeypatch.setattr(
        "repositories.permission_repository.load_page_path_whitelist",
        lambda: allowed,
    )

    rows = [
        SimpleNamespace(id="old-agent", path="/agent", parent_id=None, name="旧问数", description="", level=0),
        SimpleNamespace(id="old-table", path="/metadata/tables", parent_id=None, name="旧元数据", description="", level=0),
        SimpleNamespace(id="old-ocr", path="/common-services/ocr", parent_id=None, name="旧OCR", description="", level=0),
        SimpleNamespace(id="fraud", path="/fraudhunter", parent_id=None, name="反诈", description="", level=0),
        SimpleNamespace(id="alerts", path="/fraudhunter/alert-control-records", parent_id="fraud", name="预警记录", description="", level=1),
    ]
    db = MagicMock()
    db.query.return_value.all.return_value = rows
    repo = PermissionRepository(db)

    listed_pages = repo.get_all_pages()
    service = object.__new__(HierarchicalPermissionService)
    service.repo = repo
    tree = service.get_page_tree()

    assert {page.path for page in listed_pages} == allowed
    assert [node["path"] for node in tree] == ["/fraudhunter"]
    assert [node["path"] for node in tree[0]["children"]] == ["/fraudhunter/alert-control-records"]
    assert not (allowed & {"/agent", "/metadata/tables", "/common-services/ocr"})
    db.delete.assert_not_called()
    db.query.return_value.filter.return_value.delete.assert_not_called()


def test_real_pages_yaml_whitelist_excludes_legacy_and_keeps_fraudhunter():
    from utils.page_path_catalog import load_page_path_whitelist

    whitelist = load_page_path_whitelist()
    assert "/fraudhunter/alert-control-records" in whitelist
    assert "/fraudhunter/indicator-query" in whitelist
    assert "/admin/permissions" in whitelist
    assert "/agent" not in whitelist
    assert "/deepagents" not in whitelist
    assert "/common-services/ocr" not in whitelist
    assert not any(p.startswith("/metadata") for p in whitelist)
    assert not any(p.startswith("/deepagents") for p in whitelist)


def test_system_config_schema_keeps_existing_and_migrated_models():
    from schemas.fraudhunter.system_config import (
        SystemConfigCreate,
        SystemConfigUpdate,
        SystemConfigResponse,
        SystemConfigListResponse,
        ExcelParseResponse,
        ProvinceCardBinRequest,
        VictimEntryRequest,
        VictimBatchImportRequest,
    )

    assert SystemConfigCreate is not None
    assert SystemConfigUpdate is not None
    assert SystemConfigResponse is not None
    assert SystemConfigListResponse is not None
    assert ExcelParseResponse is not None
    assert ProvinceCardBinRequest(card_bin="622202").card_bin == "622202"
    assert VictimEntryRequest(account_no="123456").account_no == "123456"
    assert len(VictimBatchImportRequest(records=[{"account_no": "1", "account_name": "a"}]).records) == 1
