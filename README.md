# MuseHub

**Self-hosted messaging hub for multiple Muse (muse.ai) accounts and any number of AI models
(OpenAI-compatible APIs, NVIDIA NIM, Google Gemini).** Chat one-to-one like LINE or Telegram,
or pull several AIs into one group room and address them with `@mentions`. Mobile-first PWA,
password-protected, cookies and API keys encrypted at rest in a single SQLite file.

> Not affiliated with Meta or muse.ai. It speaks a reverse-engineered, unversioned protocol,
> which the service's terms may not permit — use it for personal purposes at your own risk.

多帳號 **Muse（muse.ai）** ＋各家 AI（OpenAI 相容 API、NVIDIA NIM、Google Gemini）的
自架通訊軟體。像 LINE／Telegram 一樣一對一私聊，也可以把多個 AI 拉進同一個群組，
用 `@點名` 指定誰回話。

- 手機優先的網頁介面，iPhone 可「加入主畫面」當 App（PWA）
- **⏰ 定時討論**：一句話＋時間表（每天／週一到週五／每週指定日／每隔 N 分鐘），
  可加**每日時段**（含跨夜）與**日期區間**（例：只在 09:00–13:30、12/15–12/20 之間跑）；
  「每隔幾分鐘」還能選**執行日**（每天／上班日週一到週五／自選星期，週末不跑）；
  時間到自動以你的身分送進聊天室，回覆照這個聊天室原本的規則走
- **長回覆不會被截斷**：Muse 慢慢寫的長回覆（中途想事情、跑工具）會等安靜 30 秒才收手，
  不會再停在半句
- **圖片與檔案**：📎 上傳、貼上剪貼簿圖片、氣泡內看圖／播影片、下載附件；
  AI 產生的圖片／影片也會自動存回 MuseHub 顯示
- **槽位帳號一看就懂**：設定頁的機器人卡片顯示登入用的 Email／帳號（`📧 …`），
  Email 自動登入成功後自動記住，也能在編輯視窗手動補填或修改
- 桌機雙欄配置、深／淺色自動切換
- 後台管理 10 個 Muse 帳號名額 ＋任意數量 API 機器人，每個都有「測試連線」
- 登入密碼保護（**預設不設**，要保護時在「設定 → 🔑 登入密碼」設定）；Cookie／API Key 加密儲存在伺服器
- SQLite 單一檔案，備份就是複製 `data/musehub.db`
- Docker（amd64／arm64）或純 Python（systemd）兩種部署方式
- Windows 單檔執行檔 `MuseHub.exe`（雙擊即用、獨立視窗＋系統匣、手機掃 QR Code 就能連）

---

## Windows 桌面版（下載執行檔，雙擊就用）

不想碰 Docker 或 Python 的話，用預先編譯好的單檔版本（**v1.4.0 起是獨立視窗版，v1.4.1 起預設免密碼**）：

1. 到 [Releases › windows-latest](https://github.com/chungvpn/musehub/releases/tag/windows-latest)
   下載 `MuseHub-win64.zip`，解壓縮到一個你寫得進去的資料夾（不要放 `C:\Program Files`）。
2. 雙擊 `MuseHub.exe` → 直接開一個 **MuseHub 自己的視窗**（Edge WebView2，沒有網址列、
   沒有黑色終端機）。第一次啟動會自動產生 `.env`（只有加密金鑰），**預設沒有登入密碼，
   開啟就直接進主畫面**；要保護時按「設定 → 🔑 登入密碼」自己設定。
3. **關視窗不會關程式**：按右上角 `X` 會縮到右下角系統匣，背景伺服器、Muse 連線都還在。
   要真的結束：系統匣圖示右鍵 →「結束 MuseHub」。
4. **手機連線**：預設只聽 `127.0.0.1`（手機連不進來）。要用手機，在視窗右上角「⚙ 設定 →
   📱 手機區網連線」打開開關，設定頁會出現手機網址與 **QR Code**，用相機掃一下即可；
   第一次開啟若跳出 Windows 防火牆通知，請勾「私人網路」再按「允許存取」。
   開關狀態會寫回 `.env`（`HUB_LAN_ENABLED=1`），下次啟動照舊。
5. iPhone 可 Safari → 分享 → 加入主畫面，當 App 用。

資料都放在執行檔旁邊：`.env`（密碼／加密金鑰／區網開關）與 `data\`（`musehub.db`、
`uploads\`、`musehub.log`）。**備份＝複製整個資料夾**，換電腦也是整包搬過去。

| 需求 | 做法 |
|---|---|
| 換連接埠 | `MuseHub.exe --port 8081`（或設 `HUB_PORT`） |
| 一啟動就開放區網 | `.env` 設 `HUB_LAN_ENABLED=1`（或 `MuseHub.exe --host 0.0.0.0`） |
| 只給本機用 | 預設就是；或 `MuseHub.exe --host 127.0.0.1` |
| 換資料位置 | `MuseHub.exe --data-dir D:\MuseHubData`（或 `HUB_DATA_DIR`） |
| 不開視窗、只跑伺服器 | `MuseHub.exe --no-browser`（或 `HUB_NO_BROWSER=1`，CI 的 smoke test 用這個模式） |
| 忘記密碼 | 關掉 MuseHub，`sqlite3 data\musehub.db "DELETE FROM kv WHERE key LIKE 'auth.password%';"` 後重開，就會回到免密碼（先備份 `data\`）。刪掉整個 `data\` 也會回到免密碼，但機器人與對話都不見 |
| 開機自動啟動 | Win+R → `shell:startup` → 放 exe 的捷徑 |

視窗走 Windows 內建的 **Edge WebView2**（`pywebview`）；極少數沒有 WebView2 的電腦會自動
退階成 Edge／Chrome 的 `--app=` 獨立視窗，伺服器照樣跑在系統匣。Muse 的 Email 自動登入
也是驅動系統內建的 **Microsoft Edge**（其次 Google Chrome），所以執行檔不必內建 200 MB 的
Chromium；兩者都沒有時才提示改用手動貼 Cookie。

`MuseHub.exe` 由 GitHub Actions 在 `windows-latest` 上編譯：跑完測試、用 PyInstaller
打包，再**在 runner 上實際啟動 exe 並呼叫 `http://127.0.0.1:8080/healthz`**，通過才發佈
（`.github/workflows/build-windows.yml`）。

---

## 1. 部署（Docker，一個指令）

```bash
# 1) 取得專案
git clone https://github.com/chungvpn/musehub.git
cd musehub

# 2) 建立設定檔（至少改 HUB_PASSWORD 與 HUB_SECRET）
cp .env.example .env
nano .env
#   HUB_PASSWORD=你的長密碼
#   HUB_SECRET=$(openssl rand -hex 32)

# 3) 啟動（第一次會建置 image，ARM64 直接原生建置）
docker compose up -d --build

# 4) 看狀態
docker compose ps
curl -s http://127.0.0.1:8080/healthz
```

看到 `{"ok":true,...}` 就代表服務起來了。

### 接上 Nginx Proxy Manager

1. NPM → **Hosts → Proxy Hosts → Add Proxy Host**
2. Domain：`musehub.example.com`（換成你自己的網域，記得在 DNS 加上 A 記錄指到主機）
3. Scheme `http`、Forward Hostname 依 NPM 的執行方式擇一：
   - NPM 在 Docker、與本服務同一個 network：`musehub`、Port `8080`
   - 不同 network：主機 IP（例如 `172.17.0.1` 或 `172.22.0.1`）、Port `8080`
   - 預設 `HUB_BIND=0.0.0.0`，NPM 用主機 IP（`172.17.0.1`、`172.22.0.1` 或對外 IP）即可連到
   - 對外防火牆請只開 80／443，`8080` 不要對外開放
4. 勾選 **Block Common Exploits**、SSL 選 **Request a new SSL Certificate**（Let's Encrypt）
5. 存檔後開 `https://musehub.example.com`，輸入 `HUB_PASSWORD` 登入

> WebSocket／SSE：本服務用 Server-Sent Events（`/api/events`），NPM 預設就會轉發；
> 若你在進階設定加了 buffering，請把 `/api/events` 的 proxy buffering 關掉。

### 不用 Docker 的備援做法

```bash
cd musehub
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export HUB_PASSWORD='...' HUB_SECRET='...' MUSEHUB_DB="$PWD/data/musehub.db"
uvicorn app.main:app --host 127.0.0.1 --port 8080
```

要常駐可參考 `deploy/musehub.service`（systemd）。

---

## 2. 第一次設定

### 2-1 自動登入（Email 驗證碼／密碼，推薦）

MuseHub 內建無頭瀏覽器登入，不用自己開 DevTools 抓 Cookie：

1. ⚙ 設定 → 選一個 `Muse 0x` → **編輯**
2. 在「📧 Email / 密碼登入（自動抓 Cookie）」輸入該帳號的 **Email 或手機號碼**
3. 按「寄送驗證碼 / 下一步」，到信箱（含垃圾郵件）找 **6 碼驗證碼** 填入；
   若該帳號有設密碼，欄位會改成「輸入 Muse 密碼」
4. 按「完成登入並儲存」→ 系統自動把 `hatch_sess` 等 Cookie 加密存進這個槽位

每個槽位各自使用完全隔離的瀏覽環境（等同各自一個 Chrome 設定檔），所以 10 個帳號互不干擾；
驗證碼視窗閒置 5 分鐘會自動關閉，按「取消登入」也會立刻關掉。
（此功能需要容器內有 Chromium；本專案的 Dockerfile 已安裝，只需要多一點建置時間與約 1 GB 映像空間。）

v1.4.2 起會等 muse.ai 真正載入完成才填寫與送出（muse.ai 是即時渲染的頁面，太早送出會被清空），
第一次按「下一步」若沒進入驗證碼頁會自動再送一次；Windows 桌面版也改用 Edge／Chrome 原本的
瀏覽器識別（不再假裝是 Linux 瀏覽器），避免被防機器人機制攔下。

### 2-2 手動貼 Cookie（備援）

1. 瀏覽器登入 <https://muse.ai/>
2. 打開 DevTools（F12）→ **Application → Cookies → https://muse.ai**
3. 找到 `hatch_sess`、`hatch_gw`、`datr`（有 `hatch_vml`、
   `hatch_native_auth_device` 也一起），組成一行：
   `hatch_sess=...; hatch_gw=...; datr=...`
   （也可以直接貼 cookie 匯出工具給的 JSON，或 Netscape `cookies.txt` 的內容，
   系統會自動整理）
4. MuseHub → ⚙ 設定 → 選一個 `Muse 0x` → **編輯** → 貼上 → **儲存並測試**
5. 顯示「連線成功：VM ...」就完成。重複貼滿你要用的帳號。

> Cookie 等於帳號登入權。只在 MuseHub 裡貼、不要傳給別人。
> 失效時（多半是換 IP 或太久沒用）「測試」會顯示「Cookie 已失效」，重新匯出再貼一次即可。

### 2-3 加入其他家的模型

| 類型 | 需要填 | 說明 |
|---|---|---|
| OpenAI 相容 | Base URL、模型、API Key | 支援 OpenAI、OpenRouter、LM Studio、Ollama `/v1` 等 |
| NVIDIA NIM | Base URL `https://integrate.api.nvidia.com/v1`、模型（例如 `meta/llama-3.1-70b-instruct`）、`nvapi-` Key | 免費額度即可用 |
| Google Gemini | 模型（預設 `gemini-2.5-flash`）、`AIza...` Key | Google AI Studio 取得 |
| 測試回聲 | 不用設定 | 先確認介面與群聊流程，不用花任何額度 |

---

## 3. 使用方式

### 一對一
右上「＋」→ **1 對 1** → 選一個機器人。同一個機器人只會有一個私人對話。

### 群組
右上「＋」→ **群組** → 取名、勾選成員、選「沒被 @ 點名時」的行為：

| 模式 | 行為 |
|---|---|
| **不自動回**（預設） | 只有 `@某人` 時才回，最省額度 |
| **指定預設成員回** | 沒點名時由指定成員回覆 |
| **全員輪流回** | 每位成員依序各回一次（一輪，不會無限互回） |
| **自動討論（全員 2 輪）** | 每位成員依序發言兩輪（A → B → A → B），第二輪會接續別人的觀點 |

在輸入框打 `@` 會跳出成員清單，最上方是 **@all（全員討論 2 輪）**，點一下即可點名；
輸入框旁的 `@all` 按鈕可一鍵插入。`@all` 或群組開啟「自動討論」時，每位成員會依序
發言兩輪並帶入完整前後文；按 ■ 停止會立刻中斷還沒開始的輪次。
機器人回覆時看到的是 `[發言者]: 內容` 形式的完整對話，
所以它們能接續彼此的說法，但**只有你發言才會觸發回覆**，不會互相洗版。

回覆跑到一半想停：輸入框左側的 ■ 按鈕（只停止，不會刪訊息）。

### 圖片與檔案

輸入框左邊的 **📎** 可以一次選多個檔案，也可以直接在輸入框 **貼上剪貼簿裡的圖片**。
選好後，輸入框上方會出現縮圖／檔名列，按 `×` 可移除；按送出就會跟訊息一起送給這一輪
回覆的 AI。

| 類型 | 格式 | 顯示方式 |
|---|---|---|
| 圖片 | jpg、jpeg、png、gif、webp | 氣泡內縮圖，點一下全螢幕預覽 |
| 影片 | mp4、webm、mov、m4v | 氣泡內 `<video>` 播放 |
| 音訊 | mp3、wav、m4a、ogg、aac | 氣泡內播放器 |
| 文件 | pdf、txt、md、csv、json、zip、docx、xlsx、pptx… | 檔名＋大小下載連結 |

- 單檔上限預設 **25 MB**（`HUB_MAX_UPLOAD_MB` 可改）。超過會在選檔時就提示，
  伺服器端也再檢查一次。
- 附件存在 `data/uploads/年/月/`，資料庫只記中繼資料；讀取一定要登入，
  `GET /api/media/{id}` 不會變成公開圖床。
- 各家的送法：OpenAI 相容把圖片轉 `image_url` data URL、文字檔內嵌內容；
  Gemini 用 `inlineData`（也支援 PDF）；Muse 圖片以 base64 內嵌在 `chat.stream`，
  檔案則用 `POST /fs/write` 寫進 VM 的 `workspace/uploads/`，再以 Muse 自己的
  `[file:<mime> workspace/…]` 標記告知 agent。
- Muse 產生的圖片／影片會在文字回覆後約 20 秒單獨出現；MuseHub 會在背景輪詢歷史、
  透過 Noise 通道 `GET /media/raw/...` 抓回來存成附件，並即時更新氣泡。

### 定時討論（⏰）

聊天室標頭右邊的 **⏰** 可以幫這個對話排「時間到就自動說話」。時間一到，MuseHub 會把
你寫的那句話**以你的身分**送進聊天室，之後的回覆流程跟手動送出完全一樣（`@all`、
自動討論 2 輪、歷史、即時推播都相同），所以排程不必另外設定誰回話。

- **＋ 新增定時** → 寫內容（群組要打 `@all` 或 `@成員`，不然沒有成員會回）→ 選重複方式：
  **每天**、**週一到週五**、**每週指定日**、**每隔幾分鐘** → 存。名稱選填，
  會顯示在清單那一列。
- **執行日（只在「每隔幾分鐘」時出現）**：間隔模式照時間跑，但可以限哪幾天：
  - **每天**（預設）：跟之前一樣，包含週末。
  - **上班日（週一到週五）**：週六、週日整天不跑。例如「上班日、09:00–13:30、每 60 分鐘」
    ＝週一到週五的 09:00、10:00、11:00、12:00、13:00；週五 13:00 之後直接跳到**週一 09:00**，
    不會在週末空轉。
  - **自選星期**：一～日自己勾（例如只勾二、四）。
  - 跨夜時段以**開始的那一天**為準：週五 21:30–週六 04:00 是週五的場次，會跑完；
    週六 21:30 就不開場。
- **有效區間（選填，留空不限）**：有些討論只在特定時間有意義。
  - **每日時段** `開始時間`～`結束時間`（`09:00`～`13:30`），也可以跨夜（`21:30`～`04:00`）；
    只填一邊就是「到午夜」或「從午夜開始」。
  - **日期區間** `開始日期`～`結束日期`（`2026-12-15`～`2026-12-20`），同樣可以只填一邊。
  - `每隔幾分鐘` ＋ 時段：時段內照間隔走，下一步會跨出結束時間就跳到**隔天的開始時間**；
    例如「每 60 分鐘、09:00–13:30」＝ 09:00、10:00、11:00、12:00、13:00，然後隔天 09:00。
  - 每天／週一到週五／每週指定日 ＋ 時段：那個固定時間必須落在時段內（否則會回「時間需在有效時段內」）。
  - 過了 `結束日期` 就不再跑：清單那一列變成 **已結束**，不會每天空轉。
- 每一列都有 **▶（立即執行一次）**、**暫停／啟用**、**編輯**、**刪除**。▶ 只是測試，
  不會改下次時間、也不計次數，可以設定完先試一次。- 標頭 ⏰ 右上角的小藍點＝這個聊天室有啟用中的排程；每一列會顯示**下次**與**上次**的結果，
  失敗的短原因直接寫在列上（≤ 45 字），完整錯誤在 `data/musehub.log`。摘要列會直接把
  有效區間寫出來，例如 `每 60 分鐘（09:00–13:30・12/15–12/20）`。
- 時間以 **UTC+8（台北／上海）** 計算（`timezone` 可用 `Asia/Shanghai`、`Asia/Taipei`、
  `Asia/Tokyo`、`Asia/Seoul`、`UTC`）。排程存在 `data/musehub.db` 的 `scheduled_tasks` 表，
  重開程式照樣有效。
- **不會重複觸發**：每個時段只會被搶下一次（SQLite 條件式 `UPDATE`），重開程式、
  同一台電腦開兩個視窗都不會送兩次。程式關著期間錯過的時間，只有晚 **15 分鐘**內
  會補送一次，更久的直接跳到下一個時段（`HUB_SCHEDULE_GRACE` 可改），
  不會一開機就把早上的問題補問五次。
- 刪掉聊天室，它的排程也一起消失。
- 排程在背景跑只會更新 ⏰ 的小藍點與清單內容，**不會自己彈窗**：清單只有你按 ⏰ 才會打開，
  關掉就收乾淨（1.4.7 修掉「排程一觸發、清單自己跳出來擋在畫面中間」的問題）。

### iPhone 加入主畫面
Safari 開你的 MuseHub 網址（例如 `https://musehub.example.com`）→ 分享 → **加入主畫面**。
之後從主畫面開啟就是全螢幕 App（有離線殼層，登入狀態會保留）。

### 登入密碼（設定／修改）
右上「⚙ 設定」→ 標題列「新增機器人」旁邊的 **🔑 登入密碼**，會進到專門的密碼頁：

- **目前沒有密碼**（全新的桌面版安裝）：頁面顯示「目前未設定登入密碼（開啟即直接進入）」，
  只要填新密碼（至少 6 碼）與確認新密碼 →「設定登入密碼」。設定後這個瀏覽器會自動拿到
  登入 cookie，不會被踢回登入頁；手機等其他裝置下一次連線就要輸入密碼。
- **已經有密碼**：填目前密碼、新密碼、確認新密碼 →「修改登入密碼」。

新密碼以 PBKDF2-SHA256（20 萬輪＋隨機 salt）雜湊後存進 `data/musehub.db` 的 `kv` 表
（`auth.password_hash`），優於 `.env` 的 `HUB_PASSWORD`；
所以 `docker compose up -d --build` 重建容器也不會還原成舊密碼，也不必把新密碼明文寫進 `.env`。
想改回由 `.env` 決定（或回到免密碼）：`sqlite3 data/musehub.db "DELETE FROM kv WHERE key LIKE 'auth.password%';"` 後重啟。

桌面版 (v1.4.1) 預設免密碼：`.env` 裡沒有 `HUB_PASSWORD`、資料庫也沒有雜湊時，開啟就直接進入。
若你開放「手機區網連線」而還沒設密碼，設定頁會提醒「同一個 Wi-Fi 的手機連進來可以直接使用」。
從 v1.4.0 升級時，舊版自動產生在 `.env` 的那組 `HUB_PASSWORD`（帶 `HUB_PASSWORD_AUTO=1`
標記）會在啟動時自動被註解停用，不會再要求你輸入沒選過的密碼。

---

## 4. 設定項目（環境變數）

| 變數 | 預設 | 說明 |
|---|---|---|
| `HUB_PASSWORD` | 伺服器部署必填 | 桌面版預設不設（免密碼直接進入）。伺服器／Docker 部署未設定會拒絕啟動（要免密碼須明確設 `HUB_ALLOW_NO_PASSWORD=1`）。在設定頁設定或改過密碼後，DB 內的雜湊優先 |
| `HUB_SECRET` | 由密碼衍生 | 加密 Cookie／API Key 與簽署登入 cookie。**建議固定設定**，換掉後已存金鑰需重貼 |
| `HUB_USER_NAME` | `使用者` | 對話中顯示的你的名稱 |
| `MUSEHUB_DB` | `/data/musehub.db` | SQLite 路徑 |
| `HUB_PORT_HOST` | `8080` | docker-compose 對外連接埠 |
| `HUB_BIND` | `0.0.0.0` | 對外綁定位址；NPM 走 host network 時可改 `127.0.0.1` |
| `HUB_UID`／`HUB_GID` | `1000` | 容器執行身分，需與 `data/` 擁有者一致（deploy.sh 自動填） |
| `MUSE_REPLY_TIMEOUT` | `240` | 等 Muse 回覆的上限（秒） |
| `MUSE_POLL_INTERVAL` | `1.5` | 讀取 Muse 對話的間隔（秒） |
| `MUSE_QUIET_SECONDS` | `30` | 回覆安靜多久視為完成（秒）。Muse 寫長回覆中途會停一下（想事情、呼叫工具），停得比這個久才會被當成講完；1.4.8 起預設從 6 秒改成 30 秒 |
| `HUB_REPLY_WATCHDOG` | 自動 | 單次回覆的硬上限（秒）；`0`＝`MUSE_REPLY_TIMEOUT`／`API_REPLY_TIMEOUT` 較大者 + 60。模型卡住時只讓該則回覆逾時，不會鎖住整個聊天室 |
| `HUB_HISTORY_LIMIT` | `50` | 送給模型的最後訊息數 |
| `HUB_MAX_REPLIES` | `20` | 一則發言最多觸發幾個機器人（`@all`／自動討論不受此限，固定跑完 2 輪） |
| `HUB_MAX_UPLOAD_MB` | `25` | 單一附件的上限（MB）；前端的提示與伺服器檢查共用這個值 |
| `HUB_UPLOAD_DIR` | `<DB 目錄>/uploads` | 附件存放位置（Docker 下是 `/data/uploads`） |
| `MUSE_MEDIA_TIMEOUT` | `120` | 等 Muse 產生圖片／影片的背景監看秒數 |
| `MUSE_MEDIA_IDLE` | `25` | 收到最後一個生成檔案後再等幾秒就收工 |
| `MUSE_LOGIN_TTL` | `300` | Email 自動登入的驗證碼視窗可閒置幾秒（逾時自動關閉） |
| `HUB_PUBLIC_URL` | — | 對外網址；`https://` 開頭會讓 cookie 加上 Secure |
| `HUB_ALLOW_NO_PASSWORD` | `0` | 允許在沒有 `HUB_PASSWORD` 的情況下啟動（桌面版入口會自動設 `1`）。公開主機請勿開啟 |
| `HUB_PORT` | `8080` | 桌面版監聽的連接埠（也可用 `--port`；Docker 用 `HUB_PORT_HOST`） |
| `HUB_NO_BROWSER` | `0` | 桌面版設 `1`＝不開視窗，只在終端機跑伺服器（CI smoke test 用這個模式） |
| `HUB_LAN_ENABLED` | `0` | 桌面版是否開放區網（`0`＝只聽 `127.0.0.1`）；設定頁的「手機區網連線」開關會自己寫回這一行 |
| `HUB_DATA_DIR` | `<exe 旁的 data>` | 桌面版資料夾（資料庫、上傳檔）；也可用 `--data-dir` |
| `HUB_ENV_FILE` | `<exe 旁的 .env>` | 桌面版讀寫的設定檔位置 |
| `HUB_COOKIE_SECURE` | 依請求 | `1` 強制 session cookie 加 `Secure`；留空＝HTTPS 請求才加，區網 `http://192.168.x.x` 才登得進去 |
| `HUB_SCHEDULE_TICK` | `20` | 定時討論每隔幾秒檢查一次有沒有到點 |
| `HUB_SCHEDULE_GRACE` | `15` | 錯過幾分鐘內還會補跑一次；更久的直接跳到下一個時段，不會補問一輪 |

---

## 5. 運作原理（Muse 直連協定）

Muse 沒有公開 API。MuseHub 走的是社群逆向出來的網頁協定：

```
Cookie → POST muse.ai/api/auth/check   → access_token
       → GET  muse.ai/api/session      → 你的個人 VM id
       → POST muse.ai/api/hatch/token  → 一次性通道權杖
       → wss://hatch.metaaivm.com/v1/noise  (Noise_XX_25519_AESGCM_SHA256)
       → protobuf 封包 → VM 上的 /chat/stream、/chat/history、/session/start
```

- 每個 Muse 帳號一條加密通道，請求序列化避免互搶。
- 每個聊天室透過 `/session/start` 建立**獨立的 Muse 對話**（可在機器人設定改成共用主對話）。
- 回覆沒有 token 串流：`/chat/stream` 送出不等待，再輪詢 `/chat/history`，
  把長出來的文字即時推給前端（所以是「一段一段」出現，不是逐字）。
- 群組的 `@` 與自動回覆規則由本服務調度，Muse 端只看到整理好的對話。

> 這是非官方協定，Meta 更新前端就可能失效；條款上屬灰色地帶，建議只作為個人使用。

---

## 6. 安全與維運

- 服務前面一定要有 HTTPS（NPM + Let's Encrypt）；登入 cookie 為 `HttpOnly`，
  在 `https` 下會加 `Secure`。
- 所有 Cookie／API Key 以 `HUB_SECRET` 派生金鑰加密（Fernet）後才寫入 SQLite，
  API 只回傳「是否已設定」，不會回傳內容。
- 沒有設定密碼時（桌面版預設）開啟即進入；一旦設定密碼，所有裝置都要登入，線上部署的
  `HUB_PASSWORD` 也照舊強制驗證。
- 登入有速率限制（10 分鐘內 8 次失敗即鎖）；修改密碼同樣計入。
- 在介面修改的密碼只存 PBKDF2 雜湊（不存明文）；目前密碼驗證失敗回 `401`，
  新舊不一致或不足 6 碼回 `400`，且都需要登入 session 與 `X-MuseHub: 1` 標頭。
- 寫入類 API 需要 `X-MuseHub: 1` 標頭（配合 `SameSite=Lax` 阻擋 CSRF）。
- 備份：`cp data/musehub.db data/musehub.db.bak`（或整包 `data/`）。
- 更新：解開新版本 → `docker compose up -d --build`，資料在 volume 裡不會動。
- 日誌：`docker compose logs -f --tail=100`
- 請維持**單一 process**（預設就是）；多 worker／多 replica 會讓即時事件與群組調度不同步。

### 疑難排解

| 症狀 | 原因與處理 |
|---|---|
| 測試顯示「Cookie 已失效」 | 重新登入 muse.ai、重新匯出 cookie（要有 `hatch_sess`） |
| 「VM 暫時無法連上 / HTTP 502」 | Muse 的 VM 在休眠或重啟；系統會自動喚醒重試，稍後再試 |
| 回覆錯誤出現 `Failed to WS_SEND, curl: (55) Connection reset by peer` | 1.3.2 之前的版本會把這個原始錯誤直接顯示，而且壞掉的通道會被一直重用，該帳號之後每一則都失敗。1.3.2 起通道斷線會自動重建並重試一次（送出階段失敗可直接重送；讀取階段只有 GET／冪等請求重試），並以繁體中文說明；通道最多重用 200 秒 |
| 排程一觸發，定時討論的清單就自己跳出來擋住畫面 | 1.4.7 之前的版本：彈窗關掉只是收起來、內容還留在頁面上，排程每次在背景跑（`schedules.changed`）就把它當成「還開著」而重新打開。1.4.7 起只有你按 ⏰ 才會開，關掉時內容也一起清掉 |
| 設定頁按「測試」之後被踢回登入頁 | 1.4.8 之前：測試 API 遇到該 Muse 帳號 Cookie 失效回 401 時，前端把它當成 MuseHub 自己的登入過期而登出。1.4.9 起「測試」不觸發登入過期處理，留在設定頁顯示短錯誤；PWA 快取也換新（`musehub-v20`） |
| 回覆講到一半就斷掉（例如停在「結論：」或「我」），Muse 網頁上其實還在寫 | 1.4.7 之前：Muse 用 `status="streaming"` 標示「還在寫」，舊版把任何非空白的 status 都當成「已完成」，回覆只要安靜 2 秒就收手，長回覆就被截在半句。1.4.8 起只有 `status` 真的是 `complete`（或 `true`）才算完成、2 秒就收；還在寫的會等安靜 30 秒（`MUSE_QUIET_SECONDS`），而且一次讀 50 則事件，長回覆中間的工具／進度事件不會把回覆擠出窗外。升級後舊 `.env` 若還寫著 `MUSE_QUIET_SECONDS=6`，請刪掉那一行（或改成 30）；用 `bash deploy.sh` 升級會自動幫你改 |
| 回覆很久沒出現 | 先看 `/healthz`；再看 `docker compose logs`。若帳號方案有限制，Muse 網頁上通常看得到該對話仍在執行 |
| 一則卡在「思考中」、之後的訊息也都沒人回 | 1.3.1 起每次回覆都有硬上限（`HUB_REPLY_WATCHDOG`，預設約 5 分鐘）：卡住的那則會被標成「回覆逾時」，後面的訊息照常回。若整頁停住，重新載入即可；日誌會有一行 `reply watchdog fired` 或 `reply failed` 標明聊天室與訊息 |
| 群組沒人回 | 模式是「不自動回」且沒 `@`；打 `@成員名`、`@all`，或用「全員輪流回／自動討論」 |
| 想清掉某個 Muse 對話 | 到 Muse 網頁刪除該 session，MuseHub 下次回覆會自動建新的 |
| 換了 `HUB_SECRET` 後全部要重貼 | 這是預期行為；金鑰換了舊密文解不開 |

---

## 7. 開發與測試

```bash
pip install -r requirements.txt
pip install pytest pytest-asyncio
pytest -q
```

Windows 執行檔（需在 Windows 上執行，或交給 GitHub Actions）：

```powershell
python -m pip install pyinstaller
python -m PyInstaller --noconfirm --clean packaging/musehub.spec   # → dist\MuseHub.exe
.\dist\MuseHub.exe                                                # 雙擊效果相同
.\dist\MuseHub.exe --version
```

不想自己編譯也可以推上 GitHub，`.github/workflows/build-windows.yml` 會在
`windows-latest` 上跑測試、編譯、啟動 exe 打 `/healthz`，再把 `MuseHub-win64.zip`
發佈到 release `windows-latest`。

測試涵蓋：登入／cookie 簽章、Cookie 解析、Noise 握手與 framing（用假的 gateway
跑真的 Noise + protobuf）、分塊回應重組、Muse 回覆輪詢與 session 建立、
OpenAI／Gemini 串流解析、`@` 點名與群組調度、`@all`／自動討論的兩輪順序與
停止中斷、只有自己的發言是 assistant 角色、完整前後文帶入、錯誤處理、停止回覆、
Email 自動登入（以假 Playwright 驗證兩階段、驗證碼／密碼、取消與逾時清理）、
預設 Playwright loader 真的交出可 `start()` 的 context manager（回歸測試，
避免 1.2.0 把 `async_playwright` 函式本身當成 factory 而全部回 503）、
手機輸入列的排版契約（自動討論膠囊獨自一排、輸入框／停止／送出同一排不換行、
獨立 `@all` 按鈕已移除但 `@` 選單仍保留全員討論）、
定時討論（每天／週一到週五／每週指定日／每隔 N 分鐘的 `next_run_at` 計算、UTC+8
時區換算、CRUD 與驗證、到點觸發走在原本的 Hub 流程上、同一時段只觸發一次、
錯過時段只略過不補、錯誤回寫成短訊息、lifespan 真的把背景迴圈跑起來）、
有效區間（同時段與跨夜時段的 `next_run_at`、跨時段邊界跳到隔天、日期區間的
開始／結束／到期、到期後排程自動停止、`interval` 與時段合併、v1.4.4 資料庫自動補欄位）、
間隔模式的執行日（上班日週五 13:10 之後直接跳到週一 09:00、自選星期、沒有時段時整天往後推、
跨夜場次算開場那一天、`slot_is_allowed` 不在非執行日補跑、摘要寫出週一到週五、
建立／修改／清空與短錯誤訊息）、
背景排程變化不彈窗（`schedules.changed` 在清單關著時不得重開彈窗、`closeModal` 清空內容，
1.4.7 回歸測試；`tools/check_schedules.py` 另外在真的 Chromium 裡製造一次背景變化驗證）、
長回覆不被截斷（`status="streaming"` 不算完成、中途停頓要等滿 `MUSE_QUIET_SECONDS` 才收、
`status="complete"` 仍然很快結束、50 則事件的視窗不會把回覆擠掉、預設安靜窗 30 秒，
1.4.8 回歸測試）、
槽位帳號標籤（舊資料庫自動補 `account_label` 欄位、CRUD 與 160 字上限、
Email 登入成功自動寫入並推播 `bot.updated`、卡片與編輯視窗顯示、
按「測試」不觸發登入過期，1.4.9 回歸測試）、
以及啟動 uvicorn 的即時伺服器煙霧測試。
桌面版另有：區網 HTTP 下 session cookie 不加 `Secure`（https 時加、`HUB_COOKIE_SECURE`
可強制）、`sys.frozen` 時 `app/static` 與 `data/` 的路徑解析、零設定 `.env` 產生、
區網 IP 偵測與 QR Code、以及 Chromium→Edge→Chrome 的瀏覽器退階鏈。

專案結構：

```
app/
  main.py            FastAPI 路由（登入、bot/room CRUD、SSE）
  paths.py           原始碼／PyInstaller 共用：static 與 data/ 的路徑解析
  hub.py             群組調度、提示組裝、事件匯流排
  scheduler.py       定時討論：時間計算（含執行日／每日時段／日期區間）、到點觸發、補跑與去重
  db.py              SQLite schema 與存取
  security.py        密碼、session cookie、加密
  muse/protocol.py   Muse Noise 通道（HTTPS bootstrap → WebSocket → protobuf）
  muse/proto.py      以程式碼建構的 protobuf descriptor
  muse/browser_login.py  無頭 Chromium Email／密碼登入 → 自動抓 Cookie
  providers/         muse / openai 相容 / gemini / demo
  static/            單頁前端（HTML/CSS/JS）＋ PWA
desktop_entry.py     桌面版入口：零設定 .env（只產生 HUB_SECRET）、獨立視窗＋系統匣、舊版密碼停用
app/desktop.py       區網開關（.env 記憶、重新綁定 127.0.0.1 ↔ 0.0.0.0）與本機 QR Code
app/desktop_api.py   /api/desktop/lan 系列端點（只有桌面版註冊）
packaging/           PyInstaller spec（console=False）、Windows 圖示、壓縮檔內的使用說明
.github/workflows/   Windows 編譯＋實機 smoke test
tests/               375 個自動化測試（含 2 個平台限定的測試）
```

---

## 8. 授權與致謝

Muse 直連協定的實作參考並改寫自：

- [nikships/muse-cli](https://github.com/nikships/muse-cli)（MIT, Copyright (c) 2026 Nik Ships）
- [TriTue2011/muse2api](https://github.com/TriTue2011/muse2api)（MIT）

本專案為個人自用工具，與 Meta／muse.ai 無關。使用前請自行評估服務條款風險。
