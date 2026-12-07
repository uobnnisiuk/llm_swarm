# ビルド情報（neon-sandbox-launcher）

## ビルド環境
- ホスト：K8 Plus 上の WSL2（作業ホスト名 Atlas）
- OS：Ubuntu 24.04.3 LTS（Noble Numbat）
- カーネル：Linux 6.6.87.2-microsoft-standard-WSL2 x86_64
- コンパイラ：gcc (Ubuntu 13.3.0-6ubuntu2~24.04.1) 13.3.0
- libc：glibc 2.39（Ubuntu 24.04）※バイナリは静的リンクのため実行時に libc へ依存しない

## ビルド方法
- ソース：`src/neon_sandbox_launcher.c`（単一ファイル、外部ライブラリ依存なし）
- 基本のビルド定義は `src/Makefile`（CFLAGS: `-O2 -Wall -Wextra -Werror -std=c11 -fstack-protector-strong -D_FORTIFY_SOURCE=2 -fPIE -fno-omit-frame-pointer`）。
- Phase 3 の配布バイナリは、これに `-static-pie` を加えて静的リンク PIE としてビルドしたもの（動的リンカを持たず、`ldd` は `statically linked` を返す）。

## バイナリの共有形式
- `build/neon-sandbox-launcher.b64.part-*` は配布バイナリを base64 化し、共有手段の都合で分割したもの。連結して復号すると元のバイナリとバイト単位で一致する。
- 復号後の SHA-256 は `004871df5623113644b94d58c19dfa8401dd744607e2ea441b32a3daaa0be1fa` で、`build/neon-sandbox-launcher.sha256` および `SHA256SUMS` の記載と一致する。
- 照合手順の例：`cat build/neon-sandbox-launcher.b64.part-* | base64 -d > neon-sandbox-launcher && sha256sum neon-sandbox-launcher`
