"""Digest delivery transports: Direct SMTP (preferred), Home Assistant bridge, and preview-only."""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx

from app.config import HydraConfig
from app.system.secrets import get_secret

SMTP_PASSWORD_KEY = "reporting_smtp_password"


def send_smtp(cfg: HydraConfig, config_dir: Path, built: dict[str, Any]) -> None:
    rc = cfg.reporting
    host = (rc.smtp_host or "").strip()
    to_addr = (rc.smtp_to or "").strip()
    from_addr = (rc.smtp_from or rc.smtp_user or "hydrasound@localhost").strip()
    if not host:
        raise ValueError("SMTP host is not configured.")
    if not to_addr:
        raise ValueError("SMTP recipient address is not configured.")

    msg = EmailMessage()
    msg["Subject"] = built["subject"]
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(built["text"])
    msg.add_alternative(built["html"], subtype="html")

    password = get_secret(config_dir, SMTP_PASSWORD_KEY)
    timeout = 15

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


async def send_home_assistant(cfg: HydraConfig, built: dict[str, Any]) -> None:
    ha = cfg.home_assistant
    if not ha.enabled or not (ha.url or "").strip():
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
    async with httpx.AsyncClient(timeout=10.0, verify=ha.verify_ssl) as client:
        res = await client.post(url, json=body, headers=headers)
        res.raise_for_status()


async def deliver(cfg: HydraConfig, config_dir: Path, built: dict[str, Any]) -> str:
    """Deliver a built digest using the configured transport. Returns a short status string."""
    import asyncio

    mode = cfg.reporting.delivery
    if mode == "preview_only":
        return "saved locally (preview only)"
    if mode == "home_assistant":
        await send_home_assistant(cfg, built)
        return "sent via Home Assistant"
    # Default / preferred: direct SMTP.
    await asyncio.to_thread(send_smtp, cfg, config_dir, built)
    return f"sent via SMTP to {cfg.reporting.smtp_to}"
