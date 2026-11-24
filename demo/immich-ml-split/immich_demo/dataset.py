from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import tarfile
import zipfile
from pathlib import Path

import requests
from PIL import Image, ImageDraw

from . import config


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_extract_tar(path: Path, dest: Path) -> None:
    dest = dest.resolve()
    with tarfile.open(path, "r:gz") as tar:
        for member in tar.getmembers():
            target = (dest / member.name).resolve()
            if not str(target).startswith(str(dest) + os.sep):
                raise RuntimeError(f"unsafe tar member: {member.name}")
        tar.extractall(dest)


def _download(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 0:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with requests.Session() as session:
        session.trust_env = False
        with session.get(url, stream=True, timeout=120) as r:
            r.raise_for_status()
            with tmp.open("wb") as f:
                for chunk in r.iter_content(1 << 20):
                    if chunk:
                        f.write(chunk)
    tmp.replace(dest)


def _valid_image(path: Path) -> bool:
    try:
        if path.stat().st_size > config.MAX_IMAGE_BYTES:
            return False
        with Image.open(path) as im:
            im.verify()
        with Image.open(path) as im:
            w, h = im.size
        return w >= 64 and h >= 64
    except Exception:  # noqa: BLE001
        return False


def _copy_image(src: Path, dst: Path) -> bool:
    if not _valid_image(src):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return True


def _synthetic(dst: Path, n: int, seed: int = 20261124) -> None:
    rng = random.Random(seed)
    dst.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        w, h = 1024, 768
        im = Image.new("RGB", (w, h), (rng.randrange(256), rng.randrange(256), rng.randrange(256)))
        d = ImageDraw.Draw(im)
        for _ in range(30):
            x0, y0 = rng.randrange(w), rng.randrange(h)
            x1, y1 = x0 + rng.randrange(20, 300), y0 + rng.randrange(20, 300)
            d.ellipse([x0, y0, x1, y1], fill=(rng.randrange(256), rng.randrange(256), rng.randrange(256)))
        d.text((10, 10), f"synthetic-{i}", fill=(255, 255, 255))
        im.save(dst / f"synthetic_{i:05d}.jpg", "JPEG", quality=85)


def prepare_smoke_dataset(dataset_dir: Path, n: int = 20) -> dict:
    dataset_dir.mkdir(parents=True, exist_ok=True)
    images_dir = dataset_dir / "images"
    if images_dir.exists():
        for p in images_dir.glob("*.jpg"):
            p.unlink()
    _synthetic(images_dir, n)
    manifest = {
        "count": n,
        "coco_ok": 0,
        "lfw_ok": 0,
        "synthetic_fallback": True,
        "smoke": True,
        "images": [{"name": f"synthetic_{i:05d}.jpg", "source": "synthetic"} for i in range(n)],
    }
    (dataset_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def prepare_dataset(dataset_dir: Path, log_path: Path | None = None, force: bool = False) -> dict:
    dataset_dir.mkdir(parents=True, exist_ok=True)
    images_dir = dataset_dir / "images"
    manifest_path = dataset_dir / "manifest.json"
    cache = dataset_dir / "cache"
    cache.mkdir(exist_ok=True)

    def log(msg: str) -> None:
        print(msg, flush=True)
        if log_path:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(msg + "\n")

    if manifest_path.exists() and not force:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if len(manifest.get("images", [])) == config.DATASET_COUNT:
            log(f"dataset already prepared: {len(manifest['images'])} images")
            return manifest

    for p in images_dir.glob("*.jpg"):
        p.unlink()
    images_dir.mkdir(exist_ok=True)

    chosen: list[Path] = []
    coco_ok = 0
    try:
        coco_zip = cache / "val2017.zip"
        _download(config.COCO_URL, coco_zip)
        coco_dir = cache / "val2017"
        if not coco_dir.exists():
            with zipfile.ZipFile(coco_zip) as z:
                z.extractall(cache)
        files = sorted((coco_dir).glob("*.jpg"))
        log(f"COCO val2017: {len(files)} files")
        for src in files:
            if coco_ok >= config.COCO_COUNT:
                break
            dst = images_dir / f"coco_{src.stem}.jpg"
            if _copy_image(src, dst):
                chosen.append(dst)
                coco_ok += 1
    except Exception as exc:  # noqa: BLE001
        log(f"COCO download/extract failed: {type(exc).__name__}: {exc}")

    lfw_ok = 0
    try:
        lfw_tgz = cache / "lfw.tgz"
        _download(config.LFW_URL, lfw_tgz)
        lfw_dir = cache / "lfw"
        if not lfw_dir.exists():
            _safe_extract_tar(lfw_tgz, cache)
        files = sorted(lfw_dir.rglob("*.jpg"))
        log(f"LFW: {len(files)} files")
        for src in files:
            if lfw_ok >= config.LFW_COUNT:
                break
            dst = images_dir / f"lfw_{src.parent.name}_{src.name}".replace(" ", "_")
            if _copy_image(src, dst):
                chosen.append(dst)
                lfw_ok += 1
    except Exception as exc:  # noqa: BLE001
        log(f"LFW download/extract failed: {type(exc).__name__}: {exc}")

    if len(chosen) < config.DATASET_COUNT:
        missing = config.DATASET_COUNT - len(chosen)
        log(f"filling {missing} images with synthetic fallback")
        _synthetic(images_dir, missing)
        chosen += sorted(images_dir.glob("synthetic_*.jpg"))
        chosen = chosen[: config.DATASET_COUNT]

    manifest = {
        "count": len(chosen),
        "coco_ok": coco_ok,
        "lfw_ok": lfw_ok,
        "synthetic_fallback": coco_ok + lfw_ok < len(chosen),
        "coco_url": config.COCO_URL,
        "lfw_url": config.LFW_URL,
        "max_bytes": config.MAX_IMAGE_BYTES,
        "images": [
            {
                "name": p.name,
                "source": p.name.split("_", 1)[0],
                "bytes": p.stat().st_size,
                "sha256": _sha256(p),
            }
            for p in chosen
        ],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    log(f"dataset prepared: {len(chosen)} images, manifest={manifest_path}")
    return manifest
