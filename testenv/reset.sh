#!/bin/sh
# Reset the test environment: stop it, wipe discs/work/config, and start it again with a fresh shelf.
cd "$(dirname "$0")/.." || exit 1
docker compose -f compose.test.yaml down
docker run --rm --entrypoint sh -v "$PWD/testenv:/t" bluray-test-backup -c 'rm -rf /t/discs/* /t/discs/.lock /t/work/* /t/config/*'
python3 testenv/make_data.py
docker compose -f compose.test.yaml up -d --build
