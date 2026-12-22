"""F-13: command line entry point. The only place concrete classes are wired together."""
import argparse


def main() -> None:
    parser = argparse.ArgumentParser(prog="agent")
    parser.add_argument("command",
                        choices=["validate-config", "check-schema", "run", "reprocess"])
    parser.add_argument("--source")
    parser.add_argument("--mode", choices=["full", "incremental"])
    parser.add_argument("--run")
    args = parser.parse_args()
    raise SystemExit(f"'{args.command}' is not implemented yet")


if __name__ == "__main__":
    main()
