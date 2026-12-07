# Phase 3 実行手順書：EVO-X3 への 2 ファイル配置と隔離機構の実機検証

## 0. 承認範囲・前提・不変条件

### 承認範囲
- **対象ホスト**: EVO-X3（Ubuntu 26.04.1 LTS / Kernel 7.0.0-44-generic / x86_64）
- **配置するファイル（計 2 ファイルのみ）**:
  1. `/usr/local/libexec/neon-sandbox/neon-sandbox-launcher`（`root:root`, `0755`, **非 setuid**, **静的リンク PIE**）
  2. `/etc/apparmor.d/neon-sandbox-launcher`（`root:root`, `0644`）
- **スコープ外（本手順では一切行わない）**:
  - `sysctl` の変更（`kernel.apparmor_restrict_unprivileged_userns=1` は維持）
  - `setuid` / `setgid` / ファイルケイパビリティ（`setcap`）の付与
  - 本番 LLM サービス（`127.0.0.1:18080/18081/18082`）の停止・再起動・設定変更
  - 本番ジョブへの適用、外部公開、追加の権限拡大

### EVO 環境前提とバイナリ互換性対策（gcc 不要）
- EVO には `gcc` が無いため、K8（Ubuntu 24.04.3 LTS / x86_64）で事前ビルドしたバイナリを持ち込む。
- **静的リンク PIE（`-static-pie`）を採用**:
  - `ldd build/neon-sandbox-launcher` は `statically linked` であり、K8 と EVO 間の glibc バージョン差（2.39 vs 2.41+）による非互換を完全に排除している。
  - 同時に動的リンカを持たないため、`LD_PRELOAD` 等の環境変数インジェクションによる AppArmor 許可（`userns,`）の悪用リスクも根本から排除している。
- 導入スクリプト（`phase3/install_evo.sh`）は配置前に必ず SHA-256 検証・ELF/静的リンク確認・`--help` による ABI 疎通確認・`apparmor_parser --preprocess` 構文検証を実施し、いずれかの段階で失敗した場合は自動的にロールバックして途中状態を残さない。

---

## 1. パッケージ構成

本フォルダ（`isolation-study/`）一式を EVO にコピーして使用する。Phase 3 で使用する主要ファイルは以下の通り。

| ファイル | 役割 | 実行者・権限 |
|---|---|---|
| `build/neon-sandbox-launcher` | 事前ビルド済み静的リンク PIE ランチャーバイナリ | 配置元（SHA-256 検証対象） |
| `build/neon-sandbox-launcher.sha256` | ランチャーバイナリの SHA-256 チェックサム | 検証元 |
| `apparmor/neon-sandbox-launcher.profile` | 固定パス限定 AppArmor プロファイル（ランチャー本体に `userns,`、exec 時に子プロファイル `neon-sandbox-launcher//sandbox` へスタック遷移し `userns`/`capability`/`mount` 等を明示拒否） | 配置元 |
| `systemd/neon-sandbox.slice` | ユーザー空間 cgroup v2 合算制限（`MemoryHigh=1800M`, `MemoryMax=2G`, `MemorySwapMax=0`, `TasksMax=256`, `CPUQuota=100%`） | 一般ユーザー（もち側） |
| `phase3/stage_and_run.sh` | **SWARM-ADV-12 対策ブートストラッパ**：`/run` 配下の root 所有ステージング領域へ全ファイルを複製し、固定ハッシュ照合（`MANIFEST.sha256`＋全 11 ファイル）完了後にのみ保護領域から実行 | **所有者（sudo 1回・1コマンドの入口）** |
| `phase3/MANIFEST.sha256` | root／verify が実行・参照する全 11 ファイルの SHA-256 マニフェスト（`stage_and_run.sh` 内にハッシュを固定） | 検証基準 |
| `phase3/run_phase3_evo.sh` | **単一 sudo オーケストレーション**：導入→検証→アンロード→fail-closed確認→再ロード→検証→削除→原状確認→再導入→最終検証の全 10 段階を保護領域から自動実行 | `stage_and_run.sh` から自動呼出 |
| `phase3/install_evo.sh` | 検証・2ファイル配置・AppArmor ロード・基本確認・失敗時自動ロールバック（`run_phase3_evo.sh` から自動呼出、単体実行も可） | 所有者（sudo） |
| `phase3/rollback_evo.sh` | アンロード（`--unload-only`）／再ロード（`--reload`）／完全削除（`--remove`）（`run_phase3_evo.sh` から自動呼出、単体実行も可） | 所有者（sudo） |
| `phase3/verify_evo.sh` | 隔離・迂回防止・認証情報/GPU遮断・合算制限・SIGKILL回収・本番無影響・切り戻し検証（`run_phase3_evo.sh` から一般ユーザー権限へ降格して自動呼出、単体実行も可） | 一般ユーザー（もち側） |
| `tests/test_isolation.sh` | コア隔離テスト（T01〜T11、verify_evo.sh から自動呼出） | もち側（一般ユーザー） |
| `scripts/neon-sandbox-run.sh` | `systemd-run --user --scope --slice=neon-sandbox.slice` ラッパー | もち側（一般ユーザー） |

---

## 2. 【所有者作業】パッケージ転送と一括実行（管理者 sudo 操作は最終 1 回・1 コマンドのみ）

### 所有者の操作回数・コマンド数の確定（SWARM-ADV-12〜16 対策済み）
- **推奨**: SSH 切断耐性のため `tmux` セッション内での実行を推奨（なお `run_phase3_evo.sh` 側でも `SIGHUP` を捕捉して自動切り戻し＋ログ書き出しを実行する）。
- **所有者の管理者（`sudo`）操作**: **計 1 回・1 コマンドのみ**（V07 明示的延期 `-- --defer-v07` つき）
  ```bash
  cd ~/isolation-study
  sudo bash -c 'set -euo pipefail; S=$(mktemp -d /run/neon-p3.XXXXXX); trap "rm -rf \"$S\"" EXIT; trap "exit 129" HUP; install -o root -g root -m 0700 phase3/stage_and_run.sh "$S/stage_and_run.sh"; echo "9306069b220f5ae6f859a624d26dfa3fbdae3d9f02b6c3756462aa9a0d418bae  $S/stage_and_run.sh" | sha256sum -c -; bash "$S/stage_and_run.sh" --src "$PWD" --stage-dir "$S" -- --defer-v07'
  ```
- **V07（合算メモリ制限実証）の明示的延期（`--defer-v07`）について（2026-12-07 判断）**:
  - **延期の理由**: 2026-12-07 の切り分けにより、隔離された cgroup 内で発生する OOM であっても、カーネルログを監視する本番保護機構が反応して本番 LLM サービスを停止させうることが確認された。本番保護機構は緩和しない方針のため、通常稼働中の EVO 実機では V07 のメモリ圧力試験を実施せず、`--defer-v07` で明示的に延期する。
  - **挙動**: `stage_and_run.sh` 末尾の `-- --defer-v07` が `run_phase3_evo.sh` へ転送され、full モードの検証段階（02・10）の `verify_evo.sh` に `--defer-v07` として伝播する。V07 はメモリ圧力試験を一切実行せず、PASS/SKIP/FAIL とは別の **DEFERRED** 状態（専用カウンタ `DEFERRED=1`）で記録され、段階 02/10 は `PASS_WITH_DEFERRED`、最終状態は `INSTALLED_WITH_DEFERRED_ITEMS` と明示される（延期した V07 を PASS 扱いにすることは決してない）。`--defer-v07` を指定しない場合は従来どおり V07 が実行される（既存の `MemAvailable < 8 GiB` 自動 SKIP も維持）。
  - **解消条件**: **V07 の EVO 実証は本番利用認定の前提条件**である。保守窓など本番サービスへの影響を安全に管理できる別途計画を用意した上で、`--defer-v07` を外して EVO 実機で V07 を実施・合格させること。
- **SWARM-ADV-12（ユーザー書込み可能領域からの root 実行・TOCTOU すり替え）対策の仕組み**:
  1. 一般ユーザーが書込み不能な `/run` 配下（`/` および `/run` ともに `root:root 0755`）に一時ディレクトリ `$S`（`root:root 0700`）を作成する。
  2. まず `phase3/stage_and_run.sh` のみを `$S` へコピーし、所有者のコマンドに含まれるレビュー済み SHA-256（`9306069b220f5ae6f859a624d26dfa3fbdae3d9f02b6c3756462aa9a0d418bae`）と root 自身が照合する（不一致なら即停止し、1 行も未検証コードを実行しない）。
  3. 検証済み `stage_and_run.sh` が `phase3/MANIFEST.sha256` を `$S` へコピーして内蔵ハッシュと照合し、マニフェスト記載の全 11 ファイル（シンボリックリンク拒否）を `$S` へ複製後、`sha256sum -c phase3/MANIFEST.sha256` を通過した後にのみ `$S` から `run_phase3_evo.sh` を起動する。
  4. 実行中のルート側ログはすべて `$S/.run_logs`（`root:root`）に書き込み、終了時に `$SUDO_USER` へ権限降格して `results/phase3_evo_run_<日時>/` へ書き出す（root はホーム配下へ一切書き込まない）。終了時に `trap` が `$S` を自動削除するため、承認範囲の 2 ファイル以外に永続ファイルは一切残らない。
  5. 誤ってホーム配下から直接 `sudo bash phase3/run_phase3_evo.sh`（または `install_evo.sh` / `rollback_evo.sh`）を実行した場合、各スクリプト内蔵のパス保護ガードが一般ユーザー書込み可能パスを検知して **fail-closed で拒否** する。
- 導入・全検証・アンロード・fail-closed 確認・再ロード・復旧検証・完全削除・原状回復確認・再導入・最終検証の全 10 段階が、この 1 回の `sudo` 起動のみで最後まで（または異常時の安全な停止まで）自動で進行する。
- 内部で `phase3/verify_evo.sh` を呼ぶ段階は、自動的に起動元の一般ユーザー（`$SUDO_USER`、必要なら `--verify-user <user>` で明示）へ権限降格して実行するため、非特権 `unshare` 拒否や `systemd --user`（`neon-sandbox.slice`）も実運用と同一条件で検証される。
- ※検証完了後に EVO を完全未導入状態へ戻したまま終了したい場合のみ、手順 4 の検証済みコマンド（`--target rollback_evo.sh -- --remove`）を 1 回実行する。

EVO に `isolation-study/` フォルダを転送（例: `scp -r` / `rsync`）した後、EVO 上で以下を実行する。

### 2.1 （任意）事前ドライラン確認（変更なし・sudo 不要）
```bash
cd ~/isolation-study
bash phase3/run_phase3_evo.sh --dry-run --defer-v07
```
- 期待結果: 全 10 段階のドライラン（`install_evo.sh --dry-run` / `rollback_evo.sh --dry-run` の SHA-256 一致・静的リンク確認・`--help` ABI 疎通 OK・段階 02/10 への `--defer-v07` 伝播確認）が `DRY_RUN_PASSED_WITH_V07_DEFERRED` で完了すること。

### 2.2 本実行（所有者が sudo で 1 回のみ実行・V07 延期指定つき）
```bash
cd ~/isolation-study
sudo bash -c 'set -euo pipefail; S=$(mktemp -d /run/neon-p3.XXXXXX); trap "rm -rf \"$S\"" EXIT; trap "exit 129" HUP; install -o root -g root -m 0700 phase3/stage_and_run.sh "$S/stage_and_run.sh"; echo "9306069b220f5ae6f859a624d26dfa3fbdae3d9f02b6c3756462aa9a0d418bae  $S/stage_and_run.sh" | sha256sum -c -; bash "$S/stage_and_run.sh" --src "$PWD" --stage-dir "$S" -- --defer-v07'
```

**`run_phase3_evo.sh` が自動実行する全 10 段階（各段階ログとサマリーは `results/phase3_evo_run_<日時>/` に保存）**:

| 段階 | 実行スクリプト | 実行権限 | 内容 |
|---|---|---|---|
| 01 | `phase3/install_evo.sh` | root | 事前検証・2 ファイル配置・AppArmor ロード・基本確認 |
| 02 | `phase3/verify_evo.sh --mode full --defer-v07` | 一般ユーザー（`$SUDO_USER`） | 初回実機検証（V01〜V06, V08〜V09 実施；V07 は `DEFERRED` 記録） |
| 03 | `phase3/rollback_evo.sh --unload-only` | root | AppArmor プロファイルのみアンロード |
| 04 | `phase3/verify_evo.sh --mode post-unload` | 一般ユーザー（`$SUDO_USER`） | fail-closed（終了コード 77 / `ERR_USERNS_EPERM`）確認 |
| 05 | `phase3/rollback_evo.sh --reload` | root | AppArmor プロファイル再ロード |
| 06 | `phase3/verify_evo.sh --mode post-reload` | 一般ユーザー（`$SUDO_USER`） | 再ロード後の復旧およびコピー版拒否（rc=77）確認 |
| 07 | `phase3/rollback_evo.sh --remove` | root | プロファイルアンロード＋2 ファイル完全削除 |
| 08 | `phase3/verify_evo.sh --mode post-remove` | 一般ユーザー（`$SUDO_USER`） | 原状回復（ファイル不在・`sysctl==1`・`unshare -Ur` 拒否）確認 |
| 09 | `phase3/install_evo.sh` | root | 最終再導入 |
| 10 | `phase3/verify_evo.sh --mode full --defer-v07` | 一般ユーザー（`$SUDO_USER`） | 最終実機検証（V01〜V06, V08〜V09 実施；V07 は `DEFERRED` 記録） |

**途中失敗時の安全停止仕様**:
- デフォルト（`--on-failure rollback`）では、途中のいずれかの段階で失敗した場合に自動で `phase3/rollback_evo.sh --remove` を実行して未導入状態へ切り戻し、`Final host state: ROLLED_BACK` およびホスト状態スナップショット（ファイル有無・`aa-status`・`sysctl`）を明示して停止する。
- 調査のため配置状態を残して停止したい場合は、上記 1 コマンド末尾の `stage_and_run.sh` 引数に `-- --defer-v07 --on-failure keep` を指定して実行でき、その場合は `Final host state: INSTALLED_UNVERIFIED`（または `PARTIAL_KEPT`）を明示して停止する。
- 期待結果（`--defer-v07` 指定時）: 段階 01, 03〜09 が `PASS`、段階 02, 10 が `PASS_WITH_DEFERRED`（`FAIL=0, DEFERRED=1`）となり、`Final host state: INSTALLED_WITH_DEFERRED_ITEMS (導入済み・V07延期あり — 全項目検証済みではありません。V07 EVO実証は保守窓等で別途実施必須)` で終了コード `0` を返すこと。（保守窓等で `--defer-v07` を外して全項目合格した場合は `INSTALLED_AND_VERIFIED (全10段階合格・導入済み)` となる。）

---

## 3. 【検証内容の詳細】`verify_evo.sh` が自動検証する項目（単体実行も可）

`phase3/run_phase3_evo.sh` の段階 02 / 10 から自動実行されるほか、導入済み状態であれば一般ユーザー（もち側・**`sudo` 不要・`gcc` 不要**）がいつでも単独で再実行できる。本番 LLM サービス（`127.0.0.1:18080〜18082`）を停止・再起動することはない。

```bash
cd ~/isolation-study
# 本番稼働中の EVO（V07 を明示的延期）:
bash phase3/verify_evo.sh --defer-v07
# 保守窓等で V07 も含めて全項目実施する場合:
bash phase3/verify_evo.sh
```

**自動検証される全項目（ログは `results/phase3_evo_full_<日時>.log` に保存）**:
- **V01**: 検証前の本番 LLM サービス（`127.0.0.1:18080/18081/18082`）への読み取り専用疎通確認・メモリ使用量記録
- **V02**: 配置済みバイナリの SHA-256 一致・`root:root 0755`・非 setuid・非 setcap 確認
- **V03**: 迂回経路にならないことの確認（SWARM-ADV-13 拡張済み）
  - `V03a`: `kernel.apparmor_restrict_unprivileged_userns` が `1` のまま
  - `V03b`: 直接 `unshare -Ur /bin/true` が EPERM で失敗
  - `V03c`: ランチャーのコピーを `/tmp/...` に置いて実行すると **終了コード 77（`ERR_USERNS_EPERM`）** で拒否されること
  - `V03d`: 診断用オプション（`--no-seccomp`, `--no-landlock`）が配布バイナリから除外されており `rc=64` で拒否されること
  - `V03e`: ランチャー経由で起動した一般ユーザープロセスで `/proc/self/attr/current` が子プロファイル（`neon-sandbox-launcher//sandbox`）へ遷移しており、`CapEff=0000000000000000` かつ入れ子 `unshare -Urn` が不成立であること（成立した場合は FAIL として自動切り戻しへ進む）
- **V04**: コア隔離テスト `tests/test_isolation.sh`（T01〜T11、`T07b` の `clone3(CLONE_NEWUSER)` 拒否＋通常スレッド動作試験を含む）全件合格
- **V05**: ホスト `$HOME`、`$HOME/.ssh`、`~/.aws`、`~/.config`、`~/.netrc`、一時カナリアファイル、`/root`、`/etc/shadow`、GPU デバイス（`/dev/nvidia*`, `/dev/dri*`, `/dev/kfd`）、`/dev/kvm`、ディスクデバイスがサンドボックス内から完全に不可視であること
- **V06**: サンドボックス内から `127.0.0.1:18080/18081/18082` へ接続できないこと
- **V07**: 合算資源制限（`~/.config/systemd/user/neon-sandbox.slice` の `MemoryHigh=1800M` / `MemoryMax=2G` / `MemorySwapMax=0`）
  - **明示的延期（`--defer-v07`）と解消条件**: 2026-12-07 の判断により、隔離 cgroup 内 OOM でもカーネルログ監視の本番保護機構が反応して本番 LLM を停止させうるため、本番稼働中の EVO 実機では `--defer-v07` で明示的延期とする（メモリ圧力試験は一切実行せず、`DEFERRED=1` として記録。既存の `MemAvailable < 8 GiB` 自動 `SKIP` とは明確に区別される）。**V07 の EVO 実証は本番利用認定の前提条件**であり、保守窓等の安全な計画の下で `--defer-v07` を外して別途実施・合格させること。
  - **設定見直しの理由**: `MemorySwapMax=0` 下では匿名ページをスワップ回収できないため、`MemoryHigh=1G` と `MemoryMax=2G` のように 2 倍の開きがあると、1G 超過後に Linux cgroup v2 の `mem_cgroup_handle_over_high()` ペナルティスリープ（`D` 状態）が増大し、`MemoryMax=2G` の OOM kill に到達する前にタイムアウト停滞する。`MemoryHigh=1800M`（上限の約 88%）とすることで通常負荷帯の不要な減速を防ぎつつ、超過時に速やかに `MemoryMax=2G` のハード上限（OOM kill）へ到達させる設計とした。
  - **検証手順**: 単一サンドボックス（700MB RSS / 個別上限 `MemoryMax=900M`, `MemoryHigh=850M`、時間上限 30 秒）が成功することを確認した上で、4 並列（合計 2.8GB > slice 上限 2G、6 秒保持、時間上限 45 秒、`--v07-timeout` で変更可）を実行する（※空きメモリ 8GB 未満の場合は安全のため自動スキップ）。
  - **観測項目**: 実行前後の cgroup v2 `memory.events`（`high`, `max`, `oom`, `oom_kill`）、`memory.peak`、各ワーカーの終了コード（`w1..w4`）、スライス内 `D` 状態プロセス数を記録する。時間上限を超えた場合は `systemctl --user kill/stop neon-sandbox.slice`・`cgroup.kill`・追跡 PID の強制終了で確実に回収し、`FAIL` を記録した上で後続の **V08 / V09 へ継続** する。
  - **WSL2 (K8) での限界と EVO 実機で確認すべき条件**:
    - WSL2 カーネルはメモリ管理・cgroup v2 回収挙動がネイティブ Linux と異なるため、K8 上で `oom_kill` の即時発動まで再現しきれない場合がある。
    - **EVO 実機（Ubuntu 26.04 / Kernel 7.0）での合格条件**: (1) 単一 700MB が成功（`SINGLE_OK`）、(2) 4 並列 2.8GB 実行時にタイムアウトせず少なくとも 1 ワーカーが強制終了（例: `rc=137`）、(3) `neon-sandbox.slice` の `memory.events` 増分で `max >= 1` または `oom >= 1` または `oom_kill >= 1` を観測、(4) テスト終了後にスライス内残存プロセスが 0 件、かつ V09 で本番 LLM ポート（`18080〜18082`）が無影響であること。
- **V08**: 異常終了時（`SIGKILL`）の回収
  - バックグラウンド子プロセスを持つサンドボックスを起動し（準備待ち上限 3 秒）、ランチャーに `kill -9` を送信（終了待ち上限 5 秒）。
  - プロセス確認はテスト固有の `CANARY_TAG` のみを対象とし、ステージングディレクトリ確認も実行前後の集合差（`comm -13`）により **V08 自身が新規作成した `/tmp/neon-sandbox-*` のみ** を検査対象とする（過去の無関係なディレクトリの有無に左右されない設計）。
  - PID 1・子プロセスともに即座に全回収され、残存プロセス 0 件・V08 起因の `/tmp/neon-sandbox-*` 残存ディレクトリ 0 件であることを確認する。
  - ※V04（`test_isolation.sh`、上限 120 秒）や V03 / V05 / V06 等にも時間上限を設け、検証セッション全体のハングを防止している。
- **V09**: 検証後の本番 LLM サービス（`127.0.0.1:18080/18081/18082`）疎通・メモリ使用量確認（無影響確認）

- 期待結果: `FAIL=0`、`SKIP=0`（環境制約が無い限り）で終了コード `0`。`--defer-v07` 指定時は `DEFERRED=1`、`STATUS: PASSED_WITH_DEFERRED` が明示される。

### （任意）EVO 実機ベンチマーク
基本検証合格後、必要であれば以下で EVO 実機での起動時間・16 並列挙動を記録できる（ユーザー権限のみ）。
```bash
NEON_SANDBOX_LAUNCHER=/usr/local/libexec/neon-sandbox/neon-sandbox-launcher \
  bash scripts/benchmark.sh
```

---

## 4. 【個別手動実行（参考・フォールバック）】切り戻し・復旧の個別コマンド

通常は **手順 2.2 の検証済み単一 `sudo` コマンド（1 回のみ）** が以下の全段階を自動で実行するため、個別に複数回 `sudo` を実行する必要はない。障害調査や運用後の完全撤去など、個別ステップのみを手動実行したい場合も、SWARM-ADV-12 対策のため必ず `stage_and_run.sh` 経由（`--target rollback_evo.sh` または `--target install_evo.sh`）で実行する（ホーム配下からの直接 `sudo bash` はパス保護ガードにより拒否される）。

### Step 4-1: プロファイルのみアンロード（所有者・sudo）
```bash
cd ~/isolation-study
sudo bash -c 'set -euo pipefail; S=$(mktemp -d /run/neon-p3.XXXXXX); trap "rm -rf \"$S\"" EXIT; trap "exit 129" HUP; install -o root -g root -m 0700 phase3/stage_and_run.sh "$S/stage_and_run.sh"; echo "9306069b220f5ae6f859a624d26dfa3fbdae3d9f02b6c3756462aa9a0d418bae  $S/stage_and_run.sh" | sha256sum -c -; bash "$S/stage_and_run.sh" --src "$PWD" --stage-dir "$S" --target rollback_evo.sh -- --unload-only'
```

### Step 4-2: fail-closed（終了コード 77）確認（もち側・一般ユーザー）
```bash
bash phase3/verify_evo.sh --mode post-unload
```
- 期待結果: `R02_fail_closed_after_unload` が `PASS`（終了コード `77` + `ERR_USERNS_EPERM`）、`sysctl == 1`、本番ポート正常。

### Step 4-3: 再ロードによる復旧確認（所有者・sudo → もち側・一般ユーザー）
```bash
# 所有者:
cd ~/isolation-study
sudo bash -c 'set -euo pipefail; S=$(mktemp -d /run/neon-p3.XXXXXX); trap "rm -rf \"$S\"" EXIT; trap "exit 129" HUP; install -o root -g root -m 0700 phase3/stage_and_run.sh "$S/stage_and_run.sh"; echo "9306069b220f5ae6f859a624d26dfa3fbdae3d9f02b6c3756462aa9a0d418bae  $S/stage_and_run.sh" | sha256sum -c -; bash "$S/stage_and_run.sh" --src "$PWD" --stage-dir "$S" --target rollback_evo.sh -- --reload'
```
```bash
# もち側:
bash phase3/verify_evo.sh --mode post-reload
```
- 期待結果: `R02_launcher_recovered` が `PASS`、`R03_copy_still_blocked`（コピー版は引き続き rc=77）が `PASS`。

### Step 4-4: 完全切り戻し（原状回復）と確認（検証終了後または完全ロールバックテスト時）
```bash
# 所有者:
cd ~/isolation-study
sudo bash -c 'set -euo pipefail; S=$(mktemp -d /run/neon-p3.XXXXXX); trap "rm -rf \"$S\"" EXIT; trap "exit 129" HUP; install -o root -g root -m 0700 phase3/stage_and_run.sh "$S/stage_and_run.sh"; echo "9306069b220f5ae6f859a624d26dfa3fbdae3d9f02b6c3756462aa9a0d418bae  $S/stage_and_run.sh" | sha256sum -c -; bash "$S/stage_and_run.sh" --src "$PWD" --stage-dir "$S" --target rollback_evo.sh -- --remove'
```
```bash
# もち側:
bash phase3/verify_evo.sh --mode post-remove
```
- 期待結果: 両ファイルが存在しないこと、`aa-status` に `neon-sandbox-launcher` が残らないこと、`sysctl == 1`、`unshare -Ur` が EPERM で失敗すること、本番ポート正常。
- ※完全削除テスト後に再度配置状態へ戻す場合は、`--target install_evo.sh` を指定して同様に 1 回実行するだけで復旧できる。

---

## 5. 想定される失敗と対処

| 症状・エラー | 想定原因 | 対処 |
|---|---|---|
| `install_evo.sh` が `SHA-256` 不一致で停止 | 転送時のファイル破損または古いバイナリ混入 | K8 から `build/neon-sandbox-launcher` と `build/neon-sandbox-launcher.sha256` を再転送し、`sha256sum -c build/neon-sandbox-launcher.sha256` を確認 |
| `install_evo.sh` が `apparmor_parser --preprocess` で失敗 | Ubuntu 26.04 の AppArmor ABI やローカル環境差分 | ホストは一切変更されていない。`sudo apparmor_parser --preprocess -d apparmor/neon-sandbox-launcher.profile` で詳細を確認し、プロファイル構文（`abi <abi/4.0>,` 等）を調整して再実行 |
| `install_evo.sh` が途中で失敗 | 権限不足・ファイルシステムエラー等 | `ERR` トラップが自動でアンロード・ファイル削除（または既存ファイル復元）を実行済み。`sudo aa-status \| grep neon-sandbox` と `ls -la /usr/local/libexec/neon-sandbox /etc/apparmor.d/neon-sandbox-launcher` で残存が無いことを確認し原因解消後に再実行 |
| `V04`（T01〜T11）で終了コード `77` が出る | AppArmor プロファイルが未ロード、または別パスのバイナリを実行している | `sudo aa-status \| grep neon-sandbox-launcher` を確認。必ず `/usr/local/libexec/neon-sandbox/neon-sandbox-launcher` を使用しているか確認 |
| `V07`（合算 slice 制限）が `SKIP` または失敗・タイムアウト | SSH セッション等で `XDG_RUNTIME_DIR` 未設定、cgroup v2 memory コントローラ未委譲、または WSL2 等のメモリ回収停滞（`D` 状態滞留） | まずログの `cgroup_events_delta`（`high`, `max`, `oom`, `oom_kill`）、`rcs`、`d_state` を確認する。`high` のみ増加して `max/oom/oom_kill=0` でタイムアウトした場合は `systemctl --user show -p MemoryHigh -p MemoryMax neon-sandbox.slice` で `MemoryHigh=1800M` が反映されているか確認する（スクリプト側でスコープを強制回収済みのため V08/V09 は継続実行される）。権限・委譲不足の場合は `systemctl --user status` と `cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/cgroup.controllers` に `memory` と `pids` が含まれるか確認し、必要なら `export XDG_RUNTIME_DIR="/run/user/$(id -u)"` を設定して再実行 |
| `V01` / `V09` で `127.0.0.1:18080〜18082` の応答異常 | 本番 LLM サービスが別ポートまたはメンテナンス中 | **検証スクリプトからサービス操作は行わない**。所有者に本番サービスの稼働状態（`ss -tlnp` 等）を確認してもらう |
| `V08` で残存プロセスが検出された | 古いバイナリ（`PR_SET_PDEATHSIG` 導入前）が配置されている | `sha256sum /usr/local/libexec/neon-sandbox/neon-sandbox-launcher` が最新ビルドの SHA-256 と一致するか確認 |

---

## 6. 検証範囲の区分（K8 事前確認 vs EVO 実機必須項目）

| 検証項目 | K8（事前確認） | EVO 実機（本手順で実施） |
|---|---|---|
| スクリプト構文確認（`bash -n`） | 実施済み | 不要（同一ファイル） |
| バイナリ静的リンク（`-static-pie`）・SHA-256 確認 | 実施済み | 導入時に再検証 |
| `install_evo.sh` / `rollback_evo.sh` / `run_phase3_evo.sh` ドライラン＆ステージド配置テスト | K8 で事前確認（`precheck_k8.sh`） | 実ホスト `/` への実配置は EVO のみ |
| 隔離テスト T01〜T11・認証情報/GPU 遮断・SIGKILL 回収の基本動作 | K8 環境で事前確認 | EVO（Kernel 7.0 + AppArmor 制限下）で実機検証 |
| `kernel.apparmor_restrict_unprivileged_userns=1` 下での AppArmor ロードと限定許可 | **未検証（EVO 実機必須）** | V03 / V04 で検証 |
| ランチャーコピー（別パス）が EPERM / rc=77 で拒否されること | **未検証（EVO 実機必須）** | V03c で検証 |
| プロファイルアンロード→rc=77・削除→原状回復・再ロード→復旧→再導入 | **未検証（EVO 実機必須）** | `run_phase3_evo.sh` の段階 03〜10 で自動検証 |
| 本番 LLM サービス（`127.0.0.1:18080〜18082`）への無影響とポート遮断 | **未検証（EVO 実機必須）** | V01 / V06 / V09 で検証 |
| `neon-sandbox.slice` 合算上限（`MemoryHigh=1800M` / `MemoryMax=2G`）の実負荷発動 | K8（WSL2）で事前確認（WSL2 制約で `oom_kill` 未到達の場合は観測データ記録） | **延期（`--defer-v07` / `DEFERRED`）**: 本番保護機構との相互作用（2026-12-07 判断）により通常稼働中の EVO では延期。本番利用認定前に保守窓等の安全な計画で `--defer-v07` なしにて別途実証必須 |
| SWARM-ADV-12 すり替え攻撃耐性（事前改ざん・マニフェスト改ざん・symlink・実行中ソース上書き・パス保護ガード） | K8 で自動テスト実施（`tests/test_adv12_tamper.sh`、非 root 範囲） | EVO 実機で実際の `uid=0`＋`/run`（`root:root 0755`）上のステージング・自動削除・ログ書き出しを検証 |
