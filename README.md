**繁體中文** | [日本語](README.ja.md)

# MyBB 英文語言包多國語言翻譯工具 (Gemini API)

## 目錄結構
- `D:\MyBB\languages\`：統一的語言包工作根目錄
  - `english\` 與 `english.php`：原始英文語言包（唯讀）
  - `taiwan\`（含 `index.html`、`admin\index.html`）與 `taiwan.php`：`zh-TW` 台灣繁體中文成品
  - `japanese\`（含 `index.html`、`admin\index.html`）與 `japanese.php`：`ja` 日本語成品
- `D:\MyBB\php\php.exe`：免安裝 PHP CLI（用於 `php -l` 自動語法檢查）
- `D:\MyBB\python\`：
  - `locales\`：程式 UI 介面文字（`zh-TW.json`、`ja.json`、`en.json`）
  - `targets\`：獨立的目標語言設定檔（`zh-TW.json`、`ja.json`，含 Prompt 規則、術語表、`langinfo`）
  - `cache\`：分語言儲存的 SQLite 快取（`translation_cache_zh-TW.sqlite`、`translation_cache_ja.sqlite`）
  - `reports\`：分語言儲存的進度報表與警告明細

## 使用方式
1. 在 `.env` 設定 `GEMINI_API_KEY`。預設 `SOURCE_DIR` 與 `OUTPUT_DIR` 皆為 `D:\MyBB\languages`。
2. 雙擊 `run_translate.bat`（或執行 `python translator.py`）。
   - 在選單按 **`7` 切換目標語言** 或 **`8` 切換介面語言** 時，程式會**自動寫回 `.env`**，隔天重開無需重設。
3. 執行翻譯時程式會自動：
   - 複製 `english\index.html` 與 `english\admin\index.html` 至對應輸出目錄。
   - 複製 `english.php`，僅修改 `$langinfo['name']`、`$langinfo['author']`、`$langinfo['htmllang']`（繁中為 `zh-tw`、日文為標準 `ja`），其餘內容原封不動另存成 `taiwan.php` / `japanese.php`。
   - 全部檔案通過 `php -l` 檢查後才正式寫入。
4. 選單 **`5`（驗證輸出檔案）** 會一併檢查 `.lang.php`、`<pack>.php` 與 `index.html`。
