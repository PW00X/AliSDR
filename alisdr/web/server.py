"""HTTP layer of the web UI: static files + a small JSON API over
controller.Controller, the live-audio stream, recording downloads (with
Range, so the browser's <audio> can seek) and the worker protocol (see
worker.py). Python's standard library only.

Auth: an optional shared password ("access token", Settings → Access). Off
by default - anyone who can reach the server can use it. When set, the
browser gets it once from the login form
and keeps it in an HttpOnly, SameSite=Strict cookie; workers send it as a
Bearer token.
"""
from __future__ import annotations

import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import struct
import threading
import time
import traceback
import zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

from .. import digital_voice, i18n, military_presets
from ..addons import install as installer
from ..addons.external import list_rtl433_protocols
from ..addons.sensors import metrics as sensor_metrics
from ..config import AppConfig
from ..controller import Controller, channel_from_dict
from ..military_presets import BandPreset
from ..models import BlacklistEntry

STATIC_DIR = Path(__file__).resolve().parent / "static"
try:
    _INSTALLED_REVISION = (STATIC_DIR.parents[2] / ".alisdr-revision").read_text(encoding="ascii").strip()
except (OSError, UnicodeError):
    _INSTALLED_REVISION = ""
_COOKIE = "sst"
_MAX_JSON = 32 * 1024 * 1024
_KEEPALIVE_S = 5.0
_WAV_BUFFER_S = 0.6
_WAV_REFILL_S = 0.2
_LOGIN_FAIL_DELAY_S = 1.0  # a threaded server: this slows a password guesser, not other users
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def may_change_command_line(token: str, client_ip: str) -> bool:
    """A program path plus arguments is a command line: only this computer, or somebody who has the access password."""
    return bool(token) or client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")
_KEEPALIVE = bytes(250)  # 10 ms of silence at 12.5 kHz/16-bit: keeps idle streams alive, detects dead ones


def _zip_folder_name(name: str, max_bytes: int = 180) -> str:
    """A single portable folder component, never an extraction path."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', name).strip().rstrip('. ')
    if not name:
        name = '_'
    if name.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL',
                                    *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        name = '_' + name
    while len(name.encode('utf-8')) > max_bytes:
        name = name[:-1]
    return name


class App:
    def __init__(self, config: AppConfig, controller: Controller, token: str) -> None:
        self.config = config
        self.controller = controller
        self.token = token


def _qs(query: dict, name: str, default: Any = None) -> Any:
    values = query.get(name)
    return values[0] if values else default


def list_dirs(path: str) -> dict:
    """Folder browser for the recordings-folder picker: the browser can't
    pick a folder on the scanning machine itself (server mode, phones). A
    not-yet-created path opens at its nearest existing parent."""
    current = Path(path).expanduser() if path.strip() else Path.home()
    while not current.is_dir() and current.parent != current:
        current = current.parent
    if not current.is_dir():
        current = Path.home()
    current = current.resolve()
    try:
        names = sorted((e.name for e in os.scandir(current) if e.is_dir() and not e.name.startswith((".", "$"))), key=str.lower)
        dirs = [{"name": n, "path": str(current / n)} for n in names]
    except OSError:
        dirs = []
    listdrives = getattr(os, "listdrives", None)  # Windows, Python 3.12+
    return {
        "path": str(current),
        "parent": str(current.parent) if current.parent != current else None,
        "dirs": dirs,
        "roots": listdrives() if listdrives else ["/"],
    }


def _float_or_none(value: Optional[str]) -> Optional[float]:
    return float(value) if value not in (None, "") else None


def make_handler(app: App):
    ctl = app.controller
    lib = ctl.library if ctl is not None else None
    cfg = app.config
    # Prepared ZIP downloads: token -> (files, made at). The ids go in a POST body (a selection can be tens of
    # thousands, far beyond a URL); the download itself is a plain GET the browser can save.
    zip_jobs: dict[str, tuple[list[tuple[Path, str]], float]] = {}
    zip_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "AliSDR/2"

        # -- plumbing -----------------------------------------------------
        def log_message(self, _format: str, *_args: object) -> None:
            return

        def _token_ok(self) -> bool:
            if not app.token:
                return True
            supplied = ""
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                supplied = auth[7:]
            else:
                cookie = SimpleCookie(self.headers.get("Cookie", ""))
                if _COOKIE in cookie:
                    supplied = unquote(cookie[_COOKIE].value)
            return hmac.compare_digest(supplied.encode(), app.token.encode())

        def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, value: Any, status: int = 200, extra: Optional[dict] = None) -> None:
            self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", extra)

        def _error(self, status: int, message: str) -> None:
            self._json({"error": message}, status)

        def _body(self) -> Any:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > _MAX_JSON:
                raise ValueError("Request too large")
            raw = self.rfile.read(length) if length else b""
            return json.loads(raw or b"{}")

        def _route(self, method: str) -> None:
            url = urlparse(self.path)
            path, query = url.path, parse_qs(url.query)
            try:
                if (self.server.server_address[0] in _LOOPBACK_HOSTS and not app.token
                        and self.headers.get("Host", "").rsplit(":", 1)[0] not in _LOOPBACK_HOSTS):
                    return self._error(403, "Forbidden")  # localhost-only UI: refuse DNS-rebinding hosts
                if method in ("POST", "PUT") and (
                    self.headers.get("X-AliSDR") != "1" and self.headers.get("X-FalconSDR") != "1"
                ):
                    # A custom header forces a CORS preflight this server never
                    # answers, so other websites can't trigger actions (CSRF).
                    return self._error(403, "Forbidden")
                if not path.startswith("/api/"):
                    return self._static(path)
                if path in ("/api/session", "/api/login", "/api/logout", "/api/i18n"):
                    return self._public(method, path, query)
                if not self._token_ok():
                    return self._error(401, "Unauthorized")
                handler = ROUTES.get((method, path))
                if handler is None:
                    return self._error(404, "Not found")
                handler(self, query)
            except FileNotFoundError:
                self._error(404, "Not found")
            except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                self._error(400, str(exc))
            except RuntimeError as exc:
                self._error(409, str(exc))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:  # noqa: BLE001 - a bug or a full disk: answer, don't just drop the connection
                traceback.print_exc()
                try:
                    self._error(500, "Internal error")
                except OSError:
                    pass

        def do_GET(self) -> None:  # noqa: N802
            self._route("GET")

        def do_HEAD(self) -> None:  # noqa: N802
            self._route("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._route("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._route("PUT")

        # -- static files ---------------------------------------------------
        def _static(self, path: str) -> None:
            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            target = (STATIC_DIR / rel).resolve()
            if STATIC_DIR not in target.parents or not target.is_file():
                target = STATIC_DIR / "index.html"  # client-side routes (#/...) all land on the app
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, target.read_bytes(), ctype)

        # -- public endpoints -------------------------------------------------
        def _public(self, method: str, path: str, query: dict) -> None:
            if path == "/api/session":
                return self._json({
                    "authenticated": self._token_ok(), "mode": "server",
                    "navigation": "listen",
                    "dab_backend": "in-process",
                    "revision": _INSTALLED_REVISION,
                })
            if path == "/api/i18n":
                lang = cfg.language
                if lang == i18n.AUTO:
                    wanted = str(_qs(query, "lang", "en"))[:2].lower()
                    lang = wanted if wanted in i18n.available_languages() else "en"
                return self._json({"lang": lang, "catalog": i18n.catalog_for(lang)})
            if path == "/api/logout" and method == "POST":
                return self._json({"ok": True}, extra={"Set-Cookie": f"{_COOKIE}=; Path=/; Max-Age=0"})
            if path == "/api/login" and method == "POST":
                token = str(self._body().get("token", ""))
                if app.token and not hmac.compare_digest(token.encode(), app.token.encode()):
                    time.sleep(_LOGIN_FAIL_DELAY_S)
                    return self._error(401, "Wrong password")
                return self._json({"ok": True}, extra={
                    "Set-Cookie": f"{_COOKIE}={quote(token, safe='')}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict",
                })
            self._error(404, "Not found")

        # -- live -----------------------------------------------------------
        def live(self, query: dict) -> None:
            self._json(ctl.live(int(_qs(query, "since_log", 0) or 0)))

        def audio(self, _query: dict) -> None:
            broadcast = _qs(_query, "broadcast", "") == "1" or _qs(_query, "dab", "") == "1"
            if broadcast:
                from ..broadcast_fm import AUDIO_RATE as BROADCAST_AUDIO_RATE
            rate = BROADCAST_AUDIO_RATE if broadcast else ctl.live()["audio_rate"]
            channels = 2 if broadcast else 1
            wav = _qs(_query, "format", "") == "wav"
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav" if wav else "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Sample-Rate", str(rate))
            self.send_header("X-Audio-Channels", str(channels))
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            q = ctl.subscribe_audio(broadcast=True) if broadcast else ctl.subscribe_audio()
            try:
                # A native media resource gives Android audio focus. Keep the raw PCM
                # endpoint for the desktop jitter buffer and existing clients.
                remaining = 0xFFFFFF00
                if wav:
                    self.wfile.write(struct.pack(
                        "<4sI4s4sIHHIIHH4sI", b"RIFF", remaining + 36, b"WAVE",
                        b"fmt ", 16, 1, channels, rate, rate * channels * 2,
                        channels * 2, 16, b"data", remaining,
                    ))
                    # Give native playback a reserve for decoder/network bursts.
                    # Keep an audio timeline: an empty input queue does not mean
                    # the audio previously sent has finished playing.
                    bytes_per_second = rate * channels * 2
                    silence = bytes(round(rate * _WAV_BUFFER_S) * channels * 2)
                    self.wfile.write(silence)
                    remaining -= len(silence)
                    queued_until = time.monotonic() + len(silence) / bytes_per_second
                    self.wfile.flush()
                while True:
                    try:
                        chunks = [q.get(timeout=0.05 if wav else _KEEPALIVE_S)]
                    except queue.Empty:
                        if wav:
                            ahead = queued_until - time.monotonic()
                            if ahead > _WAV_REFILL_S:
                                continue
                            # Refill only when the *playback timeline* runs low.
                            # DAB audio can arrive in >100 ms bursts. Padding on
                            # every queue timeout inserts gaps into valid audio.
                            frames = round(rate * (_WAV_BUFFER_S - max(0.0, ahead)))
                            chunks = [bytes(frames * channels * 2)]
                        else:
                            chunks = [bytes(1920) if broadcast else _KEEPALIVE]
                    while True:
                        try:
                            chunks.append(q.get_nowait())
                        except queue.Empty:
                            break
                    data = b"".join(chunks)
                    if wav:
                        data = data[:remaining]
                        remaining -= len(data)
                        queued_until = max(queued_until, time.monotonic()) + len(data) / bytes_per_second
                    self.wfile.write(data)
                    self.wfile.flush()
                    if wav and not remaining:
                        break  # the player reconnects when the finite WAV ends
            except OSError:
                pass
            finally:
                if broadcast:
                    ctl.unsubscribe_audio(q, broadcast=True)
                else:
                    ctl.unsubscribe_audio(q)

        def scanner(self, query: dict) -> None:
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            body = self._body()
            if action == "start":
                ctl.start()
            elif action == "stop":
                ctl.stop()
            else:
                ctl.command(action, body)
            self._json(ctl.live())

        def manual(self, _query: dict) -> None:
            path = urlparse(self.path).path
            if path == "/api/manual/tune":
                ctl.tune_manual(self._body())
            elif path == "/api/manual/fm-scan":
                ctl.tune_manual(self._body(), scan_fm=True)
            elif path == "/api/manual/dab-station":
                body = self._body()
                ctl.select_dab_station(body.get("sid"), body.get("channel"), body.get("tune_id"), body.get("favourites"))
            elif path == "/api/manual/record":
                ctl.record_manual(self._body().get("enabled"))
            elif path == "/api/manual/music-favourites":
                body = self._body()
                ctl.set_manual_music_favourites(body.get("tune_id"), body.get("favourites", []))
            elif path == "/api/manual/stop":
                self._body()
                ctl.stop_manual()
            self._json(ctl.manual_status())

        def manual_image(self, query: dict) -> None:
            image = ctl.manual_image(_qs(query, "v", ""))
            if image is None:
                self._error(404, i18n.tr("Station artwork is unavailable."))
                return
            media_type, data = image
            self._send(200, data, media_type, {"X-Content-Type-Options": "nosniff"})

        def settings(self, _query: dict) -> None:
            data = ctl.settings()
            data["mode"] = "server"
            data["config"].pop("access_token", None)
            data["config"].pop("remote_receiver", None)
            data["config"].pop("notify", None)       # secrets: /api/notify serves it masked
            data["password_set"] = bool(app.token)
            self._json(data)

        def config(self, _query: dict) -> None:
            ctl.patch_config(self._body())
            self._json({"ok": True})

        def channels(self, _query: dict) -> None:
            ctl.set_channels([channel_from_dict(d) for d in self._body()])
            self._json({"ok": True})

        def blacklist(self, _query: dict) -> None:
            ctl.set_blacklist([
                BlacklistEntry(freq_hz=int(d["freq_hz"]), margin_hz=int(d.get("margin_hz", 5000)),
                               label=str(d.get("label", "")), date_added=str(d.get("date_added", "")))
                for d in self._body()
            ])
            self._json({"ok": True})

        def preset_save(self, _query: dict) -> None:
            d = self._body()
            preset = military_presets.upsert_preset(BandPreset.from_dict({**d, "id": d.get("id") or ""}))
            self._json(preset.to_dict())

        def preset_delete(self, _query: dict) -> None:
            military_presets.delete_preset(str(self._body()["id"]))
            self._json({"ok": True})

        def preset_import(self, _query: dict) -> None:
            self._json({"count": military_presets.import_presets(self._body())})

        def disclaimer(self, _query: dict) -> None:
            body = self._body()
            ctl.mark_disclaimer_seen(str(body["kind"]), str(body["lang"]))
            self._json({"ok": True})

        def access(self, _query: dict) -> None:
            """Sets or clears (empty) the optional password; this browser stays logged in."""
            token = str(self._body().get("token", "")).strip()
            cfg.access_token = token
            cfg.save()
            app.token = token
            cookie = (f"{_COOKIE}={quote(token, safe='')}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict"
                      if token else f"{_COOKIE}=; Path=/; Max-Age=0")
            self._json({"ok": True}, extra={"Set-Cookie": cookie})

        def digital(self, _query: dict) -> None:
            """Optional digital voice add-on (digital_voice.py) - installed on
            this machine, the one that scans."""
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            if action == "install":
                digital_voice.start_install()
            elif action == "uninstall":
                if ctl.live()["running"]:
                    raise ValueError(i18n.tr("Stop the scanner first"))
                digital_voice.uninstall()
            self._json(digital_voice.install_state())

        def addons(self, query: dict) -> None:
            """Add-ons (alisdr/addons): the catalog and its settings, running an external program that takes
            the receiver, and the decoded messages."""
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            if action == "protocols":
                program = ctl.addons.program("rtl_433")
                self._json({"protocols": list_rtl433_protocols(program) if program else []})
                return
            if action == "metrics":
                self._json({"metrics": sensor_metrics()})
                return
            if action == "stats":
                self._json(ctl.addons.stats.snapshot(int((query.get("days") or ["7"])[0])))
                return
            if action == "events":
                limit = max(1, min(3600, int(_qs(query, "limit", 500))))
                self._json(ctl.addons.hub.snapshot(int(_qs(query, "since", 0)), _qs(query, "addon", ""),
                                                   limit, _qs(query, "generation", "")))
                return
            if self.command == "POST":
                body = self._body()
                if action == "delete-events":
                    self._json({"generation": ctl.addons.hub.delete_page(body.get("keys"))})
                    return
                if action == "clear-events":
                    self._json({"generation": ctl.addons.hub.clear(body.get("addon"))})
                    return
                if action == "configure":
                    if ("path" in body or "extra_args" in body or "codec_path" in body) and not may_change_command_line(app.token, self.client_address[0]):
                        # A program path plus arguments is a command line: with no password on the network anyone could run anything.
                        return self._error(403, i18n.tr("Changing a program's path or options needs an access password (Settings) or this computer."))
                    ctl.addons.configure(str(body.get("id", "")), body)
                elif action == "run":
                    ctl.run_addon(str(body.get("id", "")), int(body["dongle"]) if body.get("dongle") is not None else None)
                elif action == "stop":
                    ctl.stop_addon(str(body.get("id", "")))
                elif action == "install":
                    installer.start(str(body.get("id", "")))
                elif action == "uninstall":
                    if ctl.addons.running_external == str(body.get("id", "")):
                        raise ValueError(i18n.tr("Another add-on is running - stop it first."))
                    installer.uninstall(str(body.get("id", "")))
            self._json({"addons": ctl.addons.status(), "running": ctl.addons.running_external})

        def notify(self, query: dict) -> None:
            """Notification rules and channels (notifier.py): their own endpoints, because channels hold secrets."""
            action = self.path.split("?")[0].rsplit("/", 1)[-1]
            if action == "recent":
                self._json({"items": ctl.notifier.since(int((query.get("since") or ["0"])[0]))})
                return
            if self.command == "POST":
                body = self._body()
                if action == "save":
                    self._json(ctl.notify_save(body))
                    return
                if action == "test":
                    self._json({"error": ctl.notify_test(str(body.get("id", "")), body.get("channel"))})
                    return
            self._json(ctl.notify_state())

        def reset(self, _query: dict) -> None:
            ctl.reset_to_defaults()
            self._json({"ok": True})

        # -- library --------------------------------------------------------
        def _filters(self, query: dict) -> dict:
            return {
                "sel": [s for s in query.get("sel", []) if s],
                "q": str(_qs(query, "q", "")),
                "since": _float_or_none(_qs(query, "since")),
                "until": _float_or_none(_qs(query, "until")),
                "min_quality": float(_qs(query, "minq", 0) or 0),
            }

        def library(self, query: dict) -> None:
            self._json({
                **lib.query(**self._filters(query), sort=str(_qs(query, "sort", "new")), group=str(_qs(query, "group", "")),
                            offset=int(_qs(query, "offset", 0)), limit=min(int(_qs(query, "limit", 100)), 500)),
                "pending": lib.pending_count(),
            })

        def library_ids(self, query: dict) -> None:
            self._json(lib.ids(**self._filters(query)))

        def facets(self, _query: dict) -> None:
            self._json(lib.facets())

        def music_stats(self, query: dict) -> None:
            if self.command == "POST":
                ctl.clear_music_stats()
                self._json({"ok": True})
                return
            if "station" in query:
                self._json({"latest": ctl.music.latest_tracks(query["station"])})
            elif "track" in query:
                self._json({"history": ctl.music.history(_qs(query, "track", ""))})
            else:
                self._json({"tracks": ctl.music.snapshot()})

        def stats(self, query: dict) -> None:
            self._json(lib.stats(sel=query.get("sel", []), utc=_qs(query, "utc") == "1"))

        def dirs(self, query: dict) -> None:
            self._json(list_dirs(str(_qs(query, "path", ""))))

        def storage(self, _query: dict) -> None:
            victims = lib.retention_victims()
            sizes = sum(lib.get(rel).size for rel in victims if lib.get(rel))
            self._json({**lib.storage(), "retention_pending": len(victims), "retention_bytes": sizes})

        def lib_rename_recordings(self, _query: dict) -> None:
            if self.command == 'POST':
                self._body()
                self._json(lib.rename_existing_recordings())
            else:
                self._json(lib.recording_rename_status())

        def lib_delete(self, _query: dict) -> None:
            self._json({"deleted": lib.delete(self._body()["ids"])})

        def lib_retention_now(self, _query: dict) -> None:
            self._json({"deleted": lib.apply_retention()})

        def lib_favorite(self, _query: dict) -> None:
            body = self._body()
            lib.set_favorite(body["ids"], bool(body.get("favorite", True)))
            self._json({"ok": True})

        def lib_zip_prepare(self, _query: dict) -> None:
            ids = self._body().get("ids")
            if not isinstance(ids, list) or not ids:
                raise ValueError("ids must be a non-empty list")
            selected: list[tuple[Path, tuple[str, int, str]]] = []
            channel_names = ctl.freq_names()
            for rec_id in ids:
                try:
                    path = lib.path_of(str(rec_id))
                    rec = lib.get(str(rec_id))
                    if rec is not None:
                        name = channel_names.get(rec.freq_khz) or rec.station_name or ''
                        selected.append((path, (rec.dt_local.strftime('%Y%m%d'), rec.freq_khz, name)))
                except FileNotFoundError:
                    pass                      # deleted meanwhile
            if not selected:
                raise FileNotFoundError("none of the recordings exist")
            groups = {group for _path, group in selected}
            folders: dict[tuple[str, int, str], str] = {}
            if len(selected) > 1:
                labels = {group: _zip_folder_name(group[2] or (f'{group[1] / 1000:.3f} MHz'
                          if group[1] else i18n.tr('Manual recording'))) for group in groups}
                label_counts: dict[tuple[str, str], int] = {}
                for group, label in labels.items():
                    key = (group[0], label.casefold())
                    label_counts[key] = label_counts.get(key, 0) + 1
                used: set[tuple[str, str]] = set()
                for group in sorted(groups):
                    label = labels[group]
                    if label_counts[(group[0], label.casefold())] > 1:
                        label += f' ({group[1] / 1000:.3f} MHz)'
                    folder, number = label, 1
                    while (group[0], folder.casefold()) in used:
                        number += 1
                        folder = f'{label}-{number}'
                    used.add((group[0], folder.casefold()))
                    folders[group] = f'{group[0]}/{folder}'
            files = [(path, folders.get(group, '')) for path, group in selected]
            token = secrets.token_urlsafe(16)
            with zip_lock:
                now = time.monotonic()
                for old in [t for t, (_f, made) in zip_jobs.items() if now - made > 120]:
                    del zip_jobs[old]
                zip_jobs[token] = (files, now)
            self._json({"token": token, "count": len(files), "bytes": sum(f.stat().st_size for f, _folder in files if f.exists())})

        def lib_zip(self, query: dict) -> None:
            token = str(_qs(query, "token", ""))
            with zip_lock:
                job = zip_jobs.get(token) if self.command == "HEAD" else zip_jobs.pop(token, None)
            if job is None:
                raise FileNotFoundError("download expired")
            files = job[0]
            # No length is known up front (and none is needed: HTTP/1.0 ends the body by closing the connection).
            # Stored, not deflated: mp3 gains nothing and a WAV costs CPU the scanner may need.
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="alisdr-recordings-{time.strftime("%Y%m%d-%H%M%S")}.zip"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            seen: set[str] = set()
            with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED) as zf:
                for path, folder in files:
                    stem = _zip_folder_name(path.stem, max_bytes=240)
                    name, n = stem + path.suffix, 1
                    archive_name = f'{folder}/{name}' if folder else name
                    while archive_name.casefold() in seen:
                        n += 1
                        name = f"{stem}-{n}{path.suffix}"
                        archive_name = f'{folder}/{name}' if folder else name
                    seen.add(archive_name.casefold())
                    try:
                        src = path.open("rb")
                    except OSError:
                        continue              # deleted since it was prepared
                    with src:
                        st = os.fstat(src.fileno())
                        stamp = time.localtime(st.st_mtime)[:6]
                        if stamp[0] < 1980 or stamp[0] > 2107:
                            stamp = (1980, 1, 1, 0, 0, 0)
                        info = zipfile.ZipInfo(archive_name, stamp)
                        info.file_size = st.st_size
                        info.external_attr = (st.st_mode & 0xFFFF) << 16
                        info.compress_type = zipfile.ZIP_STORED
                        with zf.open(info, "w", force_zip64=True) as out:
                            while chunk := src.read(1 << 20):
                                out.write(chunk)

        def lib_favorite_state(self, _query: dict) -> None:
            favorites, listed = lib.favorite_count(self._body()["ids"])
            self._json({"favorites": favorites, "count": listed})

        def lib_transcript(self, _query: dict) -> None:
            body = self._body()
            lib.set_transcript_text(str(body["id"]), str(body.get("text", "")))
            self._json({"ok": True})

        def lib_transcribe(self, _query: dict) -> None:
            body = self._body()
            result = lib.request_transcription(body["ids"], body.get("language") or None)
            self._json({"ok": True, **result})

        def recording(self, query: dict) -> None:
            target = lib.path_of(str(_qs(query, "id", "")))
            size = target.stat().st_size
            start, end = 0, size - 1
            rng = self.headers.get("Range", "")
            status = 200
            if rng.startswith("bytes="):
                first, _, last = rng[6:].split(",")[0].partition("-")
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                else:
                    start = max(0, size - int(last))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            self.send_response(status)
            self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if _qs(query, "download"):
                self.send_header("Content-Disposition", f'attachment; filename="{target.name}"')
            self.end_headers()
            if self.command == "HEAD":
                return
            with target.open("rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def peaks(self, query: dict) -> None:
            self._json(lib.peaks(str(_qs(query, "id", ""))))

        # -- computers (workers) ------------------------------------------------
        def workers(self, _query: dict) -> None:
            self._json({"workers": ctl.workers_view(), "pending": lib.pending_count()})

        def workers_update(self, _query: dict) -> None:
            body = self._body()
            ctl.update_worker(str(body["name"]), body.get("settings", {}))
            self._json({"ok": True})

        def workers_command(self, _query: dict) -> None:
            body = self._body()
            ctl.send_worker_command(str(body["name"]), str(body["command"]))
            self._json({"ok": True})

        def workers_forget(self, _query: dict) -> None:
            ctl.forget_worker(str(self._body()["name"]))
            self._json({"ok": True})

        # -- worker protocol (see worker.py) -------------------------------------
        def w_heartbeat(self, _query: dict) -> None:
            body = self._body()
            self._json(ctl.heartbeat(str(body["name"]), body.get("info", {})))

        def w_claim(self, _query: dict) -> None:
            self._json({"job": ctl.claim_transcription(str(self._body()["name"]))})

        def w_result(self, _query: dict) -> None:
            body = self._body()
            self._json({"ok": lib.submit_result(str(body["id"]), str(body["key"]), body["result"])})

        def w_release(self, _query: dict) -> None:
            lib.release_job(str(self._body()["id"]))
            self._json({"ok": True})

        def w_files(self, _query: dict) -> None:
            self._json(lib.files())

        def w_mirrored(self, _query: dict) -> None:
            lib.mark_mirrored(self._body()["ids"])
            self._json({"ok": True})

        def w_import(self, _query: dict) -> None:
            self._json({"imported": lib.import_metadata(self._body()["items"])})

        def w_upload(self, query: dict) -> None:
            rel = str(_qs(query, "id", ""))
            target = lib.upload_target(rel)
            length = int(self.headers.get("Content-Length") or -1)
            if length < 0:
                raise ValueError("Content-Length required")
            if target.exists() and target.stat().st_size == length:
                self.rfile.read(length)
                return self._json({"ok": True, "skipped": True})
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + ".part")
            with partial.open("wb") as f:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        raise ValueError("Upload interrupted")
                    f.write(chunk)
                    remaining -= len(chunk)
            mtime = float(self.headers.get("X-Mtime") or 0)
            if mtime:
                os.utime(partial, (mtime, mtime))
            partial.replace(target)
            lib.add_file(target)
            self._json({"ok": True})

    ROUTES: dict[tuple[str, str], Callable] = {
        ("GET", "/api/live"): Handler.live,
        ("GET", "/api/audio"): Handler.audio,
        ("GET", "/api/manual"): Handler.manual,
        ("POST", "/api/manual/tune"): Handler.manual,
        ("POST", "/api/manual/music-favourites"): Handler.manual,
        ("POST", "/api/manual/record"): Handler.manual,
        ("POST", "/api/manual/stop"): Handler.manual,
        ("POST", "/api/manual/fm-scan"): Handler.manual,
        ("POST", "/api/manual/dab-station"): Handler.manual,
        ("GET", "/api/manual/image"): Handler.manual_image,
        ("POST", "/api/scanner/start"): Handler.scanner,
        ("POST", "/api/scanner/stop"): Handler.scanner,
        ("POST", "/api/scanner/skip"): Handler.scanner,
        ("POST", "/api/scanner/blacklist"): Handler.scanner,
        ("POST", "/api/scanner/hold"): Handler.scanner,
        ("POST", "/api/scanner/manual_record"): Handler.scanner,
        ("POST", "/api/scanner/raw_iq"): Handler.scanner,
        ("POST", "/api/scanner/solo"): Handler.scanner,
        ("GET", "/api/settings"): Handler.settings,
        ("POST", "/api/config"): Handler.config,
        ("PUT", "/api/channels"): Handler.channels,
        ("PUT", "/api/blacklist"): Handler.blacklist,
        ("POST", "/api/presets/save"): Handler.preset_save,
        ("POST", "/api/presets/delete"): Handler.preset_delete,
        ("POST", "/api/presets/import"): Handler.preset_import,
        ("POST", "/api/disclaimer"): Handler.disclaimer,
        ("POST", "/api/reset"): Handler.reset,
        ("POST", "/api/access"): Handler.access,
        ("GET", "/api/notify"): Handler.notify,
        ("GET", "/api/notify/recent"): Handler.notify,
        ("POST", "/api/notify/save"): Handler.notify,
        ("POST", "/api/notify/test"): Handler.notify,
        ("GET", "/api/addons"): Handler.addons,
        ("GET", "/api/addons/events"): Handler.addons,
        ("GET", "/api/addons/stats"): Handler.addons,
        ("GET", "/api/addons/protocols"): Handler.addons,
        ("GET", "/api/addons/metrics"): Handler.addons,
        ("POST", "/api/addons/configure"): Handler.addons,
        ("POST", "/api/addons/run"): Handler.addons,
        ("POST", "/api/addons/delete-events"): Handler.addons,
        ("POST", "/api/addons/clear-events"): Handler.addons,
        ("POST", "/api/addons/stop"): Handler.addons,
        ("POST", "/api/addons/install"): Handler.addons,
        ("POST", "/api/addons/uninstall"): Handler.addons,
        ("GET", "/api/digital"): Handler.digital,
        ("POST", "/api/digital/install"): Handler.digital,
        ("POST", "/api/digital/uninstall"): Handler.digital,
        ("GET", "/api/library"): Handler.library,
        ("GET", "/api/library/ids"): Handler.library_ids,
        ("GET", "/api/library/facets"): Handler.facets,
        ("POST", "/api/music/stats/clear"): Handler.music_stats,
        ("GET", "/api/music/stats"): Handler.music_stats,
        ("GET", "/api/library/stats"): Handler.stats,
        ("GET", "/api/library/storage"): Handler.storage,
        ("GET", "/api/library/rename"): Handler.lib_rename_recordings,
        ("POST", "/api/library/rename"): Handler.lib_rename_recordings,
        ("GET", "/api/dirs"): Handler.dirs,
        ("POST", "/api/library/delete"): Handler.lib_delete,
        ("POST", "/api/library/retention"): Handler.lib_retention_now,
        ("POST", "/api/library/favorite"): Handler.lib_favorite,
        ("POST", "/api/library/favorite_state"): Handler.lib_favorite_state,
        ("POST", "/api/library/zip"): Handler.lib_zip_prepare,
        ("GET", "/api/library/zip"): Handler.lib_zip,
        ("POST", "/api/library/transcript"): Handler.lib_transcript,
        ("POST", "/api/library/transcribe"): Handler.lib_transcribe,
        ("GET", "/api/recording"): Handler.recording,
        ("GET", "/api/recording/peaks"): Handler.peaks,
        ("GET", "/api/workers"): Handler.workers,
        ("POST", "/api/workers/update"): Handler.workers_update,
        ("POST", "/api/workers/command"): Handler.workers_command,
        ("POST", "/api/workers/forget"): Handler.workers_forget,
        ("POST", "/api/worker/heartbeat"): Handler.w_heartbeat,
        ("POST", "/api/worker/claim"): Handler.w_claim,
        ("POST", "/api/worker/result"): Handler.w_result,
        ("POST", "/api/worker/release"): Handler.w_release,
        ("GET", "/api/worker/files"): Handler.w_files,
        ("POST", "/api/worker/mirrored"): Handler.w_mirrored,
        ("POST", "/api/worker/import"): Handler.w_import,
        ("PUT", "/api/worker/upload"): Handler.w_upload,
    }
    return Handler


class _Server(ThreadingHTTPServer):
    # socketserver's default listen backlog is 5, but one page load opens ~20
    # connections at once (HTTP/1.0: every JS module is its own request).
    # Reported on macOS: a blank page on every other load - one module never loaded.
    request_queue_size = 128


def serve(app: App, host: str, port: int) -> ThreadingHTTPServer:
    httpd = _Server((host, port), make_handler(app))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True, name="http").start()
    return httpd
