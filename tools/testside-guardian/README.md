# Testside Resource Guardian (`testside-guardian`)

EVO-X3 上の本番 Qwen4 推論（Strata、`127.0.0.1:18081`／ゲートウェイ `18080`）を一切停止・変更せず、その手前で試験側ワークロードだけを構造的に隔離し、異常兆候を桁違いに早く検出して強制停止する追加保護層です。

- **依存関係**: Python 3.12+ 標準ライブラリのみ（外部パッケージなし、root 不要）
- **対象外**: 本番プロセス・`api-control.py`・`qwen4.py`・本番プロファイル・本番ガード閾値には一切触れません。

---

## 失敗分析の要約（設計の前提）

過去の停止事故（2026-12-04: 3回、12-05: 2回、12-07: 2回）および 2026-12-07 EVO-X3 隔離検証 V2b の一次確認から、以下の5点が確定しています。

1. **スワップ増加は `MemAvailable` と連動しない**  
   12-04 の事故では `MemAvailable` が約 56 GiB 残っている状態でスワップが +19〜23 MiB 増加し、本番ガードが発動しました。`MemAvailable` だけの監視では本番ガードを防げません。
2. **スワップは粘着性がある**  
   原因プロセスを後追いで停止しても、スワップアウト済みページは自動的には戻らず `SwapUsed` は下がりません。+16 MiB を超えてしまった後では、本番ガードの「約10秒持続」を反応的停止で防ぐことは不可能です。**予防（スワップさせない構造）＋桁違いに小さく早いトリガー**が必要です。
3. **旧試験モニタの遅延・設計欠陥**  
   1秒サンプリング＋2サンプル連続条件（エンジン起動時の約 6 GiB/秒ランプに対して遅すぎる）、個別 PID への `SIGTERM`（解放が遅い）、絶対値 8 MiB のスワップ閾値（基準がほぼ 0 だった偶然に依存）が機能不全の原因でした。
4. **スワップ可能な共有メモリの無制限生成**  
   12-07 の事故では試験側の resident-budget モードが約 7.19 GiB のスワップ可能共有メモリを生成し、スワップピーク 4.5 GiB に達しました。これを構造的に禁止する仕組みがありませんでした。
5. **memcg OOM も本番監視（カーネルエラーパターン監視）の引き金になる**  
   12-07 の隔離検証 V2b で、試験用スコープ（`MemoryMax=8G`）が上限に達して memcg OOM kill が発生したところ、メモリ封じ込め自体は機能していた（`MemAvailable` 最低 29.03 GiB、スワップ増分 0 MiB）にもかかわらず、1 秒後に本番監視（`api-control.py monitor`）がカーネルログの OOM パターンを検出して本番エンジンを停止しました（理由：`GPU/PCIe/IO/OOM kernel error`）。cgroup で封じ込めた OOM であってもカーネルログ署名が全域 OOM と同じであるため、**試験側は全域・memcg を問わず OOM を絶対に発生させてはなりません**。

---

## 設計（2層防御＋フェイルクローズド起動）

### 1. 構造層（予防）

- すべての試験ワークロードは、root を使わず systemd ユーザー委任により専用スライス `swarm-test.slice` 配下のスコープ（`systemd-run --user --scope`）で起動します。
- スライスおよび各スコープに `MemorySwapMax=0` と `MemoryMax=<予算>` を設定します。
- これにより、試験プロセス（匿名メモリ・共有メモリを含む）はカーネルの cgroup v2 制約により **スワップを一切作成できません**。

### 2. ガーディアン（検出・強制停止層）

- `guardian.py daemon` が `/proc/meminfo`（`MemAvailable`, `SwapUsed = SwapTotal - SwapFree`）、`/proc/vmstat`（`pswpout`）、および `swarm-test.slice` 自体と配下各スコープの `memory.stat`（`anon + shmem`）・`memory.max` を **100 ms 以下**（既定 50 ms）でサンプリングします。
- 起動時の最初のサンプルを基準値（baseline）として保持します。
- トリガー発動時の動作：
  1. 対象ディレクトリが `swarm-test.slice` 配下の正当な cgroup であることを検証（シンボリックリンク・パストラバーサル・別スライスを拒否）。
  2. `cgroup.kill` が使えれば `1` を書き込んでスライス全体を即時 `SIGKILL`。使えない場合は `cgroup.procs` を走査し、**各 PID の `/proc/<pid>/cgroup` が `swarm-test.slice` 配下であることを個別確認した上でのみ** `SIGKILL`（本番プロセスや試験スライス外の PID、PID 1、ガーディアン自身へは絶対に送信しない）。
  3. 理由・基準値・テレメトリスナップショット・kill 結果を含む abort 記録（JSON）を `<state_dir>/abort-<timestamp>-<pid>.json` および `latest-abort.json` に保存。
  4. **ラッチ（`latched=true`）**し、ワークロードの自動再起動は行わない。

### 3. フェイルクローズドな起動

`guardian.py run` は2段階でフェイルクローズド検証を行います。

1. **起動前チェック（Preflight）**：
   - ガーディアンの `heartbeat.json` が **1 秒未満**に更新されており、デーモン PID が生存し、`latched=false` であること。
   - `swarm-test.slice` の cgroup ディレクトリが存在し、スライスの `memory.swap.max=0` であること。
2. **スコープ内実測チェック（`_exec-in-scope` トランポリン）**：
   - `systemd-run --user --scope` でワークロード本体を直接実行せず、まず `guardian.py _exec-in-scope` を新スコープ内で起動します。
   - `/proc/self/cgroup` から自身のスコープ cgroup を特定し、**実測で `memory.swap.max == "0"` かつ `memory.max` が有限値**であり、かつ `swarm-test.slice` 配下であることを確認できた場合にのみ `os.execvp` でワークロードを起動します。
   - 1つでも満たさなければ即座にエラー終了し、スコープを停止します（ワークロードは1命令も実行されません）。

---

## 閾値の導出（本番ガード +16 MiB・約10秒および OOM 監視との関係）

本番ガード（`api-control.py monitor`）の発動条件は、**「新規スワップ使用量が基準 +16 MiB 超 × 約 10 秒持続」** に加え、**カーネルログ上の OOM（全域・memcg を問わない）や GPU/PCIe/IO エラーパターンの検出**です。スワップは粘着性があるため +16 MiB 到達前に、また memcg OOM は一度でも発生すると本番停止につながるため `MemoryMax` 到達前に、それぞれ試験側を即時遮断する必要があります。

| トリガー | 既定値 | 本番ガードとの関係・導出根拠 |
| --- | --- | --- |
| **(a) スワップ増分** | 単一サンプルで **+2 MiB 以上** | 本番ガード閾値（+16 MiB）の **1/8**。粘着性スワップ対策として複数サンプル連続条件を廃し、50 ms サンプリングの単一サンプルで即時発動。緩やかな creep も突発バーストも +16 MiB 到達より遥か手前で遮断する。 |
| **(b) `pswpout` レート** | 直近 1 秒で **512 ページ以上** | 4 KiB ページ換算で **2 MiB/秒** 相当のスワップアウト発生率。`SwapUsed` が上下・再利用されて増分に見えにくい場合でも、カーネルが実際にページをスワップアウトし始めた瞬間に検出する。 |
| **(c) `MemAvailable` 下限** | **20 GiB 未満** | 本番推論＋OS ページキャッシュの安全余裕を確保し、カーネルが kswapd による積極的スワップ回収に入る前に強制停止する絶対下限。 |
| **(d) `MemAvailable` 予測** | 直近 2 秒の低下速度（OLS 回帰）から **2 秒以内に 17 GiB を割る予測** | エンジン起動時の **約 6 GiB/秒ランプ** に対する先読みトリガー。20 GiB 到達を待ってから停止すると、検出〜解放の数百 ms〜1 秒の間に数 GiB 食い込む恐れがあるため、6 GiB/秒ランプ時は 23〜29 GiB 付近で先制発動し、20 GiB の手前で安全に止める。 |
| **(e) cgroup `anon + shmem` 比率** | 試験スライス自体および配下各スコープで `memory.stat` の **`anon` + `shmem`** が有限な `memory.max` の **85% 以上**（`cgroup_anon_ratio_limit: 0.85`） | **memcg OOM の事前防止**。`MemoryMax` は到達させないための最終防壁であり、**運用上の上限はトリガー (e) が決める**。cgroup v2 の `memory.stat` では tmpfs（`/dev/shm` を含む共有メモリ）のページは `anon` ではなく `shmem`（かつ `file` の内数）に計上される。`MemorySwapMax=0` のスコープでは `shmem` もスワップへ出られず `anon` と同様に非回収として振る舞うため、`anon + shmem` の合計が `MemoryMax` の 85% に達した時点で試験スライス全体を即時 `SIGKILL` する。通常ファイルのページキャッシュ（`file` から `shmem` を除いた分）は回収可能であり mmap エンジンの `memory.current` が大きくなるのは正常なため監視対象外とし、`file` 自体は加算しない（二重計上しない）。`memory.max=max`（無制限）の cgroup も対象外とする（起動時のフェイルクローズド確認ではスコープの有限 `memory.max` を引き続き強制）。 |

すべての閾値・サンプリング間隔（1〜100 ms）は JSON 設定ファイルで変更可能です。

---

## ファイル構成

- [`guardian.py`](file:///home/higuchi/personal/me/testside-guardian/guardian.py): ガーディアン本体（`setup-slice` / `daemon` / `run` / `status` / `_exec-in-scope`）
- [`dummy_load.py`](file:///home/higuchi/personal/me/testside-guardian/dummy_load.py): 検証用ダミー負荷生成器（`anon` / `shmem` / `file`）
- [`tests/`](file:///home/higuchi/personal/me/testside-guardian/tests/): `unittest` 単体試験群
- [`README.md`](file:///home/higuchi/personal/me/testside-guardian/README.md): 本ドキュメント

---

## 使い方

### 1. 専用スライスの作成（初回・EVO-X3 上で一般ユーザー実行）

```bash
python3 guardian.py setup-slice --memory-max 32G
```

`~/.config/systemd/user/swarm-test.slice` を作成し、`MemoryMax=32G`・`MemorySwapMax=0` で起動して cgroup 実測値を確認します。

### 2. ガーディアン・デーモンの起動

```bash
python3 guardian.py daemon
# 設定ファイルを使う場合:
python3 guardian.py daemon --config config.json
```

既定の状態ディレクトリは `~/.local/state/testside-guardian/` で、以下が出力されます：
- `heartbeat.json`: 最新ハートビート（50 ms ごとにアトミック更新）
- `telemetry.jsonl`: JSONL テレメトリログ（時刻、`MemAvailable`、`SwapUsed`、スワップ増分、`pswpout` レート、スライスの `memory.current` 等）
- `abort-<timestamp>-<pid>.json` / `latest-abort.json`: 発動時の abort 記録

### 3. 状態確認

```bash
python3 guardian.py status
python3 guardian.py status --json
```

### 4. フェイルクローズドなワークロード起動

```bash
python3 guardian.py run --memory-max 8G -- python3 dummy_load.py --mode shmem --rate-mib-per-sec 256 --cap-mib 512
```

### 5. ダミー負荷生成器の単体利用

```bash
# 匿名メモリ（anon）
python3 dummy_load.py --mode anon --rate-mib-per-sec 100 --cap-mib 256

# 共有メモリ（/dev/shm）
python3 dummy_load.py --mode shmem --rate-mib-per-sec 100 --cap-mib 256

# ファイルマップ（MAP_SHARED）
python3 dummy_load.py --mode file --rate-mib-per-sec 100 --cap-mib 256
```

### 6. 設定ファイル例（`config.json`）

```json
{
  "slice_name": "swarm-test.slice",
  "slice_memory_max_bytes": "32G",
  "default_scope_memory_max_bytes": "8G",
  "sample_interval_ms": 50,
  "telemetry_interval_ms": 100,
  "swap_delta_limit_bytes": "2M",
  "pswpout_window_sec": 1.0,
  "pswpout_limit_pages": 512,
  "mem_available_min_bytes": "20G",
  "predict_window_sec": 2.0,
  "predict_horizon_sec": 2.0,
  "predict_floor_bytes": "17G",
  "cgroup_anon_ratio_limit": 0.85,
  "heartbeat_max_age_sec": 1.0,
  "state_dir": "~/.local/state/testside-guardian"
}
```

### 7. 単体試験の実行

```bash
python3 -m unittest discover -s tests -v
```

---

## 堅牢化（2026-12-07 夜、所有者追加指示 20:20 による H1〜H5）

実装：Neon（Agy）。独立検証と本節の実測記録：もち。状態は「実装済み・検証継続中」であり、本節の数値は K8 隔離環境（WSL2、RAM 14 GiB）の実測である。EVO 本番同居での事故再現は行っていない。

### H1／H4. memory.high による多段防御（採用）
- `guardian.py run` はスコープに `MemoryHigh` を設定できる（設定 `scope_memory_high_ratio`、既定 0.75、`--memory-high-ratio`／`--no-memory-high`）。狙いはポーリング周期（50 ms）を超える急ランプを、カーネルの直接リクレームによるスロットリングで「検出層が追いつく速度」に変換すること。
- 検証（K8）：anon ダミー（上限 620 MiB、スコープ max 620 MiB、high = 465 MiB）を 1024 MiB/秒でランプさせると、memory.current は約 521 MiB で数分間這うようにしか増えなくなった（スロットリングの実証）。単体試験でもスコープの cgroup 実測値で high が設定どおりであることを確認している。
- 注意（実測で判明）：`memory.swap.max=0` のスコープでは anon はリクレーム不能なため、high を超えた割当は「減速」ではなく実質的に停滞しうる。これは安全側の挙動（ワークロードが止まり、他のトリガーが無制限に時間を稼げる）だが、(e) の比率（85%）に到達しないまま停滞する構成がありうる。high は上限の代替ではなく、検出層の時間稼ぎとして位置づける。
- スコープ／スライスの `memory.events` の `high` カウンタはテレメトリに記録する（発動条件にはしない。スロットリング自体は正常な防御動作であり、それ自体を異常として止めると通常の起動でも誤発動するため）。

### H2. 監視プロセスの遅延・異常終了時の安全側停止（undertaker）
- 独立した最小プロセス `guardian.py undertaker` が heartbeat の陳腐化を監視する（既定：陳腐化 1.5 秒、ポーリング 100 ms、設定変更可）。陳腐化を検出したら試験スライス全体を cgroup.kill し、ラッチを記録する。flock で二重起動を防ぐ。undertaker がラッチしている間は新規起動を preflight で拒否する。
- デーモン自身も自ループの実測周期が大きく空いた場合（自己停滞）に abort 経路へ入る。
- 検証（K8）：デーモンを SIGKILL する実試験（measure_release_latency.py の undertaker_sigkill モード）で、undertaker が検出・停止し、解放遅延（下記 H3）が実測された。SIGSTOP（遅延）側は heartbeat 陳腐化という同一の検出経路であり、単体試験（合成陳腐化）で確認している。正常な heartbeat では誤発動しないこと、スライスが空のときは発動しないことも単体試験で確認している。

### H3. 停止命令から資源解放までの遅延（K8 実測、anon ダミー、cgroup.kill）
トリガー (e) 発動（memory.high なし）から各マイルストーンまでの時間（各サイズ2回の最大値）：

| サイズ | プロセス消滅 | スライス memory.current ≈ 0 | MemAvailable 回復 |
|---|---|---|---|
| 512 MiB | 65 ms | 64 ms | 59 ms |
| 1024 MiB | 126 ms | 120 ms | 114 ms |
| 2048 MiB | 230 ms | 230 ms | 211 ms |

undertaker 経路（デーモン SIGKILL 後、heartbeat 陳腐化 1.5 秒の検出を経て停止。遅延は abort 記録時刻から計測）：512 MiB で最大 58 ms、1024 MiB で最大 115 ms。解放遅延は概ねサイズに比例し（約 0.11 ms/MiB）、2 GiB でも 230 ms に収まる。K8 の RAM 制約（14 GiB）のため 4 GiB 超のサイズは未測定であり、それを超える規模の遅延は未確認。
既知の問題：measure_release_latency.py の異常経路で、生存中のワークロードの stderr を読んで無期限にブロックする欠陥を検証時に発見し、検証者が修正した（読む前に kill する）。

### H5. 事故回帰マトリクス（2026-12-07 の本番停止事故）
本番同居での再現は行わない。単体試験（合成系列）と K8 隔離で検証する範囲と、ガーディアンでは防げない範囲を分けて記録する。

| 事故 | 条件 | ガーディアンで防げること | 防げないこと | 試験ケース（環境） |
|---|---|---|---|---|
| S1（18:32／18:40）試験側のスワップ可能 shmem＋実圧力でホストスワップ増 → 本番ガード発動 | 試験プロセスがスワップ可能なメモリを作る | L0（スコープ swap.max=0）で試験プロセス自身はスワップを作れない（構造的阻止）。合成系列で (a) が +2 MiB で発動 | 他プロセス由来のスワップアウトまでは構造では防げない（S3 参照） | test_incident_s1_high_mem_available_swap_creep_triggers_a_at_2mib（単体） |
| S2（19:59）試験スコープの memcg OOM 署名を本番監視が検出 | スコープが memory.max に到達し OOM kill がカーネルログに出る | トリガー (e) が anon+shmem 85% で max 到達前に止める | (e) を無効化した構成や、対象外 cgroup の OOM は防がない | test_incident_s2_trigger_e_anon_plus_shmem_and_unbounded_exclusion（単体）／K8 隔離実測：shmem ダミー 620 MiB 上限ランプで (e) が 85.6% で発動、スライス oom_kill 増分 0（2026-12-07、もち実測） |
| S3（20:24–20:27）試験圧力が他プロセスのページをスワップアウトさせ、累積が本番基準超え | 試験側の回収不可圧力＋粘着スワップの累積 | (a)/(b) が発生源を検出して止める（実測：+10.19 MiB 時点で発動、本番基準 +16 MiB の手前） | **既にスワップしたページは戻せない**。複数回の小さな creep の累積が本番基準（+16 MiB・約10秒持続）に達すれば、本番ガードが正しく本番を止める（実測 11:27:13Z）。本番同居の回帰は保守窓でのみ実施する | test_incident_s3_other_process_swap_triggers_a_and_b_despite_flat_scope（単体） |

### 残存ファイルの検出
SIGKILL されたダミーは backing file（/dev/shm や作業ディレクトリ）を残しうる。ガーディアンは既知パターンの残存ファイルを検出して記録する（自動削除はしない。誤削除のリスクを避けるため、除去は人手または確立済み手順で行う）。単体試験で検出のみ・削除しないことを確認している。
