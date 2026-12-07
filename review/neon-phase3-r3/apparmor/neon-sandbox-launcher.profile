# AppArmor profile for neon-sandbox-launcher (Ubuntu 24.04 / 26.04 / AppArmor 4.0+)
#
# STATUS: APPROVAL REQUIRED — DO NOT INSTALL WITHOUT OWNER APPROVAL.
# Target path on EVO-X3: /etc/apparmor.d/neon-sandbox-launcher
#
# Design (SWARM-ADV-13 mitigation):
# - Keeps kernel.apparmor_restrict_unprivileged_userns=1 enabled host-wide.
# - Confines /usr/local/libexec/neon-sandbox/neon-sandbox-launcher so ONLY the
#   launcher binary itself holds `userns,` and namespace setup permissions.
# - On execve() of any sandboxed command, unconditionally stacks the restricted
#   child profile `neon-sandbox-launcher//sandbox` (`pix /** -> &neon-sandbox-launcher//sandbox`).
#   Profile stacking (`&`) is compatible with PR_SET_NO_NEW_PRIVS because it
#   strictly intersects (narrows) permissions.
# - The stacked `sandbox` child profile explicitly denies `userns`, `capability`,
#   `change_profile`, `mount`, `umount`, and `pivot_root`, and propagates itself
#   on all further execs (`pix /** -> &neon-sandbox-launcher//sandbox`), so no
#   child or grandchild process can inherit `userns,` permission or regain
#   capabilities even if seccomp were ever bypassed.

abi <abi/4.0>,
include <tunables/global>

profile neon-sandbox-launcher /usr/local/libexec/neon-sandbox/neon-sandbox-launcher flags=(attach_disconnected) {
  allow userns,
  allow capability,
  allow mount,
  allow umount,
  allow pivot_root,
  allow network,
  allow signal,
  allow dbus,
  allow file rwlkm /{,**},
  allow unix,
  allow mqueue,
  allow ptrace,

  # Stack restricted child profile on every exec (compatible with PR_SET_NO_NEW_PRIVS)
  allow pix /** -> &neon-sandbox-launcher//sandbox,

  profile sandbox flags=(attach_disconnected) {
    audit deny userns,
    audit deny capability,
    audit deny change_profile,
    audit deny mount,
    audit deny umount,
    audit deny pivot_root,

    allow network,
    allow signal,
    allow dbus,
    allow file rwlkm /{,**},
    allow unix,
    allow mqueue,
    allow ptrace,

    # Keep all descendants stacked under the restricted sandbox profile
    allow pix /** -> &neon-sandbox-launcher//sandbox,
  }

  include if exists <local/neon-sandbox-launcher>
}
