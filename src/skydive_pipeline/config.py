"""Configuration for the Skydive-style streaming pipeline (Stage 3 MVP)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "bin" / "skydive_native"
CG_BIN = ROOT / "bin" / "skydive_cg"
RESULTS = ROOT / "results"


def _env_flag(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "on", "true", "yes", "auto")


def _load_env_file(p: Path) -> dict:
    d: dict[str, str] = {}
    if p.exists():
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d


@dataclass
class Config:
    # --- local Qwen4 via Splash (OpenAI-compatible, text-only) ---
    qwen_base_url: str = "http://127.0.0.1:8080/v1"
    qwen_model: str = "qwen4-35b-a3b"
    qwen_api_key: str = ""
    qwen_timeout_s: float = 90.0
    qwen_max_tokens: int = 24
    # --- VLM grounder fallback (LAN, HTTP POST /ground) ---
    solfan_url: str = "http://<lan-ip>:8790/ground"
    uivenus_url: str = "http://<lan-ip>:8791/ground"
    grounder_backend: str = "solfan"  # solfan | uivenus
    grounder_timeout_s: float = 120.0
    grounder_maxdim: int = 1280
    grounder_jpeg_quality: int = 80
    # --- OCR / SoM ---
    ocr_maxdim: int = 1280
    ocr_lang: str = "en-US"
    ocr_min_conf: float = 0.35
    ocr_fast: bool = False
    som_max_elements: int = 80
    # --- frame-diff gate ---
    diff_pixel_threshold: int = 12
    diff_pixel_level: int = 12
    diff_change_ratio: float = 0.004  # >=0.4% pixels changed -> pass
    diff_hash_hamming: int = 3        # dHash hamming distance > this -> pass
    # --- accessibility (AX-first / AX merge) ---
    ax_first: bool = False            # AX tree -> rule/Qwen, skip OCR when the AX fast path hits
    ax_merge: bool = False            # merge AX elements into the OCR SoM
    # --- incremental perception (stream wait_change gate + region OCR) ---
    incremental: bool = False
    incremental_timeout_ms: int = 800          # wait_change long-poll timeout per step
    incremental_max_region_frac: float = 0.35  # change region > this fraction of screen -> full OCR
    incremental_pad: float = 16.0              # logical-point pad added around the change bbox
    # --- runtime ---
    settle_ms: int = 250
    history_soft_limit_tokens: int = 240_000  # compact/trim beyond this (384K ctx)
    out_dir: Path = RESULTS


def load_config() -> Config:
    cfg = Config()
    env = _load_env_file(Path.home() / "tools" / "qwen4.env")
    key = os.environ.get("QWEN4_API_KEY") or env.get("QWEN4_API_KEY", "")
    cfg.qwen_api_key = key
    host = env.get("QWEN4_HOST") or "127.0.0.1"
    port = env.get("QWEN4_PORT") or "8080"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    cfg.qwen_base_url = os.environ.get("SKYDIVE_QWEN_URL") or f"http://{host}:{port}/v1"
    cfg.qwen_model = os.environ.get("SKYDIVE_QWEN_MODEL") or cfg.qwen_model
    cfg.solfan_url = os.environ.get("SKYDIVE_SOLFAN_URL") or cfg.solfan_url
    cfg.uivenus_url = os.environ.get("SKYDIVE_UIVENUS_URL") or cfg.uivenus_url
    cfg.grounder_backend = os.environ.get("SKYDIVE_GROUNDER") or cfg.grounder_backend
    cfg.out_dir = Path(os.environ.get("SKYDIVE_OUT_DIR") or RESULTS)
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    cfg.ax_first = _env_flag("SKYDIVE_AX_FIRST", cfg.ax_first)
    cfg.ax_merge = _env_flag("SKYDIVE_AX_MERGE", cfg.ax_merge)
    cfg.incremental = _env_flag("SKYDIVE_INCREMENTAL", cfg.incremental)
    if os.environ.get("SKYDIVE_INCREMENTAL_TIMEOUT_MS"):
        cfg.incremental_timeout_ms = int(float(os.environ["SKYDIVE_INCREMENTAL_TIMEOUT_MS"]))
    if os.environ.get("SKYDIVE_INCREMENTAL_MAX_REGION_FRAC"):
        cfg.incremental_max_region_frac = float(os.environ["SKYDIVE_INCREMENTAL_MAX_REGION_FRAC"])
    if os.environ.get("SKYDIVE_INCREMENTAL_PAD"):
        cfg.incremental_pad = float(os.environ["SKYDIVE_INCREMENTAL_PAD"])
    return cfg