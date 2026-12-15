from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def permissions(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("app: {debug: false}\n", encoding="utf-8")
    monkeypatch.setenv("TAOSHA_CONFIG_FILE", str(config))

    from api.permission_routes import router
    from middleware import auth_middleware
    from models import db_base
    from models.permission_models import EntityType, SystemEntity, SystemLoginRecord, SystemPage, SystemPermission
    from services.token_service import TokenService, UserInfo

    engine = create_engine(f"sqlite:///{tmp_path / 'permissions.db'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    db_base.Base.metadata.create_all(engine, tables=[
        SystemEntity.__table__, SystemPage.__table__, SystemPermission.__table__, SystemLoginRecord.__table__,
    ])
    sessions = sessionmaker(engine, autoflush=False)
    monkeypatch.setattr(db_base, "SessionLocal", sessions)
    token_service = TokenService(secret_key="isolated-permissions-test-" * 2)
    monkeypatch.setattr(auth_middleware, "get_token_service", lambda: token_service)

    with sessions.begin() as db:
        db.add_all([
            SystemEntity(id=role, code=role, name=role, type=EntityType.ROLE, is_admin=role == "admin")
            for role in ("admin", "mixed", "old-only", "target")
        ])
        db.add_all([
            SystemPage(id="legacy", path="/agent", name="旧问数"),
            SystemPage(id="query", path="/fraudhunter/indicator-query", name="指标查询"),
            SystemPage(id="alert", path="/fraudhunter/alert-control-records", name="模型预警"),
        ])
        db.flush()
        db.add(SystemPage(id="detail", path="/fraudhunter/alert-control-records/[id]", parent_id="alert", name="详情"))
        for role, page in [("mixed", "legacy"), ("mixed", "query"), ("old-only", "legacy"),
                           ("target", "legacy"), ("target", "alert")]:
            db.add(SystemPermission(id=f"{role}-{page}", entity_id=role, page_id=page))

    def grants(entity):
        with sessions() as db:
            rows = db.execute(select(SystemPermission).filter_by(entity_id=entity)).scalars()
            return {row.page_id: (row.id, row.created_at) for row in rows}

    def auth(role):
        token = token_service.generate_token(UserInfo(
            user_id=role, user_name="测试用户", branch_no="test", branch_name="测试机构",
            role_id_list=[role], access_time=datetime.now(),
        ))
        return {"Authorization": f"Bearer {token}"}

    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers=auth("admin"), raise_server_exceptions=False) as client:
        yield client, grants, auth, engine
    engine.dispose()


@pytest.mark.parametrize(("entity", "requested", "status", "expected"), [
    ("mixed", ["query"], 200, {"legacy", "query"}),
    ("old-only", [], 200, {"legacy"}),
    ("mixed", [], 200, {"legacy"}),
    ("mixed", ["query", "legacy"], 400, {"legacy", "query"}),
    ("mixed", ["alert", "missing"], 400, {"legacy", "query"}),
    ("mixed", ["alert", "alert"], 200, {"legacy", "alert"}),
])
def test_replace_active_grants_only(permissions, entity, requested, status, expected):
    client, grants, _, _ = permissions
    before = grants(entity)
    result = client.post("/permissions/assign", json={"entity_id": entity, "page_ids": requested})
    assert result.status_code == status
    after = grants(entity)
    assert after.keys() == expected
    assert after["legacy"] == before["legacy"]
    if status == 200:
        assert result.json()["assigned_pages"] == len(set(requested))
    else:
        assert after == before


def test_empty_catalog_and_failed_insert_preserve_existing_grants(permissions, monkeypatch, tmp_path):
    from utils import page_path_catalog

    client, grants, _, engine = permissions
    before = grants("mixed")
    empty = tmp_path / "empty-pages.yaml"
    empty.write_text("pages: []\n", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(page_path_catalog, "PAGES_CONFIG_PATH", empty)
        assert client.post("/permissions/assign", json={"entity_id": "mixed", "page_ids": []}).status_code == 400
    assert grants("mixed") == before

    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TRIGGER reject_alert BEFORE INSERT ON system_permissions
            WHEN NEW.page_id = 'alert' BEGIN SELECT RAISE(ABORT, 'test failure'); END
        """))
    assert client.post("/permissions/assign", json={"entity_id": "mixed", "page_ids": ["alert"]}).status_code == 500
    assert grants("mixed") == before

    target_before = grants("target")
    result = client.post("/permissions/assign/bulk", json={"assignments": [
        {"entity_id": "target", "page_ids": ["query"]},
        {"entity_id": "mixed", "page_ids": ["alert"]},
    ]})
    assert result.status_code == 500
    assert grants("mixed") == before
    assert grants("target") == target_before


def test_copy_preserves_history(permissions):
    client, grants, _, _ = permissions
    target = grants("target")
    assert client.post("/permissions/copy/old-only/target").status_code == 200
    assert grants("target") == target
    assert client.post("/permissions/copy/mixed/target").status_code == 200
    assert grants("target").keys() == {"legacy", "query"}
    assert grants("target")["legacy"] == target["legacy"]


@pytest.mark.parametrize("invalid_assignment", [
    {"entity_id": "mixed", "page_ids": []},
    {"entity_id": "mixed", "page_ids": ["query", "legacy"]},
    {"entity_id": "mixed", "page_ids": ["missing"]},
    {"entity_id": "", "page_ids": ["alert"]},
])
def test_bulk_rejects_invalid_items_and_applies_valid_items(permissions, invalid_assignment):
    client, grants, _, _ = permissions
    mixed = grants("mixed")
    target = grants("target")
    result = client.post("/permissions/assign/bulk", json={"assignments": [
        invalid_assignment,
        {"entity_id": "target", "page_ids": ["query"]},
    ]})
    assert result.status_code == 200
    assert result.json()["success_count"] == result.json()["error_count"] == 1
    assert grants("mixed") == mixed
    assert grants("target").keys() == {"legacy", "query"}
    assert grants("target")["legacy"] == target["legacy"]


@pytest.mark.parametrize("invalid_assignment", [
    {"entity_id": "mixed"},
    {"entity_id": "mixed", "page_ids": "query"},
])
def test_bulk_rejects_malformed_request_without_writing(permissions, invalid_assignment):
    client, grants, _, _ = permissions
    mixed = grants("mixed")
    target = grants("target")
    result = client.post("/permissions/assign/bulk", json={"assignments": [
        {"entity_id": "target", "page_ids": ["query"]},
        invalid_assignment,
    ]})
    assert result.status_code == 422
    assert grants("mixed") == mixed
    assert grants("target") == target


@pytest.mark.parametrize("page_id", ["legacy", "missing"])
def test_inactive_page_ids_are_rejected(permissions, page_id):
    client, grants, _, _ = permissions
    before = grants("mixed")
    route = f"/permissions/entity/mixed/page/{page_id}"
    assert client.post(route).status_code == 400
    assert client.delete(route).status_code == 404
    assert client.get(f"/permissions/pages/{page_id}/entities").status_code == 404
    assert client.post("/permissions/assign-hierarchical", json={
        "entity_id": "mixed", "page_id": page_id, "include_descendants": True,
    }).status_code == 400
    assert grants("mixed") == before


def test_valid_page_and_effective_permissions(permissions):
    client, grants, auth, _ = permissions
    assert client.get("/permissions/entity/mixed").json()["pages"][0]["id"] == "query"
    assert client.get("/permissions/my-pages", headers=auth("mixed")).json()["page_paths"] == [
        "/fraudhunter/indicator-query",
    ]
    assert client.post("/permissions/check-access", headers=auth("mixed"),
                       json={"page_path": "/agent"}).json()["has_access"] is False
    assert client.post("/permissions/assign", headers=auth("mixed"),
                       json={"entity_id": "mixed", "page_ids": []}).status_code == 403

    route = "/permissions/entity/mixed/page/query"
    assert client.post(route).status_code == 201
    assert client.get("/permissions/pages/query/entities").json()["total_roles"] == 1
    assert client.delete(route).status_code == 204
    assert client.post(route).status_code == 201
    result = client.post("/permissions/assign-hierarchical", json={
        "entity_id": "mixed", "page_id": "alert", "include_descendants": True,
    })
    assert result.status_code == 200
    assert result.json()["descendants_count"] == 1
    assert grants("mixed").keys() == {"legacy", "query", "alert", "detail"}
