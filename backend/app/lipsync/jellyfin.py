"""Starts a test clip on a Jellyfin player ("cast"), several times in a row.

Needs the server's address and an API key that the user makes there. The clip has to be in a Jellyfin library;
it is recognised by its size. Hydra only asks for players, looks for the clips, and sends Play and Stop.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable

import httpx

logger = logging.getLogger(__name__)

KEY = "jellyfin_api_key"  # in secrets.json
COUNTDOWN_S = 5
BEGIN_S = 45.0  # from Play until the player shows the clip: some switch the screen first
PAUSE_S = 6.0  # between two starts, more than analyze.NEW_START_S needs
SPARE_S = 40.0  # a player may hold the clip back for a while before it runs
POLL_S = 1.0
clock = time.monotonic


class JellyfinError(RuntimeError):
    """It did not work; the text says why and what to do."""


def new_client(url: str, key: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=url.rstrip("/"), timeout=8.0, headers={"Authorization": f'MediaBrowser Client="Hydra Sound", Device="Hydra Sound", DeviceId="hydra-sound", Version="1", Token="{key}"'})


async def call(client: httpx.AsyncClient, method: str, path: str, **params):
    try:
        res = await client.request(method, path, params=params)
    except httpx.HTTPError as exc:
        raise JellyfinError("Jellyfin does not answer. Check the address, and that the server is on.") from exc
    if res.status_code in (401, 403):
        raise JellyfinError("Jellyfin refused the API key. Make a new one there: Dashboard, API Keys.")
    if res.status_code >= 400:
        raise JellyfinError(f"Jellyfin answered with error {res.status_code}.")
    try:
        return res.json() if res.content else None
    except ValueError as exc:
        raise JellyfinError("This address does not answer like a Jellyfin server.") from exc


async def check(url: str, key: str) -> dict:
    """Does this address and key work? ``{"ok", "what", "text"}``; ``what`` is wrong: "address" or "key".

    First without the key, so that it is not sent to something that is no Jellyfin server."""

    def no(what: str, text: str) -> dict:
        return {"ok": False, "what": what, "text": text}

    try:
        async with new_client(url, "") as client:
            res = await client.get("/System/Info/Public")
    except httpx.TimeoutException:
        return no("address", f"No answer from {url} within 8 seconds. Check the address, and that the server is on.")
    except httpx.ConnectError as exc:
        why = str(exc).lower()
        if "certificate" in why or "ssl" in why:
            return no("address", f"{url} answers, but its https certificate is not accepted. Use its http address instead, usually with port 8096.")
        if "name" in why and ("resol" in why or "known" in why):
            return no("address", f"The name in {url} is not known on this network. Use the server's IP address.")
        return no("address", f"Nothing answers at {url}. Check the address and the port (usually 8096), and that Jellyfin is running.")
    except httpx.HTTPError:
        return no("address", f"{url} does not answer like a web server. Check http or https, and the port (usually 8096).")
    if res.is_redirect:
        return no("address", f"{url} sends on to {res.headers.get('location', 'another address')[:120]}. Enter that address instead.")
    try:
        about = res.json() if res.is_success else None
    except ValueError:
        about = None
    if not isinstance(about, dict) or not about.get("Version"):
        return no("address", f"Something answers at {url}, but it is not a Jellyfin server. Check the port (usually 8096).")
    server = f"{str(about.get('ServerName') or 'Jellyfin')[:60]} (Jellyfin {str(about['Version'])[:20]})"
    if not key:
        return no("key", f"Found {server}. An API key is missing: make one there, Dashboard, API Keys.")
    try:
        async with new_client(url, key) as client:
            n = len(await players(client))
    except JellyfinError as exc:
        return no("key", f"Found {server}, but: {exc}")
    now = "No player can be controlled now; open the Jellyfin app on one." if not n else f"{n} player{'' if n == 1 else 's'} can be controlled now."
    return {"ok": True, "what": "", "text": f"Connected to {server}. The API key works. {now}"}


def player_name(session: dict) -> tuple[str, bool]:
    """(the name for the results, whether it can delay its own sound)"""
    words = f"{session.get('Client') or ''} {session.get('DeviceName') or ''}".lower()
    if "mpv" in words:
        return "PC with mpv", True
    if "roku" in words or "jellyrock" in words:
        return "Roku", False
    return str(session.get("DeviceName") or session.get("Client") or "Player")[:40], False


async def players(client: httpx.AsyncClient) -> list[dict]:
    found = []
    for s in await call(client, "GET", "/Sessions") or []:
        kinds = s.get("PlayableMediaTypes") or (s.get("Capabilities") or {}).get("PlayableMediaTypes") or []
        if not (s.get("SupportsRemoteControl") or s.get("SupportsMediaControl")) or "Video" not in kinds:
            continue
        name, own = player_name(s)
        found.append({"id": str(s["Id"]), "device": str(s.get("DeviceName") or ""), "app": str(s.get("Client") or ""), "user": str(s.get("UserName") or ""), "player": name, "own_delay": own, "busy": bool(s.get("NowPlayingItem"))})
    return sorted(found, key=lambda p: (p["device"].lower(), p["app"].lower()))


def _file(path: str) -> str:
    return re.split(r"[\\/]", path)[-1].lower()


async def find_clips(client: httpx.AsyncClient, clips: list[dict]) -> dict[str, str]:
    """Hydra's clip id -> Jellyfin's item id, for the clips that are in a library."""
    found: dict[str, str] = {}
    for word in ("lipsync", "hydra"):
        res = await call(client, "GET", "/Items", recursive="true", searchTerm=word, mediaTypes="Video", fields="Path,MediaSources", limit=200)
        for item in (res or {}).get("Items") or []:
            sources = item.get("MediaSources") or [{}]
            for clip in clips:
                same = any(s.get("Size") == clip["bytes"] for s in sources) or _file(str(item.get("Path") or "")) == clip["file"].lower()
                if same:
                    found.setdefault(clip["id"], str(item["Id"]))
        if len(found) == len(clips):
            break
    return found


def conversion(session: dict) -> str:
    """Why the sound that arrives is not the clip's own, or ""."""
    info = session.get("TranscodingInfo") or {}
    if (session.get("PlayState") or {}).get("PlayMethod") == "Transcode" and info and not info.get("IsAudioDirect", True):
        return f"Jellyfin converted the sound to {str(info.get('AudioCodec') or 'another format').upper()}. This is not a measurement of the clip's format. Check the player's sound settings in Jellyfin."
    return ""


class Cast:
    """One clip on one player, some times in a row."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self.status: dict = {"step": "", "start": 0, "starts": 0, "error": "", "warnings": [], "player": "", "own_delay": False, "clip": "", "device": "", "left_s": 0}

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def view(self) -> dict:
        return {**self.status, "running": self.running}

    def start(self, url: str, key: str, session_id: str, clip: dict, length_s: float, starts: int, on_end: Callable[[], None] | None = None) -> None:
        if self.running:
            raise JellyfinError("A clip is being cast already.")
        self.status = {"step": "countdown", "start": 0, "starts": starts, "error": "", "warnings": [], "player": "", "own_delay": False, "clip": clip["id"], "device": "", "left_s": COUNTDOWN_S}
        self._task = asyncio.create_task(self._run(url, key, session_id, clip, length_s, starts, on_end))

    async def _run(self, url: str, key: str, session_id: str, clip: dict, length_s: float, starts: int, on_end: Callable[[], None] | None) -> None:
        playing = False
        async with new_client(url, key) as client:
            try:
                target = next((p for p in await players(client) if p["id"] == session_id), None)
                if target is None:
                    raise JellyfinError("This player is not there any more. Open its Jellyfin app and search again.")
                item = (await find_clips(client, [clip])).get(clip["id"])
                if item is None:
                    raise JellyfinError("This clip is not in a Jellyfin library. Copy it there and let Jellyfin scan the library.")
                self.status.update(player=target["player"], own_delay=target["own_delay"], device=target["device"])
                for left in range(COUNTDOWN_S, 0, -1):
                    self.status["left_s"] = left
                    await asyncio.sleep(1)
                for n in range(1, starts + 1):
                    self.status.update(step="starting", start=n, left_s=0)
                    playing = True
                    await call(client, "POST", f"/Sessions/{session_id}/Playing", playCommand="PlayNow", itemIds=item, startPositionTicks=0)
                    await self._one(client, session_id, item, length_s)
                    playing = False
                    logger.info("[lipsync] cast: start %d of %d on %s (%s) done", n, starts, target["device"], target["app"])
                    if n < starts:
                        self.status["step"] = "pause"
                        await asyncio.sleep(PAUSE_S)
                self.status["step"] = "done"
            except JellyfinError as exc:
                self.status.update(step="", error=str(exc))
                logger.warning("[lipsync] cast: %s", exc)
            except asyncio.CancelledError:
                self.status.update(step="stopped")
                raise
            except Exception as exc:
                logger.exception("[lipsync] cast failed")
                self.status.update(step="", error=str(exc) or type(exc).__name__)
            finally:
                if playing:
                    try:
                        await asyncio.wait_for(call(client, "POST", f"/Sessions/{session_id}/Playing/Stop"), 4)
                    except (JellyfinError, TimeoutError):
                        pass
                if on_end is not None:
                    on_end()

    async def _one(self, client: httpx.AsyncClient, session_id: str, item: str, length_s: float) -> None:
        """Until the clip has played to its end."""
        began, seen, quiet = clock(), False, 0
        while True:
            await asyncio.sleep(POLL_S)
            passed = clock() - began
            session = next((s for s in await call(client, "GET", "/Sessions") or [] if str(s.get("Id")) == session_id), None)
            if session is None:
                raise JellyfinError("The player closed its connection.")
            on = str((session.get("NowPlayingItem") or {}).get("Id") or "").replace("-", "") == item.replace("-", "")
            if on:
                quiet = 0
                if not seen:
                    seen = True
                    self.status["step"] = "playing"
                position = float((session.get("PlayState") or {}).get("PositionTicks") or 0) / 1e7
                self.status["left_s"] = max(0, round(length_s - position))
                if (why := conversion(session)) and why not in self.status["warnings"]:
                    self.status["warnings"] = [*self.status["warnings"], why]
                if position >= length_s - 0.5 or passed > length_s + SPARE_S:
                    await call(client, "POST", f"/Sessions/{session_id}/Playing/Stop")  # some players stay on the last picture
                    return
            elif seen:
                quiet += 1
                if quiet >= 2:  # one answer without it can be a gap
                    if passed < length_s - 5:
                        raise JellyfinError("The clip was stopped before its end.")
                    return
            elif passed > BEGIN_S:
                raise JellyfinError("The player did not start the clip. Is it on, and can it play the file?")

    async def cancel(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task])
