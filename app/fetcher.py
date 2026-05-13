"""BSR 拉取核心逻辑（从本地 fetch_bsr.py 抽出，去 CLI）。

数据流：
  领星 listings API (拿全店 sid+msku+parent_asin+owner)
    → 按 mid 分组合并 sids
    → 调领星 asinList API (一次返回 cate_rank + prev_cate_rank)
    → 反映射 parent_asin → owner|msku
    → 写飞书永久 sheet "BSR-YYYY-MM"
"""
import os
import json
import time
import hashlib
import base64
import urllib.request
import urllib.parse
import logging
from calendar import monthrange
from typing import Dict, List, Tuple, Optional

from Crypto.Cipher import AES

logger = logging.getLogger("bsr_fetcher")

# === 配置（从 env 读）===
LX_ID = os.environ["LX_ID"]
LX_SECRET = os.environ["LX_SECRET"]
FEISHU_APP_ID = os.environ["FEISHU_APP_ID"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET"]
BSR_SHEET_TOKEN = os.environ["BSR_SHEET_TOKEN"]

REQUEST_SLEEP = int(os.environ.get("REQUEST_SLEEP", "6"))
MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "3"))


# === 领星 API ===
def get_lx_token() -> str:
    boundary = "----Form" + str(int(time.time() * 1000))
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="appId"\r\n\r\n{LX_ID}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="appSecret"\r\n\r\n{LX_SECRET}\r\n'
        f"--{boundary}--\r\n"
    )
    req = urllib.request.Request(
        "https://openapi.lingxing.com/api/auth-server/oauth/access-token",
        data=body.encode(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())["data"]["access_token"]


def lx_sign(params: dict) -> str:
    sorted_params = sorted([(k, v) for k, v in params.items() if v != "" and v is not None])
    s = "&".join(f"{k}={v}" for k, v in sorted_params)
    md5 = hashlib.md5(s.encode()).hexdigest().upper()
    key = LX_ID.encode()[:16].ljust(16, b"\0")
    cipher = AES.new(key, AES.MODE_ECB)
    pad = 16 - (len(md5) % 16)
    md5_padded = md5 + chr(pad) * pad
    return base64.b64encode(cipher.encrypt(md5_padded.encode())).decode()


def lx_api(token: str, path: str, biz: dict) -> dict:
    ts = str(int(time.time()))
    common = {"access_token": token, "app_key": LX_ID, "timestamp": ts}
    sp = {**common}
    for k, v in biz.items():
        if isinstance(v, bool):
            sp[k] = str(v).lower()
        elif isinstance(v, list):
            sp[k] = json.dumps(v, separators=(",", ":"))  # 紧凑无空格
        else:
            sp[k] = str(v)
    sign = urllib.parse.quote(lx_sign(sp))
    qs = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in common.items()) + "&sign=" + sign
    url = f"https://openapi.lingxing.com{path}?{qs}"
    req = urllib.request.Request(
        url,
        data=json.dumps(biz).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    return json.loads(urllib.request.urlopen(req, timeout=60).read())


# === 飞书 API ===
def get_feishu_token() -> str:
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET}).encode(),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=15).read())["tenant_access_token"]


def fs_get(token: str, path: str) -> dict:
    req = urllib.request.Request(
        f"https://open.feishu.cn{path}",
        headers={"Authorization": "Bearer " + token},
        method="GET",
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def fs_post(token: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(
        f"https://open.feishu.cn{path}",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def feishu_alert(text: str, open_ids: List[str]) -> None:
    """异常/完成时给指定 open_id 发飞书私聊"""
    try:
        tok = get_feishu_token()
        for oid in open_ids:
            try:
                fs_post(
                    tok,
                    "/open-apis/im/v1/messages?receive_id_type=open_id",
                    {"receive_id": oid, "msg_type": "text", "content": json.dumps({"text": text})},
                )
            except Exception as e:
                logger.warning(f"feishu alert to {oid} failed: {e}")
    except Exception as e:
        logger.warning(f"feishu_alert init failed: {e}")


# === 拉 listings ===
def fetch_all_listings(lx_token: str) -> List[dict]:
    logger.info("[1/3] 拉所有店铺 listings")
    sellers = lx_api(lx_token, "/erp/sc/data/seller/lists", {})
    all_shops = [s for s in (sellers.get("data") or []) if s.get("status") == 1]
    logger.info(f"  共 {len(all_shops)} 个 active 店铺")

    listings = []
    for i, shop in enumerate(all_shops):
        offset = 0
        cnt = 0
        while True:
            time.sleep(0.4)
            r = lx_api(
                lx_token,
                "/erp/sc/data/mws/listing",
                {"sid": str(shop["sid"]), "offset": offset, "length": 500},
            )
            lst = r.get("data") or []
            if not isinstance(lst, list):
                lst = []
            for item in lst:
                msku = item.get("seller_sku") or ""
                pa = item.get("parent_asin") or ""
                owner = ""
                pi = item.get("principal_info") or []
                if pi and isinstance(pi, list) and pi[0]:
                    owner = pi[0].get("principal_name", "") or ""
                if msku and pa and owner:
                    listings.append(
                        {
                            "sid": shop["sid"],
                            "mid": shop.get("mid"),
                            "msku": msku,
                            "parent_asin": pa,
                            "owner": owner,
                            "country": item.get("marketplace", ""),
                        }
                    )
                    cnt += 1
            if len(lst) < 500:
                break
            offset += 500
        if cnt > 0:
            logger.info(f"  [{i+1}/{len(all_shops)}] {shop.get('name','?')} sid={shop['sid']}: {cnt} listings")
    logger.info(f"  → 总计 {len(listings)} listings")
    return listings


# === 调 asinList 拉 BSR ===
def fetch_bsr_by_mid(
    lx_token: str, listings: List[dict], year: int, month: int
) -> Tuple[Dict[str, int], Dict[str, int], List[str]]:
    logger.info(f"[2/3] 调 asinList API 拉 BSR ({year}-{month:02d})")
    sids_by_mid: Dict[str, set] = {}
    for lr in listings:
        sids_by_mid.setdefault(lr["mid"], set()).add(lr["sid"])
    logger.info(f"  共 {len(sids_by_mid)} mids")

    last_day = monthrange(year, month)[1]
    start_date = f"{year}-{month:02d}-01"
    end_date = f"{year}-{month:02d}-{last_day:02d}"

    bsr_by_parent: Dict[str, int] = {}
    prev_bsr_by_parent: Dict[str, int] = {}
    success_mids: List[str] = []
    fail_mids: Dict[str, str] = {}

    for i, mid in enumerate(sids_by_mid.keys()):
        sids = list(sids_by_mid[mid])
        offset = 0
        page = 0
        while True:
            time.sleep(REQUEST_SLEEP)
            r = None
            for retry in range(MAX_RETRIES):
                try:
                    r = lx_api(
                        lx_token,
                        "/bd/productPerformance/openApi/asinList",
                        {
                            "offset": offset,
                            "length": 10000,
                            "mid": mid,
                            "sid": sids,
                            "start_date": start_date,
                            "end_date": end_date,
                            "summary_field": "msku",
                            "currency_code": "USD",
                            "is_recently_enum": False,
                        },
                    )
                    if r.get("code") == 0:
                        break
                    if r.get("code") == 103:
                        wait = (retry + 1) * 12
                        logger.warning(
                            f"    mid={mid} 限流 (code=103), 等 {wait}s 重试 ({retry+1}/{MAX_RETRIES})"
                        )
                        time.sleep(wait)
                        continue
                    logger.warning(f"    mid={mid} code={r.get('code')} msg={r.get('msg','')}")
                    break
                except Exception as e:
                    logger.warning(f"    mid={mid} exception: {e}, retry...")
                    time.sleep(8)
            if not r or r.get("code") != 0:
                fail_mids[mid] = r.get("msg", "unknown") if r else "no_resp"
                break

            arr = (r.get("data") or {}).get("list") or []
            for item in arr:
                cur = int(item.get("cate_rank") or 0)
                prev = int(item.get("prev_cate_rank") or 0)
                pn = item.get("principal_names")
                owner = ""
                if isinstance(pn, list) and pn:
                    owner = str(pn[0]).strip()
                elif isinstance(pn, str):
                    owner = pn.split(",")[0].strip()
                if not owner:
                    continue
                parents = item.get("parent_asins") or []
                for p in parents:
                    pa = (p or {}).get("parent_asin", "")
                    if not pa:
                        continue
                    k = f"{owner}|{pa}"
                    if cur > 0:
                        bsr_by_parent[k] = cur
                    if prev > 0:
                        prev_bsr_by_parent[k] = prev
            if len(arr) < 10000:
                break
            offset += 10000
            page += 1
            if page > 5:
                break
        if mid not in fail_mids:
            success_mids.append(mid)
            logger.info(
                f"  [{i+1}/{len(sids_by_mid)}] mid={mid} ({len(sids)} sids): success, parents 累计 {len(bsr_by_parent)}"
            )

    logger.info(f"  → success_mids: {len(success_mids)}, fail_mids: {len(fail_mids)}")
    fail_list = [f"{mid}:{msg}" for mid, msg in fail_mids.items()]
    return bsr_by_parent, prev_bsr_by_parent, fail_list


def expand_to_msku(
    listings: List[dict], bsr_by_parent: Dict[str, int], prev_bsr_by_parent: Dict[str, int]
) -> List[list]:
    rows = []
    seen = set()
    for lr in listings:
        k_msku = f"{lr['owner']}|{lr['msku']}"
        if k_msku in seen:
            continue
        k_parent = f"{lr['owner']}|{lr['parent_asin']}"
        cur = bsr_by_parent.get(k_parent, 0)
        prev = prev_bsr_by_parent.get(k_parent, 0)
        if cur == 0 and prev == 0:
            continue
        rows.append(
            [lr["owner"], lr["msku"], lr["parent_asin"], lr["country"], cur, prev]
        )
        seen.add(k_msku)
    logger.info(f"[3/3] 反映射后: {len(rows)} 条")
    return rows


def write_to_feishu_sheet(fs_token: str, year: int, month: int, rows: List[list]) -> Optional[str]:
    sheet_name = f"BSR-{year}-{month:02d}"
    r = fs_get(fs_token, f"/open-apis/sheets/v3/spreadsheets/{BSR_SHEET_TOKEN}/sheets/query")
    sheets = (r.get("data") or {}).get("sheets", [])
    target = next((s for s in sheets if s.get("title") == sheet_name), None)
    if not target:
        logger.info(f"  新增 sheet '{sheet_name}'")
        r = fs_post(
            fs_token,
            f"/open-apis/sheets/v2/spreadsheets/{BSR_SHEET_TOKEN}/sheets_batch_update",
            {"requests": [{"addSheet": {"properties": {"title": sheet_name, "index": 0}}}]},
        )
        if r.get("code") != 0:
            logger.error(f"  addSheet failed: {r}")
            return None
        sheet_id = r["data"]["replies"][0]["addSheet"]["properties"]["sheetId"]
    else:
        sheet_id = target["sheet_id"]
        logger.info(f"  sheet '{sheet_name}' 已存在, 覆盖写入 (sheet_id={sheet_id})")
    header = ["owner", "msku", "parent_asin", "country", "cate_rank", "prev_cate_rank"]
    all_values = [header] + rows
    end_col = chr(ord("A") + len(header) - 1)
    end_row = len(all_values)
    range_str = f"{sheet_id}!A1:{end_col}{end_row}"
    r = fs_post(
        fs_token,
        f"/open-apis/sheets/v2/spreadsheets/{BSR_SHEET_TOKEN}/values_batch_update",
        {"valueRanges": [{"range": range_str, "values": all_values}]},
    )
    logger.info(f"  写入 {len(rows)} 行 + 表头 → {r.get('msg','?')} (code={r.get('code')})")
    return f"https://u1wpma3xuhr.feishu.cn/sheets/{BSR_SHEET_TOKEN}"


# === 主入口 ===
def run_fetch(year: int, month: int) -> dict:
    """同步执行（5-15 min），返回结果摘要"""
    t0 = time.time()
    result = {
        "year": year,
        "month": month,
        "started_at": int(t0),
        "status": "running",
    }
    try:
        lx_token = get_lx_token()
        listings = fetch_all_listings(lx_token)
        bsr_by_parent, prev_bsr_by_parent, fail_list = fetch_bsr_by_mid(lx_token, listings, year, month)
        rows = expand_to_msku(listings, bsr_by_parent, prev_bsr_by_parent)
        fs_tk = get_feishu_token()
        sheet_url = write_to_feishu_sheet(fs_tk, year, month, rows)
        result.update(
            {
                "status": "success",
                "listings_count": len(listings),
                "rows_written": len(rows),
                "fail_mids": fail_list,
                "sheet_url": sheet_url,
                "elapsed_sec": int(time.time() - t0),
            }
        )
    except Exception as e:
        logger.exception("run_fetch failed")
        result.update({"status": "error", "error": str(e), "elapsed_sec": int(time.time() - t0)})
    return result
