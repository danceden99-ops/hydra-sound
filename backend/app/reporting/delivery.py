"""Digest delivery transports: Direct SMTP (preferred), Home Assistant bridge, and preview-only."""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx

from app.config import HydraConfig
from app.system.secrets import get_secret

logger = logging.getLogger(__name__)
SMTP_PASSWORD_KEY = "reporting_smtp_password"


def send_smtp(cfg: HydraConfig, config_dir: Path, built: dict[str, Any], *, kind: str = "report") -> None:
    rc = cfg.reporting
    host = (rc.smtp_host or "").strip()
    to_addr = (rc.smtp_to or "").strip()
    from_addr = (rc.smtp_from or rc.smtp_user or "hydrasound@localhost").strip()
    if not host:
        logger.warning("[reporting] %s email skipped: SMTP host is not configured", kind)
        raise ValueError("SMTP host is not configured.")
    if not to_addr:
        logger.warning("[reporting] %s email skipped: SMTP recipient address is not configured", kind)
        raise ValueError("SMTP recipient address is not configured.")

    msg = EmailMessage()
    msg["Subject"] = built["subject"]
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(built["text"])
    msg.add_alternative(built["html"], subtype="html")

    password = get_secret(config_dir, SMTP_PASSWORD_KEY)
    timeout = 15
    logger.info(
        "[reporting] Connecting to SMTP %s:%s (tls=%s, user=%s, to=%s, kind=%s)",
        host,
        rc.smtp_port,
        rc.smtp_tls,
        rc.smtp_user or "(none)",
        to_addr,
        kind,
    )

    try:
        if rc.smtp_tls == "ssl":
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, rc.smtp_port, timeout=timeout, context=ctx) as server:
                if rc.smtp_user and password:
                    server.login(rc.smtp_user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, rc.smtp_port, timeout=timeout) as server:
                if rc.smtp_tls == "starttls":
                    server.starttls(context=ssl.create_default_context())
                if rc.smtp_user and password:
                    server.login(rc.smtp_user, password)
                server.send_message(msg)
        logger.info(
            "[reporting] %s email sent via SMTP %s:%s to %s (%s)",
            kind,
            host,
            rc.smtp_port,
            to_addr,
            built["subject"],
        )
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        logger.warning(
            "[reporting] Failed to send %s email via SMTP %s:%s to %s: %s: %s",
            kind,
            host,
            rc.smtp_port,
            to_addr,
            type(exc).__name__,
            exc,
        )
        raise


async def send_home_assistant(cfg: HydraConfig, built: dict[str, Any], *, kind: str = "report") -> None:
    ha = cfg.home_assistant
    if not ha.enabled or not (ha.url or "").strip():
        logger.warning("[reporting] %s delivery via Home Assistant skipped: integration disabled or URL missing", kind)
        raise ValueError("Home Assistant integration is not enabled or URL is missing.")
    url = ha.url.rstrip("/") + "/api/services/persistent_notification/create"
    headers = {"Content-Type": "application/json"}
    if ha.token:
        headers["Authorization"] = f"Bearer {ha.token}"
    body = {
        "title": built["subject"],
        "message": built["text"][:4000],
        "notification_id": "hydrasound_weekly_digest",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0, verify=ha.verify_ssl) as client:
            res = await client.post(url, json=body, headers=headers)
            res.raise_for_status()
        logger.info("[reporting] %s sent via Home Assistant (%s)", kind, ha.url)
    except Exception as exc:
        logger.warning("[reporting] Failed to send %s via Home Assistant (%s): %s", kind, ha.url, exc)
        raise


async def deliver(cfg: HydraConfig, config_dir: Path, built: dict[str, Any], *, kind: str = "report") -> str:
    """Deliver a built digest using the configured transport. Returns a short status string."""
    import asyncio

    mode = cfg.reporting.delivery
    if mode == "preview_only":
        logger.info("[reporting] %s saved locally (preview only)", kind)
        return "saved locally (preview only)"
    if mode == "home_assistant":
        await send_home_assistant(cfg, built, kind=kind)
        return "sent via Home Assistant"
    # Default / preferred: direct SMTP.
    await asyncio.to_thread(send_smtp, cfg, config_dir, built, kind=kind)
    return f"sent via SMTP to {cfg.reporting.smtp_to}"
