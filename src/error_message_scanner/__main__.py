import sys

from .bundled import missing_packages

try:
    from .cli import main
except ImportError as error:
    print(missing_packages(error), file=sys.stderr)
    sys.exit(2)

if __name__ == "__main__":
    sys.exit(main())
