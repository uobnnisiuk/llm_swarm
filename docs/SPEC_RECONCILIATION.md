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
* **修正内容**：`candidates.disposition` の `CHECK` 制約に中間状態 `'PENDING_GATE2'`、`candidates.gate2_decision` に `'PENDING'` を追加した。エージェントフェーズ完了時には必ず最終値（当初の5種 `SELECTED_FINAL`, `REJECTED_BY_GATE1`, `REJECTED_BY_GATE2`, `DISCARDED_BY_SELECTOR`, `SUPERSEDED`、および SR-19 で追加した運用失敗終了用の `ABORTED_OPERATIONAL` の計6種）へ遷移し、`report_generator.py` の品質 FN 計算はラン verdict によらず候補の disposition 基準で `REJECTED_BY_GATE2` と `DISCARDED_BY_SELECTOR` のみを対象とする（`ABORTED_OPERATIONAL` は品質 FN へ数えない）ため、評価指標への影響はない（運用失敗時の扱いと G2／G4 間の FN 集計統一の詳細は SR-19 を参照）。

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

### SR-11: Gate 1 ワークスペース整合性検査からの宣言済みビルド成果物の除外（SWARM-ADV-5）
* **該当箇所**：`DESIGN.md` 第5節（Gate 1 実行）、CG-03 R3（Gate 1 実行前後のワークスペース整合性検査）
* **理由**：実 CI プロファイル（`CAL-01.yaml` / `CAL-02.yaml`）は `dotnet restore`・`dotnet build` を実行し、.NET SDK は既定で各プロジェクト配下に `bin/`・`obj/` を生成する。`Gate1Runner.run` が実行前後のスナップショット比較で `.git` 以外の全パスを無条件に不一致（exit 11 / `WORKDIR_STATE_MISMATCH`）としていたため、正しい候補であっても Gate 1 を必ず失敗する問題があった（SWARM-ADV-5）。
* **修正内容**：
  1. 信頼側（オーケストレータの `config/gate1_profiles/`）のプロファイルに `build_artifact_dirs`（単一ディレクトリ名のリスト、実プロファイルでは `["bin", "obj"]`）を宣言できるようにし、不正な値（非リスト、空文字列、`/`・`\` を含む要素等）は `profile_validation`（exit 2 / `[GATE1_FAIL:INVALID_BUILD_ARTIFACT_DIRS]`）で fail-closed に拒否する。
  2. `Gate1Runner.run` の実行前後比較では、実行前スナップショット（`pre_state`）に存在しなかった新規パスに限り、親ディレクトリ要素が宣言ディレクトリ名と一致するパス、またはパス自体がディレクトリであり末尾要素が宣言ディレクトリ名と一致するパスをビルド成果物として比較から除外する（既存ファイルの改変・削除、ファイル名自体が `bin`/`obj` と一致するだけの新規ファイル、および宣言のないプロファイルでの全変更は従来どおり exit 11 で失敗とする）。
  3. 除外されたパスはソート済みリストとして `Gate1Result.build_artifact_paths` に監査記録として残し（成功・不一致失敗の双方で記録）、`RunStateMachine` での `Gate1Result` 再構築時にも引き継ぐ。候補はプロファイルを変更できないため、信頼境界は維持される。
* **不採用案とその理由**：
  * **後片付け（`cleanup_after_run`）方式**：成果物は各プロジェクト配下にネストして生成される（`src/<proj>/bin` 等）ため字句パス列挙では列挙しきれず、またコンテナが root で生成した成果物を非 root のオーケストレータが削除できない懸念が残るため不採用とした。
  * **比較対象を tracked＋保護パスのみに限定する方式**：CI 実行中に生成された成果物以外の新規ファイル（意図しない生成物や改変の痕跡）の検出まで失われ、CG-03 R3 の目的を弱めるため不採用とした。
* **留意点**：本修正の自動試験は偽 `dotnet` によるオフライン再現で確認しており、実 .NET SDK および Docker コンテナ環境での動作確認は実機受入試験（AT-06）の範囲であり未確認である。

### SR-12: パース不能なレビュー返答の `cloud_reviews.is_hash_valid=0`・`decision='ERROR'` 記録（SWARM-ADV-4 回帰）
* **該当箇所**：`DESIGN.md` 第3節・第6.2節 `cloud_reviews` スキーマおよび SR-02・SR-10（無効返答の永続化と `is_hash_valid=0` 記録）
* **理由**：allowlist 登録済みレビュー者からのパース不能な返答（`ReviewFormatError`）を `cloud_reviews` に記録しないまま形式修正依頼を送ると、再起動後の再開時に `seen_comment_ids` へ含まれず「未見コメント」として再評価され、形式修正カウンタ（`format_repairs`）が二重に進んで正当なレビュー過程が上限超過で打ち切られる（SWARM-ADV-4 回帰）。
* **修正内容**：
  1. SR-10 への意味追加として、allowlist 登録済みレビュー者からのパース不能な返答（`comment.comment_id` が非空の場合）も、生返答を `reviews/<review_id>.md` に保存したうえで `cloud_reviews` に `is_hash_valid=0`、`decision='ERROR'`、`confidence=''`（パース不能のため申告なし）、`reviewed_patch_sha256=candidate.patch_sha256`、`reviewer_model_id=allowlist期待値` として永続化する（同一 `remote_comment_id` の既存記録がある場合は重複挿入せず既存記録を再利用する）。
  2. `state/schema.sql` の `cloud_reviews` テーブルの `CHECK` 制約を拡張し、`decision` に `'ERROR'`、`confidence` に `''` を許可する。
  3. パース不能な返答に `token_usage` は存在しないためトークン集計には数えない。また、allowlist 未登録レビュー者の返答は従来どおり無視し、`cloud_reviews` へ記録しない。
  4. **記録→後続 op 作成間のクラッシュ窓に対する再開時再評価規則の拡張（SWARM-ADV-4 残存）**：無効返答を `cloud_reviews`（`is_hash_valid=0`）に記録した直後、後続依頼の外部 op（形式修正依頼 `POST_FORMAT_REPAIR` または stale-hash 再レビュー依頼 `POST_REVIEW_REQUEST`／`stale-hash-rereview-*`）を作成する前にクラッシュすると、再開時に当該返答が既読（`seen_comment_ids`）となり後続依頼が永遠に発行されずタイムアウト（`BLOCKED_EXTERNAL`）するクラッシュ窓が残存していた。これを解消するため、`RunStateMachine._pending_followup_requeue_comment_id` を拡張し、PENDING の後続 op がある場合の既存規則に加え、PENDING が無い場合でも当該候補・パッチに対する PENDING／COMMITTED の後続 op 総数が記録済み無効返答（`is_hash_valid=0` かつ `remote_comment_id` 非空）の総数より少なければ最新の無効返答を未見に戻して再評価・後続 op 発行を行う（再評価時は既存 `cloud_reviews` 行を再利用するため行は増えない）。この総数比較規則はパース不能返答・モデル ID 不一致（形式修正依頼側）だけでなく、`STALE_HASH`（再レビュー依頼側）にも同一に適用される。
* **留意点**：`state/schema.sql` は DB 初期化時に `CREATE TABLE IF NOT EXISTS` で適用されるため、旧スキーマで作成済みの DB ファイルには自動では反映されない。実機受入はまだ開始しておらず実ランの DB は存在しないため、Stage A 以降は新スキーマで新規作成される前提でよい。また SR-10 と同様、`is_hash_valid=0` を条件に集計する場合はハッシュ不一致・モデル ID 不一致・パース不能エラーが混在する点に留意する。

### SR-13: .NET ツールチェーン設定ファイル・ネストした `.gitignore`・非 C# プロジェクトファイルの保護対象追加（SWARM-ADV-6）
* **該当箇所**：`AGENTS.md` §3（保護パス）、CG-03 の保護境界（`orchestrator/gate1_runner.py`・`orchestrator/llm_client.py`・`scripts/check_protected_paths.sh` のビルトイン保護パターン）
* **理由**：.NET ツールチェーンが読みうる設定ファイルはビルド・整形・テストの挙動を変えうるため、`Directory.Build.props` / `Directory.Build.targets` と同様に候補の変更対象から外す必要がある（SWARM-ADV-6）。また、`config/protected_paths.txt` の `NuGet.Config` は大文字小文字を区別するため小文字の `nuget.config` を取りこぼす点、およびネストした `.gitignore` や `.fsproj`/`.vbproj`/`.vcxproj` も同様の保護対象とする必要がある。
* **修正内容**：以下の10パターンを、大文字小文字を区別しない照合を行う3か所の定義（`orchestrator/gate1_runner.py` の `BUILTIN_PROTECTED_PATTERNS`、`orchestrator/llm_client.py` の `_BUILTIN_PROTECTED_PATTERNS`、`scripts/check_protected_paths.sh` の `BUILTIN_BUILD_PATTERNS`）すべてに追加した（`config/protected_paths.txt` は変更せず、既存パターンの削除・緩和も行わない）。
  * `(^|/)\.editorconfig$`
  * `(^|/)\.globalconfig$`
  * `(^|/)Directory\.Build\.rsp$`
  * `(^|/)global\.json$`
  * `(^|/)nuget\.config$`
  * `\.(csproj|vbproj|fsproj|vcxproj)\.user$`
  * `\.runsettings$`
  * `(^|/)\.config/dotnet-tools\.json$`
  * `(^|/)\.gitignore$`
  * `\.(fsproj|vbproj|vcxproj)$`
* **留意点**：各ファイルが `dotnet` の挙動へ実際にどの範囲で効くかは個別には未検証であり、本変更は「ビルド・整形・テストの挙動を変えうる設定ファイルは候補が変更できない保護対象とする」という防御側の判断として一括で保護対象に含めたものである。

### SR-14: 台帳巻き戻し・欠損に対する Fail-Closed 祖先検査、ミラー書込ガード、バンドル履歴照合（SWARM-ADV-8）
* **該当箇所**：`DEPLOYMENT.md` 第3.2節（Fail-Closed 整合性検証とバックアップ同期）、`ACCEPTANCE_TESTS.md` AT-14、`orchestrator/sync_backup.py`、`orchestrator/backup_bundle.py`、`orchestrator/main.py`
* **理由**：`DEPLOYMENT.md` 第3.2節が意図する台帳と SQLite の整合性は「コミットオブジェクトがローカル `.git` に残存していること」ではなく「SQLite が参照する全 `ledger_git_sha` が台帳 HEAD の履歴（祖先）に含まれていること」である。また、Git ミラー（`git push --mirror`）は世代を持たない単一の上書き先であるため、巻き戻しや空ディレクトリによる破壊的ミラー上書きを防ぐには書込側で整合性と fast-forward 性を検証する必要がある（SWARM-ADV-8）。
* **修正内容**：
  1. **祖先検査**：`LedgerSyncBackup.is_ancestor_of_head`（`git merge-base --is-ancestor <sha> HEAD`）を追加し、`verify_integrity_fail_closed` は各 run の `ledger_git_sha` についてオブジェクト存在（`commit_exists`）かつ HEAD の祖先（`is_ancestor_of_head`）の両方を満たさない場合に `LedgerIntegrityError`（CLI exit 20）を送出する。
  2. **検査・backup・evaluate 経路での暗黙 init 禁止および書込み前検査**：`verify_integrity_fail_closed` および `main.py` の `backup`・`evaluate` サブコマンドから `ensure_ledger_repo()` の呼び出しを削除した。台帳 `.git` が存在しない場合、`verify_integrity_fail_closed` は台帳を作り直さず `LedgerIntegrityError` を送出する。`backup` は `--status-only` 以外の実行時に `create_and_transfer_bundle` の前で、`evaluate` は `db.initialize()` 直後（実行バックエンド・`IndependentEvaluator` 構築および最初の書込みより前）で `verify_integrity_fail_closed()` を呼び、不整合や台帳欠損時は exit 20 で停止する。`backup --status-only` では読み取りのみ行う（台帳の初期化は `init-db` の明示呼び出しに限定する。コミット経路の `ensure_ledger_repo` 自体は検査通過後の書込み経路として変更せず、入口での整合性検査が先行するため暗黙 init が不整合を隠さない）。
  3. **ミラー書込ガード（整合性＋fast-forward）**：`check_mirror_refs_fast_forward` を追加し、`git ls-remote` で取得した既存ミラー refs がすべてローカルに同名で存在し、かつ各ローカル ref の祖先であることを確認する（新規空ミラーは許可し、不足オブジェクトがある場合は一時名前空間 `refs/swarm-mirror-check/*` へ fetch して判定後に `finally` で必ず削除する）。`sync_backups` はミラー push 前に `verify_integrity_fail_closed()` と `check_mirror_refs_fast_forward` を実行して失敗時に `LedgerIntegrityError` を送出し、`GenerationBackupManager._push_git_mirror` も `check_mirror_refs_fast_forward` 失敗時は push せず `(False, reason)` を返す。
  4. **バンドルの祖先一覧照合**：`stage_generation_bundle` が `git_head.json` に台帳 HEAD の全祖先 SHA 一覧（`ledger_ancestor_shas`: `git rev-list HEAD`）を記録し、`verify_bundle_directory` は同梱 `swarm.db` を読み取り専用で開いて `runs.ledger_git_sha` の非 NULL 値がすべて `ledger_ancestor_shas` に含まれることを検証する（DB 破損・テーブル欠損・一覧欠損・非包含 SHA はいずれも検証失敗）。
* **留意点**：本修正の自動試験はローカル bare リポジトリによるオフライン再現で確認しており、実 .NET・Mac 実機ミラーでの確認は AT-14 の範囲で未実施である。

### SR-15: トークン列の NULL 許容・部分欠測のラン単位 NULL 化・適用外と欠測の分離（SWARM-ADV-7）
* **該当箇所**：`DESIGN.md` 第3節（L130-133 の `runs` テーブル `local_prompt_tokens` / `local_completion_tokens` / `cloud_prompt_tokens` / `cloud_completion_tokens` の `INTEGER NOT NULL DEFAULT 0`）、`state/schema.sql`（L51-54）、`orchestrator/state_machine.py`、`scripts/report_generator.py`、`docs/OPEN_ISSUES.md`（OI-07）
* **理由**：
  1. **トークン列の NULL 許容（DESIGN.md からの意図的逸脱）**：CG-06 G4 に基づき、トークン usage の欠測（未取得）と実測値 `0` を厳密に区別するため、`state/schema.sql` では4つのトークン列を `INTEGER`（NULL 許容）としている。
  2. **部分欠測のラン単位 NULL 化**：同一ラン内で複数回のローカル生成またはクラウドレビューが行われ、一部だけ usage が欠測した場合に観測分だけを合算して非 NULL 値として保存すると、`report_generator.py` のラン単位カバレッジ集計で「100% 実測済み」と誤表示される（SWARM-ADV-7a）。
  3. **適用外（N/A）と欠測の分離**：クラウドレビューを構造的に呼ばないアーム（`G1_SINGLE_NO_CLOUD` / `G3_MULTI_NO_CLOUD`）のクラウドトークンは欠測ではなく適用外であり、欠測数やカバレッジ分母に含めると実測カバレッジを歪める（SWARM-ADV-7b）。また、書込範囲違反で Gate 1 を未実施のまま却下した候補の `gate1_duration_sec` / `gate1_peak_rss_mib` に `0.0` を入れると実測 0 と混同するため `NULL` とする（SWARM-ADV-7c）。
* **修正内容**：
  1. `orchestrator/state_machine.py` でチャネル（`local` / `cloud`）ごとの呼び出し回数・欠測回数（`local_usage_calls`, `local_usage_missing`, `cloud_usage_calls`, `cloud_usage_missing`）を追跡し、usage が欠測した呼び出しごとに監査ログへ `token_usage_missing` イベント（観測できた側の値を含む）を記録する。
  2. ラン内で1回でも usage が欠測したチャネル（`missing > 0`）については、DB（`runs`）および `claims/<run_id>.json` の `metrics` における当該チャネルの prompt/completion トークンを `NULL`（`None`）として保存する（選択肢 (i)）。あわせて `claims/<run_id>.json` に `token_usage_detail`（チャネルごとの `calls`, `missing`, `observed_prompt_tokens`, `observed_completion_tokens`, `partial_missing`）を記録し、観測できた分の合計と呼び出し内訳を後から参照できるようにする。
  3. `scripts/report_generator.py` の `_summarize_optional_int` に `not_applicable_count` を追加し、クラウドレビューを使用しないアーム（`not arm.uses_cloud`）のクラウドチャネルは全ランを `not_applicable_count` に計上して `missing_count` とカバレッジ分母から除外する。
  4. 書込範囲違反により Gate 1 未実施となった候補の `Gate1Result` は `duration_sec=None`, `peak_rss_mib=None` として `candidates` に `NULL` 保存する。
* **不採用案とその理由**：
  * **選択肢 (ii)（DB スキーマへの呼び出し単位カバレッジ列の追加）**：`runs` テーブルの schema 変更および既存マイグレーション／参照箇所への波及が大きく、Stage A 凍結前の変更範囲を超えるため不採用とした。
* **元の設計へ戻す条件**：全経路（ローカルおよび全クラウドレビュー経路）で usage 取得が保証され、欠測と実測 `0` を区別する必要が無くなった場合に、`DESIGN.md` L130-133 の `INTEGER NOT NULL DEFAULT 0` へ戻すことができる。
* **留意点（再開をまたいだ内訳カウンタの限界）**：既存の `runs` テーブル行には呼び出し単位の欠測内訳列を持たないため、クラッシュ等からの再開時に「保存済みトークン値がある過去呼び出しは usage あり」とは仮定せず、`*_usage_calls` / `*_usage_missing` カウンタは当該プロセスで観測した呼び出しのみを数える。再開をまたいだ完全な呼び出し履歴は監査ログ（`audit/<run_id>.jsonl`）を参照する。

### SR-16: Mode B ローカルコンテナの実行ユーザー指定（`--user`）と Gate 1 クリーン木後片付け失敗の運用分類（SWARM-ADV-5 残存）
* **該当箇所**：`orchestrator/execution_backend.py`（`LocalContainerBackend.build_command`・`RemoteSSHContainerBackend.build_command`）、`orchestrator/gate1_runner.py`（`Gate1Runner.run` のクリーン木 `swarm_gate1_clean_` 後片付け）、SR-11（SWARM-ADV-5）
* **理由**：`Gate1Runner.run` はクリーン木を `tempfile.TemporaryDirectory(prefix="swarm_gate1_clean_")` 内に構築し、ローカル実行（Mode B 等）ではコンテナの `/workspace` に rw マウントする。従来は `--user` を渡していなかったため、rootful ランタイム＋既定ユーザー `root` のイメージではビルド成果物（`bin/`・`obj/` 等）が uid 0 で生成され、`with` ブロック脱出時の後片付けで非 root オーケストレータが `PermissionError` を送出してラン全体が落ちる残存不具合があった（SWARM-ADV-5 残存）。
* **修正内容**：
  1. **ローカルコンテナの実行ユーザー前提（根本対策）**：`LocalContainerBackend.build_command` において、`resolve_host_paths=True`（ローカル実行）かつ POSIX 環境（`os.getuid`／`os.getgid` が利用可能）の場合に限り、`argv` の `run` の直後に `--user <uid>:<gid>` を付与し、ローカルコンテナをオーケストレータと同一の uid:gid で実行する。本前提は rootful ランタイムだけでなく、rootless ランタイムおよび root で動作するオーケストレータでも同等に成立する。
  2. **リモート経路へ `--user` を渡さない理由**：`resolve_host_paths=False`（`RemoteSSHContainerBackend` のリモート SSH 経由実行）では `--user` を付与しない。リモート側の uid は計算ノード側のユーザーに対応するため、制御ノードの uid:gid をそのまま計算ノード側コンテナへ渡す根拠がなく、Mode A の経路（rsync で引き戻し）は従来どおり変更しない。
  3. **後片付け失敗の分類（防御層）**：`Gate1Runner.run` の本体を `_run_impl` へ改名し、薄いラッパである `run` で `swarm_gate1_clean_` をパス（`exc.filename`／`exc.filename2`）または文字列表現に含む `PermissionError`／`OSError` のみを捕捉する。後片付け失敗を `ignore_errors` 等で握りつぶさず、運用上の失敗として `Gate1Result(passed=False, exit_code=2, failed_step="clean_tree_cleanup", termination_category="non_zero_exit", duration_sec=0.0, peak_rss_mib=None, error_summary="[GATE1_FAIL:CLEAN_TREE_CLEANUP_FAILED] ...", error_hash=compute_error_hash("clean_tree_cleanup", 2, error_summary, ""))` を返してランを継続可能とする。`swarm_gate1_clean_` を含まない `OSError` は従来どおり伝播させる。
* **同種箇所の走査結果**：
  * `orchestrator/evaluator.py` の `rmtree`（L166・L739）は同一ユーザーで作成する一時木を対象としており、コンテナ経由の生成物は本修正の `--user` が効くバックエンドを通るため整合する。
  * `orchestrator/sync_backup.py`、`orchestrator/backup_bundle.py`、`orchestrator/state_machine.py` の `rmtree` はいずれも同一ユーザーのローカルファイルのみを対象としており、他 uid の生成物を削除する本問題には当たらない。
* **留意点**：本修正の自動試験はコマンド組み立て検証および `TemporaryDirectory.cleanup` への例外注入によるオフライン検証で確認しており、実 Docker ランタイムおよび実 .NET SDK コンテナ環境での動作確認は AT-06／実機受入試験の範囲であり未確認である。

### SR-17: CLI `run` 経路への生成プロンプト禁止語（`forbidden_terms`）読み込み配線（SWARM-ADV-11）
* **該当箇所**：`orchestrator/main.py`（`run` サブコマンド）、`orchestrator/leak_tokens.py`、`tests/test_step6_syntax_and_at01_audit.py`、`orchestrator/llm_client.py`（`StrataHTTPClient`）、`orchestrator/state_machine.py`（`RunStateMachine`）
* **理由**：`StrataHTTPClient` および `RunStateMachine` の最終プロンプト漏洩検査は `forbidden_terms` が設定されている場合にのみ動作するが、従来 `orchestrator/main.py` の `run` 経路は両者を `forbidden_terms` 未指定（既定の空タプル）で構築しており、非公開設定の読み込み実装も `tests/test_step6_syntax_and_at01_audit.py` にのみ存在していた（SWARM-ADV-11）。
* **修正内容**：
  1. **読み込みロジックの一本化**：`tests/test_step6_syntax_and_at01_audit.py` にあった非公開設定読み込みロジック（環境変数 `SWARM_FORBIDDEN_LEAK_TOKENS`／`SWARM_FORBIDDEN_LEAK_TOKENS_FILE` および既定パス `~/.config/swarm-phase1/forbidden_leak_tokens.{yaml,yml,txt}`）を本番モジュール `orchestrator/leak_tokens.py`（`load_forbidden_leak_tokens`）へ移し、`tests/test_step6_syntax_and_at01_audit.py` も同一実装を import して利用するよう統一した。
  2. **`run` 経路への配線**：`orchestrator/main.py` の `run` 分岐先頭（`db.initialize()` 直後）で `load_forbidden_leak_tokens()` を呼び、取得した禁止語を `forbidden_terms=tuple(tokens or ())` として `StrataHTTPClient` と `RunStateMachine` の双方へ渡す。
  3. **失敗条件と終了コード**：明示指定された環境変数・ファイルが存在しない、空である、または不正形式である場合は `test_step6` と同一の `ValueError` 条件で失敗させ、標準エラーへ `FORBIDDEN_TOKEN_CONFIG_ERROR: ...` を出力して終了コード `25` を返す（既存の起動設定検証エラー `24` と区別する）。
  4. **未設定時の動作**：環境変数・既定ファイルのいずれも存在しない場合（`load_forbidden_leak_tokens()` が `None` を返す場合）は禁止語なし（空タプル）で従来どおり動作する。
* **同種箇所の走査結果**：本番コード全体で `StrataHTTPClient(` および `RunStateMachine(` を構築する箇所は `orchestrator/main.py` の `run` 分岐内の2か所のみであり、双方に `forbidden_terms` を配線した。

### SR-18: 凍結マニフェストの対象範囲を全登録課題へ固定し `run`／`backup` の組み立て経路を統一（SWARM-ADV-9）
* **該当箇所**：`orchestrator/config.py`（`build_registered_tasks_freeze_manifest`）、`orchestrator/main.py`（`run`・`backup` サブコマンド）
* **理由**：従来の `orchestrator/main.py` の `run` は `--task-id` の指定内容（部分集合 vs 全件）に応じて `snapshot_refs`・`spec_paths`・`gate_profile_paths`・`planned_runs` を組み立てていたため、同じ凍結入力でも分割投入と全件投入で `experiment_freeze_sha256` が変化し、レポート集計のハッシュ一致検査やクラッシュ後の引数なし再開で `FREEZE_MISMATCH`（exit 22）を引き起こす問題があった。また `backup` は課題情報を含めない第3の入力からマニフェストを組み立てていたため、`backup` が記録する `freeze_manifest_sha256` が `run` の記録値と一致しない問題があった（SWARM-ADV-9）。
* **修正内容**：
  1. **ハッシュ範囲の固定（凍結入力全体・呼び出し方非依存）**：凍結マニフェストは「凍結入力全体の関数」であって呼び出し方に依存しないものとし、`orchestrator/config.py` に共通関数 `build_registered_tasks_freeze_manifest` を追加した。対象課題は `--task-id` の指定にかかわらず常に DB に登録された全課題（`db.list_tasks()`）とし、`--task-id` は `ExperimentScheduler.enqueue_matrix` の投入範囲のみを制御する。
  2. **`run`／`backup` の組み立て経路統一**：`orchestrator/main.py` の `run` と `backup` の双方で `build_registered_tasks_freeze_manifest` を呼び出すよう統一し、`backup` が記録する `freeze_manifest_sha256` を `run` の記録値と一致させた。マニフェストバージョン（`freeze-manifest-v1`）および正規化・ハッシュ計算方式（`compute_freeze_manifest_sha256`）は変更しない。
  3. **実行前のハッシュ表示**：`run` は `enqueue_matrix`・`run_all_queued` 実行開始前に `{"event": "run_start", "freeze_sha256": "..."}` を標準出力へ即時出力（`flush=True`）し、完了時の JSON 出力にも `freeze_sha256` を含める。
  4. **検出力の維持**：凍結入力（freeze 設定・保護パス・node_paths・登録課題のスナップショット／仕様／プロファイル・プロンプト・ルーブリック・計画ラン）が変わった場合は従来どおりハッシュが変化し、既存ラン再開時に `FREEZE_MISMATCH`（exit 22）となる。
* **同種箇所の走査結果**：本番コード（`orchestrator/`・`scripts/`）における `build_freeze_manifest`・`compute_experiment_freeze_sha256`・`compute_freeze_manifest_sha256` の呼び出し箇所を全件走査し、`orchestrator/main.py` の `run`・`backup` 以外の箇所（`orchestrator/config.py` 内部定義、`orchestrator/backup_bundle.py` のバンドル作成・検証ハッシュ計算）に呼び出し方依存の入力が残らないことを確認した。

### SR-19: ラン完了時の残存 `PENDING_GATE2` 候補の最終値化（`ABORTED_OPERATIONAL`）と G2／G4 間 FN 集計規則の統一（SWARM-ADV-10）
* **該当箇所**：`orchestrator/state_machine.py`（`_finalize`）、`orchestrator/models.py`（`CandidateDisposition`）、`state/schema.sql`（`candidates.disposition` の `CHECK` 制約）、`scripts/report_generator.py`（`compute_split_report`・`METRIC_DEFINITIONS`・`render_markdown_report`）、SR-03
* **理由**：
  1. 従来、`orchestrator/state_machine.py` の Gate 2 経路（再開経路・通常経路）および例外経路・G4 並列スロット異常終了経路が `BLOCKED_EXTERNAL`／`TIMEOUT`／`RESOURCE_ABORTED` 等で `_finalize` を呼ぶ際、`PENDING_GATE2` の候補を更新しないまま `COMPLETED_AGENT_PHASE` へ遷移しており、SR-03 の「完了時に中間状態を残さない」宣言に反していた。
  2. 残存 `PENDING_GATE2` 候補の最終値化にあたり、品質判定による却下（`REJECTED_BY_GATE2`, `DISCARDED_BY_SELECTOR`）と運用中断による未決着（`ABORTED_OPERATIONAL`）の集計境界を G2／G4 間で明確に統一する必要がある。なお、CG-06 の確定規則により、`EXHAUSTED`（反復を使い切った終了）等のラン内で実際に品質判定を受けた候補（`REJECTED_BY_GATE2`, `DISCARDED_BY_SELECTOR`）はラン verdict によらず品質 FN として集計する（ラン単位の verdict で一律除外はしない）。
* **修正内容**：
  1. **運用失敗終了用の最終値 `ABORTED_OPERATIONAL` の追加**：品質理由の却下（`REJECTED_BY_GATE1`, `REJECTED_BY_GATE2`, `DISCARDED_BY_SELECTOR`）や次イテレーション置換（`SUPERSEDED`）と混同しないよう、`CandidateDisposition`（`orchestrator/models.py`）および `state/schema.sql` の `candidates.disposition` `CHECK` 制約に第6の最終値 `ABORTED_OPERATIONAL` を追加した。`orchestrator/evaluator.py` の `EVALUABLE_DISPOSITIONS` および `scripts/report_generator.py` の `FN_ELIGIBLE_DISPOSITIONS` には含めない。
  2. **完了境界（`_finalize`）でのみ遷移**：`RunStateMachine.execute_run` 内の `_finalize` において、`RunState.COMPLETED_AGENT_PHASE` をコミットする直前にのみ、当該ランの残存 `PENDING_GATE2` 候補をすべて `ABORTED_OPERATIONAL` へ遷移させる（`gate2_decision` が `'PENDING'` のままの場合は `'ERROR'` へ更新し、既存の `'ERROR'`・`'STALE_HASH'` や既記録の `rejection_reason` は保持する）。遷移は完了時点（`_finalize`）でのみ行い、再開可能な中間状態（`GATE1_VERIFYING`, `GATE2_REVIEWING`, `REFINING` や `_finalize` 到達前のクラッシュ）では `PENDING_GATE2` を変更しないため、`reconcile_on_startup` による Gate 2 再接続経路は維持される。
  3. **G2／G4 統一 FN 集計規則（候補 disposition 基準）と加算的な運用失敗別枠集計**：`scripts/report_generator.py` の `compute_split_report` では、候補の `disposition` に基づく同一規則を G2／G4 を含む全アームへ適用する。品質 disposition（`REJECTED_BY_GATE2`, `DISCARDED_BY_SELECTOR`）の Gate 1 通過候補はランの `agent_verdict` によらず従来どおり品質 FN 系（`rejected_gate1_passed_candidates`, `excessive_rejection_candidate_count`／`fn_candidate_count`, `excessive_rejection_rate_candidate`, `lost_solution_run_count`／`fn_run_count`, `lost_solution_run_rate`）へ数え、`ABORTED_OPERATIONAL` 候補は品質 FN へ数えない。あわせて、`ABORTED_OPERATIONAL` 候補および運用失敗 verdict（`EXHAUSTED`, `TIMEOUT`, `RESOURCE_ABORTED`, `BLOCKED_EXTERNAL`）のランについては、品質 FN 系の数値を変えない独立・加算的な別枠フィールド（`operational_failure_candidate_count`, `operational_failure_aborted_candidate_count`, `operational_failure_evaluated_pass_candidate_count`, `operational_failure_lost_solution_run_count`）へ集計し、Markdown レポートの運用失敗テーブルにも表示する。
* **留意点**：SR-12 と同様、`state/schema.sql` の `CHECK` 制約拡張は `CREATE TABLE IF NOT EXISTS` で適用されるため、旧スキーマで作成済みの DB には自動反映されない。実ランの DB は新スキーマで新規作成される前提とする。

### SR-20: DB 参照の台帳根拠ファイル（`raw_review_path`・`evaluator_log_path`）の状態遷移コミット包含・実在検査・バックアップ前スイープ（SWARM-ADV-18）
* **該当箇所**：`orchestrator/state_machine.py`（`execute_run` 内 `_transition`・`_collect_run_review_paths`）、`orchestrator/evaluator.py`（`evaluate_run` の既存行再利用分岐）、`orchestrator/sync_backup.py`（`verify_integrity_fail_closed`・`sync_backups`・共通ヘルパー `_collect_existing_evidence_files`／`_sweep_and_verify_tracked_evidence_files`）、`orchestrator/main.py`（`backup` サブコマンド）
* **理由**：
  1. `cloud_review_client.evaluate_review_comment` はクラウドレビュー生返答を台帳内 `reviews/rev-*.md` に書き `cloud_reviews.raw_review_path` へ記録するが、そのファイルを `git add` する経路が無く、`_finalize` のコミット対象も `claim_path` のみだった。
  2. `evaluator.evaluate_run` は既存の `independent_evaluations` 行を再利用する分岐で `existing.evaluator_log_path` を `extra_paths` に加えず、DB 挿入直後の SIGKILL 窓を経ると評価ログが二度とコミットされない問題があった。
  3. `sync_backup.verify_integrity_fail_closed` は `runs.ledger_git_sha` の存在・祖先関係のみを検査しており、DB 行が参照する台帳内根拠ファイルの欠落や、ミラー／スナップショット出力前の未追跡状態を検査していなかった。
  4. 一方で、SR-12（SWARM-ADV-4）および CG-07 が確立したクラッシュ窓（DB 行の挿入後・状態遷移コミット前）からの再開・修復では、根拠ファイルがディスク上に実在しつつ Git 未追跡である状態は修復可能な中間状態であり、起動時 `reconcile_on_startup` が最初に呼ぶ `verify_integrity_fail_closed` で未追跡を拒否すると正常な再開・修復が成立しない。根拠ファイルの喪失が確定するのはミラー push や SQLite スナップショットとして外部へ出る時点であるため、`verify_integrity_fail_closed` は実在検査を担い、追跡の強制（スイープ＋追跡検査）は外部出力の手前（`sync_backups` および `backup` CLI）で担う責務分離とする。
  5. CLI 構成では `LedgerSyncBackup(..., sqlite_backup_dir=None)` で構築されるため、復元に用いる SQLite スナップショット（世代バンドルの `swarm.db`）とミラーを外部へ出力する出口は `backup` サブコマンド（`GenerationBackupManager`）であり、同経路にも世代生成前の証跡スイープ＋追跡検査が必要であった（SWARM-ADV-18 残存）。
* **規則**：DB の行が指す台帳内ファイルは、その行を根拠に進む状態遷移のコミットに必ず含める。`verify_integrity_fail_closed` は DB 参照ファイルの実在を Fail-Closed で検査する。DB が台帳の外へ出る出口は `sync_backups` と `backup` CLI（世代バンドル）の両方であり、どちらも出力前に証跡スイープ＋追跡検査を通す。世代の `git_head.json` はスイープ後の HEAD で記録する。
* **修正内容**：
  1. **Gate 2 生返答の状態遷移コミット包含（R1）**：`RunStateMachine` に `_collect_run_review_paths(run_id)` を追加し、`execute_run` 内の `_transition` でコミット前に当該ランの全候補について `db.list_cloud_reviews(candidate_id)` を走査し、実在する台帳相対 `raw_review_path` を重複なく `extra_paths` へマージしてから `commit_state_transition` を呼ぶ（`_finalize` の `extra_paths=[claim_path]` は維持し収集分とマージする。実在しないパスは遷移側では追加せず、欠落検出は `verify_integrity_fail_closed`／`sync_backups` に委ねる）。これにより `COMPLETED_AGENT_PHASE`・`REQUEST_CHANGES` 後の `REFINING`・SR-12 再評価経路など、レビュー行を根拠に進む全遷移で生返答が同一の Git 先行コミットに入る。
  2. **独立評価の既存行再利用時のコミット包含と Fail-Closed（R2）**：`IndependentEvaluator.evaluate_run` の既存 `independent_evaluations` 行再利用分岐で `existing.evaluator_log_path` を台帳相対パスとして解決し、実在すれば `extra_paths` へ追加して `EVALUATED` 遷移コミットに含める。ファイル欠落または台帳外パス参照の場合は `LedgerIntegrityError`（Fail-Closed）を送出して状態を進めない。
  3. **`verify_integrity_fail_closed` の実在検査と `sync_backups` の証跡スイープ＋追跡検査（R3 精緻化）**：
     * `LedgerSyncBackup._collect_existing_evidence_files` を共通ヘルパーとして定義し、全ラン・全候補の `cloud_reviews.raw_review_path` および `independent_evaluations.evaluator_log_path`（`db.get_independent_evaluation`）が台帳相対パスとして妥当かつ台帳作業ディレクトリに実在することを検証（違反時は対象 `run_id`・`candidate_id`・列名・パスを明示して `LedgerIntegrityError`）。
     * `verify_integrity_fail_closed` は既存の `ledger_git_sha` 存在・祖先検査に加えて `_collect_existing_evidence_files` による実在検査を実行する（実在するが未追跡のファイルは送出しない）。
     * `sync_backups` の冒頭（ミラー push・SQLite スナップショット作成より前）で `_sweep_and_verify_tracked_evidence_files` を実行し、実在する DB 参照ファイルのうち `git ls-files -z` に含まれない未追跡ファイルがあればそれらのパスのみを `commit_ledger("evidence: commit DB-referenced evidence files", paths=...)` で専用コミットする（未追跡が無ければ空コミットを作らず何もしない）。スイープ後に全件の追跡状態を再検査し、なお未追跡が残る場合または実在しないファイルがある場合は `LedgerIntegrityError`（Fail-Closed）で中断し、push／スナップショットへ進まない。
  4. **`backup` CLI（世代バンドル）経路の世代生成前スイープ＋追跡検査（SWARM-ADV-18 残存修正）**：
     * `orchestrator/main.py` の `backup` サブコマンド分岐において、既存の `sync.verify_integrity_fail_closed()` の直後、freeze manifest 構築および `backup_mgr.create_and_transfer_bundle(...)` より前に `sync._sweep_and_verify_tracked_evidence_files()` を呼び出す（`--status-only` の早期 return 経路では世代を作らないためスイープも実行しない）。
     * スイープで取り込めない場合（なお未追跡、または実在しない場合）は `LedgerIntegrityError` で Fail-Closed し、`cli_main` 既存の例外処理により CLI exit 20 で停止する。
     * `GenerationBackupManager.stage_generation_bundle` は生成時点で現在の台帳 HEAD と祖先一覧を読むため、世代バンドルの `git_head.json` はスイープ後の HEAD で記録される。
* **同種箇所の走査結果（`orchestrator/models.py`／`orchestrator/db.py`／`state/schema.sql` の全 `*_path` 列、台帳成果物、および外部出力経路）**：
  * `tasks.spec_path`・`tasks.gate1_profile_path`（および `tasks.hidden_eval_dir`）：台帳外の入力設定パスであり、台帳コミット対象外。
  * `candidates.gate1_non_reproduced_paths`：候補ワークスペース内相対パスの JSON 配列であり、台帳ファイル参照ではない。
  * `candidates.patch_path`（`patches/<candidate_id>.patch`）：`state_machine.py` の `GATE1_VERIFYING` スロットループ直後（L798-802）で `sync.commit_ledger("patches(...)", paths=patch_files_created)` によりコミットされる。**【一般化走査で検出した残存漏れ・本修正では未修正】** G3／G4 の複数スロット実行において、slot 1 の候補を DB 挿入・パッチ書出しした後に slot 2 で `oom_killed`／`timed_out` による早期 `return _finalize(...)`（L663-672）または `_check_timeout()` 例外（L626, L651, L673）が発生すると、ループ後の `commit_ledger(..., paths=patch_files_created)` を通過しないため、slot 1 の `patch_path` が未追跡のまま残る経路がある（`verify_integrity_fail_closed`／`sync_backups` の `candidates.patch_path` 検査も本修正スコープ外）。
  * `cloud_reviews.raw_review_path`（`reviews/<review_id>.md`）：本修正（R1・R3 および残存修正）により状態遷移コミット包含、実在検査、および `sync_backups`／`backup` CLI 双方での出力前スイープ＋追跡検査を実施。
  * `independent_evaluations.evaluator_log_path`（`audit/eval_<candidate_id>.log`）：新規評価時は `evaluator.py` L439 で `extra_paths` に追加、既存行再利用時は本修正（R2）で `extra_paths` 追加／欠落時 Fail-Closed、R3 および残存修正で実在検査および `sync_backups`／`backup` CLI 双方での出力前スイープ＋追跡検査を実施。
  * `backup` CLI 経路（`orchestrator/main.py` の `backup` サブコマンド）：SWARM-ADV-18 残存として検出された外部出力経路（世代バンドルの `swarm.db` とミラー push）であり、本修正（SWARM-ADV-18 残存修正）で解消対象とし、世代生成前に `sync._sweep_and_verify_tracked_evidence_files()` を通すことで `sync_backups` と整合させた。
  * その他 `*_path` 列以外の台帳成果物：`audit/<run_id>.jsonl` は `commit_state_transition` が必ず `paths_to_add` に含め、`claims/<run_id>.json` は `_finalize` および `evaluator.evaluate_run` が `extra_paths` に含める。`runs.agent_evidence_ref` はローカル反証時は `state_machine.py` L605 で `audit/<run_id>_refutation_iter<N>.md` を明示コミット、クラウド反証時は `raw_review_path` と同一ファイルを R1 でコミットする。
* **留意点**：クラッシュ窓で残った未追跡・実在の根拠ファイルは、`reconcile_on_startup` の `verify_integrity_fail_closed` を通過して再開・修復でき、次の状態遷移コミット（R1／R2）または `sync_backups`／`backup` CLI の証跡スイープによってミラー／スナップショット／世代バンドル出力前に確実に Git 追跡下に入る。一方、ディスク上から欠落した根拠ファイルは `verify_integrity_fail_closed`、`sync_backups`、`backup` CLI のいずれでも即座に `LedgerIntegrityError`（Fail-Closed）となる。

### SR-21: `candidates.patch_path` の状態遷移コミット包含とバックアップ前スイープ対象追加（SWARM-12）
* **該当箇所**：`orchestrator/state_machine.py`（`execute_run` 内 `_transition`・`_collect_run_patch_paths`）、`orchestrator/sync_backup.py`（`_collect_existing_candidate_patch_files`・`_sweep_and_verify_tracked_evidence_files`）、SR-20
* **理由**：
  1. `orchestrator/state_machine.py` の Gate 1 複数スロットループでは、各候補のパッチを `patches/<cand_id>.patch` へ書き出して `db.insert_candidate(...)` した後に `patch_files_created` へ積み、ループ完了後に一括で `commit_ledger(..., paths=patch_files_created)` する構造になっていた。そのため、G3／G4 の slot 2 以降で `g1_res.oom_killed`・`g1_res.timed_out` による早期 `return _finalize(...)` や `_check_timeout()` の `WallClockTimeoutError` が発生すると、ループ後のパッチコミットを通過せず、`_transition` も `_collect_run_review_paths()` のみ収集していたため、slot 1 のパッチが未追跡のまま残る問題があった（SR-20 の一般化走査で検出）。
  2. `db.insert_candidate(...)` の直後からパッチコミットまでの間に SIGKILL が発生するクラッシュ窓では、次回起動の `reconcile_on_startup`（`orchestrator/scheduler.py`）が `sync.commit_state_transition(...)` を `extra_paths` 無しで呼び出し、さらに `sync_backup._sweep_and_verify_tracked_evidence_files()` の対象が `raw_review_path` と `evaluator_log_path` のみであったため、未追跡の `patch_path` がミラー／バックアップ出力前にも取り込まれない問題があった。
  3. 一方で、SR-20（SWARM-ADV-18）で確立した責務分離（verify＝根拠ファイルの実在検査、喪失防止＝外部出力前のスイープ＋追跡検査）を維持し、SR-12／ADV-4 の再開意味論を壊さないため、`verify_integrity_fail_closed` の検査対象・意味論には `patch_path` を追加しない。
* **規則**：`candidates.patch_path` が指す台帳内パッチは、その候補を根拠に進む状態遷移のコミットに必ず含まれ（遷移側の収集）、かつ台帳が外へ出る前の証跡スイープの対象にも含める（スイープ側の収集）。`verify_integrity_fail_closed` の実在検査の対象には含めない（ADV-18 の責務分離を維持する）。
* **修正内容**：
  1. **状態遷移コミットへの `patch_path` 包含（R1）**：`RunStateMachine` に `_collect_run_review_paths(run_id)` と同型の `_collect_run_patch_paths(run_id)` を追加し、当該ランの全候補について台帳相対かつ台帳内に実在する `cand.patch_path` を重複なく収集する（空・絶対パス・実在しないパス・台帳外パスは黙って除外する）。`execute_run` 内 `_transition` の `merged_extra_paths` 収集元に `_collect_run_patch_paths(run_id)` を加えることで、`_finalize` 経由の全終了（OOM／タイムアウト早期 return、外側 `except` の `TIMEOUT`／`RESOURCE_ABORTED`／`BLOCKED_EXTERNAL`、通常完了）および中間状態遷移で既挿入候補のパッチが必ずコミットに含まれるようにした。ループ後の既存 `commit_ledger(..., paths=patch_files_created)` はそのまま維持する。
  2. **証跡スイープ対象への実在 `patch_path` 追加（R2）**：`LedgerSyncBackup` に `_collect_existing_candidate_patch_files()` を新設し、全ラン・全候補の `candidates.patch_path` のうち台帳相対かつ台帳内に実在するものだけを例外を出さずに収集する（欠落・不正パスで Fail-Closed させる `_collect_existing_evidence_files()` へは混ぜず、`verify_integrity_fail_closed()` の検査対象・意味論は変更しない）。`_sweep_and_verify_tracked_evidence_files()` は `_collect_existing_evidence_files()` と `_collect_existing_candidate_patch_files()` の双方を対象とし、未追跡のファイルがあれば既存の専用コミット `evidence: commit DB-referenced evidence files` で一括取り込みし、取り込み後もなお未追跡であれば `LedgerIntegrityError` で Fail-Closed する。これにより `reconcile_on_startup` 経由の `commit_state_transition` → `sync_backups`（`QUEUED`／`REFINING`／`GATE2_REVIEWING` 復旧）および `backup` CLI 経路の双方で未追跡パッチが確実に追跡下に入る。
* **同種箇所の走査結果（`orchestrator/state_machine.py` の Gate 1 ループ周辺・早期 return／例外経路の全件確認）**：
  * `refutation_hit` による早期 return（`execute_run` 内 L607-619）：当該イテレーションの `GATE1_VERIFYING` ループおよび候補挿入より前に位置するため当該イテレーションの新規候補は存在せず、過去イテレーションの候補があっても `_finalize` → `_transition`（R1）で被覆される（反証証跡ファイル自体は直前の `commit_ledger` でコミット済み）。
  * Gate 1 スロットループ内の早期 return・例外経路：`g1_res.oom_killed`／`g1_res.timed_out` の `return _finalize(...)`、`rem_sec <= 0` および `_check_timeout()` の `WallClockTimeoutError`（外側 `except` で `_finalize(TIMEOUT)` に到達）はいずれも `_transition` を通るため R1 で被覆される。
  * Gate 1 スロットループ後の終了・遷移経路：全スロット失敗時の `EXHAUSTED`（同一エラーハッシュ連続・最大リトライ到達）の `_finalize`、`REFINING` 遷移、非クラウド（G1／G3）の `CLAIMED_VERIFIED` の `_finalize`、クラウド（G2／G4）の `cloud_client is None` 時の `_finalize`、`GATE2_REVIEWING` 遷移、Gate 2 判定後の `_finalize`／`REFINING` 遷移、および再開経路（`resume_gate2_cand`）の全 `_finalize`／`_transition`、外側 `except`（`WallClockTimeoutError`・`LocalLLMResourceError`・`FatalExternalError`／`TransientExternalError`）はいずれも `_transition` を経由するため R1 で被覆される。
  * `db.insert_candidate(...)` 直後からコミット前までの SIGKILL クラッシュ窓：`reconcile_on_startup` が呼ぶ `sync.commit_state_transition` → `sync.sync_backups` および `backup` CLI の `_sweep_and_verify_tracked_evidence_files`（R2）で被覆される。新たな漏れは検出されなかった。
* **留意点**：本修正はスキーマ変更・verdict・メトリクス・集計数値・専用スイープコミットメッセージ・`verify_integrity_fail_closed` の意味論を一切変更しない。実在しない `patch_path` は `_collect_run_patch_paths` および `_collect_existing_candidate_patch_files` の双方で黙って除外され、`verify_integrity_fail_closed` や `reconcile_on_startup` を Fail-Closed させない。

### SR-22: 非クラウド群（G1／G3）の暫定 `SELECTED_FINAL` 候補の完了時・`QUEUED` 戻し時正規化（SWARM-ADV-10 派生）
* **該当箇所**：`orchestrator/state_machine.py`（`_finalize`）、`orchestrator/scheduler.py`（`reconcile_on_startup` の `QUEUED` 戻し経路）、SR-03、SR-19
* **理由**：
  1. `orchestrator/state_machine.py` の Gate 1 通過候補挿入時（`insert_candidate`）では、非クラウド群（G1／G3）の通過候補が選択確定前の暫定値として `SELECTED_FINAL` で記録される。
  2. 経路 (a) 早期終了：G3 等の Gate 1 スロットループで slot 1 の候補を挿入した後に slot 2 で OOM／時間切れによる早期 `return _finalize(...)` や `_check_timeout()` 例外が発生して選択に至らないままランが終わる場合、従来の `_finalize` の SR-19 正規化は `PENDING_GATE2` のみを対象としていたため、選ばれていない slot 1 候補が `SELECTED_FINAL` のまま残っていた。その結果、クラウド群（G4）では `ABORTED_OPERATIONAL` に正規化され独立評価の対象外となる同一事象でも、非クラウド群（G3）では `EVALUABLE_DISPOSITIONS` に含まれる `SELECTED_FINAL` のまま独立評価され、`operational_failure_*` の別枠集計が群間で食い違っていた。
  3. 経路 (b) クラッシュ後の `QUEUED` 戻し：候補挿入から `_finalize` までの間にクラッシュし、`reconcile_on_startup` が外部操作未開始のランを `QUEUED` へ戻す場合、従来の `QUEUED` 戻し経路が `SUPERSEDED` へ遷移させていたのは `PENDING_GATE2` のみであり、前試行の `SELECTED_FINAL` が残存していた。その結果、再実行で新たに選ばれた候補とあわせて完了時点で `SELECTED_FINAL` が 2 件残り、前試行候補が評価・盲検採点の対象にも混入していた。
* **規則**：Gate 1 通過候補の挿入時 disposition は群により暫定値が異なる（クラウド群 `PENDING_GATE2`／非クラウド群 `SELECTED_FINAL`）が、完了時点（`_finalize`）では選ばれていない候補は群によらず `ABORTED_OPERATIONAL` へ、クラッシュ後の `QUEUED` 戻しでは群によらず `SUPERSEDED` へ正規化される。`SELECTED_FINAL` はラン当たり `runs.selected_candidate_id` の 1 件だけである。
* **修正内容**：
  1. **完了境界（`_finalize`）での未選択 `SELECTED_FINAL` 正規化（R1）**：`orchestrator/state_machine.py` の `_finalize` における既存の SR-19 正規化（残存 `PENDING_GATE2` → `ABORTED_OPERATIONAL`）を拡張し、同じ完了境界で `disposition == SELECTED_FINAL` かつ `candidate_id != selected_candidate_id`（`selected_candidate` が `None` の場合は全件）の候補も `ABORTED_OPERATIONAL` へ遷移させ、`aborted_candidate_ids` に記録する。`rejection_reason` は既存値があれば保持し無ければ既存の `aborted_reason` を設定し、`gate2_decision` は変更しない（非クラウド群は `NOT_APPLICABLE` を維持）。遷移は `_finalize` の全終了経路（早期 return、外側 `except` の `TIMEOUT`／`RESOURCE_ABORTED`／`BLOCKED_EXTERNAL`、通常完了、`EXHAUSTED` 等）に適用し、`_finalize` を通らない再開可能な中間状態では変更しない。
  2. **`QUEUED` 戻し経路での前試行 `SELECTED_FINAL` の `SUPERSEDED` 化（R2）**：`orchestrator/scheduler.py` の `reconcile_on_startup` における外部操作未開始ランの `QUEUED` 戻し分岐で、既存の `PENDING_GATE2` → `SUPERSEDED` と同じタイミング・理由文（`Superseded during crash reconcile from {prev_state}`）で当該ランの `SELECTED_FINAL` 候補も `SUPERSEDED` へ遷移させる。`GATE2_REVIEWING` 再接続経路および `REFINING` 再開経路は変更しない。
* **同種箇所の走査結果（一般化走査：disposition の暫定値が異常終了・中断・再開境界で残る同種箇所）**：
  * 本番コードの `insert_candidate` は `orchestrator/state_machine.py` の 2 か所のみ。通過候補の暫定値は群依存（`PENDING_GATE2`／`SELECTED_FINAL`）、失敗候補は `REJECTED_BY_GATE1` で最初から最終値であり非該当。
  * 暫定値は上記 2 値のみであり、`PENDING_GATE2` は既存で被覆済み（`_finalize` → `ABORTED_OPERATIONAL`、`QUEUED` 戻し → `SUPERSEDED`、再接続時の旧候補 → `SUPERSEDED`）。残存漏れは `SELECTED_FINAL` の経路 (a)・(b) のみであり、R1・R2 で被覆した。
  * `SELECTED_FINAL` への他の遷移はすべて選択確定時点のもの（Gate 2 `APPROVED` の通常経路・再開経路、非クラウド群の選択確定経路）であり、いずれも直後に `selected_candidate` 付きで `_finalize` へ進むため R1 の正規化対象外となることを確認した。なおこの「直後に _finalize」は正常系の記述であり、Gate 2 `APPROVED` で `SELECTED_FINAL` 化した直後・`_finalize` 到達前の狭いクラッシュ窓では、当該候補は即時には正規化されない。再開時は外部操作の有無等により再接続／`REFINING`／`QUEUED` 戻し（R2）のいずれかに入り、再開から完了境界までの通し実走（TIMEOUT／BLOCKED_EXTERNAL／別候補選択による成功完了）で未選択 `SELECTED_FINAL` が残らないことを合成DB状態で確認した（2026-12-27〜28、2026-12-21 敵対レビュー指摘、軽微・スコープ外）。
  * Gate 2 待ち中の候補は `gate2_decision` のみが更新され disposition は `PENDING_GATE2` のまま（`cloud_review_client.py` の `STALE_HASH` 等）であり、新たな暫定 disposition は生じない。
  * 評価側（`orchestrator/evaluator.py` の `EVALUABLE_DISPOSITIONS` と盲検シート出力）および集計側（`scripts/report_generator.py`）は正規化後の disposition を読む下流であり、本修正では変更しない（R1／R2 による入力側の正規化のみで G3／G4 が一致する）。
* **留意点**：スキーマ変更・新規 disposition 値・新規評価規則・verdict 決定規則の変更・挿入時 disposition の付け方の変更は一切行っていない。

### SR-23: ラン単位の失われた解率（`lost_solution_run_rate`）からの運用失敗ラン除外と補助指標併記（SWARM-ADV-10 本体・案(a)）
* **該当箇所**：`scripts/report_generator.py`（`compute_split_report`・`METRIC_DEFINITIONS`・`render_markdown_report`）、`tests/test_adv10_gate2_finalize_and_fn_accounting.py`、SR-19、SR-22
* **理由**：
  1. 従来の `compute_split_report` は、ラン単位の主指標である失われた解率（`lost_solution_run_rate`／別名 `fnr_run`）について、運用失敗ラン（`EXHAUSTED`・`TIMEOUT`・`RESOURCE_ABORTED`・`BLOCKED_EXTERNAL`）でも品質棄却候補（`REJECTED_BY_GATE2`・`DISCARDED_BY_SELECTOR`）の独立 PASS を分子（`lost_solution_run_count`）に加算し、分母も全完了ラン（`total_runs`）としていた。
  2. その結果、同一の運用失敗（クラウド審査時間切れによる `BLOCKED_EXTERNAL` 等）であっても、単一候補群（G2：`ABORTED_OPERATIONAL` のみ）ではラン単位主指標が `0/1 = 0.0`、複数候補群（G4：`ABORTED_OPERATIONAL`＋セレクタ落ち `DISCARDED_BY_SELECTOR`）では `1/1 = 1.0` と食い違い、運用失敗の影響が群間の品質指標に非対称に混入していた。
  3. 運用失敗ランをラン単位主指標の分子・分母の双方から除外する案(a)を採用しつつ、候補単位 FN（CG-06）は不変に保ち、条件付き主指標の解釈上の歪みを防ぐため補助指標（旧規則による全完了ランベースの感度指標を含む）を別枠で併記する。
* **規則**：
  1. **主指標（条件付き）**：ラン単位の失われた解率（`lost_solution_run_rate`／別名 `fnr_run`）は、全群で運用失敗ラン（`AgentVerdict.is_operational_failure` すなわち `OPERATIONAL_FAILURE_VERDICTS`：`EXHAUSTED`・`TIMEOUT`・`RESOURCE_ABORTED`・`BLOCKED_EXTERNAL`）を分子・分母の双方から除外する。分子 `lost_solution_run_count`（別名 `fn_run_count`）は運用失敗でない完了ランのうち「独立 PASS の品質棄却候補（`FN_ELIGIBLE_DISPOSITIONS`）があり、最終選択候補が独立 PASS でない」ランのみを数え、分母は `lost_solution_run_denominator = 完了ラン数 − 運用失敗ラン数` とする。分母 0 のときは `None`（Markdown では `N/A`）とし、`0.0` と混同しない。
  2. **候補単位 FN の不変性（CG-06）**：`fn_candidate_count`／`excessive_rejection_rate_candidate` 等の候補単位集計は従来どおりラン verdict によらず品質棄却 disposition（`REJECTED_BY_GATE2`・`DISCARDED_BY_SELECTOR`）を対象とし、`ABORTED_OPERATIONAL` は除外する（SR-19・CG-06 不変）。
  3. **補助指標の併記と旧ベース感度**：arm ごとに `auxiliary_metrics` を追加し、運用失敗ラン数・理由別内訳・Gate 1 通過候補数・評価済み／未評価候補数・既知 PASS 候補数・予定／完了ベースの独立 PASS 率および運用失敗率、ならびに旧規則（全完了ランを分母とし運用失敗ランも分子に含める）による感度指標（`lost_solution_run_count_all_completed`・`lost_solution_run_rate_all_completed`）を主指標と区別して併記する。
  4. **解釈上の制約**：`lost_solution_run_rate` は運用失敗ランを除いた残りでの条件付き指標であり、条件付き主指標だけで群間の優劣を主張せず、必ず補助指標と併せて解釈する旨を `METRIC_DEFINITIONS` および Markdown レポートに明記する。
* **修正内容**：
  1. **`compute_split_report` の主指標・補助指標計算**：`scripts/report_generator.py` で `lost_solution_run_count`（`fn_run_count`）を `not is_op_failure_run` のランのみに限定し、`lost_solution_run_denominator = total_runs - op_failure_run_count` を新設、`lost_solution_run_rate`（`fnr_run`）は `lost_solution_run_denominator > 0` のときのみ算出し 0 のときは `None` とした。あわせて arm ごとに 12 項目を含む `auxiliary_metrics` dict（`operational_failure_run_count`, `operational_failure_breakdown`, `gate1_passed_candidate_count`, `evaluated_candidate_count`, `unevaluated_candidate_count`, `known_pass_candidate_count`, `independent_pass_rate_planned`, `independent_pass_rate_completed`, `operational_failure_rate_planned`, `operational_failure_rate_completed`, `lost_solution_run_count_all_completed`, `lost_solution_run_rate_all_completed`）を追加した。候補単位 FN および既存の `operational_failure_*` フィールドは変更していない。
  2. **`METRIC_DEFINITIONS` と Markdown レポート**：`METRIC_DEFINITIONS["lost_solution_run_rate"]` を案(a)の定義および条件付き主指標だけで群間の優劣を主張しない旨に更新し、`auxiliary_metrics`・`lost_solution_run_rate_all_completed` の定義を追加した。`render_markdown_report` では主指標テーブルの分母表示を `lost_solution_run_denominator` に変更し、補助指標節（`## Auxiliary Metrics`）を新設して旧ベース感度指標を主指標と区別して併記した。
* **同種箇所の走査結果（一般化走査：ラン単位の集計で運用失敗ランを分母・分子に含める同種箇所）**：
  * リポジトリ全体を `lost_solution`／`total_runs`／完了ラン分母で走査した結果、ラン単位の失われた解率を計算する箇所は `scripts/report_generator.py` の `compute_split_report` のみであり、他の集計・レポート経路に同種の計算は無い。
  * `orchestrator/main.py` の `completed_runs` はラン ID の一覧であり率の計算ではなく非該当。
  * `orchestrator/config.py` の `lost_solution_rule` は分子の条件を表す文字列で、分母・運用失敗の扱いを含まないため変更しない（分子の条件自体は案(a) でも不変）。
  * 同一関数内の他の率（`independent_pass_rate_completed`、`weighted_value_coverage` 等）は「全完了ランに対する率」として定義された別指標であり、案(a) の対象は主たる品質指標である失われた解率のみ。これらは補助指標側で併記する形に整理し、定義は変えない。
* **留意点**：スキーマ変更・新規 disposition 値・新規 verdict 値の追加は行っていない。`orchestrator/evaluator.py` および `tests/test_cg06_reporting_and_freeze.py` は一切変更していない。
