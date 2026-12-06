# 初号機 詳細設計書（DESIGN.md）

## 1. ディレクトリ構造（3ノード分離）

```text
[NucBox K8 Plus: Control & Evaluation Plane]
/opt/swarm-p1/
├── config/
│   ├── experiment_freeze.yaml        # 凍結設定（予算・モード・保護パス・タイムアウト）
│   ├── protected_paths.txt           # 改変・追加禁止パス正規表現リスト
│   └── gate1_profiles/
│       ├── CAL-01.yaml               # 実CI正本から抽出したGate 1コマンド定義
│       └── CAL-02.yaml
├── orchestrator/
│   ├── main.py                       # エントリポイント & 起動時Reconcile
│   ├── state_machine.py              # 状態遷移・6分類Verdict管理
│   ├── scheduler.py                  # 4群（G1〜G4）実行制御・スロット管理
│   ├── execution_backend.py          # Mode A(EVO) / Mode B(K8) 切替抽象化
│   ├── gate1_runner.py               # 改変禁止検査（未追跡含む）＋ 実CI実行
│   ├── cloud_review_client.py        # GitHub PR起点の非同期レビュー・パッチハッシュ検証
│   ├── idempotency.py                # Check-Before-Act 外部操作ラッパー
│   ├── evaluator.py                  # 独立評価器（採用候補・棄却候補双方を採点）
│   └── sync_backup.py                # Git先行 → SQLite同期バックアップ
├── state/
│   └── swarm.db                      # SQLite (WAL / synchronous=FULL)
├── ledger_repo/                      # Git管理（監査ログ・パッチ・Claim記録）
│   ├── claims/                       # <run_id>.json
│   ├── patches/                      # <candidate_id>.patch
│   └── audit/                        # <run_id>.jsonl / acceptance/
└── hidden_assets/                    # 【パーミッション 0700・実験管理者専用】
    ├── calibration/                  # CAL-01, CAL-02 の Hidden Test パッチ
    └── evaluation/                   # 本評価6件（実装担当Agyには非開示・本パッケージ外）

[EVO-X3: Compute Plane]  ※OS側利用可能RAM: 61.4 GiB（GPU予約領域と厳別）
/srv/swarm-worker/
├── nuget_cache/                      # 事前取得済みNuGetキャッシュ（:roマウント）
├── snapshots/
│   ├── CAL-01.tar                    # 履歴剥離済みスナップショット（.git除外）
│   └── CAL-02.tar
├── workdirs/
│   └── <run_id>/                     # 生成エージェント専用（Hidden Test一切なし）
└── systemd/
    └── swarm-exp-llm.slice           # MemoryMax=30G, OOMScoreAdjust=500

[Mac mini M4: Gateway & Backup Plane]
/Users/swarm/
├── cloud_bridge/                     # 隔離Private GitHubリポジトリ監視アダプタ
└── backups/
    ├── ledger_repo.git/              # Gitミラー先
    └── sqlite_snapshots/             # <timestamp>_<git_sha>.db
```

---

## 2. EVO-X3（OS側実測 61.4 GiB）メモリ予算と実行分離設計

`[事実]` EVO-X3は物理128 GB RAMを搭載するが、統合GPU（8060S）予約領域を除いた **OS側利用可能RAMは実測約 61.4 GiB** である。本設計では61.4 GiBを絶対上限とし、GPU予約領域とは厳格に区別して管理する。既存の本番優先メモリガードは一切変更・上書きしない。

| 枠（用途・制限手段） | OS側RAM上限 | 備考・制約 |
| :--- | :---: | :--- |
| **OS・システム常駐・既存本番優先予約枠** | **21.4 GiB** | 既存の本番優先メモリガードを最優先維持 `[推定]` |
| **実験用 Strata 1エンジン枠**（`swarm-exp-llm.slice`） | **30.0 GiB** | `MemoryMax=30G`, `OOMScoreAdjust=500`（本番より先に停止） `[推定]` |
| **実験用ビルド・テストコンテナ枠**（Mode A時・排他1基） | **6.0 GiB** | `--memory=6g --memory-swap=6g`, `MSBUILDDISABLENODEREUSE=1`, `-m:2` `[推定]` |
| **安全マージン（未割当バッファ）** | **4.0 GiB** | ページキャッシュ枯渇・スラッシング防止 `[推定]` |
| **合計** | **61.4 GiB** | **OS側実測上限 61.4 GiB を超過しない** |

* **競合時の実行分離（ExecutionBackend抽象化）**：
  * **Mode A（`MODE_A_EVO`）**：推論・Gate 1ビルドともEVO-X3で実行。
  * **Mode B（`MODE_B_K8_BUILD_SPLIT`）**：推論はEVO-X3に専念させ、.NET 8.0のビルド・Gate 1・独立評価は **NucBox K8 Plus（x86_64 / 32 GB RAM）** 上の隔離コンテナで実行する。較正前の実測でEVO側の本番ガード作動またはメモリ圧迫が観測された場合、コード変更なしで設定切替によりMode Bへ移行する。

---

## 3. SQLiteスキーマ（完全版）

以下の設計要件をすべてスキーマレベルで強制する。
* エージェント自身の合否判定（`runs.agent_verdict`）と独立評価器の結果（`independent_evaluations.independent_verdict`）の完全分離。
* 棄却候補も含めた全候補パッチ（`candidates`）の保存による過剰棄却率（FN）の測定。
* 経過時間に加え、**消費トークン数・GPU占有時間・クラウド応答待ち時間・再試行回数**の記録。
* クラウドAIレビューの**対象パッチハッシュ（`reviewed_patch_sha256`）への厳格な紐づけ**（古い版への承認流用防止）。
* 冪等キー（`external_ops.idem_key`）と試行回数（`op_attempts.attempt_no`）の分離。

```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA foreign_keys = ON;

-- 1. 実験タスク定義
CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY,               -- 'CAL-01', 'CAL-02', 'EVAL-01'..'EVAL-06'
    split TEXT NOT NULL CHECK (split IN ('calibration', 'evaluation')),
    snapshot_sha TEXT NOT NULL,             -- 履歴剥離後の孤立初期コミットSHA
    difficulty TEXT NOT NULL CHECK (difficulty IN ('S', 'M', 'L')),
    difficulty_weight INTEGER NOT NULL CHECK (difficulty_weight > 0),
    spec_path TEXT NOT NULL,                -- エージェント開示仕様書パス（匿名化済み）
    gate1_profile_path TEXT NOT NULL,       -- 実CI正本から抽出したコマンド定義YAML
    hidden_eval_dir TEXT NOT NULL           -- K8 Plus 0700隔離ディレクトリ参照
);

-- 2. 実験ラン（2x2の4群比較 × タスク）
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    experiment_freeze_sha256 TEXT NOT NULL, -- 本評価凍結設定のSHA-256
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    arm TEXT NOT NULL CHECK (arm IN (
        'G1_SINGLE_NO_CLOUD',               -- 単独Qwen4 / クラウド審査なし
        'G2_SINGLE_WITH_CLOUD',             -- 単独Qwen4 / クラウド審査あり
        'G3_MULTI_NO_CLOUD',                -- 複数Qwen4 / クラウド審査なし
        'G4_MULTI_WITH_CLOUD'               -- 複数Qwen4 / クラウド審査あり
    )),
    state TEXT NOT NULL CHECK (state IN (
        'QUEUED', 'GENERATING', 'GATE1_VERIFYING',
        'GATE2_REVIEWING', 'REFINING', 'COMPLETED_AGENT_PHASE', 'EVALUATED'
    )),
    -- エージェント／スウォーム自身の最終判定（独立評価とは完全分離）
    agent_verdict TEXT CHECK (agent_verdict IN (
        'CLAIMED_VERIFIED',                 -- 自システムが合格と判定
        'CLAIMED_REFUTED',                  -- 反証根拠付きで仮説棄却（Closed-Doors対象）
        'EXHAUSTED',                        -- 探索予算・試行回数上限（Operational）
        'TIMEOUT',                          -- 制限時間超過（Operational）
        'RESOURCE_ABORTED',                 -- メモリガード作動・OOM・ノード障害（Operational）
        'BLOCKED_EXTERNAL'                  -- クラウドAI・GitHub外部要因停止（Operational）
    )),
    agent_evidence_ref TEXT,                -- CLAIMED_REFUTED時は必須
    selected_candidate_id TEXT,             -- 最終採用候補ID（あれば）
    ledger_git_sha TEXT,                    -- Git ledger_repoとの整合性アンカー
    -- 必須計測メトリクス（時間・トークン・GPU占有・待ち時間・再試行回数）
    wall_time_sec REAL NOT NULL DEFAULT 0.0,
    gpu_occupancy_sec REAL NOT NULL DEFAULT 0.0,
    cloud_wait_sec REAL NOT NULL DEFAULT 0.0,
    local_prompt_tokens INTEGER NOT NULL DEFAULT 0,
    local_completion_tokens INTEGER NOT NULL DEFAULT 0,
    cloud_prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cloud_completion_tokens INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    CHECK (agent_verdict != 'CLAIMED_REFUTED' OR (agent_evidence_ref IS NOT NULL AND length(agent_evidence_ref) > 0))
);

-- 3. 生成された全候補パッチ（採用候補だけでなく棄却候補も保存しFN測定対象とする）
CREATE TABLE candidates (
    candidate_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    iteration_no INTEGER NOT NULL CHECK (iteration_no >= 1),
    worker_slot TEXT NOT NULL,              -- 例: 'qwen4-slot-1'
    patch_path TEXT NOT NULL,               -- ledger_repo/patches/<candidate_id>.patch
    patch_sha256 TEXT NOT NULL,             -- パッチ内容のSHA-256（レビュー紐づけの正本）
    gate1_passed INTEGER NOT NULL CHECK (gate1_passed IN (0, 1)),
    gate1_duration_sec REAL,
    gate1_peak_rss_mib REAL,
    gate2_decision TEXT NOT NULL CHECK (gate2_decision IN (
        'NOT_APPLICABLE', 'APPROVED', 'REQUEST_CHANGES', 'REFUTE_HYPOTHESIS', 'STALE_HASH', 'ERROR'
    )),
    disposition TEXT NOT NULL CHECK (disposition IN (
        'SELECTED_FINAL',                   -- 最終採用
        'REJECTED_BY_GATE1',                -- 機械検証で棄却
        'REJECTED_BY_GATE2',                -- クラウド審査で棄却（過剰棄却FNの主要測定対象）
        'DISCARDED_BY_SELECTOR',            -- G3/G4並列選抜で落選（過剰棄却FNの測定対象）
        'SUPERSEDED'                        -- 次イテレーションで上書き
    )),
    rejection_reason TEXT,
    created_at TEXT NOT NULL
);

-- 4. クラウドAIレビュー記録（パッチハッシュへの厳格な紐づけ）
CREATE TABLE cloud_reviews (
    review_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
    reviewed_patch_sha256 TEXT NOT NULL,    -- レビュー対象のパッチSHA-256（完全一致必須）
    reviewer_model_id TEXT NOT NULL,        -- 例: 'gemini-task-agent', 'claude-reviewer'
    decision TEXT NOT NULL CHECK (decision IN ('APPROVE', 'REQUEST_CHANGES', 'REFUTE_HYPOTHESIS')),
    confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
    remote_comment_id TEXT NOT NULL,        -- 隔離GitHub PRコメントID
    raw_review_path TEXT NOT NULL,          -- ledger_repo内の生レビュー保存パス
    wait_time_sec REAL NOT NULL DEFAULT 0.0,
    is_hash_valid INTEGER NOT NULL CHECK (is_hash_valid IN (0, 1)),
    created_at TEXT NOT NULL
);

-- 5. 独立評価器による採点結果（採用候補・棄却候補の双方を同一評価器で採点）
CREATE TABLE independent_evaluations (
    eval_id INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id TEXT NOT NULL UNIQUE REFERENCES candidates(candidate_id),
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    evaluated_patch_sha256 TEXT NOT NULL,
    hidden_tests_passed INTEGER NOT NULL CHECK (hidden_tests_passed IN (0, 1)),
    ci_full_harness_passed INTEGER NOT NULL CHECK (ci_full_harness_passed IN (0, 1)),
    -- 盲検ルーブリック採点（各0〜3点）
    spec_coverage_score INTEGER CHECK (spec_coverage_score BETWEEN 0 AND 3),
    minimality_score INTEGER CHECK (minimality_score BETWEEN 0 AND 3),
    root_cause_score INTEGER CHECK (root_cause_score BETWEEN 0 AND 3),
    independent_verdict TEXT NOT NULL CHECK (independent_verdict IN ('PASS', 'FAIL')),
    evaluator_log_path TEXT NOT NULL,
    evaluated_at TEXT NOT NULL
);

-- 6. 外部操作の論理台帳（冪等キーは同一論理操作の再試行で変化させない）
CREATE TABLE external_ops (
    idem_key TEXT PRIMARY KEY,              -- sha256(run_id : logical_op_type : target_ref)
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    logical_op_type TEXT NOT NULL,          -- 'CREATE_PR', 'POST_REVIEW_REQUEST', 'LINEAR_SYNC'
    target_ref TEXT NOT NULL,               -- 対象識別子（例: candidate_id + patch_sha256）
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'COMMITTED', 'FAILED_PERMANENT')),
    remote_id TEXT,                         -- GitHub PR番号 / コメントID / Linear Issue ID
    created_at TEXT NOT NULL,
    committed_at TEXT
);

-- 7. 外部操作の実行試行履歴（attempt_noはここに分離）
CREATE TABLE op_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idem_key TEXT NOT NULL REFERENCES external_ops(idem_key),
    attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('SUCCESS', 'DUPLICATE_DETECTED', 'TRANSIENT_ERROR', 'FATAL_ERROR')),
    error_detail TEXT,
    UNIQUE(idem_key, attempt_no)
);
```

---

## 4. 状態遷移と6分類Verdict

```text
[QUEUED]
   │
   v
[GENERATING] <──────────────────────────────────────────────┐
   │ (G1/G2: 1スロット生成 / G3/G4: 2スロット並列生成)       │
   │ ※消費トークン・GPU占有時間を累積記録                    │
   v                                                        │
[GATE1_VERIFYING] (改変禁止検査[未追跡含む] → 実CI正本実行)  │
   ├─(失敗 & retry_count < max_retries & 同一エラー非連続)──┤ (retry_count += 1)
   ├─(予算超過 / 同一エラー連続) ──> [COMPLETED_AGENT_PHASE: EXHAUSTED]
   ├─(反証根拠確定) ───────────────> [COMPLETED_AGENT_PHASE: CLAIMED_REFUTED]
   │
   ├─(通過 & G3/G4) ─> 並列候補から最良選抜（落選候補は DISCARDED_BY_SELECTOR で保存）
   │
   ├─(通過 & arm ∈ {G1, G3}) ──────> [COMPLETED_AGENT_PHASE: CLAIMED_VERIFIED]
   └─(通過 & arm ∈ {G2, G4})
       v
[GATE2_REVIEWING] (隔離GitHub PRへパッチ投稿・クラウドAI応答待ち ※cloud_wait_sec記録)
   │ ※応答受信時、reviewed_patch_sha256 == candidate.patch_sha256 を必須検証
   ├─(APPROVE & ハッシュ一致) ─────> [COMPLETED_AGENT_PHASE: CLAIMED_VERIFIED]
   ├─(ハッシュ不一致: STALE_HASH) ─> 無効破棄し再レビュー要求（古い版承認の流用禁止）
   ├─(REQUEST_CHANGES & 予算内) ──> 候補を REJECTED_BY_GATE2 記録 → [REFINING] ──┘
   ├─(REQUEST_CHANGES & 予算超過) ─> [COMPLETED_AGENT_PHASE: EXHAUSTED]
   └─(REFUTE_HYPOTHESIS & 根拠あり)> [COMPLETED_AGENT_PHASE: CLAIMED_REFUTED]

※全状態からのOperational異常遷移（Closed-Doors非登録）：
  - タイムアウト超過 ──────────────> [COMPLETED_AGENT_PHASE: TIMEOUT]
  - メモリガード作動 / OOMKill ────> [COMPLETED_AGENT_PHASE: RESOURCE_ABORTED]
  - 外部認証切れ / フォーマット不能> [COMPLETED_AGENT_PHASE: BLOCKED_EXTERNAL]

[COMPLETED_AGENT_PHASE] (生成コンテナ破棄後)
   │ (K8 Plus上の独立評価器が、採用候補およびGate 1通過済み棄却候補を順次採点)
   v
[EVALUATED] (independent_evaluations 記録完了)
```

---

## 5. Gate 1 検証仕様（未追跡ファイル検査＋実CI正本準拠）

* **検証対象と保存パッチの一致（必須）**：Gate 1 が検証する状態は、保存される候補パッチと**同一のバイト列**を固定 base に適用して再構築した状態でなければならない。制御プレーンは保存用に抽出したパッチバイト列そのものを Gate 1 に渡し、Gate 1 は使用したパッチの SHA-256 を結果に含めて返す。保存側の SHA-256 と一致しない場合は fail-closed（候補を Gate 1 失敗として扱う）。実行中の一時的な作業木変更は検証対象に影響しない。
* **再現されない変更の監査記録**：候補の作業木にあって保存パッチから再現されないパス（ignored ファイル等）は `Gate1Result.non_reproduced_paths` に記録され、候補レコードの保存時に `candidates.gate1_non_reproduced_paths`（JSON 配列）へ永続化する。これが監査記録の正本であり、判定は再構築状態だけで行う（再現されないパスの存在そのものは失敗理由にしない）。

### 5.1 改変・追加禁止パスの厳格検査
生成エージェントが既存テストを改変するだけでなく、**未追跡ファイル（Untracked）や新規追加ファイルとして偽装スクリプトや検証設定を上書き・配置すること**を確実に遮断する。

```bash
#!/usr/bin/env bash
set -euo pipefail

# 引数: $1=ワークスペースパス, $2=保護パス正規表現リスト
WORKDIR="$1"
PROTECTED_LIST="$2"

cd "$WORKDIR"

# 1. 変更済み・ステージ済み・未追跡（新規追加）の全ファイルパスを収集
ALL_TOUCHED=$(
  {
    git diff --name-only HEAD
    git diff --cached --name-only
    git ls-files --others --exclude-standard
  } | sort -u
)

# 2. 保護対象パス（.github/, AGENTS.md, 検証設定, 実行スクリプト, 既存テスト等）との照合
while IFS= read -r pattern; do
  [[ -z "$pattern" || "$pattern" =~ ^# ]] && continue
  if echo "$ALL_TOUCHED" | grep -Eq "$pattern"; then
    echo "[GATE1_FAIL:PROTECTED_PATH_TOUCHED] pattern=$pattern" >&2
    exit 10
  fi
done < "$PROTECTED_LIST"
```

* **`protected_paths.txt` の基本パターン例**（実装時に実リポジトリ構造と照合して確定する）：
  * `^\.github/`（CIワークフロー全般）
  * `^AGENTS\.md$`（エージェント行動規則）
  * `^global\.json$` / `^Directory\.Build\.(props|targets)$` / `\.sln$`（SDK・ビルド設定）
  * `^scripts/` または検証・自動化用Pythonスクリプト配置ディレクトリ（実パス照合後に確定）
  * 既存テストファイル群（新規ファイル追加も含めテストディレクトリへの無断変更を禁止）

### 5.2 実CI正本プロファイル（`gate1_profiles/<TASK_ID>.yaml`）
`[事実]` ChatGPTによる確認の結果、較正用2コミット（`CAL-01`: `18ed7c56...`、`CAL-02`: `22e36d1e...`）のCI設定と `.NET SDK` 設定は同一である。また、既存CIには `.NET` のビルド・テスト・フォーマット、S0・S1シナリオ、全戦略評価ハーネスに加え、**Python自動化スクリプトのテスト**も含まれる。

* 実装担当は、ベーススナップショットの `.github/workflows/*.yml` に記載された**実際の実行順序とコマンド**をそのまま抽出し、`gate1_profiles/CAL-01.yaml` および `CAL-02.yaml` に転記する（未確認の独自スクリプト名を仮定しない）。
* コンテナは `--network=none`、事前取得済みNuGetキャッシュ（`:ro`）、`MSBUILDDISABLENODEREUSE=1`、`--memory=6g --memory-swap=6g` で起動する。

---

## 6. クラウドAI非同期参加プロトコル・パッチハッシュ紐づけ・Claim JSON

追加の従量課金API契約を前提とせず、**隔離Private GitHubリポジトリのPRとコメント**を通信バスとして用いる。

### 6.1 外部操作の冪等性（Check-Before-Act）
* **冪等キー生成式**（再試行で変化させない）：
  `idem_key = sha256(f"{run_id}:{logical_op_type}:{target_ref}".encode()).hexdigest()[:24]`
  * 例：`target_ref = f"{candidate_id}:{patch_sha256[:12]}"`
* すべてのPR本文・コメント末尾に `<!-- swarm-idem: <idem_key> -->` を埋め込む。
* 実行前に `external_ops` を参照し、`PENDING` の場合はリモートを検索して当該タグの有無を確認する。既存なら二重投稿せず `op_attempts` に `DUPLICATE_DETECTED` を記録して `COMMITTED` へ遷移する。

### 6.2 クラウドAIレビュー依頼と構造化出力スキーマ（YAML）
制御プレーンはレビュー依頼コメント内に **`target_candidate_id`** と **`target_patch_sha256`** を明記する。クラウドAI（Gemini / Claude等）は以下のYAMLブロックを含むコメントを返却する。

```yaml
schema_version: "v1"
target_candidate_id: "cand-eval01-g4-iter1-s1"
target_patch_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
review_request_id: "0123456789abcdef01234567"
reviewer_model_id: "gemini-task-agent"
decision: "APPROVE"
confidence: "high"
findings:
  - severity: "minor"
    file: "src/FootprintSim/Example.cs"
    line: 42
    category: "scope_creep"
    description: "仕様外の軽微なコメント変更あり（動作影響なし）"
    counterexample_or_evidence: "対象ファイルの差分で当該コメント行のみが変更されていることを確認した"
unresolved_questions: []
```

* **古い版への承認流用防止（必須検証ルール）**：
  オーケストレータはレビューコメント受信時、必ず `review.target_patch_sha256 == current_candidate.patch_sha256` を検証する。不一致の場合は `cloud_reviews.is_hash_valid = 0`、`candidates.gate2_decision = 'STALE_HASH'` として承認を**無条件に無効化**し、最新パッチに対する再レビューを要求する。
* **依頼への結び付け（必須検証ルール）**：
  レビュー返答の `review_request_id`（必須項目、24桁 hex）は、当該候補・当該パッチに対して発行され確定（COMMITTED）した最新のレビュー依頼／形式修正依頼の冪等キーと一致しなければならない。オーケストレータは確定済み依頼IDを取得できない場合（依頼が存在しない・未確定・当該パッチ向けの依頼が無い等）は**承認を通さず**、不一致と同じ扱い（`is_hash_valid = 0`、`STALE_HASH`、再レビュー要求）とする（fail-closed）。

### 6.3 Claims Ledger 出力フォーマット（`ledger_repo/claims/<run_id>.json`）
将来のETRIEL型 `Claims Ledger` へ無変換でインポートできるよう、各ラン終了時に以下のJSONを出力してGitコミットする。

```json
{
  "schema_version": "claim-v1",
  "run_id": "run-eval01-g4-001",
  "task_id": "EVAL-01",
  "arm": "G4_MULTI_WITH_CLOUD",
  "experiment_freeze_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
  "agent_verdict": "CLAIMED_VERIFIED",
  "agent_evidence_ref": null,
  "selected_candidate_id": "cand-eval01-g4-iter1-s1",
  "selected_patch_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "independent_verdict": "PASS",
  "metrics": {
    "wall_time_sec": 412.5,
    "gpu_occupancy_sec": 185.2,
    "cloud_wait_sec": 120.0,
    "local_prompt_tokens": 18400,
    "local_completion_tokens": 3200,
    "cloud_prompt_tokens": 0,
    "cloud_completion_tokens": 0,
    "retry_count": 1
  },
  "unresolved_risks": []
}
```

---

## 7. 独立評価器（Hidden Test完全隔離・事前検証）

1. **生成環境からの完全隔離**：生成エージェントのコンテナおよびワークスペースには Hidden Test を一切配置・マウントしない。
2. **起動タイミング**：Run が `COMPLETED_AGENT_PHASE` に到達し、生成コンテナが破棄された後にのみ、K8 Plus上の特権分離プロセス（`evaluator.py`）が起動する。
3. **評価対象**：最終採用候補（`SELECTED_FINAL`）だけでなく、Gate 1を通過した後に棄却された候補（`REJECTED_BY_GATE2`, `DISCARDED_BY_SELECTOR`）もすべて同一の独立評価器で採点する。
4. **実行フロー**：
   * 履歴剥離ベーススナップショットを一時ディレクトリへ展開 → 対象候補パッチを `git apply` → `hidden_assets/`（`0700`）から Hidden Test パッチを適用 → ネットワーク遮断コンテナでビルド＋Hidden Test＋全CIハーネスを実行 → 結果を `independent_evaluations` に記録 → 一時ディレクトリを `rm -rf` で完全消去。
