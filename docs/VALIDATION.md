# Candidate verification

Verify the candidate from an installed wheel, not an editable source path. Use a fresh Python virtual environment and the pinned build requirements from pyproject.toml.

```sh
python -m pip install setuptools==84.2.1 wheel==0.48.0
python -m pip wheel --no-deps --no-build-isolation . --wheel-dir dist
python -c "import glob,sys,subprocess; subprocess.check_call([sys.executable,'-m','pip','install','--no-deps',*glob.glob('dist/*.whl')])"
python -m pip check
python -m unittest discover -s tests -v
ai-inference-router demo
```

Use an empty dist directory and a clean environment. All default tests use fabricated inputs; HTTP integration tests for the router use synthetic loopback servers. Independent non-author review was performed on an earlier revision, found defects, and triggered regression additions. The exact candidate's requalification is recorded in its pull request with tree identity and test outcomes; do not infer a green CI status from this document.

CI targets Ubuntu with Python 3.11, 3.12 and 3.13, macOS Python 3.12, and Windows Python 3.12. Targets are not verified supported platforms until results are available. Runtime dependencies: Python standard library only. Build requirements and CI actions are pinned. See PROVENANCE.md and RELEASE-CHECKLIST.md.

## Recorded candidate evidence (19 December 2026)

PR #11 public source RC; merged commit `509a4645287cf6275da55d87efa6352a3c570d85`, tree `f587b4982a6e22370af059d92784ade9bf9e98a3`. [Main CI run](https://github.com/zebadee2kk/ai-inference-router/actions/runs/50516174718) passed all five configured jobs (Ubuntu 3.11/3.12/3.13, macOS 3.12, Windows 3.12). 20 targeted tests passed per locally installed Linux Python 3.12/3.13 wheel, and independent synthetic regression probes passed. This is the tested RC environment matrix, not a claim for arbitrary runtime/OS combinations. The current docs-only update does not introduce new runtime behaviour.
