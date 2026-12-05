# 構成

本書は、実装済みの現在の構成を記載する（基準：`3e3a7ad`）。

## 全体像

PCで1つのコマンドを実行すると、スマホから場所情報を受け取り、PCのWi-Fi情報とSpeedtestを取得して、SQLiteへ1行保存する。

```text
スマホのブラウザー（web/）
  │ HTTPS（Cloudflare Quick Tunnel）
  ▼
cloudflared ──► 127.0.0.1:8765 受信サーバー（scripts/phone_location_probe.py の Handler）
                     │ 受理した場所情報
                     ▼
              scripts/measurement_probe.py（全体の制御）
                     ├─► src/wifi.py      Windows Native Wi-Fi API
                     ├─► src/speedtest.py Ookla Speedtest CLI
                     └─► src/storage.py   measurements.db（SQLite）
```

分析の機能はまだない。

## ディレクトリと責務

| パス                              | 責務                                                                                                                                                                                         |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scripts/measurement_probe.py`    | 計測の入口。DB準備、受信サーバーとトンネルの起動、場所情報の受理待ち（`LocationInbox`）、Wi-Fi取得、Speedtest、後片付け、保存、結果表示を順に制御する。                                      |
| `scripts/phone_location_probe.py` | HTTPの受信処理（`Handler`）と場所情報の検証（`validate_location`）。スマホ用ページの配信と `POST /location` の受け付けを行う。単独で実行すると、場所情報を受信して表示するだけの入口になる。 |
| `scripts/cloudflare_tunnel.py`    | `cloudflared` の子プロセス管理（`run_tunnel`）、公開URLの抽出、スマホ用URLの生成、QRコードの表示。                                                                                           |
| `scripts/speedtest_probe.py`      | Speedtestを単独で1回実行して表示する入口。                                                                                                                                                   |
| `src/wifi.py`                     | Wi-Fi情報の取得（`get_wifi_info`）。`ctypes` で `wlanapi.dll` を呼ぶ。                                                                                                                       |
| `src/speedtest.py`                | Speedtestの実行（`run_speedtest`）。CLIのJSONから必要な値だけを選んで返す。                                                                                                                  |
| `src/storage.py`                  | 保存する列の定義（`FIELDS`）、値の検証、DBの初期化、1件の保存。                                                                                                                              |
| `web/`                            | スマホ用ページ（HTML・CSS・JavaScript）。入力の確認、測位、送信、送信結果の表示を行う。                                                                                                      |
| `tests/`                          | `unittest` による自動テスト。実際のOokla・Cloudflareには接続しない。                                                                                                                         |

`src/` の取得処理と保存処理は、表示や保存を互いに行わない。スマホとの通信やトンネルの処理は `scripts/` にあり、`scripts/measurement_probe.py` は `scripts/phone_location_probe.py` と `scripts/cloudflare_tunnel.py` を部品としてimportしている。

## 計測の処理の流れ

`scripts/measurement_probe.py` の `main()` は次の順に処理する。

1. `initialize_database` でDBを準備する（無ければ作成し、スキーマを確認する）。
2. 起動ごとのトークンを生成し、受信サーバーを別スレッドで起動する。
3. トンネルを別スレッドで起動する。公開URLを得たら、スマホ用URLとQRコードを表示し、場所情報の受信期限（180秒）を開始する。
4. 有効な場所情報を1件受理し、スマホへの応答が終わるまで待つ。
5. Wi-Fi情報を取得し、続いてSpeedtestを1回実行する。
6. `prepare_measurement` で保存用の列へ対応付けて検証し、結果JSONを作る。
7. `finally` で受信サーバーとトンネルを停止し、スレッドの終了を待つ。
8. 後片付けまで成功した場合だけ `save_measurement` で1行保存し、保存先・行IDと結果JSONを表示する。

## スレッドと外部プロセス

| 実行単位             | 内容                                                                              |
| -------------------- | --------------------------------------------------------------------------------- |
| メインスレッド       | 全体の制御、Wi-Fi取得、Speedtest、保存                                            |
| `measurement-http`   | `ThreadingHTTPServer`（127.0.0.1:8765）。要求ごとにスレッドを作る。               |
| `measurement-tunnel` | `run_tunnel`。`cloudflared` の出力を読む補助スレッドを持つ。                      |
| `cloudflared`        | `cloudflared tunnel --url http://127.0.0.1:8765` を子プロセスとして起動する。     |
| `speedtest`          | `speedtest --format=json --progress=no` を子プロセスとして実行する（上限180秒）。 |

## データベース

- ファイル：プロジェクト直下の `measurements.db`（`.gitignore` で除外）。
- テーブル：`measurements` の1つだけ。`PRAGMA user_version` は1。
- 列：`id`（INTEGER PRIMARY KEY）と、保存する39列。全列 `NOT NULL`。列の定義は `src/storage.py` の `FIELDS` にまとめてあり、検証とテーブル作成の両方に使う。
    - 場所：`latitude`、`longitude`、`location_sent_at`、`location_received_at`、`location_type`、`location_name`、`location_detail`、`attempt_count`
    - Wi-Fi：`wifi_ssid`、`wifi_ssid_hex`、`wifi_bssid`、`wifi_signal_quality_percent`、`wifi_rssi_dbm`、`wifi_channel`、`wifi_frequency_khz`、`wifi_captured_at`
    - Speedtest：`speedtest_timestamp`、`idle_*`（4列）、`download_*`・`upload_*`（各7列）、`packet_loss`、`server_id`、`server_name`、`server_location`
- `CHECK` 制約：`location_type`、緯度・経度の範囲、場所名・詳細の長さ、`attempt_count >= 1`。
- 時刻の列は、保存時にUTCへ正規化する。結果JSONの値は、取得したままの形で表示する。
- 保存は1件につき `BEGIN IMMEDIATE` から `INSERT` 1回、`COMMIT` の1トランザクションで行う。失敗時は、保存結果（`not saved`・`saved`・`unknown`）を `StorageError` で呼び出し元へ伝える。

## 外部依存

| 依存                                      | 用途                                                                  | 備考                                                      |
| ----------------------------------------- | --------------------------------------------------------------------- | --------------------------------------------------------- |
| Ookla Speedtest CLI（`speedtest`）        | 通信性能の計測                                                        | PATH上にあること                                          |
| `cloudflared`                             | Cloudflare Quick Tunnel（`*.trycloudflare.com`）による一時的な公開URL | PATH上にあること                                          |
| Windows Native Wi-Fi API（`wlanapi.dll`） | Wi-Fi情報                                                             | `ctypes` で呼ぶ                                           |
| `qrcode==8.2`                             | QRコードのターミナル表示                                              | `pyproject.toml`                                          |
| `colorama==0.4.6`（Windowsのみ）          | `qrcode` がWindowsで依存するパッケージ                                | `pyproject.toml` に記載。コードから直接はimportしていない |

上記以外はPython標準ライブラリを使う。

## 重要な技術判断

| 判断                                            | 理由・内容                                                                                                        | 出典                 |
| ----------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- | -------------------- |
| 場所情報はスマホのWebページから送る             | 当初のiPhoneショートカット方式から置き換えた。方式の選択機能は削除済み。                                          | tasks/001、tasks/004 |
| 公開にはCloudflare Quick Tunnelを使う           | 一時的なHTTPS URLでスマホから送信できるようにする。受信サーバーは127.0.0.1だけで待ち受ける。                      | tasks/001            |
| URLに起動ごとのトークンを付ける                 | 公開URLを知るだけでは送信できないようにする最小限のアクセス制御。                                                 | tasks/001            |
| Wi-Fi情報は `ctypes` でNative Wi-Fi APIから取る | netshの出力解析や外部パッケージを使わず、標準ライブラリだけで取得する。スキャンはせず、取得前後で接続を照合する。 | tasks/003            |
| Windowsでの測位コードは削除した                 | スマホから位置を得る方式に一本化したため。                                                                        | コミット `1b29a46`   |
| 列の定義を1か所にまとめる                       | 検証・対応付け・テーブル作成で同じ定義を使い、食い違いを防ぐ。                                                    | tasks/006            |
| 後片付けが成功してから保存する                  | 取得・検証・JSON化・後片付けのどれかが失敗したら保存しない。                                                      | tasks/006            |
