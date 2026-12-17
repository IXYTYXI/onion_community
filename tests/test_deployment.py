import json

import pytest
from awesome_deploy.errors import DeployError

from app.core.config import Settings
from app.deployment.service import DeploymentService
from app.deployment.sync import DeploymentSync
from app.repositories.store import MemoryStore
from app.schemas.auth import Principal


@pytest.fixture
def deploy(tmp_path):
    s = Settings(
        _env_file=None,
        news_sync_enabled=False,
        deploy_state_root=tmp_path,
        feishu_app_id="cli_aa04dd8797f8dbd1",
        deploy_tenant_id="tenant-test",
    )
    return DeploymentService(s)


def person(number):
    return Principal(
        user_id="feishu:cli_aa04dd8797f8dbd1:ou_" + str(number) * 32,
        tenant_id="tenant-test",
        display_name="测试用户",
        identity_source="feishu",
    )


def queued(s, number=1, key="test"):
    actor = s.actor(person(number))
    return s.store.enqueue(
        {
            "repository": "https://github.com/team/demo.git",
            "subdomain": "demo",
            "ref": "main",
        },
        key,
        actor=actor,
    )


def test_ownership_idempotency_and_revocation(deploy):
    job = queued(deploy)
    assert queued(deploy)["id"] == job["id"]
    assert deploy.get_job(person(1), job["id"])["status"] == "queued"
    with pytest.raises(DeployError, match="permission"):
        deploy.get_job(person(2), job["id"])
    actor = deploy.actor(person(1))
    deploy.identity.set_user(actor["id"], enabled=False)
    with pytest.raises(DeployError):
        deploy.get_job(person(1), job["id"])


def test_no_executor_no_job(deploy):
    with pytest.raises(DeployError) as error:
        deploy.submit(person(1), "https://github.com/team/demo", "demo", "id")
    assert error.value.code == "EXECUTOR_UNAVAILABLE"
    assert deploy.store.list_jobs() == []


def test_enqueue_hook_rolls_back_new_app_and_job(deploy):
    actor = deploy.actor(person(1))
    payload = {"repository": "https://github.com/team/demo.git", "subdomain": "demo", "ref": "main"}

    def reject(db, app_id, fresh_actor):
        assert app_id and fresh_actor["id"] == actor["id"]
        raise RuntimeError("synthetic failure")

    with pytest.raises(RuntimeError, match="synthetic failure"):
        deploy.store.enqueue(payload, "atomic-reject", actor=actor, on_app_ready=reject)
    with deploy.store._connection() as db:
        assert db.execute("SELECT count(*) FROM apps").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


def test_preflight_reads_manifest_references_and_skips_empty_configuration(deploy, monkeypatch):
    from awesome_deploy.source import GitSource

    manifest = {"app": {"subdomain": "demo"}, "services": {
        "web": {"secretRefs": {"MODEL_API_KEY": "PROVIDER_KEY", "MASTER_KEY": "DATA_MASTER"}},
        "worker": {"secretRefs": {"BACKEND_KEY": "PROVIDER_KEY"}},
    }}
    monkeypatch.setattr(GitSource, "inspect", lambda self, repository, ref="main", **kwargs: {
        "repository": "https://github.com/team/demo.git", "commit": "a" * 40,
        "manifest": manifest,
    })
    result = deploy.preflight(person(1), "https://github.com/team/demo")
    assert result["commit"] == "a" * 40
    assert result["subdomain"] == "demo"
    assert result["canPreconfigure"] is False
    assert result["items"] == [
        {"name": "DATA_MASTER", "uses": [{"service": "web", "environmentVariable": "MASTER_KEY"}],
         "state": "missing", "managed": True},
        {"name": "PROVIDER_KEY", "uses": [
            {"service": "web", "environmentVariable": "MODEL_API_KEY"},
            {"service": "worker", "environmentVariable": "BACKEND_KEY"}],
         "state": "missing", "managed": False},
    ]
    manifest["services"] = {"web": {"secretRefs": {}}}
    assert deploy.preflight(person(1), "https://github.com/team/demo")["items"] == []


def test_submit_rechecks_preflight_commit_and_pins_new_job(deploy, monkeypatch):
    from awesome_deploy.source import GitSource

    manifest = {"app": {"subdomain": "demo"}, "services": {"web": {"secretRefs": {}}}}
    monkeypatch.setattr(GitSource, "inspect", lambda self, repository, ref="main", **kwargs: {
        "repository": "https://github.com/team/demo.git", "commit": "a" * 40,
        "manifest": manifest,
    })
    deploy.settings.deploy_execution_enabled = True
    monkeypatch.setattr(deploy, "executor_ready", lambda: True)
    with pytest.raises(DeployError) as error:
        deploy.submit(person(1), "https://github.com/team/demo", "demo", "preflight-stale",
                      commit="b" * 40, values={})
    assert error.value.code == "PREFLIGHT_STALE"
    assert deploy.store.list_jobs() == []
    accepted = deploy.submit(person(1), "https://github.com/team/demo", "demo", "preflight-good",
                             commit="a" * 40, values={})
    assert deploy.store.get(accepted["id"])["input"]["ref"] == "main"
    assert deploy.store.get(accepted["id"])["input"]["expectedCommit"] == "a" * 40


def test_legacy_backend_never_accepts_preflight_secret_values(deploy, monkeypatch):
    from awesome_deploy.source import GitSource

    monkeypatch.setattr(GitSource, "inspect", lambda self, repository, ref="main", **kwargs: {
        "repository": "https://github.com/team/demo.git", "commit": "a" * 40,
        "manifest": {"app": {"subdomain": "demo"}, "services": {
            "web": {"secretRefs": {"MODEL_KEY": "API_KEY"}}}},
    })
    deploy.settings.deploy_execution_enabled = True
    monkeypatch.setattr(deploy, "executor_ready", lambda: True)
    with pytest.raises(DeployError) as error:
        deploy.submit(person(1), "https://github.com/team/demo", "demo", "legacy-key",
                      commit="a" * 40, values={"API_KEY": "fixture-only"})
    assert error.value.code == "SECRET_PRECONFIGURATION_UNAVAILABLE"
    assert deploy.store.list_jobs() == []


def test_encrypted_preflight_secrets_and_job_commit_atomically(tmp_path, monkeypatch):
    import base64
    import os
    import sqlite3
    from awesome_deploy.config import Settings as EngineSettings
    from awesome_deploy.source import GitSource
    from awesome_deploy.vault_format import ensure_schema, set_format
    from awesome_deploy.secret_vault import SecretVault

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    key_dir = tmp_path / "credentials"
    key_dir.mkdir(mode=0o700)
    key = key_dir / "root.json"
    key.write_text(json.dumps({"format": 1, "active": "k1", "keys": {
        "k1": base64.b64encode(os.urandom(32)).decode()}}))
    key.chmod(0o600)
    engine = EngineSettings(state_dir=state, auth_mode="feishu",
                            feishu_app_id="cli_aa04dd8797f8dbd1", feishu_tenant_key="tenant-test",
                            secret_backend="encrypted", secret_kek_file=key)
    with sqlite3.connect(engine.database_path, isolation_level=None) as db:
        db.row_factory = sqlite3.Row
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        set_format(db, engine, phase="active", migration_id="test")
        db.commit()
    monkeypatch.setattr("app.deployment.service.load_settings", lambda _: engine)
    settings = Settings(_env_file=None, news_sync_enabled=False, deploy_state_root=state,
                        deploy_engine_config=tmp_path / "engine.json", deploy_execution_enabled=True,
                        feishu_app_id="cli_aa04dd8797f8dbd1", deploy_tenant_id="tenant-test")
    service = DeploymentService(settings)
    monkeypatch.setattr(service, "executor_ready", lambda: True)
    manifest = {"app": {"subdomain": "demo"}, "services": {"web": {
        "secretRefs": {"MODEL_KEY": "API_KEY", "MASTER_KEY": "DATA_MASTER"}}}}
    monkeypatch.setattr(GitSource, "inspect", lambda self, repository, ref="main", **kwargs: {
        "repository": "https://github.com/team/demo.git", "commit": "a" * 40,
        "manifest": manifest,
    })
    with pytest.raises(DeployError):
        service.submit(person(1), "https://github.com/team/demo", "demo", "bad-values",
                       commit="a" * 40, values={"UNDECLARED": "fixture-only"})
    assert service.store.list_jobs() == []
    with service.store._connection() as db:
        assert db.execute("SELECT count(*) FROM apps").fetchone()[0] == 0
    result = service.submit(person(1), "https://github.com/team/demo", "demo", "good-values",
                            commit="a" * 40, values={"API_KEY": "fixture-only"})
    again = service.submit(person(1), "https://github.com/team/demo", "demo", "good-values",
                           commit="a" * 40, values={})
    assert again["id"] == result["id"]
    with service.store._connection() as db:
        app_id = service.store.get(result["id"])["app_id"]
        vault = SecretVault(service.engine)
        assert {item["name"] for item in vault.metadata(db, app_id)} == {"API_KEY", "DATA_MASTER"}
        assert b"fixture-only" not in engine.database_path.read_bytes()
    service.store.fail(result["id"], {"code": "SYNTHETIC", "message": "test only"})
    status = service.preflight(person(1), "https://github.com/team/demo", app_id)
    assert {item["state"] for item in status["items"]} == {"configured"}
    with pytest.raises(DeployError) as error:
        service.submit(person(1), "https://github.com/team/demo", "demo", "cannot-overwrite", app_id,
                       commit="a" * 40, values={"API_KEY": "replacement"})
    assert error.value.code == "SECRET_ALREADY_CONFIGURED"
    assert len(service.store.list_jobs()) == 1


def test_transaction_rolls_back_sync_intent(deploy):
    job = queued(deploy)
    with deploy.store._connection() as db:
        before = db.execute(
            "SELECT revision FROM community_sync WHERE kind='job' AND entity_id=? AND target='redis'",
            (job["id"],),
        ).fetchone()[0]
    with pytest.raises(RuntimeError), deploy.store._connection(write=True) as db:
        db.execute("UPDATE jobs SET phase='build' WHERE id=?", (job["id"],))
        raise RuntimeError()
    with deploy.store._connection() as db:
        assert (
            db.execute(
                "SELECT revision FROM community_sync WHERE kind='job' AND entity_id=? AND target='redis'",
                (job["id"],),
            ).fetchone()[0]
            == before
        )
    assert deploy.store.get(job["id"])["phase"] == "queued"


@pytest.mark.asyncio
async def test_feishu_failure_does_not_block_redis_and_retry_survives_restart(deploy):
    job = queued(deploy)
    cache = MemoryStore()
    sync = DeploymentSync(deploy, cache, None)
    await sync.once()
    assert json.loads(await cache.get("deploy:job:" + job["id"]))["status"] == "queued"
    with deploy.store._connection() as db:
        r = dict(
            db.execute(
                "SELECT * FROM community_sync WHERE kind='job' AND target='feishu'"
            ).fetchone()
        )
        assert r["attempts"] == 1 and r["done_revision"] == 0
    restarted = DeploymentService(deploy.settings)
    with restarted.store._connection() as db:
        assert (
            db.execute(
                "SELECT attempts FROM community_sync WHERE kind='job' AND target='feishu'"
            ).fetchone()[0]
            == 1
        )


@pytest.mark.asyncio
async def test_newer_change_during_delivery_remains_pending(deploy):
    queued(deploy)
    sync = DeploymentSync(deploy, MemoryStore(), None)

    async def delivery(kind, entity, data):
        if kind == "job":
            deploy.store.checkpoint(entity, phase="build")

    sync.deliver_feishu = delivery
    await sync.once()
    with deploy.store._connection() as db:
        r = db.execute(
            "SELECT revision,done_revision FROM community_sync WHERE kind='job' AND target='feishu'"
        ).fetchone()
        assert r[0] > r[1]


def test_development_identity_denied(deploy):
    user = person(1)
    user.identity_source = "development"
    with pytest.raises(DeployError):
        deploy.actor(user)


def test_api_auth_and_submission_contract(deploy):
    import asyncio

    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(deploy.settings, MemoryStore())
    with TestClient(app) as client:
        assert client.get("/api/v1/deployment/jobs").status_code == 401
        token = asyncio.run(app.state.auth.issue(person(1))).access_token
        headers = {
            "Authorization": "Bearer " + token,
            "Idempotency-Key": "contract-test",
        }
        options = client.get("/api/v1/deployment/options", headers=headers)
        assert options.json()["data"]["executionEnabled"] is False
        response = client.post(
            "/api/v1/deployment/jobs",
            headers=headers,
            json={"repository": "https://github.com/team/demo", "name": "demo"},
        )
        assert response.status_code == 503
        assert response.json()["code"] == "DEPLOY_UNAVAILABLE"
        assert response.json()["timestamp"]
        job = queued(app.state.deployment)
        assert (
            client.get(
                "/api/v1/deployment/jobs/" + job["id"], headers=headers
            ).status_code
            == 200
        )
        other = asyncio.run(app.state.auth.issue(person(2))).access_token
        assert (
            client.get(
                "/api/v1/deployment/jobs/" + job["id"],
                headers={"Authorization": "Bearer " + other},
            ).status_code
            == 403
        )


def test_preflight_api_requires_login_and_returns_only_metadata(deploy, monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient
    from app.main import create_app

    app = create_app(deploy.settings, MemoryStore())
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.deployment, "preflight", lambda user, repository, app_id=None: {
            "repository": "https://github.com/team/demo.git", "commit": "a" * 40,
            "subdomain": "demo", "canPreconfigure": True,
            "items": [{"name": "API_KEY", "uses": [{"service": "web", "environmentVariable": "MODEL_KEY"}],
                       "state": "missing", "managed": False}],
        })
        payload = {"repository": "https://github.com/team/demo"}
        assert client.post("/api/v1/deployment/preflight", json=payload).status_code == 401
        token = asyncio.run(app.state.auth.issue(person(1))).access_token
        response = client.post("/api/v1/deployment/preflight", json=payload,
                               headers={"Authorization": "Bearer " + token})
        assert response.status_code == 200
        assert response.json()["data"]["items"][0]["name"] == "API_KEY"
        assert "value" not in response.text.lower()


def test_community_secret_entry_is_scoped_and_never_returns_values(deploy):
    import asyncio

    from fastapi.testclient import TestClient
    from awesome_deploy.manifest import load_manifest
    from awesome_deploy.secrets_store import SecretStore
    from app.main import create_app

    app = create_app(deploy.settings, MemoryStore())
    with TestClient(app) as client:
        service = app.state.deployment
        job = queued(service)
        manifest = load_manifest(json.dumps({
            "schemaVersion": 1,
            "app": {"name": "Demo", "description": "Test", "subdomain": "demo"},
            "services": {"web": {
                "kind": "web", "build": {"context": ".", "dockerfile": "Dockerfile"},
                "port": 8080, "healthcheck": {"type": "http", "path": "/health"},
                "secretRefs": {"MODEL_API_KEY": "MODEL_API_KEY"},
            }},
            "routes": [{"path": "/", "match": "prefix", "service": "web"}],
        }), service.engine)
        service.store.checkpoint(job["id"], phase="freeze", snapshot={
            "repository": job["input"]["repository"], "commit": "a" * 40,
            "source_dir": str(service.engine.state_dir / "sources" / job["id"]),
            "manifest": manifest,
        }, execution={"commit": "a" * 40})
        service.store.fail(job["id"], {"code": "SECRET_NOT_FOUND", "message": "Missing secret"})
        path = f"/api/v1/deployment/jobs/{job['id']}/secrets"
        owner = asyncio.run(app.state.auth.issue(person(1))).access_token
        other = asyncio.run(app.state.auth.issue(person(2))).access_token
        owner_headers = {"Authorization": f"Bearer {owner}"}
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": f"Bearer {other}"}).status_code == 403
        requirements = client.get(path, headers=owner_headers)
        assert requirements.status_code == 200
        assert requirements.json()["data"]["items"] == [{
            "name": "MODEL_API_KEY", "uses": [{"service": "web", "environmentVariable": "MODEL_API_KEY"}],
            "state": "missing", "managed": False,
        }]
        secret = "provider-value-must-stay-private"
        assert client.post(path, json={"values": {"MODEL_API_KEY": secret}},
                           headers={"Authorization": f"Bearer {other}"}).status_code == 403
        saved = client.post(path, json={"values": {"MODEL_API_KEY": secret}}, headers=owner_headers)
        assert saved.status_code == 200
        assert saved.json()["data"]["items"][0]["state"] == "configured"
        assert secret not in saved.text + requirements.text
        assert SecretStore(service.engine).resolve(job["input"]["repository"], "demo",
                                                   {"MODEL_API_KEY": "MODEL_API_KEY"}) == {"MODEL_API_KEY": secret}
        assert client.post(path, json={"values": {"MODEL_API_KEY": "overwrite"}},
                           headers=owner_headers).status_code == 400


def terminal_state(deploy, job_id, *, status, phase="complete", error=None):
    """Simulate engine commits for projection/synchronization contract tests."""
    import time

    with deploy.store._connection(write=True) as db:
        db.execute(
            "UPDATE jobs SET status=?,phase=?,error=?,updated_at=? WHERE id=?",
            (status, phase, json.dumps(error) if error else None, time.time(), job_id),
        )


def test_concurrent_different_keys_claim_name_once(deploy):
    from concurrent.futures import ThreadPoolExecutor

    # Establish the actor once; real races happen in SQLite, not a mocked lock.
    deploy.actor(person(1))

    def attempt(n):
        try:
            return queued(deploy, key=f"parallel-{n}")["id"]
        except DeployError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(16)))
    assert results.count("DOMAIN_CONFLICT") == 15
    with deploy.store._connection() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM apps").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM community_names").fetchone()[0] == 1


def test_same_key_changed_payload_rejected(deploy):
    queued(deploy)
    with pytest.raises(DeployError) as exc:
        deploy.store.enqueue(
            {
                "repository": "https://github.com/team/other.git",
                "subdomain": "other",
                "ref": "main",
            },
            "test",
            actor=deploy.actor(person(1)),
        )
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"


def test_update_queued_application_cannot_bypass_submission_guard(deploy):
    job = queued(deploy)
    assert not deploy.name_available(person(1), "demo")
    assert not deploy.name_available(person(2), "demo")
    payload = dict(job["input"], appId=job["app_id"])
    with pytest.raises(DeployError) as exc:
        deploy.store.enqueue(payload, "second", actor=deploy.actor(person(1)))
    assert exc.value.code == "DEPLOYMENT_CONFLICT"
    terminal_state(deploy, job["id"], status="failed", phase="source")
    # Never-succeeded failed deployments immediately release the name for any new deployment.
    assert deploy.name_available(person(1), "demo")
    assert deploy.name_available(person(2), "demo")
    assert deploy.name_available(person(1), "demo", job["app_id"])
    with pytest.raises(DeployError):
        deploy.name_available(person(2), "demo", job["app_id"])
    retry_job = deploy.store.enqueue(payload, "retry", actor=deploy.actor(person(1)))
    assert retry_job["id"] != job["id"]
    # While the retry job is queued/running, the name is reserved again.
    assert not deploy.name_available(person(2), "demo")


def test_recovery_blocks_update_and_failed_rename_is_rejected(deploy):
    job = queued(deploy)
    terminal_state(deploy, job["id"], status="recovery_required", phase="cleanup")
    with pytest.raises(DeployError) as exc:
        deploy.store.enqueue(
            dict(job["input"], appId=job["app_id"]),
            "new",
            actor=deploy.actor(person(1)),
        )
    assert exc.value.code == "DEPLOYMENT_CONFLICT"
    terminal_state(deploy, job["id"], status="failed")
    with pytest.raises(DeployError) as exc:
        deploy.store.enqueue(
            dict(job["input"], appId=job["app_id"], subdomain="newname"),
            "rename",
            actor=deploy.actor(person(1)),
        )
    assert exc.value.code == "APP_IDENTITY_CONFLICT"


def test_success_url_and_failure_details(deploy):
    job = queued(deploy)
    terminal_state(deploy, job["id"], status="succeeded", phase="complete")
    assert deploy.get_job(person(1), job["id"])["url"].startswith("https://demo.")
    terminal_state(
        deploy,
        job["id"],
        status="failed",
        phase="build",
        error={
            "code": "BUILD_FAILED",
            "message": "镜像构建失败",
            "path": "services.web",
            "suggestion": "请检查 Dockerfile。",
        },
    )
    result = deploy.get_job(person(1), job["id"])
    assert result["url"] is None
    assert result["error"]["field"] == "services.web"
    assert result["error"]["suggestion"] == "请检查 Dockerfile。"


@pytest.mark.asyncio
async def test_sync_backoff_not_reset_by_state_changes(deploy):
    job = queued(deploy)
    await DeploymentSync(deploy, MemoryStore(), None).once()
    with deploy.store._connection() as db:
        before = db.execute(
            "SELECT retry_at FROM community_sync WHERE kind='job' AND target='feishu'"
        ).fetchone()[0]
    deploy.store.checkpoint(job["id"], phase="build")
    with deploy.store._connection() as db:
        assert (
            db.execute(
                "SELECT retry_at FROM community_sync WHERE kind='job' AND target='feishu'"
            ).fetchone()[0]
            == before
        )


@pytest.mark.asyncio
async def test_sync_delivers_url_and_detailed_failure(deploy):
    from types import SimpleNamespace

    job = queued(deploy)
    sync = DeploymentSync(deploy, MemoryStore(), None)
    sent = []

    async def write(rows, **kwargs):
        sent.extend(rows)
        return [{"record_id": "record-test"}]

    sync.tables["job"] = SimpleNamespace(table_id="table-test", write=write)
    with deploy.store._connection(write=True) as db:
        db.execute(
            "INSERT INTO community_sync_records VALUES('job',?,'table-test','record-test')",
            (job["id"],),
        )
    terminal_state(deploy, job["id"], status="succeeded", phase="complete")
    await sync.deliver_feishu(
        "job", job["id"], deploy.project_job(deploy.store.get(job["id"]))
    )
    assert sent[-1]["fields"]["访问地址"].startswith("https://demo.")
    terminal_state(
        deploy,
        job["id"],
        status="failed",
        phase="build",
        error={
            "code": "BUILD_FAILED",
            "message": "镜像构建失败",
            "suggestion": "检查配置",
        },
    )
    await sync.deliver_feishu(
        "job", job["id"], deploy.project_job(deploy.store.get(job["id"]))
    )
    assert "镜像构建失败" in sent[-1]["fields"]["错误摘要"]
    assert "检查配置" in sent[-1]["fields"]["错误摘要"]


@pytest.mark.asyncio
async def test_worker_failure_clears_readiness_and_closes_pool(deploy, monkeypatch):
    from app.deployment import worker

    class Cache(MemoryStore):
        closed = False

        async def close(self):
            self.closed = True

    class BrokenSync:
        def __init__(self, *args):
            pass

        async def run(self):
            raise RuntimeError("sync loop failure")

    cache = Cache()
    monkeypatch.setattr(worker, "Settings", lambda: deploy.settings)
    monkeypatch.setattr(worker, "DeploymentService", lambda _: deploy)
    monkeypatch.setattr(worker, "RedisStore", lambda *a: cache)
    monkeypatch.setattr(worker, "DeploymentSync", BrokenSync)
    with pytest.raises(RuntimeError, match="sync loop failure"):
        await worker.main()
    assert cache.closed
    assert not deploy.executor_ready()
    with deploy.store._connection() as db:
        assert (
            db.execute(
                "SELECT * FROM community_runtime WHERE key='heartbeat'"
            ).fetchone()
            is None
        )


def test_idempotent_retry_returns_existing_job_when_executor_stops(deploy):
    job = queued(deploy)
    result = deploy.submit(person(1), job["input"]["repository"], "demo", "test")
    assert result["id"] == job["id"]
    with pytest.raises(DeployError) as exc:
        deploy.submit(person(1), "https://github.com/team/changed.git", "demo", "test")
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"


def test_readiness_requires_fresh_heartbeat(deploy):
    import time

    deploy.settings.deploy_execution_enabled = True
    assert not deploy.executor_ready()
    with deploy.store._connection(write=True) as db:
        db.execute("CREATE TABLE community_runtime(key TEXT PRIMARY KEY,value TEXT)")
        db.execute(
            "INSERT INTO community_runtime VALUES('heartbeat',?)",
            (str(time.time() - 31),),
        )
    assert not deploy.executor_ready()
    with deploy.store._connection(write=True) as db:
        db.execute("UPDATE community_runtime SET value=?", (str(time.time()),))
    assert deploy.executor_ready()


def test_production_page_auth_and_built_assets(tmp_path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings = Settings(
        _env_file=None,
        environment="production",
        store_backend="redis",
        news_sync_enabled=False,
        docs_enabled=False,
        cookie_secure=True,
        site_origin="https://community.example.com",
        deploy_state_root=tmp_path,
        allowed_hosts=["testserver", "community.example.com"],
    )
    with TestClient(create_app(settings, MemoryStore())) as client:
        assert client.get("/health/ready").status_code == 200
        assert client.get("/login.html").status_code == 200
        assert client.get("/deploy.html", follow_redirects=False).status_code == 303
        assert client.get("/api/v1/deployment/jobs").status_code == 401
        assert client.get("/docs").status_code == 404


def test_application_snapshot_includes_active_release_and_domain(deploy):
    job = queued(deploy)
    terminal_state(deploy, job["id"], status="succeeded")
    with deploy.store._connection(write=True) as db:
        db.execute(
            "UPDATE apps SET subdomain='demo',active_release_id=? WHERE id=?",
            (job["id"], job["app_id"]),
        )
    data = deploy.snapshot("app", job["app_id"])
    assert data["status"] == "online"
    assert data["url"] == "https://demo." + deploy.engine.base_domain
    assert data["activeReleaseId"] == job["id"]


def test_http_duplicate_name_and_idempotency_contract(deploy):
    import asyncio
    import time

    from fastapi.testclient import TestClient

    from app.main import create_app

    deploy.settings.deploy_execution_enabled = True
    app = create_app(deploy.settings, MemoryStore())
    with TestClient(app) as client:
        with app.state.deployment.store._connection(write=True) as db:
            db.execute(
                "CREATE TABLE community_runtime(key TEXT PRIMARY KEY,value TEXT)"
            )
            db.execute(
                "INSERT INTO community_runtime VALUES('heartbeat',?)",
                (str(time.time()),),
            )
        token = asyncio.run(app.state.auth.issue(person(1))).access_token
        headers = {"Authorization": "Bearer " + token, "Idempotency-Key": "submit-1"}
        body = {"repository": "https://github.com/team/demo.git", "name": "demo"}
        first = client.post("/api/v1/deployment/jobs", headers=headers, json=body)
        assert first.status_code == 202
        repeated = client.post("/api/v1/deployment/jobs", headers=headers, json=body)
        assert repeated.json()["data"]["id"] == first.json()["data"]["id"]
        headers["Idempotency-Key"] = "submit-2"
        conflict = client.post("/api/v1/deployment/jobs", headers=headers, json=body)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "DEPLOY_CONFLICT"
        assert "项目名称已存在" in conflict.json()["message"]
        assert (
            client.get(
                "/api/v1/deployment/name-availability?name=demo", headers=headers
            ).json()["data"]["available"]
            is False
        )


def test_shared_identity_database_requires_explicit_group_and_mode(deploy):
    import stat
    from awesome_deploy.identity import IdentityStore

    path = deploy.engine.database_path
    gid = path.stat().st_gid
    path.chmod(0o660)
    IdentityStore(deploy.engine, provider=object(), shared_database_gid=gid)
    assert stat.S_IMODE(path.stat().st_mode) == 0o660
    path.chmod(0o666)
    with pytest.raises(DeployError, match="共享身份数据库"):
        IdentityStore(deploy.engine, provider=object(), shared_database_gid=gid)
    IdentityStore(deploy.engine, provider=object())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("live,released,conflict", [(True, False, False), (False, True, False), (False, False, True)])
def test_legacy_name_migration_respects_current_binding_and_completed_offline(deploy, live, released, conflict):
    from app.deployment.store import CommunityDeploymentStore

    job = queued(deploy)
    terminal_state(deploy, job["id"], status="succeeded")
    with deploy.store._connection(write=True) as db:
        db.execute("DROP TRIGGER community_submit_guard")
        db.execute("DELETE FROM community_names")
        db.execute("INSERT INTO apps VALUES ('new-app','https://github.com/team/demo',?,NULL,10,10)", ("demo" if live else None,))
        db.execute("INSERT INTO jobs(id,idempotency_key,input,app_id,status,phase,created_at,updated_at) VALUES('new-job','new-key',?,'new-app','succeeded','complete',20,20)", (json.dumps({"subdomain":"demo"}),))
        if released:
            db.execute("INSERT INTO offline_operations(id,idempotency_key,app_id,target_release_id,status,phase,created_at,updated_at) VALUES('off','off-key',?,?,'succeeded','complete',9999999999,9999999999)", (job["app_id"],job["id"]))
    if conflict:
        migrated = CommunityDeploymentStore(deploy.engine)
        with migrated._connection() as db:
            assert db.execute("SELECT app_id FROM community_names WHERE name='demo'").fetchone()[0] == 'legacy-conflict:demo'
        with pytest.raises(DeployError) as error:
            queued(deploy, key="new-claim")
        assert error.value.code == "DOMAIN_CONFLICT"
    else:
        migrated = CommunityDeploymentStore(deploy.engine)
        with migrated._connection() as db:
            assert db.execute("SELECT app_id FROM community_names WHERE name='demo'").fetchone()[0] == 'new-app'


def test_failed_initial_deployments_release_subdomain_repeatedly_while_online_updates_retain_it(deploy):
    from app.deployment.store import CommunityDeploymentStore

    # Attempt 1 (new app): fails -> subdomain 'demo' is immediately released.
    first = deploy.store.enqueue(
        {"repository": "archive://demo", "subdomain": "demo", "ref": "archive", "expectedCommit": "a" * 64},
        "try-1",
        actor=deploy.actor(person(1)),
    )
    assert not deploy.name_available(person(1), "demo")
    terminal_state(deploy, first["id"], status="failed", phase="build")
    assert deploy.name_available(person(1), "demo")
    assert deploy.name_available(person(2), "demo")

    # Attempt 2 (new app, same archive://demo scope): succeeds in claiming 'demo', fails again -> released again!
    second = deploy.store.enqueue(
        {"repository": "archive://demo", "subdomain": "demo", "ref": "archive", "expectedCommit": "b" * 64},
        "try-2",
        actor=deploy.actor(person(1)),
    )
    assert second["app_id"] != first["app_id"]
    assert not deploy.name_available(person(1), "demo")
    terminal_state(deploy, second["id"], status="failed", phase="health")
    assert deploy.name_available(person(1), "demo")
    assert deploy.name_available(person(2), "demo")

    # Startup migration must NOT re-lock failed-only historical attempts (and must prune any stale lock).
    with deploy.store._connection(write=True) as db:
        db.execute("INSERT INTO community_names VALUES('demo', ?)", (second["app_id"],))
    CommunityDeploymentStore(deploy.engine)
    assert deploy.name_available(person(1), "demo")

    # Attempt 3 (another user or switched Git repository): claims 'demo' and goes online!
    third = deploy.store.enqueue(
        {"repository": "https://github.com/team/demo-fixed.git", "subdomain": "demo", "ref": "main"},
        "try-3",
        actor=deploy.actor(person(2)),
    )
    terminal_state(deploy, third["id"], status="succeeded", phase="complete")
    with deploy.store._connection(write=True) as db:
        db.execute(
            "UPDATE apps SET subdomain='demo', active_release_id=? WHERE id=?",
            (third["id"], third["app_id"]),
        )
    assert not deploy.name_available(person(1), "demo")
    assert not deploy.name_available(person(2), "demo")
    assert deploy.name_available(person(2), "demo", third["app_id"])

    # Failed UPDATE on an already-succeeded/online app MUST NOT release 'demo'!
    failed_update = deploy.store.enqueue(
        {
            "repository": "https://github.com/team/demo-fixed.git",
            "subdomain": "demo",
            "ref": "main",
            "appId": third["app_id"],
        },
        "try-4-update",
        actor=deploy.actor(person(2)),
    )
    terminal_state(deploy, failed_update["id"], status="failed", phase="build")
    assert not deploy.name_available(person(1), "demo")
    assert not deploy.name_available(person(2), "demo")
    assert deploy.name_available(person(2), "demo", third["app_id"])

    # Once the online app completes offline operation, 'demo' is released immediately at runtime.
    with deploy.store._connection(write=True) as db:
        db.execute("UPDATE apps SET subdomain=NULL, active_release_id=NULL WHERE id=?", (third["app_id"],))
        db.execute(
            "INSERT INTO offline_operations(id,idempotency_key,app_id,target_release_id,status,phase,created_at,updated_at) "
            "VALUES('off-demo','off-demo-k',?,?,'succeeded','offline_complete',9999999999,9999999999)",
            (third["app_id"], third["id"]),
        )
    assert deploy.name_available(person(1), "demo")
    assert deploy.name_available(person(2), "demo")


def test_active_recovery_patrol_does_not_overwrite_deployment_timestamp_or_retrigger_sync(deploy):
    job = queued(deploy)
    fixed_deploy_time = 1700000000.0
    with deploy.store._connection(write=True) as db:
        db.execute(
            "UPDATE apps SET subdomain='demo', active_release_id=?, updated_at=? WHERE id=?",
            (job["id"], fixed_deploy_time, job["app_id"]),
        )
        db.execute(
            "UPDATE jobs SET status='succeeded', phase='complete', updated_at=? WHERE id=?",
            (fixed_deploy_time, job["id"]),
        )
        rev_before = db.execute(
            "SELECT revision FROM community_sync WHERE kind='job' AND entity_id=? AND target='feishu'",
            (job["id"],),
        ).fetchone()[0]

    deploy.store.begin_active_recovery(job["id"], "boot-1", now=fixed_deploy_time + 3600)
    deploy.store.finish_active_recovery(job["id"], success=True, now=fixed_deploy_time + 3605)

    projected = deploy.get_job(person(1), job["id"])
    assert projected["updatedAt"] == fixed_deploy_time
    with deploy.store._connection() as db:
        rev_after = db.execute(
            "SELECT revision FROM community_sync WHERE kind='job' AND entity_id=? AND target='feishu'",
            (job["id"],),
        ).fetchone()[0]
    assert rev_after == rev_before


def test_list_jobs_marks_personal_ownership_and_excludes_superseded_app_updates(deploy):
    owner_user = person(1)
    admin_user = person(2)
    owner_actor = deploy.actor(owner_user)
    admin_actor = deploy.actor(admin_user)
    deploy.identity.set_user(admin_actor["id"], is_admin=True)

    # Person 1 creates 'upic', which goes online, then goes offline, and Person 2 creates a new 'upic'.
    old_job = deploy.store.enqueue(
        {"repository": "https://github.com/team/upic.git", "subdomain": "upic", "ref": "main"},
        "upic-old",
        actor=owner_actor,
    )
    terminal_state(deploy, old_job["id"], status="succeeded")
    with deploy.store._connection(write=True) as db:
        db.execute(
            "INSERT INTO offline_operations(id,idempotency_key,app_id,target_release_id,status,phase,created_at,updated_at) "
            "VALUES('off-upic','off-upic-k',?,?,'succeeded','complete',9999999999,9999999999)",
            (old_job["app_id"], old_job["id"]),
        )
        db.execute("DELETE FROM community_names WHERE name='upic'")

    new_job = deploy.store.enqueue(
        {"repository": "https://github.com/team/upic2.git", "subdomain": "upic", "ref": "main"},
        "upic-new",
        actor=deploy.actor(admin_user),
    )
    terminal_state(deploy, new_job["id"], status="succeeded")
    with deploy.store._connection(write=True) as db:
        db.execute("UPDATE apps SET subdomain='upic', active_release_id=? WHERE id=?", (new_job["id"], new_job["app_id"]))

    admin_list = {item["id"]: item for item in deploy.list_jobs(admin_user)}
    assert admin_list[new_job["id"]]["mine"] is True
    assert admin_list[new_job["id"]]["appOnline"] is True
    assert admin_list[new_job["id"]]["appUpdatable"] is True
    assert admin_list[old_job["id"]]["mine"] is False
    assert admin_list[old_job["id"]]["appOnline"] is False
    assert admin_list[old_job["id"]]["appUpdatable"] is False


def test_community_service_rejects_internal_gitlab_by_default_with_archive_hint_and_allows_opt_in(deploy, tmp_path):
    from awesome_deploy.source import validate_repository

    assert "github.com" in deploy.engine.git_hosts
    assert "gitlab.yc345.tv" not in deploy.engine.git_hosts
    assert "gitlab.yc345.tv" not in deploy.engine.git_no_proxy_hosts
    assert (
        validate_repository("https://github.com/IXYTYXI/onion_community", deploy.engine)
        == "https://github.com/IXYTYXI/onion_community.git"
    )
    with pytest.raises(DeployError) as gl_err:
        deploy.preflight(person(1), "https://gitlab.yc345.tv/hr/owsc")
    assert gl_err.value.code == "INVALID_REPOSITORY"
    assert "无法直连内网 GitLab" in gl_err.value.message
    assert "上传压缩包" in gl_err.value.message

    opt_in = DeploymentService(
        Settings(
            _env_file=None,
            news_sync_enabled=False,
            deploy_state_root=tmp_path / "optin",
            feishu_app_id="cli_aa04dd8797f8dbd1",
            deploy_tenant_id="tenant-test",
            deploy_git_hosts_extra=["gitlab.yc345.tv"],
            deploy_git_no_proxy_hosts=["gitlab.yc345.tv"],
        )
    )
    assert "gitlab.yc345.tv" in opt_in.engine.git_hosts
    assert "gitlab.yc345.tv" in opt_in.engine.git_no_proxy_hosts
    assert (
        validate_repository("https://gitlab.yc345.tv/hr/owsc", opt_in.engine)
        == "https://gitlab.yc345.tv/hr/owsc.git"
    )


def test_git_askpass_helper_is_strictly_scoped_to_internal_gitlab(tmp_path):
    import subprocess
    from app.core.config import PROJECT_ROOT

    script = (PROJECT_ROOT / "deploy/deployment/git-askpass.sh").read_text(encoding="utf-8")
    token_file = tmp_path / "gitlab-git-token"
    token_file.write_text("glpat-test-readonly-token\n", encoding="utf-8")
    local_script = tmp_path / "git-askpass.sh"
    local_script.write_text(
        script.replace("/etc/awesome-deploy/gitlab-git-token", str(token_file)),
        encoding="utf-8",
    )
    local_script.chmod(0o755)

    gh = subprocess.run(
        [str(local_script), "Password for 'https://oauth2@github.com': "],
        capture_output=True,
        text=True,
        check=False,
    )
    assert gh.returncode != 0
    assert gh.stdout == ""

    gl_user = subprocess.run(
        [str(local_script), "Username for 'https://gitlab.yc345.tv': "],
        capture_output=True,
        text=True,
        check=False,
    )
    assert gl_user.returncode == 0
    assert gl_user.stdout.strip() == "oauth2"

    gl_pass = subprocess.run(
        [str(local_script), "Password for 'https://oauth2@gitlab.yc345.tv': "],
        capture_output=True,
        text=True,
        check=False,
    )
    assert gl_pass.returncode == 0
    assert gl_pass.stdout.strip() == "glpat-test-readonly-token"


def _make_zip_bytes(files: dict[str, bytes | str]) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path, data in files.items():
            zf.writestr(path, data.encode("utf-8") if isinstance(data, str) else data)
    return buf.getvalue()


def test_archive_upload_strips_outer_folder_filters_noise_and_prepares_source(deploy, monkeypatch):
    from awesome_deploy.source import GitSource

    manifest_yaml = (
        "schemaVersion: 2\n"
        "app:\n"
        "  name: Zip Demo\n"
        "  description: Uploaded via zip\n"
        "  subdomain: zipapp\n"
        "services:\n"
        "  web:\n"
        "    kind: web\n"
        "    build:\n"
        "      context: .\n"
        "      dockerfile: Dockerfile\n"
        "    port: 8080\n"
        "    healthcheck:\n"
        "      type: http\n"
        "      path: /health\n"
        "    secretRefs:\n"
        "      OPENAI_API_KEY: MODEL_KEY\n"
        "routes:\n"
        "  - path: /\n"
        "    match: prefix\n"
        "    service: web\n"
    )
    raw_zip = _make_zip_bytes(
        {
            "my-project/awesome.yaml": manifest_yaml,
            "my-project/Dockerfile": "FROM python:3.12-slim\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n",
            "my-project/.env.example": "OPENAI_API_KEY=\n",
            "my-project/.DS_Store": b"noise",
            "__MACOSX/._awesome.yaml": b"appledouble",
            "my-project/.git/config": "[core]\n",
        }
    )

    preflight = deploy.preflight_archive(person(1), raw_zip, filename="my-project.zip")
    assert preflight["repository"] == "archive://zipapp"
    assert preflight["subdomain"] == "zipapp"
    assert len(preflight["commit"]) == 64
    assert preflight["archiveName"] == "my-project.zip"
    assert [item["name"] for item in preflight["items"]] == ["MODEL_KEY"]

    deploy.settings.deploy_execution_enabled = True
    monkeypatch.setattr(deploy, "executor_ready", lambda: True)
    submitted = deploy.submit(
        person(1),
        "archive://zipapp",
        "zipapp",
        "zip-submit-1",
        commit=preflight["commit"],
        values={},
    )
    assert submitted["repository"] == "archive://zipapp"
    assert submitted["subdomain"] == "zipapp"

    raw_job = deploy.store.get(submitted["id"])
    checkpoints = []
    prepared = GitSource(deploy.engine).prepare(raw_job, checkpoints.append)
    assert prepared["commit"] == preflight["commit"]
    assert checkpoints == [{"commit": preflight["commit"]}]
    from pathlib import Path

    exported = Path(prepared["source_dir"])
    assert (exported / "awesome.yaml").is_file()
    assert (exported / "Dockerfile").is_file()
    assert (exported / ".env.example").is_file()
    assert not (exported / ".git").exists()
    assert not (exported / ".DS_Store").exists()


def test_archive_upload_enforces_10mb_limit_and_blocks_plaintext_env_and_symlinks(deploy):
    import io
    import tarfile

    with pytest.raises(DeployError) as oversized:
        deploy.preflight_archive(person(1), b"x" * (10 * 1024 * 1024 + 1), filename="too-big.zip")
    assert oversized.value.code == "ARCHIVE_TOO_LARGE"

    env_zip = _make_zip_bytes(
        {
            "awesome.yaml": "schemaVersion: 2\napp:\n  name: X\n  description: X\n  subdomain: envbad\nservices: {}\nroutes: []\n",
            ".env": "SECRET_KEY=leaked\n",
        }
    )
    with pytest.raises(DeployError) as env_err:
        deploy.preflight_archive(person(1), env_zip, filename="leak.zip")
    assert env_err.value.code == "UNSAFE_SOURCE"

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        link = tarfile.TarInfo("evil-link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tf.addfile(link)
    with pytest.raises(DeployError) as sym_err:
        deploy.preflight_archive(person(1), tar_buf.getvalue(), filename="sym.tar.gz")
    assert sym_err.value.code == "UNSAFE_SOURCE"


def test_cpu_reserve_ratio_separates_request_from_limit_and_auto_tunes_reservations(tmp_path):
    from dataclasses import replace

    s = Settings(
        _env_file=None,
        news_sync_enabled=False,
        deploy_state_root=tmp_path,
        feishu_app_id="cli_aa04dd8797f8dbd1",
        deploy_tenant_id="tenant-test",
    )
    svc = DeploymentService(s)
    svc.engine = replace(
        svc.engine,
        max_cpu=1.0,
        max_memory_mib=4096,
        max_app_memory_mib=1024,
        cpu_reserve_ratio=0.25,
        min_service_cpu_reserve=0.05,
        auto_tune_cpu_reserve=True,
    )
    svc.store.settings = svc.engine

    actor = svc.actor(person(1))
    # Even though declared burst CPU is 1.0 (equal to max_cpu=1.0), admission books 0.25 CPU,
    # allowing multiple 1.0-burst apps to share the 1.0-core pool!
    j1 = svc.store.enqueue(
        {"repository": "https://github.com/team/a1.git", "subdomain": "app1", "ref": "main"},
        "k1",
        actor=actor,
    )
    j2 = svc.store.enqueue(
        {"repository": "https://github.com/team/a2.git", "subdomain": "app2", "ref": "main"},
        "k2",
        actor=actor,
    )
    snap1 = {
        "repository": "https://github.com/team/a1.git",
        "commit": "a" * 40,
        "manifest": {
            "app": {"subdomain": "app1"},
            "services": {"web": {"port": 8080, "resources": {"cpu": 1.0, "memoryMiB": 256}}},
        },
        "secret_versions": {},
    }
    snap2 = {
        "repository": "https://github.com/team/a2.git",
        "commit": "b" * 40,
        "manifest": {
            "app": {"subdomain": "app2"},
            "services": {"web": {"port": 8080, "resources": {"cpu": 1.0, "memoryMiB": 256}}},
        },
        "secret_versions": {},
    }
    svc.store.reserve(j1["id"], snap1)
    svc.store.reserve(j2["id"], snap2)
    svc.store.finish(j1["id"])
    svc.store.finish(j2["id"])

    with svc.store._connection() as db:
        r1 = db.execute("SELECT cpu FROM reservations WHERE job_id=?", (j1["id"],)).fetchone()[0]
        r2 = db.execute("SELECT cpu FROM reservations WHERE job_id=?", (j2["id"],)).fetchone()[0]
    assert r1 == 0.25
    assert r2 == 0.25

    # Simulate 3 idle 60-second telemetry windows on app1 (~0.002 cores used, 0 throttled):
    # reservation automatically scales down from 0.25 to the 0.05 floor!
    t0 = 1700000000.0
    svc.store.record_active_metrics(
        j1["id"], {"web": {"usage_usec": 100_000, "nr_throttled": 0, "throttled_usec": 0, "memory_mib": 42.0, "sampled_at": t0}}
    )
    svc.store.record_active_metrics(
        j1["id"], {"web": {"usage_usec": 220_000, "nr_throttled": 0, "throttled_usec": 0, "memory_mib": 42.5, "sampled_at": t0 + 60}}
    )
    svc.store.record_active_metrics(
        j1["id"], {"web": {"usage_usec": 340_000, "nr_throttled": 0, "throttled_usec": 0, "memory_mib": 43.0, "sampled_at": t0 + 120}}
    )
    with svc.store._connection() as db:
        r1_idle = db.execute("SELECT cpu FROM reservations WHERE job_id=?", (j1["id"],)).fetchone()[0]
    assert r1_idle == 0.05

    # Simulate sustained load on app2 (~0.40 cores used, with throttling) -> scales up bounded by max_cpu!
    svc.store.record_active_metrics(
        j2["id"], {"web": {"usage_usec": 0, "nr_throttled": 0, "throttled_usec": 0, "memory_mib": 120.0, "sampled_at": t0}}
    )
    svc.store.record_active_metrics(
        j2["id"], {"web": {"usage_usec": 24_000_000, "nr_throttled": 5, "throttled_usec": 50_000, "memory_mib": 125.0, "sampled_at": t0 + 60}}
    )
    svc.store.record_active_metrics(
        j2["id"], {"web": {"usage_usec": 48_000_000, "nr_throttled": 12, "throttled_usec": 110_000, "memory_mib": 128.0, "sampled_at": t0 + 120}}
    )
    with svc.store._connection() as db:
        r2_busy = db.execute("SELECT cpu FROM reservations WHERE job_id=?", (j2["id"],)).fetchone()[0]
        total_cpu = db.execute("SELECT SUM(cpu) FROM reservations").fetchone()[0]
    assert r2_busy == 0.6
    assert total_cpu <= svc.engine.max_cpu


def test_shared_group_state_dir_allows_encrypted_preflight_secrets_and_worker_lock(tmp_path, monkeypatch, capsys):
    import base64
    import os
    import sqlite3
    import stat
    from types import SimpleNamespace
    from awesome_deploy import cli as engine_cli
    from awesome_deploy.config import Settings as EngineSettings
    from awesome_deploy.source import GitSource
    from awesome_deploy.vault_format import ensure_schema, set_format
    from awesome_deploy.secret_vault import SecretVault
    from awesome_deploy.worker import Worker

    gid = os.getegid()
    state = tmp_path / "shared-state"
    state.mkdir(mode=0o2770)
    os.chown(state, -1, gid)
    os.chmod(state, 0o2770)
    key_dir = tmp_path / "credentials"
    key_dir.mkdir(mode=0o700)
    key = key_dir / "root.json"
    key.write_text(json.dumps({"format": 1, "active": "k1", "keys": {
        "k1": base64.b64encode(os.urandom(32)).decode()}}))
    key.chmod(0o600)
    app_secret = key_dir / "feishu.secret"
    app_secret.write_text("secret-token")
    app_secret.chmod(0o600)

    engine = EngineSettings(
        state_dir=state,
        auth_mode="feishu",
        public_url="https://owscommunity.example.com",
        feishu_app_id="cli_aa04dd8797f8dbd1",
        feishu_tenant_key="tenant-test",
        feishu_app_secret_file=app_secret,
        secret_backend="encrypted",
        secret_kek_file=key,
    )
    with sqlite3.connect(engine.database_path, isolation_level=None) as db:
        db.row_factory = sqlite3.Row
        ensure_schema(db)
        db.execute("BEGIN IMMEDIATE")
        set_format(db, engine, phase="active", migration_id="shared-test")
        db.commit()
    os.chown(engine.database_path, -1, gid)
    os.chmod(engine.database_path, 0o660)

    # Simulate legacy 0600 worker.lock created earlier, then healed by Worker under shared_group_gid.
    lock_file = state / "worker.lock"
    lock_file.write_bytes(b"")
    os.chmod(lock_file, 0o600)

    monkeypatch.setattr("app.deployment.service.load_settings", lambda _: engine)
    settings = Settings(
        _env_file=None,
        news_sync_enabled=False,
        deploy_state_root=state,
        deploy_engine_config=tmp_path / "engine.json",
        deploy_execution_enabled=True,
        deploy_database_gid=gid,
        feishu_app_id="cli_aa04dd8797f8dbd1",
        deploy_tenant_id="tenant-test",
    )
    service = DeploymentService(settings)
    monkeypatch.setattr(service, "executor_ready", lambda: True)

    fake_backend = SimpleNamespace(
        lock_fd=None,
        recovery_boot_id=lambda: "boot-1",
    )
    worker = Worker(
        service.engine,
        service.store,
        GitSource(service.engine),
        fake_backend,
        shared_group_gid=gid,
    )
    worker.ensure_lock_permissions()
    assert stat.S_IMODE(lock_file.stat().st_mode) == 0o660

    # 1. Archive (.zip) WITHOUT secretRefs works and writes 0660 archive in 2770/0770 archives dir
    zip_plain = _make_zip_bytes({
        "demo/awesome.yaml": json.dumps({
            "schemaVersion": 1,
            "app": {"name": "ZipPlain", "description": "No secrets", "subdomain": "zippln"},
            "services": {
                "web": {
                    "kind": "web",
                    "build": {"context": ".", "dockerfile": "Dockerfile"},
                    "port": 8080,
                    "healthcheck": {"type": "http", "path": "/health"},
                }
            },
            "routes": [{"path": "/", "match": "prefix", "service": "web"}],
        }),
        "demo/Dockerfile": "FROM python:3.12-slim\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n",
    })
    pf_plain = service.preflight_archive(person(1), zip_plain, filename="plain.zip")
    assert pf_plain["items"] == []
    sub_plain = service.submit(
        person(1), "archive://zippln", "zippln", "shared-zip-plain", commit=pf_plain["commit"]
    )
    assert sub_plain["subdomain"] == "zippln"
    archive_blob = state / "archives" / f"{pf_plain['commit']}.tar.gz"
    assert stat.S_IMODE(archive_blob.stat().st_mode) == 0o660
    prepared_plain = GitSource(service.engine).prepare(service.store.get(sub_plain["id"]), lambda _: None)
    assert prepared_plain["commit"] == pf_plain["commit"]

    # 2. Archive (.zip) WITH secretRefs works under shared worker.lock + encrypted vault
    zip_sec = _make_zip_bytes({
        "demo/awesome.yaml": json.dumps({
            "schemaVersion": 1,
            "app": {"name": "ZipSec", "description": "With secrets", "subdomain": "zipsec"},
            "services": {
                "web": {
                    "kind": "web",
                    "build": {"context": ".", "dockerfile": "Dockerfile"},
                    "port": 8080,
                    "healthcheck": {"type": "http", "path": "/health"},
                    "secretRefs": {"OPENAI_API_KEY": "ZIP_MODEL_KEY"},
                }
            },
            "routes": [{"path": "/", "match": "prefix", "service": "web"}],
        }),
        "demo/Dockerfile": "FROM python:3.12-slim\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n",
    })
    pf_zip_sec = service.preflight_archive(person(1), zip_sec, filename="sec.zip")
    sub_zip_sec = service.submit(
        person(1),
        "archive://zipsec",
        "zipsec",
        "shared-zip-sec",
        commit=pf_zip_sec["commit"],
        values={"ZIP_MODEL_KEY": "zip-secret-val"},
    )
    assert sub_zip_sec["subdomain"] == "zipsec"

    # 3. GitHub repo WITHOUT secretRefs + GitHub repo WITH secretRefs & MASTER_KEY both work
    manifests = {
        "https://github.com/team/ghplain.git": (
            "b" * 40,
            {"app": {"subdomain": "ghpln"}, "services": {"web": {"secretRefs": {}}}},
        ),
        "https://github.com/team/ghsec.git": (
            "c" * 40,
            {
                "app": {"subdomain": "ghsec"},
                "services": {"web": {"secretRefs": {"MODEL_KEY": "API_KEY", "MASTER_KEY": "DATA_MASTER"}}},
            },
        ),
    }
    monkeypatch.setattr(
        GitSource,
        "inspect",
        lambda self, repository, ref="main", **kwargs: {
            "repository": repository,
            "commit": manifests[repository][0],
            "manifest": manifests[repository][1],
        },
    )

    pf_gh_plain = service.preflight(person(1), "https://github.com/team/ghplain")
    assert pf_gh_plain["items"] == []
    sub_gh_plain = service.submit(
        person(1), "https://github.com/team/ghplain", "ghpln", "shared-gh-plain", commit="b" * 40
    )
    assert sub_gh_plain["subdomain"] == "ghpln"

    result = service.submit(
        person(1),
        "https://github.com/team/ghsec",
        "ghsec",
        "shared-gh-submit",
        commit="c" * 40,
        values={"API_KEY": "secret-from-github-flow"},
    )
    assert result["subdomain"] == "ghsec"
    with service.store._connection() as db:
        app_id = service.store.get(result["id"])["app_id"]
        vault = SecretVault(service.engine)
        assert {item["name"] for item in vault.metadata(db, app_id)} == {"API_KEY", "DATA_MASTER"}

    # 4. Operator CLI commands (vault-check & user-list) must succeed on 2770 state_dir
    #    WITHOUT downgrading worker.lock or platform.sqlite3 back to 0600!
    monkeypatch.setattr(engine_cli, "load_settings", lambda _: service.engine)
    assert engine_cli.main(["vault-check"]) == 0
    assert engine_cli.main(["user-list"]) == 0
    capsys.readouterr()
    assert stat.S_IMODE(lock_file.stat().st_mode) == 0o660
    assert stat.S_IMODE(engine.database_path.stat().st_mode) == 0o660
