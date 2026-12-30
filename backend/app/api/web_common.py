"""Helpers that several groups of web addresses share."""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from app.config import (
    HydraConfig,
)
from app.system.os_tuning import CAMILLA_LOG_PATH
from pydantic import BaseModel, Field

logger = logging.getLogger("app.api.routes")


_background_tasks: set = set()  # keeps fire-and-forget tasks alive until they finish


def _read_camilladsp_log_lines(limit: int = 100) -> list[str]:

    cam_log = CAMILLA_LOG_PATH
    if not cam_log.is_file():
        return []
    try:
        raw_lines = [
            ln for ln in cam_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()
        ]
        return [f"[camilladsp] {ln}" for ln in raw_lines[-limit:]]
    except Exception:
        return []


async def _mark_log(state, cfg: HydraConfig, text: str, forward: bool = True) -> None:
    """Write a marker line, on a DBA Master also into the rear node's log so both line up."""
    text = " ".join(text.split())
    logger.info("===== %s =====", text)
    if not (forward and cfg.system.node_role == "master" and cfg.dba.enabled and cfg.dba.paired_slave_ip):
        return
    from app.network.dba_discovery import push_slave_command

    async def send() -> None:
        try:
            await push_slave_command(
                cfg.dba.paired_slave_ip, 8000, "POST", "/api/system/logs/mark",
                {"note": f"(from Master) {text}"[:200], "forward": False},
                timeout_s=2.0,
            )  # fmt: skip
        except Exception as exc:
            logger.debug("log marker not sent to the rear node: %s", exc)

    task = asyncio.create_task(send())  # never delays the test signal
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


class EQMeasurementImportRequest(BaseModel):
    preset_id: str | None = None
    preset_name: str = "REW Auto-EQ"
    channel: str = "both"
    target_curve: str = "harman"  # harman | flat
    content: str


class DBAAnalyzeRequest(BaseModel):
    left_txt: str = ""
    right_txt: str = ""
    rear_txt: str | None = None
    left_filename: str = "Left_with_Subs.txt"
    right_filename: str = "Right_with_Subs.txt"
    rear_filename: str = ""
    use_saved: bool = False
    room_length_m: float = Field(default=6.0, ge=1.0, le=30.0)
    room_width_m: float = Field(default=4.5, ge=1.0, le=30.0)
    room_height_m: float = Field(default=2.4, ge=1.5, le=10.0)
    rear_sub_count: Literal[1, 2, 4] = 1
    asymmetric_rear_sub: bool = False
