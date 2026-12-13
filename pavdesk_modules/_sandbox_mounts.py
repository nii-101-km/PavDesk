"""Pin selected directories before exec. Launched by Workspace with isolated Python."""
import json
import os
import sys


def main():
    root, device, inode, folders = json.loads(sys.argv[1])
    argv = sys.argv[2:]
    index = argv.index("@folders")
    args = []
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    base = os.open(root, flags)
    info = os.fstat(base)
    if (info.st_dev, info.st_ino) != (device, inode):
        raise ValueError("Workspace changed")
    for name, writable in folders:
        fd = os.dup(base)
        for part in name.split("/"):
            if part in ("", ".", ".."):
                raise ValueError("Invalid path")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        os.set_inheritable(fd, True)
        args.extend(("--bind-fd" if writable else "--ro-bind-fd", str(fd), "/work/" + name))
    argv[index:index+1] = args
    os.execv(argv[0], argv)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError):
        sys.exit("Sandbox folder unavailable or changed.")
