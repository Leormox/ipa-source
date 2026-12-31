#!/usr/bin/env python3
"""Aggregate IPA releases from GitHub repos & AltStore JSON feeds into one AltStore v2 source.

Features:
- Declarative config via sources.json
- Reads real Info.plist directly from each .ipa (exact bundleId, version, buildVersion, minOS, privacy perms)
- Extracts real highest-res app icon from .ipa (including Apple CgBI PNG un-crushing!) into docs/icons/<id>.png
- Caches inspected metadata in state/cache.json so unchanged apps aren't re-downloaded
- Fault isolation: if one upstream fails, preserves its previous entry from docs/source.json
- Enforces unique bundleIdentifier (required by SideStore / AltStore)
- Generates docs/source.json and a sleek docs/index.html landing page with one-click subscribe links
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import os
import plistlib
import re
import struct
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

try:
    import liblzfse  # type: ignore[import-not-found]
except ImportError:
    liblzfse = None

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "sources.json"
DOCS_DIR = ROOT / "docs"
ICONS_DIR = DOCS_DIR / "icons"
STATE_DIR = ROOT / "state"
CACHE_PATH = STATE_DIR / "cache.json"
SOURCE_JSON_PATH = DOCS_DIR / "source.json"
TROLLSTORE_JSON_PATH = DOCS_DIR / "trollstore.json"
ROOT_APPS_JSON_PATH = ROOT / "apps.json"
INDEX_HTML_PATH = DOCS_DIR / "index.html"

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
DEFAULT_UA = "ipa-source-updater/1.0 (+https://github.com/Leormox/ipa-source)"


def http_get_bytes(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> bytes:
    hdrs = {"User-Agent": DEFAULT_UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> Any:
    raw = http_get_bytes(url, headers=headers, timeout=timeout)
    return json.loads(raw.decode("utf-8", errors="replace"))


def gh_api_json(path: str) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return http_get_json(f"https://api.github.com/{path.lstrip('/')}", headers=headers, timeout=30)


def download_file(url: str, dest: Path, headers: dict[str, str] | None = None, timeout: int = 240) -> tuple[int, str]:
    hdrs = {"User-Agent": "Mozilla/5.0 (compatible; ipa-source-updater/1.0)"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    h = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, dest.open("wb") as f:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            total += len(chunk)
    return total, h.hexdigest()


# ---------------------------------------------------------------------------
# Apple CgBI PNG Decoder (pure Python)
# ---------------------------------------------------------------------------

def uncrush_cgbi_png(data: bytes) -> bytes:
    """Convert Apple CgBI-crushed PNG bytes into standard RGBA PNG bytes."""
    png_sig = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(png_sig):
        return data
    if b"CgBI" not in data[:64]:
        return data

    pos = 8
    chunks: list[tuple[bytes, bytes]] = []
    idat_buf = bytearray()
    width = height = 0

    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        pos += 12 + length

        if ctype == b"CgBI":
            continue
        if ctype == b"IHDR":
            width, height = struct.unpack(">II", cdata[:8])
            chunks.append((ctype, cdata))
        elif ctype == b"IDAT":
            idat_buf.extend(cdata)
        elif ctype == b"IEND":
            break
        else:
            chunks.append((ctype, cdata))

    if not idat_buf or width == 0 or height == 0:
        return data

    # CgBI IDAT uses raw deflate (wbits=-15)
    raw = zlib.decompress(bytes(idat_buf), -15)
    stride = width * 4
    new_raw = bytearray()
    idx = 0
    for _ in range(height):
        if idx >= len(raw):
            break
        filt = raw[idx]
        new_raw.append(filt)
        idx += 1
        row = raw[idx : idx + stride]
        idx += stride
        # Swap B and R channels (BGRA -> RGBA)
        swapped = bytearray(len(row))
        swapped[0::4] = row[2::4]
        swapped[1::4] = row[1::4]
        swapped[2::4] = row[0::4]
        swapped[3::4] = row[3::4]
        new_raw.extend(swapped)

    new_idat = zlib.compress(bytes(new_raw))
    out = bytearray(png_sig)
    for ctype, cdata in chunks:
        out.extend(struct.pack(">I", len(cdata)))
        out.extend(ctype)
        out.extend(cdata)
        out.extend(struct.pack(">I", zlib.crc32(ctype + cdata) & 0xFFFFFFFF))
        if ctype == b"IHDR":
            out.extend(struct.pack(">I", len(new_idat)))
            out.extend(b"IDAT")
            out.extend(new_idat)
            out.extend(struct.pack(">I", zlib.crc32(b"IDAT" + new_idat) & 0xFFFFFFFF))
    out.extend(struct.pack(">I", 0))
    out.extend(b"IEND")
    out.extend(struct.pack(">I", zlib.crc32(b"IEND") & 0xFFFFFFFF))
    return bytes(out)


def normalize_icon_png(raw_bytes: bytes) -> bytes | None:
    """Decode (including CgBI) and resize to a crisp square 256x256 PNG."""
    candidates = [raw_bytes]
    if b"CgBI" in raw_bytes[:64]:
        try:
            candidates.insert(0, uncrush_cgbi_png(raw_bytes))
        except Exception:
            pass
    for buf in candidates:
        try:
            img = Image.open(io.BytesIO(buf))
            img = img.convert("RGBA")
            w, h = img.size
            if w < 16 or h < 16:
                continue
            # Center-crop to square if needed
            if w != h:
                m = min(w, h)
                left = (w - m) // 2
                top = (h - m) // 2
                img = img.crop((left, top, left + m, top + m))
            if img.size[0] > 256:
                img = img.resize((256, 256), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
            return out.getvalue()
        except Exception:
            continue
    return None


def hex_to_rgb(hx: str) -> tuple[int, int, int]:
    hx = hx.lstrip("#")
    if len(hx) == 3:
        hx = "".join(c * 2 for c in hx)
    if len(hx) != 6:
        return (79, 70, 229)
    try:
        return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16))
    except ValueError:
        return (79, 70, 229)


def generate_monogram_icon(label: str, color_hex: str, size: int = 256) -> bytes:
    """Create a clean rounded-square monogram PNG icon as final fallback."""
    rgb = hex_to_rgb(color_hex)
    img = Image.new("RGBA", (size, size), (*rgb, 255))
    draw = ImageDraw.Draw(img)
    # Subtle top-to-bottom brightness gradient
    for y in range(size):
        factor = 1.12 - 0.24 * (y / size)
        c = tuple(max(0, min(255, int(v * factor))) for v in rgb)
        draw.line([(0, y), (size, y)], fill=(*c, 255))

    initials = "".join(ch for ch in label if ch.isalnum())[:2].upper() or "A"
    font = None
    for fpath in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]:
        if Path(fpath).exists():
            font = ImageFont.truetype(fpath, int(size * 0.42))
            break
    if font is None:
        font = ImageFont.load_default()
    bbox = draw.textbbox((0, 0), initials, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(((size - tw) / 2 - bbox[0], (size - th) / 2 - bbox[1]), initials, fill=(255, 255, 255, 255), font=font)
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _read_bom_tree(data: bytes, blocks: list[tuple[int, int]], blk_idx: int) -> list[tuple[bytes, bytes]]:
    """Walk all leaf entries of an Apple BOM B-tree block."""
    off, length = blocks[blk_idx]
    tree = data[off : off + length]
    if len(tree) < 21 or tree[:4] != b"tree":
        return []
    _, _, child_idx, _, _, _ = struct.unpack(">4sIIIIB", tree[:21])
    curr = child_idx
    visited: set[int] = set()
    while curr != 0 and curr not in visited:
        visited.add(curr)
        boff, blen = blocks[curr]
        is_leaf, _, _, _ = struct.unpack(">HHII", data[boff : boff + 12])
        if is_leaf:
            break
        curr = struct.unpack(">I", data[boff + 12 : boff + 16])[0]

    results: list[tuple[bytes, bytes]] = []
    visited.clear()
    while curr != 0 and curr not in visited:
        visited.add(curr)
        boff, blen = blocks[curr]
        node = data[boff : boff + blen]
        is_leaf, count, fwd, _ = struct.unpack(">HHII", node[:12])
        pos = 12
        for _ in range(count):
            val_idx, key_idx = struct.unpack(">II", node[pos : pos + 8])
            pos += 8
            koff, klen = blocks[key_idx]
            voff, vlen = blocks[val_idx]
            results.append((data[koff : koff + klen], data[voff : voff + vlen]))
        curr = fwd
    return results


def _decompress_celm_chunk(comp: int, payload: bytes) -> bytes | None:
    if comp == 0:
        return payload
    if comp == 2:
        return zlib.decompress(payload)
    if comp in (3, 4):
        if liblzfse is None:
            return None
        return liblzfse.decompress(payload)
    return None


def _decode_csi_bgra(v: bytes) -> bytes | None:
    """Decode an ISTC (CoreUI Structured Image) BGRA rendition into normalized PNG bytes."""
    if len(v) < 184 or v[:4] != b"ISTC":
        return None
    _, _, w, h, _, pixfmt = struct.unpack("<IIIIII", v[4:28])
    if struct.pack("<I", pixfmt) != b"BGRA" or w < 16 or h < 16:
        return None
    info_len, bm_cnt = struct.unpack("<II", v[168:176])
    bm_start = 176 + info_len + (bm_cnt + 1) * 4
    if bm_start + 16 > len(v) or v[bm_start : bm_start + 4] != b"MLEC":
        return None
    bm_ver, bm_comp, bm_len = struct.unpack("<III", v[bm_start + 4 : bm_start + 16])

    raw_pixels = bytearray()
    if bm_ver >= 2:
        cpos = bm_start + 16
        for _ in range(bm_len):
            if cpos + 20 > len(v) or v[cpos : cpos + 4] != b"KCBC":
                return None
            _, _, _, c_len = struct.unpack("<IIII", v[cpos + 4 : cpos + 20])
            chunk = _decompress_celm_chunk(bm_comp, v[cpos + 20 : cpos + 20 + c_len])
            if chunk is None:
                return None
            raw_pixels.extend(chunk)
            cpos += 20 + c_len
    else:
        chunk = _decompress_celm_chunk(bm_comp, v[bm_start + 16 : bm_start + 16 + bm_len])
        if chunk is None:
            return None
        raw_pixels.extend(chunk)

    if len(raw_pixels) < w * h * 4 or len(raw_pixels) % h != 0:
        return None
    stride = len(raw_pixels) // h
    img = Image.frombytes("RGBA", (w, h), bytes(raw_pixels), "raw", "BGRA", stride, 1)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return normalize_icon_png(out.getvalue())


def _extract_icon_from_assets_car(car_bytes: bytes, icon_prefixes: list[str]) -> bytes | None:
    """Extract the highest-resolution primary app icon from an Apple Assets.car (BOMStore)."""
    if len(car_bytes) < 32 or car_bytes[:8] != b"BOMStore":
        return None
    try:
        _, _, _, idx_off, _, vars_off, _ = struct.unpack(">8sIIIIII", car_bytes[:32])
        num_entries = struct.unpack(">I", car_bytes[idx_off : idx_off + 4])[0]
        blocks = [
            struct.unpack(">II", car_bytes[idx_off + 4 + i * 8 : idx_off + 4 + (i + 1) * 8])
            for i in range(num_entries)
        ]
        num_vars = struct.unpack(">I", car_bytes[vars_off : vars_off + 4])[0]
        pos = vars_off + 4
        vars_map: dict[str, int] = {}
        for _ in range(num_vars):
            blk_idx, name_len = struct.unpack(">IB", car_bytes[pos : pos + 5])
            pos += 5
            vname = car_bytes[pos : pos + name_len].decode("utf-8", "replace")
            pos += name_len
            vars_map[vname] = blk_idx

        if "KEYFORMAT" not in vars_map or "RENDITIONS" not in vars_map:
            return None

        kf_off, kf_len = blocks[vars_map["KEYFORMAT"]]
        kf = car_bytes[kf_off : kf_off + kf_len]
        _, _, kf_cnt = struct.unpack("<4sII", kf[:12])
        kf_attrs = struct.unpack(f"<{kf_cnt}I", kf[12 : 12 + kf_cnt * 4])

        wanted = [p.replace(".png", "").lower() for p in icon_prefixes if p]
        target_ids: set[int] = set()
        fallback_ids: set[int] = set()
        if "FACETKEYS" in vars_map:
            for fk, fv in _read_bom_tree(car_bytes, blocks, vars_map["FACETKEYS"]):
                fname = fk.decode("utf-8", "replace").lower()
                if len(fv) < 6:
                    continue
                _, _, cnt = struct.unpack("<HHH", fv[:6])
                attrs = dict(struct.unpack("<HH", fv[6 + i * 4 : 10 + i * 4]) for i in range(cnt))
                ident = attrs.get(17)
                if ident is None:
                    continue
                if any(fname == w or fname.startswith(w) for w in wanted):
                    target_ids.add(ident)
                elif ("appicon" in fname or "icon" in fname) and not any(
                    bad in fname for bad in ("launch", "splash", "logo", "glyph", "/")
                ):
                    fallback_ids.add(ident)

        if not target_ids:
            target_ids = fallback_ids

        candidates: list[tuple[tuple[int, int, int, int], bytes]] = []
        for rk, rv in _read_bom_tree(car_bytes, blocks, vars_map["RENDITIONS"]):
            if len(rv) < 184 or rv[:4] != b"ISTC":
                continue
            _, _, w, h, _, pixfmt = struct.unpack("<IIIIII", rv[4:28])
            if struct.pack("<I", pixfmt) != b"BGRA" or w < 60 or h < 60 or w != h:
                continue
            layout = struct.unpack("<H", rv[36:38])[0]
            if layout == 1004:  # packed texture atlas
                continue
            rname = rv[40:168].split(b"\x00", 1)[0].decode("utf-8", "replace")
            rname_l = rname.lower()
            if rname_l.startswith("zzzzpackedasset"):
                continue

            key_vals = struct.unpack(f"<{len(rk) // 2}H", rk)
            key_dict = {
                kf_attrs[i]: key_vals[i]
                for i in range(min(len(kf_attrs), len(key_vals)))
                if key_vals[i] != 0
            }
            ident = key_dict.get(17)
            part = key_dict.get(2, 0)
            appearance = key_dict.get(7, 0)

            matches_target = 1 if (ident in target_ids or any(rname_l.startswith(w) for w in wanted)) else 0
            if target_ids and not matches_target and "icon" not in rname_l:
                continue
            is_default_look = 1 if (appearance == 0 and "dark" not in rname_l and "tinted" not in rname_l) else 0
            is_appicon_part = 1 if part == 220 else 0
            candidates.append(((matches_target, is_default_look, is_appicon_part, w), rv))

        for _, rv in sorted(candidates, key=lambda x: x[0], reverse=True):
            try:
                norm = _decode_csi_bgra(rv)
                if norm:
                    return norm
            except Exception:
                continue
    except Exception:
        return None
    return None


def extract_icon_from_ipa(zf: zipfile.ZipFile, app_dir: str, info: dict[str, Any]) -> bytes | None:
    """Find and normalize the highest-resolution icon PNG inside Payload/*.app/ (loose PNGs or Assets.car)."""
    names = zf.namelist()
    app_prefix = app_dir.rstrip("/") + "/"
    app_pngs = [n for n in names if n.startswith(app_prefix) and "/" not in n[len(app_prefix):] and n.lower().endswith(".png")]

    icon_prefixes: list[str] = []
    for key in ("CFBundleIcons", "CFBundleIcons~ipad"):
        primary = (info.get(key) or {}).get("CFBundlePrimaryIcon") or {}
        files = primary.get("CFBundleIconFiles") or []
        icon_prefixes.extend(str(f) for f in files)
        icon_name = primary.get("CFBundleIconName")
        if icon_name:
            icon_prefixes.append(str(icon_name))
    for f in info.get("CFBundleIconFiles") or []:
        icon_prefixes.append(str(f))
    if info.get("CFBundleIconFile"):
        icon_prefixes.append(str(info["CFBundleIconFile"]))

    matched: list[str] = []
    for p in icon_prefixes:
        p_clean = p.replace(".png", "").lower()
        for n in app_pngs:
            base = n[len(app_prefix):].lower()
            if base.startswith(p_clean) and n not in matched:
                matched.append(n)

    if not matched:
        for n in app_pngs:
            base = n[len(app_prefix):].lower()
            if any(k in base for k in ("appicon", "icon")) and not any(bad in base for bad in ("launch", "splash", "logo", "glyph")):
                matched.append(n)

    # Sort by file size descending (bigger PNG usually = higher resolution)
    # Prefer @3x / 60x60 / 76x76 / 1024 when close in size
    def score(path: str) -> tuple[int, int]:
        zinfo = zf.getinfo(path)
        base = path[len(app_prefix):].lower()
        pref = 0
        if "1024" in base or "512" in base:
            pref = 4
        elif "@3x" in base or "76x76@2x" in base or "83.5" in base:
            pref = 3
        elif "@2x" in base:
            pref = 2
        return (pref, zinfo.file_size)

    for candidate in sorted(matched, key=score, reverse=True):
        try:
            raw = zf.read(candidate)
            norm = normalize_icon_png(raw)
            if norm:
                return norm
        except Exception:
            continue

    car_path = f"{app_prefix}Assets.car"
    if car_path in names:
        return _extract_icon_from_assets_car(zf.read(car_path), icon_prefixes)

    return None


def inspect_ipa(ipa_path: Path) -> dict[str, Any]:
    """Read Info.plist, privacy descriptions, and best PNG icon from a local .ipa file."""
    with zipfile.ZipFile(ipa_path, "r") as zf:
        # Match Payload/<App>.app/Info.plist (shallowest path)
        candidates = [
            n for n in zf.namelist()
            if n.startswith("Payload/") and n.endswith(".app/Info.plist") and n.count("/") == 2
        ]
        if not candidates:
            raise ValueError("No Payload/*.app/Info.plist found inside IPA")
        plist_path = sorted(candidates, key=len)[0]
        app_dir = plist_path.rsplit("/", 1)[0]
        info = plistlib.loads(zf.read(plist_path))

        bundle_id = str(info.get("CFBundleIdentifier") or "").strip()
        short_ver = str(info.get("CFBundleShortVersionString") or "").strip()
        build_ver = str(info.get("CFBundleVersion") or "").strip()
        display_name = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or "").strip()
        min_os = str(info.get("MinimumOSVersion") or "").strip()

        privacy: dict[str, str] = {}
        for k, v in info.items():
            if isinstance(k, str) and k.startswith("NS") and k.endswith("UsageDescription") and isinstance(v, str) and v.strip():
                privacy[k] = v.strip()

        icon_png = extract_icon_from_ipa(zf, app_dir, info)

    return {
        "bundleIdentifier": bundle_id,
        "version": short_ver or build_ver or "1.0.0",
        "buildVersion": build_ver or None,
        "displayName": display_name,
        "minOSVersion": min_os or None,
        "privacy": privacy,
        "icon_png": icon_png,
    }


def save_icon_for_app(app_cfg: dict[str, Any], extracted_png: bytes | None, remote_icon_url: str | None) -> bool:
    """Save best icon into docs/icons/<id>.png. Priority: IPA icon -> remote URL -> fallback monogram."""
    dest = ICONS_DIR / f"{app_cfg['id']}.png"
    if extracted_png:
        dest.write_bytes(extracted_png)
        return True

    urls = [u for u in (remote_icon_url, app_cfg.get("icon_url")) if u]
    for u in urls:
        try:
            raw = http_get_bytes(u, timeout=20)
            norm = normalize_icon_png(raw)
            if norm:
                dest.write_bytes(norm)
                return True
        except Exception as e:
            print(f"    [icon] fallback URL failed ({u}): {e}")

    if not dest.exists():
        dest.write_bytes(generate_monogram_icon(app_cfg["name"], app_cfg.get("tintColor", "#4F46E5")))
    return False


def clean_markdown_notes(text: str | None, limit: int = 1200) -> str:
    if not text:
        return ""
    s = text.replace("\r\n", "\n").strip()
    if len(s) > limit:
        s = s[:limit].rstrip() + "..."
    return s


def guess_version_from_tag(tag: str) -> str:
    t = tag.strip()
    t = re.sub(r"^(?:builds/|release-|v)", "", t, flags=re.IGNORECASE)
    return t or tag


def iso_date(raw: str | None) -> str:
    if not raw:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def process_github_app(
    app_cfg: dict[str, Any],
    base_url: str,
    max_versions: int,
    cache: dict[str, Any],
) -> dict[str, Any]:
    repo = app_cfg["repo"]
    include_pre = bool(app_cfg.get("include_prereleases", False))
    allowed_exts = tuple(str(e).lower() for e in (app_cfg.get("extensions") or [".ipa"]))
    asset_re = re.compile(app_cfg.get("asset_regex", r"\.(?:ipa|tipa)$"), re.IGNORECASE)
    excl_re = re.compile(app_cfg["asset_exclude_regex"], re.IGNORECASE) if app_cfg.get("asset_exclude_regex") else None

    releases = gh_api_json(f"repos/{repo}/releases?per_page=15")
    if not isinstance(releases, list):
        raise ValueError(f"Unexpected GitHub releases response for {repo}")

    matched_releases: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for rel in releases:
        if rel.get("draft"):
            continue
        if rel.get("prerelease") and not include_pre:
            continue
        for asset in rel.get("assets") or []:
            aname = asset.get("name", "")
            if not aname.lower().endswith(allowed_exts):
                continue
            if not asset_re.search(aname):
                continue
            if excl_re and excl_re.search(aname):
                continue
            matched_releases.append((rel, asset))
            break

    # If strict non-prerelease filter found nothing, fall back to including prereleases
    if not matched_releases and not include_pre:
        for rel in releases:
            if rel.get("draft"):
                continue
            for asset in rel.get("assets") or []:
                aname = asset.get("name", "")
                if not aname.lower().endswith(allowed_exts):
                    continue
                if not asset_re.search(aname):
                    continue
                if excl_re and excl_re.search(aname):
                    continue
                matched_releases.append((rel, asset))
                break

    if not matched_releases:
        raise ValueError(f"No matching {'/'.join(allowed_exts)} release asset found in {repo}")

    latest_rel, latest_asset = matched_releases[0]
    dl_url = latest_asset["browser_download_url"]
    asset_size = int(latest_asset.get("size") or 0)
    asset_updated = str(latest_asset.get("updated_at") or latest_rel.get("published_at") or "")
    tag_name = str(latest_rel.get("tag_name") or "")
    cache_key = app_cfg["id"]
    icon_path = ICONS_DIR / f"{cache_key}.png"

    cached = cache.get(cache_key) or {}
    needs_inspect = (
        cached.get("downloadURL") != dl_url
        or cached.get("assetSize") != asset_size
        or cached.get("assetUpdated") != asset_updated
        or not cached.get("bundleIdentifier")
        or not icon_path.exists()
    )

    if needs_inspect:
        print(f"  [inspect] downloading {latest_asset['name']} ({asset_size / 1048576:.1f} MB)...")
        with tempfile.TemporaryDirectory() as tmp:
            ipa_file = Path(tmp) / "app.ipa"
            actual_size, sha256 = download_file(dl_url, ipa_file)
            meta = inspect_ipa(ipa_file)
            save_icon_for_app(app_cfg, meta.pop("icon_png", None), app_cfg.get("icon_url"))
            cached = {
                "downloadURL": dl_url,
                "assetSize": asset_size,
                "assetUpdated": asset_updated,
                "actualSize": actual_size,
                "sha256": sha256,
                "tag": tag_name,
                "bundleIdentifier": meta["bundleIdentifier"],
                "version": meta["version"],
                "buildVersion": meta["buildVersion"],
                "minOSVersion": meta["minOSVersion"],
                "privacy": meta["privacy"],
                "displayName": meta["displayName"],
                "history": cached.get("history", {}),
            }
            cache[cache_key] = cached
    else:
        print(f"  [cached] {cached['bundleIdentifier']} v{cached['version']} ({tag_name})")

    # Build versions list (latest first, keep historical versions already inspected or tagged)
    history: dict[str, Any] = cached.setdefault("history", {})
    latest_ver_obj: dict[str, Any] = {
        "version": cached["version"],
        "date": iso_date(latest_rel.get("published_at") or latest_rel.get("created_at")),
        "localizedDescription": clean_markdown_notes(latest_rel.get("body")) or f"Release {tag_name}",
        "downloadURL": dl_url,
        "size": cached.get("actualSize") or asset_size,
    }
    if cached.get("buildVersion"):
        latest_ver_obj["buildVersion"] = cached["buildVersion"]
    if cached.get("minOSVersion"):
        latest_ver_obj["minOSVersion"] = cached["minOSVersion"]
    if cached.get("sha256"):
        latest_ver_obj["sha256"] = cached["sha256"]

    history[dl_url] = {
        "version": cached["version"],
        "buildVersion": cached.get("buildVersion"),
        "minOSVersion": cached.get("minOSVersion"),
        "sha256": cached.get("sha256"),
        "size": latest_ver_obj["size"],
    }

    versions: list[dict[str, Any]] = [latest_ver_obj]
    seen_ver_keys = {(latest_ver_obj["version"], latest_ver_obj.get("buildVersion"))}
    for rel, asset in matched_releases[1:]:
        if len(versions) >= max_versions:
            break
        u = asset["browser_download_url"]
        h = history.get(u)
        if not h:
            # Skip uninspected older versions to avoid mismatched version numbers in SideStore
            continue
        vk = (h["version"], h.get("buildVersion"))
        if vk in seen_ver_keys:
            continue
        seen_ver_keys.add(vk)
        v_obj: dict[str, Any] = {
            "version": h["version"],
            "date": iso_date(rel.get("published_at") or rel.get("created_at")),
            "localizedDescription": clean_markdown_notes(rel.get("body")) or f"Release {rel.get('tag_name', '')}",
            "downloadURL": u,
            "size": h.get("size") or int(asset.get("size") or 0),
        }
        if h.get("buildVersion"):
            v_obj["buildVersion"] = h["buildVersion"]
        if h.get("minOSVersion"):
            v_obj["minOSVersion"] = h["minOSVersion"]
        if h.get("sha256"):
            v_obj["sha256"] = h["sha256"]
        versions.append(v_obj)

    app_entry: dict[str, Any] = {
        "name": app_cfg["name"],
        "bundleIdentifier": cached["bundleIdentifier"],
        "developerName": app_cfg.get("developer") or repo.split("/")[0],
        "subtitle": app_cfg.get("subtitle", ""),
        "localizedDescription": app_cfg.get("description") or app_cfg.get("subtitle", ""),
        "iconURL": f"{base_url}/icons/{app_cfg['id']}.png",
        "tintColor": app_cfg.get("tintColor", "#4F46E5"),
        "category": app_cfg.get("category", "other"),
        "versions": versions,
        "appPermissions": {
            "entitlements": [],
            "privacy": cached.get("privacy") or {},
        },
        "screenshotURLs": [],
    }
    return app_entry


def process_altstore_json_app(
    app_cfg: dict[str, Any],
    base_url: str,
    max_versions: int,
    cache: dict[str, Any],
) -> dict[str, Any]:
    urls = [app_cfg["url"]] + list(app_cfg.get("fallback_urls") or [])
    ua = app_cfg.get("user_agent") or "AltStore/1.7"
    data = None
    used_url = None
    last_err = None
    for u in urls:
        try:
            data = http_get_json(u, headers={"User-Agent": ua}, timeout=25)
            if isinstance(data, dict) and data.get("apps"):
                used_url = u
                break
        except Exception as e:
            last_err = e
    if not data:
        raise ValueError(f"Failed fetching AltStore JSON for {app_cfg['name']}: {last_err}")

    apps = data.get("apps") or []
    match = None
    if app_cfg.get("match_bundle_id"):
        for a in apps:
            if a.get("bundleIdentifier") == app_cfg["match_bundle_id"]:
                match = a
                break
    if not match and app_cfg.get("match_name"):
        target = app_cfg["match_name"].lower()
        for a in apps:
            if str(a.get("name", "")).lower() == target:
                match = a
                break
    if not match and app_cfg.get("match_name_fallback"):
        target = app_cfg["match_name_fallback"].lower()
        for a in apps:
            if target in str(a.get("name", "")).lower():
                match = a
                break
    if not match:
        raise ValueError(f"App not found in {used_url} for {app_cfg['name']}")

    vs = list(match.get("versions") or [])
    if not vs:
        raise ValueError(f"No versions found in {used_url} for {app_cfg['name']}")
    latest_v = vs[0]
    dl_url = latest_v["downloadURL"]
    cache_key = app_cfg["id"]
    icon_path = ICONS_DIR / f"{cache_key}.png"
    cached = cache.get(cache_key) or {}

    needs_inspect = (
        cached.get("downloadURL") != dl_url
        or not cached.get("bundleIdentifier")
        or not icon_path.exists()
    )

    if needs_inspect:
        # Try inspecting the IPA for accurate Info.plist + icon; fall back to upstream JSON fields
        extracted_png = None
        meta: dict[str, Any] | None = None
        actual_size = int(latest_v.get("size") or 0)
        sha256 = (latest_v.get("hash") or {}).get("sha256") or latest_v.get("sha256")
        try:
            print(f"  [inspect] downloading from feed ({dl_url.rsplit('/', 1)[-1]})...")
            with tempfile.TemporaryDirectory() as tmp:
                ipa_file = Path(tmp) / "app.ipa"
                actual_size, sha256 = download_file(dl_url, ipa_file)
                meta = inspect_ipa(ipa_file)
                extracted_png = meta.pop("icon_png", None)
        except Exception as e:
            print(f"  [warn] IPA inspect failed for {app_cfg['name']}, using upstream JSON metadata: {e}")

        save_icon_for_app(app_cfg, extracted_png, match.get("iconURL") or app_cfg.get("icon_url"))
        cached = {
            "downloadURL": dl_url,
            "actualSize": actual_size,
            "sha256": sha256,
            "bundleIdentifier": (meta["bundleIdentifier"] if meta and meta["bundleIdentifier"] else match.get("bundleIdentifier")),
            "version": (meta["version"] if meta else latest_v.get("version")),
            "buildVersion": (meta["buildVersion"] if meta else latest_v.get("buildVersion")),
            "minOSVersion": (meta["minOSVersion"] if meta else latest_v.get("minOSVersion")),
            "privacy": (meta["privacy"] if meta else ((match.get("appPermissions") or {}).get("privacy") or {})),
        }
        cache[cache_key] = cached
    else:
        print(f"  [cached] {cached['bundleIdentifier']} v{cached['version']} (feed)")

    versions: list[dict[str, Any]] = []
    for idx, v in enumerate(vs[:max_versions]):
        v_obj: dict[str, Any] = {
            "version": cached["version"] if idx == 0 else v.get("version", ""),
            "date": iso_date(v.get("date")),
            "localizedDescription": clean_markdown_notes(v.get("localizedDescription")),
            "downloadURL": v["downloadURL"],
            "size": (cached.get("actualSize") if idx == 0 else int(v.get("size") or 0)) or int(v.get("size") or 0),
        }
        bv = cached.get("buildVersion") if idx == 0 else v.get("buildVersion")
        if bv:
            v_obj["buildVersion"] = str(bv)
        mos = cached.get("minOSVersion") if idx == 0 else v.get("minOSVersion")
        if mos:
            v_obj["minOSVersion"] = str(mos)
        sha = cached.get("sha256") if idx == 0 else ((v.get("hash") or {}).get("sha256") or v.get("sha256"))
        if sha:
            v_obj["sha256"] = sha
        versions.append(v_obj)

    upstream_perms = match.get("appPermissions") or {}
    return {
        "name": app_cfg["name"],
        "bundleIdentifier": cached["bundleIdentifier"],
        "developerName": app_cfg.get("developer") or match.get("developerName") or "",
        "subtitle": app_cfg.get("subtitle") or match.get("subtitle") or "",
        "localizedDescription": app_cfg.get("description") or clean_markdown_notes(match.get("localizedDescription"), 2000),
        "iconURL": f"{base_url}/icons/{app_cfg['id']}.png",
        "tintColor": app_cfg.get("tintColor") or match.get("tintColor") or "#4F46E5",
        "category": app_cfg.get("category") or match.get("category") or "other",
        "versions": versions,
        "appPermissions": {
            "entitlements": upstream_perms.get("entitlements") or [],
            "privacy": cached.get("privacy") or upstream_perms.get("privacy") or {},
        },
        "screenshotURLs": [u for u in (match.get("screenshotURLs") or []) if isinstance(u, str) and u.startswith("http")][:5],
    }


def generate_source_icon(dest: Path) -> None:
    if dest.exists():
        return
    size = 512
    img = Image.new("RGBA", (size, size), (15, 23, 42, 255))
    draw = ImageDraw.Draw(img)
    for y in range(size):
        t = y / size
        r = int(79 + (14 - 79) * t)
        g = int(70 + (165 - 70) * t)
        b = int(229 + (233 - 229) * t)
        draw.line([(0, y), (size, y)], fill=(r, g, b, 255))
    # Simple crisp cube / box symbol
    pad = 128
    draw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=56, outline=(255, 255, 255, 235), width=20)
    cx = size // 2
    draw.line([(cx, pad + 56), (cx, size - pad - 88)], fill=(255, 255, 255, 235), width=20)
    draw.polygon([(cx - 46, size - pad - 102), (cx + 46, size - pad - 102), (cx, size - pad - 48)], fill=(255, 255, 255, 235))
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    dest.write_bytes(out.getvalue())


def render_index_html(
    sidestore_source: dict[str, Any],
    trollstore_source: dict[str, Any],
    updated_iso: str,
    base_url: str,
    raw_source_url: str,
) -> str:
    source_url = f"{base_url}/source.json"
    trollstore_url = f"{base_url}/trollstore.json"
    enc_url = urllib.parse.quote(source_url, safe="")
    sidestore_link = f"sidestore://source?url={enc_url}"
    altstore_link = f"altstore://source?url={enc_url}"
    feather_link = f"feather://source/{source_url}"
    apps = trollstore_source.get("apps") or []
    sidestore_count = len(sidestore_source.get("apps") or [])
    trollstore_count = len(apps)
    updated_display = updated_iso.replace("T", " ").replace("Z", " UTC")

    cards_html = []
    for a in apps:
        vs = a.get("versions") or [{}]
        v0 = vs[0]
        ver = html.escape(str(v0.get("version") or "—"))
        date_str = html.escape(str(v0.get("date") or "")[:10])
        dl_raw = str(v0.get("downloadURL") or "#")
        dl = html.escape(dl_raw)
        is_tipa = dl_raw.lower().endswith(".tipa")
        ext_badge = '<span class="tipa-badge">TIPA</span>' if is_tipa else ""
        size_mb = f"{(v0.get('size') or 0) / 1048576:.1f} MB" if v0.get("size") else ""
        icon_rel = f"icons/{html.escape(str(a.get('iconURL', '')).rsplit('/', 1)[-1])}"
        name = html.escape(str(a.get("name") or ""))
        sub = html.escape(str(a.get("subtitle") or ""))
        bid = html.escape(str(a.get("bundleIdentifier") or ""))
        cat = html.escape(str(a.get("category") or "other"))
        dev = html.escape(str(a.get("developerName") or ""))
        search_blob = html.escape(f"{a.get('name', '')} {a.get('subtitle', '')} {a.get('bundleIdentifier', '')} {a.get('developerName', '')} {cat} {'tipa trollstore trollstore lite' if is_tipa else 'ipa sidestore trollstore lite'}".lower())
        ts_install = html.escape(f"apple-magnifier://install?url={urllib.parse.quote(dl_raw, safe='')}")
        dl_label = "下载 TIPA" if is_tipa else "下载 IPA"
        actions_html = f'<div class="actions"><a class="dl ts" href="{ts_install}">TrollStore 安装</a><a class="dl" href="{dl}" target="_blank" rel="noopener">{dl_label}</a></div>'
        cards_html.append(f"""
        <article class="card" data-search="{search_blob}">
          <div class="card-top">
            <img src="{icon_rel}" alt="{name}" loading="lazy" width="56" height="56">
            <div class="card-meta">
              <h3>{name} {ext_badge}</h3>
              <p class="dev">{dev}</p>
            </div>
            <span class="badge">v{ver}</span>
          </div>
          <p class="sub">{sub}</p>
          <div class="card-foot">
            <span class="info">{date_str}{' · ' + size_mb if size_mb else ''}</span>
            {actions_html}
          </div>
          <div class="bid">{bid}</div>
        </article>""")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(sidestore_source['name'])}</title>
  <link rel="icon" href="icons/source-icon.png">
  <style>
    :root {{
      --bg: #0b1020; --surface: #131b31; --surface2: #1a2440;
      --border: #263252; --text: #eef2ff; --muted: #94a3b8;
      --accent: #6366f1; --accent2: #0ea5e9; --amber: #f59e0b;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
      background: radial-gradient(circle at top, #172042 0%, var(--bg) 52%);
      color: var(--text); min-height: 100vh; padding: 32px 18px 64px;
    }}
    .wrap {{ max-width: 1120px; margin: 0 auto; }}
    header {{ text-align: center; margin-bottom: 28px; }}
    .logo {{ width: 72px; height: 72px; border-radius: 18px; box-shadow: 0 12px 32px rgba(99,102,241,.35); }}
    h1 {{ margin: 14px 0 8px; font-size: clamp(1.6rem, 3vw, 2.3rem); letter-spacing: -.02em; }}
    .lead {{ margin: 0 auto; max-width: 680px; color: var(--muted); font-size: .96rem; line-height: 1.55; }}
    .stats {{ margin-top: 12px; font-size: .82rem; color: #cbd5e1; opacity: .9; }}
    .btns {{ display: flex; flex-wrap: wrap; gap: 10px; justify-content: center; margin: 22px 0 16px; }}
    .btn {{
      display: inline-flex; align-items: center; gap: 8px; padding: 10px 18px;
      border-radius: 12px; text-decoration: none; font-weight: 600; font-size: .9rem;
      border: 1px solid var(--border); color: var(--text); background: var(--surface);
      cursor: pointer; transition: transform .12s, background .12s, border-color .12s;
    }}
    .btn:hover {{ transform: translateY(-1px); border-color: var(--accent); }}
    .btn.primary {{ background: linear-gradient(135deg, var(--accent), var(--accent2)); border-color: transparent; color: #fff; }}
    .btn.amber {{ border-color: rgba(245,158,11,.45); color: #fde68a; background: rgba(245,158,11,.12); }}
    .url-box {{
      max-width: 760px; margin: 0 auto 10px; background: var(--surface);
      border: 1px solid var(--border); border-radius: 12px; padding: 10px 14px;
      display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
    }}
    .url-label {{ font-size: .75rem; font-weight: 600; color: #94a3b8; white-space: nowrap; }}
    .url-box code {{ flex: 1; min-width: 200px; font-size: .83rem; color: #c7d2fe; word-break: break-all; text-align: left; }}
    .tip {{ max-width: 760px; margin: 14px auto 26px; color: var(--muted); font-size: .82rem; text-align: center; line-height: 1.55; }}
    .tip a {{ color: #93c5fd; }}
    .search-wrap {{ max-width: 460px; margin: 0 auto 22px; }}
    .search {{
      width: 100%; padding: 11px 16px; border-radius: 12px; border: 1px solid var(--border);
      background: var(--surface); color: var(--text); font-size: .92rem; outline: none;
    }}
    .search:focus {{ border-color: var(--accent); }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(295px, 1fr)); gap: 14px; }}
    .card {{
      background: var(--surface); border: 1px solid var(--border); border-radius: 16px;
      padding: 15px; display: flex; flex-direction: column; gap: 9px;
      transition: border-color .15s, background .15s;
    }}
    .card:hover {{ border-color: #3b4b75; background: var(--surface2); }}
    .card-top {{ display: flex; align-items: center; gap: 12px; }}
    .card-top img {{ border-radius: 13px; background: #0f172a; flex-shrink: 0; object-fit: cover; }}
    .card-meta {{ flex: 1; min-width: 0; }}
    .card-meta h3 {{ margin: 0; font-size: .98rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; display: flex; align-items: center; gap: 6px; }}
    .dev {{ margin: 2px 0 0; font-size: .78rem; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
    .badge {{
      font-size: .75rem; font-weight: 600; color: #c7d2fe; background: rgba(99,102,241,.18);
      border: 1px solid rgba(99,102,241,.35); padding: 3px 8px; border-radius: 999px; white-space: nowrap;
    }}
    .tipa-badge {{
      font-size: .64rem; font-weight: 700; color: #fde68a; background: rgba(245,158,11,.18);
      border: 1px solid rgba(245,158,11,.4); padding: 1px 5px; border-radius: 5px; flex-shrink: 0;
    }}
    .sub {{ margin: 0; font-size: .83rem; color: #cbd5e1; line-height: 1.4; min-height: 2.3em; }}
    .card-foot {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: auto; flex-wrap: wrap; }}
    .info {{ font-size: .76rem; color: var(--muted); }}
    .actions {{ display: flex; gap: 6px; align-items: center; }}
    .dl {{
      font-size: .76rem; font-weight: 600; color: #fff; text-decoration: none;
      background: #1e293b; border: 1px solid #334155; padding: 5px 9px; border-radius: 8px; white-space: nowrap;
    }}
    .dl:hover {{ background: var(--accent); border-color: var(--accent); }}
    .dl.ts {{ background: rgba(245,158,11,.2); border-color: rgba(245,158,11,.5); color: #fde68a; }}
    .dl.ts:hover {{ background: var(--amber); border-color: var(--amber); color: #0b1020; }}
    .bid {{ font-size: .7rem; color: #64748b; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
    footer {{ text-align: center; margin-top: 38px; color: #64748b; font-size: .8rem; }}
    footer a {{ color: #94a3b8; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <img class="logo" src="icons/source-icon.png" alt="Source Icon">
      <h1>{html.escape(sidestore_source['name'])}</h1>
      <p class="lead">{html.escape(sidestore_source['description'])}</p>
      <p class="stats">SideStore 源：<strong>{sidestore_count}</strong> 个 IPA · TrollStore 源：<strong>{trollstore_count}</strong> 个（含 TIPA）· 每 6 小时自动同步 · 最近更新：{html.escape(updated_display)}</p>
      <div class="btns">
        <a class="btn primary" href="{html.escape(sidestore_link)}">添加到 SideStore</a>
        <a class="btn" href="{html.escape(altstore_link)}">添加到 AltStore</a>
        <a class="btn" href="{html.escape(feather_link)}">添加到 Feather</a>
        <button class="btn" id="copyBtn" type="button">复制主源链接</button>
        <button class="btn amber" id="copyTsBtn" type="button">复制 TrollStore 源</button>
      </div>
      <div class="url-box">
        <span class="url-label">SideStore / IPA</span>
        <code id="srcUrl">{html.escape(source_url)}</code>
      </div>
      <div class="url-box">
        <span class="url-label">TrollStore / TIPA</span>
        <code id="tsUrl">{html.escape(trollstore_url)}</code>
      </div>
      <p class="tip">
        <strong>SideStore + LiveContainer</strong> 使用 <code>source.json</code>（纯 IPA，{sidestore_count} 个）。<br>
        <strong>TrollStore / TrollStore Lite / TrollApps</strong> 使用 <code>trollstore.json</code>（含 Reynard 等 TIPA），或在下方任意应用卡片直接点「TrollStore 安装」跳转安装（兼容 TrollStore / TrollStore Lite，需在设置中开启 <em>URL Scheme Enabled</em>）。<br>
        备用 Raw 地址：<a href="{html.escape(raw_source_url)}" target="_blank" rel="noopener">{html.escape(raw_source_url)}</a>
      </p>
    </header>
    <div class="search-wrap">
      <input class="search" id="search" type="search" placeholder="搜索应用名称、包名、tipa 或分类…">
    </div>
    <section class="grid" id="grid">
      {"".join(cards_html)}
    </section>
    <footer>
      所有 IPA / TIPA 均直链原项目 Release / 官方源，本仓库不托管任何安装包文件。
    </footer>
  </div>
  <script>
    function bindCopy(btnId, elId, defaultText) {{
      const btn = document.getElementById(btnId);
      const val = document.getElementById(elId).textContent.trim();
      btn.addEventListener('click', async () => {{
        try {{
          await navigator.clipboard.writeText(val);
          btn.textContent = '已复制 ✓';
          setTimeout(() => btn.textContent = defaultText, 1600);
        }} catch (e) {{
          prompt('请手动复制源链接：', val);
        }}
      }});
    }}
    bindCopy('copyBtn', 'srcUrl', '复制主源链接');
    bindCopy('copyTsBtn', 'tsUrl', '复制 TrollStore 源');
    const input = document.getElementById('search');
    const cards = Array.from(document.querySelectorAll('.card'));
    input.addEventListener('input', () => {{
      const q = input.value.trim().toLowerCase();
      cards.forEach(c => {{
        c.style.display = !q || c.dataset.search.includes(q) ? '' : 'none';
      }});
    }});
  </script>
</body>
</html>
"""


def main() -> int:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    src_cfg = cfg["source"]
    base_url = src_cfg["baseURL"].rstrip("/")
    max_versions = int(src_cfg.get("maxVersionsPerApp", 5))
    raw_source_url = f"https://raw.githubusercontent.com/Leormox/ipa-source/main/docs/source.json"

    cache: dict[str, Any] = {}
    if CACHE_PATH.exists():
        try:
            cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    prev_apps_by_name: dict[str, dict[str, Any]] = {}
    for prev_path in (SOURCE_JSON_PATH, TROLLSTORE_JSON_PATH):
        if prev_path.exists():
            try:
                prev_src = json.loads(prev_path.read_text(encoding="utf-8"))
                for a in prev_src.get("apps") or []:
                    if a.get("name") and a["name"] not in prev_apps_by_name:
                        prev_apps_by_name[a["name"]] = a
            except Exception:
                pass

    generate_source_icon(ICONS_DIR / "source-icon.png")

    sidestore_apps: list[dict[str, Any]] = []
    trollstore_apps: list[dict[str, Any]] = []
    seen_sidestore_bids: set[str] = set()
    seen_trollstore_bids: set[str] = set()
    sidestore_featured: list[str] = []
    trollstore_featured: list[str] = []
    featured_ids = set(src_cfg.get("featuredIds") or [])
    errors: list[str] = []

    for app_cfg in cfg["apps"]:
        label = app_cfg["name"]
        targets = [str(t).lower() for t in (app_cfg.get("targets") or ["sidestore", "trollstore"])]
        print(f"==> [{app_cfg['id']}] {label} (targets={','.join(targets)})")
        entry: dict[str, Any] | None = None
        try:
            if app_cfg["type"] == "github":
                entry = process_github_app(app_cfg, base_url, max_versions, cache)
            elif app_cfg["type"] == "altstore_json":
                entry = process_altstore_json_app(app_cfg, base_url, max_versions, cache)
            else:
                raise ValueError(f"Unknown type: {app_cfg['type']}")
        except Exception as e:
            msg = f"{label}: {e}"
            print(f"  [ERROR] {msg}")
            errors.append(msg)
            # Fault isolation: preserve previous entry if available
            fallback = prev_apps_by_name.get(label)
            if fallback:
                print(f"  [fallback] keeping previous entry for {label}")
                entry = fallback

        if not entry:
            continue

        bid = entry.get("bundleIdentifier", "").strip()
        if not bid:
            print(f"  [SKIP] {label} has empty bundleIdentifier")
            errors.append(f"{label}: empty bundleIdentifier")
            continue

        if "sidestore" in targets:
            if bid in seen_sidestore_bids:
                print(f"  [WARN] duplicate bundleIdentifier {bid} for {label} in sidestore — skipping")
                errors.append(f"{label}: duplicate bundleIdentifier {bid} (sidestore)")
            else:
                seen_sidestore_bids.add(bid)
                sidestore_apps.append(entry)
                if app_cfg["id"] in featured_ids:
                    sidestore_featured.append(bid)

        if "trollstore" in targets:
            if bid in seen_trollstore_bids:
                print(f"  [WARN] duplicate bundleIdentifier {bid} for {label} in trollstore — skipping")
                errors.append(f"{label}: duplicate bundleIdentifier {bid} (trollstore)")
            else:
                seen_trollstore_bids.add(bid)
                trollstore_apps.append(entry)
                if app_cfg["id"] in featured_ids:
                    trollstore_featured.append(bid)

    updated_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def build_source_obj(name: str, identifier: str, subtitle: str, apps_list: list[dict[str, Any]], featured_list: list[str]) -> dict[str, Any]:
        return {
            "name": name,
            "identifier": identifier,
            "subtitle": subtitle,
            "description": src_cfg["description"],
            "iconURL": f"{base_url}/icons/source-icon.png",
            "website": src_cfg["website"],
            "tintColor": src_cfg.get("tintColor", "#4F46E5"),
            "nsfw": bool(src_cfg.get("nsfw", False)),
            "featuredApps": featured_list,
            "apps": apps_list,
            "news": [
                {
                    "title": f"自动同步完成 ({len(apps_list)} 个应用)",
                    "identifier": "auto-sync-status",
                    "caption": f"最后检查时间：{updated_iso[:10]} · 每 6 小时自动更新",
                    "date": updated_iso,
                    "tintColor": src_cfg.get("tintColor", "#4F46E5"),
                    "notify": False,
                }
            ],
        }

    sidestore_obj = build_source_obj(
        src_cfg["name"],
        src_cfg["identifier"],
        src_cfg["subtitle"],
        sidestore_apps,
        sidestore_featured,
    )
    trollstore_obj = build_source_obj(
        f"{src_cfg['name']} (TrollStore)",
        f"{src_cfg['identifier']}.trollstore",
        "All IPAs plus TrollStore / TrollStore Lite .tipa builds",
        trollstore_apps,
        trollstore_featured,
    )

    rendered_main = json.dumps(sidestore_obj, ensure_ascii=False, indent=2) + "\n"
    rendered_ts = json.dumps(trollstore_obj, ensure_ascii=False, indent=2) + "\n"
    SOURCE_JSON_PATH.write_text(rendered_main, encoding="utf-8")
    ROOT_APPS_JSON_PATH.write_text(rendered_main, encoding="utf-8")
    TROLLSTORE_JSON_PATH.write_text(rendered_ts, encoding="utf-8")
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    INDEX_HTML_PATH.write_text(
        render_index_html(sidestore_obj, trollstore_obj, updated_iso, base_url, raw_source_url),
        encoding="utf-8",
    )

    print("\n=== SUMMARY ===")
    print(f"SideStore (source.json): {len(sidestore_apps)} apps | TrollStore (trollstore.json): {len(trollstore_apps)} apps | Total configured: {len(cfg['apps'])}")
    if errors:
        print(f"Warnings/errors ({len(errors)}):")
        for e in errors:
            print(f"  - {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
