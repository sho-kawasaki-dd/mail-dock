# PST取込UI・取込ロジック検証記録

対象バージョン: v0.1.1  
検証日: 2026-12-10

## 概要

実PSTファイルをUIから取り込めない、または取り込み途中の状態が分かりにくいという報告を受け、
PST選択から `SyncWorker` によるStage A/B処理、EML保存、DB登録までを同梱 `readpst` とともに
実機検証した。

実物のPSTはUnicode PSTで、サイズは489,128,960バイトだった。修正後は1,089通すべてを
`completed` かつ解析失敗0件で取り込み、Stage B進捗も `0 / 1089` から
`1089 / 1089` まで通知されることを確認した。

## 検証対象

- PSTファイル選択
- `lspst` による事前確認
- 空き容量検査
- `readpst` によるStage A抽出
- Stage BのEML保存・マニフェスト追記・DB登録
- 進捗・失敗・完了のUI表示
- 同一PSTの再開・再変換判断
- 日本語・添付・MIME解析

## 確認した症状と原因

### 1. ファイル選択後の導線が不足

ファイル参照後も「内容を確認」を別途押さないと次へ進めなかった。
PST内容の確認処理は実装されていたが、ファイル選択に接続されていなかった。

修正後は、参照ダイアログでPSTを選ぶと自動的に事前確認を開始する。
確認中はファイル欄と参照ボタンを操作不能にし、完了後に再度操作できるようにした。

### 2. Stage Bの進捗が表示されない

Stage Aには抽出済みファイル数の通知があったが、Stage Bでは処理件数をUIへ通知していなかった。
長い取り込み中に画面が停止して見える状態になっていた。

`run_stage_b()` に進捗コールバックを追加し、`SyncWorker` から
`0 / 合計件数`、バッチ完了後の件数を通知するようにした。
UIでは「PSTからメールを抽出中」「メールを保存中」と利用者向けの文言へ変換する。

### 3. 空き容量がワーカー開始時に再検査されない

ウィザード側の容量確認だけに依存し、UI表示から実変換開始までの時間差で容量が変わった場合を
検出できなかった。

修正後は `SyncWorker` のPST操作開始時にも、ストレージルートのPSTサイズ×2.5の容量条件を
再検査する。確認に失敗した場合は変換を開始せず、PST固有の操作としてエラーを表示する。

### 4. 事前確認中にキャンセルできない

`lspst` は `subprocess.run()` で実行していたため、実行中に `CancelToken` を確認できなかった。

`subprocess.Popen()` と出力読み取りスレッドへ変更し、キャンセル時はterminate、タイムアウト後の
killを行うようにした。`lspst` の情報は参考値のため、終了コードや部分出力の失敗自体はPST全体の
成功判定には使用しない従来方針を維持した。

### 5. PST関連エラーが汎用エラーになる

`ConverterNotFound`、`ConverterFailed`、`UnreadableArchive`、`SourceChangedError` は
ユーザー向けの明示的な表示がなく、予期しないエラーとして表示される場合があった。

PST変換ツール、PST変換失敗、読み取り不能、原本変更の各メッセージへ分類した。
内部パスや例外の詳細は表示せず、ログ導線が必要なものはログ参照可能な表示とした。

### 6. boundary欠落の署名パートが144通の解析失敗になる

実PSTから抽出した1,089通のうち、144通が
`NoBoundaryInMultipartDefect` により解析失敗として記録された。

調査した範囲では、障害は本文ではなく `multipart/signed` の署名パートだけに集中していた。
そのパートは `boundary` を宣言していないが、本文と添付ペイロードはPythonのメールパーサーにより
正常に復旧されていた。

修正前はMIME defectが1つでもあれば解析失敗にしていたため、実際には抽出できている本文まで
検索対象外になっていた。修正後は、本文を復旧できた場合に限り、
`NoBoundaryInMultipartDefect` を非致命扱いにする。本文を復旧できない場合や、別のMIME defectは
従来どおり解析失敗として扱う。

## 主な変更箇所

- `src/mail_dock/presentation/views/import_wizard.py`
  - 選択直後の自動probe
  - probe中の選択操作ロック
  - Stage A/Bの利用者向け進捗表示
  - 合計件数表示
- `src/mail_dock/infrastructure/importers/readpst_importer.py`
  - probeのPopen化
  - CancelToken連携
  - stdoutストリーミング読み取り
- `src/mail_dock/presentation/threads/sync_worker.py`
  - 実開始時の容量再検査
  - Stage B進捗の中継
- `src/mail_dock/usecases/import_pst.py`
  - Stage B進捗コールバック
- `src/mail_dock/infrastructure/parsing/eml_parser.py`
  - 回復済みboundary欠落の非致命判定
- `src/mail_dock/presentation/errors.py`
  - PST固有エラー表示
- `src/mail_dock/presentation/strings.py`
  - UI文言と進捗文言

## 実機検証結果

同梱 `readpst`、実際のSQLite、PSTマニフェスト、EMLストレージ、`SyncWorker` を使用した。

| 項目 | 結果 |
| --- | ---: |
| PST形式 | Unicode |
| PSTサイズ | 489,128,960 bytes |
| 検出フォルダ | 7 |
| 取込対象 | 1,089 |
| 取込成功 | 1,089 |
| 解析失敗 | 0 |
| Stage B最終進捗 | 1,089 / 1,089 |
| DB状態 | `completed` |
| EML検証 | 合格 |

## 自動テスト

追加・更新した主な検証:

- ファイル選択後の自動probe
- Stage Bの0件およびバッチ完了通知
- ワーカー開始時の容量再検査
- PST固有エラー表示
- boundary欠落の署名パートを含むMIMEの本文・添付復旧
- 実PST結合テストによるEML・マニフェスト・DB整合

実行コマンド:

```powershell
uv run pytest tests/unit/test_eml_parser.py tests/unit/test_import_pst.py tests/unit/test_presentation_errors.py -q
$env:MAILDOCK_GUI='1'; uv run pytest -m gui tests/gui/test_import_wizard.py tests/gui/test_sync_worker.py -q
$env:MAILDOCK_PST_FIXTURE=(Resolve-Path .\mgho3bosai@siren.ocn.ne.jp.pst).Path
uv run pytest -m pst tests/integration/test_pst_import.py::test_real_readpst_import_preserves_mail_data_and_confines_paths -vv
uv run ruff check .
uv run mypy .
```

関連テストはすべて合格した。通常の非GUI・非PSTスイートでは既存の
`test_read_verified_rejects_path_replacement_during_read` がWindows上で1件だけ順序依存に
失敗することがあったが、単独再実行では合格した。今回のPST変更とは無関係である。

## バージョン

アプリケーション版を `0.1.1` へ更新した。
Windowsパッケージのアセンブリ版は `0.1.1.0` とし、リリースタグは `v0.1.1` を使用する。
