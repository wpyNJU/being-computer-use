"""Public settings on disk. Secrets belong to a specific service *and* URL."""

import hashlib
import ipaddress
import json
import os
import posixpath
from pathlib import Path
from urllib.parse import unquote, urlsplit

SERVICES = ("fast", "asr")
ASR_HTTP_MODEL = "whisper-1"
ASR_WS_MODEL = "volc.seedasr.sauc.duration"
ASR_WS_EXAMPLE = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
DEFAULTS = {"model": "qwen4-35b-a3b", "asr_model": ASR_HTTP_MODEL, "control_enabled": False}
for _service in SERVICES:
    DEFAULTS.update({_service + "_url": "", _service + "_key": ""})


class UserError(Exception):
    """Safe to display in the floating panel."""


def validate_url(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
        if not host or port == 0 or parsed.username is not None or parsed.fragment or parsed.query:
            raise ValueError
        if any(c.isspace() or ord(c) < 32 or c == "\\" for c in url):
            raise ValueError
        if parsed.scheme == "wss":
            return url
        if parsed.scheme == "ws" and (host == "localhost" or ipaddress.ip_address(host).is_loopback):
            return url
    except ValueError:
        pass
    raise UserError("请输入有效的 WSS 地址，不含凭证、查询串或片段。仅本机允许 ws://。")


def validate_asr_url(url):
    # An old dialogue endpoint must never receive ASR audio or consume dialogue credits.
    try:
        path = posixpath.normpath(unquote(urlsplit(url).path).replace("\\", "/")).lower() + "/"
    except ValueError:
        raise UserError("转写地址格式无效。") from None
    if "/v1/realtime/" in path or "/api/v3/duplex/" in path:
        raise UserError("全双工地址不能用于纯转写。")
    try:
        if url.startswith(("ws://", "wss://")):
            return validate_url(url)
        if url.startswith(("http://", "https://")):
            validate_url("ws" + url[4:])
            return url
    except UserError:
        pass
    raise UserError("转写地址需使用 WSS 或 HTTPS，不含凭证、查询串或片段。仅本机允许 WS 或 HTTP。")


def default_asr_model(url):
    return ASR_WS_MODEL if url.startswith(("ws://", "wss://")) else ASR_HTTP_MODEL


def resolve_asr_model(url, current):
    # 1.2.6.1 was the legacy dialogue model, never an SAUC resource ID.
    if current in ("", "1.2.6.1", ASR_HTTP_MODEL, ASR_WS_MODEL):
        return default_asr_model(url)
    return current


def normalized(data):
    result = dict(DEFAULTS)
    for name in result:
        if name == "control_enabled":
            result[name] = data.get(name) is True
        elif isinstance(data.get(name), str):
            value = data[name].strip()
            if name.endswith("_url") and value:
                (validate_asr_url if name == "asr_url" else validate_url)(value)
            if value or name.endswith(("_url", "_key")):
                result[name] = value
    result["asr_model"] = resolve_asr_model(result["asr_url"], result["asr_model"])
    return result


def account(service, url):
    return service + "-" + hashlib.sha256(url.encode()).hexdigest()


class Preferences:
    def __init__(self, directory, vault=None):
        self.path = Path(directory) / "settings.json"
        if vault is None:
            import keyring

            vault = keyring
        self.vault = vault

    def load(self):
        self.asr_warning = ""
        cfg = {}
        if self.path.exists():
            try:
                cfg = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(cfg, dict):
                    raise ValueError
            except (OSError, ValueError):
                raise UserError("设置文件无法读取，请重新配置。") from None
        for name in ("model", "asr_model"):
            cfg[name] = os.getenv("BEING_" + name.upper(), cfg.get(name, DEFAULTS[name]))
        for service in SERVICES:
            url = os.getenv(f"BEING_{service.upper()}_URL", cfg.get(service + "_url", ""))
            cfg[service + "_url"] = url
            cfg[service + "_key"] = ""
            if not url:
                continue
            if service == "asr":
                try:
                    validate_asr_url(url)
                except UserError as exc:
                    # A legacy dialogue URL must not disable the working Qwen gateway.
                    # Leave the stored settings and credentials untouched until Save.
                    self.asr_warning = str(exc)
                    cfg["asr_url"] = ""
                    cfg["asr_model"] = ASR_HTTP_MODEL
                    continue
            else:
                validate_url(url)
            if os.getenv(f"BEING_{service.upper()}_URL"):
                cfg[service + "_key"] = os.getenv(f"BEING_{service.upper()}_KEY", "")
            elif service in cfg.get("stored", []):
                try:
                    secret = self.vault.get_password("being-computer-use", account(service, url))
                except Exception:
                    raise UserError("无法读取系统凭证库，请检查访问权限。") from None
                cfg[service + "_key"] = secret or ""
        return normalized(cfg)

    def save(self, data, previous):
        cfg = normalized(data)
        public = {k: v for k, v in cfg.items() if not k.endswith("_key")}
        public["stored"] = []
        for service in SERVICES:
            url, key = cfg[service + "_url"], cfg[service + "_key"]
            if not key:
                continue
            if not url:
                raise UserError("请先为密钥填写对应的服务地址。")
            old_url = previous.get(service + "_url")
            if old_url and old_url != url and key == previous.get(service + "_key"):
                raise UserError("服务地址已更换。请先清空旧密钥并保存，再为新地址填写密钥。")
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            for service in SERVICES:
                url, key = cfg[service + "_url"], cfg[service + "_key"]
                if key:
                    self.vault.set_password("being-computer-use", account(service, url), key)
                    public["stored"].append(service)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(public, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception:
            raise UserError("保存失败，请检查系统凭证库及配置目录权限。") from None
        for service in SERVICES:
            old = previous.get(service + "_url")
            if old and (old != cfg[service + "_url"] or not cfg[service + "_key"]):
                try:
                    self.vault.delete_password("being-computer-use", account(service, old))
                except Exception:
                    pass
        return cfg
