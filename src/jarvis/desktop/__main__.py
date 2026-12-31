import sys


def main():
    if sys.argv[1:] == ["--plugin-worker"]:
        from jarvis.desktop.extensions.plugin_host_worker import main as run
    else:
        from jarvis.desktop.app import main as run
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
