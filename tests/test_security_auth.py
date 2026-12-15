import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import jwt
from fastapi import FastAPI

# Add src to sys.path so server and utils can be imported directly
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if SRC_DIR.as_posix() not in sys.path:
    sys.path.insert(0, SRC_DIR.as_posix())
if PROJECT_ROOT.as_posix() not in sys.path:
    sys.path.insert(0, PROJECT_ROOT.as_posix())

from tests.fixture_constants import (  # noqa: E402
    OTHER_BACKUP_ID,
    OTHER_SERVER_ID,
    TEST_BACKUP_ID,
    TEST_BACKUP_NAME,
    TEST_SEED_DIR_NAME,
    TEST_SERVER_ID,
    TEST_SERVER_NAME,
)
from tests.test_env import (  # noqa: E402
    DEFAULT_TEST_CSRF,
    INSTANCE_ADMIN_DISCORD_ID,
    STRONG_TEST_SECRET,
    SocketFreeTestEventLoop,
    has_local_live_backup_fixture,
    has_local_test_backup_fixture,
    make_jwt,
    make_test_client,
)
import server  # noqa: E402


GUILD_ELYSIUM = TEST_SERVER_ID
GUILD_OTHER = OTHER_SERVER_ID
BACKUP_ELYSIUM = TEST_BACKUP_ID
BACKUP_OTHER = OTHER_BACKUP_ID
REGULAR_USER_DISCORD_ID = "111222333444555666"


class TestStartupAndJWTConfig(unittest.TestCase):
    """Tests production JWT fail-fast, ephemeral non-prod fallback, /api/health, and disabled OpenAPI docs."""

    def test_health_endpoint_is_unauthenticated(self):
        client = make_test_client(server.app)
        resp = client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})

    def test_production_rejects_missing_weak_and_placeholder_jwt_secrets(self):
        bad_secrets = [
            "",
            "short_secret_under_32_chars",
            "dev_secret",
            "dev-secret-change-me",
            "your_random_secure_jwt_secret_here",
        ]
        for secret_val in bad_secrets:
            with self.subTest(secret=secret_val):
                with patch.dict(
                    os.environ,
                    {"SOCRATES_ENV": "production", "JWT_SECRET": secret_val},
                    clear=False,
                ):
                    with self.assertRaises(RuntimeError):
                        server.validate_startup_security()

    def test_k_service_implies_production_mode(self):
        with patch.dict(
            os.environ,
            {
                "SOCRATES_ENV": "development",
                "K_SERVICE": "socrates-cloud-run",
                "JWT_SECRET": "dev-secret-change-me",
            },
            clear=False,
        ):
            self.assertTrue(server.is_production_env())
            self.assertFalse(server.is_dev_login_enabled())
            with self.assertRaises(RuntimeError):
                server.validate_startup_security()

    def test_non_production_generates_process_wide_ephemeral_secret_when_unset(self):
        with patch.dict(
            os.environ,
            {"SOCRATES_ENV": "development", "K_SERVICE": "", "JWT_SECRET": ""},
            clear=False,
        ):
            with patch.object(server.t, "global_log") as mock_log:
                server._EPHEMERAL_DEV_JWT_SECRET = None
                server._EPHEMERAL_DEV_JWT_WARNED = False
                secret1 = server.resolve_jwt_secret()
                secret2 = server.resolve_jwt_secret()
                self.assertEqual(secret1, secret2)
                self.assertGreaterEqual(len(secret1), 32)
                self.assertNotIn(secret1.lower(), server.KNOWN_WEAK_JWT_SECRETS)
                mock_log.assert_called_once()

    def test_production_import_fails_fast_and_valid_prod_disables_docs_and_dev_login(self):
        base_env = os.environ.copy()
        base_env["PYTHONPATH"] = f"{SRC_DIR.as_posix()}{os.pathsep}{PROJECT_ROOT.as_posix()}"

        # 1) Missing/weak JWT_SECRET in production must crash startup import
        bad_env = dict(base_env)
        bad_env["SOCRATES_ENV"] = "production"
        bad_env["JWT_SECRET"] = "dev_secret"
        proc_fail = subprocess.run(
            [sys.executable, "-c", "import server"],
            cwd=PROJECT_ROOT.as_posix(),
            env=bad_env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc_fail.returncode, 0)
        self.assertIn("RuntimeError", proc_fail.stderr)

        # 2) Valid strong secret in production disables /docs, /redoc, /openapi.json and /api/auth/dev-login
        prod_env = dict(base_env)
        prod_env["SOCRATES_ENV"] = "production"
        prod_env["JWT_SECRET"] = STRONG_TEST_SECRET
        prod_env["SOCRATES_ENABLE_DEV_LOGIN"] = "true"
        prod_env["SOCRATES_DEV_ROLE"] = "instance_admin"
        script = (
            "import json, server; "
            "from tests.test_env import make_test_client; "
            "c = make_test_client(server.app); "
            "out = {"
            "'health': c.get('/api/health').status_code, "
            "'docs': c.get('/docs').status_code, "
            "'redoc': c.get('/redoc').status_code, "
            "'openapi': c.get('/openapi.json').status_code, "
            "'dev_post': c.post('/api/auth/dev-login').status_code, "
            "'dev_get': c.get('/api/auth/dev-login').status_code"
            "}; "
            "print(json.dumps(out))"
        )
        proc_ok = subprocess.run(
            [sys.executable, "-c", script],
            cwd=PROJECT_ROOT.as_posix(),
            env=prod_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        statuses = json.loads(proc_ok.stdout.strip().splitlines()[-1])
        self.assertEqual(statuses["health"], 200)
        self.assertEqual(statuses["docs"], 404)
        self.assertEqual(statuses["redoc"], 404)
        self.assertEqual(statuses["openapi"], 404)
        self.assertEqual(statuses["dev_post"], 404)
        self.assertEqual(statuses["dev_get"], 404)


class TestDevLoginQuarantine(unittest.TestCase):
    """Tests strict opt-in gating, GET removal, proxy/IP rejections, claims, and TTL of /api/auth/dev-login."""

    def test_get_dev_login_route_does_not_exist(self):
        client = make_test_client(server.app)
        resp = client.get("/api/auth/dev-login")
        self.assertIn(resp.status_code, {404, 405})

    def test_dev_login_endpoint(self):
        from fastapi import Response
        from server import dev_login

        mock_req = MagicMock()
        mock_req.headers = {}
        mock_req.client = MagicMock(host="127.0.0.1")
        resp = Response()
        with patch.dict(
            os.environ,
            {
                "SOCRATES_ENV": "development",
                "SOCRATES_ENABLE_DEV_LOGIN": "true",
                "SOCRATES_DEV_ROLE": "instance_admin",
                "K_SERVICE": "",
            },
            clear=False,
        ):
            res = dev_login(resp, mock_req)
        self.assertEqual(res["status"], "success")
        self.assertIn("user", res)
        self.assertIn("authorized_guilds", res["user"])

    def test_dev_login_deduplicates_authorized_guilds(self):
        from fastapi import Request, Response
        from server import dev_login

        mock_resp = Response()
        mock_req = MagicMock(spec=Request)
        mock_req.headers = {}
        mock_req.client = MagicMock(host="127.0.0.1")
        with patch.dict(
            os.environ,
            {
                "SOCRATES_ENV": "development",
                "SOCRATES_ENABLE_DEV_LOGIN": "true",
                "SOCRATES_DEV_ROLE": "instance_admin",
                "K_SERVICE": "",
            },
            clear=False,
        ):
            res = dev_login(mock_resp, mock_req)
        self.assertEqual(res["status"], "success")
        guilds = res["user"]["authorized_guilds"]
        guild_ids = [g["id"] for g in guilds]
        self.assertEqual(len(guild_ids), len(set(guild_ids)), "Guild IDs must be deduplicated in dev_login")

    def test_register_dev_login_requires_all_four_conditions(self):
        cases = [
            {
                "SOCRATES_ENV": "staging",
                "K_SERVICE": "",
                "SOCRATES_ENABLE_DEV_LOGIN": "true",
                "SOCRATES_DEV_ROLE": "instance_admin",
            },
            {
                "SOCRATES_ENV": "development",
                "K_SERVICE": "svc",
                "SOCRATES_ENABLE_DEV_LOGIN": "true",
                "SOCRATES_DEV_ROLE": "instance_admin",
            },
            {
                "SOCRATES_ENV": "development",
                "K_SERVICE": "",
                "SOCRATES_ENABLE_DEV_LOGIN": "false",
                "SOCRATES_DEV_ROLE": "instance_admin",
            },
            {
                "SOCRATES_ENV": "development",
                "K_SERVICE": "",
                "SOCRATES_ENABLE_DEV_LOGIN": "true",
                "SOCRATES_DEV_ROLE": "",
            },
            {
                "SOCRATES_ENV": "development",
                "K_SERVICE": "",
                "SOCRATES_ENABLE_DEV_LOGIN": "true",
                "SOCRATES_DEV_ROLE": "superuser",
            },
        ]
        for env_vals in cases:
            with self.subTest(env=env_vals):
                temp_app = FastAPI()
                with patch.dict(os.environ, env_vals, clear=False):
                    registered = server.register_dev_login_route(temp_app)
                self.assertFalse(registered)
                resp = make_test_client(temp_app).post("/api/auth/dev-login")
                self.assertEqual(resp.status_code, 404)

    def test_dev_login_http_proxy_headers_non_loopback_and_claims(self):
        temp_app = FastAPI()
        env_vals = {
            "SOCRATES_ENV": "development",
            "K_SERVICE": "",
            "SOCRATES_ENABLE_DEV_LOGIN": "true",
            "SOCRATES_DEV_ROLE": "viewer",
            "SOCRATES_DEV_ID": INSTANCE_ADMIN_DISCORD_ID,
            "SOCRATES_INSTANCE_ADMINS": INSTANCE_ADMIN_DISCORD_ID,
            "JWT_SECRET": STRONG_TEST_SECRET,
        }
        with patch.dict(os.environ, env_vals, clear=False):
            self.assertTrue(server.register_dev_login_route(temp_app))
            client = make_test_client(temp_app)

            # Proxy headers must be rejected with 403
            r_xff = client.post("/api/auth/dev-login", headers={"X-Forwarded-For": "8.8.8.8"})
            self.assertEqual(r_xff.status_code, 403)
            r_fwd = client.post("/api/auth/dev-login", headers={"Forwarded": "for=8.8.8.8"})
            self.assertEqual(r_fwd.status_code, 403)

            # Non-loopback client host must be rejected with 403
            mock_req = MagicMock()
            mock_req.headers = {}
            mock_req.client = MagicMock(host="198.51.100.10")
            from fastapi import HTTPException, Response
            with self.assertRaises(HTTPException) as ctx:
                server.dev_login(Response(), mock_req)
            self.assertEqual(ctx.exception.status_code, 403)

            # Valid local POST succeeds with viewer role (NOT instance_admin even though SOCRATES_DEV_ID is in SOCRATES_INSTANCE_ADMINS!)
            r_ok = client.post("/api/auth/dev-login")
            self.assertEqual(r_ok.status_code, 200)
            body = r_ok.json()
            self.assertEqual(body["user"]["id"], INSTANCE_ADMIN_DISCORD_ID)
            self.assertEqual(body["user"]["auth_method"], "dev")
            self.assertEqual(body["user"]["dev_role"], "viewer")
            self.assertFalse(body["user"]["is_instance_admin"])

            token = r_ok.cookies.get("__session")
            self.assertTrue(token)
            decoded = jwt.decode(token, STRONG_TEST_SECRET, algorithms=["HS256"])
            self.assertEqual(decoded["auth_method"], "dev")
            self.assertEqual(decoded["dev_role"], "viewer")
            self.assertEqual(decoded["sub"], INSTANCE_ADMIN_DISCORD_ID)
            ttl_seconds = decoded["exp"] - decoded["iat"] if "iat" in decoded else None
            # Verify 12h TTL
            now_ts = int(datetime.now(timezone.utc).timestamp())
            self.assertGreater(decoded["exp"] - now_ts, 11 * 3600)
            self.assertLessEqual(decoded["exp"] - now_ts, 12 * 3600 + 60)
            self.assertEqual(ttl_seconds, 12 * 3600)

            # Now test with SOCRATES_DEV_ROLE=instance_admin
            with patch.dict(os.environ, {"SOCRATES_DEV_ROLE": "instance_admin"}, clear=False):
                r_admin = client.post("/api/auth/dev-login")
                self.assertEqual(r_admin.status_code, 200)
                self.assertTrue(r_admin.json()["user"]["is_instance_admin"])


class TestOAuthAndGuildVerification(unittest.TestCase):
    """Tests Discord OAuth login guild verification without backups_index.json bypass and InstanceAdmin login."""

    def setUp(self):
        server.clear_bot_guilds_cache()

    def tearDown(self):
        server.clear_bot_guilds_cache()

    def test_auth_discord_does_not_trust_backups_index_when_bot_not_in_guild(self):
        class FakeResp:
            def __init__(self, status_code, data):
                self.status_code = status_code
                self._data = data
                self.text = json.dumps(data)

            def json(self):
                return self._data

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def post(self, url, data=None, headers=None):
                return FakeResp(200, {"access_token": "tok_123"})

            async def get(self, url, headers=None):
                auth = (headers or {}).get("Authorization", "")
                if url.endswith("/users/@me"):
                    return FakeResp(200, {"id": REGULAR_USER_DISCORD_ID, "username": "Alice", "avatar": None})
                if url.endswith("/users/@me/guilds") and auth == "Bearer tok_123":
                    # User is in GUILD_ELYSIUM, which exists in backups_index.json
                    return FakeResp(200, [{"id": GUILD_ELYSIUM, "name": TEST_SERVER_NAME}])
                if url.endswith("/users/@me/guilds") and auth == "Bot test_bot_token":
                    # Bot is NOT in GUILD_ELYSIUM (only in some unrelated guild)
                    return FakeResp(200, [{"id": "777777777777777777", "name": "OtherBotGuild"}])
                return FakeResp(404, {})

        with patch.dict(
            os.environ,
            {
                "DISCORD_CLIENT_ID": "cid",
                "DISCORD_CLIENT_SECRET": "csec",
                "DISCORD_REDIRECT_URI": "http://localhost:5173/callback",
                "SOCRATES_ALLOWED_REDIRECT_URIS": "http://localhost:5173/callback",
                "DISCORD_TOKEN": "test_bot_token",
                "JWT_SECRET": STRONG_TEST_SECRET,
                "SOCRATES_INSTANCE_ADMINS": INSTANCE_ADMIN_DISCORD_ID,
                "SOCRATES_ENV": "development",
                "K_SERVICE": "",
            },
            clear=False,
        ):
            with patch.object(server.httpx, "AsyncClient", FakeAsyncClient):
                client = make_test_client(server.app)
                login_res = client.get("/api/auth/login-url")
                self.assertEqual(login_res.status_code, 200)
                state = login_res.json()["state"]
                resp = client.post("/api/auth/discord", json={"code": "oauth_code", "state": state})
                # Previously this succeeded because backups_index.json was unconditionally unioned into bot_guilds!
                self.assertEqual(resp.status_code, 403)

    def test_auth_discord_allows_instance_admin_with_no_guild_overlap(self):
        class FakeResp:
            def __init__(self, status_code, data):
                self.status_code = status_code
                self._data = data
                self.text = json.dumps(data)

            def json(self):
                return self._data

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def post(self, url, data=None, headers=None):
                return FakeResp(200, {"access_token": "tok_admin"})

            async def get(self, url, headers=None):
                auth = (headers or {}).get("Authorization", "")
                if url.endswith("/users/@me"):
                    return FakeResp(200, {"id": INSTANCE_ADMIN_DISCORD_ID, "username": "RootAdmin", "avatar": None})
                if url.endswith("/users/@me/guilds") and auth == "Bearer tok_admin":
                    return FakeResp(200, [])
                if url.endswith("/users/@me/guilds") and auth == "Bot test_bot_token":
                    return FakeResp(200, [{"id": GUILD_ELYSIUM, "name": TEST_SERVER_NAME}])
                return FakeResp(404, {})

        with patch.dict(
            os.environ,
            {
                "DISCORD_CLIENT_ID": "cid",
                "DISCORD_CLIENT_SECRET": "csec",
                "DISCORD_REDIRECT_URI": "http://localhost:5173/callback",
                "SOCRATES_ALLOWED_REDIRECT_URIS": "http://localhost:5173/callback",
                "DISCORD_TOKEN": "test_bot_token",
                "JWT_SECRET": STRONG_TEST_SECRET,
                "SOCRATES_INSTANCE_ADMINS": INSTANCE_ADMIN_DISCORD_ID,
                "SOCRATES_ENV": "development",
                "K_SERVICE": "",
            },
            clear=False,
        ):
            with patch.object(server.httpx, "AsyncClient", FakeAsyncClient):
                client = make_test_client(server.app)
                login_res = client.get("/api/auth/login-url")
                self.assertEqual(login_res.status_code, 200)
                state = login_res.json()["state"]
                resp = client.post("/api/auth/discord", json={"code": "oauth_code", "state": state})
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertEqual(body["user"]["id"], INSTANCE_ADMIN_DISCORD_ID)
                self.assertTrue(body["user"]["is_instance_admin"])
                self.assertEqual(body["user"]["authorized_guilds"], [])

                # /api/auth/me reflects enriched id and is_instance_admin
                me_resp = client.get("/api/auth/me")
                self.assertEqual(me_resp.status_code, 200)
                self.assertEqual(me_resp.json()["user"]["id"], INSTANCE_ADMIN_DISCORD_ID)
                self.assertTrue(me_resp.json()["user"]["is_instance_admin"])

    def test_live_bot_guilds_ttl_cache(self):
        calls = {"count": 0}

        class FakeResp:
            status_code = 200

            def json(self):
                return [{"id": GUILD_ELYSIUM}]

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def get(self, url, headers=None):
                calls["count"] += 1
                return FakeResp()

        with patch.dict(os.environ, {"DISCORD_TOKEN": "bot_tok_ttl"}, clear=False):
            with patch.object(server.httpx, "AsyncClient", FakeAsyncClient):
                g1 = asyncio.run(server.fetch_live_bot_guilds_async(), loop_factory=SocketFreeTestEventLoop)
                g2 = asyncio.run(server.fetch_live_bot_guilds_async(), loop_factory=SocketFreeTestEventLoop)
                self.assertEqual(g1, {GUILD_ELYSIUM})
                self.assertEqual(g2, {GUILD_ELYSIUM})
                self.assertEqual(calls["count"], 1)


class TestRouteAuthAndBOLA(unittest.TestCase):
    """Tests 401 unauthenticated denials, 403/404 BOLA across backups/guilds, and InstanceAdmin gates."""

    def setUp(self):
        server.clear_bot_guilds_cache()
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        (root / "out").mkdir(parents=True, exist_ok=True)
        (root / "Backups" / TEST_SEED_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (root / "Backups" / TEST_BACKUP_NAME).mkdir(parents=True, exist_ok=True)
        (root / "Backups" / "el_meu_server").mkdir(parents=True, exist_ok=True)
        (root / "Backups" / TEST_SEED_DIR_NAME / "backup_config.json").write_text(
            json.dumps({"name": TEST_SERVER_NAME}), encoding="utf-8"
        )
        (root / "Backups" / TEST_BACKUP_NAME / "backup_config.json").write_text(
            json.dumps({"name": TEST_SERVER_NAME}), encoding="utf-8"
        )
        (root / "Backups" / "el_meu_server" / "backup_config.json").write_text(
            json.dumps({"name": "Other"}), encoding="utf-8"
        )
        self.index_entries = [
            {
                "backup_id": BACKUP_ELYSIUM,
                "backup_name": TEST_BACKUP_NAME,
                "server_id": GUILD_ELYSIUM,
                "server_name": TEST_SERVER_NAME,
                "path": f"Backups/{TEST_BACKUP_NAME}",
            },
            {
                "backup_id": BACKUP_OTHER,
                "backup_name": "el_meu_server",
                "server_id": GUILD_OTHER,
                "server_name": "Other",
                "path": "Backups/el_meu_server",
            },
        ]
        self.data_root_patcher = patch.object(server, "get_data_root", return_value=self.tmpdir.name)
        self.index_patcher = patch.object(
            server.t,
            "get_backups_index",
            side_effect=lambda: [dict(entry) for entry in self.index_entries],
        )
        self.data_root_patcher.start()
        self.index_patcher.start()

        self.client = make_test_client(server.app)
        self.env_patcher = patch.dict(
            os.environ,
            {
                "JWT_SECRET": STRONG_TEST_SECRET,
                "SOCRATES_INSTANCE_ADMINS": INSTANCE_ADMIN_DISCORD_ID,
                "SOCRATES_ENV": "development",
                "K_SERVICE": "",
                "DISCORD_TOKEN": "secret_bot_token_value",
                "DISCORD_CLIENT_SECRET": "secret_client_secret_value",
            },
            clear=False,
        )
        self.env_patcher.start()

    def tearDown(self):
        from db.session import close_all_engines
        self.env_patcher.stop()
        self.index_patcher.stop()
        self.data_root_patcher.stop()
        close_all_engines()
        self.tmpdir.cleanup()
        server.clear_bot_guilds_cache()

    def _cookies_for_regular_user(self, guild_ids=None, sub=REGULAR_USER_DISCORD_ID):
        guilds = [{"id": gid, "name": f"Guild {gid}"} for gid in (guild_ids or [GUILD_ELYSIUM])]
        token = make_jwt(
            {
                "sub": sub,
                "username": "RegularUser",
                "auth_method": "discord",
                "authorized_guilds": guilds,
            }
        )
        return {"__session": token}

    def _cookies_for_instance_admin(self):
        token = make_jwt(
            {
                "sub": INSTANCE_ADMIN_DISCORD_ID,
                "username": "InstanceAdmin",
                "auth_method": "discord",
                "authorized_guilds": [],
            }
        )
        return {"__session": token}

    def test_unauthenticated_requests_return_401(self):
        endpoints = [
            ("GET", "/api/codices"),
            ("GET", "/api/codices-paths"),
            ("POST", "/api/codices"),
            ("GET", f"/api/servers/{GUILD_ELYSIUM}/categories"),
            ("GET", "/api/config/global"),
            ("PUT", "/api/config/global"),
            ("GET", "/api/logs/global"),
            ("DELETE", "/api/logs/global"),
            ("POST", "/api/admin/test-backup/reset"),
            ("POST", "/api/admin/test-backup/seed"),
            ("POST", "/api/admin/upgrade-all"),
            ("POST", "/api/admin/tests/run"),
            ("GET", "/api/admin/tests/status"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/config"),
            ("PUT", f"/api/codices/{BACKUP_ELYSIUM}/config"),
            ("POST", f"/api/codices/{BACKUP_ELYSIUM}/cancel"),
            ("POST", f"/api/codices/{BACKUP_ELYSIUM}/upgrade"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/characters"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/scenes"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/sessions"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/events"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/groups"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/curation/summary"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/scene-issues"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/flagged-messages"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/me/writer"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/logs"),
            ("GET", f"/api/codices/{BACKUP_ELYSIUM}/logs/raw"),
            ("DELETE", f"/api/codices/{BACKUP_ELYSIUM}/logs"),
        ]
        for method, path in endpoints:
            with self.subTest(method=method, path=path):
                resp = self.client.request(method, path)
                self.assertEqual(resp.status_code, 401)

    def test_forged_cli_claims_in_jwt_are_rejected_with_401(self):
        forged_direct = make_jwt({"sub": "0", "auth_method": "discord", "_direct_call": True})
        forged_cli = make_jwt({"sub": "0", "auth_method": "cli"})
        forged_http = make_jwt({"sub": "0", "auth_method": "discord", "_verified_http": True})
        for tok in (forged_direct, forged_cli, forged_http):
            resp = self.client.get("/api/config/global", cookies={"__session": tok})
            self.assertEqual(resp.status_code, 401)

    def test_get_backups_filtering_for_regular_user_vs_instance_admin(self):
        # Bot is in GUILD_ELYSIUM, NOT in GUILD_OTHER
        with patch.object(server, "get_live_bot_guilds", return_value={GUILD_ELYSIUM}):
            # Regular user has both guilds in JWT, but bot is only in GUILD_ELYSIUM
            reg_cookies = self._cookies_for_regular_user([GUILD_ELYSIUM, GUILD_OTHER])
            resp_reg = self.client.get("/api/codices", cookies=reg_cookies)
            self.assertEqual(resp_reg.status_code, 200)
            reg_items = resp_reg.json()
            self.assertTrue(len(reg_items) > 0)
            self.assertTrue(all(str(b["server_id"]) == GUILD_ELYSIUM for b in reg_items))
            self.assertTrue(all(b["bot_in_guild"] is True for b in reg_items))

            # InstanceAdmin sees ALL backups including GUILD_OTHER with accurate bot_in_guild flag
            admin_cookies = self._cookies_for_instance_admin()
            resp_admin = self.client.get("/api/codices", cookies=admin_cookies)
            self.assertEqual(resp_admin.status_code, 200)
            admin_items = resp_admin.json()
            by_id = {str(b["backup_id"]): b for b in admin_items}
            self.assertIn(BACKUP_ELYSIUM, by_id)
            self.assertIn(BACKUP_OTHER, by_id)
            self.assertTrue(by_id[BACKUP_ELYSIUM]["bot_in_guild"])
            self.assertFalse(by_id[BACKUP_OTHER]["bot_in_guild"])

    def test_backup_bola_and_archived_guild_access(self):
        # Bot is in BOTH guilds, regular user only belongs to GUILD_ELYSIUM
        with patch.object(server, "get_live_bot_guilds", return_value={GUILD_ELYSIUM, GUILD_OTHER}):
            reg_admin_tok = make_jwt(
                {
                    "sub": REGULAR_USER_DISCORD_ID,
                    "username": "Alice",
                    "auth_method": "discord",
                    "authorized_guilds": [
                        {"id": GUILD_ELYSIUM, "name": TEST_SERVER_NAME, "permissions": 0x8}
                    ],
                }
            )
            reg_cookies = {"__session": reg_admin_tok}

            # Allowed on own guild backup
            r_own = self.client.get(f"/api/codices/{BACKUP_ELYSIUM}/config", cookies=reg_cookies)
            self.assertEqual(r_own.status_code, 200)

            # Denied (403) on other guild backup across endpoints
            for method, path in [
                ("GET", f"/api/codices/{BACKUP_OTHER}"),
                ("GET", f"/api/codices/{BACKUP_OTHER}/config"),
                ("GET", f"/api/codices/{BACKUP_OTHER}/logs"),
                ("GET", f"/api/codices/{BACKUP_OTHER}/scenes"),
                ("GET", f"/api/codices/{BACKUP_OTHER}/events"),
                ("GET", f"/api/codices/{BACKUP_OTHER}/curation/summary"),
                ("POST", f"/api/codices/{BACKUP_OTHER}/upgrade"),
                ("POST", f"/api/codices/{BACKUP_OTHER}/cancel"),
            ]:
                with self.subTest(method=method, path=path):
                    r = self.client.request(
                        method,
                        path,
                        cookies=reg_cookies,
                        headers={"X-CSRF-Token": DEFAULT_TEST_CSRF},
                    )
                    self.assertEqual(r.status_code, 403)

            # Nonexistent backup returns 404
            r_missing = self.client.get("/api/codices/999999999/config", cookies=reg_cookies)
            self.assertEqual(r_missing.status_code, 404)

        # Now bot leaves GUILD_OTHER (archived backup)
        with patch.object(server, "get_live_bot_guilds", return_value={GUILD_ELYSIUM}):
            reg_both = self._cookies_for_regular_user([GUILD_ELYSIUM, GUILD_OTHER])
            r_reg_archived = self.client.get(f"/api/codices/{BACKUP_OTHER}/config", cookies=reg_both)
            self.assertEqual(r_reg_archived.status_code, 403)

            admin_cookies = self._cookies_for_instance_admin()
            r_admin_archived = self.client.get(f"/api/codices/{BACKUP_OTHER}/config", cookies=admin_cookies)
            self.assertEqual(r_admin_archived.status_code, 200)

    def test_instance_admin_endpoints_reject_non_admin_and_scrub_test_runner_env(self):
        reg_cookies = self._cookies_for_regular_user([GUILD_ELYSIUM, GUILD_OTHER])
        admin_only_endpoints = [
            ("GET", "/api/config/global", None),
            ("PUT", "/api/config/global", {"admin": {}}),
            ("GET", "/api/logs/global", None),
            ("DELETE", "/api/logs/global", None),
            ("POST", "/api/codices", {"admin": {"serverId": GUILD_ELYSIUM, "serverName": "Elysium", "backupName": "Test"}}),
            ("POST", "/api/admin/test-backup/reset", None),
            ("POST", "/api/admin/test-backup/seed", None),
            ("POST", "/api/admin/upgrade-all", None),
            ("POST", "/api/admin/tests/run", None),
            ("GET", "/api/admin/tests/status", None),
        ]
        with patch.object(server, "get_live_bot_guilds", return_value={GUILD_ELYSIUM, GUILD_OTHER}):
            for method, path, payload in admin_only_endpoints:
                with self.subTest(method=method, path=path):
                    kwargs = {"cookies": reg_cookies, "headers": {"X-CSRF-Token": DEFAULT_TEST_CSRF}}
                    if payload is not None:
                        kwargs["json"] = payload
                    resp = self.client.request(method, path, **kwargs)
                    self.assertEqual(resp.status_code, 403)

        # InstanceAdmin can run /api/admin/tests/run even in production, staged in /tmp with secrets scrubbed
        admin_cookies = self._cookies_for_instance_admin()
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = "OK"
        mock_proc.stderr = ""
        captured = {}

        def _fake_subprocess_run(*args, **kwargs):
            child_env = dict(kwargs.get("env") or {})
            data_dir = child_env.get("SOCRATES_DATA_DIR", "")
            captured["env"] = child_env
            captured["staged_exists"] = bool(data_dir) and Path(data_dir).exists()
            captured["staged_clean_exists"] = bool(data_dir) and (
                Path(data_dir) / "Backups" / TEST_SEED_DIR_NAME / "backup_config.json"
            ).exists()
            return mock_proc

        with patch.dict(os.environ, {"SOCRATES_ENV": "production"}, clear=False):
            with patch.object(server.subprocess, "run", side_effect=_fake_subprocess_run):
                resp = self.client.post(
                    "/api/admin/tests/run",
                    cookies=admin_cookies,
                    headers={"X-CSRF-Token": DEFAULT_TEST_CSRF},
                )
                self.assertEqual(resp.status_code, 202)
                self.assertEqual(resp.json()["status"], "running")

                status_body = None
                for _ in range(100):
                    r_st = self.client.get("/api/admin/tests/status", cookies=admin_cookies)
                    self.assertEqual(r_st.status_code, 200)
                    status_body = r_st.json()
                    if status_body.get("status") != "running":
                        break
                    time.sleep(0.02)

                self.assertIsNotNone(status_body)
                self.assertEqual(status_body["status"], "success")
                called_env = captured["env"]
                self.assertNotIn("DISCORD_TOKEN", called_env)
                self.assertNotIn("DISCORD_CLIENT_SECRET", called_env)
                self.assertNotIn("JWT_SECRET", called_env)
                self.assertEqual(called_env.get("SOCRATES_PRODUCTION_TESTS_ONLY"), "1")
                self.assertEqual(called_env.get("SOCRATES_TEST_SUITE"), "1")
                self.assertEqual(called_env.get("SOCRATES_SQLITE_TMP_CACHE"), "0")
                self.assertEqual(called_env.get("SOCRATES_TEST_DATA_STAGE_DONE"), "1")
                staged_data_dir = called_env.get("SOCRATES_DATA_DIR", "")
                self.assertTrue(staged_data_dir)
                self.assertNotEqual(Path(staged_data_dir).resolve(), Path(self.tmpdir.name).resolve())
                self.assertTrue(captured["staged_exists"])
                self.assertTrue(captured["staged_clean_exists"])
                audit_db_path = called_env.get("SOCRATES_GLOBAL_AUDIT_DB_PATH", "")
                self.assertTrue(audit_db_path)
                self.assertTrue(
                    Path(audit_db_path).resolve().is_relative_to(Path(staged_data_dir).resolve())
                )

    def test_run_python_tests_lock_returns_409_when_already_running(self):
        admin_cookies = self._cookies_for_instance_admin()
        acquired = server._TEST_RUN_LOCK.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            resp = self.client.post(
                "/api/admin/tests/run",
                cookies=admin_cookies,
                headers={"X-CSRF-Token": DEFAULT_TEST_CSRF},
            )
            self.assertEqual(resp.status_code, 409)
        finally:
            server._TEST_RUN_LOCK.release()

    def test_run_python_tests_timeout_records_failed_status_and_releases_lock(self):
        admin_cookies = self._cookies_for_instance_admin()
        timeout_err = subprocess.TimeoutExpired(
            cmd=["python", "-m", "unittest"],
            timeout=400,
            output=b"\x1b[93mpartial stdout\x1b[0m",
            stderr=b"partial stderr",
        )
        with patch.object(server.subprocess, "run", side_effect=timeout_err):
            resp = self.client.post(
                "/api/admin/tests/run",
                cookies=admin_cookies,
                headers={"X-CSRF-Token": DEFAULT_TEST_CSRF},
            )
            self.assertEqual(resp.status_code, 202)

            body = None
            for _ in range(100):
                r_st = self.client.get("/api/admin/tests/status", cookies=admin_cookies)
                self.assertEqual(r_st.status_code, 200)
                body = r_st.json()
                if body.get("status") != "running":
                    break
                time.sleep(0.02)

        self.assertIsNotNone(body)
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["returncode"], -1)
        self.assertIn("timed out", body["message"].lower())
        self.assertIn("partial stdout", body["output"])
        self.assertIn("partial stderr", body["output"])
        self.assertNotIn("\x1b[93m", body["output"])

        # Lock MUST be released even after TimeoutExpired
        acquired = server._TEST_RUN_LOCK.acquire(blocking=False)
        self.assertTrue(acquired, "_TEST_RUN_LOCK was not released after TimeoutExpired")
        server._TEST_RUN_LOCK.release()

        # Verify error audit entry recorded in global audit log
        r_audit = self.client.get(
            "/api/admin/audit-logs",
            params={"action": "admin.tests_run"},
            cookies=admin_cookies,
        )
        self.assertEqual(r_audit.status_code, 200)
        items = r_audit.json().get("items", [])
        self.assertTrue(
            any(
                it.get("status") == "error" and (it.get("metadata") or {}).get("timeout") == 400
                for it in items
            ),
            f"Expected admin.tests_run timeout audit entry, got: {items}",
        )

    def test_fixture_helpers_depend_only_on_fixture_presence_even_in_production(self):
        with patch.dict(
            os.environ,
            {
                "SOCRATES_ENV": "production",
                "SOCRATES_PRODUCTION_TESTS_ONLY": "1",
                "SOCRATES_DATA_DIR": self.tmpdir.name,
            },
            clear=False,
        ):
            self.assertTrue(has_local_test_backup_fixture())
            self.assertFalse(has_local_live_backup_fixture())

            # Empty Elysium directory without backup.sqlite must still return False
            elysium_dir = Path(self.tmpdir.name) / "Backups" / "Elysium"
            elysium_dir.mkdir(parents=True, exist_ok=True)
            self.assertFalse(has_local_live_backup_fixture())

            # Both Elysium/backup.sqlite and el_meu_server/backup.sqlite must exist for True
            (elysium_dir / "backup.sqlite").write_bytes(b"")
            self.assertFalse(has_local_live_backup_fixture())
            (Path(self.tmpdir.name) / "Backups" / "el_meu_server" / "backup.sqlite").write_bytes(b"")
            self.assertTrue(has_local_live_backup_fixture())

        with tempfile.TemporaryDirectory() as empty_dir:
            with patch.dict(
                os.environ,
                {
                    "SOCRATES_ENV": "production",
                    "SOCRATES_PRODUCTION_TESTS_ONLY": "1",
                    "SOCRATES_DATA_DIR": empty_dir,
                },
                clear=False,
            ):
                self.assertFalse(has_local_test_backup_fixture())
                self.assertFalse(has_local_live_backup_fixture())

    def test_production_admin_test_endpoints_do_not_hijack_data_dir_or_import_unittest(self):
        with tempfile.TemporaryDirectory() as tmp_root_str:
            tmp_root = Path(tmp_root_str)
            clean_dir = tmp_root / "Backups" / TEST_SEED_DIR_NAME
            (clean_dir / "Info").mkdir(parents=True, exist_ok=True)
            (clean_dir / "backup_config.json").write_text("{}", encoding="utf-8")
            (clean_dir / "Info" / "backup_info.json").write_text(
                json.dumps({
                    "id": GUILD_ELYSIUM,
                    "name": TEST_SERVER_NAME,
                    "updated_at": "2026-01-01T00:00:00Z",
                    "categories": [],
                }),
                encoding="utf-8",
            )
            (clean_dir / "Info" / "character_list.json").write_text("[]", encoding="utf-8")
            (tmp_root / "Backups" / "backups_index.json").write_text(
                json.dumps([
                    {
                        "backup_id": BACKUP_ELYSIUM,
                        "backup_name": TEST_BACKUP_NAME,
                        "server_id": GUILD_ELYSIUM,
                        "server_name": TEST_SERVER_NAME,
                        "path": f"Backups/{TEST_BACKUP_NAME}",
                    }
                ]),
                encoding="utf-8",
            )
            stale_dir = tmp_root / "Backups" / TEST_BACKUP_NAME
            stale_dir.mkdir(parents=True, exist_ok=True)
            (stale_dir / "stale.txt").write_text("old", encoding="utf-8")

            admin_tok = make_jwt(
                {
                    "sub": INSTANCE_ADMIN_DISCORD_ID,
                    "username": "inst-admin",
                    "auth_method": "discord",
                    "guilds": [GUILD_ELYSIUM],
                }
            )
            prod_env = dict(os.environ)
            for k in (
                "SOCRATES_TEST_SUITE",
                "SOCRATES_PRODUCTION_TESTS_ONLY",
                "SOCRATES_TEST_DATA_STAGE_DONE",
                "SOCRATES_GLOBAL_AUDIT_DB_PATH",
                "SOCRATES_SQLITE_TMP_DIR",
                "K_SERVICE",
            ):
                prod_env.pop(k, None)
            prod_env["SOCRATES_ENV"] = "production"
            prod_env["JWT_SECRET"] = STRONG_TEST_SECRET
            prod_env["SOCRATES_INSTANCE_ADMINS"] = INSTANCE_ADMIN_DISCORD_ID
            prod_env["SOCRATES_DATA_DIR"] = tmp_root.as_posix()
            prod_env["SOCRATES_SQLITE_TMP_CACHE"] = "1"
            prod_env["SOCRATES_SQLITE_TMP_DIR"] = (tmp_root / "_tmp_sqlite").as_posix()
            prod_env["PYTHONPATH"] = os.pathsep.join([SRC_DIR.as_posix(), PROJECT_ROOT.as_posix()])

            clean_script = (
                "import asyncio, json, os, selectors, sys, threading\n"
                "import server\n"
                "from res import constants as c\n"
                "from db.session import resolve_global_audit_db_path\n"
                "from fastapi.testclient import TestClient\n"
                "class _W(selectors.BaseSelector):\n"
                "    def __init__(self):\n"
                "        self._c = threading.Condition()\n"
                "        self._w = False\n"
                "        self._m = {}\n"
                "    def register(self, f, e, d=None): return selectors.SelectorKey(f, 0, e, d)\n"
                "    def unregister(self, f): return None\n"
                "    def modify(self, f, e, d=None): return None\n"
                "    def select(self, timeout=None):\n"
                "        with self._c:\n"
                "            if not self._w: self._c.wait(timeout=timeout)\n"
                "            self._w = False\n"
                "        return []\n"
                "    def close(self):\n"
                "        with self._c:\n"
                "            self._w = True\n"
                "            self._c.notify_all()\n"
                "    def get_map(self): return self._m\n"
                "class _L(asyncio.SelectorEventLoop):\n"
                "    def __init__(self):\n"
                "        self._ws = _W()\n"
                "        super().__init__(selector=self._ws)\n"
                "    def _make_self_pipe(self): pass\n"
                "    def _close_self_pipe(self): pass\n"
                "    def _write_to_self(self):\n"
                "        with self._ws._c:\n"
                "            self._ws._w = True\n"
                "            self._ws._c.notify_all()\n"
                "client = TestClient(server.app, headers={'X-Requested-With': 'Socrates-UI'}, backend_options={'loop_factory': _L})\n"
                f"client.cookies.set('__session', {admin_tok!r})\n"
                f"hdrs = {{'X-CSRF-Token': {DEFAULT_TEST_CSRF!r}}}\n"
                "r1 = client.post('/api/admin/test-backup/reset', headers=hdrs)\n"
                "r2 = client.post('/api/admin/test-backup/seed', headers=hdrs)\n"
                "orig_run = server.subprocess.run\n"
                "server.subprocess.run = lambda *a, **kw: type('P', (), {'returncode': 0, 'stdout': 'OK', 'stderr': ''})()\n"
                "try:\n"
                "    import time as _t\n"
                "    r3 = client.post('/api/admin/tests/run', headers=hdrs)\n"
                "    for _ in range(100):\n"
                "        r_st = client.get('/api/admin/tests/status')\n"
                "        if r_st.json().get('status') != 'running':\n"
                "            break\n"
                "        _t.sleep(0.02)\n"
                "finally:\n"
                "    server.subprocess.run = orig_run\n"
                "import tests.test_env\n"
                "out = {\n"
                "    'r1': r1.status_code, 'r2': r2.status_code, 'r3': r3.status_code,\n"
                "    'data_dir': os.environ.get('SOCRATES_DATA_DIR'),\n"
                "    'const_root': c.DATA_ROOT,\n"
                "    'tmp_cache': os.environ.get('SOCRATES_SQLITE_TMP_CACHE'),\n"
                "    'stage_done': os.environ.get('SOCRATES_TEST_DATA_STAGE_DONE'),\n"
                "    'audit_path': resolve_global_audit_db_path(),\n"
                "    'unittest_loaded': 'unittest' in sys.modules,\n"
                "}\n"
                "print(json.dumps(out))\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", clean_script],
                cwd=PROJECT_ROOT.as_posix(),
                env=prod_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            res = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(res["r1"], 200)
            self.assertEqual(res["r2"], 200)
            self.assertEqual(res["r3"], 202)
            self.assertFalse(res["unittest_loaded"])
            self.assertEqual(Path(res["data_dir"]).resolve(), tmp_root.resolve())
            self.assertEqual(Path(res["const_root"]).resolve(), tmp_root.resolve())
            self.assertEqual(res["tmp_cache"], "1")
            self.assertIsNone(res["stage_done"])
            self.assertEqual(
                Path(res["audit_path"]).resolve(),
                (tmp_root / "out" / "global_audit.sqlite").resolve(),
            )
            self.assertFalse((stale_dir / "stale.txt").exists())
            self.assertTrue((stale_dir / "backup.sqlite").exists())
            self.assertTrue((stale_dir / "backup_config.json").exists())

            # Verify python -m unittest in production STILL stages isolated /tmp
            ut_script = (
                "import json, os, unittest\n"
                "from pathlib import Path\n"
                "import tests.test_env\n"
                "class T(unittest.TestCase):\n"
                "    def test_isolated(self):\n"
                "        self.assertEqual(os.environ.get('SOCRATES_TEST_DATA_STAGE_DONE'), '1')\n"
                "        self.assertNotEqual(Path(os.environ['SOCRATES_DATA_DIR']).resolve(), Path("
                f"{tmp_root.as_posix()!r}"
                ").resolve())\n"
                "res = unittest.main(exit=False)\n"
                "assert res.result.wasSuccessful()\n"
            )
            ut_proc = subprocess.run(
                [sys.executable, "-c", ut_script],
                cwd=PROJECT_ROOT.as_posix(),
                env=prod_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(ut_proc.returncode, 0, ut_proc.stderr + "\n" + ut_proc.stdout)


if __name__ == "__main__":
    unittest.main()
