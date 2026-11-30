# BANANAMV 同步交接檔（給接手的 AI）

更新：2026-11-30（Asia/Taipei）
**動手前先讀完這份。這裡列的設計都是作者確認過、有測試保護的；看起來「怪」的地方多半是刻意的。**

---

## 0. 版本與分支（最重要）

| 分支 | 版號 | 用途 | 規則 |
|---|---|---|---|
| `experiment/rtx5070-480p-local` | ≥ `c86b8ac`（以 `git log -1` 為準） | 作者本機 RTX 5070 12GB 版（9B + 35B） | 所有新功能只進這裡 |
| `main` | `bfcb812` | 線上版／Colab，**只有 9B** | **不要動**。線上跑不動 35B |

- 作者說「改本機版就好」＝只改 `experiment/rtx5070-480p-local`。
- 流程：開新分支 → PR 進 `experiment/rtx5070-480p-local` → **驗證通過，且符合 GitHub 分支要求後，自動合併**。
- 每次推送／合併都要回報各分支的 commit hash。
- 不要從舊版號（如 `0233aae`、`7446ac510`）開分支；一律從遠端 `experiment/rtx5070-480p-local` 最新 commit 開。
- 合併後順手在下方「合併紀錄」補一行（PR 編號 + 合併後版號）。

## 1. 測試

```
python3 -m unittest discover -s tests     # PR #76 驗證 541 tests 全過
```
- `tests/check_ui.cjs` 第一個 assert（Pass 2 sparse default）是**已知的舊失敗**，與後續改動無關，不要為了它亂改前端。
- 改完一定跑全套；不准刪測試或放寬斷言來「修好」測試，除非行為是刻意改變並在 PR 說明。

## 2. 導演路由（不要改回去）

`server.route_director`：
- **思考開 → 35B**（`whole_song.py` 兩段式）。
- **思考關，或 35B 不可用 → 9B 直譯**。關思考的 35B 不比 9B 強，還更慢。
- `direct_script`、rewrite 關閉、`prompt_source_job` 不走路由。

## 3. 35B 全曲流程（`banana_mv/whole_song.py`）

1. **總綱（編劇）**：粗 cue 才跑。輸出共同設定補充 + 每段事件 + `planned` 索引鍵（activity/scene/cast/style/formation/end_state）+ `notebook`。
2. **導演**：一次串流寫本次剩餘提示槽，完成一個槽就驗收並寫入 checkpoint。Python 組 H3 六段。
3. 總綱先存入有 fingerprint + content digest 的 checkpoint。截斷、取消或故障時，續跑沿用同一份總綱及已存槽，只請模型寫下個空槽以後的內容。
4. 全曲規劃共用單一 llama-server。整份拍攝稿落盤後卸載，確認程序與顯存回收後才交給 H3。

**完整劇本跳過總綱**（`authored_beats`）：
- 每段 ACT 都有 SHOT 行（`SHOT 01｜…`、`SHOT 01 | …`、`Shot 1: …`、`SHOT 01 (0.0-3.5s)`、`SHOT 01 0.0–3.2s`）就直接拿作者劇本當總綱。
- 跳過時 runs 資料夾會出現 `whole_song_outline_skipped.txt`。
- 原因：讓 35B 摘要完整劇本只會掉細節、甚至把人標錯（西索/庫洛洛互換事件）。**不要把總綱加回完整劇本。**
- 分批階段**思考照開**（作者決定），讓 35B 補沒寫到的運鏡；它不得改掉作者指定的鏡頭。

## 4. 角色鎖定（Python 擁有，模型不能改）

- `cast_bindings / cast_names / cast_pictures / fix_cast_labels`：作者共同設定裡的綁定（`S1 = <Picture 2>, 名字`、`<Picture 2>＝西索＝S1`、帶備註或冒號都可）由 Python 解析成表交給 35B，輸出後再用名字修正錯標。
- 作者有綁定時，**總綱的 setup 會被丟掉**，不准覆蓋作者設定。
- 總綱改動作者圖片綁定 → 直接報錯。

## 5. 全部泛用，禁止特化條款

作者會做 **五人以上大混戰**。任何寫死 `S1/S2`、「兩張圖」、「雙人」的程式都是錯的。
- 歌手角色 = 任何 `S\d+`，依數字排序（`singer_roles`、`role_number`）。
- 9B SRT 歌手路徑 `python_srt_free_camera`（`locked_shoot.py` / `director_shoot.py` / `shoot_plan.py`）支援 N 位歌手、圖片張數不限；非歌手圖片（裁判、場景、道具人）由 `extra_cast` 編號在歌手之後。
- 合唱用 SRT `[S1+S3]`；2 人叫 duet、3 人以上叫 group。「both/they」只在剛好 2 位歌手時才對應。
- 尾幀由呼叫端用 `tail=` 明確傳入，**不要用「圖超過兩張就當尾幀」猜**。
- lean commission 維持自己的 END_STATE 路徑，只有傳統 S1/S2 雙人例外。
- 範例庫不得綁特定作品；新增範例走 `director_examples.py` 的索引。

## 6. 35B 記憶與運鏡多樣性

- `notebook`：35B 在總綱與每批自己寫 ≤600 字筆記，Python 存在 checkpoint，下批以 `director_notebook` 餵回（總綱筆記 + 最近 4 批）。
- `camera_ledger`：Python 用正則標記已拍鏡頭（push_in、arc、dutch、pov、whip_pan…），≥6 鏡後佔比 >40% 列為 `overused`（close/wide/low_angle 除外），另列 `unused`、`signature_used`。目的是避免整首都中景站著拍。
- 範例索引：`REFERENCE INDEX` 給總綱，`SHOT CRAFT` + 最多兩個已驗證範例給分批（`select_example` 用整字關鍵詞）。

## 7. 35B 執行設定（`banana_mv/director35.py`）

- llama-server port 8091，CPU-MoE **30 層**（預設，修復工作解析度 1.5 倍移除後依作者決定調回），32K context，MTP 開，可看圖（mmproj 是**視覺**，模型聽不到音訊）。
- 思考時總輸出 16384，思考額度預設 4096（可選 4K/8K/12K/不限，需留 ≥4096 給正式稿）。
- `reasoning_budget_message`：額度用完時注入收尾句，讓 35B 同一次請求交稿。舊版 llama.cpp 會忽略，退回「關思考重跑」。
- `cache_prompt: True`（**不要改回 False**）：系統指令、參考圖與共同欄位（setup、bindings、outline、style…）固定在前，變動的 notebook、ledger、handoff 與 clip_windows 在後。跨程序續跑沿用已存稿件，KV cache 會重新建立。
- 開思考時系統提示尾端加 `THINKING_RULE`：思考要短，不重述輸入、不在思考裡打草稿。（實測舊紀錄：思考大半在重抄全咒。）
- 已知瓶頸：Prefill ~160 t/s（CPU 專家層），Decode ~55 t/s，MTP 命中 ~70–75%。

## 8. 音樂分析（Python 已有，不必加聽歌模型）

`audio_analysis.py`（能量、重音候選、安靜段）+ `music_structure.py`（harmonix：BPM、拍點、downbeat、intro/verse/chorus…）。程式明確禁止從音量推測曲風、樂器、情緒；那些由作者在粗 cue 寫。WeMM-Video 之類音訊模型僅列為未來選項。

## 9. 其他已完成

- 問題紀錄：`record_issue` 寫入 `F:\BANANA35B\runs\issues` 與 `issues.jsonl`。新 bug 一律記錄在那裡。
- 前端：`web/index.html` 墨／紙主題，手機版已調；舞蹈、武術 LoRA 選到就**預設勾選**。
- 一鍵短片（`banana-film-public`，獨立 repo）：`film-v2-rtx5070-fdrive` 目前 `3195a982c`（合併 PR #32：30 層預設、移除 Colab 提示）。該 repo 的 35B 文字改寫走 `film35.py`，與本檔的 MV 路由規則獨立。
- 重開專案：`/api/mv/rebind` 會把圖片、音樂、共同設定一起帶回。

## 10. 禁止事項速查

- ❌ 動 `main`。
- ❌ 驗證未通過或 GitHub 分支要求未滿足時合併。
- ❌ 寫死 S1/S2、兩人、特定角色或特定 MV 的條款。
- ❌ 讓模型改寫或重新定義作者的角色綁定。
- ❌ 完整劇本又跑總綱，或讓總綱 setup 疊在作者設定上。
- ❌ 把 `cache_prompt` 改回 False、拿掉 `reasoning_budget_message` 或 `THINKING_RULE`。
- ❌ 刪測試、放寬斷言來讓測試過。
- ❌ 憑印象回答模型能力或版本，先查證。

## 11. 合併紀錄（新到舊）

| PR | 合併後版號 | 內容 |
|---|---|---|
| #76 | `dd64fac` | 5070 本機版 35B CPU-MoE 預設調回 30 層，同步 API 與前端缺省值 |
| #74 | `c86b8ac` | 完全移除修復解析度 1.5 倍（spatial_scale）：網頁選項、後端參數與測試；1280×720 修復單步約 2500 秒，本機顯卡無法負擔 |
| #73 | `d983d87` | 回爐 workflow.json 改為明確 UTF-8（修正 cp950 無法寫入「・」）；新增 write_text 編碼守門測試 |
| #71 | `be1f005` | 修復 Pass 2 空間縮放 1.5 開關（預設 1.0）；網頁勾選；預設改為 480P / 15 秒 / 10 步；修好 check_ui 測試 |
| #69 | `d61c04e` | 35B CPU-MoE 預設 30 → 32 層（五張參考圖 30 層爆顯存） |
| #68 | `6d302f7` | 交接檔補上 #65–#67 合併紀錄 |
| #67 | `8a4e98a` | 9B CLIP/LEAN high·extreme 強度文字鎖定原曲節拍，不再要求加速 |
| #66 | `2ef56c7` | 35B high·extreme 強度文字鎖定原曲節拍，移除「energetic / cinematic peaks」 |
| #65 | `33bbd4c` | 交接檔同步 30 層預設與合併紀錄 |
| #64 | `1efe782` | 35B CPU-MoE 預設 30 層；移除線上版 Colab ③ 提示 |
| #61 | `ec5421e` | 本交接檔 |
| #60 | `68b7229` | 思考收尾句、prompt cache、短思考規則、更多 SHOT 格式 + 跳過標記 |
| #59 | `a8b5c47` | 35B 筆記本 + 運鏡帳本；9B SRT 歌手路徑泛用到 N 人（含 #58） |
| #57 | `3915713` | 五人以上 ensemble 角色支援 |
| #56 | `1302c85` | 思考路由、角色鎖定、完整劇本跳過總綱 |
| #55 | `ea44d2e` | 重開專案帶回圖片／音樂／共同設定 |
| #54 | `c896e71` | 前端墨／紙主題 |
| #53 | `9e864b5` | 修舊測試 |
| #52 | `42717e4` | issue 紀錄 |
| #51 | `37fe4cd` | 編劇總綱 + 參考索引 |
| #50 | `8fd6cad` | 已驗證範例 + SHOT CRAFT |
| #49 | `4bead68` | 總綱瘦身 + planned 索引鍵 |
