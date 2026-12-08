from types import SimpleNamespace
from unittest.mock import MagicMock

from models.permission_models import EntityType
from repositories.permission_repository import PermissionRepository
from services.hierarchical_permission_service import HierarchicalPermissionService
from services.permission_assignment_service import PermissionAssignmentService
from services.permission_service import PermissionService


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


def test_get_pages_by_parent_id_and_entity_paths_filter_removed_pages(monkeypatch):
    allowed = {"/fraudhunter", "/fraudhunter/alert-control-records"}
    monkeypatch.setattr(
        "repositories.permission_repository.load_page_path_whitelist",
        lambda: allowed,
    )

    root_rows = [
        SimpleNamespace(id="old-common", path="/common-services", parent_id=None),
        SimpleNamespace(id="fraud", path="/fraudhunter", parent_id=None),
    ]
    child_rows = [
        SimpleNamespace(id="old-ocr", path="/common-services/ocr", parent_id="old-common"),
        SimpleNamespace(id="alerts", path="/fraudhunter/alert-control-records", parent_id="fraud"),
    ]
    perm_rows = [
        SimpleNamespace(page=SimpleNamespace(path="/agent")),
        SimpleNamespace(page=SimpleNamespace(path="/common-services/ocr")),
        SimpleNamespace(page=SimpleNamespace(path="/fraudhunter/alert-control-records")),
    ]

    db = MagicMock()
    repo = PermissionRepository(db)

    db.query.return_value.filter.return_value.all.return_value = root_rows
    assert [p.path for p in repo.get_pages_by_parent_id(None)] == ["/fraudhunter"]

    db.query.return_value.filter.return_value.all.return_value = child_rows
    assert [p.path for p in repo.get_pages_by_parent_id("fraud")] == ["/fraudhunter/alert-control-records"]

    db.query.return_value.join.return_value.filter.return_value.all.return_value = perm_rows
    assert repo.get_page_paths_by_entity_ids(["entity-1"]) == {"/fraudhunter/alert-control-records"}


def test_get_entity_permissions_filters_removed_pages(monkeypatch):
    allowed = {"/fraudhunter/alert-control-records"}
    monkeypatch.setattr(
        "services.permission_assignment_service.load_page_path_whitelist",
        lambda: allowed,
    )

    page_map = {
        "p-old": SimpleNamespace(id="p-old", path="/agent"),
        "p-ocr": SimpleNamespace(id="p-ocr", path="/common-services/ocr"),
        "p-new": SimpleNamespace(id="p-new", path="/fraudhunter/alert-control-records"),
    }
    repo = MagicMock()
    repo.get_permissions_by_entity_id.return_value = [
        SimpleNamespace(page_id="p-old"),
        SimpleNamespace(page_id="p-ocr"),
        SimpleNamespace(page_id="p-new"),
    ]
    repo.get_page_by_id.side_effect = lambda pid: page_map.get(pid)

    svc = object.__new__(PermissionAssignmentService)
    svc.repo = repo
    pages = svc.get_entity_permissions("entity-1")

    assert [p.path for p in pages] == ["/fraudhunter/alert-control-records"]


def test_get_permission_summary_excludes_legacy_rows_and_caps_coverage():
    active_pages = [
        SimpleNamespace(id="p-fh-1", path="/fraudhunter"),
        SimpleNamespace(id="p-fh-2", path="/fraudhunter/alert-control-records"),
    ]
    all_db_permissions = [
        SimpleNamespace(entity_id="dept-1", page_id="p-fh-1"),
        SimpleNamespace(entity_id="dept-1", page_id="p-fh-2"),
        # Legacy rows that still exist in MySQL but are outside pages.yaml whitelist
        SimpleNamespace(entity_id="dept-1", page_id="p-legacy-agent"),
        SimpleNamespace(entity_id="role-legacy-only", page_id="p-legacy-metadata"),
        SimpleNamespace(entity_id="role-legacy-only", page_id="p-legacy-ocr"),
    ]

    db = MagicMock()
    db.query.return_value.all.return_value = all_db_permissions

    repo = MagicMock()
    repo.get_entities_by_type.side_effect = lambda et: (
        [SimpleNamespace(id="dept-1")] if et == EntityType.DEPARTMENT else [SimpleNamespace(id="role-legacy-only")]
    )
    repo.get_all_pages.return_value = active_pages

    svc = object.__new__(PermissionAssignmentService)
    svc.db = db
    svc.repo = repo

    summary = svc.get_permission_summary()
    assert summary["total_pages"] == 2
    assert summary["total_permissions"] == 2
    assert summary["entities_with_permissions"] == 1
    assert summary["pages_with_permissions"] == 2
    assert summary["permission_coverage"]["page_coverage"] <= 1.0
    assert summary["permission_coverage"]["page_coverage"] == 1.0


def test_copy_permissions_does_not_copy_removed_legacy_pages():
    repo = MagicMock()
    repo.get_all_pages.return_value = [
        SimpleNamespace(id="p-fh-1", path="/fraudhunter"),
        SimpleNamespace(id="p-fh-2", path="/fraudhunter/alert-control-records"),
    ]
    repo.get_permissions_by_entity_id.return_value = [
        SimpleNamespace(page_id="p-fh-2"),
        SimpleNamespace(page_id="p-legacy-agent"),
        SimpleNamespace(page_id="p-legacy-ocr"),
    ]

    svc = object.__new__(PermissionAssignmentService)
    svc.repo = repo
    svc.assign_pages_to_entity = MagicMock(return_value=True)

    assert svc.copy_permissions("source-entity", "target-entity") is True
    svc.assign_pages_to_entity.assert_called_once_with("target-entity", ["p-fh-2"])


def test_check_page_access_dynamic_routes_after_whitelist_filtering():
    """Dynamic FraudHunter routes ([id], [versionHash]) match, while removed legacy dynamic routes are denied."""
    perm_rows = [
        SimpleNamespace(page=SimpleNamespace(path="/fraudhunter/alert-control-records/[id]")),
        SimpleNamespace(page=SimpleNamespace(path="/fraudhunter/wide-table-versions/[versionHash]")),
        SimpleNamespace(page=SimpleNamespace(path="/deepagents/[sessionId]")),
        SimpleNamespace(page=SimpleNamespace(path="/metadata/tables/[tableId]")),
    ]

    db = MagicMock()
    db.query.return_value.join.return_value.filter.return_value.all.return_value = perm_rows

    repo = PermissionRepository(db)
    repo.get_entity_by_code_and_type = MagicMock(
        return_value=SimpleNamespace(id="dept-1", is_admin=False)
    )
    repo.get_entities_by_codes = MagicMock(return_value=[])

    svc = object.__new__(PermissionService)
    svc.db = db
    svc.repo = repo

    # Positive cases: whitelisted FraudHunter dynamic routes
    assert svc.check_page_access("DEPT001", [], "/fraudhunter/alert-control-records/12345") is True
    assert svc.check_page_access("DEPT001", [], "/fraudhunter/wide-table-versions/v20261208abc") is True

    # Negative cases: legacy dynamic routes filtered out by pages.yaml whitelist
    assert svc.check_page_access("DEPT001", [], "/deepagents/session-999") is False
    assert svc.check_page_access("DEPT001", [], "/metadata/tables/tbl-42") is False


def test_real_pages_yaml_whitelist_excludes_legacy_and_keeps_fraudhunter():
    from utils.page_path_catalog import load_page_path_whitelist

    whitelist = load_page_path_whitelist()
    assert "/fraudhunter/alert-control-records" in whitelist
    assert "/fraudhunter/indicator-query" in whitelist
    assert "/admin/permissions" in whitelist
    assert "/agent" not in whitelist
    assert "/deepagents" not in whitelist
    assert "/common-services" not in whitelist
    assert "/common-services/ocr" not in whitelist
    assert not any(p.startswith("/metadata") for p in whitelist)
    assert not any(p.startswith("/deepagents") for p in whitelist)


def test_page_path_whitelist_cache_reuses_and_invalidates_on_change(tmp_path, monkeypatch):
    import utils.page_path_catalog as catalog

    sample_yaml = tmp_path / "pages.yaml"
    sample_yaml.write_text('pages:\n  - path: "/fraudhunter"\n', encoding="utf-8")

    monkeypatch.setattr(catalog, "PAGES_CONFIG_PATH", sample_yaml)
    catalog._cache_key = None
    catalog._cache_paths = frozenset()

    parse_calls = 0
    real_safe_load = catalog.yaml.safe_load

    def counting_safe_load(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_safe_load(*args, **kwargs)

    monkeypatch.setattr(catalog.yaml, "safe_load", counting_safe_load)

    first = catalog.load_page_path_whitelist()
    second = catalog.load_page_path_whitelist()
    assert first == {"/fraudhunter"}
    assert second == {"/fraudhunter"}
    assert parse_calls == 1

    # Mutating returned set must not pollute cache
    first.add("/agent")
    assert catalog.load_page_path_whitelist() == {"/fraudhunter"}
    assert parse_calls == 1

    # Changing file content/size invalidates cache
    sample_yaml.write_text(
        'pages:\n  - path: "/fraudhunter"\n  - path: "/admin"\n',
        encoding="utf-8",
    )
    updated = catalog.load_page_path_whitelist()
    assert updated == {"/fraudhunter", "/admin"}
    assert parse_calls == 2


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
