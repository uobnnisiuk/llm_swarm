# 仕様間の軽微な矛盾・整合性解消記録（SPEC_RECONCILIATION.md）

本ドキュメントは、引継ぎパッケージ9文書を正本として通読・実装する際に検出された**軽微な仕様矛盾・実装上の未定義箇所**について、根拠と修正内容を記録したものである。重大な設計変更（アーキテクチャ変更、スコープ外技術導入、実験設計変更）は一切行っていない。

---

## 解消一覧

### SR-01: `external_ops.idem_key` の生成長（全文 vs 先頭24桁）
* **該当箇所**：`DESIGN.md` 第3節 SQLコメント（`sha256(run_id : logical_op_type : target_ref)`）vs `DESIGN.md` 第6.1節（`sha256(...).hexdigest()[:24]`）
* **根拠**：第6.1節のPython式が具体的実装仕様であり、96bit（24文字hex）はPhase 1規模で衝突リスクがなく、GitHub PRコメントの `<!-- swarm-idem: <idem_key> -->` マーカーにも簡潔に収まる。
* **修正内容**：`idempotency.py` および `state/schema.sql` コメントを `hexdigest()[:24]` に統一した。

### SR-02: `cloud_reviews.decision`（`APPROVE`）と `candidates.gate2_decision`（`APPROVED`）の命名差
* **該当箇所**：`DESIGN.md` 第3節 `candidates.gate2_decision`（`'APPROVED'`）vs `cloud_reviews.decision` および第6.2節YAMLスキーマ（`'APPROVE'`）
* **根拠**：レビューコメント側の動詞形（`APPROVE`）と候補側の過去分詞状態（`APPROVED`）はいずれも意図されたスキーマ定義であり、両者を維持したまま変換マッピングを明文化するのが最も安全。
* **修正内容**：`cloud_review_client.py` にてハッシュ一致時の `APPROVE` を `candidates.gate2_decision = 'APPROVED'` にマッピングし、ハッシュ不一致時は `cloud_reviews.is_hash_valid = 0` かつ `candidates.gate2_decision = 'STALE_HASH'` として承認を無効化する。YAML構文エラー時は `cloud_reviews` へ不正レコードを入れず、フォーマット修正依頼（上限 `max_format_repair_requests`）後に超過したら `candidates.gate2_decision = 'ERROR'` およびラン `BLOCKED_EXTERNAL` とする。

### SR-03: `candidates` テーブルにおけるGate 2審査待ち中の中間状態
* **該当箇所**：`DESIGN.md` 第3節 `candidates.disposition`（5種の最終値のみ定義）および `cloud_reviews.candidate_id REFERENCES candidates(candidate_id)`
* **根拠**：外部キー制約および `GATE2_REVIEWING` 中のクラッシュ復旧（Reconcile）を成立させるには、Gate 1通過直後・Gate 2応答受信前に `candidates` 行を永続化する必要がある。最終値（`SUPERSEDED` 等）を仮入れすると異常終了時にFN集計を歪める恐れがある。
* **修正内容**：`candidates.disposition` の `CHECK` 制約に中間状態 `'PENDING_GATE2'`、`candidates.gate2_decision` に `'PENDING'` を追加した。エージェントフェーズ通常完了時には必ず5種の最終値（`SELECTED_FINAL`, `REJECTED_BY_GATE1`, `REJECTED_BY_GATE2`, `DISCARDED_BY_SELECTOR`, `SUPERSEDED`）へ遷移し、`report_generator.py` のFN計算は `REJECTED_BY_GATE2` と `DISCARDED_BY_SELECTOR` のみを対象とするため、評価指標への影響はない。

### SR-04: `IMPLEMENTATION_PLAN.md` Step 4 の `RUNNING` 表記と `runs.state` の整合
* **該当箇所**：`IMPLEMENTATION_PLAN.md` Step 4（`RUNNING / PENDING の安全復旧`）vs `DESIGN.md` 第3節 `runs.state`（`'QUEUED', 'GENERATING', 'GATE1_VERIFYING', 'GATE2_REVIEWING', 'REFINING', 'COMPLETED_AGENT_PHASE', 'EVALUATED'`）
* **根拠**：`DESIGN.md` のスキーマが正本であり、`RUNNING` は実行中状態群の総称、`PENDING` は `external_ops.status = 'PENDING'` を指す。
* **修正内容**：`runs.state` は `DESIGN.md` 正本通りとし、起動時 Reconcile はすべての非終端実行状態（`GENERATING`, `GATE1_VERIFYING`, `GATE2_REVIEWING`, `REFINING`）および `external_ops.status = 'PENDING'` を復旧対象として扱う。

### SR-05: `CLAIMED_REFUTED` 時の `agent_evidence_ref` 空白文字チェック
* **該当箇所**：`DESIGN.md` 第3節 `CHECK (agent_verdict != 'CLAIMED_REFUTED' OR (agent_evidence_ref IS NOT NULL AND length(agent_evidence_ref) > 0))`
* **根拠**：空白のみの文字列（`"   "`）は `length() > 0` を通過してしまう。また `agent_verdict IS NULL` を明示した方がSQL三値論理の意図が明確になる。
* **修正内容**：`CHECK (agent_verdict IS NULL OR agent_verdict != 'CLAIMED_REFUTED' OR (agent_evidence_ref IS NOT NULL AND length(trim(agent_evidence_ref)) > 0))` として空白のみも拒否するよう強化した。

### SR-06: 実CI（`.github/workflows/ci.yml`）のステップ順とオフラインNuGetリストア
* **該当箇所**：`ACCEPTANCE_TESTS.md` AT-06本文（`dotnet format`・`dotnet build`・`dotnet test` の順で列挙）vs `DESIGN.md` 第5.2節（実CI正本の順序をそのまま抽出）および実際の `CAL-01` / `CAL-02` ベースコミットの `.github/workflows/ci.yml`
* **確認事実 `[事実]`**：ローカルの `footprint-sim` ベースコミット（`18ed7c56...`, `22e36d1e...`）の `.github/workflows/ci.yml` を読み取り専用で確認した結果、両コミットのCIおよび `global.json`（SDK `8.0.100`）は完全一致しており、実CIの実行順は以下であった：
  1. `python3 -m unittest discover -s .github/scripts -p 'test_*.py' -v`（`PYTHONDONTWRITEBYTECODE=1`）
  2. `bash scripts/check-environment.sh`
  3. `dotnet restore FootprintSim.sln`
  4. `dotnet build FootprintSim.sln --no-restore -c Release`
  5. `dotnet test FootprintSim.sln --no-build --no-restore -c Release`
  6. `dotnet format FootprintSim.sln --verify-no-changes --no-restore`
  7. S0 シナリオ実行
  8. S1 シナリオ実行
  9. 全戦略評価ハーネス実行（`--seeds 0..19 --strategies all`）
* **修正内容**：`DESIGN.md` 第5.2節の原則に従い、実CIの正確な順序を `config/gate1_profiles/CAL-01.yaml` および `CAL-02.yaml` に採用した。さらに `--network=none` コンテナ内で `obj/project.assets.json` を生成できるよう、Restoreステップに `--source /nuget_cache --ignore-failed-sources`、Buildステップに `-m:2`（`DESIGN.md` 第2節準拠）を付与し、元のCIコマンドも `ci_original_command` として併記した。

### SR-07: `.gitignore` および `.csproj` の改変禁止パス追加
* **該当箇所**：`DESIGN.md` 第5.1節 `protected_paths.txt` の基本パターン例
* **根拠**：`git ls-files --others --exclude-standard` は `.gitignore` を参照するため、`.gitignore` の改変を許すと保護ディレクトリ内の新規未追跡ファイルを隠蔽できる抜け道が生じる。また `.csproj` 改変により任意の MSBuild ターゲットを注入可能になる。SDK形式の .NET 8 プロジェクトでは `src/` 配下への新規 `.cs` ファイル追加に `.csproj` 編集は不要である。
* **修正内容**：`config/protected_paths.txt` に `^\.gitignore$` および `\.csproj$`、さらに `Footprint-sim` 実リポジトリ構造に存在する `^tools/` を追加した。

### SR-08: `claims/<run_id>.json` の `independent_verdict` 更新タイミング
* **該当箇所**：`DESIGN.md` 第6.3節（`claims/<run_id>.json` に `independent_verdict` を含む）
* **根拠**：エージェントフェーズ完了（`COMPLETED_AGENT_PHASE`）時点では独立評価がまだ実行されていない。
* **修正内容**：`COMPLETED_AGENT_PHASE` 到達時に `independent_verdict: null` で `claims/<run_id>.json` を初回出力・Gitコミットし、独立評価完了（`EVALUATED`）時に `independent_verdict`（`"PASS"` / `"FAIL"`）を反映して再コミットする2段階更新とする。

### SR-09: `pytest` 未導入環境との互換性（標準 `unittest` 互換テスト）
* **該当箇所**：`IMPLEMENTATION_PLAN.md` Step 0（`pytest` 実行可能）
* **状況**：Agy隔離環境には `pytest` パッケージがオフライン未導入であり、`python3 -m unittest` のみ標準利用可能。
* **修正内容**：`pyproject.toml` に `pytest` 設定および依存定義を整備しつつ、全テストケースを `unittest.TestCase` ベースで記述することで、`python3 -m unittest discover -s tests -v`（オフライン標準環境）と `pytest`（K8 Plus等）の双方でそのまま完全実行可能とした。

### SR-10: `reviewer_model_id` 不一致返答の `cloud_reviews.is_hash_valid=0` 記録（SWARM-ADV-3）
* **該当箇所**：`DESIGN.md` 第3節・第6.2節 `cloud_reviews.is_hash_valid` および SR-02／AT-11（ハッシュ不一致による承認の無効化）
* **理由**：`reviewer_model_id` が allowlist の期待値と不一致の返答を黙って捨てると、外部レビュー者からの無応答（外部タイムアウト）と区別できず、監査証跡も残らないため（SWARM-ADV-3）。
* **修正内容**：
  1. ADV-3 修正以降、allowlist 登録済みレビュー者からの返答で `reviewer_model_id` が allowlist の期待値と不一致の場合も、生返答を `reviews/` に保存したうえで `cloud_reviews` に `is_hash_valid=0` で記録し、形式修正依頼へ回す。これは SR-02／AT-11 の従来定義（`is_hash_valid=0`＝ハッシュ不一致による承認の無効化）への意味の追加であり、従来定義を置き換えるものではない。
  2. その際、`cloud_reviews.reviewer_model_id` 列には allowlist 側の期待値を記録し、レビュー者の自己申告値は生返答ファイル（`reviews/`）でのみ参照する。
  3. モデル ID 不一致の返答に含まれるトークン（`token_usage`）はランのトークン集計に数えない。
* **留意点**：DB から `is_hash_valid=0` を条件に「古い版の承認を無効化した件数」（AT-11 の観点）を数える場合、モデル ID 不一致の件数も混ざる。区別用の列は追加しない。
