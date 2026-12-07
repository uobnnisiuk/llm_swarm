# 完了報告：V07 明示的延期（deferral）機構の実装

## 1. 実装概要
- `phase3_package/phase3/verify_evo.sh` に `--defer-v07` オプションと専用状態 `DEFERRED`（`DEFERRED_COUNT`・`DEFERRED_ITEMS`・`defer()` 関数）を追加した。
  - `--defer-v07` 指定時、V07 はメモリ圧力試験（単一 700MB / 4 並列 2.8GB・`neon-sandbox.slice` 操作）を一切実行せず、`[DEFERRED] V07_aggregate_slice_limit` として理由（2026-12-07 判断：本番保護機構との相互作用リスク、保守窓等での別途実施必須）とともに記録する。
  - 要約に `PASS=... FAIL=... SKIP=... DEFERRED=...` および `STATUS: PASSED_WITH_DEFERRED (延期項目あり — 全項目検証済みではありません)` と延期項目一覧を出力する。終了コードは `FAIL=0` なら `0`、`FAIL>0` なら `1`。
  - 既存の `MemAvailable < 8 GiB` 自動 `SKIP` はそのまま維持し、明示的 `DEFERRED` とは別カウンタ・別表示で区別される。
- `phase3_package/phase3/run_phase3_evo.sh` に `--defer-v07` オプションを追加し、full モードの検証段階（`02_verify_initial` および `10_verify_final`）のみに `--defer-v07` を伝播させた（`04/06/08` には伝播しない）。
  - 段階記録は `PASS_WITH_DEFERRED`、最終状態は `INSTALLED_WITH_DEFERRED_ITEMS (導入済み・V07延期あり — 全項目検証済みではありません。V07 EVO実証は保守窓等で別途実施必須)`（ドライラン時は `DRY_RUN_PASSED_WITH_V07_DEFERRED`）と明示し、全項目検証済みと誤読されない表示とした。
- `phase3_package/phase3/stage_and_run.sh` は現行実装のまま `-- <target args...>` を既定ターゲット（`run_phase3_evo.sh`）へ転送できることを確認し、ロジック変更なしに固定ハッシュ `EXPECTED_MANIFEST_SHA256` のみ更新した。
- ランチャーバイナリ・AppArmor プロファイル・`install_evo.sh`・`rollback_evo.sh`・`tests/test_isolation.sh`・`scripts/neon-sandbox-run.sh`・`systemd/neon-sandbox.slice`・`src/neon_sandbox_launcher.c` には一切触れていない。

---

## 2. 変更ファイルと新しい SHA-256 一覧

| ファイル | 新しい SHA-256 | 変更内容 |
|---|---|---|
| `phase3_package/phase3/verify_evo.sh` | `c8b5aa55e566e1151e06bb357c7d68101082b230a6bcd4bef52eecfbc4c08933` | `--defer-v07`、専用 `DEFERRED` カウンタ・要約・理由出力を追加 |
| `phase3_package/phase3/run_phase3_evo.sh` | `293f5ebd4bafe564aaaf705dba69d3a8accad6d0ad3941cbeaec3be09f7923e8` | `--defer-v07` を段階 02/10 へ伝播、`PASS_WITH_DEFERRED` / `INSTALLED_WITH_DEFERRED_ITEMS` 表示追加 |
| `phase3_package/phase3/MANIFEST.sha256` | `c2aec2d245265c92653c4234f1a69acde880130c2ee5eb3905d94cac97c85d37` | `run_phase3_evo.sh`・`verify_evo.sh` の新ハッシュへ更新（他 9 ファイルは不変） |
| `phase3_package/phase3/stage_and_run.sh` | `9306069b220f5ae6f859a624d26dfa3fbdae3d9f02b6c3756462aa9a0d418bae` | `EXPECTED_MANIFEST_SHA256` を新マニフェストハッシュへ更新 |
| `phase3_package/phase3/RUNBOOK_PHASE3.md` | `c9238706fdbfbc97c338c89ba2c8da5be0116e63118d2dd1215e5a64566b746c` | 新ハッシュ・延期つき所有者コマンド・延期理由・解消条件を記載 |

---

## 3. 更新後の所有者コマンド（V07 延期指定つき）

```bash
cd ~/isolation-study
sudo bash -c 'set -euo pipefail; S=$(mktemp -d /run/neon-p3.XXXXXX); trap "rm -rf \"$S\"" EXIT; trap "exit 129" HUP; install -o root -g root -m 0700 phase3/stage_and_run.sh "$S/stage_and_run.sh"; echo "9306069b220f5ae6f859a624d26dfa3fbdae3d9f02b6c3756462aa9a0d418bae  $S/stage_and_run.sh" | sha256sum -c -; bash "$S/stage_and_run.sh" --src "$PWD" --stage-dir "$S" -- --defer-v07'
```

---

## 4. 実施したテストと結果

| テスト項目 | 結果 | 観測内容 |
|---|---|---|
| 構文確認 (`bash -n`) | **PASS** | `install_evo.sh`, `rollback_evo.sh`, `verify_evo.sh`, `stage_and_run.sh`, `run_phase3_evo.sh`, `precheck_k8.sh`, `test_adv12_tamper.sh` 全件エラーなし (`rc=0`) |
| `sha256sum -c phase3/MANIFEST.sha256`（一時統合ツリー） | **PASS** | 全 11 ファイル `OK` (`rc=0`) |
| `tests/test_adv12_tamper.sh`（一時統合ツリー） | **PASS** | `PASS=10 FAIL=0` (`rc=0`)。`A01` で `MANIFEST -> stage_and_run.sh(c2aec2d24526...) -> RUNBOOK(9306069b220f...)` のハッシュ連鎖一致を確認 |
| `stage_and_run.sh --test-nonroot -- --dry-run --defer-v07` | **PASS** | `rc=0`。`--defer-v07` が `run_phase3_evo.sh` へ転送され、段階 02/10 のみ `--defer-v07` 付き、最終状態 `DRY_RUN_PASSED_WITH_V07_DEFERRED` |
| `run_phase3_evo.sh --dry-run`（延期指定なし） | **PASS** | `rc=0`。`V07 deferral : NONE`、段階 02/10 に `--defer-v07` なし、最終状態 `DRY_RUN_PASSED` |
| `verify_evo.sh` K8 ローカルモード（`--skip-llm-ports --allow-non-restricted --defer-v07`, `XDG_RUNTIME_DIR=""`） | **PASS** | `rc=0`、`PASS=7 FAIL=0 SKIP=5 DEFERRED=1`、`STATUS: PASSED_WITH_DEFERRED`。V07 は `[DEFERRED] V07_aggregate_slice_limit` を出力し圧力試験を一切実行せず即完了。内包する `test_isolation.sh` は T01〜T09・T11 が PASS（T10 は `systemd --user` なしのため SKIP） |
| `tests/test_isolation.sh`（`systemd --user` 有効な WSL2 実機） | **T10 タイムアウト（既知の WSL2 制約）** | T01〜T09 は PASS、T10 (`MemoryMax=32M / MemoryHigh=24M / MemorySwapMax=0`) が WSL2 cgroup v2 の `MemoryHigh` 停滞（29.6M 付近）でタイムアウト (`rc=124`)。実行後に `neon-sandbox.slice` を SIGKILL/stop/reset-failed で回収済み（`results/phase3_k8_precheck_adv13_16.log` と同一の既存挙動） |
| `verify_evo.sh` 延期指定なし実機実行（WSL2 `systemd --user` 有効） | **未完了（実行未許可）** | サンドボックス外実行が拒否されたため、WSL2 上での V07 実負荷実行自体は未完了 |
| `phase3/precheck_k8.sh` 単体フル実行 | **未完了** | 上記と同様、P06 内の非延期 `verify_evo.sh` 実機実行は未完了（P01 構文・P05b ドライラン・P05c ADV-12 改ざんテスト・P06 の `--defer-v07` 相当は個別実施で合格確認済み） |

---

## 5. 「延期指定なしでは従来どおり V07 が実行されること」の確認

1. **オーケストレータ側の確認（実測）**: `run_phase3_evo.sh --dry-run`（`--defer-v07` なし）で `V07 deferral : NONE` となり、段階 02 (`02_verify_initial`) と段階 10 (`10_verify_final`) がいずれも `--defer-v07` なしで `verify_evo.sh --mode full` を呼び出すことを確認した。
2. **検証スクリプト側の確認（コード差分）**: `verify_evo.sh` では `DEFER_V07=0` が既定値であり、V07 ブロックは `if [[ ${DEFER_V07} -eq 1 ]]; then defer ...; elif command -v systemd-run ...` の分岐を先頭に追加したのみ。`--defer-v07` 未指定時（`DEFER_V07=0`）は従来の `elif` 以降（`neon-sandbox.slice` 配置・`MemAvailable < 8 GiB` 自動 SKIP 判定・単一 700MB 試験・4 並列 2.8GB 試験・`memory.events` 観測・強制回収）が 1 行も変更されずにそのまま実行される。
3. **未完了事項の明記**: WSL2 実機上で `--defer-v07` なしのまま `verify_evo.sh` の V07 実負荷ブロックを通す実行テストは未完了である（コード分岐とドライラン伝播で確認済み）。
