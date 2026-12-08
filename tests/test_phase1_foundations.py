from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from modules.melodi_mailbox.config import MailConfig, MailTables
from modules.melodi_mailbox.models.models import (
    MailAccountAccessModel,
    MailAccountModel,
    MailFolderModel,
    MailIdentityModel,
    MailSyncStateModel,
)
from modules.melodi_mailbox.providers.autodiscover import autodiscover_mail_settings
from modules.melodi_mailbox.providers.base import MailAccountCredentials
from modules.melodi_mailbox.providers.imap_smtp_provider import ImapSmtpProvider, parse_imap_list_line
from modules.melodi_mailbox.repositories import MailAccountRepository, MailFolderRepository
from modules.melodi_mailbox.services import CryptoService, MailAccountService, MailConnectionService
from modules.melodi_mailbox.services.mail_account_service import MailAccountError


# ── Helpers DB async SQLite en mémoire ────────────────────────────────────────

class _InMemoryDB:
    def __init__(self, engine, session_factory):
        self.engine = engine
        self.session_factory = session_factory

    def get_session(self):
        return self.session_factory()


class _FakeModule:
    def __init__(self, db: _InMemoryDB):
        self.app = SimpleNamespace(db=db, config=SimpleNamespace(secret_key="test_secret_key_melodi_mailbox"))
        self.filter_veto_reason: str | None = None
        self.emitted_events: list[tuple[str, dict]] = []

    async def execute_filter(self, hook_name: str, payload: dict):
        if hook_name == "mail.account.before_delete" and self.filter_veto_reason:
            payload["allowed"] = False
            payload["reason"] = self.filter_veto_reason
        return payload

    async def notify_event_listener(self, event_name: str, data: dict):
        self.emitted_events.append((event_name, data))


async def _make_test_service():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    tables = [
        MailAccountModel.__table__,
        MailAccountAccessModel.__table__,
        MailIdentityModel.__table__,
        MailFolderModel.__table__,
        MailSyncStateModel.__table__,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: [t.create(sync_conn, checkfirst=True) for t in tables])

    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    db = _InMemoryDB(engine, session_factory)
    mod = _FakeModule(db)

    acct_repo = MailAccountRepository(mod)
    folder_repo = MailFolderRepository(mod)
    crypto = CryptoService("unit_test_master_secret")
    conn_svc = MailConnectionService(mod)
    svc = MailAccountService(
        mod,
        account_repo=acct_repo,
        folder_repo=folder_repo,
        crypto_service=crypto,
        connection_service=conn_svc,
    )
    return engine, mod, svc


# ── 1. Tests CryptoService ────────────────────────────────────────────────────

def test_crypto_service_roundtrip_and_wrong_key():
    crypto = CryptoService("super_secret_master_key_123")
    plaintext = "MySmtpAppPassword!2026"
    ciphertext = crypto.encrypt(plaintext)

    assert ciphertext is not None
    assert ciphertext != plaintext
    assert plaintext not in ciphertext
    assert crypto.decrypt(ciphertext) == plaintext
    assert crypto.encrypt("") is None
    assert crypto.decrypt(None) is None

    other_crypto = CryptoService("different_master_key_999")
    with pytest.raises(ValueError):
        other_crypto.decrypt(ciphertext)


# ── 2. Tests Autodiscover & Parsing IMAP ──────────────────────────────────────

def test_autodiscover_known_and_custom_providers():
    gmail = asyncio.run(autodiscover_mail_settings("alice@gmail.com", probe_dns=False))
    assert gmail["detected"] is True
    assert gmail["imap_host"] == "imap.gmail.com"
    assert gmail["imap_port"] == 993
    assert gmail["smtp_host"] == "smtp.gmail.com"
    assert gmail["smtp_port"] == 587

    outlook = asyncio.run(autodiscover_mail_settings("bob@outlook.com", probe_dns=False))
    assert outlook["detected"] is True
    assert outlook["imap_host"] == "outlook.office365.com"

    custom = asyncio.run(autodiscover_mail_settings("contact@byt3lab.example", probe_dns=False))
    assert custom["detected"] is False
    assert custom["imap_host"] == "imap.byt3lab.example"
    assert custom["smtp_host"] == "smtp.byt3lab.example"


def test_parse_imap_list_line_special_use():
    inbox = parse_imap_list_line(b'(\\HasNoChildren) "/" "INBOX"')
    assert inbox is not None
    assert inbox.folder_type == "inbox"
    assert inbox.remote_name == "INBOX"

    sent = parse_imap_list_line(b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Messages envoyes"')
    assert sent is not None
    assert sent.folder_type == "sent"
    assert sent.name == "Messages envoyes"

    noselect = parse_imap_list_line(b'(\\HasChildren \\Noselect) "/" "[Gmail]"')
    assert noselect is None


# ── 3. Tests ImapSmtpProvider & Rate-Limiting ─────────────────────────────────

def test_imap_smtp_provider_connection_success_and_folders():
    creds = MailAccountCredentials(
        email_address="contact@byt3lab.com",
        username="contact@byt3lab.com",
        password="secret",
        imap_host="imap.byt3lab.com",
        imap_port=993,
        imap_security="ssl",
        smtp_host="smtp.byt3lab.com",
        smtp_port=587,
        smtp_security="starttls",
    )

    fake_imap = MagicMock()
    fake_imap.capability.return_value = ("OK", [b"IMAP4rev1 IDLE CONDSTORE"])
    fake_imap.list.return_value = (
        "OK",
        [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Sent) "/" "Sent"',
            b'(\\HasNoChildren \\Trash) "/" "Trash"',
        ],
    )
    fake_smtp = MagicMock()

    with patch("imaplib.IMAP4_SSL", return_value=fake_imap), patch("smtplib.SMTP", return_value=fake_smtp):
        provider = ImapSmtpProvider(creds)
        result = asyncio.run(provider.test_connection())

    assert result.success is True
    assert result.imap_ok is True
    assert result.smtp_ok is True
    assert "IDLE" in result.imap_capabilities
    assert len(result.folders) == 3
    fake_imap.login.assert_called_once_with("contact@byt3lab.com", "secret")
    fake_smtp.starttls.assert_called_once()
    fake_smtp.login.assert_called_once_with("contact@byt3lab.com", "secret")


def test_connection_service_rate_limiting():
    mod = SimpleNamespace(app=None)
    conn_svc = MailConnectionService(mod)
    creds = MailAccountCredentials(
        email_address="fail@byt3lab.com",
        username="fail@byt3lab.com",
        password="bad",
        imap_host="imap.invalid.local",
        smtp_host="smtp.invalid.local",
    )

    with patch.object(
        ImapSmtpProvider,
        "_connect_imap_sync",
        side_effect=ConnectionRefusedError("refused"),
    ), patch("smtplib.SMTP", side_effect=ConnectionRefusedError("refused")):
        for _ in range(MailConfig.MAX_FAILED_AUTH_ATTEMPTS):
            res = asyncio.run(conn_svc.test_connection(creds, rate_limit_key="user_1:fail"))
            assert res.success is False

        blocked = asyncio.run(conn_svc.test_connection(creds, rate_limit_key="user_1:fail"))
        assert blocked.success is False
        assert "Trop de tentatives" in blocked.imap_message


# ── 4. Tests MailAccountService (Multi-comptes, Chiffrement, ACL, before_delete)

def test_account_service_crud_encryption_acl_and_before_delete():
    async def _run():
        engine, mod, svc = await _make_test_service()
        try:
            # 1. Création de deux comptes pour user_1 dans org_A
            acc1 = await svc.create_account(
                "org_A",
                "user_1",
                {
                    "name": "Contact Byt3Lab",
                    "email_address": "contact@byt3lab.com",
                    "imap_host": "imap.byt3lab.com",
                    "imap_port": 993,
                    "imap_security": "ssl",
                    "smtp_host": "smtp.byt3lab.com",
                    "smtp_port": 587,
                    "smtp_security": "starttls",
                    "password": "SuperSecretPassword1!",
                },
            )
            assert acc1["is_default"] is True
            assert acc1["has_credentials"] is True
            assert "password" not in acc1
            assert "encrypted_password" not in acc1

            # Vérifier que le mot de passe est chiffré en base
            raw_model = await svc.account_repo.get_by_id(acc1["account_id"])
            assert raw_model.encrypted_password is not None
            assert "SuperSecretPassword1!" not in raw_model.encrypted_password
            assert svc.crypto.decrypt(raw_model.encrypted_password) == "SuperSecretPassword1!"

            # Dossiers par défaut initialisés
            folders = await svc.list_account_folders(acc1["account_id"], "org_A", "user_1")
            assert any(f["folder_type"] == "inbox" for f in folders)

            # 2. Deuxième compte défini par défaut → bascule is_default
            acc2 = await svc.create_account(
                "org_A",
                "user_1",
                {
                    "name": "Support Byt3Lab",
                    "email_address": "support@byt3lab.com",
                    "imap_host": "imap.byt3lab.com",
                    "smtp_host": "smtp.byt3lab.com",
                    "password": "AnotherPassword2!",
                    "is_default": True,
                },
            )
            assert acc2["is_default"] is True
            refreshed_acc1 = await svc.get_account(acc1["account_id"], "org_A", "user_1")
            assert refreshed_acc1["is_default"] is False

            # 3. Isolation multi-organisations & ACL
            with pytest.raises(MailAccountError) as exc_org:
                await svc.get_account(acc1["account_id"], "org_B", "user_1")
            assert exc_org.value.status_code == 404

            with pytest.raises(MailAccountError) as exc_user:
                await svc.get_account(acc1["account_id"], "org_A", "user_2")
            assert exc_user.value.status_code == 403

            # 4. Veto via filtre mail.account.before_delete
            mod.filter_veto_reason = "Compte lié à des règles CRM actives."
            with pytest.raises(MailAccountError) as exc_veto:
                await svc.delete_account(acc2["account_id"], "org_A", "user_1")
            assert exc_veto.value.code == "DELETE_VETOED"
            assert await svc.account_repo.get_by_id(acc2["account_id"]) is not None
            assert len(mod.emitted_events) == 0

            # 5. Suppression autorisée + émission événement post-commit
            mod.filter_veto_reason = None
            deleted = await svc.delete_account(acc2["account_id"], "org_A", "user_1")
            assert deleted is True
            assert await svc.account_repo.get_by_id(acc2["account_id"]) is None
            assert len(mod.emitted_events) == 1
            assert mod.emitted_events[0][0] == "mail.account.deleted"
            assert mod.emitted_events[0][1]["account_id"] == acc2["account_id"]
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_dynamic_table_prefixing():
    assert MailTables.ACCOUNTS.endswith("accounts")
    assert MailTables.ACCOUNTS != "accounts"
    for model_cls in (
        MailAccountModel,
        MailAccountAccessModel,
        MailIdentityModel,
        MailFolderModel,
        MailSyncStateModel,
    ):
        tname = model_cls.__tablename__
        for constraint in model_cls.__table__.constraints:
            if constraint.name:
                assert tname in constraint.name
        for idx in model_cls.__table__.indexes:
            assert tname in idx.name


def test_api_controller_contract_matches_spa_store():
    """Vérifie le contrat HTTP/JSON des endpoints API consommés par static/spa/store.ts."""
    from modules.melodi_mailbox.controllers.api import MailAPIController
    from modules.melodi_mailbox.module import MelodiMailboxModule

    async def _run():
        engine, mod, svc = await _make_test_service()
        try:
            mail_mod = MelodiMailboxModule()
            mail_mod.account_service = svc
            perms = mail_mod._get_permissions()
            assert len(perms) >= 8

            class _FakeResponse:
                def __init__(self):
                    self.status_code = 200
                    self.payload = None

                def set_status(self, code: int):
                    self.status_code = code

                def send_json(self, data):
                    self.payload = data
                    return data

            def _make_req(body=None, query=None):
                req = SimpleNamespace()
                req.type_request = "api"
                req.body = body or {}
                req.query = query or {}
                req.headers = {"X-Organization-Id": "org_api"}
                req.data_context = {
                    "user_payload": {"user_id": "u_admin", "is_sudo": True, "organization_id": "org_api"}
                }
                req.get_session = lambda k: req.data_context.get(k)
                req.app = SimpleNamespace(
                    cache={},
                    module_manager=SimpleNamespace(get_module=lambda name: mail_mod if name == "melodi_mailbox" else None),
                )
                return req

            # 1. Autodiscover
            res_auto = _FakeResponse()
            await MailAPIController.autodiscover(
                _make_req(body={"email_address": "sales@gmail.com", "probe_dns": False}),
                res_auto,
            )
            assert res_auto.status_code == 200
            assert res_auto.payload["success"] is True
            assert res_auto.payload["data"]["imap_host"] == "imap.gmail.com"

            # 2. Création compte via API
            res_create = _FakeResponse()
            await MailAPIController.create_account(
                _make_req(
                    body={
                        "name": "Commercial",
                        "email_address": "commercial@byt3lab.com",
                        "imap_host": "imap.byt3lab.com",
                        "imap_port": 993,
                        "imap_security": "ssl",
                        "smtp_host": "smtp.byt3lab.com",
                        "smtp_port": 587,
                        "smtp_security": "starttls",
                        "password": "ApiSecretPassword!",
                    }
                ),
                res_create,
            )
            assert res_create.status_code == 201
            assert res_create.payload["success"] is True
            created_id = res_create.payload["data"]["account_id"]
            assert "password" not in res_create.payload["data"]

            # 3. Liste comptes + dossiers
            res_list = _FakeResponse()
            await MailAPIController.list_accounts(_make_req(), res_list)
            assert res_list.payload["success"] is True
            assert len(res_list.payload["data"]) == 1

            res_folders = _FakeResponse()
            await MailAPIController.list_folders(_make_req(query={"account_id": created_id}), res_folders)
            assert res_folders.payload["success"] is True
            assert len(res_folders.payload["data"]) >= 6
        finally:
            await engine.dispose()

    asyncio.run(_run())

