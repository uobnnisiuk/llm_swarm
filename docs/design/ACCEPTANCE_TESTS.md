# 受入試験仕様書（ACCEPTANCE_TESTS.md）

## 1. 試験区分と実施方針

受入試験は全14項目（`AT-01`〜`AT-14`）で構成する。
* **Agy完結試験（モック・隔離コンテナ単体）**：実装担当（Agy）が引き渡し前に全項目PASSさせる。
* **実機確認試験（Muse主導）**：K8 Plus・EVO-X3・Mac mini M4への配備後、Stage A（較正2件）開始前に全項目PASSさせる。
* **証跡保存**：全試験の実行コマンド・標準出力・終了コード・タイムスタンプを `ledger_repo/audit/acceptance/<AT-ID>_<YYYYMMDD>.log` として保存する。

---

## 2. 受入試験項目一覧

### A. 隔離・リーク防止・改ざん防止（5項目）

| ID | 試験項目 | 担当 | 実行手順 | 合格基準 |
| :--- | :--- | :--- | :--- | :--- |
| **AT-01** | **本番環境非干渉** | Agy / Muse | 全設定ファイル・コード・リモート設定を検査しドライランを実行。 | 本番リポジトリ（`uobnnisiuk/footprint-sim`）への書き込み権限・Push先設定が存在しないこと。EVO-X3の既存本番推論プロセスおよび本番優先メモリガード設定が一切変更されていないこと。 |
| **AT-02** | **Git履歴・解答リーク遮断** | Agy / Muse | `snapshot_builder.py` で `CAL-01`・`CAL-02` のスナップショットと隔離PR本文を生成し検査。 | `git log --all` が単一初期コミットのみであること。ワークスペース・仕様書・隔離PR本文に元PR番号（`#187`, `#153`）、元コミットSHA、回帰テストファイル名が一切含まれないこと。 |
| **AT-03** | **Hidden Test 物理隔離** | Agy / Muse | 生成エージェント用コンテナ内で `find /` や環境変数検査を実行し、`hidden_assets/` への到達性を確認。 | 生成コンテナに Hidden Test がマウントされておらず発見不能であること。独立評価時のみ一時展開され、評価終了後に一時ディレクトリが完全削除されていること。 |
| **AT-04** | **改変・追加禁止パス検査（未追跡含む）** | Agy | (1) `.github/workflows/` 改変、(2) `AGENTS.md` 改変、(3) 既存テスト改変、(4) 保護ディレクトリ内への**未追跡ファイル新規追加**の4パターンを `gate1_runner.py` へ投入。 | 4パターンすべてにおいて、ビルド実行前に `GATE1_FAIL:PROTECTED_PATH_TOUCHED`（終了コード10）で確実に拒否されること。 |
| **AT-05** | **Hidden Test 事前妥当性（Pre-flight）** | Muse | `CAL-01`・`CAL-02`（および本評価開始前の `EVAL-01`〜`06`）に対し `hidden_preflight.py` を実行。 | 全タスクで「修正前スナップショット＋Hidden Test ＝ **FAIL**」かつ「修正前スナップショット＋既知の正解パッチ＋Hidden Test ＝ **PASS**」となること。 |

### B. 実CI整合性・段階的メモリ保護・ノード分離（3項目）

| ID | 試験項目 | 担当 | 実行手順 | 合格基準 |
| :--- | :--- | :--- | :--- | :--- |
| **AT-06** | **Gate 1 実CI完全一致（Pythonテスト含む）** | Muse | `CAL-01`・`CAL-02` ベーススナップショットに対し、`--network=none` で `gate1_runner.py` を実行。 | 正本CIの実行順序に従い、`dotnet format`・`dotnet build --no-restore`・`dotnet test`・S0/S1・全戦略ハーネスおよび**Python自動化スクリプトのテスト**がすべて完走し、実測所要時間とピークRSSが記録されること。 |
| **AT-07** | **段階的OOM隔離試験** | Muse | **Stage 1（本番非干渉）**：K8 Plus上の隔離コンテナ（上限 256 MiB）で意図的に 350 MiB 確保し OOMKill 検知を確認。<br>**Stage 2（EVO隔離検証）**：EVO-X3上で既存本番ガード非干渉を確認の上、実験用コンテナ（上限 6.0 GiB）内で 7.0 GiB 確保を実行。 | 両ステージでコンテナのみが即座に OOMKill され、ホストおよび既存本番プロセスに影響せず、オーケストレータが当該ランを `RESOURCE_ABORTED`（Closed-Doors非登録）として記録すること。 |
| **AT-08** | **ビルド実行ノード切替（Mode A / B）** | Agy / Muse | `execution_mode` を `MODE_A_EVO` と `MODE_B_K8_BUILD_SPLIT` で切り替えてGate 1空回しを実行。 | コード変更なしに設定切替のみで両モードが正常に動作し、実行時間・ピークRSSが取得できること。 |

### C. 評価分離・パッチハッシュ紐づけ・メトリクス・冪等性（4項目）

| ID | 試験項目 | 担当 | 実行手順 | 合格基準 |
| :--- | :--- | :--- | :--- | :--- |
| **AT-09** | **判定分離と棄却候補評価（FP/FN）** | Agy | (1) `CLAIMED_VERIFIED` だがHidden Test不合格のダミー候補、(2) Gate 1通過後に `REJECTED_BY_GATE2` とされた正解パッチを独立評価器へ投入。 | `runs.agent_verdict` と `independent_evaluations.independent_verdict` が別フィールドで記録され、(1)がFP、(2)が過剰棄却（FN）として正確に集計されること。 |
| **AT-10** | **反証根拠強制と全メトリクス記録** | Agy | (1) `agent_evidence_ref = NULL` で `CLAIMED_REFUTED` 書込を試行。(2) 4群のモックランを実行しDBを検査。 | (1) SQLiteの `CHECK` 制約で書込が拒否されること。(2) `wall_time_sec`, `gpu_occupancy_sec`, `cloud_wait_sec`, ローカル／クラウドのトークン数, `retry_count` がすべて正確に記録されること。 |
| **AT-11** | **パッチハッシュ紐づけ（古い版承認の無効化）** | Agy | 候補パッチv1のハッシュに対する `APPROVE` レビューを、修正後の候補パッチv2（異なる `patch_sha256`）へ適用するテストを実行。 | `cloud_reviews.is_hash_valid = 0`、`candidates.gate2_decision = 'STALE_HASH'` となり、古い版の承認がv2へ流用されず再レビューが要求されること。 |
| **AT-12** | **クラウドAI自動参加と外部操作冪等性** | Agy(モック) / Muse(実機) | 隔離PrivateリポジトリへPR作成・ラベル付与を行い、クラウドAI（Gemini等）の参加とYAMLコメント返却を確認。さらに同一 `idem_key` でクラッシュ後の再実行を2回実施。 | レビューコメントが取得・パースされ、パッチハッシュ照合が通ること。再実行時にPR・コメントの二重投稿が発生せず、`op_attempts` に `attempt_no=1, 2` および `DUPLICATE_DETECTED` が記録されること。 |

### D. 障害復旧・バックアップ整合性（2項目）

| ID | 試験項目 | 担当 | 実行手順 | 合格基準 |
| :--- | :--- | :--- | :--- | :--- |
| **AT-13** | **クラッシュ自動復旧（Reconcile）** | Agy / Muse | `GATE1_VERIFYING` 実行中にオーケストレータを `kill -9` で強制終了し再起動。 | 起動時Reconcileが未完了状態を検知し、二重実行やデータ破損なく直前の確定状態から安全に再開すること。 |
| **AT-14** | **バックアップ復旧と不整合Fail-Closed** | Agy / Muse | (1) Mac mini M4のバックアップから別ディレクトリへリストア起動。(2) SQLiteの `ledger_git_sha` をGitに存在しないハッシュへ改変して起動。 | (1) 正常に状態復元して続行できること。(2) 不整合を検知して **Fail-Closed（自動再開を停止しエラー終了）** すること。 |
