# Run the pegen command via python -m pegen
import sys

if __name__ == "__main__":
    if sys.version_info < (3, 11):
        print("ERROR: using Java pegen requires at least Python 3.11!", file=sys.stderr)
        sys.exit(1)

    from .command import main

    main()
