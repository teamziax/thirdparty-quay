#!/bin/sh
# Runs in BASE_IMAGE, with stage.sh's base.sha256 on its standard input. BASE_IMAGE must hold BASE_COMMIT's version of
# each file FORK_COMMIT changes, or the changes would be written over code the image does not run, undoing whatever it
# has in their place.
cd /quay-registry || exit 1
if ! sha256sum --check --strict --quiet; then
  echo "BASE_IMAGE does not hold BASE_COMMIT's version of the files above" >&2
  exit 1
fi
echo "BASE_IMAGE holds BASE_COMMIT's version of every file the build writes over"
