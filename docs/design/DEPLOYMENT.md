# 配備・運用・障害復旧手順書（DEPLOYMENT.md）

> **注意**：本書は実機配備担当（Muse）向けの手順仕様書である。設計・実装フェーズにおいて本番環境への配備や設定変更を行ってはならない。

## 1. 配備前の環境確認チェックリスト（3ノード共通）

配備着手前に、各ノードで以下を確認・記録する。

### 1.1 NucBox K8 Plus（Control & Evaluation Plane）
* OS / RAM：Linux（x86_64）/ 32 GB RAM 空き容量確認。
* 必須ランタイム：Python 3.11+、SQLite 3.35+、Git、`gh` CLI（隔離Privateリポジトリ専用トークン）、Docker または Podman。
* 権限分離：`/opt/swarm-p1/hidden_assets/` の所有者を実験管理者専用ユーザーにし、パーミッションを `0700` に設定。

### 1.2 EVO-X3（Compute Plane）
* **OS側利用可能RAMの確認**：`free -h` で OS側利用可能RAMが約 **61.4 GiB** であることを確認（GPU予約領域と混同しないこと）。
* **既存本番優先メモリガードの保全確認**：既存の本番優先ガード設定（systemd slice / oomd / cgroup設定）をバックアップし、本配備で**一切変更しないこと**を確認。
* **実験用 cgroup 作成**：既存本番ガードの下位に `swarm-exp-llm.slice`（`MemoryMax=30G`, `OOMScoreAdjust=500`）を新規作成（既存設定は上書き禁止）。
* **オフラインNuGetキャッシュ準備**：.NET 8.0 SDK（正本CIと同一バージョン）および `FootprintSim.sln` の依存パッケージを `/srv/swarm-worker/nuget_cache/` へ事前リストアし、コンテナから `:ro` マウント可能にする。

### 1.3 Mac mini M4（Gateway & Backup Plane）
* バックアップ先ディレクトリ `/Users/swarm/backups/`（`ledger_repo.git` および `sqlite_snapshots/`）の作成と、K8 PlusからのSSH鍵認証疎通確認。
* クラウドAI自動参加経路（Gemini Taskモード / Claude Code等）の認証状態および隔離Privateリポジトリへのアクセス権確認（`OPEN_ISSUES.md` OI-02参照）。

---

## 2. 段階的OOM隔離試験の手順（AT-07詳細）

意図的なOOM試験は、本番環境への波及を完全に防ぐため**必ず2段階で実施**する。

1. **Stage 1（K8 Plus 隔離環境・本番非干渉）**：
   * K8 Plus上で本番と無関係な一時コンテナを `--memory=256m --memory-swap=256m` で起動し、Python等で 350 MiB のメモリ確保を実行。
   * コンテナ終了コード `137`（OOMKill）とオーケストレータの `RESOURCE_ABORTED` 記録・Closed-Doors非登録を確認。
2. **Stage 2（EVO-X3 実験コンテナ検証）**：
   * Stage 1合格後、かつEVO-X3上で本番ジョブが非ピークまたは影響ゼロを確認できるタイミングで、実験用コンテナを `--memory=6g --memory-swap=6g` で起動し 7.0 GiB 確保を実行。
   * 既存本番プロセスとStrataプロセスに一切影響が出ず、コンテナのみが終了コード `137` で停止することを確認。
   * もしEVO側で不安定挙動が1度でも観測された場合は、即座に `execution_mode: "MODE_B_K8_BUILD_SPLIT"` を採用し、EVO上でのビルド・テスト実行を中止する。

---

## 3. 障害復旧・バックアップ整合性手順

### 3.1 2フェーズ同期バックアップ（状態遷移コミット時）
1. `ledger_repo` へ監査ログ・パッチを `git commit` し、コミットハッシュ `H` を取得。
2. SQLite の単一トランザクションで `runs.ledger_git_sha = H` と状態遷移を `COMMIT`（`PRAGMA synchronous=FULL`）。
3. Mac mini M4 へ `git push --mirror` を実行。成功確認後、`sqlite3 swarm.db ".backup '<tmp>'"` で取得したスナップショットを `sqlite_snapshots/<ts>_<H>.db` として転送する。

### 3.2 バックアップからのリストアと整合性検証（Reconcile）
K8 Plus 障害時は、Mac mini M4 の最新ペア（`ledger_repo.git` と最新の `<ts>_<H>.db`）を復旧先へコピーしてオーケストレータを起動する。起動時 Reconcile は以下を自動検証する。

* **Gitにコミットあり・SQLite未反映**：SQLite側を正とし、直前の確定ステップから安全に再実行（外部操作は冪等キーで重複防止）。
* **SQLiteの `ledger_git_sha = H` がGitに存在しない**：**Fail-Closed**（自動再開を即座に停止し、人間にアラート出力）。
* **データ損失（RPO）の評価**：状態遷移ごとの同期バックアップ（`SYNC_ON_STATE_COMMIT`）では、失われ得るのは障害瞬間に実行中だった未コミットの単一ステップのみであり、過去の確定状態および外部操作の冪等性は保全される。

---

## 4. 緊急停止（Kill Switch）と切戻し手順

* **緊急停止**：K8 Plus上のオーケストレータサービスを停止（`systemctl stop swarm-p1-orchestrator`）し、EVO-X3上の実験用コンテナ群および `swarm-exp-llm.slice` のみを停止する。
* **切戻し（完全撤去）**：
  1. 実験用systemdユニット（`swarm-exp-llm.slice` 等）と `/srv/swarm-worker/` を削除。
  2. 隔離Private GitHubリポジトリをアーカイブ。
  3. 既存本番プロセス・既存本番優先メモリガード・本番リポジトリ（`uobnnisiuk/footprint-sim`）は一切変更していないため、撤去のみで完全に元の状態へ戻る。
