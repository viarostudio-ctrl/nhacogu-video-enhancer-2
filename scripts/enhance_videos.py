#!/usr/bin/env python3
"""
Enhance Shopee product videos to 1080p H.264 using FFmpeg on GitHub Actions,
publish them to GitHub Pages (gh-pages branch), and update the Google Sheet
via the Apps Script VideoEnhancerBridge Web App.

Subcommands:
  prepare   - Fetch pending queue, prune published HD files, enhance videos to ./public
  finalize  - Verify GitHub Pages URLs return HTTP 200/206 video/mp4, then POST updates
"""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

PUBLIC_DIR = pathlib.Path(os.environ.get("PUBLIC_DIR", "public"))
MANIFEST_PATH = pathlib.Path(os.environ.get("MANIFEST_PATH", "enhanced_manifest.json"))
MAX_FILE_SIZE_BYTES = 38 * 1024 * 1024  # 38 MB soft cap per video
MAX_PUBLIC_DIR_BYTES = 850 * 1024 * 1024  # 850 MB safety cap (GitHub Pages limit is 1 GB)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def log(msg: str) -> None:
    print(f"[enhancer] {msg}", flush=True)


def set_github_output(key: str, value: str) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")
    log(f"output {key}={value}")


def get_pages_base_url() -> str:
    explicit = os.environ.get("PAGES_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" not in repo:
        raise RuntimeError("GITHUB_REPOSITORY or PAGES_BASE_URL must be set")
    owner, repo_name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{repo_name}"


def http_get_json(url: str, timeout: int = 45) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Expected JSON from bridge GET, got: {raw[:240]}") from exc


def http_post_json(url: str, payload: dict, timeout: int = 45) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Expected JSON from bridge POST, got: {raw[:240]}") from exc


def download_file(url: str, dest: pathlib.Path, retries: int = 2) -> None:
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Referer": "https://shopee.vn/",
                    "Accept": "*/*",
                },
            )
            with urllib.request.urlopen(req, timeout=90) as resp, open(dest, "wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            if dest.stat().st_size < 1024:
                raise RuntimeError(f"Downloaded file too small ({dest.stat().st_size} bytes)")
            return
        except Exception as exc:
            last_err = exc
            log(f"Download attempt {attempt + 1} failed for {url}: {exc}")
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Failed to download {url}: {last_err}")


def probe_video(path: pathlib.Path) -> dict:
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "stream=codec_type,width,height",
        "-show_entries", "format=duration",
        "-of", "json",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    width, height = 0, 0
    has_audio = False
    for s in streams:
        if s.get("codec_type") == "video" and not width:
            width = int(s.get("width") or 0)
            height = int(s.get("height") or 0)
        elif s.get("codec_type") == "audio":
            has_audio = True
    duration = float(data.get("format", {}).get("duration") or 0.0)
    if width <= 0 or height <= 0:
        raise RuntimeError(f"Invalid video dimensions from ffprobe: {width}x{height}")
    return {"width": width, "height": height, "duration": duration, "has_audio": has_audio}


def ffmpeg_has_filter(filter_name: str) -> bool:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, check=False)
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == filter_name:
            return True
    return False


def compute_scale_expr(width: int, height: int) -> str:
    if height > width:
        # Vertical / Reels
        return "trunc(iw/2)*2:trunc(ih/2)*2" if width >= 1080 else "1080:-2"
    if width == height:
        # Square
        return "trunc(iw/2)*2:trunc(ih/2)*2" if width >= 1080 else "1080:1080"
    # Horizontal
    return "trunc(iw/2)*2:trunc(ih/2)*2" if height >= 1080 else "-2:1080"


def encode_enhanced(
    src: pathlib.Path,
    dest: pathlib.Path,
    info: dict,
    use_deblock: bool,
    crf: int,
    maxrate: str,
    bufsize: str,
) -> None:
    scale_expr = compute_scale_expr(info["width"], info["height"])
    filters = []
    if use_deblock:
        filters.append("deblock=filter=weak:block=4")
    filters.extend([
        "hqdn3d=1.2:1.2:3.0:3.0",
        f"scale={scale_expr}:flags=lanczos+accurate_rnd+full_chroma_int",
        "unsharp=5:5:0.75:5:5:0.0",
        "eq=contrast=1.04:saturation=1.08:brightness=0.01",
    ])
    vf = ",".join(filters)

    cmd = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel", "warning",
        "-i", str(src),
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", "slow",
        "-profile:v", "high",
        "-level", "4.1",
        "-pix_fmt", "yuv420p",
        "-crf", str(crf),
        "-maxrate", maxrate,
        "-bufsize", bufsize,
        "-x264-params", "aq-mode=3:deblock=-1,-1",
        "-r", "30",
        "-movflags", "+faststart",
    ]
    if info["has_audio"]:
        cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
    else:
        cmd.append("-an")
    cmd.append(str(dest))

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg failed (code {proc.returncode}): {proc.stderr[-500:]}")


def write_pages_static_files(pages_dir: pathlib.Path) -> bool:
    changed = False
    nojekyll = pages_dir / ".nojekyll"
    if not nojekyll.exists():
        nojekyll.write_text("", encoding="utf-8")
        changed = True

    index_html = pages_dir / "index.html"
    content = (
        "<!doctype html><html lang='vi'><head><meta charset='utf-8'>"
        "<title>Nha Co Gu Video CDN</title></head>"
        "<body><h1>Nha Co Gu - Enhanced Video CDN</h1>"
        "<p>Automated 1080p FFmpeg media hosting for scheduled posts.</p>"
        "</body></html>\n"
    )
    if not index_html.exists() or index_html.read_text(encoding="utf-8") != content:
        index_html.write_text(content, encoding="utf-8")
        changed = True
    return changed


def cmd_prepare() -> None:
    bridge_url = os.environ["BRIDGE_URL"].strip()
    bridge_secret = os.environ["BRIDGE_SECRET"].strip()
    batch_size = int(os.environ.get("BATCH_SIZE", "10").strip() or "10")
    pages_base_url = get_pages_base_url()

    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    changed = write_pages_static_files(PUBLIC_DIR)

    query = urllib.parse.urlencode({"action": "pending", "limit": batch_size, "secret": bridge_secret})
    sep = "&" if "?" in bridge_url else "?"
    resp = http_get_json(f"{bridge_url}{sep}{query}")
    if not resp.get("ok"):
        raise RuntimeError(f"Bridge GET returned error: {resp}")

    pending = resp.get("pending", [])
    active_ids = set(str(x).strip() for x in resp.get("activeIds", []) if str(x).strip())
    log(f"Bridge returned {len(pending)} pending videos (total available={resp.get('totalPendingAvailable')}), activeIds={len(active_ids)}")

    # Prune published / obsolete *_hd.mp4 files to keep gh-pages small
    for mp4 in sorted(PUBLIC_DIR.glob("*_hd.mp4")):
        ma_bai = mp4.name[:-len("_hd.mp4")]
        if ma_bai not in active_ids:
            log(f"Pruning obsolete file: {mp4.name}")
            mp4.unlink()
            changed = True

    use_deblock = ffmpeg_has_filter("deblock")
    log(f"FFmpeg deblock filter available: {use_deblock}")

    manifest = []
    errors = []
    storage_cap_reached = False

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = pathlib.Path(tmp)
        for item in pending:
            current_dir_bytes = sum(p.stat().st_size for p in PUBLIC_DIR.glob("*_hd.mp4"))
            if current_dir_bytes >= MAX_PUBLIC_DIR_BYTES:
                log(
                    f"Reached safe GitHub Pages storage cap ({current_dir_bytes / (1024 * 1024):.1f}MB >= 850MB); "
                    "remaining videos will auto-process nightly as posted videos are pruned"
                )
                storage_cap_reached = True
                break

            row_number = item["rowNumber"]
            ma_bai = str(item["maBai"]).strip()
            orig_url = str(item["videoUrl"]).strip()
            safe_id = "".join(c for c in ma_bai if c.isalnum() or c in ("-", "_"))
            out_name = f"{safe_id}_hd.mp4"
            out_path = PUBLIC_DIR / out_name
            raw_path = tmp_dir / f"{safe_id}_raw.mp4"

            log(f"--- Processing {ma_bai} (row {row_number}) ---")
            try:
                download_file(orig_url, raw_path)
                in_size_mb = raw_path.stat().st_size / (1024 * 1024)
                in_info = probe_video(raw_path)
                log(f"{ma_bai} input: {in_info['width']}x{in_info['height']}, {in_info['duration']:.1f}s, audio={in_info['has_audio']}, {in_size_mb:.2f}MB")

                encode_enhanced(raw_path, out_path, in_info, use_deblock, crf=18, maxrate="6M", bufsize="12M")
                if out_path.stat().st_size > MAX_FILE_SIZE_BYTES:
                    log(f"{ma_bai} output > 38MB ({out_path.stat().st_size / (1024 * 1024):.1f}MB), re-encoding with CRF 20 / 4.5M...")
                    encode_enhanced(raw_path, out_path, in_info, use_deblock, crf=20, maxrate="4.5M", bufsize="9M")

                out_info = probe_video(out_path)
                out_size_mb = out_path.stat().st_size / (1024 * 1024)
                stats = f"{in_info['width']}x{in_info['height']}->{out_info['width']}x{out_info['height']}, {out_size_mb:.1f}MB"
                enhanced_url = f"{pages_base_url}/{out_name}"
                log(f"{ma_bai} DONE: {stats} -> {enhanced_url}")

                manifest.append({
                    "rowNumber": row_number,
                    "maBai": ma_bai,
                    "originalVideoUrl": orig_url,
                    "enhancedVideoUrl": enhanced_url,
                    "stats": stats,
                })
                changed = True
            except Exception as exc:
                log(f"{ma_bai} ERROR: {exc}")
                errors.append({"maBai": ma_bai, "error": str(exc)})
            finally:
                if raw_path.exists():
                    raw_path.unlink()

    total_dir_mb = sum(p.stat().st_size for p in PUBLIC_DIR.glob("*_hd.mp4")) / (1024 * 1024)
    total_files = len(list(PUBLIC_DIR.glob("*_hd.mp4")))
    log(f"Public dir total: {total_files} files, {total_dir_mb:.1f}MB (cap=850MB)")

    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    set_github_output("changed", "true" if changed else "false")
    set_github_output("enhanced_count", str(len(manifest)))
    set_github_output("storage_cap_reached", "true" if storage_cap_reached else "false")

    if pending and not manifest and errors:
        raise RuntimeError(f"All {len(errors)} pending videos failed to enhance: {errors}")


def wait_url_live(url: str, max_wait_sec: int = 180, interval_sec: int = 10) -> tuple[int, str]:
    deadline = time.time() + max_wait_sec
    last_status = 0
    last_ct = ""
    while time.time() < deadline:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                last_status = resp.status
                last_ct = resp.headers.get("Content-Type", "")
                if last_status in (200, 206) and "video/mp4" in last_ct.lower():
                    return last_status, last_ct
                log(f"Waiting for {url}: HTTP {last_status}, Content-Type={last_ct}")
        except urllib.error.HTTPError as exc:
            last_status = exc.code
            last_ct = exc.headers.get("Content-Type", "") if exc.headers else ""
            log(f"Waiting for {url}: HTTP {last_status}")
        except Exception as exc:
            log(f"Waiting for {url}: {exc}")
        time.sleep(interval_sec)
    raise RuntimeError(f"Timed out waiting for live MP4 at {url} (last HTTP {last_status}, Content-Type={last_ct})")


def cmd_finalize() -> None:
    if not MANIFEST_PATH.exists():
        log("No manifest found; nothing to finalize.")
        return
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if not manifest:
        log("Manifest is empty; nothing to finalize.")
        return

    bridge_url = os.environ["BRIDGE_URL"].strip()
    bridge_secret = os.environ["BRIDGE_SECRET"].strip()

    ok_count = 0
    failed = []
    for item in manifest:
        ma_bai = item["maBai"]
        enhanced_url = item["enhancedVideoUrl"]
        log(f"Verifying GitHub Pages URL for {ma_bai}: {enhanced_url}")
        try:
            status, ct = wait_url_live(enhanced_url, max_wait_sec=180, interval_sec=10)
            log(f"{ma_bai} URL live: HTTP {status}, Content-Type={ct}")

            res = http_post_json(
                bridge_url,
                {
                    "secret": bridge_secret,
                    "rowNumber": item["rowNumber"],
                    "maBai": ma_bai,
                    "originalVideoUrl": item["originalVideoUrl"],
                    "enhancedVideoUrl": enhanced_url,
                    "stats": item["stats"],
                },
            )
            if not res.get("ok"):
                raise RuntimeError(f"Bridge POST error: {res}")
            log(f"{ma_bai} Google Sheet updated OK: {res}")
            ok_count += 1
        except Exception as exc:
            log(f"{ma_bai} FINALIZE ERROR: {exc}")
            failed.append({"maBai": ma_bai, "error": str(exc)})

    log(f"Finalize summary: {ok_count}/{len(manifest)} updated.")
    if failed:
        raise RuntimeError(f"Some videos failed to finalize: {failed}")


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("prepare", "finalize"):
        print("Usage: enhance_videos.py <prepare|finalize>", file=sys.stderr)
        sys.exit(2)
    if sys.argv[1] == "prepare":
        cmd_prepare()
    else:
        cmd_finalize()


if __name__ == "__main__":
    main()
