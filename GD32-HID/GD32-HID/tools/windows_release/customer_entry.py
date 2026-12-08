import sys
from frozen_smoke import launch


def start():
    from customer_writer import main
    return main()


if __name__ == '__main__':
    sys.exit(launch(start, 'CustomerWriter'))
