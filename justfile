test:
    cd scripts && for t in test_*.py; do python3 -B "$t" || exit 1; done

check: test
    nix flake check

run *args:
    nix run . -- {{args}}
