# 未検証事項・課題管理台帳 更新案（OPEN_ISSUES.md）

本台帳は、原仕様の `OPEN_ISSUES.md`（OI-01〜OI-12）に対し、実装担当（Gemini on Agy）による実装・読み取り専用照合・単体/結合試験の完了時点におけるステータスと引き継ぎ事項を反映した更新案である。実機検証が必要な項目は**実測完了までクローズしていない**。

| ID | 未検証事項・課題 | 区分 | 担当 | Agy時点の進捗・確認結果 | 解消条件（実機残課題） | 対応時期 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **OI-01** | `CAL-01`・`CAL-02` の実CIワークフロー内の正確なコマンド列 | `[事実]`(静的抽出済) / `[未検証]`(実機完走) | Agy(済) / Muse | **静的抽出完了 `[事実]`**：読み取り専用で `18ed7c56...`・`22e36d1e...` の `.github/workflows/ci.yml` と `global.json`（SDK `8.0.100`）の完全一致を確認し、`config/gate1_profiles/CAL-01.yaml`・`CAL-02.yaml` と `config/protected_paths.txt`、および自動抽出スクリプト `scripts/extract_ci_profile.py` を整備済み。 | 実機（`--network=none` + `:ro` NuGetキャッシュ）で AT-06 が完走・PASSすること。 | **実機配備直後** |
| **OI-02** | 追加API課金なしでのクラウドAIのGitHub PR起点自動参加の安定性・レイテンシ・認証寿命 | `[未検証仮説]` | Muse / オーナー | `GitHubCLITransport`（`gh` CLI）・YAMLパーサ・フォーマット修正依頼・`STALE_HASH`無効化・冪等Check-Before-Actを実装しモック試験（AT-11/AT-12）PASS済み。 | 隔離Privateリポジトリで実機AT-12がPASSし、自動参加不可モデルがあれば半自動フォールバック手順が確定すること。 | **実機配備直後（Stage A前）** |
| **OI-03** | EVO-X3上での `Footprint-sim` 実CI（Gate 1）の所要時間およびピークRSS | `[未検証]` | Muse | `Gate1Runner` に所要時間・ピークRSS自動計測を実装済み（モック検証済）。 | EVO-X3 `--memory=6g` コンテナで3回空回し計測し、`experiment_freeze.yaml` のタイムアウトとMode A/B採否を確定すること。 | **実機配備直後（Stage A前）** |
| **OI-04** | EVO-X3（OS側実測 61.4 GiB）上でStrata 1エンジン（30 GiB枠）と.NETビルド（6 GiB枠）同時稼働時の既存本番メモリガードへの影響 | `[未検証]` | Muse | `ExecutionBackend`（Mode A / Mode B 設定切替）と `systemd/swarm-exp-llm.slice` テンプレートを実装済み（AT-08モックPASS）。 | Stage 1（K8）合格後にEVO同時負荷試験を実施し本番ガード非干渉を確認。競合が1回でもあれば Mode B を正式採用すること。 | **実機配備直後（Stage A前）** |
| **OI-05** | `CAL-01`・`CAL-02` のHidden Test差分形式（新規ファイル vs 既存変更）確認とPre-flight検証 | `[未検証]` | オーナー / Muse | `evaluator.py` と `scripts/hidden_preflight.py` の双方で `*.patch`（既存/新規差分）および `overlay/`（新規配置）の両形式に対応済み（AT-05-MOCK PASS）。 | 実タスクのHidden Testに対し AT-05（修正前FAIL／正解PASS）が `CAL-01`・`CAL-02` 双方でPASSすること。 | **Stage A開始前** |
| **OI-06** | Stage B（本評価用6課題 `EVAL-01`〜`EVAL-06`）の仕様書・ベーススナップショット・Hidden Test・正解パッチ作成 | 未着手（Agy非関与） | オーナー / ChatGPT / Claude | 権限境界に従い Agy は一切関与せず。評価器・レポート生成器は `split='evaluation'` を `calibration` から厳格分離して集計する実装を完了。 | 6件すべてでAT-05がPASSし、K8 Plusの `0700` ディレクトリへ隔離保管されること。 | **Stage A完了〜Stage B開始前** |
| **OI-07** | クラウドAI非同期参加経路における消費トークン数の取得可否 | `[未検証]` | Muse / Agy | `cloud_review_client.py` にてYAML内 `token_usage` がある場合は自動累積、無い場合は `token_usage_available=False`（0記録・取得不能明示）とする仕様を実装済み。 | 実機での各クラウドAI経路における取得可否を確認し、取得不能経路のN/A記録運用を確定すること。 | **Stage A（較正中）** |
| **OI-08** | 較正用2件に対するクラウドAIの事前学習汚染の程度 | `[未検証仮説]` | ChatGPT / Claude | `report_generator.py` で `calibration` と `evaluation` を完全分離し、較正結果が本評価集計へ混入しない構造を強制済み。 | Stage A実行ログを監査し、較正のみに限定・最終評価除外原則を遵守すること。 | **Stage A完了時** |
| **OI-09** | G3/G4における複数Qwen4の並列スロット数（2並列 vs 3並列）と61.4 GiB枠内でのバランス | `[未検証仮説]` | Muse | `experiment_freeze.yaml` の `parallel_slots_g3_g4` による設定駆動並列実行および落選候補の `DISCARDED_BY_SELECTOR` 保存を実装済み。 | Stage A実測に基づき `parallel_slots_g3_g4` を確定・凍結すること。 | **Stage A（較正中）** |
| **OI-10** | Mac mini M4（ARM64）をビルド分離先（Mode C）として使う場合の .NET 8.0 挙動差 | `[未検証]` | Muse | 初号機はx86_64の Mode A / Mode B のみ実装（過剰設計回避）。 | Mode A または Mode B で安定稼働すればPhase 2以降へ送付可能。 | **Phase 2以降（任意）** |
| **OI-11** | 2GPU同時稼働（8060S ＋ R9700、6〜10並列）時のホストRAM消費とPCIe帯域競合 | `[未検証]` | Muse | 初号機はStrata 1エンジン前提（30 GiB枠）で実装。 | Phase 2 ストレステストで実測確定すること。 | **Phase 2** |
| **OI-12** | 本評価24ラン完了後の統計的拡張・Phase 2移行判断基準 | `[未検証仮説]` | オーナー / ChatGPT | `report_generator.py` で Weighted Value・FPR・FNR（候補/ラン）・6分類Verdict・全資源メトリクスの比較表出力を実装済み。 | Stage B（24ラン）結果に基づきオーナーがGo/No-Goを承認すること。 | **Stage B完了後** |
