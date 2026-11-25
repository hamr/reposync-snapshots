"""Makes the repository root importable so tests can `import reposync_snapshot`.

pytest prepends the directory holding the topmost conftest.py to sys.path, so this
file existing at the root is what lets the package resolve without an installed
distribution or a PYTHONPATH incantation.  Nothing else belongs here.
"""
