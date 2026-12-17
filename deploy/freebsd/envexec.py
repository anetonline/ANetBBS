"""Run an ANetBBS service with its .env file loaded into the environment.

    envexec.py /path/to/.env -- /path/to/program [args...]

The FreeBSD rc.d scripts start every service through this, the way the
Linux systemd units use EnvironmentFile=.env. Several services read
settings from the environment before the app loads .env itself (finger's
port, BinkP's settings, the web server's database URL), so the file has
to be in the environment from the start.

The file is parsed by python-dotenv, the same parser the app uses, never
as shell: values may hold spaces and quotes. A variable that is already
set (by the rc.d script) wins over the file. The program then replaces
this process, so it keeps the pid that daemon(8) is watching.
"""
import os
import sys


def main(argv):
    if len(argv) < 4 or argv[2] != '--':
        sys.stderr.write('usage: envexec.py ENV_FILE -- PROGRAM [ARGS...]\n')
        return 2
    env_file, program = argv[1], argv[3:]
    if not os.path.isfile(env_file):
        sys.stderr.write(f'envexec: {env_file} not found\n')
        return 1
    from dotenv import dotenv_values
    for key, value in dotenv_values(env_file).items():
        if value is not None and key not in os.environ:
            os.environ[key] = value
    try:
        os.execv(program[0], program)
    except OSError as exc:
        sys.stderr.write(f'envexec: cannot run {program[0]}: {exc}\n')
        return 127


if __name__ == '__main__':
    sys.exit(main(sys.argv))
