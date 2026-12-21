"""S2.2 site setup (standalone edition): find cameras, read their streams, add them to Frigate.

Discovery is ONVIF (WS-Discovery and the device/media services) with a port 554 scan and
known address patterns as fallbacks. Camera passwords stay on the server: checked streams
are kept in memory under a candidate id and never returned to the browser.
"""
import base64
import concurrent.futures
import hashlib
import ipaddress
import logging
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit, urlunsplit

import requests
import yaml

from . import setup_wizard

log = logging.getLogger("faceid.site_setup")

ONVIF_TIMEOUT = 4.0
CANDIDATE_TTL = 3600
NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
LOCAL_RESTREAM = "rtsp://127.0.0.1:8554/"
DETECT_MAX_WIDTH = 1280
# Known RTSP paths for cameras that do not answer ONVIF: (brand, main, sub); {ch} is the channel.
BRAND_PATHS = (
    ("hikvision", "/Streaming/Channels/{ch}01", "/Streaming/Channels/{ch}02"),
    ("dahua", "/cam/realmonitor?channel={ch}&subtype=0", "/cam/realmonitor?channel={ch}&subtype=1"),
    ("reolink", "/h264Preview_{ch:02d}_main", "/h264Preview_{ch:02d}_sub"),
    ("uniview", "/media/video1", "/media/video2"),
    ("tplink", "/stream1", "/stream2"),
)

_candidates = {}
_candidates_lock = threading.Lock()


# ---------- small helpers ----------

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _find(node, *names):
    """First descendant whose local tag names follow the given path."""
    current = [node]
    for name in names:
        current = [child for parent in current for child in parent.iter() if _local(child.tag) == name]
        if not current:
            return None
    return current[0]


def _text(node, *names):
    found = _find(node, *names)
    return (found.text or "").strip() if found is not None else ""


def private_ip(value) -> bool:
    try:
        address = ipaddress.ip_address(str(value))
    except ValueError:
        return False
    return address.version == 4 and address.is_private and not address.is_loopback


def safe_name(value, used=()) -> str:
    """A Frigate camera name from what the user typed: letters, digits, _ and -."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip()).strip("_-")[:32] or "camera"
    if name[0].isdigit():
        name = "cam_" + name
    base, index = name, 2
    while name.lower() in {item.lower() for item in used}:
        name, index = f"{base}_{index}", index + 1
    return name


def with_credentials(url, host, username, password):
    """RTSP address with the device IP and the camera login (percent-encoded)."""
    parts = urlsplit(url)
    port = f":{parts.port}" if parts.port else ""
    auth = f"{quote(username, safe='')}:{quote(password, safe='')}@" if username else ""
    return urlunsplit(("rtsp", f"{auth}{host}{port}", parts.path, parts.query, ""))


def redact(url):
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    user = f"{parts.username}:***@" if parts.username else ""
    return urlunsplit((parts.scheme, f"{user}{host}{port}", parts.path, parts.query, ""))


# ---------- discovery ----------

PROBE = ('<?xml version="1.0" encoding="UTF-8"?>'
         '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
         'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
         'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
         'xmlns:dn="http://www.onvif.org/ver10/network/wsdl"><e:Header>'
         '<w:MessageID>uuid:{id}</w:MessageID>'
         '<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
         '<w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>'
         '</e:Header><e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe>'
         '</e:Body></e:Envelope>')


def parse_probe_match(data: bytes) -> list:
    """ONVIF devices in one WS-Discovery answer: service address, name and hardware."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    found = []
    for match in (node for node in root.iter() if _local(node.tag) == "ProbeMatch"):
        addresses = [item for item in _text(match, "XAddrs").split() if item.startswith("http")]
        scopes = _text(match, "Scopes").split()
        scope = lambda key: next((quote_free(item.split("/" + key + "/", 1)[1]) for item in scopes
                                  if "/" + key + "/" in item), "")
        for address in addresses[:1]:
            host = urlsplit(address).hostname
            if private_ip(host):
                found.append({"ip": host, "onvif_url": address, "name": scope("name"),
                              "hardware": scope("hardware")})
    return found


def quote_free(value):
    from urllib.parse import unquote
    return unquote(value)[:64]


def onvif_discover(timeout=3.0) -> list:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.settimeout(0.3)
    devices = {}
    try:
        sock.sendto(PROBE.format(id=uuid.uuid4()).encode(), ("239.255.255.250", 3702))
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            try:
                data, _ = sock.recvfrom(65535)
            except socket.timeout:
                continue
            for device in parse_probe_match(data):
                devices.setdefault(device["ip"], device)
    except OSError as exc:
        log.warning("site setup: ONVIF discovery failed: %s", exc.__class__.__name__)
    finally:
        sock.close()
    return list(devices.values())


def server_ip():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def _open(ip, port, timeout):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def rtsp_scan(own=None, timeout=0.4) -> list:
    """Addresses on this server's /24 that accept RTSP (port 554)."""
    own = own or server_ip()
    if not private_ip(own):
        return []
    network = ipaddress.ip_network(f"{own}/24", strict=False)
    hosts = [str(item) for item in network.hosts() if str(item) != own]
    with concurrent.futures.ThreadPoolExecutor(64) as pool:
        return [ip for ip, ok in zip(hosts, pool.map(lambda ip: _open(ip, 554, timeout), hosts)) if ok]


def scan() -> dict:
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        onvif, rtsp = pool.submit(onvif_discover), pool.submit(rtsp_scan)
        onvif, rtsp = onvif.result(), set(rtsp.result())
    devices = {item["ip"]: {**item, "onvif": True, "rtsp": item["ip"] in rtsp} for item in onvif}
    for ip in rtsp - set(devices):
        devices[ip] = {"ip": ip, "onvif_url": "", "name": "", "hardware": "", "onvif": False, "rtsp": True}
    order = lambda item: tuple(int(part) for part in item["ip"].split("."))
    return {"server_ip": server_ip(), "devices": sorted(devices.values(), key=order)}


# ---------- ONVIF device and media services ----------

SOAP = ('<?xml version="1.0" encoding="UTF-8"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
        'xmlns:tt="http://www.onvif.org/ver10/schema"><s:Header>{header}</s:Header><s:Body>{body}</s:Body></s:Envelope>')
SECURITY = ('<Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
            '<UsernameToken><Username>{user}</Username>'
            '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest}</Password>'
            '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{nonce}</Nonce>'
            '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">{created}</Created>'
            '</UsernameToken></Security>')


def _xml_escape(value):
    return (str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def security_header(username, password, now=None, nonce=None):
    """WS-Security UsernameToken with PasswordDigest = base64(sha1(nonce + created + password))."""
    nonce = nonce or secrets.token_bytes(16)
    created = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    return SECURITY.format(user=_xml_escape(username), digest=digest,
                           nonce=base64.b64encode(nonce).decode(), created=created)


class OnvifError(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Onvif:
    def __init__(self, url, username, password, *, post=requests.post):
        self.url, self.username, self.password, self.post = url, username, password, post
        self.offset = timedelta(0)

    def call(self, body, url=None, auth=True):
        header = security_header(self.username, self.password, datetime.now(timezone.utc) + self.offset) if auth else ""
        data = SOAP.format(header=header, body=body).encode()
        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        try:
            response = self.post(url or self.url, data=data, headers=headers, timeout=ONVIF_TIMEOUT)
            if response.status_code == 401 and auth:
                # Some cameras want HTTP digest instead of (or as well as) WS-Security.
                response = self.post(url or self.url, data=data, headers=headers, timeout=ONVIF_TIMEOUT,
                                     auth=requests.auth.HTTPDigestAuth(self.username, self.password))
        except requests.Timeout:
            raise OnvifError("timeout") from None
        except requests.RequestException:
            raise OnvifError("unreachable") from None
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError:
            raise OnvifError("not_onvif") from None
        fault = _find(root, "Fault")
        if fault is not None or response.status_code >= 400:
            text = " ".join(item.text or "" for item in (fault.iter() if fault is not None else []))
            raise OnvifError("login_failed" if response.status_code == 401
                             or re.search(r"NotAuthorized|authority|Sender", text) else "onvif_error")
        return root

    def sync_clock(self):
        """Use the camera's clock for the login digest (cameras reject a skewed timestamp)."""
        try:
            root = self.call("<tds:GetSystemDateAndTime/>", auth=False)
        except OnvifError:
            return
        utc = _find(root, "UTCDateTime")
        if utc is None:
            return
        try:
            value = datetime(int(_text(utc, "Year")), int(_text(utc, "Month")), int(_text(utc, "Day")),
                             int(_text(utc, "Hour")), int(_text(utc, "Minute")), int(_text(utc, "Second")),
                             tzinfo=timezone.utc)
            self.offset = value - datetime.now(timezone.utc)
        except ValueError:
            pass

    def device(self):
        root = self.call("<tds:GetDeviceInformation/>")
        return {"manufacturer": _text(root, "Manufacturer")[:64], "model": _text(root, "Model")[:64]}

    def media_url(self):
        root = self.call("<tds:GetCapabilities><tds:Category>Media</tds:Category></tds:GetCapabilities>")
        return _text(root, "Media", "XAddr") or self.url

    def profiles(self, media):
        root = self.call("<trt:GetProfiles/>", url=media)
        found = []
        for node in (item for item in root.iter() if _local(item.tag) == "Profiles"):
            encoder = _find(node, "VideoEncoderConfiguration")
            if encoder is None:
                continue
            try:
                width, height = int(_text(encoder, "Width")), int(_text(encoder, "Height"))
            except ValueError:
                continue
            found.append({"token": node.get("token", ""), "name": _text(node, "Name")[:64],
                          "source": _text(node, "VideoSourceConfiguration", "SourceToken") or "video",
                          "width": width, "height": height})
        return found

    def stream_uri(self, media, token):
        body = ("<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream><tt:Transport>"
                "<tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>"
                f"<trt:ProfileToken>{_xml_escape(token)}</trt:ProfileToken></trt:GetStreamUri>")
        return _text(self.call(body, url=media), "MediaUri", "Uri")


def channels_from_profiles(profiles) -> list:
    """One channel per video source; its largest profile is the main stream, its smallest the sub."""
    groups = {}
    for profile in profiles:
        groups.setdefault(profile["source"], []).append(profile)
    channels = []
    for index, (source, items) in enumerate(groups.items(), start=1):
        items = sorted(items, key=lambda item: item["width"] * item["height"], reverse=True)
        main, sub = items[0], (items[-1] if len(items) > 1 else None)
        channels.append({"channel": index, "source": source, "main": main, "sub": sub})
    return channels


# ---------- checking a device ----------

def _probe(url, timeout=8):
    return setup_wizard.probe_stream(url, timeout=timeout)


def thumbnail(url, *, timeout=12, run=subprocess.run):
    """One JPEG frame, 480 px wide, as a data URL; None when the camera gives none in time."""
    try:
        result = run(["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp", "-i", url,
                      "-frames:v", "1", "-vf", "scale=480:-2", "-f", "image2", "-c:v", "mjpeg", "pipe:1"],
                     stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout.startswith(b"\xff\xd8"):
        return None
    return "data:image/jpeg;base64," + base64.b64encode(result.stdout).decode()


def _stream(url, probe):
    facts = probe(url)
    if not facts.get("ok"):
        return None, facts.get("reason", "unreachable")
    return {"url": url, "codec": facts["codec"], "width": facts["width"], "height": facts["height"],
            "fps": facts["fps"]}, None


def onvif_address(ip, onvif_url=""):
    """The device service address, only on the checked camera itself (a discovery answer or a
    request cannot send the login to another host)."""
    parts = urlsplit(onvif_url or "")
    if parts.scheme in ("http", "https") and parts.hostname == ip:
        return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path or "/onvif/device_service", "", ""))
    return f"http://{ip}/onvif/device_service"


def _onvif_channels(ip, onvif_url, username, password, probe, onvif_cls):
    client = onvif_cls(onvif_address(ip, onvif_url), username, password)
    client.sync_clock()
    info = client.device()
    # The media service runs on the same device; keep its path and port, never another host.
    reported = urlsplit(client.media_url())
    port = f":{reported.port}" if reported.port else ""
    media = urlunsplit((reported.scheme if reported.scheme in ("http", "https") else "http",
                        f"{ip}{port}", reported.path or "/onvif/Media", "", ""))
    channels = []
    for channel in channels_from_profiles(client.profiles(media))[:64]:
        streams, reason = {}, None
        for role in ("main", "sub"):
            profile = channel[role]
            if profile is None:
                continue
            uri = client.stream_uri(media, profile["token"])
            if not uri.startswith("rtsp://"):
                continue
            stream, reason = _stream(with_credentials(uri, ip, username, password), probe)
            if stream:
                streams[role] = stream
        channels.append({"channel": channel["channel"], "label": channel["main"]["name"],
                         "streams": streams, "reason": None if streams.get("main") else reason or "no_stream"})
    return info, channels


def _brand_channels(ip, username, password, channel, probe):
    for brand, main_path, sub_path in BRAND_PATHS:
        main = with_credentials("rtsp://x:554" + main_path.format(ch=channel), ip, username, password)
        stream, reason = _stream(main, probe)
        if reason == "unreachable" and not _open(ip, 554, 1.0):
            return None, [{"channel": channel, "label": "", "streams": {}, "reason": "no_rtsp"}]
        if stream:
            streams = {"main": stream}
            sub, _ = _stream(with_credentials("rtsp://x:554" + sub_path.format(ch=channel), ip, username, password), probe)
            if sub and sub["width"] < stream["width"]:
                streams["sub"] = sub
            return {"manufacturer": brand, "model": ""}, [{"channel": channel, "label": "", "streams": streams,
                                                           "reason": None}]
    return None, [{"channel": channel, "label": "", "streams": {}, "reason": "no_known_stream"}]


def check_device(ip, username, password, *, onvif_url="", channel=1, probe=_probe, onvif_cls=Onvif,
                 snap=thumbnail) -> dict:
    """Streams of one camera or NVR. Returned to the browser without any password or address."""
    if not private_ip(ip):
        raise ValueError("a private IPv4 address is required")
    if not isinstance(username, str) or not isinstance(password, str) or len(username) > 64 or len(password) > 128:
        raise ValueError("invalid login")
    channel = int(channel)
    if not 1 <= channel <= 64:
        raise ValueError("channel must be 1-64")
    method, info, channels, onvif_reason = "onvif", {}, [], None
    try:
        info, channels = _onvif_channels(ip, onvif_url, username, password, probe, onvif_cls)
    except OnvifError as exc:
        onvif_reason = exc.reason
    if not any(item["streams"] for item in channels):
        if onvif_reason == "login_failed":
            return {"ip": ip, "ok": False, "reason": "login_failed", "channels": []}
        method = "rtsp_patterns"
        brand, channels = _brand_channels(ip, username, password, channel, probe)
        info = brand or {}
    previews = {}
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for item in channels:
            if item["streams"].get("main"):
                preview = item["streams"].get("sub") or item["streams"]["main"]
                previews[item["channel"]] = pool.submit(snap, preview["url"])
    result = []
    for item in channels:
        public = {"channel": item["channel"], "label": item["label"], "reason": item["reason"], "streams": {}}
        if item["streams"].get("main"):
            candidate = secrets.token_urlsafe(12)
            with _candidates_lock:
                _expire()
                _candidates[candidate] = {"ip": ip, "channel": item["channel"], "streams": item["streams"],
                                          "at": time.monotonic()}
            public.update(candidate=candidate, thumbnail=previews[item["channel"]].result())
            public["streams"] = {role: {key: value for key, value in stream.items() if key != "url"}
                                 | {"address": redact(stream["url"])} for role, stream in item["streams"].items()}
        result.append(public)
    ok = any(item.get("candidate") for item in result)
    return {"ip": ip, "ok": ok, "method": method, "manufacturer": info.get("manufacturer", ""),
            "model": info.get("model", ""), "reason": None if ok else (result[0]["reason"] if result else "no_stream"),
            "channels": result}


def _expire():
    now = time.monotonic()
    for key in [key for key, value in _candidates.items() if now - value["at"] > CANDIDATE_TTL]:
        _candidates.pop(key, None)


def candidate(key):
    with _candidates_lock:
        _expire()
        found = _candidates.get(key)
    if not found:
        raise LookupError("camera check expired: check the camera again")
    return found


# ---------- Frigate configuration ----------

def detect_size(stream):
    width, height = stream["width"], stream["height"]
    if width > DETECT_MAX_WIDTH:
        height, width = int(round(height * DETECT_MAX_WIDTH / width / 2)) * 2, DETECT_MAX_WIDTH
    return width, height


def recording(mode, days):
    days = int(days)
    if mode not in ("continuous", "motion") or not 1 <= days <= 365:
        raise ValueError("recording: mode continuous|motion and 1-365 days")
    return {"enabled": True, "continuous": {"days": days if mode == "continuous" else 0},
            "motion": {"days": days}, "alerts": {"retain": {"days": days}},
            "detections": {"retain": {"days": days}}}


def build_config(raw: str, cameras: list, record: dict | None) -> tuple:
    """Frigate config with the given cameras added (existing cameras kept). Returns (yaml, names).

    cameras: [{"name", "streams": {"main": {...url...}, "sub": {...} | None}}]
    """
    config = yaml.safe_load(raw) or {}
    if not isinstance(config, dict):
        raise ValueError("Frigate's configuration is not a mapping")
    go2rtc = config.setdefault("go2rtc", {}) or {}
    config["go2rtc"] = go2rtc
    streams = go2rtc.setdefault("streams", {}) or {}
    go2rtc["streams"] = streams
    existing = config.setdefault("cameras", {}) or {}
    config["cameras"] = existing
    names = []
    for item in cameras:
        name = item["name"]
        if not NAME_RE.fullmatch(name) or name in existing or name in streams or f"{name}_sub" in streams:
            raise ValueError(f"camera name {name!r} is invalid or already used")
        main, sub = item["streams"]["main"], item["streams"].get("sub")
        streams[name] = [main["url"]]
        inputs = [{"path": LOCAL_RESTREAM + name, "input_args": "preset-rtsp-restream", "roles": ["record"]}]
        detect_stream = main
        live = {"Main": name}
        if sub:
            streams[f"{name}_sub"] = [sub["url"]]
            inputs.insert(0, {"path": LOCAL_RESTREAM + f"{name}_sub", "input_args": "preset-rtsp-restream",
                              "roles": ["detect"]})
            detect_stream = sub
            live["Sub"] = f"{name}_sub"
        else:
            inputs[0]["roles"] = ["detect", "record"]
        width, height = detect_size(detect_stream)
        existing[name] = {"ffmpeg": {"inputs": inputs},
                          "detect": {"enabled": True, "width": width, "height": height, "fps": 5},
                          "objects": {"track": ["person"]},
                          "snapshots": {"enabled": True},
                          "record": {"enabled": True},
                          "live": {"streams": live}}
        names.append(name)
    if record:
        config["record"] = {**(config.get("record") or {}), **record}
    return yaml.safe_dump(config, sort_keys=False, allow_unicode=True), names


def raw_config(frigate) -> str:
    response = frigate.request("GET", "/api/config/raw", timeout=10)
    try:
        if response.status_code == 403:
            raise PermissionError("FaceID's Frigate account is not an administrator: run install.sh again")
        if response.status_code != 200:
            raise RuntimeError(f"Frigate config read failed (HTTP {response.status_code})")
        text = response.text
        # Frigate 0.18 sends the raw file as a JSON string.
        return response.json() if text.startswith('"') else text
    finally:
        response.close()


def save_config(frigate, text: str):
    response = frigate.request("POST", "/api/config/save", params={"save_option": "restart"},
                               data=text.encode(), headers={"Content-Type": "text/plain"}, timeout=30)
    try:
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code == 403:
            raise PermissionError("FaceID's Frigate account is not an administrator: run install.sh again")
        if response.status_code != 200 or not body.get("success"):
            message = str(body.get("message") or f"HTTP {response.status_code}")
            lines = [line for line in message.splitlines() if line.startswith("Line ")]
            raise ValueError("Frigate rejected the configuration: " + ("; ".join(lines[:5]) or message[:300]))
    finally:
        response.close()


def frigate_stats(frigate):
    try:
        response = frigate.request("GET", "/api/stats", timeout=5)
        try:
            return response.json() if response.status_code == 200 else None
        finally:
            response.close()
    except (requests.RequestException, ValueError):
        return None


def storage(frigate):
    stats = frigate_stats(frigate) or {}
    places = ((stats.get("service") or {}).get("storage") or {})
    value = places.get("/media/frigate/recordings") or {}
    if not value.get("total"):
        return None
    return {"total_gb": round(value["total"] / 1024, 1), "free_gb": round(value.get("free", 0) / 1024, 1)}


class Apply:
    """One Frigate apply at a time: save (Frigate validates), wait for the restart and for
    frames from every new camera; restore the previous configuration when Frigate does not
    come back or starts in safe mode."""

    WAIT = 180

    def __init__(self, data_dir, frigate, processor, *, sleep=time.sleep, clock=time.monotonic):
        self.data_dir, self.frigate, self.processor = data_dir, frigate, processor
        self.sleep, self.clock = sleep, clock
        self.lock = threading.Lock()
        self.state = {"state": "idle"}

    @property
    def backup(self):
        return os.path.join(self.data_dir, "setup", "frigate-config-previous.yml")

    def status(self):
        with self.lock:
            return dict(self.state)

    def _set(self, **values):
        with self.lock:
            self.state.update(values)

    def start(self, body):
        with self.lock:
            if self.state["state"] in ("saving", "restarting", "waiting"):
                raise RuntimeError("a camera apply is already running")
        record = recording(body.get("record_mode", "continuous"), body.get("record_days", 7)) \
            if body.get("record_days") is not None else None
        items, doors, used = [], [], set()
        old = raw_config(self.frigate)
        current = set(((yaml.safe_load(old) or {}).get("cameras") or {}))
        for entry in body.get("cameras") or []:
            found = candidate(str(entry.get("candidate", "")))
            name = str(entry.get("name", ""))
            if not NAME_RE.fullmatch(name) or name.lower() in used or name in current:
                raise ValueError(f"camera name {name!r} is invalid or already used")
            used.add(name.lower())
            items.append({"name": name, "streams": found["streams"]})
            if entry.get("door") is True:
                doors.append(name)
        if not items:
            raise ValueError("choose at least one camera")
        text, names = build_config(old, items, record)
        os.makedirs(os.path.dirname(self.backup), exist_ok=True)
        descriptor = os.open(self.backup, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(old)
        with self.lock:
            self.state = {"state": "saving", "cameras": {name: "pending" for name in names}, "doors": doors,
                          "message": None, "restored": False}
        saved_at = time.time()
        try:
            save_config(self.frigate, text)   # raises when Frigate rejects it: nothing was written
        except Exception as exc:
            self._set(state="rejected", message=str(exc))
            raise
        self._set(state="restarting")
        threading.Thread(target=self._wait, args=(names, doors, saved_at), daemon=True,
                         name="frigate-apply").start()
        return self.status()

    def _wait(self, names, doors, saved_at):
        until = self.clock() + self.WAIT
        self.sleep(5)   # Frigate answers the save before it goes down for the restart
        seen_up = False
        while self.clock() < until:
            stats = frigate_stats(self.frigate)
            uptime = ((stats or {}).get("service") or {}).get("uptime")
            # Only a Frigate that started after the save counts (not the old process).
            if stats is not None and isinstance(uptime, (int, float)) and uptime <= time.time() - saved_at + 2:
                seen_up = True
                cameras = stats.get("cameras") or {}
                if not any(name in cameras for name in names):
                    config = None
                    try:
                        config = self.frigate.config()
                    except Exception:
                        pass
                    if config is not None and not (config.get("cameras") or {}):
                        return self._restore("safe_mode")
                else:
                    self._set(state="waiting")
                    status = {name: ("ok" if (cameras.get(name) or {}).get("camera_fps", 0) > 0 else "no_frames")
                              for name in names}
                    self._set(cameras=status)
                    if all(value == "ok" for value in status.values()):
                        return self._finish(doors)
            self.sleep(3)
        if not seen_up:
            return self._restore("frigate_not_answering")
        self._set(state="cameras_without_frames", message="no_frames")

    def _finish(self, doors):
        try:
            enable_cameras(self.processor, doors, self.status()["cameras"])
        except Exception:
            log.exception("site setup: FaceID camera settings failed")
        self._set(state="done")
        log.info("site setup: Frigate cameras added: %s", ", ".join(self.status()["cameras"]))

    def _restore(self, reason):
        try:
            with open(self.backup) as handle:
                save_config(self.frigate, handle.read())
            self._set(state="restored", message=reason, restored=True)
            log.warning("site setup: previous Frigate configuration restored (%s)", reason)
        except Exception:
            self._set(state="failed", message=reason)
            log.exception("site setup: restoring the previous Frigate configuration failed")

    def restore(self):
        if not os.path.exists(self.backup):
            raise LookupError("no previous Frigate configuration")
        with open(self.backup) as handle:
            save_config(self.frigate, handle.read())
        self._set(state="restored", message="user", restored=True)
        return self.status()


def enable_cameras(processor, doors, cameras):
    """Door cameras: FaceID on, rig fast path (Frigate restream). Others: recording only."""
    profiles = getattr(processor, "camera_profiles", None)
    for name in cameras:
        if profiles is None:
            processor.set_camera_enabled(name, name in doors)
            continue
        current = profiles.get(name)
        options = dict(min_face_px=current["min_face_px"], role=current["role"], mode=current["mode"],
                       night_min_face_px=current["night_min_face_px"], burst_frames=current["burst_frames"],
                       high_resolution=current["high_resolution"],
                       require_second_factor=current["require_second_factor"],
                       liveness_mode=current["liveness_mode"], roi=current["roi"], enabled=name in doors)
        if name in doors:
            options.update(observation_source="frigate_restream", trust_local_video_network=True)
        profiles.update(name, **options)
