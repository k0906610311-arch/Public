"""
i-Dispenser 整合後端（Render 版）

整合內容：
  1. App 全部 API（login / data_load / medication_* / med_record_export ...），原本跑在個人電腦上
  2. 分藥機韌體用的 getdata.php，以及 App 用的 savedata.php（改成存資料庫，依機台 ID 分開）
  3. 原本倉庫就有的 QR Code 產生器（/generator、/api/qrcode、/api/set_schedule）

資料庫：
  - 設定了環境變數 DATABASE_URL（postgres://...）→ 使用 PostgreSQL（Render 免費方案請用外部資料庫，
    因為 Render 免費服務的本機檔案每次重啟都會消失）
  - 沒設定 → 使用本機 SQLite 檔（只適合在自己電腦測試）

其他環境變數：
  SETUP_KEY   建立第一個管理者帳號時用的一次性金鑰（沒設定就無法建立帳號）
  PORT        Render 會自動提供
"""
import base64
import json as _json
import os
import re
import sqlite3
import threading
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from flask import Flask, Response, g, jsonify, json, render_template_string, request

try:
    import qrcode
except ImportError:
    qrcode = None

TZ = ZoneInfo("Asia/Taipei")
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = os.environ.get(
    "SMD_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "smd.db")
)

if USE_PG:
    import psycopg2

_PK = "BIGSERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS accounts (
    account       TEXT PRIMARY KEY,
    password      TEXT NOT NULL,
    authority     INTEGER NOT NULL DEFAULT 0,
    admin_account TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS smd_access (
    owner  TEXT NOT NULL,
    smd_id TEXT NOT NULL,
    PRIMARY KEY (owner, smd_id)
);
CREATE TABLE IF NOT EXISTS schedules (
    owner        TEXT NOT NULL,
    smd_id       TEXT NOT NULL,
    schedule_num INTEGER NOT NULL,
    med_time     TEXT NOT NULL,
    med_name     TEXT NOT NULL DEFAULT '',
    isAvailable  INTEGER NOT NULL DEFAULT 0,
    isRemind     INTEGER NOT NULL DEFAULT 0,
    week_repeat  INTEGER NOT NULL DEFAULT 0,
    drugs        TEXT NOT NULL DEFAULT '00000000',
    chooseBox    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, smd_id, schedule_num)
);
CREATE TABLE IF NOT EXISTS records (
    id           {_PK},
    owner        TEXT NOT NULL,
    smd_id       TEXT NOT NULL,
    schedule_num INTEGER NOT NULL,
    med_date     TEXT NOT NULL,
    med_time     TEXT NOT NULL,
    med_name     TEXT NOT NULL DEFAULT '',
    med_get_time TEXT,
    isGet        INTEGER NOT NULL DEFAULT 0,
    hr           TEXT NOT NULL DEFAULT '0',
    spO2         TEXT NOT NULL DEFAULT '0'
);
CREATE INDEX IF NOT EXISTS idx_records ON records (owner, smd_id, med_date);
CREATE TABLE IF NOT EXISTS device_sync (
    uid  TEXT NOT NULL,
    seq  INTEGER NOT NULL,
    data TEXT NOT NULL
);
"""

app = Flask(__name__)
app.json.ensure_ascii = False


# ---------------------------------------------------------------- 資料庫工具
class Row(dict):
    """欄位名稱不分大小寫（PostgreSQL 會把 isAvailable 變成 isavailable）。"""

    def __getitem__(self, key):
        if isinstance(key, str):
            return dict.__getitem__(self, key.lower())
        return list(self.values())[key]


class Cur:
    def __init__(self, cur):
        self.cur = cur

    def _row(self, r):
        if r is None:
            return None
        names = [d[0].lower() for d in self.cur.description]
        return Row(zip(names, r))

    def fetchone(self):
        return self._row(self.cur.fetchone())

    def fetchall(self):
        return [self._row(r) for r in self.cur.fetchall()]


class Conn:
    def __init__(self):
        if USE_PG:
            self.raw = psycopg2.connect(DATABASE_URL, connect_timeout=10)
        else:
            self.raw = sqlite3.connect(DB_PATH)

    def execute(self, sql, params=()):
        if USE_PG:
            sql = sql.replace("?", "%s")
        cur = self.raw.cursor()
        cur.execute(sql, params)
        return Cur(cur)

    def commit(self):
        self.raw.commit()

    def close(self):
        try:
            self.raw.close()
        except Exception:
            pass


def db():
    if "db" not in g:
        ensure_schema()
        g.db = Conn()
    return g.db


@app.teardown_appcontext
def close_db(exc):
    conn = g.pop("db", None)
    if conn is not None:
        if exc is not None:
            try:
                conn.raw.rollback()
            except Exception:
                pass
        conn.close()


_schema_ready = False
_schema_lock = threading.Lock()


def ensure_schema():
    """第一次用到資料庫時建立資料表（失敗的話下次請求會再試）。"""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = Conn()
        try:
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
            conn.commit()
        finally:
            conn.close()
        _schema_ready = True


# ---------------------------------------------------------------- 共用函式
def arg(name, default=""):
    return (request.values.get(name, default) or "").strip()


def text(s):
    """純文字回應（App 有些地方用 == "ok" 比對，不能有多餘換行）"""
    return Response(str(s), mimetype="text/plain; charset=utf-8")


def jarr(obj):
    return Response(
        json.dumps(obj, ensure_ascii=False), mimetype="application/json; charset=utf-8"
    )


def owner_of(account):
    """管理者回傳自己，一般帳號回傳建立它的管理者。"""
    row = db().execute(
        "SELECT authority, admin_account FROM accounts WHERE account=?", (account,)
    ).fetchone()
    if row is None:
        return account
    return account if row["authority"] == 2 else row["admin_account"]


def smd_list(owner):
    rows = db().execute(
        "SELECT smd_id FROM smd_access WHERE owner=? ORDER BY smd_id", (owner,)
    ).fetchall()
    return " ".join(r["smd_id"] for r in rows)


def norm_time(s):
    """接受 8:5 / 08:05 / 08:05:00，統一成 HH:MM:SS。"""
    parts = (s or "00:00:00").replace("%3A", ":").split(":")
    try:
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        sec = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        h, m, sec = 0, 0, 0
    return f"{h:02d}:{m:02d}:{sec:02d}"


def now():
    return datetime.now(TZ)


def register_smd(owner, smd):
    if owner and smd and smd != "null":
        db().execute(
            "INSERT INTO smd_access (owner, smd_id) VALUES (?, ?) "
            "ON CONFLICT (owner, smd_id) DO NOTHING",
            (owner, smd),
        )


# ---------------------------------------------------------------- 帳號
@app.route("/login.php")
def login():
    account, password = arg("account"), arg("password")
    row = db().execute(
        "SELECT * FROM accounts WHERE account=? AND password=?", (account, password)
    ).fetchone()
    if row is None:
        return jarr([{"status": "empty"}])

    if row["authority"] == 2:
        out = [{"status": "admin"}, {"smd_access_list": smd_list(account)}]
        clients = db().execute(
            "SELECT account, password, authority FROM accounts "
            "WHERE admin_account=? ORDER BY account",
            (account,),
        ).fetchall()
        for c in clients:
            out.append(
                {
                    "account": c["account"],
                    "password": c["password"],
                    "authority": str(c["authority"]),
                }
            )
        return jarr(out)

    return jarr(
        [
            {"status": "client"},
            {"authority": str(row["authority"])},
            {"smd_access_list": smd_list(row["admin_account"])},
            {"account_created": row["admin_account"]},
        ]
    )


@app.route("/logout.php")
def logout():
    return text("ok")


@app.route("/account_setup.php")
def account_setup():
    admin = arg("admin")
    status = arg("status")
    adm = db().execute(
        "SELECT authority FROM accounts WHERE account=?", (admin,)
    ).fetchone()
    if adm is None or adm["authority"] != 2:
        return text("error")

    account, password = arg("account"), arg("password")
    authority = int(arg("authority", "0") or 0)
    existing = db().execute(
        "SELECT admin_account FROM accounts WHERE account=?", (account,)
    ).fetchone()

    if status == "0":  # 新增
        if existing is not None:
            return text("repeat")
        db().execute(
            "INSERT INTO accounts (account, password, authority, admin_account) "
            "VALUES (?, ?, ?, ?)",
            (account, password, authority, admin),
        )
    elif status == "1":  # 修改
        if existing is None or existing["admin_account"] != admin:
            return text("error")
        db().execute(
            "UPDATE accounts SET password=?, authority=? WHERE account=?",
            (password, authority, account),
        )
    elif status == "2":  # 刪除
        if existing is None or existing["admin_account"] != admin:
            return text("error")
        db().execute("DELETE FROM accounts WHERE account=?", (account,))
    else:
        return text("error")
    db().commit()
    return text("ok")


# ---------------------------------------------------------------- 排程
@app.route("/data_load.php")
def data_load():
    owner = arg("account")
    smd = arg("smd")
    ids = [s for s in arg("smdIdSet").split(" ") if s]
    if not smd or smd == "null":
        smd = ids[0] if ids else (smd_list(owner).split(" ")[0] if smd_list(owner) else "")

    if arg("allOff") == "1":
        db().execute(
            "UPDATE schedules SET isAvailable=0 WHERE owner=? AND smd_id=?",
            (owner, smd),
        )
        db().commit()

    rows = db().execute(
        "SELECT * FROM schedules WHERE owner=? AND smd_id=? ORDER BY schedule_num",
        (owner, smd),
    ).fetchall()
    return jarr(
        [
            {
                "smd_id": r["smd_id"],
                "schedule_num": str(r["schedule_num"]),
                "med_time": r["med_time"],
                "med_name": r["med_name"],
                "isAvailable": str(r["isAvailable"]),
                "isRemind": str(r["isRemind"]),
                "week_repeat": str(r["week_repeat"]),
                "drugs": r["drugs"],
                "chooseBox": str(r["chooseBox"]),
            }
            for r in rows
        ]
    )


@app.route("/medication_setup.php")
def medication_setup():
    owner = owner_of(arg("account"))
    smd = arg("smd")
    num = int(arg("num", "0") or 0)
    op = arg("op")

    if op == "2":  # 刪除
        db().execute(
            "DELETE FROM schedules WHERE owner=? AND smd_id=? AND schedule_num=?",
            (owner, smd, num),
        )
    else:  # 0 新增 / 1 修改，都用「覆寫」處理
        register_smd(owner, smd)
        drugs = (arg("drugs", "00000000") or "00000000")[:8].ljust(8, "0")
        db().execute(
            "INSERT INTO schedules (owner, smd_id, schedule_num, med_time, "
            "med_name, isAvailable, isRemind, week_repeat, drugs, chooseBox) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (owner, smd_id, schedule_num) DO UPDATE SET "
            "med_time=EXCLUDED.med_time, med_name=EXCLUDED.med_name, "
            "isAvailable=EXCLUDED.isAvailable, isRemind=EXCLUDED.isRemind, "
            "week_repeat=EXCLUDED.week_repeat, drugs=EXCLUDED.drugs, "
            "chooseBox=EXCLUDED.chooseBox",
            (
                owner,
                smd,
                num,
                norm_time(arg("med_time")),
                arg("med_name"),
                int(arg("isAvailable", "0") or 0),
                int(arg("isRemind", "0") or 0),
                int(arg("week_repeat", "0") or 0),
                drugs,
                int(arg("chooseBox", "0") or 0),
            ),
        )
    db().commit()
    return jarr([{"status": "ok"}])


@app.route("/data_isAvailable.php")
def data_is_available():
    """刪除機台前檢查：機台上是否還有已開啟的排程。y=有、n=沒有"""
    n = db().execute(
        "SELECT COUNT(*) AS n FROM schedules WHERE smd_id=? AND isAvailable=1",
        (arg("smd"),),
    ).fetchone()["n"]
    return text("y" if n > 0 else "n")


# ---------------------------------------------------------------- 服藥紀錄
@app.route("/medication_record.php")
def medication_record():
    owner = owner_of(arg("account"))
    smd = arg("smd")
    num = int(arg("num", "0") or 0)
    is_get = int(arg("isGet", "0") or 0)
    today = now().strftime("%Y-%m-%d")

    sch = db().execute(
        "SELECT med_time, med_name FROM schedules "
        "WHERE owner=? AND smd_id=? AND schedule_num=?",
        (owner, smd, num),
    ).fetchone()
    med_time = sch["med_time"] if sch else now().strftime("%H:%M:00")
    med_name = sch["med_name"] if sch else ""

    pending = db().execute(
        "SELECT id FROM records WHERE owner=? AND smd_id=? AND schedule_num=? "
        "AND med_date=? ORDER BY id DESC LIMIT 1",
        (owner, smd, num, today),
    ).fetchone()

    if is_get == 0:
        if pending is None:
            db().execute(
                "INSERT INTO records (owner, smd_id, schedule_num, med_date, med_time, "
                "med_name, isGet) VALUES (?, ?, ?, ?, ?, ?, 0)",
                (owner, smd, num, today, med_time, med_name),
            )
    else:
        get_time = arg("getTime")
        if len(get_time) >= 16 and "-" in get_time:  # 已是完整日期時間
            get_dt = get_time[:19] if len(get_time) >= 19 else get_time + ":00"
        elif get_time:
            get_dt = f"{today} {norm_time(get_time)}"
        else:
            get_dt = now().strftime("%Y-%m-%d %H:%M:%S")
        hr, spo2 = arg("hr", "0") or "0", arg("spO2", "0") or "0"
        if pending is None:
            db().execute(
                "INSERT INTO records (owner, smd_id, schedule_num, med_date, med_time, "
                "med_name, med_get_time, isGet, hr, spO2) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (owner, smd, num, today, med_time, med_name, get_dt, hr, spo2),
            )
        else:
            db().execute(
                "UPDATE records SET isGet=1, med_get_time=?, hr=?, spO2=? WHERE id=?",
                (get_dt, hr, spo2, pending["id"]),
            )
    db().commit()
    return text("ok")


@app.route("/medication_listener.php")
def medication_listener():
    owner = owner_of(arg("account"))
    r = db().execute(
        "SELECT med_time, med_name, isGet FROM records WHERE owner=? AND smd_id=? "
        "ORDER BY med_date DESC, med_time DESC, id DESC LIMIT 1",
        (owner, arg("smd")),
    ).fetchone()
    if r is None:
        return text("n")
    return text(
        json.dumps(
            {
                "med_time": r["med_time"],
                "med_name": r["med_name"],
                "isGet": str(r["isGet"]),
            },
            ensure_ascii=False,
        )
    )


@app.route("/med_record_export.php")
def med_record_export():
    owner = owner_of(arg("account"))
    smd = arg("smd")
    min_date = db().execute(
        "SELECT MIN(med_date) AS d FROM records WHERE owner=? AND smd_id=?",
        (owner, smd),
    ).fetchone()["d"]
    out = [{"min_date": min_date or ""}]  # 第 0 筆固定是「最早日期」
    rows = db().execute(
        "SELECT med_time, med_name, med_get_time, isGet FROM records "
        "WHERE owner=? AND smd_id=? AND med_date=? ORDER BY med_time, id",
        (owner, smd, arg("med_date")),
    ).fetchall()
    for r in rows:
        out.append(
            {
                "med_time": r["med_time"],
                "med_name": r["med_name"],
                "med_get_time": r["med_get_time"] if r["med_get_time"] else "null",
                "isGet": str(r["isGet"]),
            }
        )
    return jarr(out)


# ---------------------------------------------------------------- 分藥機 / 排程同步
MAX_SCHEDULES = 6      # 韌體 cloudSchedules[6]
DEFAULT_UID = "_default"  # QR Code 產生器「同步至分藥機排程」使用（沒指定機台時）


@app.route("/savedata.php")
def savedata():
    """App 呼叫：savedata.php?uid=機台ID&data=13碼&clean=1(先清空)/0(追加)"""
    uid = arg("uid")
    if not uid:
        return text("error")
    if arg("clean") == "1":
        db().execute("DELETE FROM device_sync WHERE uid=?", (uid,))
    data = arg("data")
    if data and len(data) == 13 and data.isdigit():
        row = db().execute(
            "SELECT COALESCE(MAX(seq), -1) + 1 AS n, COUNT(*) AS c "
            "FROM device_sync WHERE uid=?",
            (uid,),
        ).fetchone()
        if row["c"] < MAX_SCHEDULES:
            db().execute(
                "INSERT INTO device_sync (uid, seq, data) VALUES (?, ?, ?)",
                (uid, row["n"], data),
            )
    db().commit()
    return text("Success")


def _codes_for(uid):
    rows = db().execute(
        "SELECT data FROM device_sync WHERE uid=? ORDER BY seq", (uid,)
    ).fetchall()
    return [r["data"] for r in rows]


@app.route("/getdata.php", methods=["GET"])
def get_dispenser_schedule():
    """分藥機韌體呼叫：回傳「碼1,碼2,...」（最多6筆），沒有資料回 NODATA。"""
    uid = arg("uid")
    codes = _codes_for(uid)
    if not codes:  # 這台沒有資料時，退回 QR Code 產生器設定的預設排程（若有）
        codes = _codes_for(DEFAULT_UID)
    print(f">>> 分藥機連線 UID={uid} 回傳={codes}")
    return text(",".join(codes) if codes else "NODATA")


@app.route("/api/set_schedule", methods=["POST"])
def set_schedule():
    """QR Code 產生器的「同步至分藥機排程」。可帶 uid；沒帶就存成預設排程。"""
    data = request.get_json(silent=True) or {}
    code = str(data.get("schedule", "")).strip()
    uid = str(data.get("uid", "") or DEFAULT_UID).strip()
    if len(code) == 13 and code.isdigit():
        db().execute("DELETE FROM device_sync WHERE uid=?", (uid,))
        db().execute(
            "INSERT INTO device_sync (uid, seq, data) VALUES (?, 0, ?)", (uid, code)
        )
        db().commit()
        return jsonify({"status": "success", "schedule": code, "uid": uid})
    return jsonify({"status": "error", "message": "排程必須為 13 碼數字"}), 400


# ---------------------------------------------------------------- 建立第一個管理者（一次性）
@app.route("/setup_admin", methods=["GET", "POST"])
def setup_admin():
    """
    建立/重設管理者帳號。需要環境變數 SETUP_KEY（沒設定就整個關閉）。
    用法：/setup_admin?key=<SETUP_KEY>&account=帳號&password=密碼&smd=機台ID(可多個，以空白分隔，可省略)
    """
    key = os.environ.get("SETUP_KEY", "")
    if not key or arg("key") != key:
        return text("forbidden"), 403
    account, password = arg("account"), arg("password")
    if not account or not password:
        return text("需要 account 與 password"), 400
    db().execute(
        "INSERT INTO accounts (account, password, authority, admin_account) "
        "VALUES (?, ?, 2, '') ON CONFLICT (account) DO UPDATE SET "
        "password=EXCLUDED.password, authority=2, admin_account=''",
        (account, password),
    )
    for smd in arg("smd").split():
        register_smd(account, smd)
    db().commit()
    return text(f"OK：管理者 {account} 已建立/更新；機台：{smd_list(account) or '（無）'}")


# ---------------------------------------------------------------- 首頁與 QR Code 產生器（原本倉庫的功能）
@app.route("/")
def index():
    return jsonify({"status": "success", "message": "API running on Render!"})


@app.route("/health")
def health():
    try:
        db().execute("SELECT 1").fetchone()
        return jsonify({"status": "success", "db": "postgres" if USE_PG else "sqlite"})
    except Exception as e:  # noqa: BLE001
        return jsonify({"status": "error", "message": type(e).__name__}), 500


def build_schedule_code(tube: int, pills: int, time_hhmm: str) -> str:
    tubes = ["0"] * 9
    if 1 <= tube <= 9 and 0 <= pills <= 9:
        tubes[tube - 1] = str(pills)
    clean_time = "".join(ch for ch in (time_hhmm or "1200") if ch.isdigit())
    clean_time = (clean_time + "0000")[:4]
    return "".join(tubes) + clean_time


def make_qr_data_url(payload_str: str) -> str | None:
    if qrcode is None:
        return None
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=6,
        border=2,
    )
    qr.add_data(payload_str)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


@app.route("/api/qrcode", methods=["POST"])
def api_qrcode():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "未命名藥品").strip()
    tube = int(data.get("tube") or 1)
    pills = int(data.get("pills") or 1)
    time_code = str(data.get("time") or "1200").replace(":", "").strip()
    schedule13 = build_schedule_code(tube, pills, time_code)

    payload_obj = {
        "name": name,
        "tube": tube,
        "pills": pills,
        "time": time_code,
        "schedule": schedule13,
    }
    payload_str = json.dumps(payload_obj, ensure_ascii=False)
    data_url = make_qr_data_url(payload_str)

    return jsonify({
        "status": "success",
        "payload": payload_str,
        "schedule": schedule13,
        "image_data_url": data_url,
    })


GENERATOR_HTML = """
<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>智慧分藥機 QR Code 產生器</title>
  <script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
  <style>
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans TC", sans-serif;
      background: #f4f6f9;
      margin: 0;
      padding: 24px;
      color: #222;
    }
    .container {
      max-width: 520px;
      margin: 0 auto;
      background: #fff;
      border-radius: 14px;
      padding: 24px;
      box-shadow: 0 6px 24px rgba(0, 0, 0, 0.08);
    }
    h1 { font-size: 20px; margin: 0 0 16px; }
    .quick-btns { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
    .quick-btn {
      background: #eef3ff; color: #1d4ed8; border: 1px solid #bfdbfe;
      border-radius: 8px; padding: 6px 12px; font-size: 13px; cursor: pointer;
    }
    .field { margin-bottom: 14px; }
    label { display: block; font-size: 14px; font-weight: 600; margin-bottom: 6px; }
    input, select {
      width: 100%; box-sizing: border-box; padding: 10px 12px;
      border: 1px solid #cbd5e1; border-radius: 8px; font-size: 15px;
    }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    .actions { display: flex; gap: 10px; margin-top: 18px; }
    button.primary {
      flex: 1; background: #2563eb; color: #fff; border: none;
      border-radius: 8px; padding: 12px; font-size: 15px; font-weight: 600; cursor: pointer;
    }
    button.secondary {
      background: #0f766e; color: #fff; border: none;
      border-radius: 8px; padding: 12px 14px; font-size: 14px; font-weight: 600; cursor: pointer;
    }
    .qr-box {
      margin-top: 22px; padding-top: 18px; border-top: 1px dashed #cbd5e1; text-align: center;
    }
    #qrcode {
      display: inline-block; min-width: 210px; min-height: 210px;
      padding: 12px; background: #fff; border: 1px solid #e2e8f0; border-radius: 10px;
    }
    #qrcode img { width: 210px; height: 210px; display: block; margin: 0 auto; }
    .payload {
      margin-top: 12px; background: #f8fafc; border: 1px solid #e2e8f0;
      border-radius: 8px; padding: 10px; font-family: monospace; font-size: 13px;
      text-align: left; word-break: break-all;
    }
    .status { margin-top: 10px; font-size: 13px; color: #0f766e; min-height: 18px; }
  </style>
</head>
<body>
  <div class="container">
    <h1>藥單 QR Code 產生器</h1>

    <label>常用藥品快捷鍵</label>
    <div class="quick-btns">
      <button type="button" class="quick-btn" onclick="fillPreset('降血壓藥', 1, 1, '08:00')">降血壓藥 (08:00)</button>
      <button type="button" class="quick-btn" onclick="fillPreset('降血糖藥', 2, 1, '12:00')">降血糖藥 (12:00)</button>
      <button type="button" class="quick-btn" onclick="fillPreset('普拿疼', 3, 1, '18:30')">普拿疼 (18:30)</button>
      <button type="button" class="quick-btn" onclick="fillPreset('維他命B群', 4, 2, '09:00')">維他命B群 (09:00)</button>
    </div>

    <div class="field">
      <label for="medName">藥品名稱</label>
      <input id="medName" type="text" value="普拿疼" />
    </div>

    <div class="row">
      <div class="field">
        <label for="tubeNum">藥管編號 (1~9)</label>
        <select id="tubeNum">
          <option value="1">第 1 管</option>
          <option value="2">第 2 管</option>
          <option value="3" selected>第 3 管</option>
          <option value="4">第 4 管</option>
          <option value="5">第 5 管</option>
          <option value="6">第 6 管</option>
          <option value="7">第 7 管</option>
          <option value="8">第 8 管</option>
          <option value="9">第 9 管</option>
        </select>
      </div>

      <div class="field">
        <label for="pillCount">每次顆數 (1~9)</label>
        <select id="pillCount">
          <option value="1" selected>1 顆</option>
          <option value="2">2 顆</option>
          <option value="3">3 顆</option>
          <option value="4">4 顆</option>
          <option value="5">5 顆</option>
        </select>
      </div>
    </div>

    <div class="field">
      <label for="medTime">用藥時間</label>
      <input id="medTime" type="time" value="12:00" />
    </div>

    <div class="actions">
      <button type="button" class="primary" onclick="generateQR()">產生 QR Code</button>
      <button type="button" class="secondary" onclick="syncToDispenser()">同步至分藥機排程</button>
    </div>

    <div class="qr-box">
      <div id="qrcode"></div>
      <div class="payload" id="jsonPreview"></div>
      <div class="payload" id="codePreview"></div>
      <div class="status" id="statusMsg"></div>
    </div>
  </div>

  <script>
    function fillPreset(name, tube, pills, time) {
      document.getElementById("medName").value = name;
      document.getElementById("tubeNum").value = String(tube);
      document.getElementById("pillCount").value = String(pills);
      document.getElementById("medTime").value = time;
      generateQR();
    }

    function buildScheduleCode(tube, pills, timeStr) {
      const tubes = ["0","0","0","0","0","0","0","0","0"];
      const idx = parseInt(tube, 10) - 1;
      if (idx >= 0 && idx < 9) tubes[idx] = String(pills);
      const hhmm = (timeStr || "12:00").replace(":", "");
      return tubes.join("") + hhmm.padEnd(4, "0").slice(0, 4);
    }

    async function generateQR() {
      const name = document.getElementById("medName").value.trim() || "未命名藥品";
      const tube = parseInt(document.getElementById("tubeNum").value, 10);
      const pills = parseInt(document.getElementById("pillCount").value, 10);
      const timeVal = document.getElementById("medTime").value || "12:00";
      const timeCode = timeVal.replace(":", "");
      const schedule13 = buildScheduleCode(tube, pills, timeVal);
      const payloadStr = JSON.stringify({ name, tube, pills, time: timeCode, schedule: schedule13 });

      const qrContainer = document.getElementById("qrcode");
      qrContainer.innerHTML = "";

      try {
        const res = await fetch("/api/qrcode", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name, tube, pills, time: timeCode })
        });
        const data = await res.json();
        if (res.ok && data.image_data_url) {
          const img = document.createElement("img");
          img.src = data.image_data_url;
          img.alt = "藥單 QR Code";
          qrContainer.appendChild(img);
        } else if (typeof QRCode !== "undefined") {
          new QRCode(qrContainer, { text: payloadStr, width: 210, height: 210 });
        }
      } catch (e) {
        if (typeof QRCode !== "undefined") {
          new QRCode(qrContainer, { text: payloadStr, width: 210, height: 210 });
        }
      }

      document.getElementById("jsonPreview").textContent = "QR 內容 (JSON): " + payloadStr;
      document.getElementById("codePreview").textContent = "對應 13 碼排程: " + schedule13;
      document.getElementById("statusMsg").textContent = "";
    }

    async function syncToDispenser() {
      const tube = parseInt(document.getElementById("tubeNum").value, 10);
      const pills = parseInt(document.getElementById("pillCount").value, 10);
      const timeVal = document.getElementById("medTime").value || "12:00";
      const schedule13 = buildScheduleCode(tube, pills, timeVal);

      const res = await fetch("/api/set_schedule", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ schedule: schedule13 })
      });
      const data = await res.json();
      const statusEl = document.getElementById("statusMsg");
      statusEl.textContent = (res.ok && data.status === "success")
        ? "已更新分藥機排程為：" + data.schedule
        : "更新失敗：" + (data.message || "未知錯誤");
    }

    generateQR();
  </script>
</body>
</html>
"""


@app.route("/generator")
def generator_page():
    return render_template_string(GENERATOR_HTML)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
