import os
import pwd
import sys
from pathlib import Path


os.umask(0o077)
if os.geteuid() == 0:
    data = Path("/data")
    data.mkdir(exist_ok=True)
    os.chown(data, 1000, 1000, follow_symlinks=False)
    database = Path(os.environ["MCWEB_DB"])
    if database.parent == data:
        for suffix in ("", "-wal", "-shm", "-journal"):
            file = database.with_name(database.name + suffix)
            if file.is_file(follow_symlinks=False):
                os.chown(file, 1000, 1000, follow_symlinks=False)
    os.setgroups([])
    os.setgid(1000)
    os.setuid(1000)
    os.environ["HOME"] = pwd.getpwuid(1000).pw_dir

os.execvp(sys.argv[1], sys.argv[1:])
