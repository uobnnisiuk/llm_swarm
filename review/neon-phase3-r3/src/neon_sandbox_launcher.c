/*
 * neon_sandbox_launcher.c
 *
 * Minimal, zero-external-dependency Linux namespace sandbox launcher.
 * Designed for Ubuntu with kernel.apparmor_restrict_unprivileged_userns=1
 * using a narrowly-scoped AppArmor profile on this binary only.
 *
 * Security properties:
 *  - Fail-closed: exits with code 77 (ERR_USERNS_EPERM) if uid_map fails with
 *    EPERM/EACCES. Never silently falls back to restricted-process mode.
 *  - User, Mount (pivot_root), PID, Network, IPC, UTS namespace isolation.
 *  - Minimal /dev (null/zero/full/random/urandom only; no GPU or block devs).
 *  - Read-only system bind mounts; only /tmp (tmpfs) and /workspace are writable.
 *  - Environment sanitization (clearenv).
 *  - Full capability drop + PR_SET_NO_NEW_PRIVS.
 *  - Landlock LSM (fail-closed, ABI v1+ required).
 *  - Seccomp-BPF filter blocking nested userns (unshare, setns, clone(CLONE_NEWUSER),
 *    clone3 -> ENOSYS), x32 ABI syscalls, new mount API (fsopen/fsmount/etc.),
 *    and high-risk kernel attack surface syscalls (io_uring, bpf, ptrace, etc.).
 *  - Session detachment (setsid) and closing inherited fds >= 3 before exec.
 *  - Fail-closed capability drop and Landlock LSM enforcement.
 */

#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/audit.h>
#include <linux/capability.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <poll.h>
#include <sched.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#if defined(__has_include)
#if __has_include(<linux/landlock.h>)
#include <linux/landlock.h>
#define HAVE_LANDLOCK_HEADER 1
#endif
#endif

#if defined(__x86_64__)
#define SECCOMP_AUDIT_ARCH AUDIT_ARCH_X86_64
#elif defined(__aarch64__)
#define SECCOMP_AUDIT_ARCH AUDIT_ARCH_AARCH64
#else
#error "Unsupported architecture: only x86_64 and aarch64 are supported"
#endif

#define EXIT_USERNS_EPERM 77
#define EXIT_USAGE 64
#define EXIT_SETUP_ERR 70

struct sandbox_config {
    const char *workdir;
    const char *tmpfs_size;
    int enable_seccomp;
    int enable_landlock;
    int cmd_argc;
    char **cmd_argv;
};

static void die_errno(const char *msg) {
    fprintf(stderr, "neon-sandbox-launcher: %s: %s\n", msg, strerror(errno));
    _exit(EXIT_SETUP_ERR);
}

static int join_path(char *out, size_t out_sz, const char *base, const char *rel) {
    size_t blen = strlen(base);
    size_t rlen = strlen(rel);
    int need_slash = (blen > 0 && base[blen - 1] != '/' && rel[0] != '/');
    if (blen + (size_t)need_slash + rlen + 1 > out_sz) {
        errno = ENAMETOOLONG;
        return -1;
    }
    memcpy(out, base, blen);
    size_t pos = blen;
    if (need_slash) {
        out[pos++] = '/';
    }
    memcpy(out + pos, rel, rlen);
    out[pos + rlen] = '\0';
    return 0;
}

static int write_all_file(const char *path, const char *data) {
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    size_t len = strlen(data);
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, data + off, len - off);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            int saved = errno;
            close(fd);
            errno = saved;
            return -1;
        }
        off += (size_t)n;
    }
    if (close(fd) < 0) {
        return -1;
    }
    return 0;
}

static int create_file_with_content(const char *path, mode_t mode, const char *data) {
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, mode);
    if (fd < 0) {
        return -1;
    }
    size_t len = strlen(data);
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, data + off, len - off);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            int saved = errno;
            close(fd);
            errno = saved;
            return -1;
        }
        off += (size_t)n;
    }
    if (close(fd) < 0) {
        return -1;
    }
    return 0;
}

static unsigned long statvfs_to_mount_flags(unsigned long f_flag) {
    unsigned long mflags = 0;
    if (f_flag & ST_NOSUID) mflags |= MS_NOSUID;
    if (f_flag & ST_NODEV) mflags |= MS_NODEV;
    if (f_flag & ST_NOEXEC) mflags |= MS_NOEXEC;
#ifdef ST_NOATIME
    if (f_flag & ST_NOATIME) mflags |= MS_NOATIME;
#endif
#ifdef ST_NODIRATIME
    if (f_flag & ST_NODIRATIME) mflags |= MS_NODIRATIME;
#endif
#ifdef ST_RELATIME
    if (f_flag & ST_RELATIME) mflags |= MS_RELATIME;
#endif
    return mflags;
}

static int remount_bind_ro(const char *target) {
    struct statvfs vfs;
    unsigned long locked = 0;
    if (statvfs(target, &vfs) == 0) {
        locked = statvfs_to_mount_flags(vfs.f_flag);
    }
    if (mount(NULL, target, NULL, locked | MS_BIND | MS_REMOUNT | MS_RDONLY, NULL) != 0) {
        return -1;
    }
    return 0;
}

static void mirror_sys_entry_ro(const char *new_root, const char *host_path, const char *rel_name) {
    struct stat st;
    if (lstat(host_path, &st) != 0) {
        if (errno == ENOENT) {
            return;
        }
        die_errno("lstat host system path");
    }

    char dst[PATH_MAX + 256];
    if (join_path(dst, sizeof(dst), new_root, rel_name) != 0) {
        die_errno("join_path system entry");
    }

    if (S_ISLNK(st.st_mode)) {
        char link_target[PATH_MAX];
        ssize_t n = readlink(host_path, link_target, sizeof(link_target) - 1);
        if (n < 0) {
            die_errno("readlink host system entry");
        }
        link_target[n] = '\0';
        if (symlink(link_target, dst) != 0) {
            die_errno("symlink system entry");
        }
        return;
    }

    if (S_ISDIR(st.st_mode)) {
        if (mkdir(dst, 0755) != 0 && errno != EEXIST) {
            die_errno("mkdir system entry");
        }
        if (mount(host_path, dst, NULL, MS_BIND | MS_REC, NULL) != 0) {
            die_errno("bind mount system dir");
        }
        if (remount_bind_ro(dst) != 0) {
            die_errno("remount system dir ro");
        }
    }
}

static void bind_optional_file_ro(const char *new_root, const char *host_path, const char *rel_dst) {
    struct stat st;
    if (stat(host_path, &st) != 0) {
        return;
    }
    if (!S_ISREG(st.st_mode)) {
        return;
    }
    char dst[PATH_MAX + 256];
    if (join_path(dst, sizeof(dst), new_root, rel_dst) != 0) {
        die_errno("join_path optional file");
    }
    int fd = open(dst, O_CREAT | O_RDONLY | O_CLOEXEC, 0444);
    if (fd < 0) {
        die_errno("create mount point for optional file");
    }
    close(fd);
    if (mount(host_path, dst, NULL, MS_BIND, NULL) != 0) {
        die_errno("bind mount optional file");
    }
    if (remount_bind_ro(dst) != 0) {
        die_errno("remount optional file ro");
    }
}

static void bind_dev_node(const char *new_root, const char *name) {
    char src[64];
    char dst[PATH_MAX + 256];
    snprintf(src, sizeof(src), "/dev/%s", name);

    struct stat st;
    if (stat(src, &st) != 0) {
        return;
    }
    char rel[64];
    snprintf(rel, sizeof(rel), "dev/%s", name);
    if (join_path(dst, sizeof(dst), new_root, rel) != 0) {
        die_errno("join_path dev node");
    }
    int fd = open(dst, O_CREAT | O_RDONLY | O_CLOEXEC, 0666);
    if (fd < 0) {
        die_errno("create dev mount point");
    }
    close(fd);
    if (mount(src, dst, NULL, MS_BIND, NULL) != 0) {
        die_errno("bind mount dev node");
    }
}

static void setup_user_namespace_maps(uid_t orig_uid, gid_t orig_gid, const char *stage_dir) {
    if (write_all_file("/proc/self/setgroups", "deny") != 0) {
        if (errno != ENOENT) {
            int saved = errno;
            if (saved == EPERM || saved == EACCES) {
                rmdir(stage_dir);
                fprintf(stderr,
                        "ERR_USERNS_EPERM: failed to write /proc/self/setgroups (%s). "
                        "Unprivileged userns is restricted; fail-closed.\n",
                        strerror(saved));
                _exit(EXIT_USERNS_EPERM);
            }
            rmdir(stage_dir);
            errno = saved;
            die_errno("write /proc/self/setgroups");
        }
    }

    char map_buf[128];
    snprintf(map_buf, sizeof(map_buf), "0 %u 1\n", (unsigned int)orig_uid);
    if (write_all_file("/proc/self/uid_map", map_buf) != 0) {
        int saved = errno;
        if (saved == EPERM || saved == EACCES) {
            rmdir(stage_dir);
            fprintf(stderr,
                    "ERR_USERNS_EPERM: failed to write /proc/self/uid_map (%s). "
                    "Unprivileged user namespaces are restricted on this host "
                    "(e.g. kernel.apparmor_restrict_unprivileged_userns=1). "
                    "Fail-closed: refusing to fall back to restricted-process mode.\n",
                    strerror(saved));
            _exit(EXIT_USERNS_EPERM);
        }
        rmdir(stage_dir);
        errno = saved;
        die_errno("write /proc/self/uid_map");
    }

    snprintf(map_buf, sizeof(map_buf), "0 %u 1\n", (unsigned int)orig_gid);
    if (write_all_file("/proc/self/gid_map", map_buf) != 0) {
        int saved = errno;
        if (saved == EPERM || saved == EACCES) {
            rmdir(stage_dir);
            fprintf(stderr,
                    "ERR_USERNS_EPERM: failed to write /proc/self/gid_map (%s). "
                    "Fail-closed: refusing to fall back to restricted-process mode.\n",
                    strerror(saved));
            _exit(EXIT_USERNS_EPERM);
        }
        rmdir(stage_dir);
        errno = saved;
        die_errno("write /proc/self/gid_map");
    }
}

static void setup_rootfs_and_pivot(const char *stage_dir, const struct sandbox_config *cfg) {
    if (mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL) != 0) {
        die_errno("mount / MS_PRIVATE");
    }

    if (mount("tmpfs", stage_dir, "tmpfs", MS_NOSUID | MS_NODEV, "size=16m,mode=0755") != 0) {
        die_errno("mount staging tmpfs");
    }

    const char *dirs[] = {"proc", "tmp", "dev", "etc", "workspace", "old_root"};
    char path[PATH_MAX + 256];
    for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); i++) {
        if (join_path(path, sizeof(path), stage_dir, dirs[i]) != 0) {
            die_errno("join_path dir");
        }
        mode_t mode = (strcmp(dirs[i], "tmp") == 0) ? 01777 : 0755;
        if (mkdir(path, mode) != 0) {
            die_errno("mkdir in new_root");
        }
    }

    /* Mount bounded tmpfs for /tmp */
    if (join_path(path, sizeof(path), stage_dir, "tmp") != 0) {
        die_errno("join_path tmp");
    }
    char tmp_opts[128];
    snprintf(tmp_opts, sizeof(tmp_opts), "size=%s,mode=1777", cfg->tmpfs_size);
    if (mount("tmpfs", path, "tmpfs", MS_NOSUID | MS_NODEV, tmp_opts) != 0) {
        die_errno("mount /tmp tmpfs");
    }

    /* Minimal /dev: only safe pseudo-devices, NO GPU / block devices */
    const char *dev_nodes[] = {"null", "zero", "full", "random", "urandom"};
    for (size_t i = 0; i < sizeof(dev_nodes) / sizeof(dev_nodes[0]); i++) {
        bind_dev_node(stage_dir, dev_nodes[i]);
    }
    const char *dev_links[][2] = {
        {"dev/fd", "/proc/self/fd"},
        {"dev/stdin", "/proc/self/fd/0"},
        {"dev/stdout", "/proc/self/fd/1"},
        {"dev/stderr", "/proc/self/fd/2"},
    };
    for (size_t i = 0; i < sizeof(dev_links) / sizeof(dev_links[0]); i++) {
        if (join_path(path, sizeof(path), stage_dir, dev_links[i][0]) != 0) {
            die_errno("join_path dev symlink");
        }
        if (symlink(dev_links[i][1], path) != 0) {
            die_errno("symlink in /dev");
        }
    }

    /* Read-only system directories / symlinks */
    mirror_sys_entry_ro(stage_dir, "/usr", "usr");
    mirror_sys_entry_ro(stage_dir, "/bin", "bin");
    mirror_sys_entry_ro(stage_dir, "/sbin", "sbin");
    mirror_sys_entry_ro(stage_dir, "/lib", "lib");
    mirror_sys_entry_ro(stage_dir, "/lib64", "lib64");

    /* Minimal /etc (no /etc/shadow, no host configs) */
    bind_optional_file_ro(stage_dir, "/etc/ld.so.cache", "etc/ld.so.cache");
    bind_optional_file_ro(stage_dir, "/etc/ld.so.conf", "etc/ld.so.conf");
    mirror_sys_entry_ro(stage_dir, "/etc/alternatives", "etc/alternatives");

    if (join_path(path, sizeof(path), stage_dir, "etc/passwd") == 0) {
        if (create_file_with_content(path, 0644, "sandbox:x:0:0:sandbox:/tmp:/bin/sh\n") != 0) {
            die_errno("create /etc/passwd");
        }
    }
    if (join_path(path, sizeof(path), stage_dir, "etc/group") == 0) {
        if (create_file_with_content(path, 0644, "sandbox:x:0:\n") != 0) {
            die_errno("create /etc/group");
        }
    }

    /* Bind-mount workspace if requested */
    if (cfg->workdir != NULL) {
        if (join_path(path, sizeof(path), stage_dir, "workspace") != 0) {
            die_errno("join_path workspace");
        }
        if (mount(cfg->workdir, path, NULL, MS_BIND | MS_REC, NULL) != 0) {
            die_errno("bind mount workdir");
        }
    }

    /* Mount fresh /proc for the new PID namespace */
    if (join_path(path, sizeof(path), stage_dir, "proc") != 0) {
        die_errno("join_path proc");
    }
    if (mount("proc", path, "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL) != 0) {
        die_errno("mount /proc");
    }

    /* pivot_root into isolated rootfs and detach host root */
    if (chdir(stage_dir) != 0) {
        die_errno("chdir stage_dir");
    }
    if (syscall(SYS_pivot_root, ".", "old_root") != 0) {
        die_errno("pivot_root");
    }
    if (chdir("/") != 0) {
        die_errno("chdir /");
    }
    if (umount2("/old_root", MNT_DETACH) != 0) {
        die_errno("umount2 /old_root");
    }
    if (rmdir("/old_root") != 0) {
        die_errno("rmdir /old_root");
    }

    /* Make rootfs mount itself read-only (submounts /tmp and /workspace stay rw) */
    if (remount_bind_ro("/") != 0) {
        /* Fallback: ignore if tmpfs root remount is restricted, Landlock still protects / */
    }

    if (cfg->workdir != NULL) {
        if (chdir("/workspace") != 0) {
            die_errno("chdir /workspace");
        }
    } else {
        if (chdir("/tmp") != 0) {
            die_errno("chdir /tmp");
        }
    }
}

static void drop_all_capabilities(void) {
    for (int cap = 0; cap <= 63; cap++) {
        if (prctl(PR_CAPBSET_DROP, cap, 0, 0, 0) != 0) {
            if (errno == EINVAL) {
                break;
            }
            die_errno("prctl(PR_CAPBSET_DROP)");
        }
    }

#ifdef PR_CAP_AMBIENT
    if (prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0) != 0) {
        if (errno != EINVAL) {
            die_errno("prctl(PR_CAP_AMBIENT_CLEAR_ALL)");
        }
    }
#endif

    struct __user_cap_header_struct hdr;
    struct __user_cap_data_struct data[2];
    memset(&hdr, 0, sizeof(hdr));
    memset(data, 0, sizeof(data));
    hdr.version = _LINUX_CAPABILITY_VERSION_3;
    hdr.pid = 0;
    if (syscall(SYS_capset, &hdr, data) != 0) {
        die_errno("capset drop all");
    }
}

static void close_inherited_fds(void) {
#ifdef __NR_close_range
    if (syscall(__NR_close_range, 3U, ~0U, 0U) == 0) {
        return;
    }
    if (errno != ENOSYS && errno != EINVAL) {
        die_errno("close_range");
    }
#endif
    /* Fallback for kernels without close_range: close via /proc/self/fd */
    DIR *dir = opendir("/proc/self/fd");
    if (dir != NULL) {
        int dir_fd = dirfd(dir);
        struct dirent *ent;
        while ((ent = readdir(dir)) != NULL) {
            if (ent->d_name[0] < '0' || ent->d_name[0] > '9') {
                continue;
            }
            char *end = NULL;
            long fd = strtol(ent->d_name, &end, 10);
            if (end != NULL && *end == '\0' && fd >= 3 && fd != dir_fd && fd <= INT_MAX) {
                close((int)fd);
            }
        }
        closedir(dir);
        return;
    }
    long max_fd = sysconf(_SC_OPEN_MAX);
    if (max_fd < 0 || max_fd > 65536) {
        max_fd = 65536;
    }
    for (int fd = 3; fd < (int)max_fd; fd++) {
        close(fd);
    }
}

#if defined(HAVE_LANDLOCK_HEADER) && defined(__NR_landlock_create_ruleset) && \
    defined(__NR_landlock_add_rule) && defined(__NR_landlock_restrict_self)

static void landlock_allow_path(int ruleset_fd, const char *path, uint64_t access_rights) {
    int fd = open(path, O_PATH | O_CLOEXEC);
    if (fd < 0) {
        if (errno == ENOENT) {
            return;
        }
        die_errno("landlock open path");
    }
    struct landlock_path_beneath_attr attr;
    memset(&attr, 0, sizeof(attr));
    attr.allowed_access = access_rights;
    attr.parent_fd = fd;
    if (syscall(__NR_landlock_add_rule, ruleset_fd, LANDLOCK_RULE_PATH_BENEATH, &attr, 0) != 0) {
        int saved = errno;
        close(fd);
        errno = saved;
        die_errno("landlock_add_rule");
    }
    close(fd);
}

static void apply_landlock(int has_workdir) {
    long abi = syscall(__NR_landlock_create_ruleset, NULL, 0, LANDLOCK_CREATE_RULESET_VERSION);
    if (abi < 1) {
        if (abi < 0) {
            die_errno("landlock unavailable (fail-closed)");
        }
        fprintf(stderr, "neon-sandbox-launcher: landlock ABI < 1 (fail-closed)\n");
        _exit(EXIT_SETUP_ERR);
    }

    uint64_t handled_fs =
        LANDLOCK_ACCESS_FS_EXECUTE |
        LANDLOCK_ACCESS_FS_WRITE_FILE |
        LANDLOCK_ACCESS_FS_READ_FILE |
        LANDLOCK_ACCESS_FS_READ_DIR |
        LANDLOCK_ACCESS_FS_REMOVE_DIR |
        LANDLOCK_ACCESS_FS_REMOVE_FILE |
        LANDLOCK_ACCESS_FS_MAKE_CHAR |
        LANDLOCK_ACCESS_FS_MAKE_DIR |
        LANDLOCK_ACCESS_FS_MAKE_REG |
        LANDLOCK_ACCESS_FS_MAKE_SOCK |
        LANDLOCK_ACCESS_FS_MAKE_FIFO |
        LANDLOCK_ACCESS_FS_MAKE_BLOCK |
        LANDLOCK_ACCESS_FS_MAKE_SYM;

    struct landlock_ruleset_attr ruleset_attr;
    memset(&ruleset_attr, 0, sizeof(ruleset_attr));
    ruleset_attr.handled_access_fs = handled_fs;

    int ruleset_fd = (int)syscall(__NR_landlock_create_ruleset, &ruleset_attr, sizeof(ruleset_attr), 0);
    if (ruleset_fd < 0) {
        die_errno("landlock_create_ruleset");
    }

    uint64_t ro_exec =
        LANDLOCK_ACCESS_FS_EXECUTE |
        LANDLOCK_ACCESS_FS_READ_FILE |
        LANDLOCK_ACCESS_FS_READ_DIR;

    uint64_t rw_dev =
        LANDLOCK_ACCESS_FS_READ_FILE |
        LANDLOCK_ACCESS_FS_WRITE_FILE |
        LANDLOCK_ACCESS_FS_READ_DIR;

    uint64_t rw_full = handled_fs;

    landlock_allow_path(ruleset_fd, "/usr", ro_exec);
    landlock_allow_path(ruleset_fd, "/bin", ro_exec);
    landlock_allow_path(ruleset_fd, "/sbin", ro_exec);
    landlock_allow_path(ruleset_fd, "/lib", ro_exec);
    landlock_allow_path(ruleset_fd, "/lib64", ro_exec);
    landlock_allow_path(ruleset_fd, "/etc", ro_exec);
    landlock_allow_path(ruleset_fd, "/proc", ro_exec);
    landlock_allow_path(ruleset_fd, "/dev", rw_dev);
    landlock_allow_path(ruleset_fd, "/tmp", rw_full);
    if (has_workdir) {
        landlock_allow_path(ruleset_fd, "/workspace", rw_full);
    }

    if (syscall(__NR_landlock_restrict_self, ruleset_fd, 0) != 0) {
        int saved = errno;
        close(ruleset_fd);
        errno = saved;
        die_errno("landlock_restrict_self");
    }
    close(ruleset_fd);
}
#else
#error "Landlock kernel headers and syscall numbers are required for fail-closed build"
#endif

static void apply_seccomp_filter(void) {
    struct sock_filter filter[256];
    size_t n = 0;

    #define EMIT(stmt) do { \
        if (n >= sizeof(filter) / sizeof(filter[0])) { \
            fprintf(stderr, "neon-sandbox-launcher: seccomp filter overflow\n"); \
            _exit(EXIT_SETUP_ERR); \
        } \
        filter[n++] = (stmt); \
    } while (0)
    #define DENY_SYSCALL_ERRNO(nr, err) do { \
        EMIT((struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)(nr), 0, 1)); \
        EMIT((struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | ((err) & SECCOMP_RET_DATA))); \
    } while (0)
    #define DENY_SYSCALL(nr) DENY_SYSCALL_ERRNO((nr), EPERM)

    /* Verify architecture */
    EMIT((struct sock_filter)BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, arch)));
    EMIT((struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SECCOMP_AUDIT_ARCH, 1, 0));
    EMIT((struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL));

    /* Load syscall number */
    EMIT((struct sock_filter)BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, nr)));

#ifdef __x86_64__
    /* Reject x32 ABI syscalls (bit 30 set: nr >= 0x40000000) */
    EMIT((struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JGE | BPF_K, 0x40000000U, 0, 1));
    EMIT((struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL));
#endif

    /* Block clone(CLONE_NEWUSER) specifically while allowing normal fork/threads */
#ifdef __NR_clone
    EMIT((struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)__NR_clone, 0, 4));
    EMIT((struct sock_filter)BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, args[0])));
    EMIT((struct sock_filter)BPF_STMT(BPF_ALU | BPF_AND | BPF_K, (uint32_t)CLONE_NEWUSER));
    EMIT((struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0, 1, 0));
    EMIT((struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (EPERM & SECCOMP_RET_DATA)));
    /* Reload syscall number after clone check */
    EMIT((struct sock_filter)BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, nr)));
#endif

    /* Block clone3 with ENOSYS so glibc cleanly falls back to clone() (which blocks CLONE_NEWUSER) */
#ifdef __NR_clone3
    DENY_SYSCALL_ERRNO(__NR_clone3, ENOSYS);
#else
    DENY_SYSCALL_ERRNO(435, ENOSYS);
#endif

    /* Block nested namespaces and mount manipulation (legacy + new mount API) */
#ifdef __NR_unshare
    DENY_SYSCALL(__NR_unshare);
#endif
#ifdef __NR_setns
    DENY_SYSCALL(__NR_setns);
#endif
#ifdef __NR_mount
    DENY_SYSCALL(__NR_mount);
#endif
#ifdef __NR_umount2
    DENY_SYSCALL(__NR_umount2);
#endif
#ifdef __NR_pivot_root
    DENY_SYSCALL(__NR_pivot_root);
#endif
#ifdef __NR_chroot
    DENY_SYSCALL(__NR_chroot);
#endif
#ifdef __NR_open_tree
    DENY_SYSCALL(__NR_open_tree);
#endif
#ifdef __NR_move_mount
    DENY_SYSCALL(__NR_move_mount);
#endif
#ifdef __NR_fsopen
    DENY_SYSCALL(__NR_fsopen);
#endif
#ifdef __NR_fsconfig
    DENY_SYSCALL(__NR_fsconfig);
#endif
#ifdef __NR_fsmount
    DENY_SYSCALL(__NR_fsmount);
#endif
#ifdef __NR_fspick
    DENY_SYSCALL(__NR_fspick);
#endif
#ifdef __NR_mount_setattr
    DENY_SYSCALL(__NR_mount_setattr);
#endif

    /* Block high-risk kernel attack surface syscalls */
#ifdef __NR_ptrace
    DENY_SYSCALL(__NR_ptrace);
#endif
#ifdef __NR_process_vm_readv
    DENY_SYSCALL(__NR_process_vm_readv);
#endif
#ifdef __NR_process_vm_writev
    DENY_SYSCALL(__NR_process_vm_writev);
#endif
#ifdef __NR_bpf
    DENY_SYSCALL(__NR_bpf);
#endif
#ifdef __NR_io_uring_setup
    DENY_SYSCALL(__NR_io_uring_setup);
#endif
#ifdef __NR_io_uring_enter
    DENY_SYSCALL(__NR_io_uring_enter);
#endif
#ifdef __NR_io_uring_register
    DENY_SYSCALL(__NR_io_uring_register);
#endif
#ifdef __NR_userfaultfd
    DENY_SYSCALL(__NR_userfaultfd);
#endif
#ifdef __NR_keyctl
    DENY_SYSCALL(__NR_keyctl);
#endif
#ifdef __NR_add_key
    DENY_SYSCALL(__NR_add_key);
#endif
#ifdef __NR_request_key
    DENY_SYSCALL(__NR_request_key);
#endif
#ifdef __NR_perf_event_open
    DENY_SYSCALL(__NR_perf_event_open);
#endif
#ifdef __NR_kexec_load
    DENY_SYSCALL(__NR_kexec_load);
#endif
#ifdef __NR_kexec_file_load
    DENY_SYSCALL(__NR_kexec_file_load);
#endif
#ifdef __NR_init_module
    DENY_SYSCALL(__NR_init_module);
#endif
#ifdef __NR_finit_module
    DENY_SYSCALL(__NR_finit_module);
#endif
#ifdef __NR_delete_module
    DENY_SYSCALL(__NR_delete_module);
#endif
#ifdef __NR_reboot
    DENY_SYSCALL(__NR_reboot);
#endif
#ifdef __NR_swapon
    DENY_SYSCALL(__NR_swapon);
#endif
#ifdef __NR_swapoff
    DENY_SYSCALL(__NR_swapoff);
#endif
#ifdef __NR_open_by_handle_at
    DENY_SYSCALL(__NR_open_by_handle_at);
#endif
#ifdef __NR_name_to_handle_at
    DENY_SYSCALL(__NR_name_to_handle_at);
#endif

    /* Default allow for remaining standard syscalls */
    EMIT((struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW));

    #undef DENY_SYSCALL
    #undef DENY_SYSCALL_ERRNO
    #undef EMIT

    struct sock_fprog prog;
    prog.len = (unsigned short)n;
    prog.filter = filter;

    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog) != 0) {
        die_errno("prctl(PR_SET_SECCOMP)");
    }
}

static void usage(const char *argv0) {
#ifdef NEON_SANDBOX_ALLOW_DIAGNOSTIC_FLAGS
    fprintf(stderr,
            "Usage: %s [--workdir <dir>] [--tmpfs-size <size>] [--no-seccomp] [--no-landlock] -- <cmd> [args...]\n",
            argv0);
#else
    fprintf(stderr,
            "Usage: %s [--workdir <dir>] [--tmpfs-size <size>] -- <cmd> [args...]\n",
            argv0);
#endif
    exit(EXIT_USAGE);
}

int main(int argc, char **argv) {
    struct sandbox_config cfg;
    cfg.workdir = NULL;
    cfg.tmpfs_size = "64m";
    cfg.enable_seccomp = 1;
    cfg.enable_landlock = 1;
    cfg.cmd_argc = 0;
    cfg.cmd_argv = NULL;

    int i = 1;
    while (i < argc) {
        if (strcmp(argv[i], "--") == 0) {
            i++;
            break;
        } else if (strcmp(argv[i], "--workdir") == 0 && i + 1 < argc) {
            cfg.workdir = argv[++i];
        } else if (strcmp(argv[i], "--tmpfs-size") == 0 && i + 1 < argc) {
            cfg.tmpfs_size = argv[++i];
#ifdef NEON_SANDBOX_ALLOW_DIAGNOSTIC_FLAGS
        } else if (strcmp(argv[i], "--no-seccomp") == 0) {
            cfg.enable_seccomp = 0;
            fprintf(stderr, "WARNING: --no-seccomp is for diagnostics only\n");
        } else if (strcmp(argv[i], "--no-landlock") == 0) {
            cfg.enable_landlock = 0;
            fprintf(stderr, "WARNING: --no-landlock is for diagnostics only\n");
#endif
        } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
            usage(argv[0]);
        } else {
            usage(argv[0]);
        }
        i++;
    }

    if (i >= argc) {
        usage(argv[0]);
    }
    cfg.cmd_argc = argc - i;
    cfg.cmd_argv = &argv[i];

    char resolved_workdir[PATH_MAX];
    if (cfg.workdir != NULL) {
        if (realpath(cfg.workdir, resolved_workdir) == NULL) {
            die_errno("realpath workdir");
        }
        cfg.workdir = resolved_workdir;
    }

    /* Sanitize environment before entering sandbox */
    if (clearenv() != 0) {
        die_errno("clearenv");
    }
    setenv("PATH", "/usr/local/bin:/usr/bin:/bin", 1);
    setenv("HOME", "/tmp", 1);
    setenv("TERM", "dumb", 1);
    setenv("LANG", "C", 1);

    uid_t orig_uid = geteuid();
    gid_t orig_gid = getegid();

    char stage_dir[] = "/tmp/neon-sandbox-XXXXXX";
    if (mkdtemp(stage_dir) == NULL) {
        die_errno("mkdtemp stage_dir");
    }

    /* Unshare CLONE_NEWNS in the child after fork() so the parent stays in the
     * host mount namespace and can cleanly rmdir(stage_dir) after pivot_root. */
    int ns_flags = CLONE_NEWUSER | CLONE_NEWPID |
                   CLONE_NEWNET | CLONE_NEWIPC | CLONE_NEWUTS;
    if (unshare(ns_flags) != 0) {
        int saved = errno;
        rmdir(stage_dir);
        if (saved == EPERM || saved == EACCES) {
            fprintf(stderr,
                    "ERR_USERNS_EPERM: unshare failed (%s). "
                    "Fail-closed: refusing to fall back to restricted-process mode.\n",
                    strerror(saved));
            return EXIT_USERNS_EPERM;
        }
        errno = saved;
        die_errno("unshare");
    }

    setup_user_namespace_maps(orig_uid, orig_gid, stage_dir);

    int p2c[2] = {-1, -1};
    int c2p[2] = {-1, -1};
    if (pipe2(p2c, O_CLOEXEC) != 0 || pipe2(c2p, O_CLOEXEC) != 0) {
        int saved = errno;
        if (p2c[0] >= 0) close(p2c[0]);
        if (p2c[1] >= 0) close(p2c[1]);
        if (c2p[0] >= 0) close(c2p[0]);
        if (c2p[1] >= 0) close(c2p[1]);
        rmdir(stage_dir);
        errno = saved;
        die_errno("pipe2");
    }

    pid_t pid = fork();
    if (pid < 0) {
        int saved = errno;
        close(p2c[0]);
        close(p2c[1]);
        close(c2p[0]);
        close(c2p[1]);
        rmdir(stage_dir);
        errno = saved;
        die_errno("fork");
    }

    if (pid == 0) {
        /* Child runs as PID 1 inside the new PID namespace */
        close(p2c[1]);
        close(c2p[0]);

        /* Ensure sandbox PID 1 (and therefore entire PID namespace) dies on parent SIGKILL */
        if (prctl(PR_SET_PDEATHSIG, SIGKILL, 0, 0, 0) != 0) {
            die_errno("prctl(PR_SET_PDEATHSIG)");
        }
        struct pollfd pfd;
        pfd.fd = p2c[0];
        pfd.events = POLLIN;
        pfd.revents = 0;
        if (poll(&pfd, 1, 0) > 0 && (pfd.revents & (POLLHUP | POLLERR))) {
            _exit(EXIT_SETUP_ERR);
        }
        close(p2c[0]);

        /* Detach from caller's controlling terminal / session */
        if (setsid() < 0) {
            die_errno("setsid");
        }

        const char *host = "neon-sandbox";
        if (sethostname(host, strlen(host)) != 0) {
            die_errno("sethostname");
        }

        if (unshare(CLONE_NEWNS) != 0) {
            die_errno("unshare(CLONE_NEWNS)");
        }

        setup_rootfs_and_pivot(stage_dir, &cfg);

        /* Notify parent that pivot_root completed so stage_dir can be removed immediately */
        char ready = 'R';
        while (write(c2p[1], &ready, 1) < 0 && errno == EINTR) {
        }
        close(c2p[1]);

        /* Close all inherited file descriptors >= 3 before dropping privileges / exec */
        close_inherited_fds();

        if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
            die_errno("prctl(PR_SET_NO_NEW_PRIVS)");
        }

        drop_all_capabilities();

        if (cfg.enable_landlock) {
            apply_landlock(cfg.workdir != NULL);
        }

        if (cfg.enable_seccomp) {
            apply_seccomp_filter();
        }

        execvp(cfg.cmd_argv[0], cfg.cmd_argv);
        fprintf(stderr, "neon-sandbox-launcher: execvp(%s): %s\n",
                cfg.cmd_argv[0], strerror(errno));
        _exit(127);
    }

    /* Parent waits for pivot_root completion and removes empty host staging dir early */
    close(p2c[0]);
    close(c2p[1]);
    char ready_ack = 0;
    while (read(c2p[0], &ready_ack, 1) < 0 && errno == EINTR) {
    }
    close(c2p[0]);
    rmdir(stage_dir);

    /* Wait for sandbox PID 1 (keep p2c[1] open until child exits) */
    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            close(p2c[1]);
            die_errno("waitpid");
        }
    }

    close(p2c[1]);

    if (WIFEXITED(status)) {
        return WEXITSTATUS(status);
    }
    if (WIFSIGNALED(status)) {
        return 128 + WTERMSIG(status);
    }
    return EXIT_SETUP_ERR;
}
