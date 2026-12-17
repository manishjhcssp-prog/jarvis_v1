"""Spotify Web API adapter using spotipy (Authorization Code + PKCE) with media-key fallback."""

from __future__ import annotations

import os
from typing import Any, Optional

import config
import system_actions
import ui_control

_SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing"


def _get_client() -> tuple[Optional[Any], Optional[str]]:
    if not config.UI_CONTROL_ENABLED:
        return None, "UI control is disabled."
    client_id = os.environ.get("SPOTIPY_CLIENT_ID") or os.environ.get("JARVIS_SPOTIFY_CLIENT_ID") or ""
    if not client_id:
        return None, "Spotify Client ID is not configured (set SPOTIPY_CLIENT_ID)."
    try:
        import spotipy
        from spotipy.oauth2 import SpotifyPKCE

        redirect_uri = os.environ.get("SPOTIPY_REDIRECT_URI", "http://127.0.0.1:8888/callback")
        auth_manager = SpotifyPKCE(
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=_SCOPES,
            cache_path=str(config.SPOTIFY_CACHE_FILE),
        )
        sp = spotipy.Spotify(auth_manager=auth_manager)
        return sp, None
    except Exception as exc:
        return None, f"Spotify client unavailable: {exc}"


def _api_error_or_fallback(err: Exception, media_action: Optional[str] = None) -> dict[str, Any]:
    msg = str(err)
    low = msg.lower()
    if "premium" in low or "403" in low or "restricted" in low:
        base = "Spotify Premium is required for remote playback control via API."
    elif "no active device" in low or "404" in low:
        base = "No active Spotify playback device found. Open Spotify and start playback on a device first."
    else:
        base = f"Spotify API error: {msg[:160]}"

    if media_action:
        system_actions.media_control(media_action)
        return {"ok": False, "fallback": f"media_control({media_action})", "error": f"{base} Fell back to Windows media keys."}
    return {"ok": False, "error": base}


def spotify_search_play(query: str) -> dict[str, Any]:
    gate = ui_control._gate_and_pace("spotify_search_play", "Spotify", query, mutating=True)
    if gate:
        return gate
    sp, err = _get_client()
    if err or sp is None:
        return {"ok": False, "error": err}
    try:
        res = sp.search(q=query, type="track", limit=1)
        items = (res.get("tracks") or {}).get("items") or []
        if not items:
            return {"ok": False, "error": f"No Spotify track found for '{query}'."}
        track = items[0]
        sp.start_playback(uris=[track["uri"]])
        title = f"{track['name']} by {track['artists'][0]['name']}"
        ui_control._append_log("spotify_search_play", "Spotify", title, 1, "allowed", "Playing")
        return {"ok": True, "playing": title, "uri": track["uri"]}
    except Exception as exc:
        return _api_error_or_fallback(exc)


def spotify_pause() -> dict[str, Any]:
    gate = ui_control._gate_and_pace("spotify_pause", "Spotify", "pause", mutating=True)
    if gate:
        return gate
    sp, err = _get_client()
    if err or sp is None:
        system_actions.media_control("play_pause")
        return {"ok": False, "fallback": "media_control(play_pause)", "error": err}
    try:
        sp.pause_playback()
        ui_control._append_log("spotify_pause", "Spotify", "pause", 1, "allowed", "Paused")
        return {"ok": True, "action": "paused"}
    except Exception as exc:
        return _api_error_or_fallback(exc, media_action="play_pause")


def spotify_resume() -> dict[str, Any]:
    gate = ui_control._gate_and_pace("spotify_resume", "Spotify", "resume", mutating=True)
    if gate:
        return gate
    sp, err = _get_client()
    if err or sp is None:
        system_actions.media_control("play_pause")
        return {"ok": False, "fallback": "media_control(play_pause)", "error": err}
    try:
        sp.start_playback()
        ui_control._append_log("spotify_resume", "Spotify", "resume", 1, "allowed", "Resumed")
        return {"ok": True, "action": "resumed"}
    except Exception as exc:
        return _api_error_or_fallback(exc, media_action="play_pause")


def spotify_next() -> dict[str, Any]:
    gate = ui_control._gate_and_pace("spotify_next", "Spotify", "next", mutating=True)
    if gate:
        return gate
    sp, err = _get_client()
    if err or sp is None:
        system_actions.media_control("next")
        return {"ok": False, "fallback": "media_control(next)", "error": err}
    try:
        sp.next_track()
        ui_control._append_log("spotify_next", "Spotify", "next", 1, "allowed", "Next track")
        return {"ok": True, "action": "next"}
    except Exception as exc:
        return _api_error_or_fallback(exc, media_action="next")


def spotify_previous() -> dict[str, Any]:
    gate = ui_control._gate_and_pace("spotify_previous", "Spotify", "previous", mutating=True)
    if gate:
        return gate
    sp, err = _get_client()
    if err or sp is None:
        system_actions.media_control("previous")
        return {"ok": False, "fallback": "media_control(previous)", "error": err}
    try:
        sp.previous_track()
        ui_control._append_log("spotify_previous", "Spotify", "previous", 1, "allowed", "Previous track")
        return {"ok": True, "action": "previous"}
    except Exception as exc:
        return _api_error_or_fallback(exc, media_action="previous")


def spotify_queue(query: str) -> dict[str, Any]:
    gate = ui_control._gate_and_pace("spotify_queue", "Spotify", query, mutating=True)
    if gate:
        return gate
    sp, err = _get_client()
    if err or sp is None:
        return {"ok": False, "error": err}
    try:
        res = sp.search(q=query, type="track", limit=1)
        items = (res.get("tracks") or {}).get("items") or []
        if not items:
            return {"ok": False, "error": f"No Spotify track found for '{query}'."}
        track = items[0]
        sp.add_to_queue(track["uri"])
        title = f"{track['name']} by {track['artists'][0]['name']}"
        ui_control._append_log("spotify_queue", "Spotify", title, 1, "allowed", "Queued")
        return {"ok": True, "queued": title}
    except Exception as exc:
        return _api_error_or_fallback(exc)


def spotify_volume(level: int) -> dict[str, Any]:
    gate = ui_control._gate_and_pace("spotify_volume", "Spotify", str(level), mutating=True)
    if gate:
        return gate
    lvl = max(0, min(100, int(level)))
    sp, err = _get_client()
    if err or sp is None:
        return {"ok": False, "error": err}
    try:
        sp.volume(lvl)
        ui_control._append_log("spotify_volume", "Spotify", str(lvl), 1, "allowed", f"Volume {lvl}%")
        return {"ok": True, "volume": lvl}
    except Exception as exc:
        return _api_error_or_fallback(exc)


def spotify_now_playing() -> dict[str, Any]:
    sp, err = _get_client()
    if err or sp is None:
        return {"ok": False, "error": err}
    try:
        cur = sp.current_playback()
        if not cur or not cur.get("item"):
            return {"ok": True, "playing": False, "detail": "Nothing is currently playing on Spotify."}
        item = cur["item"]
        artists = ", ".join(a["name"] for a in (item.get("artists") or []))
        return {"ok": True, "playing": bool(cur.get("is_playing")), "track": item.get("name"), "artists": artists}
    except Exception as exc:
        return _api_error_or_fallback(exc)


def spotify_devices() -> dict[str, Any]:
    sp, err = _get_client()
    if err or sp is None:
        return {"ok": False, "error": err}
    try:
        devs = sp.devices().get("devices") or []
        return {"ok": True, "devices": [{"name": d.get("name"), "type": d.get("type"), "is_active": d.get("is_active")} for d in devs]}
    except Exception as exc:
        return _api_error_or_fallback(exc)
