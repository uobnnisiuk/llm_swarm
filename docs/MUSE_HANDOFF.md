# Muse向け 実機配備・検証引継ぎ資料（MUSE_HANDOFF.md）

本資料は、実装担当（Gemini on Agy）が完了したスウォーム初号機（Phase 1）ソフトウェア一式およびAgy完結受入試験結果を引き継ぎ、**実機環境（NucBox K8 Plus / EVO-X3 / Mac mini M4）でのみ検証可能な事項**を安全かつ漏れなく実施するための手順・チェックリストをまとめたものである。

> **絶対遵守事項**
> * 本番リポジトリ（`uobnnisiuk/footprint-sim`）への書き込み・Push設定は禁止（コード側のガード `assert_not_production_repo` でも機械拒否）。
> * EVO-X3 の **既存本番優先メモリガードは一切変更・上書きしない**。
> * EVO-X3 の OS側利用可能RAM上限 **約 61.4 GiB** `[事実]` と GPU予約領域を混同しない。
> * 追加の従量課金API契約は前提としない（隔離Private GitHub PR 非同期経路をデフォルトとする）。

---

## 1. Agy完了済み事項と未検証（実機必須）事項の切り分け

### 1.1 Agy完結済み（実装・単体試験・モック結合試験 PASS）
* コア実装一式（`orchestrator/`, `state/schema.sql`, `config/`, `scripts/`, `systemd/swarm-exp-llm.slice`）
* 軽微な仕様矛盾の整理と解消根拠（`docs/SPEC_RECONCILIATION.md` SR-01〜SR-09）
* `[事実]` ローカルの `footprint-sim` 読み取り専用リポジトリにて、`CAL-01`（`18ed7c56...`）および `CAL-02`（`22e36d1e...`）ベースコミットの `.github/workflows/ci.yml` と `global.json`（SDK `8.0.100`）が完全一致していることを確認し、`config/gate1_profiles/CAL-01.yaml`・`CAL-02.yaml` および `config/protected_paths.txt` を正本準拠で作成済み（`OI-01` の静的抽出完了、実機実行確認のみ残存）。
* 機械構文検証（SQLite schema実行、`yaml.safe_load`、`bash -n`、`py_compile`）全PASS。
* 受入試験のAgy完結分（`AT-01`静的監査、`AT-02`履歴剥離＆CAL-01/02実コミット検証、`AT-03`隔離＆一時Dir削除、`AT-04`改変禁止4パターン+未追跡追加、`AT-05-MOCK`、`AT-07-MOCK`、`AT-08`設定切替、`AT-09`FP/FN分離、`AT-10`DB制約＆全メトリクス、`AT-11`STALE_HASH、`AT-12`モック冪等性、`AT-13`実`kill -9`復旧、`AT-14`バックアップ復元＆Fail-Closed）を実行し、`ledger_repo/audit/acceptance/` に証跡ログを保存済み。

### 1.2 実機でしか確認できない事項（Muse主導チェックリスト）

| 試験 / 課題ID | 実機確認内容 | 担当ノード | 合格・解消基準 |
| :--- | :--- | :--- | :--- |
| **AT-01 (実機)** | 配備後の全ノードで本番リポジトリへのPush権限・リモートが存在せず、EVO-X3既存本番プロセスおよび本番優先メモリガードが未変更であることの確認 | 全3ノード | `git remote -v`・systemd設定差分ゼロ確認 |
| **AT-02 (実機)** | 隔離Private GitHubリポジトリへ作成されたPR本文・ブランチ・スナップショットに元PR番号・元SHA・回帰テストファイル名が一切含まれないことの確認 | K8 / Mac mini | `snapshot_builder.py --verify` ＋ PR本文スキャンで0件 |
| **AT-03 (実機)** | 生成コンテナ内から `find /` および `env` を実行し、`/opt/swarm-p1/hidden_assets/` がマウントも到達もできないことの実証 | EVO / K8 | コンテナ内から到達不能、独立評価後の一時Dir残存ゼロ |
| **AT-05 / OI-05** | `CAL-01`・`CAL-02`（およびStage B前の `EVAL-01`〜`06`）のHidden Test差分確認（新規ファイルか既存ファイル差分か）と `scripts/hidden_preflight.py` の実.NET実行 | K8 / オーナー | 全タスクで「修正前=FAIL」「既知の正解=PASS」 |
| **AT-06 / OI-01 / OI-03** | `CAL-01`・`CAL-02` ベーススナップショットに対し、`--network=none`・`:ro` NuGetキャッシュ・`--memory=6g` コンテナで `gate1_runner.py` を3回空回し | EVO-X3 (またはK8) | Pythonテスト・`check-environment.sh`・Restore・Build・Test・Format・S0/S1・全戦略ハーネスが正本順で全完走し、所要時間・ピークRSS実測値を記録 |
| **AT-07 / OI-04** | **Stage 1**：K8 Plus 隔離コンテナ（`256m`）で 350 MiB確保 → exit 137 & `RESOURCE_ABORTED`。<br>**Stage 2**：EVO-X3上で既存本番ガード非干渉を確認の上、実験用コンテナ（`6g`）で 7.0 GiB確保、およびStrata 1エンジン（30G枠）＋ビルド同時負荷試験 | K8 → EVO-X3 | 両StageでコンテナのみOOMKill（exit 137）、既存本番ガード非干渉。EVO側で競合・不安定が**1回でも**出たら即座に `MODE_B_K8_BUILD_SPLIT` を採用 |
| **AT-08 (実機)** | `config/experiment_freeze.yaml` の `execution_mode` を `MODE_A_EVO` ⇔ `MODE_B_K8_BUILD_SPLIT` で切替えてGate 1空回し | EVO / K8 | コード無変更で両モード完走、実行時間・ピークRSS取得 |
| **AT-12 / OI-02 / OI-07** | 隔離Private GitHubリポジトリで実PR作成・ラベル付与し、クラウドAI（Gemini Taskモード / Claude Code等）の自律参加・YAML返却・レイテンシ・認証寿命・消費トークン取得可否を実測 | Mac mini / K8 | YAMLパース＆パッチハッシュ一致、再実行時二重投稿ゼロ。トークン取得不能な経路はN/A記録ルール確定、自動参加不可モデルは半自動フォールバック確定 |
| **AT-13 / AT-14 (実機)** | K8 Plus上の実プロセス `kill -9` からの起動時Reconcile復旧、およびMac mini M4バックアップからの実リストア＋改変 `ledger_git_sha` Fail-Closed確認 | K8 / Mac mini | 二重実行・破損なし、不整合時 exit code 20 で自動再開停止 |
| **OI-09** | Stage A（較正2件）にて G3/G4 の複数Qwen4並列スロット数（2並列 vs 3並列）と 61.4 GiB 枠内での安定性・スループット実測 | EVO-X3 | `parallel_slots_g3_g4` 確定後、`experiment_freeze.yaml` を凍結 |

---

## 2. 推奨する実機配備・検証手順（安全な実行順序）

### Step M1: 環境準備（本番非干渉）
1. **NucBox K8 Plus（Control & Evaluation Plane）**
   * 本リポジトリを `/opt/swarm-p1/` に配置し、`python3 -m pip install -e ".[dev]"`（オフライン環境の場合はシステムPython 3.12 + `PyYAML` のみでも動作可能）。
   * まず配備先で単体試験を実行し環境適合を確認：
     ```bash
     python3 -m unittest discover -s tests -v
     # または pytest が入っている場合: pytest -v
     ```
   * `/opt/swarm-p1/hidden_assets/` を実験管理者ユーザー所有・パーミッション `0700` で作成。
   * `config/node_paths.yaml` を環境向けにコピー・編集（`isolated_github_repo` には隔離Privateリポジトリのみ指定）。
2. **EVO-X3（Compute Plane）**
   * `free -h` で OS側利用可能RAM（約 61.4 GiB）を確認し記録。
   * 既存本番優先メモリガード設定（systemd slice / oomd 等）を念のため参照バックアップ（**絶対に変更しない**）。
   * `systemd/swarm-exp-llm.slice` を新規配置し、`systemctl daemon-reload`（実験用Strataユニットに `Slice=swarm-exp-llm.slice` および `OOMScoreAdjust=500` を設定）。
   * .NET 8.0 SDK（`8.0.100` 以上 8.0.x）イメージ上で事前リストアを行い、`/srv/swarm-worker/nuget_cache/` にオフラインキャッシュを構築。
   * `/srv/swarm-worker/snapshots/` に `scripts/snapshot_builder.py` で履歴剥離済み `CAL-01.tar`・`CAL-02.tar` を作成（`--verify` 付き）。
3. **Mac mini M4（Gateway & Backup Plane）**
   * `git init --bare /Users/swarm/backups/ledger_repo.git` および `mkdir -p /Users/swarm/backups/sqlite_snapshots/` を作成し、K8 PlusからのSSH鍵認証疎通を確認。
   * 隔離Private GitHubリポジトリへの `gh` 認証およびクラウドAI参加経路を確認。

### Step M2: 段階的OOM試験（AT-07：必ず Stage 1 → Stage 2 の順）
1. **Stage 1（K8 Plus 隔離・本番非干渉）**：
   ```bash
   docker run --rm --network=none --memory=256m --memory-swap=256m python:3.12-slim \
     python3 -c "a = bytearray(350 * 1024 * 1024)"
   echo "exit_code=$?"  # 137 であること
   ```
2. **Stage 2（EVO-X3 実験コンテナ）**：
   * Stage 1 合格後、本番影響ゼロを確認できるタイミングで `--memory=6g --memory-swap=6g` コンテナにて 7.0 GiB 確保を実行し、コンテナのみ exit 137 で終了し既存本番プロセス・Strataに無影響であることを確認。
   * 続いて Strata 1エンジン（30G枠）稼働中に `CAL-01` 実CIを 3回空回し（OI-03 / OI-04）。
   * **重要判断ルール**：既存本番メモリガード作動またはメモリ圧迫・不安定が **1回でも** 観測された場合は、即座に `config/experiment_freeze.yaml` の `execution_mode` を `"MODE_B_K8_BUILD_SPLIT"` へ切り替える。

### Step M3: Hidden Test Pre-flight（AT-05 / OI-05）
* オーナー／実験管理者が `CAL-01`・`CAL-02` の Hidden Test パッチ（または `overlay/`）と既知の正解パッチを `hidden_assets/calibration/`（`0700`）へ配置し、`scripts/hidden_preflight.py` を実行して「修正前=FAIL / 正解パッチ=PASS」の証跡を取得する。

### Step M4: クラウドAI実疎通試験（AT-12 / OI-02 / OI-07）
* 隔離Private GitHubリポジトリでテストPR作成・ラベル付与を行い、クラウドAI（Gemini Taskモード / Claude Code等）からの構造化YAMLコメント返却・応答レイテンシ・トークン取得可否・認証寿命を確認する。
* すべての実機AT証跡を `/opt/swarm-p1/ledger_repo/audit/acceptance/<AT-ID>_<YYYYMMDD>.log` に保存する。

### Step M5: Stage A（較正）→ 凍結 → Stage B（本評価）
1. Stage A（較正2件）でタイムアウト・並列スロット数（`OI-09`）・実行モード（`Mode A` vs `Mode B`）を実測確定。
2. `config/experiment_freeze.yaml` を確定し、Stage B の課題をすべて登録したあとに、`run` の `run_start` が表示する `freeze_sha256`（または `backup` の `freeze_manifest_sha256`）を取得して `ledger_repo` へタグ付けする（例：`freeze-p1-eval-v1`）。タグ用の値は `compute_experiment_freeze_sha256` で個別に算出しない（呼び出し方に依存し、ランが記録する値と一致しないため。SWARM-ADV-9／SR-18）。
3. Stage B（オーナー・ChatGPT・ClaudeがAgyと分離して作成した6課題 × 4群 = 24ラン）を実行し、`scripts/report_generator.py --split evaluation` で最終比較レポートを生成する（Stage A較正結果は厳格分離）。

---

## 3. 緊急停止・切戻し手順（DEPLOYMENT.md 第4節準拠）

* **緊急停止**：K8 Plus上のオーケストレータを停止し、EVO-X3上の実験用コンテナおよび `swarm-exp-llm.slice` のみを停止。
* **完全撤去**：`swarm-exp-llm.slice` と `/srv/swarm-worker/` を削除し、隔離Private GitHubリポジトリをアーカイブ。既存本番プロセス・既存本番優先メモリガード・本番リポジトリ（`uobnnisiuk/footprint-sim`）は一切未変更のため、撤去のみで原状復帰する。
