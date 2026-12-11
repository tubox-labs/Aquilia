"""Regression tests for ORM AdminUser login loop, SessionIntegration builder, Q pk aliasing, and RedisStore."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from aquilia.admin.models import (
    AdminAPIKey,
    AdminAuditEntry,
    AdminPreference,
    AdminUser,
)
from aquilia.admin.site import AdminSite
from aquilia.db import engine as db_engine
from aquilia.db.engine import configure_database
from aquilia.faults.domains import QueryFault
from aquilia.integrations import Integration, SessionIntegration
from aquilia.models.base import Model
from aquilia.models.fields.composite import CompositePrimaryKey
from aquilia.models.fields_module import AutoField, CharField, IntegerField
from aquilia.models.query import QNode
from aquilia.models.registry import ModelRegistry
from aquilia.sessions import CookieTransport, Session, SessionID, SessionPolicy, SessionScope
from aquilia.sessions.policy import SessionPolicyBuilder
from aquilia.sessions.store import RedisStore
from aquilia.testing import TestClient, TestServer

_ADMIN_MODELS = (AdminUser, AdminAuditEntry, AdminAPIKey, AdminPreference)


def _extract_csrf(html: str) -> str:
    """Extract the hidden ``_csrf_token`` value from the admin login form."""
    patterns = (
        r'name=["\']_csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
        r'value=["\']([^"\']+)["\'][^>]*name=["\']_csrf_token["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, html)
        if match:
            return match.group(1)
    raise AssertionError("Could not find _csrf_token hidden input in login HTML")


def _snapshot_registry_and_db() -> dict[str, Any]:
    """Snapshot global ModelRegistry and database engine singletons for test isolation."""
    with ModelRegistry._lock:
        models_snap = dict(ModelRegistry._models)
        app_models_snap = {k: dict(v) for k, v in ModelRegistry._app_models.items()}
        registry_db_snap = ModelRegistry._db
        model_dbs_snap = {cls: getattr(cls, "_db", None) for cls in models_snap.values()}

    return {
        "models": models_snap,
        "app_models": app_models_snap,
        "registry_db": registry_db_snap,
        "model_dbs": model_dbs_snap,
        "default_db": db_engine._default_database,
        "db_registry": dict(db_engine._database_registry),
    }


def _restore_registry_and_db(snapshot: dict[str, Any]) -> None:
    """Restore global ModelRegistry and database engine singletons after a test."""
    with ModelRegistry._lock:
        ModelRegistry._models.clear()
        ModelRegistry._models.update(snapshot["models"])
        ModelRegistry._app_models.clear()
        for app_label, entries in snapshot["app_models"].items():
            ModelRegistry._app_models[app_label] = dict(entries)
        ModelRegistry._db = snapshot["registry_db"]
        for model_cls, prev_db in snapshot["model_dbs"].items():
            model_cls._db = prev_db

    db_engine._default_database = snapshot["default_db"]
    db_engine._database_registry.clear()
    db_engine._database_registry.update(snapshot["db_registry"])


async def _prepare_admin_sqlite(db_path: Path) -> str:
    """Create admin tables in a file-backed SQLite DB and seed a superuser."""
    db_url = f"sqlite:///{db_path}"
    db = configure_database(db_url)
    await db.connect()
    try:
        ModelRegistry.set_database(db)
        for model_cls in _ADMIN_MODELS:
            model_cls._db = db
            await db.execute(model_cls.generate_create_table_sql("sqlite"))
        await AdminUser.create_superuser("testadmin", "TestPass!123", "test@example.com")
    finally:
        await db.disconnect()
    return db_url


@asynccontextmanager
async def _scratch_sqlite_db(tmp_path: Path, name: str = "orm_test.sqlite3"):
    """Connect an isolated file-backed SQLite DB and restore globals on exit."""
    snapshot = _snapshot_registry_and_db()
    db_path = tmp_path / name
    db = configure_database(f"sqlite:///{db_path}")
    await db.connect()
    try:
        ModelRegistry.set_database(db)
        yield db
    finally:
        await db.disconnect()
        _restore_registry_and_db(snapshot)


@pytest.fixture
def isolated_admin_env(tmp_path: Path):
    """Isolate AdminSite, ModelRegistry, and DB singletons around admin tests."""
    snapshot = _snapshot_registry_and_db()
    AdminSite.reset()
    yield tmp_path
    AdminSite.reset()
    _restore_registry_and_db(snapshot)


def _admin_server_overrides(db_url: str, sessions_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build TestServer config_overrides enabling database, sessions, and admin."""
    return {
        "database": {
            "url": db_url,
            "auto_connect": True,
            "auto_create": False,
            "auto_migrate": False,
        },
        "integrations": {
            "admin": {"enabled": True, "url_prefix": "/admin"},
            "sessions": sessions_cfg if sessions_cfg is not None else {"enabled": True},
        },
    }


async def _login_admin(client: TestClient, *, remember_me: bool) -> Any:
    """Fetch /admin/login, extract CSRF token, and submit superuser credentials."""
    login_page = await client.get("/admin/login")
    assert login_page.status_code == 200
    csrf_token = _extract_csrf(login_page.text)

    form_data: dict[str, str] = {
        "username": "testadmin",
        "password": "TestPass!123",
        "_csrf_token": csrf_token,
    }
    if remember_me:
        form_data["remember_me"] = "1"

    return await client.post("/admin/login", data=form_data)


@pytest.mark.asyncio
@pytest.mark.parametrize("remember_me", [True, False])
async def test_orm_admin_login_dashboard_and_logout_flow(isolated_admin_env: Path, remember_me: bool):
    """ORM AdminUser logs in without redirect loop and stays logged out after GET or POST logout."""
    db_url = await _prepare_admin_sqlite(isolated_admin_env / f"admin_{remember_me}.sqlite3")

    async with TestServer(
        enable_sessions=True,
        enable_templates=True,
        config_overrides=_admin_server_overrides(db_url),
    ) as srv:
        client = TestClient(srv, follow_redirects=False)

        login_resp = await _login_admin(client, remember_me=remember_me)
        assert login_resp.status_code == 302
        assert login_resp.location == "/admin/"

        dash_resp = await client.get("/admin/")
        assert dash_resp.status_code == 200
        assert "Dashboard" in dash_resp.text
        assert "testadmin" in dash_resp.text

        # GET /admin/logout clears identity_id as well as _admin_identity
        logout_get = await client.get("/admin/logout")
        assert logout_get.status_code == 302
        assert logout_get.location == "/admin/login"

        after_logout_login = await client.get("/admin/login")
        assert after_logout_login.status_code == 200

        after_logout_dash = await client.get("/admin/")
        assert after_logout_dash.status_code == 302
        assert after_logout_dash.location == "/admin/login"

        # Re-login and verify POST /admin/logout works symmetrically
        relogin_resp = await _login_admin(client, remember_me=remember_me)
        assert relogin_resp.status_code == 302
        assert relogin_resp.location == "/admin/"
        assert (await client.get("/admin/")).status_code == 200

        logout_post = await client.post("/admin/logout")
        assert logout_post.status_code == 302
        assert logout_post.location == "/admin/login"
        assert (await client.get("/admin/login")).status_code == 200
        after_post_logout_dash = await client.get("/admin/")
        assert after_post_logout_dash.status_code == 302
        assert after_post_logout_dash.location == "/admin/login"


@pytest.mark.asyncio
async def test_orm_admin_deactivated_or_deleted_user_loses_access(isolated_admin_env: Path):
    """Deactivating or deleting an ORM AdminUser revokes dashboard access on the next request."""
    db_url = await _prepare_admin_sqlite(isolated_admin_env / "admin_revoke.sqlite3")

    async with TestServer(
        enable_sessions=True,
        enable_templates=True,
        config_overrides=_admin_server_overrides(db_url),
    ) as srv:
        client = TestClient(srv, follow_redirects=False)
        login_resp = await _login_admin(client, remember_me=True)
        assert login_resp.status_code == 302
        assert (await client.get("/admin/")).status_code == 200

        # Deactivate user in the DB
        user = await AdminUser.objects.filter(username="testadmin").first()
        assert user is not None
        user.is_active = False
        await user.save()

        revoked_dash = await client.get("/admin/")
        assert revoked_dash.status_code == 302
        assert revoked_dash.location == "/admin/login"
        assert (await client.get("/admin/login")).status_code == 200

        # Re-activate and log in from a fresh browser session, then delete the DB row
        user.is_active = True
        await user.save()
        fresh_client = TestClient(srv, follow_redirects=False)
        assert (await _login_admin(fresh_client, remember_me=False)).status_code == 302
        assert (await fresh_client.get("/admin/")).status_code == 200

        await AdminUser.objects.filter(pk=user.id).delete()
        deleted_dash = await fresh_client.get("/admin/")
        assert deleted_dash.status_code == 302
        assert deleted_dash.location == "/admin/login"
        assert (await fresh_client.get("/admin/login")).status_code == 200


@pytest.mark.asyncio
async def test_session_integration_default_and_admin_builder_flow(isolated_admin_env: Path):
    """Integration.sessions() builds concrete policy/transport and unbuilt builders work in server config."""
    sess_dict = Integration.sessions()
    assert sess_dict["enabled"] is True
    assert isinstance(sess_dict["policy"], SessionPolicy)
    assert isinstance(sess_dict["transport"], CookieTransport)
    assert isinstance(SessionIntegration().to_dict()["policy"], SessionPolicy)

    db_url = await _prepare_admin_sqlite(isolated_admin_env / "admin_sess_int.sqlite3")

    # Test 1: default Integration.sessions().to_dict()
    async with TestServer(
        enable_sessions=True,
        enable_templates=True,
        config_overrides=_admin_server_overrides(db_url, sessions_cfg=sess_dict),
    ) as srv:
        client = TestClient(srv, follow_redirects=False)
        assert (await _login_admin(client, remember_me=False)).status_code == 302
        assert (await client.get("/admin/")).status_code == 200

    AdminSite.reset()

    # Test 2: unbuilt SessionPolicy.for_admin_users() builder passed in sessions.policies
    admin_builder = SessionPolicy.for_admin_users()
    assert isinstance(admin_builder, SessionPolicyBuilder)

    async with TestServer(
        enable_sessions=True,
        enable_templates=True,
        config_overrides=_admin_server_overrides(
            db_url,
            sessions_cfg={"enabled": True, "policies": [admin_builder]},
        ),
    ) as srv:
        client = TestClient(srv, follow_redirects=False)
        assert (await _login_admin(client, remember_me=True)).status_code == 302
        assert (await client.get("/admin/")).status_code == 200

    # Test 3: unbuilt builder in Format 1 ("policy": SessionPolicyBuilder)
    built_engine = srv.server._create_session_engine({"enabled": True, "policy": SessionPolicy.for_admin_users()})
    assert built_engine is not None
    assert isinstance(built_engine.policy, SessionPolicy)


@pytest.mark.asyncio
async def test_q_pk_alias_custom_db_column_and_literal_pk_field(tmp_path: Path):
    """Q resolves pk/pk__op aliases, order, values, custom db_column PK, and literal pk fields."""
    async with _scratch_sqlite_db(tmp_path, "pk_alias.sqlite3") as db:

        class CustomColItem(Model):
            item_id = AutoField(primary_key=True, db_column="custom_pk_col")
            name = CharField(max_length=50)

            class Meta:
                table_name = "test_custom_col_items"
                app_label = "test_pk_alias"

        class LiteralPkRecord(Model):
            id = AutoField(primary_key=True)
            pk = CharField(max_length=32)
            label = CharField(max_length=50)

            class Meta:
                table_name = "test_literal_pk_records"
                app_label = "test_pk_alias"

        await db.execute(CustomColItem.generate_create_table_sql("sqlite"))
        await db.execute(LiteralPkRecord.generate_create_table_sql("sqlite"))

        a = await CustomColItem.create(name="alpha")
        b = await CustomColItem.create(name="beta")
        c = await CustomColItem.create(name="gamma")

        assert await CustomColItem.objects.filter(pk=b.item_id).first() is not None
        assert (await CustomColItem.objects.filter(pk=str(b.item_id)).first()).name == "beta"

        in_rows = await CustomColItem.objects.filter(pk__in=[a.item_id, c.item_id]).order("pk").all()
        assert [r.name for r in in_rows] == ["alpha", "gamma"]

        excl_rows = await CustomColItem.objects.exclude(pk=b.item_id).order("-pk").all()
        assert [r.name for r in excl_rows] == ["gamma", "alpha"]

        qnode_row = await CustomColItem.objects.filter(QNode(pk=a.item_id)).first()
        assert qnode_row is not None and qnode_row.name == "alpha"

        vals = await CustomColItem.objects.order("-pk").values("pk", "name")
        assert [v["name"] for v in vals] == ["gamma", "beta", "alpha"]
        assert [v["custom_pk_col"] for v in vals] == [c.item_id, b.item_id, a.item_id]

        # Literal field named "pk" takes precedence over PK aliasing
        r1 = await LiteralPkRecord.create(pk="code-1", label="first")
        r2 = await LiteralPkRecord.create(pk="code-2", label="second")
        assert r1.id != r2.id

        lit_match = await LiteralPkRecord.objects.filter(pk="code-2").first()
        assert lit_match is not None and lit_match.label == "second"


@pytest.mark.asyncio
async def test_q_composite_primary_key_lookup_and_order(tmp_path: Path):
    """Q resolves tuple/dict pk lookups, pk__in, exclude, QNode, order, and values for CompositePrimaryKey."""
    async with _scratch_sqlite_db(tmp_path, "composite_pk.sqlite3") as db:

        class OrderLine(Model):
            order_id = IntegerField()
            product_id = IntegerField()
            qty = IntegerField(default=1)

            class Meta:
                table_name = "test_composite_order_lines"
                app_label = "test_pk_alias"
                primary_key = CompositePrimaryKey(fields=["order_id", "product_id"])

        await db.execute(OrderLine.generate_create_table_sql("sqlite"))
        await OrderLine.create(order_id=1, product_id=10, qty=2)
        await OrderLine.create(order_id=1, product_id=20, qty=5)
        await OrderLine.create(order_id=2, product_id=10, qty=7)

        found_tuple = await OrderLine.objects.filter(pk=(1, 20)).first()
        assert found_tuple is not None and found_tuple.qty == 5

        found_list = await OrderLine.objects.filter(pk=[2, 10]).first()
        assert found_list is not None and found_list.qty == 7

        with pytest.raises(QueryFault):
            await OrderLine.objects.filter(pk={"order_id": 2, "product_id": 10}).first()

        with pytest.raises(QueryFault):
            await OrderLine.objects.filter(pk__in=[(1, 10), (2, 10)]).all()

        excl_lines = await OrderLine.objects.exclude(pk=(1, 20)).order("-order_id", "-product_id").all()
        assert [(row.order_id, row.product_id) for row in excl_lines] == [(2, 10), (1, 10)]

        qnode_line = await OrderLine.objects.filter(QNode(pk=(1, 10))).first()
        assert qnode_line is not None and qnode_line.qty == 2

        with pytest.raises(QueryFault):
            OrderLine.objects.order("-pk")

        with pytest.raises(QueryFault):
            await OrderLine.objects.values("pk", "qty")

        val_rows = await OrderLine.objects.order("-order_id", "-product_id").values("order_id", "product_id", "qty")
        assert [row["qty"] for row in val_rows] == [7, 5, 2]
        assert "order_id" in val_rows[0]


@pytest.mark.asyncio
async def test_redis_store_save_with_none_expires_at():
    """RedisStore.save() falls back to default 86400s TTL instead of raising TypeError when expires_at is None."""
    pipe = MagicMock()
    pipe.execute = AsyncMock(return_value=[True])
    pipeline_cm = MagicMock()
    pipeline_cm.__aenter__ = AsyncMock(return_value=pipe)
    pipeline_cm.__aexit__ = AsyncMock(return_value=False)

    redis = MagicMock()
    redis.pipeline.return_value = pipeline_cm
    store = RedisStore(redis, key_prefix="t:sess:")

    now = datetime.now(timezone.utc)
    session = Session(
        id=SessionID(),
        created_at=now,
        last_accessed_at=now,
        expires_at=None,
        scope=SessionScope.USER,
    )

    await store.save(session)

    pipe.set.assert_called_once()
    assert pipe.set.call_args.kwargs.get("ex") == 86400
    pipe.execute.assert_awaited_once()
