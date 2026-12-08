from __future__ import annotations

import asyncio
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from modules.melodi_mailbox.config import MailConfig, MailTables
from modules.melodi_mailbox.models.models import (
    MailAccountAccessModel,
    MailAccountModel,
    MailAttachmentModel,
    MailFolderModel,
    MailIdentityModel,
    MailMessageModel,
    MailSyncStateModel,
    MailThreadModel,
)
from modules.melodi_mailbox.providers.base import FetchBatchResult, FetchedAttachmentData, FetchedEmailData
from modules.melodi_mailbox.repositories import (
    MailAccountRepository,
    MailFolderRepository,
    MailMessageRepository,
)
from modules.melodi_mailbox.services import (
    CryptoService,
    MailAccountService,
    MailAttachmentService,
    MailConnectionService,
    MailMessageService,
    MailSendService,
    MailSyncService,
    MailThreadService,
    SanitizerService,
)
from modules.melodi_mailbox.services.mail_account_service import MailAccountError
from modules.melodi_mailbox.services.mail_attachment_service import MailAttachmentError


class _InMemoryDB:
    def __init__(self, engine, session_factory):
        self.engine = engine
        self.session_factory = session_factory

    def get_session(self):
        return self.session_factory()


class _FakeHookAction:
    def __init__(self):
        self.stored_blobs: dict[str, bytes] = {}
        self._counter = 0

    async def execute(self, target_module: str, action_name: str, payload: dict):
        if target_module == "melodi_media" and action_name == "upload_media":
            self._counter += 1
            mid = f"media_{self._counter}"
            file_obj = payload["file"]
            self.stored_blobs[mid] = file_obj.read()
            return {"media_id": mid, "filename": file_obj.filename, "path_dir": "mail/2026", "storage_backend": "local"}
        if target_module == "melodi_media" and action_name == "resolve_media_batch":
            for ent in payload.get("entities", []):
                ent["media_url"] = f"/media/{ent.get('media_id')}"
            return payload.get("entities", [])
        if target_module == "melodi_media" and action_name == "get_media_info":
            mid = payload.get("media_id")
            if mid in self.stored_blobs:
                return {"media_id": mid, "filename": mid, "path_dir": "mail/2026", "storage_backend": "local"}
        return None


class _FakeModule:
    def __init__(self, db: _InMemoryDB):
        self.hook_action = _FakeHookAction()
        self.storage = SimpleNamespace(read=lambda filename, path_dir, backend=None: self.hook_action.stored_blobs[filename])
        self.app = SimpleNamespace(
            db=db,
            config=SimpleNamespace(secret_key="phase2_secret_key"),
            cache={},
            storage=self.storage,
            hook_manager=SimpleNamespace(action=self.hook_action),
        )
        self.filter_veto_reason: str | None = None
        self.emitted_events: list[tuple[str, dict]] = []

    async def execute_filter(self, hook_name: str, payload: dict):
        if hook_name == "mail.message.before_delete" and self.filter_veto_reason:
            payload["allowed"] = False
            payload["reason"] = self.filter_veto_reason
        return payload

    async def notify_event_listener(self, event_name: str, data: dict):
        self.emitted_events.append((event_name, data))


async def _make_phase2_env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    tables = [
        MailAccountModel.__table__,
        MailAccountAccessModel.__table__,
        MailIdentityModel.__table__,
        MailFolderModel.__table__,
        MailSyncStateModel.__table__,
        MailThreadModel.__table__,
        MailMessageModel.__table__,
        MailAttachmentModel.__table__,
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: [t.create(sync_conn, checkfirst=True) for t in tables])

    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    db = _InMemoryDB(engine, session_factory)
    mod = _FakeModule(db)

    acct_repo = MailAccountRepository(mod)
    folder_repo = MailFolderRepository(mod)
    msg_repo = MailMessageRepository(mod)
    crypto = CryptoService("phase2_master_secret")
    conn_svc = MailConnectionService(mod)
    acct_svc = MailAccountService(mod, acct_repo, folder_repo, crypto, conn_svc)
    att_svc = MailAttachmentService(mod, msg_repo)
    thread_svc = MailThreadService(mod, msg_repo)
    sync_svc = MailSyncService(mod, acct_svc, conn_svc, acct_repo, folder_repo, msg_repo, thread_svc, att_svc)
    msg_svc = MailMessageService(mod, acct_svc, conn_svc, acct_repo, folder_repo, msg_repo, thread_svc, att_svc)
    send_svc = MailSendService(mod, acct_svc, conn_svc, acct_repo, folder_repo, msg_repo, thread_svc, att_svc)
    return engine, mod, acct_svc, sync_svc, msg_svc, send_svc, att_svc


# ── 1. SanitizerService ───────────────────────────────────────────────────────

def test_sanitizer_strips_xss_and_blocks_remote_images():
    dirty = (
        '<div>Hello <script>alert(1)</script>'
        '<a href="javascript:evil()" onclick="steal()">Click</a>'
        '<img src="https://tracker.example.com/pixel.png">'
        '<img src="cid:logo123"></div>'
    )
    cleaned = SanitizerService.sanitize_html(
        dirty, block_remote_images=True, cid_map={"logo123": "/media/logo"}
    )
    assert "<script>" not in cleaned.lower()
    assert "alert(1)" not in cleaned
    assert "onclick" not in cleaned.lower()
    assert "javascript:" not in cleaned.lower()
    assert 'data-blocked-src="https://tracker.example.com/pixel.png"' in cleaned
    assert 'src="/media/logo"' in cleaned


# ── 2. MailAttachmentService (Sécurité & Déduplication) ───────────────────────

def test_attachment_validation_and_deduplication():
    async def _run():
        engine, mod, _, _, _, _, att_svc = await _make_phase2_env()
        try:
            with pytest.raises(MailAttachmentError) as exc_ext:
                att_svc.validate_attachment("malware.exe", 1024)
            assert exc_ext.value.code == "BLOCKED_ATTACHMENT_TYPE"

            with pytest.raises(MailAttachmentError) as exc_size:
                att_svc.validate_attachment("huge.zip", MailConfig.MAX_ATTACHMENT_SIZE_BYTES + 1)
            assert exc_size.value.code == "ATTACHMENT_TOO_LARGE"

            a1 = await att_svc.store_attachment_bytes("org1", "msg1", "facture.pdf", b"%PDF-1.4 same")
            a2 = await att_svc.store_attachment_bytes("org1", "msg2", "copie.pdf", b"%PDF-1.4 same")
            assert a1.media_id == a2.media_id  # Dédupliqué via SHA-256
        finally:
            await engine.dispose()

    asyncio.run(_run())


# ── 3. Sync IMAP, Threading, Lecture, Flags, Déplacement & Suppression ────────

def test_sync_threading_read_flags_move_and_before_delete():
    async def _run():
        engine, mod, acct_svc, sync_svc, msg_svc, _, _ = await _make_phase2_env()
        try:
            acc = await acct_svc.create_account(
                "org1",
                "user1",
                {
                    "name": "Pro",
                    "email_address": "pro@byt3lab.com",
                    "imap_host": "imap.byt3lab.com",
                    "smtp_host": "smtp.byt3lab.com",
                    "password": "pass",
                },
            )
            folders = await acct_svc.list_account_folders(acc["account_id"], "org1", "user1")
            inbox = next(f for f in folders if f["folder_type"] == "inbox")

            fake_provider = MagicMock()
            fake_provider.list_folders = AsyncMock(return_value=[])
            fake_provider.set_message_flags = AsyncMock(return_value=True)
            fake_provider.move_message = AsyncMock(return_value=True)

            msg1 = FetchedEmailData(
                imap_uid=10,
                imap_uid_validity=1001,
                imap_mailbox="INBOX",
                rfc_message_id="<m1@client.com>",
                from_name="Client A",
                from_email="client@acme.com",
                to=[{"name": "Pro", "email": "pro@byt3lab.com"}],
                subject="Devis ERP",
                body_text="Bonjour, merci pour le devis.",
                body_html="<p>Bonjour, merci pour le devis.</p>",
                is_read=False,
                attachments=[
                    FetchedAttachmentData(
                        filename="devis.pdf",
                        mime_type="application/pdf",
                        content=b"%PDF-1.4 devis",
                        size_bytes=14,
                    )
                ],
            )
            msg2 = FetchedEmailData(
                imap_uid=11,
                imap_uid_validity=1001,
                imap_mailbox="INBOX",
                rfc_message_id="<m2@client.com>",
                in_reply_to="<m1@client.com>",
                references=["<m1@client.com>"],
                from_name="Client A",
                from_email="client@acme.com",
                to=[{"name": "Pro", "email": "pro@byt3lab.com"}],
                subject="Re: Devis ERP",
                body_text="Voici notre validation.",
                body_html="<p>Voici notre validation.</p>",
                is_read=False,
            )
            fake_provider.fetch_messages = AsyncMock(
                return_value=FetchBatchResult(uid_validity=1001, last_uid=11, messages=[msg1, msg2])
            )

            sync_svc.connection_service.build_provider = MagicMock(return_value=fake_provider)
            msg_svc.connection_service.build_provider = MagicMock(return_value=fake_provider)

            res = await sync_svc.sync_folder(acc["account_id"], inbox["folder_id"], "org1", "user1")
            assert res["synced"] == 2
            assert any(e[0] == "mail.received" for e in mod.emitted_events)
            assert any(e[0] == "mail.attachment.received" for e in mod.emitted_events)

            # Vérifier que msg1 et msg2 sont regroupés dans le même thread
            threads_page = await msg_svc.list_threads(
                acc["account_id"], "org1", "user1", folder_id=inbox["folder_id"]
            )
            assert threads_page["total"] == 1
            th = threads_page["items"][0]
            assert th["message_count"] == 2
            assert th["unread_count"] == 2
            assert th["has_attachments"] is True

            detail = await msg_svc.get_thread_detail(th["thread_id"], "org1", "user1")
            assert len(detail["messages"]) == 2
            assert len(detail["messages"][0]["attachments"]) == 1
            assert detail["messages"][0]["attachments"][0]["media_url"].startswith("/media/")

            # Changement de UIDVALIDITY sans créer de doublon
            fake_provider.fetch_messages = AsyncMock(
                return_value=FetchBatchResult(
                    uid_validity=2002,
                    last_uid=1,
                    messages=[
                        FetchedEmailData(
                            imap_uid=1,
                            imap_uid_validity=2002,
                            imap_mailbox="INBOX",
                            rfc_message_id="<m1@client.com>",
                            from_email="client@acme.com",
                            subject="Devis ERP",
                            body_text="Bonjour",
                        )
                    ],
                )
            )
            res2 = await sync_svc.sync_folder(acc["account_id"], inbox["folder_id"], "org1", "user1")
            assert res2["synced"] == 0

            # Marquer lu + favori
            m_ids = [m["message_id"] for m in detail["messages"]]
            await msg_svc.set_flags(m_ids, "org1", "user1", is_read=True, is_starred=True)
            detail_after = await msg_svc.get_thread_detail(th["thread_id"], "org1", "user1")
            assert all(m["is_read"] and m["is_starred"] for m in detail_after["messages"])

            # Déplacer vers Archives
            moved = await msg_svc.move_messages(m_ids, "org1", "user1", target_folder_type="archive")
            assert moved == 2

            # Veto sur suppression définitive
            mod.filter_veto_reason = "Message lié à un ticket support."
            with pytest.raises(MailAccountError) as exc_veto:
                await msg_svc.delete_messages_permanently(m_ids, "org1", "user1")
            assert exc_veto.value.code == "DELETE_VETOED"

            # Suppression définitive autorisée
            mod.filter_veto_reason = None
            deleted = await msg_svc.delete_messages_permanently(m_ids, "org1", "user1")
            assert deleted == 2
        finally:
            await engine.dispose()

    asyncio.run(_run())


# ── 4. MailSendService (Brouillons, Envoi SMTP & Gestion d'Échec) ─────────────

def test_send_service_draft_send_and_failure_retry():
    async def _run():
        engine, mod, acct_svc, _, _, send_svc, _ = await _make_phase2_env()
        try:
            acc = await acct_svc.create_account(
                "org1",
                "user1",
                {
                    "name": "Ventes",
                    "email_address": "ventes@byt3lab.com",
                    "imap_host": "imap.byt3lab.com",
                    "smtp_host": "smtp.byt3lab.com",
                    "password": "pass",
                },
            )

            # 1. Brouillon auto-sauvegardé
            draft = await send_svc.save_draft(
                "org1",
                "user1",
                {
                    "account_id": acc["account_id"],
                    "to": "client@example.com",
                    "subject": "Facture #001",
                    "body_html": "<p>Bonjour</p>",
                },
            )
            assert draft["is_draft"] is True
            assert draft["status"] == "draft"

            # 2. Envoi réussi
            fake_provider = MagicMock()
            fake_provider.send_message = AsyncMock(return_value="<sent-123@byt3lab.com>")
            send_svc.connection_service.build_provider = MagicMock(return_value=fake_provider)

            sent = await send_svc.queue_send(
                "org1",
                "user1",
                {
                    "message_id": draft["message_id"],
                    "account_id": acc["account_id"],
                    "to": "client@example.com",
                    "subject": "Facture #001",
                    "body_html": "<p>Bonjour</p>",
                },
                dispatch_async=False,
            )
            assert sent["status"] == "sent"
            assert sent["is_draft"] is False
            assert any(e[0] == "mail.sent" for e in mod.emitted_events)

            # 3. Échec SMTP avec 3 tentatives + événement mail.failed
            fake_provider.send_message = AsyncMock(side_effect=RuntimeError("SMTP 550 Relay denied"))
            with pytest.raises(MailAccountError) as exc_send:
                await send_svc.queue_send(
                    "org1",
                    "user1",
                    {
                        "account_id": acc["account_id"],
                        "to": "bad@example.com",
                        "subject": "Test échec",
                        "body_text": "Hello",
                    },
                    dispatch_async=False,
                )
            assert exc_send.value.code == "SMTP_SEND_FAILED"
            assert fake_provider.send_message.call_count == MailSendService.MAX_SEND_RETRIES
            assert any(e[0] == "mail.failed" for e in mod.emitted_events)
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_phase2_tables_prefixing():
    for model_cls in (MailThreadModel, MailMessageModel, MailAttachmentModel):
        tname = model_cls.__tablename__
        assert tname != model_cls.__name__
        for c in model_cls.__table__.constraints:
            if c.name:
                assert tname in c.name
        for idx in model_cls.__table__.indexes:
            assert tname in idx.name
