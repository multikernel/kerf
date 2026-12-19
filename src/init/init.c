/*
 * Copyright 2026 Multikernel Technologies, Inc.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 *
 * Minimal init process for spawn kernel.
 *
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <termios.h>
#include <unistd.h>

#include "lockdown.h"
#include "proto.h"
#include "session.h"

#define CMDLINE_PATH "/proc/cmdline"
#define ENTRYPOINT_KEY "kerf.entrypoint="
#define CONSOLE_KEY "console="
#define CHAIN_KEY "kerf.init="
#define PIN_DIR "/.kerf-lockdown"
#define MAX_CMDLINE_LEN 4096
#define MAX_ENTRYPOINT_LEN 4096
#define MAX_CONSOLE_LEN 64
#define MAX_CHAIN_LEN 256
#define MAX_ARGS 64

static pid_t child_pid = -1;
static char console_device[MAX_CONSOLE_LEN];

static void log_msg(const char *msg)
{
    int fd = open("/dev/kmsg", O_WRONLY);
    if (fd >= 0) {
        write(fd, "kerf-init: ", 11);
        write(fd, msg, strlen(msg));
        write(fd, "\n", 1);
        close(fd);
    }
}

static void log_error(const char *msg)
{
    char buf[256];
    snprintf(buf, sizeof(buf), "ERROR: %s: %s", msg, strerror(errno));
    log_msg(buf);
}

static int do_mount(const char *source, const char *target,
                    const char *fstype, unsigned long flags)
{
    if (mount(source, target, fstype, flags, NULL) < 0) {
        if (errno != EBUSY) {
            log_error(target);
            return -1;
        }
    }
    return 0;
}

static int do_mkdir(const char *path, mode_t mode)
{
    if (mkdir(path, mode) < 0) {
        if (errno != EEXIST) {
            log_error(path);
            return -1;
        }
    }
    return 0;
}

static int mount_filesystems(void)
{
    /* An initramfs may come without them; a read-only root just refuses */
    mkdir("/proc", 0555);
    mkdir("/sys", 0555);
    mkdir("/dev", 0755);

    if (do_mount("proc", "/proc", "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC) < 0)
        return -1;

    if (do_mount("sysfs", "/sys", "sysfs", MS_NOSUID | MS_NODEV | MS_NOEXEC) < 0)
        return -1;

    /* Mount devtmpfs to populate /dev with kernel device nodes */
    if (do_mount("devtmpfs", "/dev", "devtmpfs", MS_NOSUID) < 0)
        return -1;

    if (do_mkdir("/dev/pts", 0755) < 0)
        return -1;

    if (do_mount("devpts", "/dev/pts", "devpts", MS_NOSUID | MS_NOEXEC) < 0)
        return -1;

    /* Only a lockdown request needs it, and that reports it missing */
    mount("securityfs", "/sys/kernel/security", "securityfs",
          MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL);

    return 0;
}

static int read_cmdline(char *cmdline, size_t size)
{
    int fd = open(CMDLINE_PATH, O_RDONLY);
    if (fd < 0) {
        log_error("open " CMDLINE_PATH);
        return -1;
    }

    ssize_t n = read(fd, cmdline, size - 1);
    close(fd);

    if (n < 0) {
        log_error("read " CMDLINE_PATH);
        return -1;
    }

    cmdline[n] = '\0';
    return 0;
}

static int read_entrypoint(char *buf, size_t bufsize)
{
    char cmdline[MAX_CMDLINE_LEN];

    if (read_cmdline(cmdline, sizeof(cmdline)) < 0)
        return -1;

    /* Find kerf.entrypoint= in cmdline */
    char *start = strstr(cmdline, ENTRYPOINT_KEY);
    if (!start) {
        log_msg("kerf.entrypoint= not found in cmdline");
        return -1;
    }

    start += strlen(ENTRYPOINT_KEY);

    char *end;
    if (*start == '"') {
        /* Quoted value: find closing quote */
        start++;  /* Skip opening quote */
        end = strchr(start, '"');
        if (!end) {
            log_msg("unterminated quote in kerf.entrypoint");
            return -1;
        }
    } else {
        /* Unquoted value: find space or end of string */
        end = start;
        while (*end && *end != ' ' && *end != '\n')
            end++;
    }

    size_t len = end - start;
    if (len == 0) {
        log_msg("empty kerf.entrypoint value");
        return -1;
    }

    if (len >= bufsize) {
        log_msg("kerf.entrypoint value too long");
        return -1;
    }

    memcpy(buf, start, len);
    buf[len] = '\0';

    return 0;
}

/*
 * The init kerf load found this spawn's initramfs set to run, when it put
 * kerf-init in front of it. Returns 1 with the path, 0 without one, -1 if
 * it is unusable.
 */
static int read_chain(const char *cmdline, char *buf, size_t bufsize)
{
    size_t key_len = strlen(CHAIN_KEY);

    for (const char *word = cmdline; (word = strstr(word, CHAIN_KEY)); word += key_len) {
        const char *value = word + key_len;
        size_t len = strcspn(value, " \t\n");

        if (word != cmdline && word[-1] != ' ' && word[-1] != '\t')
            continue;
        if (!len || len >= bufsize)
            return -1;
        memcpy(buf, value, len);
        buf[len] = '\0';
        return 1;
    }
    return 0;
}

static int chain_init(char *path, char *argv[])
{
    int kmsg = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);

    /* The other init starts on the bare tree it would have found; /dev
     * lazily, as the standard descriptors may be open on it */
    umount("/dev/pts");
    umount2("/dev", MNT_DETACH);
    umount("/sys/kernel/security");
    umount("/sys");
    umount("/proc");

    argv[0] = path;
    execv(path, argv);
    dprintf(kmsg, "kerf-init: ERROR: %s: %s\n", path, strerror(errno));
    return 1;
}

static int read_console(char *buf, size_t bufsize)
{
    char cmdline[MAX_CMDLINE_LEN];
    int fd = open(CMDLINE_PATH, O_RDONLY);
    if (fd < 0)
        return -1;

    ssize_t n = read(fd, cmdline, sizeof(cmdline) - 1);
    close(fd);

    if (n < 0)
        return -1;

    cmdline[n] = '\0';

    /* Find console= in cmdline */
    char *start = strstr(cmdline, CONSOLE_KEY);
    if (!start)
        return -1;

    start += strlen(CONSOLE_KEY);

    /* Find the end of the value (space, comma, or end of string) */
    char *end = start;
    while (*end && *end != ' ' && *end != ',' && *end != '\n')
        end++;

    size_t len = end - start;
    if (len == 0 || len >= bufsize)
        return -1;

    /* Build /dev/<console> path */
    if (len + 5 >= bufsize)  /* "/dev/" is 5 chars */
        return -1;

    snprintf(buf, bufsize, "/dev/%.*s", (int)len, start);

    return 0;
}

static void setup_console(const char *tty)
{
    int fd;
    struct termios term;

    /* Create new session (detach from current terminal) */
    setsid();

    /* Open the TTY */
    fd = open(tty, O_RDWR | O_NOCTTY);
    if (fd < 0) {
        log_error(tty);
        return;
    }

    /* Make it the controlling terminal */
    ioctl(fd, TIOCSCTTY, 1);

    /* Set up termios */
    if (tcgetattr(fd, &term) == 0) {
        term.c_iflag = ICRNL | IXON;
        term.c_oflag = OPOST | ONLCR;
        term.c_cflag = B115200 | CS8 | CREAD | HUPCL | CLOCAL;
        term.c_lflag = ISIG | ICANON | ECHO | ECHOE | ECHOK;
        tcsetattr(fd, TCSANOW, &term);
    }

    /* Redirect stdin/stdout/stderr */
    dup2(fd, STDIN_FILENO);
    dup2(fd, STDOUT_FILENO);
    dup2(fd, STDERR_FILENO);
    if (fd > STDERR_FILENO)
        close(fd);
}

static int parse_args(char *cmdline, char **argv, int max_args)
{
    int argc = 0;
    char *p = cmdline;
    int in_quote = 0;
    char quote_char = 0;

    while (*p && argc < max_args - 1) {
        /* Skip whitespace */
        while (*p == ' ' || *p == '\t')
            p++;

        if (*p == '\0')
            break;

        argv[argc++] = p;

        /* Find end of argument */
        while (*p) {
            if (!in_quote) {
                if (*p == '"' || *p == '\'') {
                    in_quote = 1;
                    quote_char = *p;
                    memmove(p, p + 1, strlen(p));
                    continue;
                }
                if (*p == ' ' || *p == '\t') {
                    *p++ = '\0';
                    break;
                }
            } else {
                if (*p == quote_char) {
                    in_quote = 0;
                    memmove(p, p + 1, strlen(p));
                    continue;
                }
            }
            p++;
        }
    }

    argv[argc] = NULL;
    return argc;
}

/* musl ships no <linux/vm_sockets.h>; these mirror the kernel uapi. */
#define SO_VM_SOCKETS_TRANSPORT     9
#define VSOCK_TRANSPORT_MULTIKERNEL 1
#define VMADDR_CID_ANY              0xffffffffU
#define HOST_CID                    0

struct sockaddr_vm {
    sa_family_t svm_family;
    unsigned short svm_reserved1;
    unsigned int svm_port;
    unsigned int svm_cid;
    unsigned char svm_flags;
    unsigned char svm_zero[3];
};

static int setup_signalfd(void)
{
    sigset_t mask;

    sigemptyset(&mask);
    sigaddset(&mask, SIGCHLD);
    sigaddset(&mask, SIGTERM);
    sigaddset(&mask, SIGINT);
    sigaddset(&mask, SIGHUP);
    sigaddset(&mask, SIGUSR2);
    sigprocmask(SIG_BLOCK, &mask, NULL);
    return signalfd(-1, &mask, SFD_CLOEXEC | SFD_NONBLOCK);
}

/*
 * The spawn exists to run the entrypoint. Once that is gone, halting is
 * what tells the host and returns the CPUs; idling would hold them forever.
 */
static void power_off(void)
{
    log_msg("entrypoint is gone, powering off");
    sync();
    reboot(RB_POWER_OFF);
    log_error("reboot");
}

static void reap_children(void)
{
    int entrypoint_exited = 0;
    int status;
    pid_t pid;

    while ((pid = waitpid(-1, &status, WNOHANG)) > 0) {
        if (pid == child_pid) {
            char msg[64];
            int code = WIFSIGNALED(status) ? 128 + WTERMSIG(status) : WEXITSTATUS(status);

            snprintf(msg, sizeof(msg), "child exited with status %d", code);
            log_msg(msg);
            child_pid = -1;
            entrypoint_exited = 1;
        }
    }

    if (entrypoint_exited)
        power_off();
}

/*
 * Busybox poweroff asks PID 1 with SIGUSR2, and the spawn kernel runs
 * poweroff when its host shuts it down. The entrypoint gets the chance
 * to stop; its exit powers off.
 */
static void stop_entrypoint(void)
{
    if (child_pid > 0)
        kill(child_pid, SIGTERM);
    else
        power_off();
}

static void handle_signals(int sfd)
{
    struct signalfd_siginfo si;

    while (read(sfd, &si, sizeof(si)) == sizeof(si)) {
        if (si.ssi_signo == SIGCHLD)
            reap_children();
        else if (si.ssi_signo == SIGUSR2)
            stop_entrypoint();
        else if (child_pid > 0)
            kill(child_pid, si.ssi_signo);
    }
}

static int open_listener(void)
{
    struct sockaddr_vm addr = {
        .svm_family = AF_VSOCK,
        .svm_port = KERF_AGENT_PORT,
        .svm_cid = VMADDR_CID_ANY,
    };
    int transport = VSOCK_TRANSPORT_MULTIKERNEL;
    int fd = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);

    if (fd < 0) {
        log_error("exec listener socket");
        return -1;
    }
    if (setsockopt(fd, AF_VSOCK, SO_VM_SOCKETS_TRANSPORT, &transport, sizeof(transport)) < 0 ||
        bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0 ||
        listen(fd, 16) < 0) {
        log_error("exec listener");
        close(fd);
        return -1;
    }
    return fd;
}

static void accept_session(int lfd, int sfd)
{
    struct sockaddr_vm peer;
    socklen_t len = sizeof(peer);
    int fd = accept4(lfd, (struct sockaddr *)&peer, &len, SOCK_CLOEXEC);
    pid_t pid;

    if (fd < 0)
        return;

    /* Ports up to 1023 need CAP_NET_BIND_SERVICE, so this admits host root only. */
    if (peer.svm_cid != HOST_CID || peer.svm_port > KERF_AGENT_PORT) {
        char msg[96];

        snprintf(msg, sizeof(msg), "rejected exec from cid %u port %u",
                 peer.svm_cid, peer.svm_port);
        log_msg(msg);
        close(fd);
        return;
    }

    pid = fork();
    if (pid == 0) {
        close(lfd);
        close(sfd);
        session_run(fd);
    }
    if (pid < 0)
        log_error("fork exec session");
    close(fd);
}

/* Pipes and sockets must not land on 0-2 if the kernel gave PID 1 no console. */
static void ensure_std_fds(void)
{
    int fd;

    do {
        fd = open("/dev/null", O_RDWR);
    } while (fd >= 0 && fd <= STDERR_FILENO);
    if (fd > STDERR_FILENO)
        close(fd);
}

int main(int argc, char *argv[])
{
    (void)argc;

    char entrypoint[MAX_ENTRYPOINT_LEN];
    char cmdline[MAX_CMDLINE_LEN];
    char chain[MAX_CHAIN_LEN];
    char *ep_argv[MAX_ARGS];
    int chained;

    /* Nothing an initrd or loader left open may reach the workload */
    syscall(SYS_close_range, 3U, ~0U, 0U);

    if (mount_filesystems() < 0) {
        log_msg("failed to mount filesystems");
        return 1;
    }

    ensure_std_fds();

    if (read_cmdline(cmdline, sizeof(cmdline)) < 0)
        return 1;
    chained = read_chain(cmdline, chain, sizeof(chain));
    if (chained < 0) {
        log_msg("unusable " CHAIN_KEY " in cmdline");
        return 1;
    }

    /* Before the entrypoint and before any exec session can start */
    if (lockdown_setup(cmdline, chained ? PIN_DIR : NULL, log_msg) < 0) {
        log_msg("failed to set up lockdown");
        return 1;
    }

    if (chained) {
        char msg[MAX_CHAIN_LEN + 32];

        snprintf(msg, sizeof(msg), "handing over to %s", chain);
        log_msg(msg);
        return chain_init(chain, argv);
    }

    if (read_entrypoint(entrypoint, sizeof(entrypoint)) < 0) {
        log_msg("failed to read entrypoint");
        return 1;
    }

    {
        char msg[256];
        snprintf(msg, sizeof(msg), "entrypoint: '%.200s'", entrypoint);
        log_msg(msg);
    }

    /* Read console device (optional) */
    if (read_console(console_device, sizeof(console_device)) == 0) {
        char msg[128];
        snprintf(msg, sizeof(msg), "console: %s", console_device);
        log_msg(msg);
    } else {
        console_device[0] = '\0';
    }

    int ep_argc = parse_args(entrypoint, ep_argv, MAX_ARGS);
    if (ep_argc == 0) {
        log_msg("no entrypoint arguments");
        return 1;
    }

    {
        char msg[512];
        int off = snprintf(msg, sizeof(msg), "executing:");
        for (int i = 0; i < ep_argc && off < (int)sizeof(msg) - 1; i++)
            off += snprintf(msg + off, sizeof(msg) - off, " %s", ep_argv[i]);
        log_msg(msg);
    }

    int sfd = setup_signalfd();
    if (sfd < 0) {
        log_error("signalfd");
        return 1;
    }

    child_pid = fork();
    if (child_pid < 0) {
        log_error("fork");
        return 1;
    }

    if (child_pid == 0) {
        sigset_t none;

        sigemptyset(&none);
        sigprocmask(SIG_SETMASK, &none, NULL);
        close(sfd);
        if (console_device[0] != '\0')
            setup_console(console_device);

        execv(ep_argv[0], ep_argv);
        log_error("execv");
        _exit(127);
    }

    int lfd = open_listener();

    /* PID 1 must never exit or the kernel will panic. */
    for (;;) {
        struct pollfd pfd[2] = {
            { .fd = sfd, .events = POLLIN },
            { .fd = lfd, .events = POLLIN },
        };

        if (poll(pfd, 2, -1) < 0)
            continue;
        if (pfd[0].revents)
            handle_signals(sfd);
        if (pfd[1].revents)
            accept_session(lfd, sfd);
    }
}
