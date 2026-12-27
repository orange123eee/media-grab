"""Dual-track self-updater: ~80KB SHA-256 verified Python/UI hot-core + APK manifest check."""

import hashlib
import json
import os
import shutil
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .config import DEFAULT_CONFIG_DIR
from .http_client import DESKTOP_UA, _DEFAULT_SSL_CTX

DEFAULT_UPDATE_URLS = (
    "https://github.com/orange123eee/media-grab/releases/download/latest/update.json",
)
_MAX_CORE_ZIP_BYTES = 6 * 1024 * 1024
_UPDATE_LOCK = threading.Lock()
_LAST_CHECK_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_CHECK_CACHE_TTL_SEC = 180.0


def _resolve_config_dir(config_dir: Optional[Path] = None) -> Path:
    if config_dir is not None:
        return Path(config_dir)
    return Path(os.environ.get("MEDIA_GRAB_CONFIG_DIR", str(DEFAULT_CONFIG_DIR)))


def get_local_build_info(config_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Return current running core version/code and host APK version/shell info."""
    pkg_dir = Path(__file__).resolve().parent
    info: Dict[str, Any] = {
        "core_version": "1.0.0",
        "core_code": 100,
        "native_shell_version": 1,
        "commit": "",
    }
    build_file = pkg_dir / "_build_info.json"
    if build_file.is_file():
        try:
            raw = json.loads(build_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                info["core_version"] = str(raw.get("core_version") or info["core_version"])
                info["core_code"] = int(raw.get("core_code") or info["core_code"])
                info["native_shell_version"] = int(raw.get("native_shell_version") or info["native_shell_version"])
                info["commit"] = str(raw.get("commit") or "")
        except Exception:
            pass

    apk_code = int(os.environ.get("MEDIA_GRAB_APK_CODE") or "0")
    apk_ver = os.environ.get("MEDIA_GRAB_APK_VERSION", "").strip()
    env_shell = int(os.environ.get("MEDIA_GRAB_NATIVE_SHELL") or "0")

    if apk_code > 0 and info["core_code"] <= 100:
        info["core_code"] = apk_code
    if apk_ver and info["core_version"] == "1.0.0":
        info["core_version"] = apk_ver
    if env_shell > 0:
        info["native_shell_version"] = env_shell

    cfg_dir = _resolve_config_dir(config_dir)
    hot_active = cfg_dir / "hot_core" / "active"
    is_hot_loaded = False
    try:
        is_hot_loaded = hot_active.is_dir() and hot_active.resolve() in pkg_dir.resolve().parents
    except OSError:
        is_hot_loaded = False

    pending_ver = ""
    pending_meta = cfg_dir / "hot_core" / "pending" / "meta.json"
    if pending_meta.is_file():
        try:
            pm = json.loads(pending_meta.read_text(encoding="utf-8"))
            pending_ver = str(pm.get("core_version") or "")
        except Exception:
            pass

    info["apk_code"] = apk_code
    info["apk_version"] = apk_ver or info["core_version"]
    info["is_hot_loaded"] = is_hot_loaded
    info["pending_core_version"] = pending_ver
    info["can_hot_update"] = bool(apk_code > 0 or os.environ.get("MEDIA_GRAB_ALLOW_HOT_UPDATE") == "1")
    return info


def _fetch_bytes(url: str, timeout: int = 12, max_bytes: int = _MAX_CORE_ZIP_BYTES, retries: int = 1) -> bytes:
    last_exc: Optional[Exception] = None
    attempts = max(1, 1 + int(retries))
    for i in range(attempts):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": DESKTOP_UA,
                "Accept": "*/*",
                "Cache-Control": "no-cache",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_DEFAULT_SSL_CTX) as resp:
                buf = bytearray()
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise ValueError(f"更新包体积超限（超过 {max_bytes // (1024 * 1024)} MB）")
                return bytes(buf)
        except ValueError:
            raise
        except Exception as exc:
            last_exc = exc
            if i + 1 < attempts:
                time.sleep(0.25)
    raise last_exc or RuntimeError("下载更新失败")


def _format_update_net_error(exc: Optional[Exception]) -> str:
    msg = str(exc or "无法获取更新清单")
    low = msg.lower()
    if any(k in low for k in ("timed out", "timeout", "ssl", "eof", "reset", "refused", "urlopen", "name or service", "nodename")):
        return f"连接 GitHub 更新源失败（如在国内网络，请检查代理/梯子是否开启）：{msg}"
    return f"检查更新失败: {msg}"


def fetch_update_manifest(timeout: int = 10) -> Dict[str, Any]:
    """Fetch remote update.json manifest from GitHub Release (or env override)."""
    custom = os.environ.get("MEDIA_GRAB_UPDATE_URL", "").strip()
    urls = (custom,) if custom else DEFAULT_UPDATE_URLS
    last_err: Optional[Exception] = None
    for u in urls:
        try:
            raw = _fetch_bytes(u, timeout=timeout, max_bytes=256 * 1024, retries=1)
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, dict) and ("core_code" in data or "apk_code" in data):
                return data
        except Exception as exc:
            last_err = exc
    raise RuntimeError(_format_update_net_error(last_err))


def rollback_hot_core(config_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Remove active/pending hot-core bundles so the next restart uses the built-in APK core."""
    cfg_dir = _resolve_config_dir(config_dir)
    hot_root = cfg_dir / "hot_core"
    removed = []
    with _UPDATE_LOCK:
        for name in ("active", "pending"):
            target = hot_root / name
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
                removed.append(name)
        _LAST_CHECK_CACHE["ts"] = 0.0
        _LAST_CHECK_CACHE["data"] = None
    return {"ok": True, "removed": removed, "restart_required": bool(removed)}


def classify_update(local: Dict[str, Any], remote: Dict[str, Any]) -> Dict[str, Any]:
    """Decide whether no update, a tiny ~80KB core hot-update, or a native APK update is needed."""
    local_core_code = int(local.get("core_code") or 0)
    local_apk_code = int(local.get("apk_code") or 0)
    local_shell = int(local.get("native_shell_version") or 1)

    remote_core_code = int(remote.get("core_code") or 0)
    remote_core_ver = str(remote.get("core_version") or "")
    remote_apk_code = int(remote.get("apk_code") or remote_core_code)
    remote_apk_ver = str(remote.get("apk_version") or remote_core_ver)
    remote_shell = int(remote.get("native_shell_version") or 1)

    core_url = str(remote.get("core_url") or "").strip()
    apk_url = str(remote.get("apk_url") or "").strip()

    update_kind = "none"  # "none" | "core" | "apk"
    if local_apk_code > 0 and remote_shell > local_shell and apk_url:
        update_kind = "apk"
    elif remote_core_code > local_core_code:
        if local.get("can_hot_update") and core_url and remote_shell <= local_shell:
            update_kind = "core"
        elif local_apk_code > 0 and apk_url:
            update_kind = "apk"
        elif core_url:
            update_kind = "core"
    elif local_apk_code > 0 and remote_apk_code > local_apk_code and remote_shell > local_shell and apk_url:
        update_kind = "apk"

    return {
        "ok": True,
        "update_kind": update_kind,
        "has_update": update_kind != "none",
        "local": local,
        "remote": {
            "core_version": remote_core_ver,
            "core_code": remote_core_code,
            "core_size": int(remote.get("core_size") or 0),
            "core_sha256": str(remote.get("core_sha256") or "").strip().lower(),
            "core_url": core_url,
            "apk_version": remote_apk_ver,
            "apk_code": remote_apk_code,
            "apk_size": int(remote.get("apk_size") or 0),
            "apk_sha256": str(remote.get("apk_sha256") or "").strip().lower(),
            "apk_url": apk_url,
            "native_shell_version": remote_shell,
            "notes": str(remote.get("notes") or "").strip(),
        },
    }


def check_for_updates(config_dir: Optional[Path] = None, force: bool = False) -> Dict[str, Any]:
    """Check remote update manifest (with short cache unless force=True)."""
    now = time.monotonic()
    if not force:
        with _UPDATE_LOCK:
            cached = _LAST_CHECK_CACHE.get("data")
            if cached is not None and (now - float(_LAST_CHECK_CACHE.get("ts") or 0.0)) < _CHECK_CACHE_TTL_SEC:
                return cached
    local = get_local_build_info(config_dir)
    remote = fetch_update_manifest()
    result = classify_update(local, remote)
    with _UPDATE_LOCK:
        _LAST_CHECK_CACHE["ts"] = time.monotonic()
        _LAST_CHECK_CACHE["data"] = result
    return result


def _validate_zip_members(zf: zipfile.ZipFile) -> None:
    names = zf.namelist()
    if not names:
        raise ValueError("更新包为空")
    has_init = False
    has_web = False
    has_html = False
    for name in names:
        norm = name.replace("\\", "/")
        if norm.startswith("/") or ".." in Path(norm).parts or (len(norm) >= 2 and norm[1] == ":"):
            raise ValueError(f"更新包包含非法路径: {name}")
        if not norm.startswith("media_grab/"):
            raise ValueError(f"更新包包含越界文件: {name}")
        if norm == "media_grab/__init__.py":
            has_init = True
        elif norm == "media_grab/web.py":
            has_web = True
        elif norm == "media_grab/static/index.html":
            has_html = True
    if not (has_init and has_web and has_html):
        raise ValueError("更新包结构不完整（缺少核心入口或前端页面）")


def _syntax_verify_dir(pkg_root: Path) -> None:
    for py_file in pkg_root.rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        compile(src, str(py_file), "exec")


def install_core_bundle_bytes(
    bundle_bytes: bytes,
    *,
    expected_sha256: str = "",
    core_version: str = "",
    core_code: int = 0,
    native_shell_version: int = 1,
    config_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Verify SHA-256 + Zip-Slip + Python syntax and stage bundle into hot_core/pending."""
    if not bundle_bytes:
        raise ValueError("下载的核心更新包为空")
    actual_sha = hashlib.sha256(bundle_bytes).hexdigest().lower()
    exp = str(expected_sha256 or "").strip().lower()
    if exp and actual_sha != exp:
        raise ValueError("更新包完整性校验失败（SHA-256 不匹配），已放弃安装")

    cfg_dir = _resolve_config_dir(config_dir)
    hot_root = cfg_dir / "hot_core"
    hot_root.mkdir(parents=True, exist_ok=True)
    staging = hot_root / f"staging_{os.getpid()}_{int(time.time() * 1000)}"
    pending = hot_root / "pending"

    import io

    try:
        with zipfile.ZipFile(io.BytesIO(bundle_bytes), "r") as zf:
            _validate_zip_members(zf)
            staging.mkdir(parents=True, exist_ok=True)
            zf.extractall(staging)

        pkg_root = staging / "media_grab"
        _syntax_verify_dir(pkg_root)

        meta = {
            "core_version": core_version,
            "core_code": int(core_code),
            "native_shell_version": int(native_shell_version),
            "sha256": actual_sha,
            "installed_at": int(time.time()),
        }
        # Also stamp _build_info.json inside staged media_grab if missing
        build_info_path = pkg_root / "_build_info.json"
        if not build_info_path.is_file():
            build_info_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (staging / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        with _UPDATE_LOCK:
            if pending.exists():
                shutil.rmtree(pending, ignore_errors=True)
            os.replace(staging, pending)
            _LAST_CHECK_CACHE["ts"] = 0.0
            _LAST_CHECK_CACHE["data"] = None
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    return {
        "ok": True,
        "core_version": core_version,
        "core_code": int(core_code),
        "sha256": actual_sha,
        "size": len(bundle_bytes),
        "restart_required": True,
    }


def apply_core_update(config_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Download, verify, and stage the latest core-bundle.zip for immediate restart."""
    status = check_for_updates(config_dir=config_dir, force=True)
    remote = status["remote"]
    local = status["local"]
    core_url = remote["core_url"]
    if not core_url:
        raise RuntimeError("远程清单未提供核心更新包地址")
    local_shell = int(local.get("native_shell_version") or 1)
    remote_shell = int(remote.get("native_shell_version") or 1)
    if remote_shell > local_shell:
        raise RuntimeError("本次更新包含安卓原生底层升级，请点击「更新安装包」完成升级。")
    bundle = _fetch_bytes(core_url, timeout=25, max_bytes=_MAX_CORE_ZIP_BYTES)
    return install_core_bundle_bytes(
        bundle,
        expected_sha256=remote.get("core_sha256", ""),
        core_version=remote.get("core_version", ""),
        core_code=int(remote.get("core_code") or 0),
        native_shell_version=remote_shell,
        config_dir=config_dir,
    )
