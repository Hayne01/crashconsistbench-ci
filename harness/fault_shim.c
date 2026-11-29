#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fnmatch.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <unistd.h>

static int (*real_fsync_fn)(int);
static int (*real_fdatasync_fn)(int);
static int (*real_rename_fn)(const char *, const char *);
static int (*real_open_fn)(const char *, int, ...);
static int (*real_open64_fn)(const char *, int, ...);
static int (*real_openat_fn)(int, const char *, int, ...);
static int (*real_openat64_fn)(int, const char *, int, ...);
static int (*real_creat_fn)(const char *, mode_t);
static ssize_t (*real_write_fn)(int, const void *, size_t);
static ssize_t (*real_pwrite_fn)(int, const void *, size_t, off_t);
static ssize_t (*real_writev_fn)(int, const struct iovec *, int);
static ssize_t (*real_pwritev_fn)(int, const struct iovec *, int, off_t);
static unsigned rename_count;
static unsigned write_count;
static unsigned sync_count;
static pthread_once_t init_once = PTHREAD_ONCE_INIT;

static void init(void) {
    real_fsync_fn = dlsym(RTLD_NEXT, "fsync");
    real_fdatasync_fn = dlsym(RTLD_NEXT, "fdatasync");
    real_rename_fn = dlsym(RTLD_NEXT, "rename");
    real_open_fn = dlsym(RTLD_NEXT, "open");
    real_open64_fn = dlsym(RTLD_NEXT, "open64");
    real_openat_fn = dlsym(RTLD_NEXT, "openat");
    real_openat64_fn = dlsym(RTLD_NEXT, "openat64");
    real_creat_fn = dlsym(RTLD_NEXT, "creat");
    real_write_fn = dlsym(RTLD_NEXT, "write");
    real_pwrite_fn = dlsym(RTLD_NEXT, "pwrite");
    real_writev_fn = dlsym(RTLD_NEXT, "writev");
    real_pwritev_fn = dlsym(RTLD_NEXT, "pwritev");
}

static const char *errno_name(int error) {
    switch (error) {
        case EINTR: return "EINTR";
        case EIO: return "EIO";
        case ENOSPC: return "ENOSPC";
        case ENOSYS: return "ENOSYS";
        case EINVAL: return "EINVAL";
        case ENOMEM: return "ENOMEM";
        default: return "OTHER";
    }
}

static void trace_event(const char *kind, const char *a, const char *b) {
    const char *path = getenv("CCB_TRACE");
    if (!path) return;
    int fd = syscall(SYS_openat, AT_FDCWD, path, O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd < 0) return;
    char line[3 * PATH_MAX + 64];
    int length = snprintf(line, sizeof(line), "%s\t%s\t%s\n", kind, a ? a : "", b ? b : "");
    if (length > 0 && (size_t)length < sizeof(line))
        syscall(SYS_write, fd, line, (size_t)length);
    syscall(SYS_close, fd);
}

static int fd_path(int fd, char *path, size_t capacity) {
    if (capacity == 0) return -1;
    char proc[64];
    snprintf(proc, sizeof(proc), "/proc/self/fd/%d", fd);
    ssize_t length = readlink(proc, path, capacity - 1);
    if (length < 0) return -1;
    path[length] = '\0';
    return 0;
}

static void trace_fd_event(const char *kind, int fd, const char *detail) {
    char path[PATH_MAX];
    if (fd_path(fd, path, sizeof(path)) != 0) path[0] = '\0';
    trace_event(kind, detail, path);
}

static void trace_open_result(int fd, int flags) {
    if (fd < 0) return;
    char path[PATH_MAX];
    if (fd_path(fd, path, sizeof(path)) != 0) return;
    char detail[64];
    snprintf(detail, sizeof(detail), "flags:0x%x", flags);
    trace_event("open", path, detail);
}

static mode_t open_mode(int flags, va_list args) {
    if ((flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE)
        return (mode_t)va_arg(args, int);
    return 0;
}

static int selected_sst_rename(const char *old_path, const char *new_path) {
    const char *source = getenv("CCB_SST_RENAME_SOURCE");
    const char *destination = getenv("CCB_SST_RENAME_DESTINATION");
    return source && *source && destination && *destination &&
           fnmatch(source, old_path, 0) == 0 && fnmatch(destination, new_path, 0) == 0;
}

static int absolute_trace_path(const char *path, char *output, size_t capacity) {
    size_t path_length = strlen(path);
    if (path[0] == '/') {
        if (path_length >= capacity) return -1;
        memcpy(output, path, path_length + 1);
        return 0;
    }
    char cwd[PATH_MAX];
    if (!getcwd(cwd, sizeof(cwd))) return -1;
    size_t cwd_length = strlen(cwd);
    if (cwd_length + path_length + 2 > capacity) return -1;
    memcpy(output, cwd, cwd_length);
    output[cwd_length] = '/';
    memcpy(output + cwd_length + 1, path, path_length + 1);
    return 0;
}

static int selected_sync_fd(int fd) {
    const char *target = getenv("CCB_SYNC_PATH");
    if (!target || !*target) return 1;
    char path[PATH_MAX];
    return fd_path(fd, path, sizeof(path)) == 0 && strstr(path, target) != NULL;
}

static int skip_directory_sync(int fd) {
    struct stat info;
    return getenv("CCB_SKIP_DIR_FSYNC") && fstat(fd, &info) == 0 && S_ISDIR(info.st_mode);
}

static unsigned configured_index(const char *name) {
    const char *value = getenv(name);
    if (!value || !*value) return 1;
    char *end = NULL;
    errno = 0;
    unsigned long parsed = strtoul(value, &end, 10);
    if (errno || !end || *end || parsed == 0 || parsed > UINT_MAX) return 0;
    return (unsigned)parsed;
}

static int selected(unsigned count, const char *name) {
    unsigned index = configured_index(name);
    return index != 0 && count == index;
}

enum WriteFault { WRITE_NONE, WRITE_SHORT, WRITE_EINTR, WRITE_EIO, WRITE_ENOSPC };

static enum WriteFault write_fault(void) {
    const char *fault = getenv("CCB_WRITE_FAULT");
    if (!fault) return WRITE_NONE;
    if (strcmp(fault, "short") == 0) return WRITE_SHORT;
    if (strcmp(fault, "eintr") == 0) return WRITE_EINTR;
    if (strcmp(fault, "eio") == 0) return WRITE_EIO;
    if (strcmp(fault, "enospc") == 0) return WRITE_ENOSPC;
    return WRITE_NONE;
}

static ssize_t inject_write_fault(int fd, size_t count) {
    if (count == 0) return 0;
    const char *target = getenv("CCB_WRITE_PATH");
    if (target && *target) {
        char path[PATH_MAX];
        if (fd_path(fd, path, sizeof(path)) != 0 || !strstr(path, target)) return 0;
    }
    unsigned index = __atomic_fetch_add(&write_count, 1, __ATOMIC_RELAXED) + 1;
    enum WriteFault fault = write_fault();
    if (fault == WRITE_NONE || !selected(index, "CCB_WRITE_INDEX")) return 0;
    if (fault == WRITE_SHORT) {
        char detail[64];
        snprintf(detail, sizeof(detail), "injected:short:requested:%zu", count);
        trace_fd_event("write-fault", fd, detail);
        return count == 1 ? -2 : (ssize_t)(count - 1);
    }
    int error = fault == WRITE_EINTR ? EINTR : fault == WRITE_EIO ? EIO : ENOSPC;
    errno = error;
    char detail[64];
    snprintf(detail, sizeof(detail), "injected:%s", errno_name(error));
    trace_fd_event("write-fault", fd, detail);
    errno = error;
    return -1;
}

static void trace_write_result(int fd, ssize_t result, off_t offset) {
    if (result < 0) return;
    char detail[96];
    snprintf(detail, sizeof(detail), "bytes:%zd,offset:%lld", result, (long long)offset);
    trace_fd_event("write", fd, detail);
}

static off_t current_write_offset(int fd, ssize_t result) {
    off_t current = lseek(fd, 0, SEEK_CUR);
    if (current < 0 || result < 0 || current < result) return -1;
    return current - result;
}

static int shorten_iov(const struct iovec *iov, int iovcnt, size_t total,
                       struct iovec *adjusted) {
    memcpy(adjusted, iov, (size_t)iovcnt * sizeof(*iov));
    size_t remaining = total - 1;
    int count = iovcnt;
    while (count > 0) {
        size_t length = adjusted[count - 1].iov_len;
        if (length <= remaining) {
            remaining -= length;
            --count;
        } else {
            adjusted[count - 1].iov_len = remaining;
            break;
        }
    }
    return count;
}

static void trace_successful_sync(int fd, int data_only) {
    char path[PATH_MAX];
    struct stat info;
    if (fstat(fd, &info) != 0 || fd_path(fd, path, sizeof(path)) != 0) return;
    if (S_ISDIR(info.st_mode)) {
        trace_event(data_only ? "fdatasync-dir" : "fsync-dir", path, "");
    } else {
        char detail[64];
        snprintf(detail, sizeof(detail), "size:%lld", (long long)info.st_size);
        trace_event(data_only ? "fdatasync-file" : "fsync-file", path, detail);
    }
}

int open(const char *path, int flags, ...) {
    pthread_once(&init_once, init);
    if (!real_open_fn) {
        errno = ENOSYS;
        return -1;
    }
    va_list args;
    va_start(args, flags);
    mode_t mode = open_mode(flags, args);
    va_end(args);
    int fd = (flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE
        ? real_open_fn(path, flags, mode) : real_open_fn(path, flags);
    if (fd >= 0) trace_open_result(fd, flags);
    return fd;
}

int open64(const char *path, int flags, ...) {
    pthread_once(&init_once, init);
    if (!real_open64_fn) {
        errno = ENOSYS;
        return -1;
    }
    va_list args;
    va_start(args, flags);
    mode_t mode = open_mode(flags, args);
    va_end(args);
    int fd = (flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE
        ? real_open64_fn(path, flags, mode) : real_open64_fn(path, flags);
    if (fd >= 0) trace_open_result(fd, flags);
    return fd;
}

int openat(int dirfd, const char *path, int flags, ...) {
    pthread_once(&init_once, init);
    if (!real_openat_fn) {
        errno = ENOSYS;
        return -1;
    }
    va_list args;
    va_start(args, flags);
    mode_t mode = open_mode(flags, args);
    va_end(args);
    int fd = (flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE
        ? real_openat_fn(dirfd, path, flags, mode) : real_openat_fn(dirfd, path, flags);
    if (fd >= 0) trace_open_result(fd, flags);
    return fd;
}

int openat64(int dirfd, const char *path, int flags, ...) {
    pthread_once(&init_once, init);
    if (!real_openat64_fn) {
        errno = ENOSYS;
        return -1;
    }
    va_list args;
    va_start(args, flags);
    mode_t mode = open_mode(flags, args);
    va_end(args);
    int fd = (flags & O_CREAT) || (flags & O_TMPFILE) == O_TMPFILE
        ? real_openat64_fn(dirfd, path, flags, mode) : real_openat64_fn(dirfd, path, flags);
    if (fd >= 0) trace_open_result(fd, flags);
    return fd;
}

int creat(const char *path, mode_t mode) {
    pthread_once(&init_once, init);
    if (!real_creat_fn) {
        errno = ENOSYS;
        return -1;
    }
    int fd = real_creat_fn(path, mode);
    if (fd >= 0) trace_open_result(fd, O_WRONLY | O_CREAT | O_TRUNC);
    return fd;
}

int fsync(int fd) {
    pthread_once(&init_once, init);
    if (skip_directory_sync(fd)) {
        trace_fd_event("skip-dir-fsync", fd, "fsync");
        return 0;
    }
    if (!real_fsync_fn) {
        errno = ENOSYS;
        return -1;
    }
    if (!selected_sync_fd(fd)) {
        int result = real_fsync_fn(fd);
        if (result == 0) trace_successful_sync(fd, 0);
        return result;
    }
    unsigned index = __atomic_fetch_add(&sync_count, 1, __ATOMIC_RELAXED) + 1;
    const char *fault = getenv("CCB_SYNC_FAULT");
    if (fault && selected(index, "CCB_SYNC_INDEX")) {
        int error = strcmp(fault, "eintr") == 0 ? EINTR :
                    strcmp(fault, "eio") == 0 ? EIO : 0;
        if (error) {
            errno = error;
            char detail[64];
            snprintf(detail, sizeof(detail), "fsync:injected:%s", errno_name(error));
            trace_fd_event("sync-fault", fd, detail);
            errno = error;
            return -1;
        }
    }
    if (!real_fsync_fn) {
        errno = ENOSYS;
        return -1;
    }
    int result = real_fsync_fn(fd);
    int error = errno;
    if (result != 0) {
        char detail[64];
        snprintf(detail, sizeof(detail), "fsync:%s", errno_name(error));
        trace_fd_event("sync-error", fd, detail);
        errno = error;
        return result;
    }
    trace_successful_sync(fd, 0);
    return 0;
}

int fdatasync(int fd) {
    pthread_once(&init_once, init);
    if (skip_directory_sync(fd)) {
        trace_fd_event("skip-dir-fsync", fd, "fdatasync");
        return 0;
    }
    if (!real_fdatasync_fn) {
        errno = ENOSYS;
        return -1;
    }
    if (!selected_sync_fd(fd)) {
        int result = real_fdatasync_fn(fd);
        if (result == 0) trace_successful_sync(fd, 1);
        return result;
    }
    unsigned index = __atomic_fetch_add(&sync_count, 1, __ATOMIC_RELAXED) + 1;
    const char *fault = getenv("CCB_SYNC_FAULT");
    if (fault && selected(index, "CCB_SYNC_INDEX")) {
        int error = strcmp(fault, "eintr") == 0 ? EINTR :
                    strcmp(fault, "eio") == 0 ? EIO : 0;
        if (error) {
            errno = error;
            char detail[64];
            snprintf(detail, sizeof(detail), "fdatasync:injected:%s", errno_name(error));
            trace_fd_event("sync-fault", fd, detail);
            errno = error;
            return -1;
        }
    }
    if (!real_fdatasync_fn) {
        errno = ENOSYS;
        return -1;
    }
    int result = real_fdatasync_fn(fd);
    int error = errno;
    if (result != 0) {
        char detail[64];
        snprintf(detail, sizeof(detail), "fdatasync:%s", errno_name(error));
        trace_fd_event("sync-error", fd, detail);
        errno = error;
        return result;
    }
    trace_successful_sync(fd, 1);
    return 0;
}

int rename(const char *old_path, const char *new_path) {
    pthread_once(&init_once, init);
    if (!real_rename_fn) {
        errno = ENOSYS;
        return -1;
    }
    int result = real_rename_fn(old_path, new_path);
    if (result != 0) return result;
    char old_absolute[PATH_MAX], new_absolute[PATH_MAX];
    if (absolute_trace_path(old_path, old_absolute, sizeof(old_absolute)) != 0 ||
        absolute_trace_path(new_path, new_absolute, sizeof(new_absolute)) != 0) {
        trace_event("trace-error", "rename-path-too-long", "");
        return result;
    }
    const char *old_trace = old_absolute;
    const char *new_trace = new_absolute;
    trace_event("rename", old_trace, new_trace);
    if (selected_sst_rename(old_trace, new_trace)) {
        unsigned index = __atomic_fetch_add(&rename_count, 1, __ATOMIC_RELAXED) + 1;
        const char *fault = getenv("CCB_FAULT");
        if (fault && strcmp(fault, "F5") == 0 && selected(index, "CCB_RENAME_INDEX")) {
            trace_event("crash", "after-sst-rename", new_trace);
            _exit(86);
        }
    }
    return 0;
}

ssize_t write(int fd, const void *buffer, size_t count) {
    pthread_once(&init_once, init);
    if (!real_write_fn) {
        errno = ENOSYS;
        return -1;
    }
    ssize_t injected = inject_write_fault(fd, count);
    if (injected == -2) return 0;
    if (injected < 0) return -1;
    if (injected > 0) count = (size_t)injected;
    ssize_t result = real_write_fn(fd, buffer, count);
    trace_write_result(fd, result, current_write_offset(fd, result));
    return result;
}

ssize_t pwrite(int fd, const void *buffer, size_t count, off_t offset) {
    pthread_once(&init_once, init);
    if (!real_pwrite_fn) {
        errno = ENOSYS;
        return -1;
    }
    ssize_t injected = inject_write_fault(fd, count);
    if (injected == -2) return 0;
    if (injected < 0) return -1;
    if (injected > 0) count = (size_t)injected;
    ssize_t result = real_pwrite_fn(fd, buffer, count, offset);
    trace_write_result(fd, result, offset);
    return result;
}

ssize_t writev(int fd, const struct iovec *iov, int iovcnt) {
    pthread_once(&init_once, init);
    if (!real_writev_fn) {
        errno = ENOSYS;
        return -1;
    }
    if (iovcnt < 0 || iovcnt > IOV_MAX) return real_writev_fn(fd, iov, iovcnt);
    if (iovcnt > 0 && !iov) {
        errno = EFAULT;
        return -1;
    }
    size_t total = 0;
    for (int i = 0; i < iovcnt; ++i) {
        if (iov[i].iov_len > (size_t)SSIZE_MAX - total) {
            errno = EINVAL;
            return -1;
        }
        total += iov[i].iov_len;
    }
    ssize_t injected = inject_write_fault(fd, total);
    if (injected == -2) return 0;
    if (injected < 0) return -1;
    if (injected == 0) {
        ssize_t result = real_writev_fn(fd, iov, iovcnt);
        trace_write_result(fd, result, current_write_offset(fd, result));
        return result;
    }
    if (total == 0) return 0;
    struct iovec adjusted[IOV_MAX];
    int count = shorten_iov(iov, iovcnt, total, adjusted);
    ssize_t result = real_writev_fn(fd, adjusted, count);
    trace_write_result(fd, result, current_write_offset(fd, result));
    return result;
}

ssize_t pwritev(int fd, const struct iovec *iov, int iovcnt, off_t offset) {
    pthread_once(&init_once, init);
    if (!real_pwritev_fn) {
        errno = ENOSYS;
        return -1;
    }
    if (iovcnt < 0 || iovcnt > IOV_MAX) return real_pwritev_fn(fd, iov, iovcnt, offset);
    if (iovcnt > 0 && !iov) {
        errno = EFAULT;
        return -1;
    }
    size_t total = 0;
    for (int i = 0; i < iovcnt; ++i) {
        if (iov[i].iov_len > (size_t)SSIZE_MAX - total) {
            errno = EINVAL;
            return -1;
        }
        total += iov[i].iov_len;
    }
    ssize_t injected = inject_write_fault(fd, total);
    if (injected == -2) return 0;
    if (injected < 0) return -1;
    if (injected == 0) {
        ssize_t result = real_pwritev_fn(fd, iov, iovcnt, offset);
        trace_write_result(fd, result, offset);
        return result;
    }
    if (total == 0) return 0;
    struct iovec adjusted[IOV_MAX];
    int count = shorten_iov(iov, iovcnt, total, adjusted);
    ssize_t result = real_pwritev_fn(fd, adjusted, count, offset);
    trace_write_result(fd, result, offset);
    return result;
}
