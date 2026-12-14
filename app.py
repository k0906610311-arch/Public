import base64
from io import BytesIO
import json
import os
import re
from flask import Flask, jsonify, render_template_string, request

try:
    import qrcode
except ImportError:
    qrcode = None

app = Flask(__name__)

# 依機台 UID 儲存排程列表，例如: {"SMD-1ff1193": ["1000000000800", ...]}
schedules_by_uid: dict[str, list[str]] = {}
current_schedule = "1000000001200"


def extract_13_code_list(raw_value) -> list[str]:
    """從字串或清單中擷取合法的 13 碼數字排程（最多 6 筆）。"""
    if raw_value is None:
        return []

    items: list[str] = []
    if isinstance(raw_value, list):
        for entry in raw_value:
            items.extend(re.findall(r"\d{13}", str(entry)))
    else:
        text = str(raw_value).strip()
        if not text or text.upper() == "NODATA":
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                return extract_13_code_list(parsed)
            except Exception:
                pass
        items.extend(re.findall(r"\d{13}", text))

    return items[:6]


def get_param(names: list[str], default: str = "") -> str:
    """同時相容 JSON body、form 表單與 query string 參數。"""
    json_data = request.get_json(silent=True)
    if isinstance(json_data, dict):
        for name in names:
            if name in json_data and json_data[name] is not None:
                return str(json_data[name]).strip()

    for name in names:
        val = request.values.get(name)
        if val is not None:
            return str(val).strip()

    return default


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


@app.route("/")
def index():
    return jsonify({"status": "success", "message": "API running on Render!"})


@app.route("/savedata.php", methods=["GET", "POST"])
def save_dispenser_schedule():
    global current_schedule

    uid = get_param(["uid", "device_id", "buid", "id"])
    raw_sched = get_param(["data", "schedule", "schedules", "value", "payload"])

    # 若未指定欄位名稱，嘗試從 raw body 抓 13 碼數字
    if not raw_sched and request.data:
        raw_sched = request.data.decode("utf-8", errors="ignore")

    if not uid:
        return jsonify({"status": "error", "message": "缺少 uid"}), 400

    codes = extract_13_code_list(raw_sched)
    if codes:
        schedules_by_uid[uid] = codes
        current_schedule = codes[0]
        print(f">>> 儲存排程成功 UID: {uid} -> {','.join(codes)}")
        return jsonify({
            "status": "success",
            "uid": uid,
            "count": len(codes),
            "schedules": codes,
            "data": ",".join(codes),
        })

    # 若傳入空值或 CLEAR，清除該 uid 的排程
    schedules_by_uid.pop(uid, None)
    print(f">>> 已清除 UID 排程: {uid}")
    return jsonify({
        "status": "success",
        "uid": uid,
        "count": 0,
        "schedules": [],
        "data": "NODATA",
    })


@app.route("/getdata.php", methods=["GET"])
def get_dispenser_schedule():
    uid = (request.args.get("uid") or "").strip()
    if not uid:
        print(">>> 收到 /getdata.php 請求但缺少 uid，回傳 NODATA")
        return "NODATA", 200, {"Content-Type": "text/plain; charset=utf-8"}

    codes = schedules_by_uid.get(uid, [])
    if not codes:
        print(f">>> 收到分藥機連線，機器 UID: {uid}，查無排程，回傳 NODATA")
        return "NODATA", 200, {"Content-Type": "text/plain; charset=utf-8"}

    result = ",".join(codes[:6])
    print(f">>> 收到分藥機連線，機器 UID: {uid}，回傳排程: {result}")
    return result, 200, {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/api/set_schedule", methods=["POST"])
def set_schedule():
    global current_schedule
    data = request.get_json(silent=True) or {}
    schedule_code = str(data.get("schedule", "")).strip()
    uid = str(data.get("uid") or "").strip()
    if len(schedule_code) == 13 and schedule_code.isdigit():
        current_schedule = schedule_code
        if uid:
            schedules_by_uid[uid] = [schedule_code]
        return jsonify({"status": "success", "schedule": current_schedule})
    return jsonify({"status": "error", "message": "排程必須為 13 碼數字"}), 400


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