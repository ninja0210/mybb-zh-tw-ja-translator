[繁體中文](README.md) | **日本語**

# MyBB 英語言語パック多言語翻訳ツール (Gemini API)

## ディレクトリ構成
- `D:\MyBB\languages\`：言語パック作業用の共通ルートディレクトリ
  - `english\` と `english.php`：元の英語言語パック（読み取り専用）
  - `taiwan\`（`index.html`、`admin\index.html` を含む）と `taiwan.php`：`zh-TW` 台湾繁体字中国語の出力結果
  - `japanese\`（`index.html`、`admin\index.html` を含む）と `japanese.php`：`ja` 日本語の出力結果
- `D:\MyBB\php\php.exe`：ポータブル版 PHP CLI（`php -l` による自動構文チェック用）
- `D:\MyBB\python\`：
  - `locales\`：プログラム UI 表示テキスト（`zh-TW.json`、`ja.json`、`en.json`）
  - `targets\`：翻訳先言語ごとの独立設定ファイル（`zh-TW.json`、`ja.json`。プロンプト規則、用語集、`langinfo` を含む）
  - `cache\`：言語別に保存される SQLite キャッシュ（`translation_cache_zh-TW.sqlite`、`translation_cache_ja.sqlite`）
  - `reports\`：言語別に保存される進捗レポートと警告明細

## 使い方
1. `.env` に `GEMINI_API_KEY` を設定します。デフォルトの `SOURCE_DIR` と `OUTPUT_DIR` はどちらも `D:\MyBB\languages` です。
2. `run_translate.bat` をダブルクリックします（または `python translator.py` を実行します）。
   - メニューで **`7`（翻訳先言語を切り替え）** または **`8`（表示言語を切り替え）** を選ぶと、設定が**自動的に `.env` へ書き戻される**ため、次回起動時に再設定は不要です。
3. 翻訳実行時、プログラムは自動で以下の処理を行います：
   - `english\index.html` と `english\admin\index.html` を対応する出力ディレクトリにコピーします。
   - `english.php` をコピーし、`$langinfo['name']`、`$langinfo['author']`、`$langinfo['htmllang']`（繁体字中国語は `zh-tw`、日本語は標準の `ja`）のみを変更して、その他の内容はそのまま `taiwan.php` / `japanese.php` として別名保存します。
   - すべてのファイルが `php -l` の構文チェックに合格してから正式に書き込みます。
4. メニュー **`5`（出力ファイルを検証）** では、`.lang.php`、`<pack>.php`、`index.html` をまとめてチェックします。
