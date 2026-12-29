"""Public settings on disk. Secrets belong to a specific service *and* URL."""

import hashlib
import ipaddress
import json
import os
import posixpath
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, unquote, urlsplit

SERVICES = ("fast", "asr")
ASR_HTTP_MODEL = "whisper-1"
ASR_WS_MODEL = "volc.seedasr.sauc.duration"
_PROXY = "wss://101.132.86.87"
CUA_WS_EXAMPLE = _PROXY + "/skydive/{being_id}/cua/ws/cua"
ASR_WS_EXAMPLE = _PROXY + "/voice/{being_id}/api/v3/sauc/bigmodel_async"
# Used only to identify existing direct connections during an upgrade.
_LEGACY_CUA = "wss://115.190.110.32/cua/ws/cua"
_BEING_ID = r"([A-Za-z0-9_-]{1,128})"
_CUA_ROUTE = re.compile(re.escape(CUA_WS_EXAMPLE).replace(re.escape("{being_id}"), _BEING_ID))
_ASR_ROUTE = re.compile(re.escape(ASR_WS_EXAMPLE).replace(re.escape("{being_id}"), _BEING_ID))
MODEL_CHOICES = ("qwen4-35b-a3b", "deepseek-v4.1-flash", "qwen4-cua-grpo")
PLAN_MODEL_CHOICES = MODEL_CHOICES
DEFAULTS = {
    "model": "qwen4-35b-a3b", "plan_model": "deepseek-v4.1-flash", "fast_url": "", "fast_key": "", "control_enabled": False,
    "asr_url": ASR_WS_EXAMPLE, "asr_key": "", "asr_model": ASR_WS_MODEL, "thinking": "off",
    "resolution": "high",
}


class UserError(Exception):
    """Safe to display in the floating panel."""


def validate_being_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9._~-]{16,2048}", token):
        raise UserError("请粘贴完整的 Being 链接，Token 需为 16–2048 位有效字符。")
    return token


def parse_being_link(value):
    """Read a Portal Desktop connection locally. Ignore relay credentials and never visit its origin."""
    link = value.strip()
    try:
        if any(c.isspace() or ord(c) < 32 or c == "\\" for c in link):
            raise ValueError
        url = urlsplit(link)
        if not url.hostname or url.port == 0 or url.username is not None:
            raise ValueError
        tokens = parse_qs(url.query, keep_blank_values=True, max_num_fields=64).get("token", [])
    except ValueError:
        raise UserError("请粘贴完整的 Being 链接。") from None
    local = url.hostname in ("localhost", "127.0.0.1")
    if url.scheme != "https" and not (local and url.scheme == "http"):
        raise UserError("Being 链接需使用 HTTPS，本机调试可用 HTTP。")
    match = re.fullmatch(r"/" + _BEING_ID + r"/?", url.path)
    if not match:
        raise UserError("Being 链接路径应只包含一个 Being ID。")
    if len(tokens) != 1:
        raise UserError("Being 链接需包含一个有效的 token。")
    return match[1], validate_being_token(tokens[0])


def being_cua_id(url):
    match = _CUA_ROUTE.fullmatch(url)
    return match[1] if match else ""


def being_asr_id(url):
    """Only the exact Being voice proxy route accepts a Being Token."""
    match = _ASR_ROUTE.fullmatch(url)
    return match[1] if match else ""


def _proxy_url(template, being_id):
    being_id = being_id.strip()
    if not re.fullmatch(_BEING_ID, being_id):
        raise UserError("Being ID 需为 1–128 位字母、数字、下划线或短横线。")
    return template.format(being_id=being_id)


def being_cua_url(being_id):
    return _proxy_url(CUA_WS_EXAMPLE, being_id)


def being_asr_url(being_id):
    return _proxy_url(ASR_WS_EXAMPLE, being_id)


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


def validate_cua_url(url):
    validate_url(url)
    if "{being_id}" in url or (urlsplit(url).hostname == urlsplit(_PROXY).hostname and not being_cua_id(url)):
        raise UserError("执行与规划地址无效，请重新粘贴 Being 链接。")
    return url


def validate_asr_url(url):
    # An old dialogue endpoint must never receive ASR audio or consume dialogue credits.
    try:
        parsed = urlsplit(url)
        path = posixpath.normpath(unquote(parsed.path).replace("\\", "/")).lower() + "/"
    except ValueError:
        raise UserError("转写地址格式无效。") from None
    if "/v1/realtime/" in path or "/api/v3/duplex/" in path:
        raise UserError("全双工地址不能用于纯转写。")
    if "{being_id}" in path:
        raise UserError("请在设置中粘贴完整的 Being 链接，再使用语音转写。")
    if (parsed.hostname == urlsplit(_PROXY).hostname and path.startswith(("/voice/", "/skydive/"))
            and not being_asr_id(url)):
        raise UserError("转写地址无效，请切回「Being 链接」并粘贴完整链接。")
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
    # A pasted link is transient. Only an exact, token-free proxy URL enters public settings.
    link = data.get("being_link")
    if isinstance(link, str) and link.strip():
        being_id, token = parse_being_link(link)
        data = dict(data, fast_url=being_cua_url(being_id), fast_key=token,
                    asr_url=being_asr_url(being_id), asr_key=token, asr_model=ASR_WS_MODEL)
    result = dict(DEFAULTS)
    for name in result:
        if name == "control_enabled":
            result[name] = data.get(name) is True
        elif isinstance(data.get(name), str):
            value = data[name].strip()
            if name.endswith("_url") and value and not (name == "asr_url" and value == ASR_WS_EXAMPLE):
                (validate_asr_url if name == "asr_url" else validate_cua_url)(value)
            if value or name.endswith(("_url", "_key")):
                result[name] = value
    # The unconfigured template is valid for text-only use, never as a credential target.
    if result["asr_url"] == ASR_WS_EXAMPLE and result["asr_key"]:
        raise UserError("请粘贴带有 Being ID 和 Token 的完整链接。")
    cua_id = being_cua_id(result["fast_url"])
    asr_id = being_asr_id(result["asr_url"])
    if cua_id and asr_id and (cua_id != asr_id or result["fast_key"] != result["asr_key"]):
        raise UserError("执行和转写需使用同一个 Being，请重新粘贴完整链接。")
    result["asr_model"] = resolve_asr_model(result["asr_url"], result["asr_model"])
    if result.get("model") == "gpt-6.1-terra":
        result["model"] = DEFAULTS["model"]
    plan_model = str(data.get("plan_model") or result.get("plan_model") or DEFAULTS["plan_model"]).strip()
    result["plan_model"] = plan_model if plan_model in PLAN_MODEL_CHOICES else DEFAULTS["plan_model"]
    thinking = str(data.get("thinking", result.get("thinking", "off")) or "off").strip().lower()
    result["thinking"] = "low" if thinking in ("low", "true", "1", "on") else "off"
    resolution = str(data.get("resolution", result.get("resolution", "high")) or "high").strip().lower()
    result["resolution"] = resolution if resolution in ("low", "medium", "high") else "high"
    return result


def account(service, url):
    # Both exact routes are one Loom identity. Reuse the existing ID-scoped ASR vault entry.
    if service == "fast" and (being_id := being_cua_id(url)):
        service, url = "asr", being_asr_url(being_id)
    return service + "-" + hashlib.sha256(url.encode()).hexdigest()


class Preferences:
    def __init__(self, directory, vault=None):
        self.path = Path(directory) / "settings.json"
        if vault is None:
            import keyring

            vault = keyring
        self.vault = vault

    def load(self, *, migrate=False):
        self.asr_warning = ""
        cfg = {}
        if self.path.exists():
            try:
                cfg = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(cfg, dict):
                    raise ValueError
            except (OSError, ValueError):
                raise UserError("设置文件无法读取，请重新配置。") from None
        saved = cfg.copy()
        cfg.pop("being_link", None)
        for name in ("model", "plan_model", "asr_model", "thinking", "resolution"):
            cfg[name] = os.getenv("BEING_" + name.upper(), cfg.get(name, DEFAULTS[name]))
        being_id = os.getenv("BEING_ID", "").strip()
        # Resolve ASR first. An upgrade must never look up or forward the old H20 key.
        for service in ("asr", "fast"):
            saved_url = cfg.get(service + "_url") or DEFAULTS[service + "_url"]
            url = os.getenv(f"BEING_{service.upper()}_URL", saved_url)
            if service == "fast" and not os.getenv("BEING_FAST_URL"):
                voice_id = being_asr_id(cfg["asr_url"])
                if voice_id and url in ("", _LEGACY_CUA, being_cua_url(voice_id)):
                    cfg["fast_url"] = being_cua_url(voice_id)
                    cfg["fast_key"] = cfg["asr_key"]
                    continue
                if url in ("", _LEGACY_CUA) and being_id and os.getenv("BEING_TOKEN"):
                    url = being_cua_url(being_id)
            cfg[service + "_url"] = url
            cfg[service + "_key"] = ""
            if not url:
                continue
            if service == "asr":
                try:
                    if url == ASR_WS_EXAMPLE:
                        if not being_id:
                            continue
                        url = cfg["asr_url"] = being_asr_url(being_id)
                    validate_asr_url(url)
                except UserError as exc:
                    # A legacy dialogue URL must not disable the working Qwen gateway.
                    # Leave the stored settings and credentials untouched until Save.
                    self.asr_warning = str(exc)
                    cfg["asr_url"] = ""
                    cfg["asr_model"] = ASR_HTTP_MODEL
                    continue
                proxy_id = being_asr_id(url)
            else:
                validate_cua_url(url)
                proxy_id = being_cua_id(url)
            if proxy_id and proxy_id == being_id and os.getenv("BEING_TOKEN"):
                cfg[service + "_key"] = os.environ["BEING_TOKEN"]
            elif os.getenv(f"BEING_{service.upper()}_URL"):
                cfg[service + "_key"] = os.getenv(f"BEING_{service.upper()}_KEY", "")
            elif service in cfg.get("stored", []):
                try:
                    secret = self.vault.get_password("being-computer-use", account(service, url))
                except Exception:
                    raise UserError("无法读取系统凭证库，请检查访问权限。") from None
                cfg[service + "_key"] = secret or ""
        result = normalized(cfg)
        if migrate:
            self._migrate_proxy(saved, result)
        return result

    def _migrate_proxy(self, saved, cfg):
        """Persist a legacy installation's public route, never a temporary override or secret."""
        if (saved.get("fast_url") not in (None, "", _LEGACY_CUA)
                or "asr" not in saved.get("stored", [])
                or any(name in os.environ for name in (
                    "BEING_FAST_URL", "BEING_ASR_URL", "BEING_ID", "BEING_TOKEN"))):
            return
        voice_id = being_asr_id(cfg["asr_url"])
        if (not voice_id or saved.get("asr_url") != cfg["asr_url"]
                or being_cua_id(cfg["fast_url"]) != voice_id):
            return
        try:
            validate_being_token(cfg["asr_key"])
        except UserError:
            return
        # Both proxy URLs refer to the existing ASR vault account. Do not rewrite the vault.
        public = dict(saved, fast_url=cfg["fast_url"], stored=list(SERVICES))
        for key in ("being_link", "asr_key", "fast_key"):
            public.pop(key, None)
        try:
            self._write_public(public, expected=saved)
        except (OSError, ValueError):
            # A read-only settings directory must not force a fallback to the old endpoint.
            self.asr_warning = "已使用 Being 反代，但未能保存新地址。"

    def _write_public(self, public, *, expected=None):
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as file:
            tmp = Path(file.name)
        try:
            tmp.write_text(json.dumps(public, indent=2), encoding="utf-8")
            if expected is not None and json.loads(self.path.read_text(encoding="utf-8")) != expected:
                return  # The user saved new settings while the credential store was open.
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def save(self, data, previous):
        cfg = normalized(data)
        public = {k: v for k, v in cfg.items() if not k.endswith("_key")}
        public["stored"] = []
        credentials = {}
        for service in SERVICES:
            url, key = cfg[service + "_url"], cfg[service + "_key"]
            if not key:
                continue
            if not url:
                raise UserError("请先为密钥填写对应的服务地址。")
            if (being_cua_id if service == "fast" else being_asr_id)(url):
                validate_being_token(key)
            old_url = previous.get(service + "_url")
            if old_url and old_url != url and key == previous.get(service + "_key"):
                raise UserError("服务地址已更换。请先清空旧密钥并保存，再为新地址填写密钥。")
            credentials[account(service, url)] = key
            public["stored"].append(service)
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            for name, key in credentials.items():
                self.vault.set_password("being-computer-use", name, key)
            self._write_public(public)
        except Exception:
            raise UserError("保存失败，请检查系统凭证库及配置目录权限。") from None
        old_accounts = {account(service, previous[service + "_url"]) for service in SERVICES
                        if previous.get(service + "_url")}
        for name in old_accounts - credentials.keys():
            try:
                self.vault.delete_password("being-computer-use", name)
            except Exception:
                pass
        return cfg
