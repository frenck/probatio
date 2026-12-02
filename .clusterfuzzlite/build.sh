#!/bin/bash -eu
# Install probatio and compile every atheris harness to a libFuzzer binary in
# $OUT, as ClusterFuzzLite/OSS-Fuzz expect. base-builder-python supplies atheris
# and compile_python_fuzzer.
cd "$SRC/probatio"

pip3 install .

for harness in fuzz/fuzz_*.py; do
  compile_python_fuzzer "$harness"
done
