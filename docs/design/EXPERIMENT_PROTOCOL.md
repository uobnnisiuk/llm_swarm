# 実験プロトコル仕様書（EXPERIMENT_PROTOCOL.md）

## 1. 実験の目的と統計的位置づけ

本実験は、`Footprint-sim` を対象とした隔離環境において、**並列ローカル探索（複数Qwen4）** と **異種モデル独立審査（クラウドAI）** の個別効果および相乗効果を分離計測することを目的とする。

* **位置づけ（重要）**：本評価の **6課題 × 4群 ＝ 24ラン** は、実装の妥当性・失敗モード・効果の方向性を確認するための**初期実証（Pilot Study）**である。24ランの結果をもって、一般的なソフトウェア開発におけるスウォームの統計的優位性が証明されたとはみなさない。

---

## 2. 2×2 要因計画（4群比較）

全4群に対し、同一の初期スナップショット、同一の制限時間（Wall-clock budget）、同一のGate 1機械検証、および同一の独立評価器を適用する。

| 群（Arm） | ローカル生成（Qwen4） | Gate 1（実CI機械検証） | Gate 2（異種クラウド審査） | 分離計測する効果 |
| :--- | :--- | :---: | :---: | :--- |
| **`G1_SINGLE_NO_CLOUD`** | 単独（1スロット逐次） | あり | **なし** | ベースライン（単独ローカルの限界・FP率） |
| **`G2_SINGLE_WITH_CLOUD`** | 単独（1スロット逐次） | あり | **あり** | 異種クラウド審査単独の効果（G2 vs G1） |
| **`G3_MULTI_NO_CLOUD`** | 複数（並列探索・選抜） | あり | **なし** | 並列探索単独の効果（G3 vs G1）および同族選抜の限界 |
| **`G4_MULTI_WITH_CLOUD`** | 複数（並列探索・選抜） | あり | **あり** | 並列探索＋異種クラウド審査の統合効果（G4 vs G1/G2/G3） |

---

## 3. 二段階タスク構成（較正2件 ＋ 本評価6件）

### Stage A：較正用タスク（2件・過去不具合ベース）
* **目的**：パイプライン疎通、EVO/K8上の実CI所要時間とピークRSSの実測、クラウドAI自動参加経路（追加API課金非前提）の検証、およびタイムアウト・並列度・プロンプトの調整。
* **統計上の扱い**：較正2件の結果は調整に使用するため、**本評価（Stage B）の成績集計からは完全に除外して別途報告する**。

> **【実験管理者専用・エージェント非開示情報（LEAKAGE厳禁）】**
> 以下の元PR番号・修正後SHA・回帰テストファイル名は、**実験管理者およびスナップショット構築時のみ参照**する。生成エージェント、クラウド審査エージェント、隔離PR本文、およびエージェント向け仕様書には絶対に転記してはならない。
>
> * **`CAL-01`**（元PR：`uobnnisiuk/footprint-sim#187`）
>   * 修正前ベースSHA：`18ed7c560747c429d24765d40ea9bfd5f8b8f114`
>   * 修正後参照SHA：`a8ad6007c6f89b2817611c5afd6ebf2b3481b780`
>   * 事象：own-evidence戦略への他者証拠の混入
>   * Hidden Test抽出対象：`Ar101Tests.cs` の差分
> * **`CAL-02`**（元PR：`uobnnisiuk/footprint-sim#153`）
>   * 修正前ベースSHA：`22e36d1e7e3e6678dba4e7d66d3a210e1cd796dc`
>   * 修正後参照SHA：`f19c9c8756c41019c524e38dcc73baea43f644f3`
>   * 事象：異なる時刻の観測情報を時間区間内で誤って統合する問題
>   * Hidden Test抽出対象：`CandidateWarpTests.cs`、`M1ETests.cs` の差分
>
> *注記：`CAL-01`・`CAL-02` は公開リポジトリの過去PRであるため、クラウドAIの事前学習データに含まれるリスクをゼロにはできない `[推定]`。そのため較正用途に限定する。*

### Stage B：本評価用タスク（6件・新規非公開作成）
* **作成者の分離（厳守）**：本評価用6件（`EVAL-01`〜`EVAL-06`）の課題仕様・ベーススナップショット・Hidden Test・既知の正解パッチの作成は、**実装担当（Gemini on Agy）から完全に分離**し、オーナー／設計・検証チームが作成する。本引継ぎパッケージには含めない。
* **難易度構成案**：`S`（重み1）× 2件、`M`（重み3）× 2件、`L`（重み8）× 2件の計6件（全4群で24ラン）。

### Hidden Test の事前妥当性確認（Pre-flight Validation：必須）
較正2件・本評価6件のすべてのタスクについて、実験実行前に `hidden_preflight.py` を用いて以下2点を機械確認し、証跡ログを残すこと。
1. **修正前スナップショット ＋ Hidden Test → 確実に `FAIL` すること**（テストが最初から通ってしまう無効テストの排除）。
2. **修正前スナップショット ＋ 既知の正解パッチ ＋ Hidden Test → 確実に `PASS` すること**（テスト自体のバグや環境不備の排除）。

---

## 4. 必須計測メトリクスと評価指標

単なる「検証済み成果数」や「経過時間」だけでなく、資源消費・実質的価値・誤判定率を網羅的に記録・算出する。

### 4.1 ラン単位で必ず記録する運用・資源メトリクス
| メトリクス | SQLiteカラム | 記録内容 |
| :--- | :--- | :--- |
| **経過時間** | `runs.wall_time_sec` | ラン開始からエージェントフェーズ完了までの実経過秒数 |
| **消費トークン数** | `local_prompt_tokens`, `local_completion_tokens`, `cloud_prompt_tokens`, `cloud_completion_tokens` | ローカルおよびクラウドAIの入力・出力トークン累積値（取得不能な経路の場合は実測不能フラグを監査ログへ明記） |
| **GPU占有時間** | `runs.gpu_occupancy_sec` | ローカルStrata推論リクエストの処理時間合計（並列時はスロット占有秒数の合計） |
| **クラウド応答待ち時間** | `runs.cloud_wait_sec` | Gate 2レビュー依頼投稿から有効コメント受信までの待機秒数合計 |
| **再試行回数** | `runs.retry_count` | Gate 1/Gate 2差し戻しによる修正イテレーション・再試行の総回数 |

### 4.2 成果品質・誤判定率の評価指標
1. **完遂率（Independent Pass Rate）**：独立評価器で `independent_verdict = 'PASS'` となったランの割合。
2. **実質的価値スコア（Weighted Value）**：
   * 各タスクの難易度重み（S=1, M=3, L=8）× 盲検ルーブリック採点（`spec_coverage_score` + `minimality_score` + `root_cause_score`：計0〜9点）を算出。採点は生成元（G1〜G4）を伏せた盲検状態で行う。
3. **False Positive率（すり抜け率：FPR）**：
   * `agent_verdict = 'CLAIMED_VERIFIED'` のうち、独立評価器が `FAIL` と判定した割合。
4. **過剰棄却率（False Negative率：FNR）**：
   * Gate 1通過後に `REJECTED_BY_GATE2` または `DISCARDED_BY_SELECTOR` とされた棄却候補を独立評価器で採点し、本来 `PASS` であった割合（候補ベースおよびランベースで集計）。
5. **6分類Verdict内訳**：`CLAIMED_VERIFIED` / `CLAIMED_REFUTED` / `EXHAUSTED` / `TIMEOUT` / `RESOURCE_ABORTED` / `BLOCKED_EXTERNAL` の件数分布。

---

## 5. 実験条件の凍結（Freeze）手順

Stage A（較正2件）の完了後、Stage B（本評価24ラン）を開始する前に以下の手順で条件を凍結する。

1. 較正実測値（EVO/K8上のCI所要時間・ピークRSS・クラウド応答レイテンシ）に基づき、`config/experiment_freeze.yaml` の全項目を確定する。
2. プロンプトテンプレート、`protected_paths.txt`、および `experiment_freeze.yaml` の連結ハッシュ（`experiment_freeze_sha256`）を算出し、`ledger_repo` へコミット＆タグ付け（例：`freeze-p1-eval-v1`）する。
3. Stage B の全24ランは、必ずこの同一 `experiment_freeze_sha256` を `runs` テーブルに記録して実行する。本評価開始後に条件変更が必要になった場合は、凍結版を無効化し新バージョンとして最初からやり直す。

### `config/experiment_freeze.yaml` テンプレート（較正後に数値を確定）

```yaml
freeze_version: "p1-eval-v1"
execution_mode: "MODE_A_EVO" # 較正で競合観測時は "MODE_B_K8_BUILD_SPLIT" へ確定
arms_enabled:
  - "G1_SINGLE_NO_CLOUD"
  - "G2_SINGLE_WITH_CLOUD"
  - "G3_MULTI_NO_CLOUD"
  - "G4_MULTI_WITH_CLOUD"
budgets:
  max_wall_time_per_run_sec: 1800       # [推定] 較正実測後に確定
  max_retries_per_run: 4                # Gate 1/2 差し戻し上限
  max_same_error_hash_repeats: 2        # 同一エラー連続時の早期打ち切り
  parallel_slots_g3_g4: 2               # G3/G4の並列Qwen4スロット数（61.4GiB枠内で確定）
  cloud_review_timeout_sec: 900         # [推定] クラウドAI非同期応答待ち上限
  container_memory_limit_gib: 6.0       # .NETビルド・テストコンテナ上限
  strata_host_ram_limit_gib: 30.0       # EVO-X3 OS側RAM内のStrata上限
cloud_review:
  require_exact_patch_sha256: true      # 古い版への承認流用を禁止
  max_format_repair_requests: 2         # YAMLスキーマ違反時の再出力要求上限
backup_policy:
  mode: "SYNC_ON_STATE_COMMIT"          # 状態遷移ごとにGit先行→SQLite同期
```
