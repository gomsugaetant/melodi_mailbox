from __future__ import annotations

from core.db.partitioning import ensure_partitioned_table_pg, is_postgresql_session
from modules.melodi_mailbox.config import MailTables


def build_mailbox_messages_pg_ddl() -> str:
    accounts_table = MailTables.ACCOUNTS
    folders_table = MailTables.FOLDERS
    threads_table = MailTables.THREADS
    return f"""
CREATE TABLE IF NOT EXISTS {{schema}}.{{table}} (
    message_id VARCHAR(36) NOT NULL,
    account_id VARCHAR(36) NOT NULL REFERENCES {{schema}}.{accounts_table}(account_id) ON DELETE CASCADE,
    folder_id VARCHAR(36) REFERENCES {{schema}}.{folders_table}(folder_id) ON DELETE SET NULL,
    thread_id VARCHAR(36) REFERENCES {{schema}}.{threads_table}(thread_id) ON DELETE SET NULL,
    organization_id VARCHAR(100) NOT NULL DEFAULT 'default',
    rfc_message_id VARCHAR(500),
    in_reply_to VARCHAR(500),
    references_json JSON NOT NULL DEFAULT '[]'::json,
    imap_uid BIGINT,
    imap_uid_validity BIGINT,
    imap_mailbox VARCHAR(255),
    direction VARCHAR(20) NOT NULL DEFAULT 'inbound',
    status VARCHAR(20) NOT NULL DEFAULT 'received',
    from_name VARCHAR(255) NOT NULL DEFAULT '',
    from_email VARCHAR(255) NOT NULL DEFAULT '',
    to_json JSON NOT NULL DEFAULT '[]'::json,
    cc_json JSON NOT NULL DEFAULT '[]'::json,
    bcc_json JSON NOT NULL DEFAULT '[]'::json,
    reply_to VARCHAR(255),
    subject VARCHAR(1000) NOT NULL DEFAULT '',
    snippet VARCHAR(500) NOT NULL DEFAULT '',
    body_text TEXT NOT NULL DEFAULT '',
    body_html_sanitized TEXT NOT NULL DEFAULT '',
    raw_headers_json JSON NOT NULL DEFAULT '{{}}'::json,
    labels_json JSON NOT NULL DEFAULT '[]'::json,
    is_read BOOLEAN NOT NULL DEFAULT FALSE,
    is_starred BOOLEAN NOT NULL DEFAULT FALSE,
    is_important BOOLEAN NOT NULL DEFAULT FALSE,
    is_draft BOOLEAN NOT NULL DEFAULT FALSE,
    has_attachments BOOLEAN NOT NULL DEFAULT FALSE,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    send_retries INTEGER NOT NULL DEFAULT 0,
    send_error TEXT,
    sent_at TIMESTAMP,
    received_at TIMESTAMP NOT NULL DEFAULT NOW(),
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
    PRIMARY KEY (message_id, created_at),
    UNIQUE (account_id, folder_id, imap_uid_validity, imap_uid, created_at)
) PARTITION BY RANGE (created_at)
"""


MAILBOX_MESSAGES_PG_INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_{table}_acct_rfc_msg_id ON {schema}.{table} (account_id, rfc_message_id)",
    "CREATE INDEX IF NOT EXISTS ix_{table}_folder_received_at ON {schema}.{table} (folder_id, received_at)",
    "CREATE INDEX IF NOT EXISTS ix_{table}_thread_sent_at ON {schema}.{table} (thread_id, sent_at)",
    "CREATE INDEX IF NOT EXISTS ix_{table}_org_from_email ON {schema}.{table} (organization_id, from_email)",
    "CREATE INDEX IF NOT EXISTS ix_{table}_status_retries ON {schema}.{table} (status, send_retries)",
    "CREATE INDEX IF NOT EXISTS ix_{table}_created_at ON {schema}.{table} (created_at)",
]


async def migrate(options: dict) -> bool:
    migration = options.get("migration")
    session = getattr(migration, "current_session", None)
    if not is_postgresql_session(session):
        return True
    await ensure_partitioned_table_pg(
        session,
        MailTables.MESSAGES,
        build_mailbox_messages_pg_ddl(),
        index_sqls=MAILBOX_MESSAGES_PG_INDEXES,
        drop_incoming_fks=True,
    )
    return True
