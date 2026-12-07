# AppArmor profile for neon-sandbox-launcher (Ubuntu 24.04 / AppArmor 4.0+)
#
# STATUS: APPROVAL REQUIRED — DO NOT INSTALL WITHOUT OWNER APPROVAL.
# Target path on EVO-X3: /etc/apparmor.d/neon-sandbox-launcher
#
# Design:
# - Keeps kernel.apparmor_restrict_unprivileged_userns=1 enabled host-wide.
# - Grants `userns,` ONLY to the root-owned, non-setuid binary at
#   /usr/local/libexec/neon-sandbox/neon-sandbox-launcher.
# - The launcher itself enforces pivot_root, minimal /dev, network/PID/IPC/UTS
#   isolation, full capability drop, PR_SET_NO_NEW_PRIVS, Landlock, and
#   Seccomp-BPF (blocking nested unshare/setns/clone(CLONE_NEWUSER)).

abi <abi/4.0>,
include <tunables/global>

profile neon-sandbox-launcher /usr/local/libexec/neon-sandbox/neon-sandbox-launcher flags=(unconfined) {
  userns,

  include if exists <local/neon-sandbox-launcher>
}
