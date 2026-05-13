"""BSR Fetcher FastAPI webhook service.

Endpoints:
  GET  /healthz             健康检查
  GET  /                    简单状态
  POST /bsr/fetch?month=YYYY-MM   触发拉取（异步，立即返回）
  POST /bsr/fetch-sync?month=YYYY-MM  同步执行（5-15 min，仅本地测试用）

Auth: Bearer token via env API_TOKEN
"""
import os
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict

from fastapi import FastAPI, BackgroundTasks, HTTPException, Query, Header

from .fetcher import run_fetch, feishu_alert

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("main")

API_TOKEN = os.environ.get("API_TOKEN", "")
ALERT_OPEN_IDS = [s.strip() for s in os.environ.get("FEISHU_ALERT_OPEN_IDS", "").split(",") if s.strip()]

app = FastAPI(title="BSR Fetcher", version="1.0.0")

# 简单 in-memory 状态（每次部署重置）
_STATE: Dict[str, dict] = {}


def _check_auth(authorization: Optional[str]) -> None:
    if not API_TOKEN:
        # 没配 token 就放行（首次部署 smoke test 用，生产必须配）
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing Bearer token")
    if authorization.removeprefix("Bearer ").strip() != API_TOKEN:
        raise HTTPException(401, "Invalid token")


def _bj_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def _default_month() -> str:
    """默认拉上月（每月 1 号 09:00 跑时拉 上月数据）"""
    now = _bj_now()
    if now.month == 1:
        return f"{now.year - 1}-12"
    return f"{now.year}-{now.month - 1:02d}"


def _parse_month(m: str) -> tuple:
    parts = m.split("-")
    if len(parts) != 2:
        raise HTTPException(400, f"month must be YYYY-MM, got {m}")
    try:
        y, mo = int(parts[0]), int(parts[1])
    except ValueError:
        raise HTTPException(400, f"month must be YYYY-MM, got {m}")
    if mo < 1 or mo > 12:
        raise HTTPException(400, f"month invalid: {mo}")
    return y, mo


@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": _bj_now().isoformat()}


@app.get("/")
def root():
    return {
        "service": "bsr-fetcher",
        "version": "1.0.0",
        "endpoints": ["/healthz", "POST /bsr/fetch", "POST /bsr/fetch-sync"],
        "last_jobs": list(_STATE.keys())[-5:],
    }


@app.get("/bsr/status")
def status(month: Optional[str] = None):
    if month:
        return _STATE.get(month, {"status": "not_found", "month": month})
    return {"jobs": _STATE}


def _bg_fetch(y: int, mo: int):
    key = f"{y}-{mo:02d}"
    logger.info(f"[bg] start fetch {key}")
    try:
        result = run_fetch(y, mo)
        _STATE[key] = result
        if result.get("status") == "success":
            msg = (
                f"✅ BSR {key} 拉取完成\n"
                f"耗时 {result.get('elapsed_sec')}s, listings={result.get('listings_count')}, "
                f"写入 {result.get('rows_written')} 行\n"
                f"失败 mids: {len(result.get('fail_mids') or [])}\n"
                f"sheet: {result.get('sheet_url')}"
            )
        else:
            msg = f"❌ BSR {key} 拉取失败: {result.get('error')}"
        if ALERT_OPEN_IDS:
            feishu_alert(msg, ALERT_OPEN_IDS)
        logger.info(f"[bg] done {key}: {result.get('status')}")
    except Exception as e:
        logger.exception(f"[bg] failed {key}")
        _STATE[key] = {"status": "crashed", "error": str(e)}
        if ALERT_OPEN_IDS:
            feishu_alert(f"❌ BSR {key} crashed: {e}", ALERT_OPEN_IDS)


@app.post("/bsr/fetch")
def fetch(
    background: BackgroundTasks,
    month: Optional[str] = Query(None, description="YYYY-MM, 默认上月"),
    authorization: Optional[str] = Header(None),
):
    _check_auth(authorization)
    m = month or _default_month()
    y, mo = _parse_month(m)
    key = f"{y}-{mo:02d}"
    if _STATE.get(key, {}).get("status") == "running":
        raise HTTPException(409, f"{key} already running")
    _STATE[key] = {"status": "running", "month": key, "started_at": int(_bj_now().timestamp())}
    background.add_task(_bg_fetch, y, mo)
    return {"status": "accepted", "month": key, "check_status_at": f"/bsr/status?month={key}"}


@app.post("/bsr/fetch-sync")
def fetch_sync(
    month: Optional[str] = Query(None),
    authorization: Optional[str] = Header(None),
):
    """同步版本仅本地测试用，生产请用 /bsr/fetch (异步)"""
    _check_auth(authorization)
    m = month or _default_month()
    y, mo = _parse_month(m)
    result = run_fetch(y, mo)
    _STATE[f"{y}-{mo:02d}"] = result
    return result
