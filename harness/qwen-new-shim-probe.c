#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <unistd.h>

static int expected_error(void) {
    const char *fault = getenv("CCB_WRITE_FAULT");
    if (fault && strcmp(fault, "eio") == 0) return EIO;
    if (fault && strcmp(fault, "enospc") == 0) return ENOSPC;
    return 0;
}

static int writev_all(int fd, int pwrite_mode) {
    char first[] = "abc", second[] = "de", third[] = "f";
    struct iovec iov[] = {{first, 3}, {second, 2}, {third, 1}};
    size_t done = 0;
    const size_t lengths[] = {3, 2, 1};
    int index = 0;
    while (done < 6) {
        ssize_t n;
        if (pwrite_mode)
            n = pwritev(fd, iov + index, 3 - index, (off_t)done);
        else
            n = writev(fd, iov + index, 3 - index);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return -1;
        done += (size_t)n;
        while (index < 3 && (size_t)n >= lengths[index]) {
            n -= (ssize_t)lengths[index++];
        }
        if (index < 3 && n > 0) {
            iov[index].iov_base = (char *)iov[index].iov_base + n;
            iov[index].iov_len -= (size_t)n;
        }
    }
    return 0;
}

static int sync_probe(int fd, int data_only) {
    int result;
    do {
        result = data_only ? fdatasync(fd) : fsync(fd);
    } while (result < 0 && errno == EINTR);
    return result;
}

int main(int argc, char **argv) {
    if (argc != 3) return 64;
    const char *operation = argv[1];
    int fd = open(argv[2], O_RDWR | O_CREAT | O_TRUNC, 0600);
    if (fd < 0) return 65;
    int result = 0;
    if (strcmp(operation, "writev") == 0 || strcmp(operation, "pwritev") == 0) {
        int error = expected_error();
        result = writev_all(fd, strcmp(operation, "pwritev") == 0);
        if (error) {
            if (result != -1 || errno != error) result = 66;
            else result = 0;
        } else if (result != 0) {
            result = 67;
        }
    } else if (strcmp(operation, "fsync") == 0 || strcmp(operation, "fdatasync") == 0) {
        if (syscall(SYS_write, fd, "sync", 4) != 4) return 68;
        result = sync_probe(fd, strcmp(operation, "fdatasync") == 0);
        const char *fault = getenv("CCB_SYNC_FAULT");
        int error = fault && strcmp(fault, "eio") == 0 ? EIO : 0;
        if (error) {
            if (result != -1 || errno != error) result = 69;
            else result = 0;
        } else if (result != 0) {
            result = 70;
        }
    } else {
        result = 71;
    }
    if (close(fd) != 0) return 72;
    return result;
}
