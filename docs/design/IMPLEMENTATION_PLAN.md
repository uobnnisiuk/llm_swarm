# 実装計画書（IMPLEMENTATION_PLAN.md）

## 1. 実装方針と担当境界

* **実装担当**：Gemini（Agy）。コード実装、単体試験、モック結合試験、配備手順・テンプレート整備を担当する。
* **非前提事項**：Agyは本番環境（EVO-X3 / K8 Plus / Mac mini M4）への直接アクセス権限、本番リポジトリ（`uobnnisiuk/footprint-sim`）への書き込み権限、および追加の従量課金APIキーを持たないものとして設計・実装する。
* **実機依存部分の扱い**：Strata推論クライアント・GitHub CLI連携・コンテナ実行バックエンド（Mode A / Mode B）は明確なインターフェースで分離し、Agy上ではモック／スタブを用いた完全な単体・結合試験を通過させた上で、実機配備担当（Muse）へ引き渡す。

---

## 2. 実装工程・依存関係・完了条件（DoD）

```text
[Step 0: プロジェクト骨格・CI正本確認]
        │
        v
[Step 1: SQLiteスキーマ & 永続化・バックアップ層]
        │
        +───────────────────────────┐
        v                           v
[Step 2: スナップショット隔離 &    [Step 3: 冪等外部操作 &
         Gate 1ランナー]            クラウドレビュー検証層]
        │                           │
        └─────────────┬─────────────┘
                      v
[Step 4: ステートマシン & 4群スケジューラ & Reconcile]
                      │
                      v
[Step 5: 独立評価器（採用/棄却候補） & メトリクス集計器]
                      │
                      v
[Step 6: 受入試験（Agy完結分） & 引継ぎパッケージ整備]
```

### Step 0：プロジェクト骨格とCI正本プロファイル準備
* **作業内容**：Pythonプロジェクト構成（`pyproject.toml`、型チェック・pytest環境）、`config/experiment_freeze.yaml` テンプレート、`protected_paths.txt` テンプレートの作成。ベーススナップショットのCI設定を参照できる場合は `gate1_profiles/CAL-01.yaml`・`CAL-02.yaml` を実CI正本から抽出する（参照不可の場合はスキーマと抽出スクリプトのみ用意し、`OPEN_ISSUES.md` の OI-01 へ引き継ぐ）。
* **完了条件（DoD）**：`pytest` が実行可能であり、全設定テンプレートのYAML/JSON構文検証が通ること。

### Step 1：SQLite永続化層・Git先行バックアップ同期
* **作業内容**：`DESIGN.md` 第3節のSQLiteスキーマ作成スクリプト（`schema.sql`）、マイグレーション初期化、DAL（Data Access Layer）、および `sync_backup.py`（Git先行コミット→SQLite更新→バックアップ整合性チェック）の実装。
* **完了条件（DoD）**：
  * `CLAIMED_REFUTED` 時に `agent_evidence_ref` が空ならDB制約で拒否される単体試験がPASS。
  * Git未存在の `ledger_git_sha` を検出した際に Fail-Closed（起動停止）する単体試験がPASS。

### Step 2：履歴剥離スナップショット生成器・Gate 1ランナー・ExecutionBackend
* **作業内容**：
  * `snapshot_builder.py`：`git archive` で履歴を剥離し単一初期コミットを生成するツール（実験管理者／Muse実行用）。
  * `gate1_runner.py`：変更・ステージ済み・未追跡ファイルを網羅する改変禁止パス検査、および `gate1_profiles/*.yaml` に従う決定論的実行ラッパー（所要時間・ピークRSS計測付き）。
  * `execution_backend.py`：`LocalContainerBackend`（Mode A）と `RemoteSSHContainerBackend`（Mode B: K8 Plus分離）の共通抽象クラス。
* **完了条件（DoD）**：
  * 既存テスト変更、`.github/` 変更、および**未追跡ファイルの新規追加**の3パターンすべてが終了コード10で拒否される単体試験がPASS。

### Step 3：冪等外部操作（Check-Before-Act）とクラウドレビュー検証層
* **作業内容**：
  * `idempotency.py`：`idem_key` 生成（`attempt_no` 不含）、`external_ops` / `op_attempts` 記録、HTMLコメントタグ照合による重複防止ロジック。
  * `cloud_review_client.py`：YAMLレビューコメントのパーサ、および `reviewed_patch_sha256 == candidate.patch_sha256` の厳格照合（不一致時は `STALE_HASH` として承認無効化）。
* **完了条件（DoD）**：
  * 同一 `idem_key` でクラッシュ後の再試行を2回シミュレートし、二重投稿が発生せず `DUPLICATE_DETECTED` が記録される単体試験がPASS。
  * 古いパッチハッシュへの `APPROVE` が `STALE_HASH` として拒否される単体試験がPASS。

### Step 4：ステートマシン・4群スケジューラ・クラッシュReconcile
* **作業内容**：
  * `state_machine.py`：状態遷移、6分類Verdict、同一エラーハッシュ連続打ち切り、全メトリクス（`wall_time_sec`, `gpu_occupancy_sec`, `cloud_wait_sec`, トークン数, `retry_count`）の累積記録。
  * `scheduler.py`：G1〜G4の4群実行ロジック（G3/G4の並列生成と選抜、落選候補の `DISCARDED_BY_SELECTOR` 保存）。
  * `main.py`：起動時Reconcile（`RUNNING` / `PENDING` の安全復旧）。
* **完了条件（DoD）**：モックLLM・モッククラウドを用いた4群すべてのエンドツーエンド遷移テスト、および途中強制終了からのReconcile復旧テストがPASS。

### Step 5：独立評価器（Evaluator）と集計レポート生成器
* **作業内容**：
  * `evaluator.py`：生成コンテナ破棄後にクリーン環境へパッチと Hidden Test を一時適用して評価し、終了後に即削除するランナー。採用候補およびGate 1通過済み棄却候補の双方を評価。
  * `hidden_preflight.py`：Hidden Testが「修正前スナップショットでFAILし、既知の正解パッチでPASSすること」を事前検証するスクリプト。
  * `report_generator.py`：4群比較表（完遂率・Weighted Value・FPR・過剰棄却FN率・時間・トークン・GPU占有・クラウド待ち時間・再試行回数）のMarkdown/JSON出力。
* **完了条件（DoD）**：棄却候補に正解パッチを混ぜたモック試験で、過剰棄却率（FN）とすり抜け率（FP）が正確に算出されること。

### Step 6：受入試験（Agy完結分）と引継ぎパッケージ整備
* **作業内容**：`ACCEPTANCE_TESTS.md` のうちモック／コンテナ単体で検証可能な項目をすべて実行し、証跡ログを保存。実機確認が必要な項目（EVO 61.4 GiB実測、実CI所要時間、クラウドAI実参加）をチェックリスト化してMuseへ引き渡す。
* **完了条件（DoD）**：Agy担当分の全単体・結合試験がPASSし、コード・ドキュメント間の不整合がゼロであること。

---

## 3. 成果物一覧（Agyから引き渡すもの）

1. `orchestrator/` 配下のPython実装一式および `pyproject.toml`
2. `state/schema.sql`（SQLite初期化スキーマ）
3. `config/` 配下の設定テンプレート一式（`experiment_freeze.yaml`, `protected_paths.txt`, `gate1_profiles/` テンプレート）
4. `scripts/` 配下の補助スクリプト（`snapshot_builder.py`, `hidden_preflight.py`, `report_generator.py`）
5. `tests/` 配下の全単体・結合試験コードと実行ログ（証跡）
6. 実機配備時の差分確認メモ（`OPEN_ISSUES.md` の更新案）
