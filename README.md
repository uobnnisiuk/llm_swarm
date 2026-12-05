# LLM Swarm（共同研究プロジェクト）

異種AI・ローカルLLMによる研究開発スウォームの構築と実証。設計（Gemini アプリ版）、実装（Gemini / Agy）、独立した敵対レビュー（Claude）、設計・実装レビューと実験方法の検証（ChatGPT）、実機検証（Qwen4）、全体の実行管理・実機配備・性能測定（Muse）を分担し、本リポジトリを共通の正本とする。

## 現在の状態（2026-12-05）

* Phase 1 初号機の実装と、Agy 完結分の受入試験証跡（単体・結合 20 件、実 SIGKILL 復旧試験を含む）を登録済み。
* **独立したコードレビュー（敵対レビュー）と実機受入試験は未完了。** 実装完了報告をもって検証完了とは扱わない。
* 公開時の固定点と原実装との差分は `docs/PUBLICATION_RECORD.md` を参照。
* 設計資料9文書は `docs/design/` に収録。実装側の未検証課題は `docs/OPEN_ISSUES.md`、仕様調整記録は `docs/SPEC_RECONCILIATION.md`、実機引継ぎ手順は `docs/MUSE_HANDOFF.md`。

## 共同研究体制

| 担当 | 役割 |
| :--- | :--- |
| オーナー | 研究方針、重要な意思決定 |
| Muse | 全体の実行管理、AI間の調整、実機配備、性能測定 |
| ChatGPT | 共同管理、設計・実装レビュー、実験方法の妥当性検証 |
| Gemini（アプリ版） | 設計担当 |
| Gemini（Agy） | 実装・指摘事項の修正（GitHub への直接書き込みは行わず、反映は Muse が代行） |
| Claude | 独立した敵対レビュー |
| Qwen4 | 実機上の技術検証、生成・探索、適切な実装作業 |

設計時点の権限マトリクスは `AGENTS.md` §1 を参照。運用上の役割分担は上表（オーナーの 2026-12-05 付け割り当て）を優先する。

## 管理タスク（Linear: プロジェクト Swarm）

* UOB-98 実装成果物と設計正本を共有リポジトリへ登録
* UOB-99 初号機の独立・敵対レビュー
* UOB-100 実機受入試験と環境較正
* UOB-101 Stage A較正とStage B評価条件の凍結
* UOB-102 Stage B：4群24ランの比較実験
* UOB-103 Phase 2：並列稼働数の拡張と配分評価

---

# Swarm Phase 1 Implementation (`swarm-phase1`)

自律型マルチエージェント・スウォーム初号機（Phase 1）の実装リポジトリ。引継ぎ設計パッケージ9文書を正本として、Python + SQLite（WAL / `synchronous=FULL`）+ Git + 隔離コンテナ抽象による最小堅牢構成を実装している。

## 構成

* `config/`
  * `experiment_freeze.yaml`：凍結設定テンプレート（4群・予算・タイムアウト・Mode A/B）
  * `node_paths.yaml`：3ノード（K8 Plus / EVO-X3 / Mac mini M4）の外部化パス設定テンプレート
  * `protected_paths.txt`：改変・新規追加（未追跡含む）禁止パス正規表現リスト
  * `gate1_profiles/CAL-01.yaml`, `CAL-02.yaml`：`Footprint-sim` ベースコミット `.github/workflows/ci.yml` 正本から抽出した Gate 1 実行プロファイル
* `state/schema.sql`：7テーブル（`tasks`, `runs`, `candidates`, `cloud_reviews`, `independent_evaluations`, `external_ops`, `op_attempts`）の完全SQLiteスキーマ
* `orchestrator/`
  * `models.py`, `config.py`：モデル定義、設定バリデーション、本番リポジトリ書込防止ガード
  * `db.py`, `sync_backup.py`：SQLite DAL、Git先行2フェーズコミット、バックアップ復元・Fail-Closed整合性検証
  * `execution_backend.py`：`Mode A (EVO)` / `Mode B (K8ビルド分離)` 切替抽象とテスト用サブプロセスバックエンド
  * `gate1_runner.py`：改変禁止パス検査（未追跡含む・終了コード10）＋ 実CIプロファイル実行ラッパー
  * `idempotency.py`, `cloud_review_client.py`：Check-Before-Act冪等外部操作、`gh` CLI隔離PRトランスポート、YAMLレビューパーサ、`STALE_HASH` 無効化
  * `llm_client.py`, `state_machine.py`, `scheduler.py`, `main.py`：Strataクライアント抽象、6分類Verdictステートマシン、4群スケジューラ、起動時クラッシュReconcile
  * `evaluator.py`：独立評価器（採用候補・棄却候補双方をHidden Testで評価、一時ディレクトリ即削除、盲検ルーブリックシート出力）
* `scripts/`
  * `check_protected_paths.sh`：独立シェルスクリプト版 改変禁止パス検査
  * `extract_ci_profile.py`：`.github/workflows/ci.yml` からの決定論的Gate 1プロファイル抽出
  * `snapshot_builder.py`：履歴剥離スナップショット生成およびリークスキャナ
  * `hidden_preflight.py`：Hidden Test事前妥当性確認（修正前FAIL／正解PASS）
  * `report_generator.py`：4群比較レポート（完遂率・Weighted Value・FPR・FNR・6分類Verdict・全資源メトリクス）生成
  * `run_acceptance_suite.py`：Agy完結分の受入試験一括実行・証跡保存スクリプト
* `tests/`：Step 1〜Step 6 の単体・結合・実`SIGKILL`クラッシュ復旧試験（`unittest` および `pytest` 双方互換）
* `docs/`
  * `SPEC_RECONCILIATION.md`：仕様書間の軽微な矛盾・解消根拠記録（SR-01〜SR-09）
  * `OPEN_ISSUES.md`：未検証課題台帳（OI-01〜OI-12）更新案
  * `MUSE_HANDOFF.md`：Muse向け実機配備・検証引継ぎ手順書
* `ledger_repo/audit/acceptance/`：Agy完結分受入試験の証跡ログ

## テスト実行

```bash
python3 -m unittest discover -s tests -v
# pytest 導入環境の場合:
pytest -v

# Agy完結分の受入試験証跡ログ生成:
python3 scripts/run_acceptance_suite.py
```

### Step 6 非公開監査設定（任意）

`tests/test_step6_syntax_and_at01_audit.py` のうち非公開情報・ローカルミラーに依存する2検査は、リポジトリ外の設定から読み込む方式となっている。

* **禁止リークトークン検査（`test_at01_no_forbidden_leak_tokens`）**
  * 参照優先順：① 環境変数 `SWARM_FORBIDDEN_LEAK_TOKENS`（カンマ／改行区切り） → ② 環境変数 `SWARM_FORBIDDEN_LEAK_TOKENS_FILE` → ③ `~/.config/swarm-phase1/forbidden_leak_tokens.{yaml,yml,txt}`
  * 非公開設定が無い環境では理由を表示してスキップされ、他のテストは通常どおり実行される。環境変数で明示指定されたファイルが存在しない／不正な場合は失敗（FAIL）する。
* **読み取り専用リポジトリ履歴剥離検査（`test_at02_real_readonly_cal_commits_strip_history_cleanly`）**
  * 参照優先順：① 環境変数 `SWARM_READONLY_SOURCE_REPO` → ② `SWARM_NODE_PATHS_FILE`（未指定時は `config/node_paths.yaml`）の `control_plane.readonly_source_repo`
  * 未設定または指定パスに `.git` が存在しない環境では理由を表示してスキップされる。
