import sys


def run() -> int:
    """The window, or the collection worker when asked for one.

    The worker is told apart before anything of Qt is imported: it has no
    window, and it runs with administrator rights, so it loads no more than
    it needs.
    """
    from containerhelper.jobs import WORKER_ARGUMENT

    if WORKER_ARGUMENT in sys.argv[1:]:
        from containerhelper.jobs import worker_main

        return worker_main(sys.argv[1:])
    from containerhelper.ui import main

    return main()


if __name__ == "__main__":
    sys.exit(run())
